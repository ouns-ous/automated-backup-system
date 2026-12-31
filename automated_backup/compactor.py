"""
ByteVault Snapshot Chain Compactor
Consolidates an incremental snapshot chain into a standalone full snapshot
and optionally prunes obsolete chain ancestors to reclaim vault storage.
"""

from datetime import datetime
import json
import logging
from pathlib import Path
import shutil
import tempfile
from typing import Any, Dict, List, Optional, Set

from automated_backup.config import BackupConfig
from automated_backup.crypto import encrypt_file, resolve_password
from automated_backup.engine import BackupEngine
from automated_backup.hasher import calculate_file_hash
from automated_backup.restore import RestoreEngine

logger = logging.getLogger(__name__)


class SnapshotCompactor:
    """Consolidates incremental snapshot chains into standalone full snapshots."""

    def __init__(self, config: BackupConfig):
        self.config = config
        self.engine = BackupEngine(config)
        self.dest_dir = Path(config.backup_dest).resolve()

    def _resolve_manifest(self, snapshot_id: str) -> Dict[str, Any]:
        """Locate and load a snapshot manifest by ID or 'latest'."""
        if snapshot_id == "latest":
            latest = self.engine.get_latest_snapshot()
            if not latest:
                raise FileNotFoundError("No snapshots available to compact.")
            return latest

        manifest_path = self.dest_dir / f"{snapshot_id}.manifest.json"
        if not manifest_path.is_file():
            candidates = list(self.dest_dir.glob(f"*{snapshot_id}*.manifest.json"))
            if not candidates:
                raise FileNotFoundError(f"Snapshot manifest not found: {snapshot_id}")
            manifest_path = candidates[0]

        with open(manifest_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        data["manifest_path"] = str(manifest_path)
        return data

    def _collect_chain_dependencies(
        self,
        target_manifest: Dict[str, Any],
        snap_by_id: Dict[str, Dict[str, Any]],
    ) -> List[str]:
        """Collect all ancestor/origin snapshot IDs referenced by target_manifest."""
        target_id = target_manifest["snapshot_id"]
        visited: Set[str] = set()
        queue: List[Dict[str, Any]] = [target_manifest]

        while queue:
            current = queue.pop()
            curr_id = current.get("snapshot_id")
            refs: Set[str] = set()

            base_id = current.get("base_snapshot_id")
            if base_id and base_id != curr_id:
                refs.add(base_id)

            for meta in current.get("full_state", {}).values():
                origin = meta.get("snapshot_id")
                if origin and origin != curr_id:
                    refs.add(origin)

            for ref_id in refs:
                if ref_id not in visited:
                    visited.add(ref_id)
                    if ref_id in snap_by_id:
                        queue.append(snap_by_id[ref_id])

        visited.discard(target_id)
        return sorted(visited)

    def _compute_prunable_chain_members(
        self,
        target_id: str,
        dependencies: List[str],
        all_snapshots: List[Dict[str, Any]],
    ) -> List[str]:
        """Determine which chain snapshots can be safely removed without breaking other snapshots."""
        chain_set = {target_id} | set(dependencies)
        snap_by_id = {s["snapshot_id"]: s for s in all_snapshots if "snapshot_id" in s}
        protected_tags = {t.strip().lower() for t in self.config.protected_tags if t.strip()}

        # Any snapshot outside the compacted chain may still depend on shared ancestors.
        other_snapshots = [s for s in all_snapshots if s.get("snapshot_id") not in chain_set]
        needed_by_others: Set[str] = set()
        queue = list(other_snapshots)
        while queue:
            curr = queue.pop()
            refs: Set[str] = set()
            if curr.get("base_snapshot_id"):
                refs.add(curr["base_snapshot_id"])
            for meta in curr.get("full_state", {}).values():
                origin = meta.get("snapshot_id")
                if origin and origin != curr.get("snapshot_id"):
                    refs.add(origin)
            for ref in refs:
                if ref not in needed_by_others:
                    needed_by_others.add(ref)
                    if ref in snap_by_id:
                        queue.append(snap_by_id[ref])

        prunable: List[str] = []
        for sid in sorted(chain_set):
            snap = snap_by_id.get(sid)
            if not snap or sid in needed_by_others:
                continue
            snap_tags = {t.lower() for t in snap.get("tags", [])}
            # Preserve explicitly pinned ancestor milestones; the target itself had its tags copied.
            if sid != target_id and (snap_tags & protected_tags):
                continue
            prunable.append(sid)
        return prunable

    def compact(
        self,
        snapshot_id: str = "latest",
        prune_chain: bool = False,
        dry_run: bool = False,
        encrypt: Optional[bool] = None,
        password: Optional[str] = None,
        tags: Optional[List[str]] = None,
        note: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Consolidate a snapshot and its incremental chain into a standalone full snapshot.

        Args:
            snapshot_id: Target snapshot ID or 'latest'.
            prune_chain: Remove unreferenced ancestor snapshots (and old target) after compaction.
            dry_run: Preview compaction metrics without creating or deleting snapshots.
            encrypt: Override encryption setting for the compacted archive.
            password: Password for reading encrypted chain snapshots and encrypting output.
            tags: Extra tags to attach to the compacted snapshot (merged with target tags).
            note: Optional note for the compacted snapshot.

        Returns:
            Summary dictionary with compaction status, new snapshot ID, and pruned snapshots.
        """
        start_time = datetime.now()
        target_manifest = self._resolve_manifest(snapshot_id)
        target_id = target_manifest["snapshot_id"]

        all_snapshots = self.engine.get_existing_snapshots()
        snap_by_id = {s["snapshot_id"]: s for s in all_snapshots if "snapshot_id" in s}
        dependencies = self._collect_chain_dependencies(target_manifest, snap_by_id)

        target_encrypted = bool(target_manifest.get("encrypted", False))
        should_encrypt = target_encrypted if encrypt is None else encrypt
        if should_encrypt and self.config.compression.lower() == "none":
            raise ValueError(
                "Encryption requires an archive format ('zip', 'tar.gz', or 'tar'), not 'none'."
            )

        full_state = target_manifest.get("full_state") or target_manifest.get("included_files", {})
        files_to_pack = sorted(full_state.keys())
        total_bytes = sum(full_state[k].get("size", 0) for k in files_to_pack)

        if target_manifest.get("type") == "full" and not dependencies and should_encrypt == target_encrypted:
            return {
                "status": "already_standalone",
                "source_snapshot_id": target_id,
                "new_snapshot_id": None,
                "chain_dependencies": [],
                "files_packed_count": len(files_to_pack),
                "total_bytes": total_bytes,
                "pruned_snapshots": [],
                "freed_bytes": 0,
                "dry_run": dry_run,
                "duration_seconds": round((datetime.now() - start_time).total_seconds(), 3),
            }

        prunable_ids = (
            self._compute_prunable_chain_members(target_id, dependencies, all_snapshots)
            if prune_chain
            else []
        )

        if dry_run:
            return {
                "status": "dry_run",
                "source_snapshot_id": target_id,
                "new_snapshot_id": None,
                "chain_dependencies": dependencies,
                "files_packed_count": len(files_to_pack),
                "total_bytes": total_bytes,
                "encrypted": should_encrypt,
                "would_prune": prunable_ids,
                "pruned_snapshots": [],
                "freed_bytes": 0,
                "dry_run": True,
                "duration_seconds": round((datetime.now() - start_time).total_seconds(), 3),
            }

        chain_has_encrypted = target_encrypted or any(
            bool(snap_by_id[dep].get("encrypted", False))
            for dep in dependencies
            if dep in snap_by_id
        )
        resolved_pw: Optional[str] = None
        if chain_has_encrypted or should_encrypt:
            resolved_pw = resolve_password(
                password=password,
                password_env=self.config.password_env,
                required=True,
            )

        new_id = self.engine._generate_snapshot_id("full")

        with tempfile.TemporaryDirectory() as tmp_dir:
            staging_dir = Path(tmp_dir) / "staging"
            restore_res = RestoreEngine(self.dest_dir).restore(
                snapshot_id=target_id,
                target_dir=staging_dir,
                verify_checksums=True,
                password=resolved_pw,
                password_env=self.config.password_env,
            )
            if restore_res.get("status") != "success":
                raise RuntimeError(
                    f"Cannot compact snapshot {target_id}; integrity check failed: "
                    f"{restore_res.get('corrupted_files')}"
                )

            path_lookup = {rel: staging_dir / rel for rel in files_to_pack}
            archive_name, archive_path = self.engine._create_archive(
                snapshot_id=new_id,
                files_to_pack=files_to_pack,
                path_lookup=path_lookup,
            )

        encryption_meta: Optional[Dict[str, Any]] = None
        if should_encrypt:
            plaintext_sha256 = calculate_file_hash(archive_path)
            enc_name = f"{archive_name}.enc"
            enc_path = self.dest_dir / enc_name
            encrypt_file(
                archive_path,
                enc_path,
                password=resolved_pw,  # type: ignore[arg-type]
                aad=new_id.encode("utf-8"),
            )
            archive_path.unlink()
            archive_name = enc_name
            archive_path = enc_path
            encryption_meta = {
                "cipher": "AES-256-GCM",
                "kdf": "PBKDF2-HMAC-SHA256",
                "plaintext_sha256": plaintext_sha256,
            }

        if archive_path.is_file():
            archive_sha256 = calculate_file_hash(archive_path)
            archive_size = archive_path.stat().st_size
        else:
            archive_sha256 = "N/A"
            archive_size = sum(f.stat().st_size for f in archive_path.rglob("*") if f.is_file())

        reconstructed_state: Dict[str, Any] = {}
        included_files_meta: Dict[str, Any] = {}
        for rel in files_to_pack:
            meta = dict(full_state[rel])
            meta["snapshot_id"] = new_id
            reconstructed_state[rel] = meta
            included_files_meta[rel] = dict(meta)

        merged_tags = self.engine.normalize_tags(
            list(target_manifest.get("tags", [])) + list(tags or [])
        )

        manifest_data: Dict[str, Any] = {
            "snapshot_id": new_id,
            "task_name": self.config.task_name,
            "timestamp": datetime.now().isoformat(),
            "type": "full",
            "base_snapshot_id": None,
            "compacted_from": target_id,
            "compression": self.config.compression,
            "archive_name": archive_name,
            "archive_sha256": archive_sha256,
            "archive_size_bytes": archive_size,
            "encrypted": should_encrypt,
            "tags": merged_tags,
            "note": note if note is not None else f"Compacted full snapshot from {target_id}",
            "files_packed_count": len(files_to_pack),
            "packed_bytes": total_bytes,
            "changes_summary": {
                "added": len(files_to_pack),
                "modified": 0,
                "deleted": 0,
                "unchanged": 0,
            },
            "included_files": included_files_meta,
            "full_state": reconstructed_state,
        }
        if encryption_meta is not None:
            manifest_data["encryption"] = encryption_meta

        manifest_file = self.dest_dir / f"{new_id}.manifest.json"
        with open(manifest_file, "w", encoding="utf-8") as f:
            json.dump(manifest_data, f, indent=2)

        # Verify compacted snapshot before deleting any chain members
        verify_res = self.engine.verify_snapshot(new_id, password=resolved_pw)
        if not verify_res.get("valid"):
            raise RuntimeError(
                f"Compacted snapshot verification failed: {verify_res.get('error')}"
            )

        pruned_snapshots: List[str] = []
        freed_bytes = 0
        for sid in prunable_ids:
            snap = snap_by_id.get(sid)
            if not snap:
                continue
            arc_name = snap.get("archive_name")
            arc_path = self.dest_dir / arc_name if arc_name else None
            mf_path = Path(snap["manifest_path"])

            if arc_path and arc_path.exists():
                if arc_path.is_file():
                    freed_bytes += arc_path.stat().st_size
                    arc_path.unlink()
                elif arc_path.is_dir():
                    freed_bytes += sum(p.stat().st_size for p in arc_path.rglob("*") if p.is_file())
                    shutil.rmtree(arc_path)
            if mf_path.exists():
                freed_bytes += mf_path.stat().st_size
                mf_path.unlink()
            pruned_snapshots.append(sid)

        return {
            "status": "success",
            "source_snapshot_id": target_id,
            "new_snapshot_id": new_id,
            "chain_dependencies": dependencies,
            "files_packed_count": len(files_to_pack),
            "total_bytes": total_bytes,
            "archive_size_bytes": archive_size,
            "archive_sha256": archive_sha256,
            "encrypted": should_encrypt,
            "tags": merged_tags,
            "pruned_snapshots": pruned_snapshots,
            "freed_bytes": freed_bytes,
            "dry_run": False,
            "duration_seconds": round((datetime.now() - start_time).total_seconds(), 3),
        }
