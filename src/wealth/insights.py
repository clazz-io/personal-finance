"""Period-aligned review, per-account cash attribution and scheduled liquidity."""

import json
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from . import db, reports, wealth


def prior_month(m):
    return (date.fromisoformat(db.bounds(m)[0]) - timedelta(days=1)).strftime("%Y-%m")


def next_month(m):
    return (date.fromisoformat(db.bounds(m)[1]) + timedelta(days=1)).strftime("%Y-%m")


def cash_factors(c, start, end):
    # Sum non-cash balance sheet movements. A debit to another asset uses cash;
    # a credit to a liability increases cash relative to accrued household surplus.
    factors = {}
    for p in c.execute(
        """SELECT p.account,p.amount,p.category,j.id FROM posting p JOIN journal j ON j.id=p.journal_id
            JOIN account a ON a.id=p.account WHERE j.day BETWEEN ? AND ? AND a.liquid=0 AND j.kind<>'opening'
            ORDER BY j.day,j.id,p.id""",
        (start, end),
    ):
        k = p["account"]
        if k == "_expense" or (k == "_income" and p["category"] != "投资收入"):
            continue
        bucket = factors.setdefault(k, {"amount_minor": 0, "journals": []})
        bucket["amount_minor"] -= p["amount"]
        if p["id"] not in bucket["journals"]:
            bucket["journals"].append(p["id"])
    return {k: v for k, v in factors.items() if v["amount_minor"]}


def period(c, d):
    db.day(d)
    m = d[:7]
    start, end = db.bounds(m)
    r = reports.month_report(c, m, as_of=d)
    prev = prior_month(m)
    old = c.execute(
        "SELECT payload FROM closed WHERE active=1 AND month=?", (prev,)
    ).fetchone()
    changes = None
    deltas = {}
    if d == end and r["status"] == "closed" and old:
        older = json.loads(old[0])
        changes = r["expense_minor"] - older["expense_minor"]
        cats = older["categories_minor"].keys() | r["categories_minor"].keys()
        deltas = {
            k: r["categories_minor"].get(k, 0) - older["categories_minor"].get(k, 0)
            for k in cats
        }
        deltas = dict(sorted(deltas.items(), key=lambda x: (-x[1], x[0])))
    history = []
    cursor = m
    for _ in range(3):
        stored = c.execute(
            "SELECT payload FROM closed WHERE active=1 AND month=?", (cursor,)
        ).fetchone()
        if stored and db.bounds(cursor)[1] <= d:
            v = json.loads(stored[0])
            history.append(
                {
                    "month": cursor,
                    "expense_minor": v["expense_minor"],
                    "categories": v["categories_minor"],
                    "surplus_minor": v["surplus_minor"],
                }
            )
        cursor = prior_month(cursor)

    def components(left, right):
        return dict(
            c.execute(
                """SELECT CASE WHEN j.kind='refund' THEN '退款冲减' ELSE '消费及其他费用' END,sum(p.amount)
            FROM posting p JOIN journal j ON j.id=p.journal_id WHERE p.account='_expense' AND j.day BETWEEN ? AND ?
            GROUP BY 1""",
                (left, right),
            )
        )

    current = components(start, d)
    previous = components(*db.bounds(prev)) if changes is not None else {}
    composition = [
        {
            "kind": key,
            "amount_minor": current.get(key, 0),
            "change_minor": current.get(key, 0) - previous.get(key, 0)
            if changes is not None
            else None,
        }
        for key in ("消费及其他费用", "退款冲减")
    ]
    factors = cash_factors(c, start, d)
    return {
        "as_of": d,
        "report": r,
        "prior_month": prev,
        "expense_components": composition,
        "expense_change_minor": changes,
        "category_change_minor": deltas,
        "history": history[::-1],
        "cash_factors": factors,
        "cash_difference_minor": r["cash_change_minor"] - r["surplus_minor"],
        "bridge": wealth.bridge(c, m, as_of=d),
        "obligations": reports.obligations(c, d),
    }


def outlook(c, d, monthly=None, extra=0, retained=0, shock=None, exposure=None):
    base = wealth.scenario(c, d, monthly, extra, retained, shock, exposure)
    obligations = reports.obligations(c, d)
    rows = []
    shortage = None
    if base["monthly_minor"] is not None and not base["coverage_issues"]:
        cash = base["cash_minor"]
        m = d[:7]
        current = date.fromisoformat(d)
        partial = d != db.bounds(m)[1]
        for step in range(24):
            if step or not partial:
                m = next_month(m)
            start, end = db.bounds(m)
            days = int(end[-2:])
            remaining = days - current.day if step == 0 and partial else days

            once = sum(
                x["amount"]
                for x in obligations
                if x["treatment"] == "reserve"
                and (x["due"][:7] == m or step == 0 and x["due"] < start)
            )
            recurring = sum(
                x["amount"]
                for x in obligations
                if x["treatment"] == "monthly" and x["due"] >= start
            )
            core = int(
                (
                    Decimal(retained - base["monthly_minor"] - extra) * remaining / days
                ).quantize(1, rounding=ROUND_HALF_UP)
            )
            cash += core - recurring - once
            rows.append(
                {"month": m, "payments_minor": once + recurring, "end_minor": cash}
            )
            if cash < 0 and shortage is None:
                shortage = m
    return {
        **base,
        "obligations": obligations,
        "projection": rows,
        "first_shortfall": shortage,
    }


def journals(c, d, category=None, account=None, journal=None):
    start, _ = db.bounds(d[:7])
    sql = """SELECT j.* FROM journal j WHERE day BETWEEN ? AND ?"""
    args = [start, d]
    if category is not None:
        sql += " AND EXISTS(SELECT 1 FROM posting p WHERE p.journal_id=j.id AND p.account='_expense' AND p.category=?)"
        args.append(category)
    if account is not None:
        sql += " AND EXISTS(SELECT 1 FROM posting p WHERE p.journal_id=j.id AND p.account=?)"
        args.append(account)
    if journal is not None:
        sql += " AND j.id=?"
        args.append(journal)
    rows = []
    for j in c.execute(sql + " ORDER BY day DESC,id DESC", args):
        posts = [
            dict(x)
            for x in c.execute(
                "SELECT account,amount,category,member FROM posting WHERE journal_id=? ORDER BY id",
                (j["id"],),
            )
        ]
        sources = [
            dict(x)
            for x in c.execute(
                "SELECT profile,line,external_id,status,json_extract(payload,'$.description') description FROM evidence WHERE journal_id=? ORDER BY id",
                (j["id"],),
            )
        ]
        rows.append({**dict(j), "postings": posts, "sources": sources})
    return rows
