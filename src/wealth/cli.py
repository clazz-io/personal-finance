import argparse
import csv
import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from zoneinfo import ZoneInfoNotFoundError

from . import channel_match, db, exports, imports, reports, settings, wealth

FIXTURES = Path(__file__).with_name("examples") / "synthetic" / "april"


def load(path):
    path = Path(path)
    db.need(path.stat().st_size <= 8_000_000, "输入超过大小限制")
    return json.loads(path.read_text(encoding="utf-8"))


def build_parser():
    root = argparse.ArgumentParser(
        prog="wealth", description="本地个人财务驾驶舱，金额参数以分为单位"
    )
    root_sub = root.add_subparsers(required=True)
    groups = {}

    def cmd(name, *options):
        names = name.split()
        sub = root_sub
        if len(names) == 2:
            if names[0] not in groups:
                groups[names[0]] = root_sub.add_parser(names[0]).add_subparsers(
                    required=True
                )
            sub = groups[names[0]]
        p = sub.add_parser(names[-1])
        p.set_defaults(action=name)
        if name != "demo":
            p.add_argument("--db", required=True)
        for opt in options:
            key = opt.strip("?").split("=")[0]
            default = opt.split("=", 1)[1] if "=" in opt else None
            numeric = key in {
                "id",
                "version",
                "minor",
                "monthly",
                "extra",
                "retained",
                "shock",
                "exposure",
                "port",
            }
            p.add_argument(
                "--" + key,
                required=("?" not in opt and default is None),
                default=default,
                type=int if numeric else str,
            )
        p.add_argument("--json", action="store_true")
        return p

    cmd("init", "currency=CNY", "timezone=Asia/Shanghai")
    cmd("setup", "from")
    cmd("account add", "file")
    cmd("opening set", "account", "minor")
    cmd("entry add", "account", "file")
    for action in ("commit", "preview"):
        cmd("import " + action, "profile", "file", "month?").add_argument(
            "--funding", action="append", default=[], metavar="付款方式=账户"
        )
    cmd("review list", "month?")
    cmd("review reclassify", "id", "category", "essential", "reason")
    cmd("review resolve", "id", "decision", "reason", "changes?")
    cmd("review accept-category", "month")
    cmd("rules preview", "file")
    cmd("budget set", "month", "category", "minor")
    cmd("valuation add", "file")
    cmd("obligation add", "file")
    cmd("reconcile", "statements?", "month?")
    cmd("close", "month")
    cmd("reopen", "month", "reason")
    cmd("report month", "month", "version?")
    cmd(
        "scenario run",
        "as-of",
        "monthly?",
        "extra=0",
        "retained=0",
        "shock?",
        "exposure?",
    )
    cmd("investment trust", "file", "public-key", "account")
    cmd("investment ingest", "file")
    cmd("report wealth", "as-of", "cutoff?")
    cmd("report bridge", "month", "cutoff?")
    cmd("migrate", "backup-to")
    cmd("web", "host=127.0.0.1", "port=8790").add_argument(
        "--workbench", action="store_true"
    )
    cmd("export month", "month", "to")
    cmd("backup", "to")
    cmd("restore", "to-new")
    demo_mode = cmd("demo", "out").add_mutually_exclusive_group()
    demo_mode.add_argument("--quarter", action="store_true")
    demo_mode.add_argument("--native-bills", action="store_true")
    return root


def run_db(c, a):
    action = a.action
    if action == "setup":
        db.setup(c, load(getattr(a, "from")))
    elif action == "account add":
        db.account_add(c, load(a.file))
    elif action == "opening set":
        acc = imports.lookup(c, a.account)
        db.need(
            acc
            and not c.execute(
                "SELECT 1 FROM posting WHERE account=?", (a.account,)
            ).fetchone(),
            "账户已有分录或不存在",
        )
        n = -a.minor if acc["kind"] == "liability" else a.minor
        db.post(
            c,
            acc["opening_day"],
            "opening",
            [db.line(a.account, n), db.line("_equity", -n)],
        )
    elif action == "entry add":
        entry = load(a.file)
        db.need(entry.get("external_id"), "手工录入需给定稳定的凭证别名 external_id")
        entry.setdefault("description", "手工录入")
        return imports.apply(
            c, a.account, db.digest(db.packed(entry).encode()), [entry]
        )
    elif action.startswith("import "):
        profile = a.profile
        if not imports.lookup(c, profile) and profile.endswith("-demo"):
            profile = profile.removesuffix("-demo")
        bindings = settings.profile(c, profile).get(
            "bindings", {}
        ) | exports.funding_map(a.funding)
        bill = exports.read_path(a.file, month=a.month, bindings=bindings, ledger=c)
        return {
            **imports.apply(c, profile, bill.checksum, bill.rows),
            "format": bill.source,
            "outside_month": bill.outside,
        }
    elif action == "review list":
        cond = " AND (day IS NULL OR substr(day,1,7)=?)" if a.month else ""
        result = []
        for r in c.execute(
            "SELECT id,profile,day,reason,line,payload FROM evidence WHERE status='review'"
            + cond,
            [a.month] if a.month else [],
        ):
            item = dict(r)
            data = json.loads(item.pop("payload"))
            if data.get("source"):
                item.update(
                    {
                        k: data.get(k, "")
                        for k in (
                            "description",
                            "external_id",
                            "payment_method",
                            "amount",
                            "currency",
                        )
                    }
                )
            if data.get("role") == "channel":
                item["candidates"] = channel_match.candidates(c, data)
            result.append(item)
        return result
    elif action == "review resolve":
        return imports.resolve(
            c, a.id, a.decision, a.reason, load(a.changes) if a.changes else {}
        )
    elif action == "review reclassify":
        return imports.reclassify(c, a.id, a.category, a.essential, a.reason)
    elif action == "review accept-category":
        r = reports.month_report(c, a.month, draft=True)
        db.writable(c, db.bounds(a.month)[0])
        db.audit(
            c,
            "accept_category",
            {
                "month": a.month,
                "expense_minor": r["categories_minor"].get("待分类支出", 0),
            },
        )
    elif action == "rules preview":
        category, essential, rule = imports.classify(c, load(a.file))
        return {"category": category, "essential": essential, "rule": rule}
    elif action == "budget set":
        reports.set_budget(c, a.month, a.category, a.minor)
    elif action == "valuation add":
        v = load(a.file)
        db.writable(c, v["day"])
        account = imports.lookup(c, v["account"])
        db.need(
            db.day(v["valid_until"]) >= v["day"]
            and type(v["amount_minor"]) is int
            and v["source"]
            and account
            and account["kind"] == "asset",
            "估值数据无效",
        )
        db.need(
            not c.execute(
                "SELECT liquid OR statement_required FROM account WHERE id=?",
                (v["account"],),
            ).fetchone()[0],
            "不能重估现金或账单账户",
        )
        c.execute(
            "INSERT INTO valuation VALUES(:account,:day,:amount_minor,:source,:valid_until)",
            v,
        )
    elif action == "obligation add":
        reports.add_obligation(c, load(a.file))
    elif action == "reconcile":
        db.need(bool(a.statements) != bool(a.month), "请选择一份对账单或一个月份")
        return (
            reports.record_statements(c, load(a.statements))
            if a.statements
            else reports.reconcile(c, a.month)
        )
    elif action == "close":
        return reports.close(c, a.month)
    elif action == "reopen":
        return reports.reopen(c, a.month, a.reason)
    elif action == "export month":
        import csv

        report = reports.month_report(c, a.month)
        with open(a.to, "x", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(
                ["月份", "类别", "实际支出（分）", "预算（分）", "剩余（分）"]
            )
            for cat, b in report["budgets"].items():
                label = (
                    "'" + cat
                    if cat.lstrip().startswith(("=", "+", "-", "@"))
                    or cat.startswith(("\t", "\r", "\n"))
                    else cat
                )
                writer.writerow(
                    [
                        report["month"],
                        label,
                        b["actual_minor"],
                        b["limit_minor"],
                        b["remaining_minor"],
                    ]
                )
        return {"exported": True}
    elif action == "report month":
        return reports.month_report(c, a.month, a.version)
    elif action == "scenario run":
        return wealth.scenario(
            c, a.as_of, a.monthly, a.extra, a.retained, a.shock, a.exposure
        )
    elif action in ("investment trust", "investment ingest"):
        from . import trust

        obj = load(a.file)
        if action == "investment trust":
            return trust.enroll(c, obj, getattr(a, "public_key"), a.account)
        if "contract" in obj:
            return trust.ingest(c, obj)
        return wealth.ingest(c, obj)
    elif action == "report wealth":
        return wealth.overview(c, a.as_of, a.cutoff)
    elif action == "report bridge":
        return wealth.bridge(c, a.month, a.cutoff)
    else:
        raise ValueError("未知命令")
    return {"ok": True}


def demo(target):
    out = Path(target)
    out.mkdir(mode=0o700, parents=True, exist_ok=False)
    path = out / "wealth.sqlite3"
    db.init(path)
    with closing(db.connect(path)) as c:
        with db.tx(c):
            db.setup(c, load(FIXTURES / "setup.json"))
        for account in ("bank", "wallet", "card"):
            with db.tx(c):
                imports.apply(c, account, *imports.parse(FIXTURES / (account + ".csv")))
        with db.tx(c):
            reports.record_statements(c, load(FIXTURES / "statements.json"))
            report = reports.close(c, "2026-04")
        with db.tx(c):
            for name in ("broker-start.json", "broker-end.json"):
                wealth.ingest(c, load(FIXTURES / name))
        result = {
            "synthetic": True,
            "month": report,
            "wealth": wealth.overview(c, "2026-04-30"),
            "bridge": wealth.bridge(c, "2026-04"),
            "safety": wealth.scenario(c, "2026-04-30", 345000, 0, 0),
            "stress": wealth.scenario(c, "2026-04-30", 345000, 55000, 0, 20, 300000),
        }
    expected = load(FIXTURES / "expected.json")
    for group, values in expected.items():
        for key, expected_value in values.items():
            db.need(
                result[group][key] == expected_value, f"合成验收不符：{group}.{key}"
            )
    result["checks"] = {
        "expected_fields": sum(map(len, expected.values())),
        "passed": True,
    }
    (out / "report.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
    return result


def execute(a):
    if a.action == "demo":
        if a.native_bills:
            from .native_demo import run

            return run(a.out)
        result = demo(a.out)
        if a.quarter:
            from .insights import period
            from .quarter import extend

            with closing(db.connect(Path(a.out) / "wealth.sqlite3")) as c:
                extend(c)
                result["quarter"] = period(c, "2026-06-30")
            (Path(a.out) / "report.json").write_text(
                json.dumps(result, ensure_ascii=False, indent=2)
            )
        return result
    if a.action == "web":
        from .web import serve

        serve(a.db, a.host, a.port, workbench=a.workbench)
        return {"stopped": True}
    if a.action == "migrate":
        return db.migrate(a.db, a.backup_to)
    if a.action == "init":
        db.init(a.db, a.currency, a.timezone)
        return {"ok": True}
    if a.action in ("backup", "restore"):
        db.backup(a.db, a.to if a.action == "backup" else a.to_new)
        return {"verified": True}
    readonly = a.action in (
        "export month",
        "report month",
        "report wealth",
        "report bridge",
        "rules preview",
        "review list",
        "scenario run",
        "import preview",
    ) or (a.action == "reconcile" and a.month)
    with closing(db.connect(a.db, readonly)) as c:
        if a.action == "import preview":
            with closing(sqlite3.connect(":memory:", isolation_level=None)) as preview:
                c.backup(preview)
                preview.row_factory = sqlite3.Row
                preview.execute("PRAGMA foreign_keys=ON")
                with db.tx(preview):
                    result = run_db(preview, a)
                return {**result, "preview": True}
        if readonly:
            c.execute("BEGIN")
            return run_db(c, a)
        with db.tx(c):
            return run_db(c, a)


def main(argv=None):
    os.umask(0o077)
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:2] == ["close", "reopen"]:
        args = ["reopen", *args[2:]]
    a = build_parser().parse_args(args)
    try:
        result = execute(a)
        print(json.dumps(result, ensure_ascii=False, indent=None if a.json else 2))
        return 0
    except (
        csv.Error,
        ValueError,
        KeyError,
        TypeError,
        sqlite3.Error,
        OSError,
        ZoneInfoNotFoundError,
    ) as e:
        print(
            str(e) if isinstance(e, ValueError) else f"操作失败：{type(e).__name__}",
            file=sys.stderr,
        )
        return (
            3
            if a.action == "close"
            else 4
            if isinstance(e, (sqlite3.OperationalError, FileExistsError))
            else 2
        )
