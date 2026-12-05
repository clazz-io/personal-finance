"""Account source settings and human-approved merchant rules in the local ledger."""

import json

from . import db


def get(c, key, default=None):
    row = c.execute("SELECT value FROM config WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def put(c, key, value):
    c.execute(
        "INSERT INTO config VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, db.packed(value)),
    )


def profile(c, account):
    return get(c, "profile:" + account, {})


def set_profile(c, account, owner, source, bindings):
    target = c.execute("SELECT kind FROM account WHERE id=?", (account,)).fetchone()
    db.need(target and owner.strip() and len(owner) <= 80, "账户或资金归属无效")
    db.need(
        source in ("wechat", "alipay", "debit", "card", "generic")
        and (
            source == "generic"
            or target[0] == ("liability" if source == "card" else "asset")
        ),
        "来源与账户类型不符",
    )
    for method, peer in bindings.items():
        row = c.execute("SELECT kind FROM account WHERE id=?", (peer,)).fetchone()
        db.need(
            source in ("wechat", "alipay")
            and peer != account
            and row
            and row[0] in ("asset", "liability"),
            "请先建立扣款账户",
        )
        if "信用卡" in method:
            db.need(row[0] == "liability", "信用卡须绑定负债账户")
        if "储蓄卡" in method or "借记卡" in method:
            db.need(row[0] == "asset", "储蓄卡须绑定资产账户")
    put(
        c,
        "profile:" + account,
        {"owner": owner.strip(), "source": source, "bindings": bindings},
    )
    db.audit(c, "profile_changed", {"account": account, "source": source})


def propose(c, journal, category, essential):
    row = c.execute(
        "SELECT payload FROM evidence WHERE journal_id=? AND status='posted' LIMIT 1",
        (journal,),
    ).fetchone()
    if row and essential in ("0", "1", 0, 1):
        original = json.loads(row[0])
        pattern = (
            original.get("merchant") or original.get("description") or ""
        ).strip()
        if 2 <= len(pattern) <= 120:
            key = "proposal:" + db.digest(pattern.encode())[:24]
            put(
                c,
                key,
                {"pattern": pattern, "category": category, "essential": int(essential)},
            )


def maintain_rule(c, ident, pattern, category, essential, priority):
    db.need(
        2 <= len(pattern.strip()) <= 120
        and category.strip()
        and essential in ("0", "1")
        and 0 <= priority <= 10000,
        "规则字段无效",
    )
    if ident.startswith("proposal:"):
        db.need(get(c, ident), "建议已处理")
        c.execute("DELETE FROM config WHERE key=?", (ident,))
        ident = "custom-" + ident.split(":")[1]
    elif ident:
        db.need(
            c.execute("SELECT 1 FROM rule WHERE id=?", (ident,)).fetchone(), "未知规则"
        )
    else:
        ident = "custom-" + db.digest(pattern.strip().encode())[:24]
    c.execute(
        """INSERT INTO rule VALUES(?,?,?,?,?,1) ON CONFLICT(id) DO UPDATE SET
        priority=excluded.priority,pattern=excluded.pattern,category=excluded.category,
        essential=excluded.essential,version=rule.version+1""",
        (ident, priority, pattern.strip(), category.strip(), int(essential)),
    )
    c.execute("DELETE FROM config WHERE key=?", ("disabled_rule:" + ident,))
    db.audit(
        c,
        "rule_saved",
        dict(c.execute("SELECT * FROM rule WHERE id=?", (ident,)).fetchone()),
    )
