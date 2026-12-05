"""Exercise two independent installed CLIs and two disposable synthetic SQLite stores."""

import argparse
import csv
import json
import os
import sqlite3
import subprocess
import tempfile
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


def run(ledger, wealth, root):
    bank = root / "family.sqlite3"
    broker = root / "securities.sqlite3"
    alias = "securities-demo"
    upstream = "SYNTHETIC-UPSTREAM"

    def write(name, data):
        file = root / name
        file.write_text(json.dumps(data, ensure_ascii=False))
        return file

    def table(name, rows):
        file = root / name
        with file.open("w", newline="", encoding="utf-8-sig") as f:
            csv.writer(f).writerows(rows)
        return file

    def cmd(exe, *args, fail=False):
        result = subprocess.run(
            [str(exe), *map(str, args)], capture_output=True, text=True
        )
        if (result.returncode != 0) != fail:
            raise AssertionError(
                f"{args[0]} exit={result.returncode}: {result.stderr[:300]}"
            )
        return result.stdout

    def family(*args, fail=False):
        s = cmd(wealth, *args, "--db", bank, fail=fail)
        return json.loads(s) if not fail else None

    def producer(*args):
        cmd(ledger, *args, "--db", broker)

    key = Ed25519PrivateKey.generate()
    private = root / "demo-signing.pem"
    with os.fdopen(
        os.open(private, os.O_WRONLY | os.O_EXCL | os.O_CREAT, 0o600), "wb"
    ) as f:
        f.write(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
    public = root / "demo-public.pem"
    public.write_bytes(
        key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    producer("init")
    family("init")
    setup = write(
        "family.json",
        {
            "accounts": [
                dict(
                    id="bank",
                    kind="asset",
                    liquid=True,
                    statement_required=True,
                    opening_day="2026-03-31",
                    opening_minor=100000,
                )
            ]
        },
    )
    family("setup", "--from", setup)

    def mark(day, mv, cash, currency="CNY"):
        holdings = table(
            "positions.csv",
            [
                [
                    "证券名称",
                    "证券代码",
                    "可用数量",
                    "当前数量",
                    "成本价",
                    "市值价",
                    "市值",
                    "融资负债数量",
                    "融资负债金额",
                    "市场",
                    "股东账号",
                ],
                [
                    "虚构公司",
                    "600099",
                    "10",
                    "10",
                    "20",
                    str(mv / 10),
                    str(mv),
                    "0",
                    "0",
                    "上海",
                    "SYNTHETIC",
                ],
            ],
        )
        summary = write(
            "valuation.json",
            dict(
                net_asset=cash + mv - 50,
                cash=cash,
                debt=50,
                stock_market_value=mv,
                maintenance_ratio="2",
                state_verified=True,
                currency=currency,
                valuation_at=day + "T15:00:00+08:00",
            ),
        )
        producer(
            "import-holdings",
            "--account",
            upstream,
            "--broker",
            "gf",
            "--file",
            holdings,
            "--summary",
            summary,
            "--as-of",
            day,
        )

    def export(day):
        file = root / (day + ".json")
        producer(
            "export-wealth",
            "--account",
            upstream,
            "--alias",
            alias,
            "--as-of",
            day,
            "--signing-key",
            private,
            "--out",
            file,
        )
        return file

    mark("2026-03-31", 250, 80)
    opening = export("2026-03-31")
    family("investment", "ingest", "--file", opening, fail=True)
    family(
        "investment",
        "trust",
        "--file",
        opening,
        "--public-key",
        public,
        "--account",
        alias,
    )
    assert family("investment", "ingest", "--file", opening)["reused"]
    assert (
        family("report", "wealth", "--as-of", "2026-03-31")["net_asset_minor"] == 128000
    )
    # Real statement importer books source events only in the securities ledger.
    ev = table(
        "events.csv",
        [
            [
                "发生日期",
                "发生时间",
                "业务名称",
                "证券代码",
                "证券名称",
                "发生数量",
                "发生金额",
                "每股红利",
                "送股比例",
                "流水号",
                "资金账号",
                "导出说明",
            ],
            [
                "2026-04-05",
                "09:00:00",
                "银行转证券",
                "",
                "",
                "",
                "100",
                "",
                "",
                "SYN-F",
                "SYN",
                "synthetic",
            ],
            [
                "2026-04-10",
                "09:00:00",
                "红利入账",
                "600099",
                "虚构公司",
                "",
                "5",
                "",
                "",
                "SYN-D",
                "SYN",
                "synthetic",
            ],
            [
                "2026-04-20",
                "09:00:00",
                "融资利息",
                "",
                "",
                "",
                "-2",
                "",
                "",
                "SYN-I",
                "SYN",
                "synthetic",
            ],
        ],
    )
    producer("import-statement", "--account", upstream, "--broker", "gf", "--file", ev)
    with sqlite3.connect(broker) as c:
        flows = {
            k: float(v)
            for k, v in c.execute("SELECT event_type,amount FROM cash_events")
        }
        dividend = float(
            c.execute(
                "SELECT cash_amount FROM corporate_actions WHERE action_type='cash_dividend'"
            ).fetchone()[0]
        )
        assert (
            flows == {"external_deposit": 100, "financing_interest": -2}
            and dividend == 5
        )
    mark("2026-04-30", 270, int(80 + sum(flows.values()) + dividend))
    ending = export("2026-04-30")
    envelope = json.loads(ending.read_text())
    assert upstream not in ending.read_text()
    bad = {**envelope, "snapshot": {**envelope["snapshot"], "cash_minor": 1}}
    family("investment", "ingest", "--file", write("invalid.json", bad), fail=True)
    family("investment", "ingest", "--file", ending)
    personal = table(
        "bank.csv",
        [
            [
                "booked_on",
                "currency",
                "description",
                "amount",
                "kind",
                "external_id",
                "ref",
                "category",
                "essential",
            ],
            ["2026-04-02", "CNY", "合成工资", "300", "income", "SYN-S", "", "工资", ""],
            [
                "2026-04-03",
                "CNY",
                "合成食品",
                "-20",
                "expense",
                "SYN-E",
                "",
                "食品",
                "1",
            ],
            [
                "2026-04-05",
                "CNY",
                "合成银证转出",
                "-100",
                "broker_transfer",
                "SYN-F",
                "SYN-F",
                "",
                "",
            ],
        ],
    )
    family("import", "commit", "--profile", "bank", "--file", personal)
    family(
        "reconcile",
        "--statements",
        write(
            "statements.json",
            {
                "statements": [
                    dict(
                        account="bank",
                        start="2026-04-01",
                        end="2026-04-30",
                        opening_minor=100000,
                        closing_minor=118000,
                    )
                ],
                "confirmations": [
                    dict(
                        kind="broker_received",
                        reference="SYN-F",
                        day="2026-04-05",
                        amount_minor=10000,
                        basis="合成券商入账回执",
                    )
                ],
            },
        ),
    )
    report = family("close", "--month", "2026-04")
    assert (
        report["income_minor"],
        report["expense_minor"],
        report["surplus_minor"],
    ) == (30000, 2000, 28000)
    v = family("report", "wealth", "--as-of", "2026-04-30")
    assert (v["assets_minor"], v["liabilities_minor"], v["net_asset_minor"]) == (
        163300,
        5000,
        158300,
    )
    b = family("report", "bridge", "--month", "2026-04")
    assert (
        b["broker_transfer_minor"],
        b["investment_change_ex_flow_minor"],
        b["unexplained_minor"],
    ) == (10000, 2300, 0)
    stale = export("2026-05-01")
    assert (
        "stale_valuation" in json.loads(stale.read_text())["snapshot"]["reason_codes"]
    )
    family("investment", "ingest", "--file", stale)
    assert (
        family("report", "wealth", "--as-of", "2026-05-01")["net_asset_minor"] is None
    )
    mark("2026-05-31", 270, 183, "USD")
    foreign = export("2026-05-31")
    family("investment", "ingest", "--file", foreign)
    assert json.loads(foreign.read_text())["snapshot"]["net_asset_minor"] is None
    print(
        "PASS: two synthetic databases, signed source, replay, tamper rejection, gross 1633, debt 50, net 1583, investment change 23, residual 0, stale and FX degraded."
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--ledger", required=True)
    parser.add_argument("--wealth", required=True)
    a = parser.parse_args()
    with tempfile.TemporaryDirectory() as root:
        run(a.ledger, a.wealth, Path(root))
