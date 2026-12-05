"""Extend the verified April synthetic fixture without rewriting its frozen report."""

import json
from pathlib import Path

from . import db, imports, reports, wealth

FIXTURES = Path(__file__).with_name("examples") / "synthetic"


def extend(c):
    april = reports.month_report(c, "2026-04", 1)
    db.need(
        april["input_digest"]
        and april["surplus_minor"] == 455000
        and wealth.overview(c, "2026-04-30")["net_asset_minor"] == 1595000,
        "期初必须为已验收的合成四月",
    )
    db.need(
        not c.execute("SELECT 1 FROM journal WHERE day>'2026-04-30'").fetchone(),
        "此操作仅适用于四月合成样本的新副本",
    )
    with db.tx(c):
        c.execute(
            "INSERT INTO obligation_dates VALUES('card-april','2026-04-30','2026-05-05')"
        )
        for m, end, owed, due, paid in [
            ("2026-05", "2026-05-31", 55000, "2026-06-05", "2026-06-05"),
            ("2026-06", "2026-06-30", 95000, "2026-07-05", None),
        ]:
            folder = FIXTURES / m
            for account in ("bank", "wallet", "card"):
                checksum, rows = imports.parse(folder / (account + ".csv"))
                result = imports.apply(c, account, checksum, rows)
                db.need(
                    len(rows) == result["counts"].get("posted", 0), "合成流水未全部确认"
                )
            c.execute("INSERT INTO budget VALUES(?,?,?)", (m, "食品", 50000))
            key = "信用卡-" + m
            c.execute(
                "INSERT INTO obligation VALUES(?, 'card', ?, 'reserve',?)",
                (key, owed, due),
            )
            c.execute("INSERT INTO obligation_dates VALUES(?,?,?)", (key, end, paid))
            reports.record_statements(
                c, json.loads((folder / "statements.json").read_text())
            )
            reports.close(c, m)
            wealth.ingest(c, json.loads((folder / "broker-end.json").read_text()))
        c.execute("INSERT INTO config VALUES('synthetic_quarter','2026-Q2')")
        db.need(reports.month_report(c, "2026-04", 1) == april, "四月冻结报告发生变化")
