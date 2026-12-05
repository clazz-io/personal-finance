"""Link payment-channel evidence to a posted funding-side purchase or refund."""

import json
from datetime import date, timedelta

from .db import audit, minor

AWAITING = "绑卡渠道凭证，等待匹配扣款账户流水"


def candidates(c, row):
    if (
        row.get("role") != "channel"
        or row.get("needs_check")
        or row.get("currency") != "CNY"
        or row.get("kind") not in ("expense", "refund")
    ):
        return []
    d = date.fromisoformat(row["trade_day"])
    # Search by the bank's transaction date, not its later ledger date.
    start, end = (
        (d - timedelta(days=3)).isoformat(),
        (d + timedelta(days=3)).isoformat(),
    )
    matches = []
    for e in c.execute(
        """SELECT e.id,e.profile,e.day,e.payload,e.journal_id FROM evidence e
        JOIN journal j ON j.id=e.journal_id WHERE e.status='posted' AND j.kind=?
        AND (?='' OR e.profile=?) AND json_extract(e.payload,'$.role') IN ('card','debit')
        AND json_extract(e.payload,'$.trade_day') BETWEEN ? AND ? ORDER BY e.id""",
        (row["kind"], row.get("peer", ""), row.get("peer", ""), start, end),
    ):
        bank = json.loads(e["payload"])
        method = row.get("payment_method", "")
        if (
            any(x in method for x in ("储蓄卡", "借记卡")) and bank["role"] != "debit"
        ) or ("信用卡" in method and bank["role"] != "card"):
            continue
        if bank["currency"] != "CNY" or minor(bank["amount"]) != minor(row["amount"]):
            continue
        if bank["gateway"] and bank["gateway"] != row["source"]:
            continue
        # One distinct channel payment per settlement. Repeated exports of that
        # payment are separately recognized by source identity.
        if c.execute(
            """SELECT 1 FROM evidence WHERE journal_id=? AND status='duplicate'
            AND json_extract(payload,'$.role')='channel' LIMIT 1""",
            (e["journal_id"],),
        ).fetchone():
            continue
        keys = ("network_id", "merchant_id")
        common = [k for k in keys if row.get(k) and bank.get(k)]
        if any(row[k] != bank[k] for k in common):
            continue
        strong = bool(common and row.get("peer") and bank["gateway"] == row["source"])
        matches.append(
            {
                "id": e["id"],
                "journal": e["journal_id"],
                "profile": e["profile"],
                "day": e["day"],
                "description": bank["description"],
                "bank_ref": bank.get("external_id", ""),
                "trade_day": bank["trade_day"],
                "order": bank.get("network_id", "") or bank.get("merchant_id", ""),
                "strong": strong,
            }
        )
    return matches


def propagate(c, ident):
    # Overlapping exports may already point at this previously unresolved source.
    r = c.execute("SELECT * FROM evidence WHERE id=?", (ident,)).fetchone()
    if r["external_id"] and r["journal_id"]:
        c.execute(
            """UPDATE evidence SET journal_id=? WHERE profile=? AND external_id=? AND payload=?
             AND status='duplicate' AND journal_id IS NULL""",
            (r["journal_id"], r["profile"], r["external_id"], r["payload"]),
        )


def refresh(c):
    pending = c.execute(
        """SELECT id,payload FROM evidence WHERE status='review'
        AND json_extract(payload,'$.role')='channel' AND reason=? ORDER BY id""",
        (AWAITING,),
    ).fetchall()
    by_target = {}
    unique = {}
    for e in pending:
        options = [x for x in candidates(c, json.loads(e["payload"])) if x["strong"]]
        for opt in options:
            jid = opt["journal"]
            by_target[jid] = by_target.get(jid, 0) + 1
        if len(options) == 1:
            unique[e["id"]] = options[0]["journal"]
    for ident, journal in unique.items():
        if by_target[journal] != 1:
            continue
        c.execute(
            "UPDATE evidence SET status='duplicate',reason='扣款账户及共同订单号一致',journal_id=? WHERE id=?",
            (journal, ident),
        )
        propagate(c, ident)
        audit(c, "channel_link", {"evidence": ident, "journal": journal})
