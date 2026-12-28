"""
Tests for ByteVault Authenticated AES-256-GCM Encryption and Snapshot Tagging/Pinning.
"""

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from automated_backup.cli import main
from automated_backup.config import BackupConfig, save_config
from automated_backup.crypto import DecryptionError, decrypt_bytes, encrypt_bytes, resolve_password
from automated_backup.doctor import BackupDoctor
from automated_backup.engine import BackupEngine
from automated_backup.history import FileHistoryEngine
from automated_backup.restore import RestoreEngine
from automated_backup.retention import RetentionManager


class TestCryptoAndTags(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_path = Path(self.temp_dir.name)
        self.source_dir = self.base_path / "source"
        self.backup_dir = self.base_path / "backups"
        self.restore_dir = self.base_path / "restored"
        self.source_dir.mkdir()
        self.backup_dir.mkdir()
        self.restore_dir.mkdir()

        (self.source_dir / "secret.txt").write_text("top-secret payload v1", encoding="utf-8")
        (self.source_dir / "notes.md").write_text("# Notes\nInitial", encoding="utf-8")

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_crypto_roundtrip_and_tamper_detection(self):
        aad = b"snap_001"
        blob = encrypt_bytes(b"hello vault", "strong-pass", aad=aad, iterations=10_000)
        self.assertEqual(decrypt_bytes(blob, "strong-pass", aad=aad), b"hello vault")

        with self.assertRaises(DecryptionError):
            decrypt_bytes(blob, "wrong-pass", aad=aad)

        with self.assertRaises(DecryptionError):
            decrypt_bytes(blob, "strong-pass", aad=b"snap_002")

        tampered = bytearray(blob)
        tampered[-1] ^= 0xFF
        with self.assertRaises(DecryptionError):
            decrypt_bytes(bytes(tampered), "strong-pass", aad=aad)

    def test_resolve_password_precedence(self):
        with patch.dict(os.environ, {"CUSTOM_PW": "from_custom", "BYTEVAULT_PASSWORD": "from_default"}, clear=False):
            self.assertEqual(resolve_password("explicit", "CUSTOM_PW"), "explicit")
            self.assertEqual(resolve_password(None, "CUSTOM_PW"), "from_custom")
            self.assertEqual(resolve_password(None, None), "from_default")

    def test_config_rejects_encryption_with_none_compression(self):
        cfg = BackupConfig(
            task_name="bad_enc",
            source_dirs=[str(self.source_dir)],
            backup_dest=str(self.backup_dir),
            compression="none",
            encrypt=True,
        )
        with self.assertRaises(ValueError):
            cfg.validate()

    def test_encrypted_incremental_backup_verify_doctor_and_restore(self):
        cfg = BackupConfig(
            task_name="enc_job",
            source_dirs=[str(self.source_dir)],
            backup_dest=str(self.backup_dir),
            compression="tar.gz",
            incremental=True,
            encrypt=True,
        )
        engine = BackupEngine(cfg)
        pw = "vault-master-key"

        snap1 = engine.run_backup(force_full=True, password=pw, tags=["Pinned", "Release"], note="Initial encrypted full")
        self.assertTrue(snap1["encrypted"])
        self.assertTrue(snap1["archive_name"].endswith(".tar.gz.enc"))
        self.assertEqual(snap1["tags"], ["pinned", "release"])
        self.assertEqual(snap1["note"], "Initial encrypted full")

        time.sleep(1.05)
        (self.source_dir / "secret.txt").write_text("top-secret payload v2", encoding="utf-8")
        snap2 = engine.run_backup(password=pw)
        self.assertEqual(snap2["type"], "inc")
        self.assertTrue(snap2["encrypted"])

        # Verify without password -> locked
        locked_res = engine.verify_snapshot(snap2["snapshot_id"])
        self.assertFalse(locked_res["valid"])
        self.assertTrue(locked_res.get("locked"))

        # Verify with wrong password -> fails without locked flag
        bad_res = engine.verify_snapshot(snap2["snapshot_id"], password="wrong")
        self.assertFalse(bad_res["valid"])
        self.assertFalse(bad_res.get("locked", False))

        # Verify with correct password -> passes
        ok_res = engine.verify_snapshot(snap2["snapshot_id"], password=pw)
        self.assertTrue(ok_res["valid"])
        self.assertTrue(ok_res["encrypted"])

        # Doctor without password -> WARNING with locked_snapshots; with password -> HEALTHY
        doc = BackupDoctor(cfg)
        diag_locked = doc.run_diagnostics()
        self.assertEqual(diag_locked["health_status"], "WARNING")
        self.assertEqual(len(diag_locked["locked_snapshots"]), 2)
        self.assertEqual(diag_locked["corrupt_snapshots"], [])

        diag_ok = doc.run_diagnostics(password=pw)
        self.assertEqual(diag_ok["health_status"], "HEALTHY")
        self.assertEqual(diag_ok["valid_snapshots"], 2)

        # Full chain restore across encrypted full + inc
        restore_res = RestoreEngine(self.backup_dir).restore(
            snapshot_id=snap2["snapshot_id"],
            target_dir=self.restore_dir,
            password=pw,
        )
        self.assertEqual(restore_res["status"], "success")
        self.assertTrue(restore_res["verified"])
        self.assertEqual((self.restore_dir / "secret.txt").read_text(encoding="utf-8"), "top-secret payload v2")
        self.assertEqual((self.restore_dir / "notes.md").read_text(encoding="utf-8"), "# Notes\nInitial")

        # Point-in-time single-file restore from snap1
        single_dir = self.base_path / "single"
        single_res = FileHistoryEngine(cfg).restore_file_version(
            file_path="secret.txt",
            snapshot_id=snap1["snapshot_id"],
            target_dir=single_dir,
            password=pw,
        )
        self.assertEqual(single_res["status"], "success")
        self.assertEqual((single_dir / "secret.txt").read_text(encoding="utf-8"), "top-secret payload v1")

    def test_snapshot_tagging_and_retention_pinning(self):
        cfg = BackupConfig(
            task_name="tag_job",
            source_dirs=[str(self.source_dir)],
            backup_dest=str(self.backup_dir),
            compression="zip",
            incremental=True,
            retention_count=1,
            retention_days=None,
        )
        engine = BackupEngine(cfg)

        snap_full = engine.run_backup(force_full=True)
        time.sleep(1.05)

        (self.source_dir / "secret.txt").write_text("v2", encoding="utf-8")
        snap_pinned_inc = engine.run_backup(tags=["pinned", "milestone"], note="Keep this release")
        time.sleep(1.05)

        (self.source_dir / "secret.txt").write_text("v3", encoding="utf-8")
        snap_unpinned = engine.run_backup()
        time.sleep(1.05)

        (self.source_dir / "secret.txt").write_text("v4", encoding="utf-8")
        snap_latest = engine.run_backup()

        # Filter by tag
        milestone_snaps = engine.get_existing_snapshots(tag="milestone")
        self.assertEqual([s["snapshot_id"] for s in milestone_snaps], [snap_pinned_inc["snapshot_id"]])

        # Prune keeping 1 recent -> snap_pinned_inc is protected by 'pinned',
        # and snap_full is transitively protected by snap_pinned_inc's chain;
        # snap_unpinned is NOT needed by snap_latest for secret.txt (v4 overrides v3)
        # Wait: snap_latest's base_snapshot_id is snap_unpinned, so let's make snap_latest a full backup
        time.sleep(1.05)
        snap_latest_full = engine.run_backup(force_full=True)

        retention = RetentionManager(cfg)
        prune_res = retention.prune_snapshots(retention_count=1)
        remaining_ids = {s["snapshot_id"] for s in engine.get_existing_snapshots()}

        self.assertIn(snap_latest_full["snapshot_id"], remaining_ids)
        self.assertIn(snap_pinned_inc["snapshot_id"], remaining_ids)
        self.assertIn(snap_full["snapshot_id"], remaining_ids)
        self.assertIn(snap_unpinned["snapshot_id"], prune_res["pruned_snapshots"])
        self.assertIn(snap_pinned_inc["snapshot_id"], prune_res["protected_by_tag"])

    def test_cli_encrypt_and_tag_commands(self):
        cfg_path = self.base_path / "cfg.json"
        save_config(
            BackupConfig(
                task_name="cli_enc",
                source_dirs=[str(self.source_dir)],
                backup_dest=str(self.backup_dir),
                compression="zip",
            ),
            cfg_path,
        )

        def run_cli(argv):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = main(argv)
            return rc, buf.getvalue()

        rc, out = run_cli([
            "run", "-c", str(cfg_path),
            "--encrypt", "--password", "cli-pw",
            "--tag", "release", "--note", "CLI encrypted snapshot",
        ])
        self.assertEqual(rc, 0)
        self.assertIn("AES-256-GCM", out)

        rc, tag_out = run_cli([
            "tag", "-c", str(cfg_path),
            "--add", "pinned", "--remove", "release", "--note", "Updated note",
        ])
        self.assertEqual(rc, 0)
        self.assertIn("pinned", tag_out)
        self.assertIn("Updated note", tag_out)

        rc, list_out = run_cli(["list", "-c", str(cfg_path), "--tag", "pinned"])
        self.assertEqual(rc, 0)
        self.assertIn("cli_enc_", list_out)

        rc, doc_out = run_cli(["doctor", "-c", str(cfg_path), "--password", "cli-pw", "--json"])
        self.assertEqual(rc, 0)
        diag = json.loads(doc_out)
        self.assertEqual(diag["health_status"], "HEALTHY")
        self.assertEqual(diag["valid_snapshots"], 1)

        rc, rest_out = run_cli([
            "restore", "-c", str(cfg_path),
            "-t", str(self.restore_dir),
            "--password", "cli-pw",
        ])
        self.assertEqual(rc, 0)
        self.assertEqual((self.restore_dir / "secret.txt").read_text(encoding="utf-8"), "top-secret payload v1")


if __name__ == "__main__":
    unittest.main()
