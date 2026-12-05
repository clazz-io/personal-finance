import re
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from wealth import channel_match, db, exports, imports, reports, settings
from wealth.web import create_app


class SetupDebit(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "synthetic.db"
        db.init(self.path)
        self.c = db.connect(self.path)
        self.addCleanup(self.c.close)

    def test_both_wallets_source_formats_and_rule_confirmation(self):
        c = self.c
        db.setup(
            c,
            {
                "accounts": [
                    {
                        "id": a,
                        "kind": "asset",
                        "opening_day": "2026-07-01",
                        "liquid": True,
                        "statement_required": True,
                    }
                    for a in ("bank", "wx", "ali")
                ]
            },
        )
        raw = (
            "交易日期,交易时间,交易类型,交易备注,收入,支出,余额,银行流水号,支付交易号\n"
            "20260801,14:00:00,消费,微信合成书店,,20,80,SYN-X,SYN-W\n"
            "20260801,15:00:00,消费,支付宝合成书店,,20,60,SYN-Y,\n"
        ).encode("gb18030")
        bill = exports.read(raw, month="2026-08")
        self.assertEqual(bill.source, "debit")
        wx = (
            "交易时间,交易类型,交易对方,收/支,金额,支付方式,当前状态,交易单号\n2026-07-31,商户消费,合成书店,支出,20,合成储蓄卡,支付成功,SYN-W"
        ).encode()
        ali = (
            "交易时间,交易分类,交易对方,收/支,金额,收/付款方式,交易状态,交易订单号\n2026-08-01,文化休闲,合成书店,支出,20,合成储蓄卡,交易成功,SYN-A"
        ).encode()
        for a, buf in (("wx", wx), ("ali", ali)):
            b = exports.read(buf, bindings={"合成储蓄卡": "bank"})
            imports.apply(c, a, b.checksum, b.rows)
        imports.apply(c, "bank", bill.checksum, bill.rows)
        self.assertTrue(imports.apply(c, "bank", bill.checksum, bill.rows)["reused"])
        self.assertEqual(
            c.execute("SELECT status FROM evidence WHERE profile='wx'").fetchone()[0],
            "duplicate",
        )
        e = c.execute("SELECT * FROM evidence WHERE profile='ali'").fetchone()
        import json

        choices = channel_match.candidates(c, json.loads(e["payload"]))
        self.assertEqual(len(choices), 1)
        self.assertFalse(choices[0]["strong"])
        self.assertEqual(e["status"], "review")
        imports.resolve(
            c, e["id"], "duplicate", "合成收据", {"target": choices[0]["id"]}
        )
        self.assertEqual(reports.month_report(c, "2026-08")["expense_minor"], 4000)
        p = c.execute(
            "SELECT id FROM posting WHERE account='_expense' ORDER BY id LIMIT 1"
        ).fetchone()[0]
        imports.reclassify(c, p, "书籍", "0", "合成书店小票")
        prop = c.execute(
            "SELECT key FROM config WHERE key LIKE 'proposal:%'"
        ).fetchone()[0]
        self.assertFalse(c.execute("SELECT 1 FROM rule").fetchone())
        settings.maintain_rule(c, prop, "合成书店", "书籍", "0", 100)
        self.assertEqual(imports.classify(c, bill.rows[0])[:2], ("书籍", 0))
        other = exports.read(
            "交易日期,记账日期,摘要,记账金额(收入),记账金额(支出),记账币种,余额\n20260801,20260802,消费,,10,USD,90".encode()
        )
        self.assertEqual(
            (other.rows[0]["currency"], other.rows[0]["booked_on"]),
            ("USD", "2026-08-02"),
        )
        self.assertEqual(
            imports.apply(c, "bank", other.checksum, other.rows)["counts"],
            {"review": 1},
        )

    def test_distinct_full_accounts_that_share_last_four_are_rejected(self):
        raw = (
            "交易日期,收入,支出,交易类型,交易备注,余额,本方账号,卡号末四位\n"
            "20260701,,10,消费,合成一,80,SYNTHETIC-A-1234,1234\n"
            "20260801,,10,消费,合成二,70,SYNTHETIC-B-1234,1234\n"
        ).encode()
        with self.assertRaisesRegex(ValueError, "多个本方账户") as e:
            exports.read(raw, month="2026-08")
        self.assertNotIn("SYNTHETIC", str(e.exception))
        one = exports.read(raw.replace(b"SYNTHETIC-B", b"SYNTHETIC-A"), month="2026-08")
        self.assertEqual(len(one.rows), 1)
        self.assertNotIn("SYNTHETIC-A", str(one.rows))

    def test_blank_web_bootstrap_and_persisted_binding(self):
        origin = "http://127.0.0.1"
        with TestClient(
            create_app(self.path, "synthetic", workbench=True), base_url=origin
        ) as client:

            def csrf(html):
                return re.search('name="csrf" value="([^"]+)"', html)[1]

            def post(url, data):
                return client.post(
                    url, data=data, headers={"origin": origin}, follow_redirects=False
                )

            post(
                "/login",
                {"csrf": csrf(client.get("/login").text), "token": "synthetic"},
            )
            html = client.get("/").text
            self.assertIn("账户初始化", html)
            common = {
                "month": "2026-08",
                "csrf": csrf(html),
                "owner": "家庭",
                "kind": "asset",
                "opening_day": "2026-08-01",
                "opening": "100",
                "liquid": "yes",
            }
            for a, source, method in (
                ("bank", "debit", ""),
                ("wx", "wechat", "合成储蓄卡=bank"),
            ):
                self.assertEqual(
                    post(
                        "/actions/account-create",
                        {**common, "account": a, "source": source, "bindings": method},
                    ).status_code,
                    303,
                )
            self.assertEqual(db.balance(self.c, "bank", "2026-08-01"), 10000)
            self.assertEqual(
                settings.profile(self.c, "wx")["bindings"], {"合成储蓄卡": "bank"}
            )
            self.assertIn("合成储蓄卡=bank", client.get("/setup?month=2026-08").text)
