import re
import tempfile
import unittest
from html import unescape
from pathlib import Path

from fastapi.testclient import TestClient

from wealth import db, insights, reports, wealth
from wealth.cli import demo
from wealth.quarter import FIXTURES, extend
from wealth.web import create_app

ORIGIN = "http://127.0.0.1"


class Quarter(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name) / "demo"
        self.april = demo(self.out)
        self.path = self.out / "wealth.sqlite3"
        self.c = db.connect(self.path)
        self.addCleanup(self.c.close)
        extend(self.c)

    def session(self, enabled=True):
        client = TestClient(
            create_app(self.path, "synthetic-local-test", workbench=enabled),
            base_url=ORIGIN,
        )
        self.addCleanup(client.close)
        csrf = re.search('name="csrf" value="([^"]+)"', client.get("/login").text)[1]
        r = client.post(
            "/login",
            data={"token": "synthetic-local-test", "csrf": csrf},
            headers={"origin": ORIGIN},
        )
        self.assertEqual(r.status_code, 200)
        return client

    def test_period_safety_and_source(self):
        self.assertEqual(
            reports.month_report(self.c, "2026-04", 1), self.april["month"]
        )
        april = insights.period(self.c, "2026-04-30")
        self.assertEqual(april["cash_difference_minor"], -210000)
        self.assertEqual(
            {k: v["amount_minor"] for k, v in april["cash_factors"].items()},
            {"card": -10000, "_clearing": -200000},
        )
        self.assertEqual(
            reports.reserve(self.c, "2026-04-30", 345000)["months"], "3.55"
        )
        part = insights.period(self.c, "2026-04-07")
        self.assertEqual(
            (
                part["report"]["income_minor"],
                part["report"]["expense_minor"],
                part["report"]["status"],
            ),
            (800000, 40000, "to_date"),
        )
        self.assertEqual(part["history"], [])
        self.assertEqual(part["obligations"], [])
        self.assertIsNone(part["expense_change_minor"])
        self.assertIsNone(part["bridge"]["net_change_minor"])
        june = insights.period(self.c, "2026-06-30")
        self.assertEqual(
            [i["expense_minor"] for i in june["history"]], [345000, 350000, 420000]
        )
        self.assertEqual(
            june["category_change_minor"],
            {"医疗": 40000, "食品": 30000, "住房": 0, "交通": 0},
        )
        self.assertEqual(june["report"]["cash_change_minor"], 270000)
        self.assertEqual(
            wealth.overview(self.c, "2026-06-30")["net_asset_minor"], 2425000
        )
        self.assertEqual(
            (
                june["bridge"]["investment_change_ex_flow_minor"],
                june["bridge"]["unexplained_minor"],
            ),
            (-10000, 0),
        )
        for d in ("2026-04-07", "2026-04-30", "2026-05-31", "2026-06-30"):
            v = insights.period(self.c, d)
            self.assertEqual(
                sum(x["amount_minor"] for x in v["cash_factors"].values()),
                v["cash_difference_minor"],
            )
        future = insights.outlook(self.c, "2026-06-30")
        self.assertEqual(
            (
                future["reserved_minor"],
                future["monthly_minor"],
                future["months"],
                future["first_shortfall"],
            ),
            (95000, 371667, "4.86", "2026-11"),
        )
        self.assertEqual(future["projection"][0]["end_minor"], 1433333)
        self.assertEqual(future["projection"][1]["payments_minor"], 0)
        self.assertEqual(
            insights.journals(self.c, "2026-06-30", "医疗")[0]["sources"][0][
                "external_id"
            ],
            "2026-06-C3",
        )

    def test_open_month_budget_plan_and_period_base(self):
        self.assertEqual(reports.reserve(self.c, "2026-07-31")["monthly_minor"], 371667)
        client = self.session()
        csrf = re.search(
            'name="csrf" value="([^"]+)"', client.get("/workbench?month=2026-07").text
        )[1]

        def post(action, month, **data):
            return client.post(
                "/actions/" + action,
                data={"month": month, "csrf": csrf, **data},
                headers={"origin": ORIGIN},
                follow_redirects=False,
            )

        self.assertEqual(
            post("budget", "2026-07", category="食品", amount="600").status_code, 303
        )
        self.assertEqual(
            post("budget", "2026-06", category="食品", amount="1").status_code, 422
        )
        self.assertEqual(
            reports.month_report(self.c, "2026-07")["budgets"]["食品"]["limit_minor"],
            60000,
        )
        self.assertEqual(
            post(
                "plan",
                "2026-07",
                item="合成学费",
                account="bank",
                amount="300",
                effective="2026-07-02",
                due="2026-08-03",
                treatment="reserve",
            ).status_code,
            303,
        )
        self.assertNotIn(
            "合成学费", [p["id"] for p in reports.obligations(self.c, "2026-06-30")]
        )
        self.assertIn(
            "合成学费", [p["id"] for p in reports.obligations(self.c, "2026-07-02")]
        )
        self.assertEqual(
            post(
                "proof",
                "2026-07",
                kind="broker_received",
                ref="unknown",
                date="2026-07-01",
                amount="1",
                basis="模拟",
            ).status_code,
            422,
        )

    def test_routes_and_temporal_scope(self):
        c = self.session()
        for path, strings in [
            ("/?as_of=2026-04-07", ["期中累计", "¥400.00"]),
            ("/?as_of=2026-06-30", ["¥700.00", "¥24,250.00"]),
            (
                "/payment?as_of=2026-06-30&item=信用卡-2026-06",
                ["最近已登记账单余额", "¥950.00"],
            ),
            ("/wealth?as_of=2026-06-30", ["−¥100.00", "¥3,700.00"]),
            (
                "/safety?as_of=2026-06-30&monthly_yuan=4000&shock=&extra_yuan=",
                ["¥4,000.00", "4.51"],
            ),
            ("/transactions?as_of=2026-04-07", ["合成食品购买"]),
        ]:
            r = c.get(path)
            self.assertEqual(r.status_code, 200)
            for val in strings:
                self.assertIn(val, r.text)
        self.assertNotIn("合成房租", c.get("/transactions?as_of=2026-04-07").text)
        self.assertNotIn("56.88%", c.get("/months/2026-04?as_of=2026-04-07").text)
        self.assertEqual(c.get("/?as_of=2026-04-07&month=2026-06").status_code, 422)
        self.assertEqual(
            c.get("/api/v1/months/2026-04?version=1").json(), self.april["month"]
        )

    def test_authorized_web_cycle(self):
        c = self.session()
        m = "2026-07"
        token = re.search(
            'name="csrf" value="([^"]+)"', c.get("/workbench?month=" + m).text
        )[1]

        def post(action, **fields):
            return c.post(
                "/actions/" + action,
                data={"csrf": token, "month": m, **fields},
                headers={"origin": ORIGIN},
                follow_redirects=False,
            )

        self.assertEqual(post("close").status_code, 422)
        before = self.c.execute("SELECT count(*) FROM evidence").fetchone()[0]
        for profile in ("bank", "card"):
            data = (FIXTURES / m / (profile + ".csv")).read_text()
            preview = post("preview", profile=profile, csv=data)
            self.assertEqual(preview.status_code, 200)
            fields = {
                k: unescape(v)
                for k, v in re.findall(
                    r'<input type="hidden" name="([^"]+)" value="([^"]*)"', preview.text
                )
            }
            if profile == "bank":
                self.assertEqual(
                    self.c.execute("SELECT count(*) FROM evidence").fetchone()[0],
                    before,
                )
                self.assertEqual(
                    post(
                        "commit", profile=profile, upload=fields["upload"], proof="bad"
                    ).status_code,
                    422,
                )
                self.assertEqual(
                    self.c.execute("SELECT count(*) FROM evidence").fetchone()[0],
                    before,
                )
            commit = {
                "profile": profile,
                "upload": fields["upload"],
                "proof": fields["proof"],
            }
            self.assertEqual(post("commit", **commit).status_code, 303)
            self.assertEqual(post("commit", **commit).status_code, 303)
        review = self.c.execute(
            "SELECT id FROM evidence WHERE status='review' AND day LIKE '2026-07%'"
        ).fetchone()[0]
        self.assertEqual(
            post(
                "resolve",
                id=review,
                kind="expense",
                decision="post",
                category="医疗",
                essential="1",
                reason="合成门诊凭证",
            ).status_code,
            303,
        )
        pay = reports.payment_matches(self.c, m)[0]
        self.assertEqual(
            post("settle", plan=pay["id"], journal=pay["journal"]).status_code, 303
        )
        self.assertEqual(insights.outlook(self.c, "2026-07-31")["reserved_minor"], 0)
        self.assertEqual(
            insights.outlook(self.c, "2026-06-30")["reserved_minor"], 95000
        )
        statements = {
            "opening_bank": "18750",
            "closing_bank": "23120",
            "opening_wallet": "250",
            "closing_wallet": "250",
            "opening_card": "950",
            "closing_card": "0",
        }
        self.assertEqual(
            post(
                "statements", **{**statements, "closing_bank": "23120.01"}
            ).status_code,
            303,
        )
        self.assertEqual(post("close").status_code, 422)
        self.assertEqual(post("statements", **statements).status_code, 303)
        self.assertEqual(post("close").status_code, 303)
        july = reports.month_report(self.c, m)
        self.assertEqual(
            (july["version"], july["expense_minor"], july["surplus_minor"]),
            (1, 268000, 532000),
        )
        self.assertIsNone(wealth.overview(self.c, "2026-07-31")["net_asset_minor"])
        self.assertEqual(post("statements", **statements).status_code, 422)

    def test_write_boundaries(self):
        path = "/actions/close"
        c = self.session(False)
        self.assertEqual(c.post(path, headers={"origin": ORIGIN}).status_code, 403)
        c = self.session()
        self.assertEqual(
            c.post(path, headers={"origin": "http://elsewhere.invalid"}).status_code,
            403,
        )
        self.assertEqual(
            c.post(
                path,
                data={"month": "2026-07", "csrf": "invalid"},
                headers={"origin": ORIGIN},
            ).status_code,
            403,
        )
        with TestClient(
            create_app(self.path, "synthetic", workbench=True), base_url=ORIGIN
        ) as guest:
            self.assertEqual(guest.post(path).status_code, 401)
