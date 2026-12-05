import tempfile
import unittest
from pathlib import Path

from wealth import db, imports, reports, wealth
from wealth.cli import FIXTURES, build_parser, execute, load


class AccountingEdges(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "test.sqlite3"
        db.init(self.path)
        self.c = db.connect(self.path)
        self.addCleanup(self.c.close)
        with db.tx(self.c):
            db.setup(self.c, load(FIXTURES / "setup.json"))

    def event(self, account, kind, amt, when="2026-04-01", **options):
        r = {
            "currency": "CNY",
            "amount": amt,
            "booked_on": when,
            "description": "合成",
            "kind": kind,
        }
        r.update(options)
        return imports.economic(self.c, account, r)

    def test_preview_and_duplicate_channel(self):
        c = self.c
        a = build_parser().parse_args(
            [
                "import",
                "preview",
                "--db",
                str(self.path),
                "--profile",
                "bank-demo",
                "--file",
                str(FIXTURES / "bank.csv"),
            ]
        )
        self.assertEqual(execute(a)["counts"], {"posted": 7})
        self.assertFalse(c.execute("SELECT 1 FROM batch").fetchall())
        with db.tx(c):
            r = {
                "currency": "CNY",
                "amount": "-20",
                "booked_on": "2026-04-02",
                "description": "合成直付",
                "kind": "expense",
                "category": "食品",
                "essential": "1",
                "external_id": "pay",
            }
            imports.apply(c, "bank", "bank-payment", [r])
            other = dict(r, external_id="order", kind="")
            result = imports.apply(c, "wallet", "channel-evidence", [other])
            target = c.execute(
                "SELECT id FROM evidence WHERE external_id='pay'"
            ).fetchone()[0]
            imports.resolve(
                c,
                result["issues"][0]["id"],
                "duplicate",
                "同一订单绑定卡直付",
                {"target": target},
            )
        self.assertEqual(db.balance(c, "wallet", "2026-04-30"), 0)
        self.assertEqual(reports.month_report(c, "2026-04")["expense_minor"], 2000)

    def test_cross_month_return_and_split(self):
        with db.tx(self.c):
            self.event(
                "bank", "expense", "-100", ref="x", category="住房", essential="1"
            )
            self.event("bank", "refund", "70", "2026-05-01", ref="x")
            with self.assertRaises(ValueError):
                self.event("bank", "refund", "40", "2026-05-02", ref="x")
            self.event(
                "bank",
                "expense",
                "-120",
                splits=[
                    {"category": "食品", "amount_minor": 9000, "essential": 1},
                    {"category": "用品", "amount_minor": 3000, "essential": 0},
                ],
            )
        m = reports.month_report(self.c, "2026-05")
        self.assertEqual(
            (m["expense_minor"], m["income_minor"], m["savings_pct"]), (-7000, 0, None)
        )
        self.assertEqual(
            reports.month_report(self.c, "2026-04")["categories_minor"],
            {"住房": 10000, "食品": 9000, "用品": 3000},
        )

    def test_receivable_loan_and_valuation(self):
        with db.tx(self.c):
            self.event("bank", "advance", "-300", peer="receivable", ref="advance")
            self.event("bank", "reimbursement", "240", peer="receivable", ref="advance")
            self.event(
                "receivable", "writeoff", "-60", peer="receivable", ref="advance"
            )
            self.assertEqual(db.balance(self.c, "receivable", "2026-04-30"), 0)
            db.account_add(
                self.c, {"id": "loan", "kind": "liability", "opening_day": "2026-03-31"}
            )
            self.event("bank", "loan", "1000", peer="loan")
            self.event("bank", "repay", "-110", peer="loan", interest_minor=1000)
            db.account_add(
                self.c,
                {
                    "id": "house",
                    "kind": "asset",
                    "opening_day": "2026-03-31",
                    "opening_minor": 500000,
                },
            )
            self.c.execute(
                "INSERT INTO valuation VALUES('house','2026-04-01',600000,'合成估值','2026-05-31')"
            )
        self.assertEqual(db.balance(self.c, "loan", "2026-04-30"), -90000)
        m = reports.month_report(self.c, "2026-04")
        self.assertEqual((m["income_minor"], m["expense_minor"]), (0, 7000))
        self.assertEqual(
            wealth.overview(self.c, "2026-04-30")["local_balances_minor"]["house"],
            600000,
        )

    def test_cross_month_transfer(self):
        with db.tx(self.c):
            r = {
                "booked_on": "2026-04-30",
                "kind": "transfer",
                "description": "合成",
                "currency": "CNY",
                "amount": "-100",
                "ref": "cross",
                "peer": "wallet",
                "external_id": "X1",
            }
            imports.apply(self.c, "bank", "out", [r])
            self.assertIn(
                "未核实在途：cross", reports.reconcile(self.c, "2026-04")["issues"]
            )
            self.c.execute(
                "INSERT INTO confirmation VALUES('in_transit','cross','2026-04-30',10000,'合成凭证')"
            )
            imports.apply(
                self.c,
                "wallet",
                "in",
                [
                    dict(
                        r,
                        booked_on="2026-05-01",
                        amount="100",
                        peer="bank",
                        external_id="X2",
                    )
                ],
            )
        self.assertNotIn(
            "未核实在途：cross", reports.reconcile(self.c, "2026-04")["issues"]
        )
        self.assertEqual(db.balance(self.c, "_transit", "2026-04-30"), 10000)
        self.assertEqual(db.balance(self.c, "_transit", "2026-05-01"), 0)

    def test_bad_inputs_and_direct_dividend(self):
        with db.tx(self.c):
            for val in ["nan", "0.001", "Infinity"]:
                with self.assertRaises(ValueError):
                    db.minor(val)
            self.event("bank", "investment_income", "10")
            m = reports.month_report(self.c, "2026-04")
            self.assertEqual(
                (m["surplus_minor"], m["investment_income_minor"]), (0, 1000)
            )
            with self.assertRaises(ValueError):
                db.account_add(
                    self.c,
                    {"id": "broker-demo", "kind": "asset", "opening_day": "2026-04-01"},
                )
            self.c.execute("UPDATE budget SET amount=0")
            self.event("bank", "expense", "-5", category="食品", essential="0")
            food = reports.month_report(self.c, "2026-04")["budgets"]["食品"]
            self.assertEqual((food["usage_pct"], food["remaining_minor"]), (None, -500))
