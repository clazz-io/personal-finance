import base64
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from wealth import db, exports, reports, trust, wealth
from wealth.cli import FIXTURES, load


class InvestmentTrust(unittest.TestCase):
    def test_signed_boundary_and_real_demo_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "family.db"
            db.init(path)
            with closing(db.connect(path)) as c, db.tx(c):
                db.setup(c, {"accounts": [], "investment_accounts": ["broker-demo"]})
                s = load(FIXTURES / "broker-end.json")
                with self.assertRaisesRegex(ValueError, "未受信"):
                    wealth.ingest(c, s)
                with self.assertRaisesRegex(ValueError, "演示库"):
                    exports.read_path(FIXTURES / "bank.csv", ledger=c)
                key = Ed25519PrivateKey.generate()
                public = Path(tmp) / "pub.pem"
                public.write_bytes(
                    key.public_key().public_bytes(
                        serialization.Encoding.PEM,
                        serialization.PublicFormat.SubjectPublicKeyInfo,
                    )
                )
                body = {
                    "contract": "household-investment-snapshot/v1",
                    "origin_ref": "acc_00000001",
                    "valuation_at": "2026-04-30T15:00:00+08:00",
                    "snapshot": dict(s, source="investment-system.local"),
                }

                def sign(b):
                    return {
                        **b,
                        "signature": base64.b64encode(
                            key.sign(db.packed(b).encode())
                        ).decode(),
                    }

                obj = sign(body)
                self.assertFalse(trust.enroll(c, obj, public, "broker-demo")["reused"])
                self.assertTrue(trust.ingest(c, obj)["reused"])
                with self.assertRaisesRegex(ValueError, "绑定其他"):
                    trust.enroll(
                        c,
                        sign(
                            {
                                **body,
                                "snapshot": {
                                    **body["snapshot"],
                                    "account_ref": "duplicate",
                                },
                            }
                        ),
                        public,
                        "duplicate",
                    )
                with self.assertRaisesRegex(ValueError, "签名"):
                    trust.ingest(
                        c, {**obj, "valuation_at": "2026-04-30T14:00:00+08:00"}
                    )
                with self.assertRaisesRegex(ValueError, "信封有变化"):
                    trust.ingest(
                        c, sign({**body, "valuation_at": "2026-04-30T14:00:00+08:00"})
                    )
                self.assertEqual(
                    c.execute("SELECT count(*) FROM snapshot").fetchone()[0], 1
                )
                self.assertFalse(c.execute("SELECT 1 FROM journal").fetchall())

    def test_broker_flow_without_registered_account_degrades_household_results(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "family.db"
            db.init(path)
            with closing(db.connect(path)) as c, db.tx(c):
                db.setup(
                    c,
                    {
                        "accounts": [
                            dict(
                                id="bank",
                                kind="asset",
                                liquid=True,
                                statement_required=True,
                                opening_day="2020-03-31",
                                opening_minor=10000,
                            )
                        ]
                    },
                )
                db.post(
                    c,
                    "2020-04-10",
                    "broker_transfer",
                    [db.line("bank", -5000), db.line("_clearing", 5000)],
                    reference="SYN",
                )
                reports.record_statements(
                    c,
                    {
                        "statements": [
                            dict(
                                account="bank",
                                start="2020-04-01",
                                end="2020-04-30",
                                opening_minor=10000,
                                closing_minor=5000,
                            )
                        ]
                    },
                )
                c.execute(
                    "INSERT INTO confirmation(kind,ref,day,amount,basis) VALUES(?,?,?,?,?)",
                    (
                        "broker_received",
                        "SYN",
                        "2020-04-10",
                        5000,
                        "synthetic evidence",
                    ),
                )
                self.assertEqual(
                    wealth.overview(c, "2020-03-31")["net_asset_minor"], 10000
                )
                end = wealth.overview(c, "2020-04-30")
                self.assertEqual(end["coverage"], "partial")
                self.assertIsNone(end["net_asset_minor"])
                self.assertIsNone(
                    wealth.bridge(c, "2020-04")["investment_change_ex_flow_minor"]
                )
                scenario = reports.reserve(c, "2020-04-30", monthly=1000)
                self.assertIn("缺证券账户登记", " ".join(scenario["coverage_issues"]))
                self.assertIsNone(scenario["months"])

    def test_demo_rejects_external_signed_sources_before_registration(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "demo.db"
            db.init(path)
            with closing(db.connect(path)) as c, db.tx(c):
                db.setup(c, {"synthetic": True, "accounts": []})
                with self.assertRaisesRegex(ValueError, "演示库"):
                    trust.enroll(c, {}, Path(tmp) / "unopened", "broker")
                with self.assertRaisesRegex(ValueError, "演示库"):
                    trust.ingest(c, {})
