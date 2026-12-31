"""
Tests for ByteVault Secondary Vault Sync Engine.
"""

from pathlib import Path
import tempfile
import unittest

from automated_backup.config import BackupConfig
from automated_backup.engine import BackupEngine
from automated_backup.sync import VaultSync


class TestVaultSync(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_path = Path(self.temp_dir.name)
        self.source_dir = self.base_path / "source"
        self.backup_dir = self.base_path / "backups"
        self.replica_dir = self.base_path / "replica"
        self.source_dir.mkdir()
        self.backup_dir.mkdir()

        self.config = BackupConfig(
            task_name="sync_job",
            source_dirs=[str(self.source_dir)],
            backup_dest=str(self.backup_dir),
            compression="zip",
            incremental=True,
        )
        self.engine = BackupEngine(self.config)
        self.syncer = VaultSync(self.config)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_sync_incremental_skip_and_mirror(self):
        (self.source_dir / "file1.txt").write_text("v1", encoding="utf-8")
        snap1 = self.engine.run_backup(force_full=True)

        (self.source_dir / "file2.txt").write_text("v2", encoding="utf-8")
        snap2 = self.engine.run_backup()

        # Dry run leaves replica uncreated
        dry = self.syncer.sync_to(self.replica_dir, dry_run=True)
        self.assertEqual(dry["status"], "dry_run")
        self.assertEqual(len(dry["copied_snapshots"]), 2)
        self.assertFalse(self.replica_dir.exists())

        # Initial sync copies both snapshots
        first = self.syncer.sync_to(self.replica_dir, verify=True)
        self.assertEqual(first["status"], "success")
        self.assertEqual(set(first["copied_snapshots"]), {snap1["snapshot_id"], snap2["snapshot_id"]})
        self.assertEqual(first["skipped_snapshots"], [])
        self.assertGreater(first["bytes_transferred"], 0)

        # Second sync skips already-current snapshots
        second = self.syncer.sync_to(self.replica_dir, verify=True)
        self.assertEqual(second["status"], "success")
        self.assertEqual(second["copied_snapshots"], [])
        self.assertEqual(set(second["skipped_snapshots"]), {snap1["snapshot_id"], snap2["snapshot_id"]})
        self.assertEqual(second["bytes_transferred"], 0)

        # Corrupt a replica archive; sync detects hash mismatch and repairs it
        replica_arc = self.replica_dir / snap1["archive_name"]
        replica_arc.write_bytes(b"corrupted-archive")
        repaired = self.syncer.sync_to(self.replica_dir, verify=True)
        self.assertEqual(repaired["status"], "success")
        self.assertEqual(repaired["copied_snapshots"], [snap1["snapshot_id"]])

        # Add a stale task file and an unrelated file to replica; mirror deletes only stale task entry
        stale_file = self.replica_dir / "sync_job_20200101_000000_full.zip"
        stale_file.write_bytes(b"old-stale")
        unrelated = self.replica_dir / "other_notes.txt"
        unrelated.write_text("keep me", encoding="utf-8")

        mirrored = self.syncer.sync_to(self.replica_dir, mirror=True)
        self.assertEqual(mirrored["status"], "success")
        self.assertIn(stale_file.name, mirrored["removed_entries"])
        self.assertFalse(stale_file.exists())
        self.assertTrue(unrelated.exists())

    def test_sync_directory_compression_none(self):
        cfg = BackupConfig(
            task_name="dir_sync",
            source_dirs=[str(self.source_dir)],
            backup_dest=str(self.backup_dir),
            compression="none",
            incremental=False,
        )
        engine = BackupEngine(cfg)
        syncer = VaultSync(cfg)

        (self.source_dir / "doc.txt").write_text("mirror data", encoding="utf-8")
        snap = engine.run_backup(force_full=True)

        res1 = syncer.sync_to(self.replica_dir)
        self.assertEqual(res1["status"], "success")
        self.assertEqual(res1["copied_snapshots"], [snap["snapshot_id"]])
        self.assertTrue((self.replica_dir / snap["archive_name"] / "doc.txt").is_file())

        res2 = syncer.sync_to(self.replica_dir)
        self.assertEqual(res2["skipped_snapshots"], [snap["snapshot_id"]])

    def test_sync_to_self_raises(self):
        with self.assertRaises(ValueError):
            self.syncer.sync_to(self.backup_dir)


if __name__ == "__main__":
    unittest.main()
