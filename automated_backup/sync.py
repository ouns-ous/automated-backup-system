"""
ByteVault Secondary Vault Sync Engine
Replicates and verifies snapshots from the primary vault to a secondary destination
(e.g., external drive, NAS mount, or cloud-synced directory) with incremental delta transfer.
"""

from datetime import datetime
import logging
from pathlib import Path
import shutil
from typing import Any, Dict, List, Set

from automated_backup.config import BackupConfig
from automated_backup.engine import BackupEngine
from automated_backup.hasher import calculate_file_hash

logger = logging.getLogger(__name__)


class VaultSync:
    """Synchronizes primary ByteVault snapshots to a secondary backup vault."""

    def __init__(self, config: BackupConfig):
        self.config = config
        self.engine = BackupEngine(config)
        self.source_dir = Path(config.backup_dest).resolve()

    @staticmethod
    def _dir_needs_sync(src_dir: Path, dst_dir: Path) -> bool:
        """Check whether a directory-mode snapshot differs between source and target."""
        if not dst_dir.is_dir():
            return True

        src_files = {
            p.relative_to(src_dir).as_posix(): p
            for p in src_dir.rglob("*")
            if p.is_file()
        }
        dst_files = {
            p.relative_to(dst_dir).as_posix(): p
            for p in dst_dir.rglob("*")
            if p.is_file()
        }
        if set(src_files.keys()) != set(dst_files.keys()):
            return True

        for rel, src_file in src_files.items():
            dst_file = dst_files[rel]
            if src_file.stat().st_size != dst_file.stat().st_size:
                return True
            if calculate_file_hash(src_file) != calculate_file_hash(dst_file):
                return True
        return False

    @staticmethod
    def _sync_directory(src_dir: Path, dst_dir: Path) -> int:
        """Mirror a directory-mode snapshot archive and return bytes copied."""
        if dst_dir.exists():
            shutil.rmtree(dst_dir)
        shutil.copytree(src_dir, dst_dir)
        return sum(p.stat().st_size for p in dst_dir.rglob("*") if p.is_file())

    def sync_to(
        self,
        target_dir: Path,
        mirror: bool = False,
        verify: bool = True,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """Replicate task snapshots from primary backup_dest to target_dir.

        Args:
            target_dir: Secondary vault directory.
            mirror: Delete stale task snapshots in target_dir absent from primary.
            verify: Verify SHA-256 hashes on target archives after copy (or on skip).
            dry_run: Preview transfer/mirror actions without modifying target_dir.

        Returns:
            Summary dictionary detailing copied, skipped, and removed entries.
        """
        start_time = datetime.now()
        target = Path(target_dir).resolve()

        if target == self.source_dir:
            raise ValueError("Target sync directory must differ from primary backup_dest.")

        snapshots = self.engine.get_existing_snapshots()
        if not dry_run:
            target.mkdir(parents=True, exist_ok=True)

        copied_snapshots: List[str] = []
        skipped_snapshots: List[str] = []
        removed_entries: List[str] = []
        errors: List[str] = []
        bytes_transferred = 0
        bytes_reclaimed = 0

        expected_names: Set[str] = set()

        for snap in snapshots:
            sid = snap.get("snapshot_id", "unknown")
            src_manifest = Path(snap["manifest_path"])
            arc_name = snap.get("archive_name")
            expected_names.add(src_manifest.name)
            if arc_name:
                expected_names.add(arc_name)

            dst_manifest = target / src_manifest.name
            src_arc = self.source_dir / arc_name if arc_name else None
            dst_arc = target / arc_name if arc_name else None

            if src_arc and not src_arc.exists():
                errors.append(f"Missing primary archive for {sid}: {arc_name}")
                continue

            archive_changed = False
            if src_arc and dst_arc:
                if src_arc.is_dir():
                    archive_changed = self._dir_needs_sync(src_arc, dst_arc)
                else:
                    expected_sha = snap.get("archive_sha256")
                    if expected_sha in (None, "N/A"):
                        expected_sha = calculate_file_hash(src_arc)
                    if not dst_arc.is_file():
                        archive_changed = True
                    elif dst_arc.stat().st_size != src_arc.stat().st_size:
                        archive_changed = True
                    elif calculate_file_hash(dst_arc) != expected_sha:
                        archive_changed = True

            manifest_changed = (
                not dst_manifest.is_file()
                or calculate_file_hash(dst_manifest) != calculate_file_hash(src_manifest)
            )

            if not archive_changed and not manifest_changed:
                skipped_snapshots.append(sid)
                continue

            if dry_run:
                copied_snapshots.append(sid)
                if archive_changed and src_arc:
                    if src_arc.is_file():
                        bytes_transferred += src_arc.stat().st_size
                    elif src_arc.is_dir():
                        bytes_transferred += sum(
                            p.stat().st_size for p in src_arc.rglob("*") if p.is_file()
                        )
                if manifest_changed:
                    bytes_transferred += src_manifest.stat().st_size
                continue

            if archive_changed and src_arc and dst_arc:
                if src_arc.is_dir():
                    bytes_transferred += self._sync_directory(src_arc, dst_arc)
                else:
                    shutil.copy2(src_arc, dst_arc)
                    bytes_transferred += dst_arc.stat().st_size
                    if verify:
                        expected_sha = snap.get("archive_sha256")
                        if expected_sha in (None, "N/A"):
                            expected_sha = calculate_file_hash(src_arc)
                        actual_sha = calculate_file_hash(dst_arc)
                        if actual_sha != expected_sha:
                            errors.append(
                                f"Replica checksum mismatch for {sid}: "
                                f"expected {expected_sha}, got {actual_sha}"
                            )
                            continue

            if manifest_changed:
                shutil.copy2(src_manifest, dst_manifest)
                bytes_transferred += dst_manifest.stat().st_size

            copied_snapshots.append(sid)

        if mirror and target.exists():
            prefix = f"{self.config.task_name}_"
            for entry in sorted(target.iterdir()):
                if not entry.name.startswith(prefix):
                    continue
                if entry.name in expected_names:
                    continue
                removed_entries.append(entry.name)
                if entry.is_file():
                    bytes_reclaimed += entry.stat().st_size
                    if not dry_run:
                        entry.unlink()
                elif entry.is_dir():
                    bytes_reclaimed += sum(
                        p.stat().st_size for p in entry.rglob("*") if p.is_file()
                    )
                    if not dry_run:
                        shutil.rmtree(entry)

        if dry_run:
            status = "dry_run"
        elif errors:
            status = "error"
        else:
            status = "success"

        return {
            "status": status,
            "source_vault": str(self.source_dir),
            "target_vault": str(target),
            "snapshots_total": len(snapshots),
            "copied_snapshots": copied_snapshots,
            "skipped_snapshots": skipped_snapshots,
            "removed_entries": removed_entries,
            "bytes_transferred": bytes_transferred,
            "bytes_reclaimed": bytes_reclaimed,
            "verified": verify,
            "mirror": mirror,
            "dry_run": dry_run,
            "errors": errors,
            "duration_seconds": round((datetime.now() - start_time).total_seconds(), 3),
        }
