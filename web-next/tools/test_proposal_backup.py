import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

import proposal_backup as backup


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "source.db"
        self.snapshot = self.root / "snapshot.db"
        self.restored = self.root / "restored.db"
        self.db = sqlite3.connect(str(self.source))
        self.addCleanup(self.db.close)
        self.db.execute('CREATE TABLE "proposal\"\"items" (id INTEGER PRIMARY KEY, text TEXT)')
        self.db.execute('INSERT INTO "proposal\"\"items" VALUES (1, ?)', ("private test value",))
        self.db.commit()

    def test_snapshot_verify_restore_and_refuse_overwrite(self):
        report = backup.create_snapshot(self.source, self.snapshot)
        self.assertEqual(report["row_counts"], {'proposal"items': 1})
        self.assertNotIn("private test value", json.dumps(report))
        original = self.snapshot.read_bytes()
        self.assertEqual(backup.inspect_snapshot(self.snapshot, report["sha256"]), report)
        self.assertEqual(self.snapshot.read_bytes(), original)
        self.assertEqual(backup.restore_snapshot(self.snapshot, self.restored, report["sha256"]), report)
        self.assertEqual(self.restored.read_bytes(), original)
        with self.assertRaises((ValueError, FileExistsError)):
            backup.create_snapshot(self.source, self.source)
        with self.assertRaises(FileExistsError):
            backup.restore_snapshot(self.snapshot, self.source, report["sha256"])
        with self.assertRaises(FileExistsError):
            backup.create_snapshot(self.source, self.snapshot)
        self.assertEqual(self.db.execute('SELECT count(*) FROM "proposal\"\"items"').fetchone()[0], 1)

    def test_live_wal_is_included(self):
        self.assertEqual(self.db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        self.db.execute('INSERT INTO "proposal\"\"items" VALUES (2, ?)', ("wal entry",))
        self.db.commit()
        report = backup.create_snapshot(self.source, self.snapshot)
        self.assertEqual(report["row_counts"], {'proposal"items': 2})
        self.assertFalse(Path(str(self.snapshot) + "-wal").exists())

    def test_bad_hash_corruption_and_sidecar_are_rejected(self):
        report = backup.create_snapshot(self.source, self.snapshot)
        with self.assertRaises(ValueError):
            backup.restore_snapshot(self.snapshot, self.restored, "0" * 64)
        self.assertFalse(self.restored.exists())
        sidecar = Path(str(self.snapshot) + "-wal")
        sidecar.touch()
        with self.assertRaises(ValueError):
            backup.inspect_snapshot(self.snapshot, report["sha256"])
        sidecar.unlink()
        self.snapshot.write_bytes(b"not a database")
        with self.assertRaises((sqlite3.DatabaseError, ValueError)):
            backup.inspect_snapshot(self.snapshot)
        with self.assertRaises(ValueError):
            backup.inspect_snapshot(self.snapshot, report["sha256"])

    def test_missing_source_and_existing_destination_sidecar(self):
        with self.assertRaises(sqlite3.OperationalError):
            backup.create_snapshot(self.root / "missing.db", self.snapshot)
        self.assertFalse(self.snapshot.exists())
        Path(str(self.snapshot) + "-journal").touch()
        with self.assertRaises(FileExistsError):
            backup.create_snapshot(self.source, self.snapshot)
        self.assertFalse(self.snapshot.exists())

    def test_command_line(self):
        tool = str(Path(backup.__file__).resolve())
        def run(*args):
            return subprocess.run([sys.executable, "-B", tool, *map(str, args)],
                                  capture_output=True, text=True, encoding="utf-8")
        result = run("backup", self.source, self.snapshot)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertNotIn("private test value", result.stdout)
        self.assertEqual(run("verify", self.snapshot, "--sha256", report["sha256"]).returncode, 0)
        self.assertEqual(run("restore", self.snapshot, self.restored, "--sha256", report["sha256"]).returncode, 0)
        self.assertNotEqual(run("restore", self.snapshot, self.restored, "--sha256", report["sha256"]).returncode, 0)


if __name__ == "__main__":
    unittest.main()
