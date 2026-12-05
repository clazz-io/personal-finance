import calendar
import hashlib
import json
import os
import re
import sqlite3
import tempfile
from contextlib import closing, contextmanager
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo


def need(test, message):
    if not test:
        raise ValueError(message)


def now():
    return datetime.now(UTC).isoformat()


def day(value):
    need(
        isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value),
        "日期格式须为 YYYY-MM-DD",
    )
    return date.fromisoformat(value).isoformat()


def bounds(month):
    first = day(month + "-01")
    last = calendar.monthrange(int(first[:4]), int(first[5:7]))[1]
    return first, f"{month}-{last:02}"


def minor(value):
    try:
        x = Decimal(str(value))
        need(x.is_finite() and abs(x) <= Decimal(10000000000000), "金额超出范围")
        y = x * 100
        need(y == y.to_integral_value(), "金额超过分精度")
        return int(y)
    except InvalidOperation as e:
        raise ValueError("非法金额") from e


def packed(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def audit(c, action, details):
    c.execute(
        "INSERT INTO audit(action,details,at) VALUES(?,?,?)",
        (action, packed(details), now()),
    )


def connect(path, readonly=False):
    if not readonly:
        path = private_target(path)
        need(
            not path.is_symlink()
            and path.stat().st_uid == os.getuid()
            and not path.stat().st_mode & 0o077,
            "财务库须为私有普通文件",
        )
    mode = "ro" if readonly else "rw"
    c = sqlite3.connect(
        Path(path).resolve().as_uri() + "?mode=" + mode,
        uri=True,
        isolation_level=None,
        timeout=3,
    )
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    return c


@contextmanager
def tx(c):
    c.execute("BEGIN IMMEDIATE")
    try:
        yield
        c.commit()
    except BaseException:
        c.rollback()
        raise


def private_target(path):
    path = Path(path).absolute()
    parent = path.parent.resolve()
    need(
        not any((d / ".git").exists() for d in (parent, *parent.parents)),
        "账本及备份请放在 Git 仓库之外的私有目录",
    )
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    need(
        parent.stat().st_uid == os.getuid() and not parent.stat().st_mode & 0o077,
        "账本及备份目录须为当前用户所有，权限 0700",
    )
    return parent / path.name


def init(path, currency="CNY", timezone_name="Asia/Shanghai"):
    need(currency == "CNY", "首版仅支持 CNY")
    ZoneInfo(timezone_name)
    path = private_target(path)
    os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    try:
        c = connect(path)
        try:
            c.executescript(
                "BEGIN IMMEDIATE;\n"
                + Path(__file__).with_name("schema.sql").read_text()
                + "\n"
                + Path(__file__).with_name("migration2.sql").read_text()
                + "\n"
                + Path(__file__).with_name("migration3.sql").read_text()
            )
            c.executemany(
                "INSERT INTO config VALUES(?,?)",
                [("currency", currency), ("timezone", timezone_name)],
            )
            for k in ("income", "expense", "equity", "clearing", "transit"):
                c.execute(
                    "INSERT INTO account(id,kind,opening_day) VALUES(?,?,'0001-01-01')",
                    ("_" + k, k),
                )
            c.commit()
        finally:
            c.close()
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def writable(c, d):
    day(d)
    need(
        not c.execute(
            "SELECT 1 FROM closed WHERE month>=? AND active=1", (d[:7],)
        ).fetchone(),
        "期间已结或影响后续已结期间，需显式重开",
    )


def post(c, d, kind, lines, reference=None):
    writable(c, d)
    need(len(lines) >= 2 and sum(x[1] for x in lines) == 0, "分录须至少两行且借贷平衡")
    for account, amount, category, essential, member in lines:
        need(type(amount) is int and amount != 0, "分录金额须为非零整数分")
        acc = c.execute(
            "SELECT opening_day FROM account WHERE id=?", (account,)
        ).fetchone()
        need(acc and d >= acc[0], "未知账户或交易早于建账日")
    jid = c.execute(
        "INSERT INTO journal(day,kind,reference,created_at) VALUES(?,?,?,?)",
        (d, kind, reference, now()),
    ).lastrowid
    for account, amount, category, essential, member in lines:
        c.execute(
            "INSERT INTO posting(journal_id,account,amount,category,essential,member) VALUES(?,?,?,?,?,?)",
            (jid, account, amount, category, essential, member),
        )
    return jid


def line(a, n, category=None, essential=None, member="household"):
    return (a, n, category, essential, member)


def balance(c, a, d):
    return c.execute(
        "SELECT COALESCE(SUM(p.amount),0) FROM posting p JOIN journal j ON j.id=p.journal_id WHERE p.account=? AND j.day<=?",
        (a, d),
    ).fetchone()[0]


def account_add(c, a):
    d = day(a["opening_day"])
    writable(c, d)
    need(re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", a["id"]), "使用账户别名")
    need(a["kind"] in ("asset", "liability"), "账户类型错误")
    registered = c.execute(
        "SELECT value FROM config WHERE key='investment_accounts'"
    ).fetchone()
    need(
        not registered or a["id"] not in json.loads(registered[0]),
        "券商账户已由投资域覆盖",
    )
    need(not a.get("liquid") or a["kind"] == "asset", "流动储备限资产账户")
    c.execute(
        "INSERT INTO account VALUES(?,?,?,?,?)",
        (
            a["id"],
            a["kind"],
            d,
            bool(a.get("statement_required")),
            bool(a.get("liquid")),
        ),
    )
    n = a.get("opening_minor", 0)
    need(type(n) is int, "期初应为整数分")
    if n:
        signed = -n if a["kind"] == "liability" else n
        post(c, d, "opening", [line(a["id"], signed), line("_equity", -signed)])


def setup(c, obj):
    need(
        not c.execute("SELECT 1 FROM config WHERE key='setup'").fetchone(),
        "已完成初始设置",
    )
    brokers = obj.get("investment_accounts", [])
    need(
        isinstance(brokers, list)
        and all(isinstance(k, str) and k for k in brokers)
        and len(set(brokers)) == len(brokers),
        "投资账户别名重复或无效",
    )
    need(
        not set(brokers).intersection(a["id"] for a in obj["accounts"]),
        "同一经济账户不能由财务和投资重复登记",
    )
    for a in obj["accounts"]:
        account_add(c, a)
    for rule in obj.get("rules", []):
        c.execute(
            "INSERT INTO rule VALUES(:id,:priority,:pattern,:category,:essential,:version)",
            rule,
        )
    for b in obj.get("budgets", []):
        c.execute("INSERT INTO budget VALUES(:month,:category,:amount_minor)", b)
    for o in obj.get("obligations", []):
        c.execute(
            "INSERT INTO obligation VALUES(:id,:account,:amount_minor,:treatment,:due)",
            o,
        )
    for key, value in [
        ("setup", "1"),
        ("book_mode", "synthetic" if obj.get("synthetic") is True else "household"),
        ("investment_accounts", packed(obj.get("investment_accounts", []))),
    ]:
        c.execute("INSERT INTO config VALUES(?,?)", (key, value))
    audit(c, "setup", {"accounts": len(obj["accounts"])})


def backup(path, target):
    target = private_target(target)
    if target.exists() or target.is_symlink():
        raise FileExistsError(target)
    with (
        closing(connect(path, True)) as source,
        tempfile.NamedTemporaryFile(
            dir=target.parent, prefix=".wealth-backup-", delete=False
        ) as tmp,
    ):
        name = Path(tmp.name)
        try:
            with closing(sqlite3.connect(name)) as dest:
                source.backup(dest)
                need(
                    dest.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
                    and not dest.execute("PRAGMA foreign_key_check").fetchall()
                    and dest.execute(
                        "SELECT value FROM config WHERE key='currency'"
                    ).fetchone()
                    == ("CNY",)
                    and not dest.execute("""SELECT j.id FROM journal j LEFT JOIN posting p ON p.journal_id=j.id
                       GROUP BY j.id HAVING count(p.id)<2 OR sum(p.amount)<>0 LIMIT 1""").fetchone(),
                    "备份账本或分录完整性校验失败",
                )
                for body, checksum in dest.execute("SELECT payload,digest FROM closed"):
                    need(digest(body.encode()) == checksum, "冻结月报校验失败")
            os.fsync(tmp.fileno())
            os.link(
                name, target
            )  # Publish only a verified, complete copy; never replace.
        finally:
            name.unlink(missing_ok=True)


def migrate(path, target):
    with closing(connect(path, True)) as src:
        version = src.execute("PRAGMA user_version").fetchone()[0]
    if version == 3:
        return {"version": 3, "changed": False}
    need(version in (1, 2), "未知财务数据库版本")
    backup(path, target)
    with closing(connect(path)) as c, tx(c):
        need(c.execute("PRAGMA user_version").fetchone()[0] == version, "库版本已变更")
        for next_version in range(version + 1, 4):
            script = (
                Path(__file__).with_name(f"migration{next_version}.sql").read_text()
            )
            for stmt in script.split(";"):
                if stmt.strip():
                    c.execute(stmt)
    return {"version": 3, "changed": True}
