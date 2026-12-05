"""Reproduce the August acceptance case using only the bundled fictional statements."""

import json
from pathlib import Path

from . import db
from .cli import FIXTURES, build_parser, execute, load

SAMPLES = FIXTURES.parent / "native-august"
FILES = {
    "wx": "wechat.xlsx",
    "ali": "alipay.csv",
    "card": "card.csv",
    "bank": "bank.csv",
}
METHOD = "合成银行信用卡(1234)=card"
MONTH = "2026-08"


def run(target, *, card_first=False):
    out = Path(target)
    out.mkdir(mode=0o700, parents=True, exist_ok=False)
    parser = build_parser()
    path = out / "wealth.sqlite3"

    def cli(*args):
        return execute(parser.parse_args([*map(str, args), "--db", str(path)]))

    def resolve(row, decision, reason, changes):
        changefile = out / f"synthetic-review-{row['id']}.json"
        changefile.write_text(json.dumps(changes, ensure_ascii=False), encoding="utf-8")
        return cli(
            "review",
            "resolve",
            "--id",
            row["id"],
            "--decision",
            decision,
            "--reason",
            reason,
            "--changes",
            changefile,
        )

    def repayment():
        row = next(
            x for x in cli("review", "list", "--month", MONTH) if x["profile"] == "card"
        )
        resolve(
            row,
            "post",
            "合成银行回执 SYN-PAY-AUG，8 月 15 日转账还卡",
            {"kind": "card_payment", "ref": "SYN-PAY-AUG", "peer": "bank"},
        )

    cli("init")
    cli("setup", "--from", SAMPLES / "setup.json")
    order = (
        ("card", "bank", "ali", "wx") if card_first else ("wx", "ali", "bank", "card")
    )
    for account in order:
        args = [
            "--profile",
            account,
            "--month",
            MONTH,
            "--file",
            SAMPLES / FILES[account],
        ]
        if account in {"wx", "ali"}:
            args.extend(("--funding", METHOD))
        preview = cli("import", "preview", *args)
        commit = cli("import", "commit", *args)
        db.need(
            preview["counts"] == commit["counts"] and not commit["reused"],
            "合成预览差异",
        )
        db.need(cli("import", "commit", *args)["reused"], "合成文件重复导入差异")
        if card_first and account == "card":
            repayment()
    cli("reconcile", "--statements", SAMPLES / "statements.json")
    try:
        cli("close", "--month", MONTH)
    except ValueError as exc:
        db.need("待审凭证" in str(exc), "待审月结检查异常")
    else:
        raise ValueError("合成待审凭证未阻止结账")
    if not card_first:
        repayment()
    pending = cli("review", "list", "--month", MONTH)
    db.need(len(pending) == 1 and pending[0]["profile"] == "ali", "合成弱匹配队列不符")
    row = pending[0]
    matches = row["candidates"]
    db.need(
        len(matches) == 1
        and matches[0]["description"] == "支付宝-合成书店"
        and not matches[0]["strong"],
        "合成扣款候选不符",
    )
    resolve(
        row,
        "duplicate",
        "虚构书店小票 SYN-RECEIPT-8 同时载明钱包订单 SYN-A1 与卡流水 SYN-C4",
        {"target": matches[0]["id"]},
    )
    reconciliation = cli("reconcile", "--month", MONTH)
    db.need(
        not reconciliation["issues"] and len(reconciliation["accounts"]) == 4,
        "合成对账不平",
    )
    report = cli("close", "--month", MONTH)
    for key, amount in load(SAMPLES / "expected.json").items():
        db.need(report[key] == amount, f"合成月报不符：{key}")
    result = {
        "synthetic": True,
        "month": report,
        "reconciliation": reconciliation,
        "checks": {"passed": True, "order": list(order), "pending_blocked_close": True},
    }
    (out / "report.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return result
