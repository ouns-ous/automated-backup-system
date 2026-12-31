"""
ByteVault Backup Engine
Core backup execution handling full and incremental snapshots, archive packing,
and snapshot manifest generation.
"""

from datetime import datetime
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import shutil
import tarfile
from typing import Any, Dict, List, Optional, Tuple
import zipfile

from automated_backup.config import BackupConfig
from automated_backup.crypto import (
    DecryptionError,
    decrypt_to_bytes,
    encrypt_file,
    resolve_password,
)
from automated_backup.hasher import (
    calculate_file_hash,
    compare_manifests,
    is_excluded,
    load_ignore_patterns,
    scan_source,
)

logger = logging.getLogger(__name__)


class BackupEngine:
    """Orchestrates scanning, diffing, archiving, and snapshot tracking."""

    def __init__(self, config: BackupConfig):
        self.config = config
        self.dest_dir = Path(config.backup_dest).resolve()
        self.dest_dir.mkdir(parents=True, exist_ok=True)

    def _generate_snapshot_id(self, snapshot_type: str) -> str:
        """Create a unique timestamped snapshot ID."""
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        base_id = f"{self.config.task_name}_{ts}_{snapshot_type}"
        candidate = base_id
        counter = 1
        while (self.dest_dir / f"{candidate}.manifest.json").exists():
            candidate = f"{base_id}_{counter:02d}"
            counter += 1
        return candidate

    @staticmethod
    def normalize_tags(tags: Optional[List[str]]) -> List[str]:
        """Normalize, lowercase, and deduplicate snapshot tags while preserving order."""
        seen = set()
        result: List[str] = []
        for raw in tags or []:
            tag = raw.strip().lower()
            if tag and tag not in seen:
                seen.add(tag)
                result.append(tag)
        return result

    def get_existing_snapshots(self, tag: Optional[str] = None) -> List[Dict[str, Any]]:
        """Find and parse all manifest files in the destination directory, sorted oldest to newest."""
        manifest_files = sorted(
            self.dest_dir.glob(f"{self.config.task_name}_*.manifest.json"),
            key=lambda p: (p.stat().st_mtime_ns, p.name)
        )
        snapshots = []
        target_tag = tag.strip().lower() if tag else None
        for mf in manifest_files:
            try:
                with open(mf, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    data["manifest_path"] = str(mf)
                    if target_tag:
                        snap_tags = [t.lower() for t in data.get("tags", [])]
                        if target_tag not in snap_tags:
                            continue
                    snapshots.append(data)
            except (json.JSONDecodeError, OSError) as e:
                logger.warning(f"Failed to read snapshot manifest {mf}: {e}")
        return snapshots

    def update_snapshot_tags(
        self,
        snapshot_id: str,
        add_tags: Optional[List[str]] = None,
        remove_tags: Optional[List[str]] = None,
        note: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Add or remove tags and optionally update the note on an existing snapshot."""
        if snapshot_id == "latest":
            latest = self.get_latest_snapshot()
            if not latest:
                raise FileNotFoundError("No snapshots found to tag.")
            manifest_path = Path(latest["manifest_path"])
        else:
            manifest_path = self.dest_dir / f"{snapshot_id}.manifest.json"
            if not manifest_path.is_file():
                candidates = list(self.dest_dir.glob(f"*{snapshot_id}*.manifest.json"))
                if not candidates:
                    raise FileNotFoundError(f"Snapshot manifest not found: {snapshot_id}")
                manifest_path = candidates[0]

        with open(manifest_path, "r", encoding="utf-8") as f:
            data = json.load(f)

        current_tags = self.normalize_tags(data.get("tags", []))
        to_remove = set(self.normalize_tags(remove_tags))
        updated_tags = [t for t in current_tags if t not in to_remove]
        for t in self.normalize_tags(add_tags):
            if t not in updated_tags:
                updated_tags.append(t)

        data["tags"] = updated_tags
        if note is not None:
            data["note"] = note

        with open(manifest_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)

        data["manifest_path"] = str(manifest_path)
        return data

    def get_latest_snapshot(self) -> Optional[Dict[str, Any]]:
        """Get the most recent snapshot for the configured task, or None if no prior snapshots exist."""
        snapshots = self.get_existing_snapshots()
        return snapshots[-1] if snapshots else None

    def scan_all_sources(self) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Path]]:
        """Scan all source folders configured and generate a merged virtual file manifest.

        Returns:
            Tuple containing:
            1. Merged manifest dictionary: rel_path -> metadata
            2. Lookup table: rel_path -> actual absolute Path on disk
        """
        merged_manifest: Dict[str, Dict[str, Any]] = {}
        path_lookup: Dict[str, Path] = {}

        is_multi_source = len(self.config.source_dirs) > 1

        for src_str in self.config.source_dirs:
            src_path = Path(src_str).resolve()
            if not src_path.exists():
                logger.warning(f"Source directory not found, skipping: {src_path}")
                continue

            folder_prefix = src_path.name if is_multi_source else ""
            effective_excludes = list(self.config.exclude_patterns) + load_ignore_patterns(src_path)
            raw_manifest = scan_source(src_path, effective_excludes, calculate_hashes=True)

            for rel_file, meta in raw_manifest.items():
                virtual_rel = f"{folder_prefix}/{rel_file}" if folder_prefix else rel_file
                virtual_meta = dict(meta)
                virtual_meta["virtual_rel_path"] = virtual_rel
                virtual_meta["source_root"] = str(src_path)

                merged_manifest[virtual_rel] = virtual_meta
                path_lookup[virtual_rel] = src_path / rel_file

        return merged_manifest, path_lookup

    def run_backup(
        self,
        force_full: bool = False,
        dry_run: bool = False,
        encrypt: Optional[bool] = None,
        password: Optional[str] = None,
        tags: Optional[List[str]] = None,
        note: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Execute a backup operation.

        Args:
            force_full: If True, forces a full backup even if incremental is enabled.
            dry_run: If True, simulates changes without writing archives or manifests.
            encrypt: Override config.encrypt to enable/disable AES-256-GCM encryption.
            password: Password for archive encryption (falls back to config/env).
            tags: Optional tags to attach to the created snapshot.
            note: Optional human-readable note for the snapshot.

        Returns:
            Summary dictionary containing snapshot details and statistics.
        """
        start_time = datetime.now()
        should_encrypt = self.config.encrypt if encrypt is None else encrypt
        if should_encrypt and self.config.compression.lower() == "none":
            raise ValueError(
                "Encryption requires an archive format ('zip', 'tar.gz', or 'tar'), not 'none'."
            )

        resolved_password: Optional[str] = None
        if should_encrypt and not dry_run:
            resolved_password = resolve_password(
                password=password,
                password_env=self.config.password_env,
                required=True,
            )

        norm_tags = self.normalize_tags(tags)
        current_manifest, path_lookup = self.scan_all_sources()

        latest_snapshot = self.get_latest_snapshot()
        is_incremental = (
            self.config.incremental
            and not force_full
            and latest_snapshot is not None
        )

        snapshot_type = "inc" if is_incremental else "full"
        snapshot_id = self._generate_snapshot_id(snapshot_type)

        files_to_pack: List[str] = []
        changes_summary: Dict[str, Any] = {
            "added": 0,
            "modified": 0,
            "deleted": 0,
            "unchanged": 0
        }
        reconstructed_state: Dict[str, Any] = {}

        if is_incremental and latest_snapshot:
            prev_state = latest_snapshot.get("full_state", {})
            diff = compare_manifests(prev_state, current_manifest)

            files_to_pack = diff["added"] + diff["modified"]
            changes_summary = {
                "added": len(diff["added"]),
                "modified": len(diff["modified"]),
                "deleted": len(diff["deleted"]),
                "unchanged": len(diff["unchanged"]),
            }

            # Build full reconstructed state:
            # - Carry forward unchanged items from previous state
            # - Update added and modified items to point to current snapshot_id
            for k in diff["unchanged"]:
                if k in prev_state:
                    reconstructed_state[k] = prev_state[k]

            for k in diff["added"] + diff["modified"]:
                item = dict(current_manifest[k])
                item["snapshot_id"] = snapshot_id
                reconstructed_state[k] = item

            base_snapshot_id = latest_snapshot["snapshot_id"]
        else:
            files_to_pack = sorted(list(current_manifest.keys()))
            changes_summary = {
                "added": len(files_to_pack),
                "modified": 0,
                "deleted": 0,
                "unchanged": 0,
            }
            for k in files_to_pack:
                item = dict(current_manifest[k])
                item["snapshot_id"] = snapshot_id
                reconstructed_state[k] = item

            base_snapshot_id = None

        total_bytes = sum(current_manifest[k]["size"] for k in files_to_pack)

        if dry_run:
            duration = (datetime.now() - start_time).total_seconds()
            return {
                "status": "dry_run",
                "snapshot_id": snapshot_id,
                "type": snapshot_type,
                "files_to_pack_count": len(files_to_pack),
                "total_bytes": total_bytes,
                "changes_summary": changes_summary,
                "encrypted": should_encrypt,
                "tags": norm_tags,
                "note": note,
                "duration_seconds": round(duration, 3),
            }

        # Pack archive
        archive_name, archive_path = self._create_archive(
            snapshot_id=snapshot_id,
            files_to_pack=files_to_pack,
            path_lookup=path_lookup
        )

        encryption_meta: Optional[Dict[str, Any]] = None
        if should_encrypt:
            plaintext_sha256 = calculate_file_hash(archive_path)
            enc_name = f"{archive_name}.enc"
            enc_path = self.dest_dir / enc_name
            encrypt_file(
                archive_path,
                enc_path,
                password=resolved_password,  # type: ignore[arg-type]
                aad=snapshot_id.encode("utf-8"),
            )
            archive_path.unlink()
            archive_name = enc_name
            archive_path = enc_path
            encryption_meta = {
                "cipher": "AES-256-GCM",
                "kdf": "PBKDF2-HMAC-SHA256",
                "plaintext_sha256": plaintext_sha256,
            }

        # Compute archive checksum and size
        if archive_path.is_file():
            archive_sha256 = calculate_file_hash(archive_path)
            archive_size = archive_path.stat().st_size
        else:
            archive_sha256 = "N/A"
            archive_size = sum(f.stat().st_size for f in archive_path.rglob("*") if f.is_file())

        included_files_meta = {k: current_manifest[k] for k in files_to_pack}

        manifest_data: Dict[str, Any] = {
            "snapshot_id": snapshot_id,
            "task_name": self.config.task_name,
            "timestamp": start_time.isoformat(),
            "type": snapshot_type,
            "base_snapshot_id": base_snapshot_id,
            "compression": self.config.compression,
            "archive_name": archive_name,
            "archive_sha256": archive_sha256,
            "archive_size_bytes": archive_size,
            "encrypted": should_encrypt,
            "tags": norm_tags,
            "files_packed_count": len(files_to_pack),
            "packed_bytes": total_bytes,
            "changes_summary": changes_summary,
            "included_files": included_files_meta,
            "full_state": reconstructed_state,
        }
        if encryption_meta is not None:
            manifest_data["encryption"] = encryption_meta
        if note is not None:
            manifest_data["note"] = note

        manifest_file = self.dest_dir / f"{snapshot_id}.manifest.json"
        with open(manifest_file, "w", encoding="utf-8") as f:
            json.dump(manifest_data, f, indent=2)

        duration = (datetime.now() - start_time).total_seconds()
        manifest_data["manifest_path"] = str(manifest_file)
        manifest_data["duration_seconds"] = round(duration, 3)
        manifest_data["status"] = "success"

        return manifest_data

    def _create_archive(
        self,
        snapshot_id: str,
        files_to_pack: List[str],
        path_lookup: Dict[str, Path]
    ) -> Tuple[str, Path]:
        """Pack files into configured archive format."""
        compression = self.config.compression.lower()

        if compression == "zip":
            archive_name = f"{snapshot_id}.zip"
            archive_path = self.dest_dir / archive_name
            with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for rel_path in files_to_pack:
                    real_path = path_lookup[rel_path]
                    zf.write(real_path, arcname=rel_path)
            return archive_name, archive_path

        elif compression in ("tar.gz", "tar"):
            mode = "w:gz" if compression == "tar.gz" else "w"
            ext = ".tar.gz" if compression == "tar.gz" else ".tar"
            archive_name = f"{snapshot_id}{ext}"
            archive_path = self.dest_dir / archive_name
            with tarfile.open(archive_path, mode=mode) as tf:
                for rel_path in files_to_pack:
                    real_path = path_lookup[rel_path]
                    tf.add(real_path, arcname=rel_path)
            return archive_name, archive_path

        elif compression == "none":
            archive_name = snapshot_id
            archive_path = self.dest_dir / archive_name
            archive_path.mkdir(parents=True, exist_ok=True)
            for rel_path in files_to_pack:
                real_path = path_lookup[rel_path]
                target = archive_path / rel_path
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(real_path, target)
            return archive_name, archive_path

        else:
            raise ValueError(f"Unsupported compression: {compression}")

    def verify_snapshot(self, snapshot_id: str, password: Optional[str] = None) -> Dict[str, Any]:
        """Verify the integrity of a snapshot archive and its files against its manifest.

        Args:
            snapshot_id: ID of the snapshot to verify.
            password: Optional decryption password for encrypted snapshots.

        Returns:
            Dictionary with validation status, discrepancies, and details.
        """
        manifest_path = self.dest_dir / f"{snapshot_id}.manifest.json"
        if not manifest_path.is_file():
            return {
                "valid": False,
                "error": f"Manifest not found for snapshot {snapshot_id}"
            }

        with open(manifest_path, "r", encoding="utf-8") as f:
            manifest_data = json.load(f)

        archive_name = manifest_data.get("archive_name")
        archive_path = self.dest_dir / archive_name

        if not archive_path.exists():
            return {
                "valid": False,
                "error": f"Archive {archive_name} does not exist on disk."
            }

        # Check archive checksum if compressed
        if archive_path.is_file():
            recorded_hash = manifest_data.get("archive_sha256")
            actual_hash = calculate_file_hash(archive_path)
            if recorded_hash != "N/A" and actual_hash != recorded_hash:
                return {
                    "valid": False,
                    "error": f"Archive hash mismatch! Recorded: {recorded_hash}, Actual: {actual_hash}"
                }

        compression = manifest_data.get("compression", "zip").lower()
        included_files = manifest_data.get("included_files", {})
        is_encrypted = bool(manifest_data.get("encrypted", False))
        archive_source: Any = archive_path

        if is_encrypted:
            resolved_pw = resolve_password(
                password=password,
                password_env=self.config.password_env,
                required=False,
            )
            if not resolved_pw:
                return {
                    "valid": False,
                    "locked": True,
                    "encrypted": True,
                    "snapshot_id": snapshot_id,
                    "error": f"Snapshot {snapshot_id} is encrypted; provide a password to verify archive contents.",
                }
            try:
                plaintext_bytes = decrypt_to_bytes(
                    archive_path,
                    password=resolved_pw,
                    aad=snapshot_id.encode("utf-8"),
                )
            except (DecryptionError, RuntimeError) as exc:
                return {
                    "valid": False,
                    "encrypted": True,
                    "snapshot_id": snapshot_id,
                    "error": str(exc),
                }

            expected_plain = manifest_data.get("encryption", {}).get("plaintext_sha256")
            if expected_plain:
                actual_plain = hashlib.sha256(plaintext_bytes).hexdigest()
                if actual_plain != expected_plain:
                    return {
                        "valid": False,
                        "encrypted": True,
                        "snapshot_id": snapshot_id,
                        "error": "Decrypted archive plaintext SHA-256 mismatch.",
                    }
            archive_source = io.BytesIO(plaintext_bytes)

        err = self._verify_archive_contents(archive_source, compression, included_files)
        if err:
            return {"valid": False, "encrypted": is_encrypted, **err}

        return {
            "valid": True,
            "snapshot_id": snapshot_id,
            "type": manifest_data.get("type"),
            "encrypted": is_encrypted,
            "files_packed": manifest_data.get("files_packed_count"),
            "archive_sha256": manifest_data.get("archive_sha256"),
            "verified_at": datetime.now().isoformat(),
        }

    def _verify_archive_contents(
        self,
        archive_source: Any,
        compression: str,
        included_files: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        """Verify member structure and per-file SHA-256 digests from a path or BytesIO."""
        corrupt_files: List[str] = []
        missing_files: List[str] = []

        if compression == "zip":
            try:
                with zipfile.ZipFile(archive_source, "r") as zf:
                    bad_file = zf.testzip()
                    if bad_file:
                        return {"error": f"Corrupt file in zip archive: {bad_file}"}
                    names = set(zf.namelist())
                    for rel_key, item in included_files.items():
                        arc_name = rel_key if rel_key in names else item.get("rel_path", rel_key)
                        expected_hash = item.get("sha256")
                        if arc_name not in names:
                            missing_files.append(rel_key)
                        elif expected_hash:
                            with zf.open(arc_name) as member_file:
                                computed = self._hash_stream(member_file)
                            if computed != expected_hash:
                                corrupt_files.append(rel_key)
            except Exception as e:
                return {"error": f"Failed reading zip archive: {e}"}

        elif compression in ("tar.gz", "tar"):
            mode = "r:gz" if compression == "tar.gz" else "r"
            open_kwargs: Dict[str, Any] = {"mode": mode}
            if isinstance(archive_source, io.BytesIO):
                open_kwargs["fileobj"] = archive_source
            else:
                open_kwargs["name"] = archive_source
            try:
                with tarfile.open(**open_kwargs) as tf:
                    members_by_name = {m.name: m for m in tf.getmembers() if m.isfile()}
                    for rel_key, item in included_files.items():
                        arc_name = rel_key if rel_key in members_by_name else item.get("rel_path", rel_key)
                        expected_hash = item.get("sha256")
                        if arc_name not in members_by_name:
                            missing_files.append(rel_key)
                        elif expected_hash:
                            extracted = tf.extractfile(members_by_name[arc_name])
                            if extracted is None:
                                missing_files.append(rel_key)
                            else:
                                with extracted:
                                    computed = self._hash_stream(extracted)
                                if computed != expected_hash:
                                    corrupt_files.append(rel_key)
            except Exception as e:
                return {"error": f"Failed reading tar archive: {e}"}

        elif compression == "none" and isinstance(archive_source, Path) and archive_source.is_dir():
            for rel_key, item in included_files.items():
                target_file = archive_source / rel_key
                if not target_file.is_file():
                    target_file = archive_source / item.get("rel_path", rel_key)
                if not target_file.is_file():
                    missing_files.append(rel_key)
                    continue
                expected_hash = item.get("sha256")
                if expected_hash:
                    computed = calculate_file_hash(target_file)
                    if computed != expected_hash:
                        corrupt_files.append(rel_key)

        if missing_files:
            return {"error": f"Missing files in archive: {missing_files}"}
        if corrupt_files:
            return {"error": f"Hash mismatch for files within archive: {corrupt_files}"}
        return None

    @staticmethod
    def _hash_stream(stream: Any, chunk_size: int = 65536) -> str:
        """Compute SHA-256 hex digest from a binary stream."""
        hasher = hashlib.sha256()
        while True:
            chunk = stream.read(chunk_size)
            if not chunk:
                break
            hasher.update(chunk)
        return hasher.hexdigest()
