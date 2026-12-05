import base64
import csv
import io
import re
import tempfile
import unittest
from contextlib import closing
from html import unescape
from pathlib import Path

from fastapi.testclient import TestClient
from openpyxl import Workbook

from wealth import channel_match, db, exports, imports, reports
from wealth.cli import load
from wealth.native_demo import FILES, METHOD, MONTH, SAMPLES, run
from wealth.web import create_app


def xlsx(rows):
    buffer = io.BytesIO()
    wb = Workbook()
    for row in rows:
        wb.active.append(row)
    wb.save(buffer)
    return buffer.getvalue()


def sample(account):
    return exports.read_path(
        SAMPLES / FILES[account], month=MONTH, bindings=exports.funding_map([METHOD])
    )


class Formats(unittest.TestCase):
    def test_platform_bytes_and_source_lines(self):
        wx, ali = sample("wx"), sample("ali")
        self.assertEqual((wx.source, ali.source), ("wechat", "alipay"))
        self.assertEqual(
            [(r["_line"], r["role"]) for r in wx.rows],
            [
                (4, "ignored"),
                (5, "channel"),
                (6, "channel"),
                (7, "wallet"),
                (8, "channel"),
            ],
        )
        self.assertEqual(ali.rows[0]["ref"], "alipay:SYN-A0")
        self.assertEqual(ali.rows[1]["peer"], "card")
        raw = (SAMPLES / "alipay.csv").read_bytes().decode("gb18030")
        self.assertEqual(exports.read(raw.encode("utf-8-sig")).rows[0], ali.rows[0])
        rows = list(csv.reader(io.StringIO(raw)))
        self.assertEqual(exports.read(xlsx(rows)).source, "alipay")
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "交易时间",
                "交易类型",
                "交易对方",
                "商品",
                "收/支",
                "金额（元）",
                "支付方式",
                "当前状态",
                "交易单号",
            ]
        )
        writer.writerow(
            [
                "2026-08-01",
                "商户消费",
                "合成商户",
                "合成商品",
                "支出",
                "￥1.01",
                "零钱",
                "支付成功",
                "12345678901234567890",
            ]
        )
        parsed = exports.read(buf.getvalue().encode("utf-8-sig")).rows[0]
        self.assertEqual(
            (parsed["amount"], parsed["network_id"]), ("-1.01", "12345678901234567890")
        )

    def test_generic_month_keeps_source_line(self):
        raw = (
            b"external_id,booked_on,amount,currency,description\n"
            b"SYN-J,2026-07-31,2,CNY,july\nSYN-A,2026-08-01,1,CNY,august\n"
        )
        bill = exports.read(raw, month=MONTH)
        self.assertEqual(
            (bill.outside, bill.rows[0]["_line"], bill.rows[0]["external_id"]),
            (1, 3, "SYN-A"),
        )

    def test_card_variants_and_rejections(self):
        header = [
            "交易日",
            "入账日",
            "交易摘要",
            "借方金额",
            "贷方金额",
            "卡号末四位",
            "交易流水号",
            "交易币种",
        ]
        rows = [
            header,
            ["1231", "0102", "合成交通", "8.20", "", "0011", "SYN-1", "人民币"],
        ]
        for raw in (xlsx(rows), "\n".join("\t".join(r) for r in rows).encode()):
            r = exports.read(raw, month="2026-01").rows[0]
            self.assertEqual(
                (r["trade_day"], r["booked_on"], r["amount"], r["currency"]),
                ("2025-12-31", "2026-01-02", "-8.20", "CNY"),
            )
        for bad, line in [
            ([*rows[1][:4], "1", *rows[1][5:]], "金额冲突"),
            ([*rows[1][:6], 1234567890123456, "CNY"], "精度不可确认"),
        ]:
            with self.assertRaisesRegex(ValueError, line):
                exports.read(xlsx([header, bad]), month="2026-01")
        with self.assertRaisesRegex(ValueError, "多张卡"):
            exports.read(
                xlsx([*rows, [*rows[1][:5], "0022", *rows[1][6:]]]), month="2026-01"
            )
        with self.assertRaisesRegex(ValueError, "方向不明确"):
            exports.read("记账日,交易摘要,交易金额\n2026-01-01,虚构消费,5".encode())
        with self.assertRaisesRegex(ValueError, "PDF"):
            exports.read(b"%PDF-synthetic")
        with self.assertRaisesRegex(ValueError, "未识别"):
            exports.read("合成文档,没有明细".encode())
        raw = "记账日期,交易摘要,交易金额,借贷方向,币种\n2026-07-31,合成商店,11,D,USD\n2026-08-01,合成书店,9,D,USD\n"
        bill = exports.read(raw.encode(), month=MONTH)
        self.assertEqual(
            (bill.outside, len(bill.rows), bill.rows[0]["currency"]), (1, 1, "USD")
        )


class Ledger(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "blank.sqlite3"
        db.init(self.path)
        self.c = db.connect(self.path)
        self.addCleanup(self.c.close)
        with db.tx(self.c):
            db.setup(self.c, load(SAMPLES / "setup.json"))

    def apply(self, account, bill):
        with db.tx(self.c):
            return imports.apply(self.c, account, bill.checksum, bill.rows)

    def test_august_both_orders(self):
        for first in (False, True):
            out = self.root / str(first)
            result = run(out, card_first=first)
            m = result["month"]
            self.assertEqual(
                (m["status"], m["version"], m["issues"]), ("closed", 1, [])
            )
            self.assertEqual(m["categories_minor"]["日用品"], 6000)
            with closing(db.connect(out / "wealth.sqlite3", True)) as c:
                self.assertEqual(
                    dict(
                        c.execute(
                            "SELECT status,count(*) FROM evidence GROUP BY status"
                        )
                    ),
                    {"posted": 11, "duplicate": 4, "rejected": 1},
                )
                self.assertEqual(
                    c.execute(
                        "SELECT count(*) FROM audit WHERE action='channel_link'"
                    ).fetchone()[0],
                    3,
                )
                self.assertEqual(
                    c.execute(
                        """SELECT count(DISTINCT journal_id) FROM evidence WHERE external_id IN ('wechat:SYN-W2','wechat:SYN-W3')"""
                    ).fetchone()[0],
                    2,
                )
                self.assertEqual(
                    c.execute(
                        """SELECT count(*) FROM journal WHERE kind='expense'"""
                    ).fetchone()[0],
                    7,
                )
                for s in load(SAMPLES / "statements.json")["statements"]:
                    self.assertEqual(
                        m["accounts"][s["account"]]["balance_minor"], s["closing_minor"]
                    )
                self.assertEqual(reports.month_report(c, MONTH, 1), m)

    def test_ambiguous_and_overlapping_exports(self):
        wx = sample("wx")
        r = dict(
            wx.rows[1], network_id="", merchant_id="", external_id="wechat:SYN-AMB"
        )
        self.apply("wx", exports.Bill("wechat", "one", [r]))
        self.apply("wx", exports.Bill("wechat", "overlap", [dict(r, _line=12)]))
        self.apply("card", sample("card"))
        options = channel_match.candidates(self.c, r)
        self.assertEqual(len(options), 2)
        self.assertFalse(any(x["strong"] for x in options))
        with self.assertRaisesRegex(ValueError, "不能在钱包"), db.tx(self.c):
            imports.resolve(self.c, 1, "post", "虚构数据", {"kind": "expense"})
        with db.tx(self.c):
            imports.resolve(
                self.c,
                1,
                "duplicate",
                "虚构小票确认其中一个卡订单",
                {"target": options[0]["id"]},
            )
        self.assertEqual(len(channel_match.candidates(self.c, r)), 1)
        linked = self.c.execute(
            "SELECT journal_id FROM evidence WHERE external_id='wechat:SYN-AMB'"
        ).fetchall()
        self.assertEqual([x[0] for x in linked], [options[0]["journal"]] * 2)
        self.assertEqual(
            channel_match.candidates(self.c, dict(r, payment_method="某储蓄卡")), []
        )
        self.assertEqual(channel_match.candidates(self.c, dict(r, currency="USD")), [])

    def test_no_id_and_wrong_accounts(self):
        wallet = sample("wx")
        self.apply("wx", wallet)
        with self.assertRaisesRegex(ValueError, "另一账户"):
            self.apply("ali", wallet)
        bill = sample("card")
        with self.assertRaisesRegex(ValueError, "负债账户"):
            self.apply("wx", bill)
        row = dict(bill.rows[0], external_id="", ref="")
        self.assertEqual(
            self.apply("card", exports.Bill("card", "one", [row, dict(row, _line=99)]))[
                "counts"
            ],
            {"posted": 1, "review": 1},
        )
        self.assertEqual(
            self.apply(
                "card",
                exports.Bill(
                    "card",
                    "currency",
                    [dict(row, external_id="SYN-USD", currency="USD")],
                ),
            )["counts"],
            {"review": 1},
        )
        with self.assertRaisesRegex(ValueError, "负债账户"):
            self.apply(
                "wx",
                exports.Bill(
                    "wechat", "bad", [dict(sample("wx").rows[1], peer="bank")]
                ),
            )

    def test_web_file_preview_commit_and_tamper(self):
        origin = "http://127.0.0.1"
        with TestClient(
            create_app(self.path, "synthetic-test", workbench=True), base_url=origin
        ) as client:

            def hidden(html, key):
                return unescape(
                    re.search('name="' + key + '" value="([^"]*)"', html)[1]
                )

            def post(path, fields):
                return client.post(
                    path,
                    data=fields,
                    headers={"origin": origin},
                    follow_redirects=False,
                )

            self.assertEqual(
                post(
                    "/login",
                    {
                        "csrf": hidden(client.get("/login").text, "csrf"),
                        "token": "synthetic-test",
                    },
                ).status_code,
                303,
            )
            for account in ("wx", "ali", "card"):
                csrf = hidden(client.get("/workbench?month=" + MONTH).text, "csrf")
                data = {
                    "csrf": csrf,
                    "month": MONTH,
                    "profile": account,
                    "funding": METHOD if account != "card" else "",
                    "upload": base64.b64encode(
                        (SAMPLES / FILES[account]).read_bytes()
                    ).decode(),
                }
                before = self.c.execute("SELECT count(*) FROM evidence").fetchone()[0]
                page = post("/actions/preview", data)
                self.assertEqual(page.status_code, 200)
                self.assertIn(exports.NAMES[sample(account).source], page.text)
                if account == "card":
                    self.assertIn("关联到本批扣款的既有渠道凭证", page.text)
                    self.assertIn("wechat:SYN-W2", page.text)
                self.assertEqual(
                    before,
                    self.c.execute("SELECT count(*) FROM evidence").fetchone()[0],
                )
                data["proof"] = hidden(page.text, "proof")
                self.assertEqual(
                    post(
                        "/actions/commit", {**data, "funding": METHOD + "\n"}
                    ).status_code,
                    422,
                )
                self.assertEqual(
                    before,
                    self.c.execute("SELECT count(*) FROM evidence").fetchone()[0],
                )
                self.assertEqual(post("/actions/commit", data).status_code, 303)
            self.assertIn(
                "确认关联，不再记账", client.get("/workbench?month=" + MONTH).text
            )
