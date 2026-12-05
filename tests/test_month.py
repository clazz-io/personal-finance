import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from wealth import db, imports, reports
from wealth.cli import FIXTURES, load


class Month(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "ledger.sqlite3"
        db.init(self.path)
        self.c = db.connect(self.path)
        self.addCleanup(self.c.close)
        with db.tx(self.c):
            db.setup(self.c, load(FIXTURES / "setup.json"))

    def populate(self):
        for a in ("bank", "wallet", "card"):
            with db.tx(self.c):
                imports.apply(self.c, a, *imports.parse(FIXTURES / (a + ".csv")))

    def statements(self):
        return reports.record_statements(self.c, load(FIXTURES / "statements.json"))

    def test_month(self):
        self.populate()
        with db.tx(self.c):
            self.assertEqual(self.statements()["2026-04"]["issues"], [])
            v = reports.close(self.c, "2026-04")
        self.assertEqual(
            [
                v[k]
                for k in (
                    "income_minor",
                    "expense_minor",
                    "surplus_minor",
                    "cash_change_minor",
                    "savings_pct",
                )
            ],
            [800000, 345000, 455000, 245000, "56.88"],
        )
        self.assertEqual(
            {k: x["balance_minor"] for k, x in v["accounts"].items()},
            {"bank": 1180000, "wallet": 65000, "card": 20000},
        )
        self.assertEqual(v["budgets"]["食品"]["usage_pct"], "70.00")
        self.assertEqual(v["budgets"]["食品"]["remaining_minor"], 15000)
        self.assertIsNone(reports.reserve(self.c, "2026-04-30", 345000)["months"])
        self.assertIn(
            "broker-demo 缺当日可信融资及现金拆分",
            reports.reserve(self.c, "2026-04-30", 345000)["coverage_issues"],
        )
        self.assertIsNone(reports.reserve(self.c, "2026-04-30")["months"])
        self.assertEqual(
            self.c.execute(
                "SELECT count(*) FROM evidence WHERE status='posted'"
            ).fetchone()[0],
            12,
        )
        self.assertFalse(
            self.c.execute(
                "SELECT journal_id FROM posting GROUP BY journal_id HAVING sum(amount)<>0"
            ).fetchall()
        )

    def test_block_and_reopen(self):
        self.populate()
        with db.tx(self.c):
            self.statements()
            self.c.execute(
                "UPDATE statement SET closing=closing+1 WHERE account='bank'"
            )
            with self.assertRaises(ValueError):
                reports.close(self.c, "2026-04")
            self.c.execute(
                "UPDATE statement SET start='2026-04-02' WHERE account='wallet'"
            )
            self.assertTrue(
                reports.reconcile(self.c, "2026-04")["accounts"]["wallet"]["issues"]
            )
            self.c.execute("DELETE FROM statement WHERE account='wallet'")
            self.statements()
            first = reports.close(self.c, "2026-04")
            with self.assertRaises(ValueError):
                db.writable(self.c, "2026-04-10")
            reports.reopen(self.c, "2026-04", "修订预算")
            self.c.execute("UPDATE budget SET amount=60000")
            second = reports.close(self.c, "2026-04")
        self.assertEqual(second["version"], 2)
        self.assertEqual(reports.month_report(self.c, "2026-04", 1), first)

    def test_concurrent_idempotency_and_rollback(self):
        checksum, rows = imports.parse(FIXTURES / "bank.csv")

        def job(_):
            with closing(db.connect(self.path)) as c, db.tx(c):
                return imports.apply(c, "bank", checksum, rows)["reused"]

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(job, range(2))), [False, True])
        count = self.c.execute("SELECT COUNT(*) FROM journal").fetchone()[0]
        with self.assertRaises(RuntimeError), db.tx(self.c):
            imports.apply(self.c, "wallet", *imports.parse(FIXTURES / "wallet.csv"))
            raise RuntimeError("合成中断")
        self.assertEqual(
            count, self.c.execute("SELECT COUNT(*) FROM journal").fetchone()[0]
        )

    def test_review_conflict_and_identical_amounts(self):
        checksum, rows = imports.parse(FIXTURES / "bank.csv")
        with db.tx(self.c):
            imports.apply(self.c, "bank", checksum, rows)
            altered = dict(rows[0], amount="8100")
            result = imports.apply(self.c, "bank", "changed", [altered])
            self.assertEqual(result["counts"], {"review": 1})
            r = dict(rows[0], external_id="", amount="1.00")
            result = imports.apply(self.c, "bank", "identity", [r, r])
            self.assertEqual(result["counts"], {"posted": 1, "review": 1})
            imports.resolve(
                self.c, result["issues"][0]["id"], "post", "两笔独立合成凭证", {}
            )
        self.assertEqual(db.balance(self.c, "bank", "2026-04-30"), 1180200)

    def test_backup(self):
        self.populate()
        with db.tx(self.c):
            self.statements()
            first = reports.close(self.c, "2026-04")
        dest = self.path.with_name("restore.sqlite3")
        db.backup(self.path, dest)
        with closing(db.connect(dest, True)) as c:
            self.assertEqual(first, reports.month_report(c, "2026-04"))
        with self.assertRaises(FileExistsError):
            db.backup(self.path, dest)
