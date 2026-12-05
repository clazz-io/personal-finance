import re
import secrets
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from fastapi.testclient import TestClient

from wealth import db, reports, wealth
from wealth.cli import FIXTURES, demo, load
from wealth.web import create_app


class FullDemo(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name) / "demo"
        self.result = demo(self.out)
        self.path = self.out / "wealth.sqlite3"
        self.c = db.connect(self.path)
        self.addCleanup(self.c.close)
        self.day = "2026-04-30"
        self.snap = load(FIXTURES / "broker-end.json")

    def test_wealth_and_scenario(self):
        v = self.result["wealth"]
        self.assertEqual(
            [v[k] for k in ("assets_minor", "liabilities_minor", "net_asset_minor")],
            [1655000, 60000, 1595000],
        )
        b = self.result["bridge"]
        self.assertEqual(
            [
                b[k]
                for k in (
                    "net_change_minor",
                    "investment_change_ex_flow_minor",
                    "unexplained_minor",
                )
            ],
            [465000, 10000, 0],
        )
        self.assertEqual(self.result["stress"]["months"], "3.06")
        self.assertEqual(
            self.result["stress"]["shock"]["household_net_after_minor"], 1535000
        )
        self.assertEqual(self.result["stress"]["shock"]["loss_minor"], 60000)
        self.assertEqual(
            self.result["stress"]["shock"]["broker_net_after_minor"], 310000
        )
        self.assertIsNone(wealth.scenario(self.c, self.day, 0, 0, 0)["months"])

    def test_revision_and_cutoff(self):
        c = self.c
        with db.tx(c):
            self.assertTrue(wealth.ingest(c, self.snap)["reused"])
            with self.assertRaises(ValueError):
                wealth.ingest(c, dict(self.snap, currency="USD"))
            with self.assertRaises(ValueError):
                wealth.ingest(c, dict(self.snap, schema_version=2))
            with self.assertRaises(ValueError):
                wealth.ingest(c, dict(self.snap, reason_codes=["conflict"]))
            with self.assertRaises(ValueError):
                wealth.ingest(c, dict(self.snap, net_asset_minor=0))
            for k in wealth.MONEY[:3]:
                self.snap[k] = None
            cutoff = db.now()
            wealth.ingest(c, dict(self.snap, mode="nav_only", revision=2))
            nav = wealth.overview(c, self.day)
            self.assertEqual(
                (
                    nav["coverage"],
                    nav["net_asset_minor"],
                    nav["assets_minor"],
                    nav["liabilities_minor"],
                ),
                ("net_only", 1595000, None, None),
            )
            self.assertEqual(
                wealth.overview(c, self.day, cutoff)["coverage"], "complete"
            )
            wealth.ingest(
                c, dict(self.snap, mode="nav_only", revision=3, net_asset_minor=-99000)
            )
            self.assertEqual(wealth.overview(c, self.day)["net_asset_minor"], 1126000)
            wealth.ingest(
                c,
                dict(
                    self.snap,
                    mode="nav_only",
                    revision=4,
                    quality="partial",
                    reason_codes=["missing_price"],
                ),
            )
            v = wealth.overview(c, self.day)
            self.assertEqual(
                (v["net_asset_minor"], v["local_net_minor"]), (None, 1225000)
            )
            self.assertIsNone(wealth.overview(c, "2026-05-01")["net_asset_minor"])
            self.assertIsNone(
                wealth.overview(c, self.day, "2026-04-29T00:00:00Z")["net_asset_minor"]
            )

    def test_missing_or_unconfirmed(self):
        self.c.execute("DELETE FROM snapshot")
        self.assertEqual(
            wealth.overview(self.c, self.day)["covered_subtotal_minor"], 1225000
        )
        wealth.ingest(self.c, self.snap)
        self.c.execute("DELETE FROM confirmation")
        self.assertIsNone(wealth.overview(self.c, self.day)["net_asset_minor"])

    def test_web(self):
        secret = secrets.token_urlsafe()
        before = self.c.execute("SELECT count(*) FROM journal").fetchone()[0]
        with TestClient(
            create_app(self.path, secret), base_url="http://127.0.0.1"
        ) as client:
            self.assertEqual(client.get("/api/v1/wealth").status_code, 401)
            self.assertEqual(client.get("/", follow_redirects=False).status_code, 303)
            self.assertEqual(
                client.get("/", headers={"Host": "elsewhere.invalid"}).status_code, 400
            )
            resp = client.get("/login")
            csrf = re.search('name="csrf" value="([^"]+)"', resp.text)[1]
            data = {"token": secret, "csrf": csrf}
            self.assertEqual(client.post("/login", data=data).status_code, 403)
            res = client.post(
                "/login", data=data, headers={"origin": "http://127.0.0.1"}
            )
            self.assertEqual(res.status_code, 200)
            self.assertIn("15,950.00", res.text)
            self.assertEqual(res.headers["cache-control"], "no-store")
            self.assertEqual(
                client.get("/api/v1/wealth?as_of=" + self.day).json(),
                self.result["wealth"],
            )
            self.assertEqual(
                client.get("/api/v1/months/2026-04").json(), self.result["month"]
            )
            self.assertEqual(
                client.get(
                    "/api/v1/safety?as_of="
                    + self.day
                    + "&monthly=345000&extra=55000&shock=20&exposure=300000"
                ).json(),
                self.result["stress"],
            )
            self.assertEqual(
                client.get("/api/v1/months/2026-04?version=999").status_code, 404
            )
            self.assertEqual(client.get("/api/v1/wealth?as_of=x").status_code, 422)
            for name in (
                "review",
                "transactions",
                "wealth",
                "safety",
                "months/2026-04",
            ):
                self.assertEqual(client.get("/" + name).status_code, 200)
        self.assertEqual(
            before, self.c.execute("SELECT count(*) FROM journal").fetchone()[0]
        )

    def test_restore_and_upgrade(self):
        dest = self.out / "restored.sqlite3"
        db.backup(self.path, dest)
        with closing(db.connect(dest)) as c:
            self.assertEqual(reports.month_report(c, "2026-04"), self.result["month"])
            self.assertEqual(wealth.overview(c, self.day), self.result["wealth"])
            c.execute("DROP TABLE snapshot")
            c.execute("PRAGMA user_version=1")
        backup = self.out / "v1.sqlite3"
        db.migrate(dest, backup)
        with closing(db.connect(backup, True)) as c:
            self.assertEqual(c.execute("PRAGMA user_version").fetchone()[0], 1)
        with closing(db.connect(dest, True)) as c:
            self.assertEqual(c.execute("PRAGMA user_version").fetchone()[0], 2)
            self.assertEqual(reports.month_report(c, "2026-04"), self.result["month"])
