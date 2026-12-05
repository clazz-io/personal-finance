import subprocess
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from wealth import db, imports, reports
from wealth.cli import demo


class Preflight(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "house.sqlite3"
        db.init(self.path)
        self.c = db.connect(self.path)
        self.addCleanup(self.c.close)

    def test_first_month_midday_account_and_loan_cap(self):
        c = self.c
        with db.tx(c):
            for k, kind, n in (("bank", "asset", 100000), ("debt", "liability", 20000)):
                db.account_add(
                    c,
                    dict(
                        id=k,
                        kind=kind,
                        liquid=k == "bank",
                        statement_required=True,
                        opening_day="2026-08-12",
                        opening_minor=n,
                    ),
                )
            row = dict(
                kind="repay",
                currency="CNY",
                booked_on="2026-08-12",
                amount="-11",
                interest_minor=100,
                peer="debt",
            )
            imports.economic(c, "bank", row)
            with self.assertRaises(ValueError):
                imports.economic(c, "bank", dict(row, amount="-201"))
            summary = {
                "statements": [
                    dict(
                        account=k,
                        start="2026-08-12",
                        end="2026-08-31",
                        opening_minor=o,
                        closing_minor=e,
                    )
                    for k, o, e in (("bank", 100000, 98900), ("debt", 20000, 19000))
                ]
            }
            reports.record_statements(c, summary)
            month = reports.close(c, "2026-08")
            self.assertEqual(
                (month["cash_change_minor"], month["expense_minor"]), (-1100, 100)
            )
            self.assertIsNone(reports.reserve(c, "2026-08-31", 5000)["months"])

    def test_no_precision_with_missing_coverage_or_changed_inventory(self):
        result = demo(self.root / "fixture")
        with closing(db.connect(self.root / "fixture/wealth.sqlite3")) as c:
            self.assertEqual(result["safety"]["months"], "3.55")
            self.assertIsNone(reports.reserve(c, "2026-05-01", 1)["months"])
            c.execute("UPDATE obligation SET amount=1")
            self.assertIsNone(reports.reserve(c, "2026-04-30", 1)["months"])
            c.execute("UPDATE statement SET closing=closing+1")
            self.assertTrue(reports.reserve(c, "2026-04-30", 1)["coverage_issues"])

    def test_backdated_principal_cannot_overpay_later_and_no_partial_post(self):
        c = self.c
        db.setup(
            c,
            {
                "accounts": [
                    dict(id="bank", kind="asset", opening_day="2026-07-31"),
                    dict(
                        id="loan",
                        kind="liability",
                        opening_day="2026-07-31",
                        opening_minor=10000,
                    ),
                ]
            },
        )
        r = dict(
            kind="repay",
            peer="loan",
            currency="CNY",
            booked_on="2026-08-20",
            amount="-100",
            description="合成还本",
        )
        imports.economic(c, "bank", r)
        with self.assertRaisesRegex(ValueError, "可偿欠款"):
            imports.economic(c, "bank", dict(r, booked_on="2026-08-10", amount="-1"))
        before = c.execute("SELECT count(*) FROM journal").fetchone()[0]
        with self.assertRaises(ValueError):
            db.post(
                c,
                "2026-08-20",
                "test",
                [db.line("bank", 100), db.line("missing", -100)],
            )
        self.assertEqual(
            c.execute("SELECT count(*) FROM journal").fetchone()[0], before
        )

    def test_short_first_statement_is_not_a_full_baseline_month(self):
        c = self.c
        db.setup(
            c,
            {
                "accounts": [
                    dict(
                        id="bank",
                        kind="asset",
                        liquid=True,
                        statement_required=True,
                        opening_day="2026-04-30",
                        opening_minor=100000,
                    )
                ]
            },
        )
        for m, start, end, before, after in (
            ("04", "30", "30", 100000, 100000),
            ("05", "01", "31", 100000, 90000),
            ("06", "01", "30", 90000, 80000),
        ):
            month = "2026-" + m
            if before != after:
                imports.economic(
                    c,
                    "bank",
                    dict(
                        kind="expense",
                        currency="CNY",
                        booked_on=month + "-01",
                        amount="-100",
                        description="合成食品",
                        category="食品",
                        essential="1",
                    ),
                )
            reports.record_statements(
                c,
                {
                    "statements": [
                        dict(
                            account="bank",
                            start=month + "-" + start,
                            end=month + "-" + end,
                            opening_minor=before,
                            closing_minor=after,
                        )
                    ],
                    "plan_reviews": [
                        {"as_of": month + "-" + end, "basis": "合成完整盘点"}
                    ],
                },
            )
            reports.close(c, month)
        self.assertIsNone(reports.reserve(c, "2026-06-30")["months"])
        self.assertEqual(reports.reserve(c, "2026-06-30", 10000)["months"], "8.00")

    def test_backup_refuses_invalid_ledger_and_public_locations(self):
        dest = self.root / "copy.db"
        self.c.execute(
            "INSERT INTO journal(day,kind,created_at) VALUES('2026-06-01','broken','x')"
        )
        with self.assertRaisesRegex(ValueError, "完整性"):
            db.backup(self.path, dest)
        self.assertFalse(dest.exists())
        rep = self.root / "repo"
        rep.mkdir()
        (rep / ".git").mkdir()
        with self.assertRaisesRegex(ValueError, "Git"):
            db.init(rep / "private.db")

    def test_privacy_reads_index_after_working_copy_changed(self):
        guard = Path(__file__).resolve().parents[1] / "scripts/check_privacy.py"
        subprocess.run(["git", "init", "-q", self.root / "git"], check=True)
        repo = self.root / "git"
        (repo / "scripts").mkdir()
        (repo / "scripts/synthetic-digests.json").write_text("{}")
        file = repo / "report.csv"
        file.write_text("synthetic only")
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        file.unlink()
        import sys

        p = subprocess.run(
            [sys.executable, guard], cwd=repo, capture_output=True, text=True
        )
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("report.csv", p.stdout)
        self.assertNotIn("synthetic only", p.stdout)
