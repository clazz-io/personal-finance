import csv
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from wealth import db
from wealth.cli import FIXTURES, demo


class PublicCommands(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.database = self.root / "public.sqlite3"

    def call(self, *args, code=0):
        cli = Path(sys.executable).with_name("wealth")
        p = subprocess.run(
            [str(cli), *map(str, args), "--db", str(self.database)],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(p.returncode, code, p.stderr)
        return json.loads(p.stdout) if not code else p.stderr

    def test_public_workflow(self):
        self.call("init")
        self.call("init", code=4)
        self.call("setup", "--from", FIXTURES / "setup.json")
        for profile in ("bank", "card", "wallet"):
            args = [
                "--profile",
                profile + "-demo",
                "--file",
                FIXTURES / (profile + ".csv"),
            ]
            self.assertTrue(self.call("import", "preview", *args)["preview"])
            self.call("import", "commit", *args)
            self.assertTrue(self.call("import", "commit", *args)["reused"])
        self.call("close", "--month", "2026-04", code=3)
        self.call("reconcile", "--statements", FIXTURES / "statements.json")
        posted = self.call("close", "--month", "2026-04")
        self.assertEqual(posted["surplus_minor"], 455000)
        for name in ("broker-start", "broker-end"):
            self.call("investment", "ingest", "--file", FIXTURES / (name + ".json"))
        self.assertEqual(
            self.call("report", "bridge", "--month", "2026-04")["unexplained_minor"], 0
        )
        self.call("backup", "--to", self.root / "backup.sqlite3")
        self.database = self.root / "backup.sqlite3"
        self.call("restore", "--to-new", self.root / "copy.sqlite3")
        self.database = self.root / "copy.sqlite3"
        self.assertEqual(self.call("report", "month", "--month", "2026-04"), posted)
        self.assertEqual(
            self.call("report", "wealth", "--as-of", "2026-04-30")["net_asset_minor"],
            1595000,
        )
        self.call("close", "reopen", "--month", "2026-04", "--reason", "修订合成分类")
        self.call(
            "budget",
            "set",
            "--month",
            "2026-04",
            "--category",
            "=合成文本",
            "--minor",
            "700",
        )
        self.call(
            "export", "month", "--month", "2026-04", "--to", self.root / "report.csv"
        )
        with open(self.root / "report.csv", encoding="utf-8-sig") as f:
            self.assertIn("'=合成文本", [row[1] for row in csv.reader(f)])
        self.assertEqual(
            self.call("report", "month", "--month", "2026-04", "--version", "1"), posted
        )

    def test_network_free_demo_and_files(self):
        with patch(
            "socket.socket.connect", side_effect=AssertionError("demo tried networking")
        ):
            result = demo(self.root / "offline")
        self.assertTrue(result["checks"]["passed"])
        self.assertEqual(
            (self.root / "offline" / "wealth.sqlite3").stat().st_mode & 0o777, 0o600
        )
        self.assertEqual((self.root / "offline").stat().st_mode & 0o777, 0o700)
        with self.assertRaises(FileExistsError):
            demo(self.root / "offline")

    def test_atomic_migration_failure(self):
        db.init(self.database)
        with closing(db.connect(self.database)) as c:
            c.execute("PRAGMA user_version=1")
        dest = self.root / "before.sqlite3"
        with self.assertRaises(sqlite3.OperationalError):
            db.migrate(self.database, dest)
        for path in (self.database, dest):
            with closing(db.connect(path, True)) as c:
                self.assertEqual(c.execute("PRAGMA user_version").fetchone()[0], 1)
                self.assertEqual(
                    c.execute("PRAGMA integrity_check").fetchone()[0], "ok"
                )
