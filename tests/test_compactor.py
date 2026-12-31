"""
Tests for ByteVault Snapshot Chain Compactor.
"""

from pathlib import Path
import tempfile
import unittest

from automated_backup.compactor import SnapshotCompactor
from automated_backup.config import BackupConfig
from automated_backup.doctor import BackupDoctor
from automated_backup.engine import BackupEngine
from automated_backup.restore import RestoreEngine


class TestSnapshotCompactor(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_path = Path(self.temp_dir.name)
        self.source_dir = self.base_path / "source"
        self.backup_dir = self.base_path / "backups"
        self.restore_dir = self.base_path / "restored"
        self.source_dir.mkdir()
        self.backup_dir.mkdir()
        self.restore_dir.mkdir()

        self.config = BackupConfig(
            task_name="compact_job",
            source_dirs=[str(self.source_dir)],
            backup_dest=str(self.backup_dir),
            compression="zip",
            incremental=True,
        )
        self.engine = BackupEngine(self.config)
        self.compactor = SnapshotCompactor(self.config)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_compact_incremental_chain_and_prune(self):
        (self.source_dir / "a.txt").write_text("alpha v1", encoding="utf-8")
        (self.source_dir / "b.txt").write_text("beta v1", encoding="utf-8")
        snap1 = self.engine.run_backup(force_full=True)

        (self.source_dir / "b.txt").write_text("beta v2", encoding="utf-8")
        (self.source_dir / "c.txt").write_text("gamma v1", encoding="utf-8")
        snap2 = self.engine.run_backup()

        (self.source_dir / "a.txt").unlink()
        (self.source_dir / "d.txt").write_text("delta v1", encoding="utf-8")
        snap3 = self.engine.run_backup(tags=["release"])

        dry = self.compactor.compact(snapshot_id="latest", prune_chain=True, dry_run=True)
        self.assertEqual(dry["status"], "dry_run")
        self.assertEqual(dry["source_snapshot_id"], snap3["snapshot_id"])
        self.assertEqual(set(dry["chain_dependencies"]), {snap1["snapshot_id"], snap2["snapshot_id"]})
        self.assertEqual(set(dry["would_prune"]), {snap1["snapshot_id"], snap2["snapshot_id"], snap3["snapshot_id"]})

        res = self.compactor.compact(snapshot_id="latest", prune_chain=True)
        self.assertEqual(res["status"], "success")
        self.assertEqual(set(res["pruned_snapshots"]), {snap1["snapshot_id"], snap2["snapshot_id"], snap3["snapshot_id"]})
        self.assertGreater(res["freed_bytes"], 0)
        self.assertIn("release", res["tags"])

        remaining = self.engine.get_existing_snapshots()
        self.assertEqual(len(remaining), 1)
        self.assertEqual(remaining[0]["snapshot_id"], res["new_snapshot_id"])
        self.assertEqual(remaining[0]["type"], "full")
        self.assertIsNone(remaining[0]["base_snapshot_id"])

        restore_res = RestoreEngine(self.backup_dir).restore(res["new_snapshot_id"], self.restore_dir)
        self.assertEqual(restore_res["status"], "success")
        self.assertFalse((self.restore_dir / "a.txt").exists())
        self.assertEqual((self.restore_dir / "b.txt").read_text(encoding="utf-8"), "beta v2")
        self.assertEqual((self.restore_dir / "c.txt").read_text(encoding="utf-8"), "gamma v1")
        self.assertEqual((self.restore_dir / "d.txt").read_text(encoding="utf-8"), "delta v1")

        diag = BackupDoctor(self.config).run_diagnostics()
        self.assertEqual(diag["health_status"], "HEALTHY")

    def test_compact_preserves_pinned_ancestor(self):
        (self.source_dir / "base.txt").write_text("base", encoding="utf-8")
        snap1 = self.engine.run_backup(force_full=True, tags=["pinned"])

        (self.source_dir / "inc.txt").write_text("inc", encoding="utf-8")
        snap2 = self.engine.run_backup()

        res = self.compactor.compact(snapshot_id=snap2["snapshot_id"], prune_chain=True)
        self.assertEqual(res["status"], "success")
        self.assertNotIn(snap1["snapshot_id"], res["pruned_snapshots"])
        self.assertIn(snap2["snapshot_id"], res["pruned_snapshots"])

    def test_compact_already_standalone_returns_noop(self):
        (self.source_dir / "only.txt").write_text("only", encoding="utf-8")
        snap = self.engine.run_backup(force_full=True)

        res = self.compactor.compact(snapshot_id=snap["snapshot_id"])
        self.assertEqual(res["status"], "already_standalone")
        self.assertIsNone(res["new_snapshot_id"])

    def test_compact_encrypted_chain(self):
        pw = "compact-secret-pw"
        (self.source_dir / "secret1.txt").write_text("one", encoding="utf-8")
        self.engine.run_backup(force_full=True, encrypt=True, password=pw)

        (self.source_dir / "secret2.txt").write_text("two", encoding="utf-8")
        self.engine.run_backup(encrypt=True, password=pw)

        res = self.compactor.compact(snapshot_id="latest", prune_chain=True, password=pw)
        self.assertEqual(res["status"], "success")
        self.assertTrue(res["encrypted"])

        restore_res = RestoreEngine(self.backup_dir).restore(
            res["new_snapshot_id"],
            self.restore_dir,
            password=pw,
        )
        self.assertEqual(restore_res["status"], "success")
        self.assertEqual((self.restore_dir / "secret1.txt").read_text(encoding="utf-8"), "one")
        self.assertEqual((self.restore_dir / "secret2.txt").read_text(encoding="utf-8"), "two")


if __name__ == "__main__":
    unittest.main()
