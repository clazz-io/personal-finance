"""Investment snapshot v1. Only consumer-owned SQLite and explicit files are used."""

import json
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

from . import db, reports

FIELDS = {
    "schema_version",
    "source",
    "account_ref",
    "as_of",
    "known_at",
    "revision",
    "currency",
    "mode",
    "cash_minor",
    "securities_market_value_minor",
    "debt_minor",
    "net_asset_minor",
    "quality",
    "reason_codes",
}
MONEY = ("cash_minor", "securities_market_value_minor", "debt_minor", "net_asset_minor")


def instant(value):
    stamp = datetime.fromisoformat(value)
    db.need(stamp.tzinfo is not None, "时间必须带时区")
    return stamp.astimezone(UTC).isoformat(timespec="microseconds")


def expected(c):
    row = c.execute(
        "SELECT value FROM config WHERE key='investment_accounts'"
    ).fetchone()
    return json.loads(row[0]) if row else []


def ingest(c, s):
    mode = c.execute("SELECT value FROM config WHERE key='book_mode'").fetchone()
    db.need(
        mode
        and mode[0] == "synthetic"
        and s.get("source") == "investment-system.synthetic"
        and not c.execute(
            "SELECT 1 FROM config WHERE key=?", ("trust:" + str(s.get("account_ref")),)
        ).fetchone(),
        "未受信的快照：真实家庭账本仅接收绑定来源的签名文件",
    )
    return store_snapshot(c, s)


def store_snapshot(c, s):
    db.need(
        set(s) == FIELDS
        and type(s["schema_version"]) is int
        and s["schema_version"] == 1,
        "未知快照版本或字段",
    )
    db.need(
        s["account_ref"] in expected(c)
        and s["source"] in ("investment-system.synthetic", "investment-system.local"),
        "未登记账户或未受信的合成来源",
    )
    db.need(
        (
            s["currency"] == "CNY"
            or (s["source"] == "investment-system.local" and s["mode"] == "unavailable")
        )
        and type(s["revision"]) is int
        and s["revision"] > 0,
        "币种或修订号错误",
    )
    db.day(s["as_of"])
    known = instant(s["known_at"])
    db.need(
        s["quality"] in ("complete", "partial", "stale", "unavailable")
        and isinstance(s["reason_codes"], list)
        and all(isinstance(x, str) for x in s["reason_codes"]),
        "质量字段无效",
    )
    m = s["mode"]
    if m == "components":
        db.need(
            all(type(s[k]) is int for k in MONEY) and min(s[k] for k in MONEY[:3]) >= 0,
            "拆分金额不完整",
        )
        db.need(
            s[MONEY[0]] + s[MONEY[1]] - s[MONEY[2]] == s[MONEY[3]], "券商毛额与净值不符"
        )
    elif m == "nav_only":
        db.need(
            all(s[k] is None for k in MONEY[:3]) and type(s[MONEY[3]]) is int,
            "净值模式禁止拆分",
        )
    else:
        db.need(
            m == "unavailable"
            and all(s[k] is None for k in MONEY)
            and s["quality"] == "unavailable",
            "缺失模式无效",
        )
    db.need(s["quality"] == "complete" or s["reason_codes"], "降级需记录原因")
    db.need(all(s[k] is None or abs(s[k]) <= 10**15 for k in MONEY), "快照金额超出范围")
    key = (s["account_ref"], s["as_of"], s["revision"])
    h = db.digest(db.packed(s).encode())
    existing = c.execute(
        "SELECT digest FROM snapshot WHERE account=? AND day=? AND revision=?", key
    ).fetchone()
    if existing:
        db.need(existing[0] == h, "同一修订内容冲突")
        return {"reused": True, "digest": h}
    c.execute(
        "INSERT INTO snapshot VALUES(?,?,?,?,?,?,?)",
        (*key, known, instant(db.now()), h, db.packed(s)),
    )
    return {"reused": False, "digest": h}


def overview(c, as_of, cutoff=None):
    db.day(as_of)
    cutoff = instant(cutoff or db.now())
    local = reports.balances(c, as_of)
    issues = []
    complete = True
    revaluation = 0
    for account in list(local):
        v = c.execute(
            "SELECT * FROM valuation WHERE account=? AND day<=? ORDER BY day DESC LIMIT 1",
            (account, as_of),
        ).fetchone()
        if v:
            revaluation += v["amount"] - local[account]
            local[account] = v["amount"]
            if v["valid_until"] < as_of:
                issues.append(f"{account} 估值已过期")
                complete = False
    for t in c.execute(
        """SELECT r.ref,min(j.day) AS first_day,sum(r.amount) residual FROM relation r JOIN journal j ON j.id=r.journal_id
                        WHERE r.kind='transfer' AND j.day<=? GROUP BY r.ref HAVING residual<>0""",
        (as_of,),
    ):
        if not c.execute(
            "SELECT 1 FROM confirmation WHERE kind='in_transit' AND ref=? AND day BETWEEN ? AND ? AND amount=?",
            (t["ref"], t["first_day"], as_of, -t["residual"]),
        ).fetchone():
            issues.append("互转在途未确认：" + t["ref"])
            complete = False
    missing = c.execute(
        """SELECT DISTINCT j.reference FROM journal j JOIN posting p ON p.journal_id=j.id AND p.account='_clearing'
      WHERE j.day<=? AND NOT EXISTS(SELECT 1 FROM confirmation t WHERE t.kind='broker_received' AND t.ref=j.reference AND t.day BETWEEN j.day AND ? AND t.amount=ABS(p.amount))""",
        (as_of, as_of),
    ).fetchall()
    for row in missing:
        issues.append("银证划拨缺到账依据：" + str(row[0]))
        complete = False
    assets = sum(max(n, 0) for n in local.values())
    debt = sum(max(-n, 0) for n in local.values())
    subtotal = assets - debt
    nav = subtotal
    holdings = {}
    gross = True
    broker_cash = 0
    securities = 0
    broker_debt = 0
    registered = expected(c)
    if reports.missing_broker_account(c, as_of, registered):
        issues.append("已发生银证划拨，缺证券账户登记及估值")
        complete = gross = False
    for account in registered:
        row = c.execute(
            """SELECT * FROM snapshot WHERE account=? AND day<=? AND known<=? AND received<=?
                        ORDER BY day DESC,revision DESC LIMIT 1""",
            (account, as_of, cutoff, cutoff),
        ).fetchone()
        snap = json.loads(row["body"]) if row else None
        holdings[account] = {"snapshot": snap, "digest": row["digest"] if row else None}
        if row and snap and snap["source"] == "investment-system.local":
            evidence = c.execute(
                "SELECT json_extract(details,'$.envelope.valuation_at') FROM audit WHERE action='verified_envelope' AND json_extract(details,'$.digest')=?",
                (row["digest"],),
            ).fetchone()
            holdings[account]["valuation_at"] = evidence[0] if evidence else None
        book = c.execute("SELECT value FROM config WHERE key='book_mode'").fetchone()
        synthetic_ok = bool(book and book[0] == "synthetic")
        if (
            (
                snap
                and snap["source"] == "investment-system.synthetic"
                and not synthetic_ok
            )
            or not snap
            or snap["as_of"] != as_of
            or snap["quality"] != "complete"
            or snap["mode"] == "unavailable"
        ):
            issues.append(
                account
                + " "
                + ("缺少投资快照" if not snap else "快照过期、缺失或未经完整核实")
            )
            complete = gross = False
            continue
        nav += snap["net_asset_minor"]
        if snap["mode"] == "nav_only":
            issues.append(account + " 缺投资拆分")
            gross = False
        else:
            broker_cash += snap["cash_minor"]
            securities += snap["securities_market_value_minor"]
            broker_debt += snap["debt_minor"]
            assets += snap["cash_minor"] + snap["securities_market_value_minor"]
            debt += snap["debt_minor"]
    check = reports.reconcile(c, as_of[:7], as_of)
    # Opening-day statements are represented by the verified opening entries.
    month_end = db.bounds(as_of[:7])[1]
    starts = [
        r[0]
        for r in c.execute(
            "SELECT opening_day FROM account WHERE statement_required=1 AND opening_day<=?",
            (as_of,),
        )
    ]
    opening_only = (
        bool(starts)
        and all(d == as_of for d in starts)
        and not c.execute(
            "SELECT 1 FROM journal WHERE day<=? AND kind<>'opening' LIMIT 1", (as_of,)
        ).fetchone()
    )
    if not opening_only and (month_end != as_of or check["issues"]):
        complete = False
        issues.append("财务账户未完成截止日对账")
    gross_ready = gross and complete
    return {
        "as_of": as_of,
        "currency": "CNY",
        "coverage": "partial"
        if not complete
        else "net_only"
        if not gross
        else "complete",
        "issues": issues,
        "local_balances_minor": local,
        "local_net_minor": subtotal,
        "revaluation_minor": revaluation,
        "net_asset_minor": nav if complete else None,
        "covered_subtotal_minor": nav,
        "assets_minor": assets if gross_ready else None,
        "liabilities_minor": debt if gross_ready else None,
        "debt_ratio_pct": reports.ratio(debt, assets, 100) if gross_ready else None,
        "securities_minor": securities if gross_ready else None,
        "broker_debt_minor": broker_debt if gross_ready else None,
        "broker_cash_minor": broker_cash if gross_ready else None,
        "accounts": holdings,
    }


def bridge(c, month, cutoff=None, *, as_of=None):
    start, end = db.bounds(month)
    prev = (date.fromisoformat(start) - timedelta(days=1)).isoformat()
    if as_of is not None:
        db.need(start <= db.day(as_of) <= end, "截止日与月份不符")
        end = as_of
    opening = overview(c, prev, cutoff)
    closing = overview(c, end, cutoff)
    r = reports.month_report(c, month, as_of=end)
    flow = c.execute(
        """SELECT COALESCE(SUM(p.amount),0) FROM posting p JOIN journal j ON j.id=p.journal_id
         WHERE account='_clearing' AND j.day BETWEEN ? AND ?""",
        (start, end),
    ).fetchone()[0]
    initial_equity = -reports.opening_amount(c, "_equity", start, end)
    change = invest = residual = revaluation = None
    if (
        opening["net_asset_minor"] is not None
        and closing["net_asset_minor"] is not None
    ):
        change = closing["net_asset_minor"] - opening["net_asset_minor"]

        def investment(v):
            return sum(a["snapshot"]["net_asset_minor"] for a in v["accounts"].values())

        invest = investment(closing) - investment(opening) - flow
        revaluation = closing["revaluation_minor"] - opening["revaluation_minor"]
        residual = (
            change
            - r["surplus_minor"]
            - invest
            - r["investment_income_minor"]
            - revaluation
            - initial_equity
        )
    return {
        "month": month,
        "net_change_minor": change,
        "opening_equity_minor": initial_equity,
        "broker_transfer_minor": flow,
        "investment_change_ex_flow_minor": invest,
        "surplus_minor": r["surplus_minor"],
        "direct_investment_income_minor": r["investment_income_minor"],
        "revaluation_change_minor": revaluation,
        "unexplained_minor": residual,
    }


def scenario(c, as_of, monthly, extra, retained, shock=None, exposure=None):
    result = reports.reserve(c, as_of, monthly, extra, retained)
    if shock is not None:
        db.need(
            0 <= shock <= 100 and (exposure is None or exposure >= 0),
            "情景跌幅或暴露无效",
        )
        v = overview(c, as_of)
        total = v["securities_minor"]
        if total is None or exposure is None:
            result["shock"] = {
                "loss_minor": None,
                "reason": "缺可信证券拆分或未指定受冲击暴露",
            }
        else:
            db.need(exposure <= total, "假设暴露超过证券市值")
            loss = int(
                (Decimal(exposure) * shock / 100).quantize(1, rounding=ROUND_HALF_UP)
            )
            result["shock"] = {
                "loss_minor": loss,
                "household_net_after_minor": v["net_asset_minor"] - loss,
                "broker_net_after_minor": v["net_asset_minor"]
                - v["local_net_minor"]
                - loss,
                "financing_to_securities_pct": reports.ratio(
                    v["broker_debt_minor"], total - loss, 100
                ),
            }
    return result
