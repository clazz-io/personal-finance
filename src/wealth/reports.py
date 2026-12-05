import json
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from .db import audit, balance, bounds, day, digest, need, now, packed, writable


def ratio(n, d, scale=1):
    if d <= 0:
        return None
    return str(
        (Decimal(n) * scale / Decimal(d)).quantize(
            Decimal(".01"), rounding=ROUND_HALF_UP
        )
    )


def balances(c, as_of):
    day(as_of)
    return {
        a["id"]: balance(c, a["id"], as_of)
        for a in c.execute(
            "SELECT * FROM account WHERE opening_day<=? AND kind IN ('asset','liability','transit')",
            (as_of,),
        )
    }


def record_statements(c, obj):
    months = set()
    for s in obj["statements"]:
        start, end = day(s["start"]), day(s["end"])
        need(start <= end and start[:7] == end[:7], "账单应为月内连续区间")
        need(
            all(type(s[k]) is int for k in ("opening_minor", "closing_minor")),
            "账单须为整数分",
        )
        writable(c, start)
        c.execute(
            "INSERT OR REPLACE INTO statement VALUES(?,?,?,?,?)",
            (s["account"], start, end, s["opening_minor"], s["closing_minor"]),
        )
        months.add(start[:7])
    for review in obj.get("plan_reviews", []):
        d = day(review["as_of"])
        writable(c, d)
        need(
            isinstance(review["basis"], str) and review["basis"].strip(),
            "缺家庭负债及付款计划盘点依据",
        )
        collateral = review.get("broker_cash_reserved", {})
        need(
            isinstance(collateral, dict)
            and all(
                isinstance(k, str) and type(v) is int and v >= 0
                for k, v in collateral.items()
            ),
            "券商还债专款应为非负整数分",
        )
        audit(
            c,
            "plan_review",
            {
                "as_of": d,
                "basis": review["basis"],
                "inventory": plan_inventory(c, d),
                "broker_cash_reserved": collateral,
            },
        )
    for t in obj.get("confirmations", []):
        need(
            t["kind"] in ("in_transit", "broker_received")
            and t["reference"]
            and t["basis"],
            "缺确认依据",
        )
        d = day(t["day"])
        writable(c, d)
        need(type(t["amount_minor"]) is int and t["amount_minor"] > 0, "确认金额无效")
        c.execute(
            "INSERT OR REPLACE INTO confirmation VALUES(?,?,?,?,?)",
            (t["kind"], t["reference"], d, t["amount_minor"], t["basis"]),
        )
    audit(
        c,
        "statement_import",
        {"months": sorted(months), "input_digest": digest(packed(obj).encode())},
    )
    return {m: reconcile(c, m) for m in sorted(months)}


def opening_amount(c, account, start, end):
    return c.execute(
        """SELECT coalesce(sum(p.amount),0) FROM posting p JOIN journal j ON j.id=p.journal_id
        WHERE p.account=? AND j.kind='opening' AND j.day BETWEEN ? AND ?""",
        (account, start, end),
    ).fetchone()[0]


def reconcile(c, month, as_of=None):
    start, end = bounds(month)
    if as_of is not None:
        need(start <= day(as_of) <= end, "截止日与月份不符")
        end = as_of
    issues = []
    accounts = {}
    for a in c.execute(
        "SELECT * FROM account WHERE statement_required=1 AND opening_day<=? ORDER BY id",
        (end,),
    ):
        key = a["id"]
        sign = -1 if a["kind"] == "liability" else 1
        expected = max(start, a["opening_day"])
        rows = c.execute(
            "SELECT * FROM statement WHERE account=? AND start>=? AND end<=? ORDER BY start,end",
            (key, start, end),
        ).fetchall()
        problems = []
        details = []
        for s in rows:
            if s["start"] != expected:
                problems.append("账单区间断档或重叠")
            prior = (date.fromisoformat(s["start"]) - timedelta(days=1)).isoformat()
            opening = balance(c, key, prior) * sign
            if s["start"] == a["opening_day"]:
                opening += opening_amount(c, key, s["start"], s["start"]) * sign
            actual = balance(c, key, s["end"]) * sign
            if s["opening"] != opening or s["closing"] != actual:
                problems.append("期初或期末余额不符")
            details.append(
                {
                    "start": s["start"],
                    "end": s["end"],
                    "opening_diff_minor": opening - s["opening"],
                    "closing_diff_minor": actual - s["closing"],
                }
            )
            expected = (date.fromisoformat(s["end"]) + timedelta(days=1)).isoformat()
        if not rows or expected <= end:
            problems.append("缺账单覆盖")
        accounts[key] = {
            "balance_minor": balance(c, key, end) * sign,
            "statements": details,
            "issues": problems,
        }
        issues.extend(f"{key}: {p}" for p in problems)
    if not accounts:
        issues.append("尚无可对账账户")
    pending = c.execute(
        "SELECT COUNT(*) FROM evidence WHERE status='review' AND (day IS NULL OR day<=?)",
        (end,),
    ).fetchone()[0]
    if pending:
        issues.append(f"待审凭证 {pending} 条")
    for t in c.execute(
        """SELECT r.ref,min(j.day) AS first_day,SUM(r.amount) AS residual FROM relation r JOIN journal j ON j.id=r.journal_id
                          WHERE r.kind='transfer' AND j.day<=? GROUP BY r.ref HAVING residual<>0""",
        (end,),
    ):
        proof = c.execute(
            "SELECT 1 FROM confirmation WHERE kind='in_transit' AND ref=? AND day BETWEEN ? AND ? AND amount=?",
            (t["ref"], t["first_day"], end, -t["residual"]),
        ).fetchone()
        if not proof:
            issues.append("未核实在途：" + t["ref"])
    return {"accounts": accounts, "pending": pending, "issues": issues}


def month_report(c, month, version=None, draft=False, as_of=None):
    start, end = bounds(month)
    partial = as_of is not None and day(as_of) != end
    if partial:
        need(start <= as_of < end and version is None, "期中报表日期或版本不适用")
        end = as_of
    if not draft and not partial:
        match = "version=?" if version is not None else "active=1"
        params = (month, version) if version is not None else (month,)
        rec = c.execute(
            "SELECT payload FROM closed WHERE month=? AND " + match, params
        ).fetchone()
        if rec:
            return json.loads(rec[0])
        if version is not None:
            raise KeyError("月报版本不存在")
    rec = reconcile(c, month, end)
    categories = {}
    expense = income = investment_income = essential = 0
    unknown_total = 0
    for p in c.execute(
        """SELECT p.*,j.kind FROM posting p JOIN journal j ON j.id=p.journal_id
    WHERE j.day BETWEEN ? AND ? AND p.account IN ('_expense','_income')""",
        (start, end),
    ):
        n = p["amount"]
        if p["account"] == "_income":
            if p["category"] == "投资收入":
                investment_income -= n
            else:
                income -= n
        else:
            k = p["category"]
            expense += n
            categories[k] = categories.get(k, 0) + n
            if p["essential"] is None:
                unknown_total += n
            elif p["essential"]:
                essential += n
    budgets = {}
    limits = dict(
        c.execute("SELECT category,amount FROM budget WHERE month=?", (month,))
    )
    for cat in sorted(limits.keys() | categories.keys()):
        cap = limits.get(cat)
        spent = categories.get(cat, 0)
        budgets[cat] = {
            "limit_minor": cap,
            "actual_minor": spent,
            "remaining_minor": None if cap is None else cap - spent,
            "usage_pct": ratio(spent, cap, 100) if cap else None,
        }
    if categories.get("待分类支出", 0):
        accepted = c.execute(
            "SELECT 1 FROM audit WHERE action='accept_category' AND details=?",
            (packed({"month": month, "expense_minor": categories["待分类支出"]}),),
        ).fetchone()
        if not accepted:
            rec["issues"].append("待分类支出需明确接受")
    prior = (date.fromisoformat(start) - timedelta(days=1)).isoformat()
    cash_change = sum(
        balance(c, a[0], end)
        - balance(c, a[0], prior)
        - opening_amount(c, a[0], start, end)
        for a in c.execute("SELECT id FROM account WHERE liquid=1")
    )
    return {
        "month": month,
        "currency": "CNY",
        "status": "to_date" if partial else "draft",
        "version": None,
        "coverage": "partial" if rec["issues"] else "reconciled",
        "income_minor": income,
        "investment_income_minor": investment_income,
        "expense_minor": expense,
        "surplus_minor": income - expense,
        "savings_pct": ratio(income - expense, income, 100),
        "cash_change_minor": cash_change,
        "categories_minor": categories,
        "essential_minor": None if unknown_total else essential,
        "budgets": budgets,
        "accounts": rec["accounts"],
        "issues": rec["issues"],
    }


def close(c, month):
    prev = c.execute(
        "SELECT payload FROM closed WHERE month=? AND active=1", (month,)
    ).fetchone()
    if prev:
        return json.loads(prev[0])
    report = month_report(c, month, draft=True)
    need(not report["issues"], "不能结账：" + "；".join(report["issues"]))
    version = c.execute(
        "SELECT COALESCE(MAX(version),0)+1 FROM closed WHERE month=?", (month,)
    ).fetchone()[0]
    report.update(status="closed", version=version)
    _, end = bounds(month)
    report["input_digest"] = digest(
        packed(
            {
                "postings": [
                    list(r)
                    for r in c.execute(
                        "SELECT j.id,j.day,p.* FROM journal j JOIN posting p ON p.journal_id=j.id WHERE j.day<=? ORDER BY p.id",
                        (end,),
                    )
                ],
                "evidence": [
                    list(r)
                    for r in c.execute(
                        "SELECT id,fingerprint,status,journal_id FROM evidence WHERE day<=? ORDER BY id",
                        (end,),
                    )
                ],
                "reconciliation": report["accounts"],
                "budgets": report["budgets"],
            }
        ).encode()
    )
    body = packed(report)
    c.execute(
        "INSERT INTO closed VALUES(?,?,?,?,?,1)",
        (month, version, body, digest(body.encode()), now()),
    )
    audit(c, "close", {"month": month, "version": version})
    return report


def reopen(c, month, reason):
    bounds(month)
    need(
        reason.strip()
        and c.execute(
            "SELECT 1 FROM closed WHERE month=? AND active=1", (month,)
        ).fetchone(),
        "需提供已结月份和重开理由",
    )
    months = [
        r[0]
        for r in c.execute(
            "SELECT month FROM closed WHERE month>=? AND active=1 ORDER BY month",
            (month,),
        )
    ]
    c.execute("UPDATE closed SET active=0 WHERE month>=?", (month,))
    audit(c, "reopen", {"months": months, "reason": reason})
    return {"reopened": months}


def obligations(c, as_of):
    day(as_of)
    return [
        dict(r)
        for r in c.execute(
            """SELECT o.*,t.effective_on FROM obligation o
        LEFT JOIN obligation_dates t ON t.id=o.id WHERE (t.effective_on IS NULL OR t.effective_on<=?)
        AND (t.paid_on IS NULL OR t.paid_on>?) AND (o.due>=? OR (t.effective_on IS NOT NULL AND o.treatment='reserve'))
        ORDER BY o.due,o.id""",
            (as_of, as_of, as_of),
        )
    ]


def plan_inventory(c, d):
    accounts = [
        list(r)
        for r in c.execute(
            "SELECT id,kind,liquid,statement_required FROM account WHERE kind IN ('asset','liability') AND opening_day<=? ORDER BY id",
            (d,),
        )
    ]
    debts = {a[0]: balance(c, a[0], d) for a in accounts if a[1] == "liability"}
    plans = [
        {k: v for k, v in x.items() if k != "effective_on"} for x in obligations(c, d)
    ]
    return digest(packed([accounts, debts, plans]).encode())


def missing_broker_account(c, as_of, registered):
    return (
        not registered
        and c.execute(
            "SELECT 1 FROM journal WHERE kind='broker_transfer' AND day<=? LIMIT 1",
            (as_of,),
        ).fetchone()
        is not None
    )


def safety_gaps(c, d, plans):
    check = reconcile(c, d[:7], d)
    gaps = list(check["issues"])
    scope = c.execute(
        "SELECT * FROM account WHERE opening_day<=? AND (liquid=1 OR kind='liability')",
        (d,),
    ).fetchall()
    if not any(a["liquid"] for a in scope):
        gaps.append("缺流动资金账户")
    for a in scope:
        key = a["id"]
        if key not in check["accounts"]:
            gaps.append(key + " 未纳入对账")
        if a["kind"] == "liability" and (owed := -balance(c, key, d)) > 0:
            active = [p for p in plans if p["account"] == key and p["amount"] > 0]
            if sum(p["amount"] for p in active if p["treatment"] == "reserve") < owed:
                gaps.append(key + " 欠款缺足额付款计划")
    review = c.execute(
        """SELECT details FROM audit WHERE action='plan_review' AND json_extract(details,'$.as_of')=? ORDER BY id DESC LIMIT 1""",
        (d,),
    ).fetchone()
    if not review or json.loads(review[0])["inventory"] != plan_inventory(c, d):
        gaps.append("缺当日家庭负债及付款计划盘点，或盘点后发生变更")
    registry = c.execute(
        "SELECT value FROM config WHERE key='investment_accounts'"
    ).fetchone()
    collateral = json.loads(review[0]).get("broker_cash_reserved", {}) if review else {}
    book = c.execute("SELECT value FROM config WHERE key='book_mode'").fetchone()
    registered = json.loads(registry[0]) if registry else []
    if missing_broker_account(c, d, registered):
        gaps.append("已发生银证划拨，缺证券账户登记及融资拆分")
    for alias in registered:
        row = c.execute(
            "SELECT body FROM snapshot WHERE account=? AND day=? ORDER BY revision DESC LIMIT 1",
            (alias, d),
        ).fetchone()
        snap = json.loads(row[0]) if row else {}
        if (
            snap.get("quality") != "complete"
            or snap.get("mode") != "components"
            or snap.get("currency") != "CNY"
            or snap.get("source") == "investment-system.synthetic"
            and not (book and book[0] == "synthetic")
        ):
            gaps.append(alias + " 缺当日可信融资及现金拆分")
        elif snap["debt_minor"] > min(collateral.get(alias, 0), snap["cash_minor"]):
            gaps.append(alias + " 融资负债缺券商可用现金专款证明")
    required = {a["id"] for a in scope} | set(check["accounts"])
    verified = sum(
        1
        for k in required
        if k in check["accounts"] and not check["accounts"][k]["issues"]
    )
    return gaps, {
        "expected_accounts": len(required),
        "reconciled_accounts": verified,
        "coverage_pct": ratio(verified, len(required), 100) if required else None,
    }


def reserve(c, as_of, monthly=None, extra=0, retained=0):
    day(as_of)
    need(
        all(type(x) is int and x >= 0 for x in (extra, retained))
        and (monthly is None or type(monthly) is int and monthly >= 0),
        "情景参数须为非负整数分",
    )
    cash = sum(
        balance(c, r[0], as_of)
        for r in c.execute("SELECT id FROM account WHERE liquid=1 AND kind='asset'")
    )
    obs = obligations(c, as_of)
    reserved = sum(x["amount"] for x in obs if x["treatment"] == "reserve")
    recurring = sum(x["amount"] for x in obs if x["treatment"] == "monthly")
    origin = "assumption" if monthly is not None else "three_closed_months"
    if monthly is None:
        cursor = date.fromisoformat(as_of)
        nums = []
        if (
            bounds(as_of[:7])[1] != as_of
            or not c.execute(
                "SELECT 1 FROM closed WHERE month=? AND active=1", (as_of[:7],)
            ).fetchone()
        ):
            cursor = cursor.replace(day=1) - timedelta(days=1)
        for _ in range(3):
            v = c.execute(
                "SELECT payload FROM closed WHERE active=1 AND month=?",
                (cursor.strftime("%Y-%m"),),
            ).fetchone()
            if v:
                frozen = json.loads(v[0])
                left, right = bounds(cursor.strftime("%Y-%m"))
                covered = frozen["accounts"].values()
                full_month = bool(frozen["accounts"]) and all(
                    a.get("statements")
                    and not a["issues"]
                    and a["statements"][0]["start"] == left
                    and a["statements"][-1]["end"] == right
                    for a in covered
                )
                amount = frozen["essential_minor"]
                if full_month and amount is not None:
                    nums.append(amount)
            cursor = cursor.replace(day=1) - timedelta(days=1)
        if len(nums) == 3:
            monthly = int((Decimal(sum(nums)) / 3).quantize(1, rounding=ROUND_HALF_UP))
    gaps, coverage = safety_gaps(c, as_of, obs)
    available = cash - reserved
    burn = None if monthly is None else monthly + recurring + extra - retained
    return {
        "as_of": as_of,
        "currency": "CNY",
        "cash_minor": cash,
        "reserved_minor": reserved,
        "available_minor": available,
        "monthly_minor": monthly,
        "basis": origin,
        "burn_minor": burn,
        "immediate_gap_minor": max(-available, 0),
        "coverage_issues": gaps,
        "statement_coverage": coverage,
        "months": ratio(max(available, 0), burn)
        if burn is not None and not gaps
        else None,
        "reason": "；".join(gaps)
        if gaps
        else "缺连续三个已结月或必要性标签"
        if burn is None
        else "本情景无净消耗"
        if burn <= 0
        else None,
    }


def payment_matches(c, m):
    start, end = bounds(m)
    return [
        dict(r)
        for r in c.execute(
            """SELECT o.id,o.account,o.amount,o.due,j.day,j.id AS journal FROM obligation o
      JOIN obligation_dates t ON t.id=o.id JOIN posting p ON p.account=o.account AND p.amount=o.amount
      JOIN journal j ON j.id=p.journal_id JOIN account a ON a.id=o.account
      WHERE t.paid_on IS NULL AND o.treatment='reserve' AND a.kind='liability' AND j.kind IN ('card_payment','repay')
      AND j.day BETWEEN ? AND ? AND j.day>=t.effective_on
      AND NOT EXISTS(SELECT 1 FROM audit WHERE action='settle_payment' AND json_extract(details,'$.journal')=j.id)
      ORDER BY o.due,j.id""",
            (start, end),
        )
    ]


def settle_payment(c, m, ident, jid):
    match = next(
        (x for x in payment_matches(c, m) if x["id"] == ident and x["journal"] == jid),
        None,
    )
    need(match, "计划与付款凭证不符，或已核销")
    writable(c, match["day"])
    c.execute("UPDATE obligation_dates SET paid_on=? WHERE id=?", (match["day"], ident))
    audit(c, "settle_payment", match)


def set_budget(c, month, category, amount):
    writable(c, bounds(month)[0])
    need(category.strip() and type(amount) is int and amount >= 0, "预算类别或金额无效")
    previous = c.execute(
        "SELECT amount FROM budget WHERE month=? AND category=?", (month, category)
    ).fetchone()
    c.execute("INSERT OR REPLACE INTO budget VALUES(?,?,?)", (month, category, amount))
    audit(
        c,
        "budget",
        {
            "month": month,
            "category": category,
            "old": previous[0] if previous else None,
            "new": amount,
        },
    )


def add_obligation(c, obj):
    due = day(obj["due"])
    effective = obj.get("effective_on")
    need(
        obj["id"].strip()
        and type(obj["amount_minor"]) is int
        and obj["amount_minor"] >= 0,
        "付款计划编号或金额无效",
    )
    if effective:
        need(day(effective) <= due, "生效日在到期日之后")
        writable(c, effective)
    c.execute(
        "INSERT INTO obligation VALUES(:id,:account,:amount_minor,:treatment,:due)", obj
    )
    if effective:
        c.execute(
            "INSERT INTO obligation_dates VALUES(?,?,NULL)", (obj["id"], effective)
        )
    audit(
        c, "obligation_added", {"id": obj["id"], "effective_on": effective, "due": due}
    )
