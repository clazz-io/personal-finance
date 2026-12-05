import csv
import io
import json
from pathlib import Path

from . import channel_match, settings
from .db import audit, balance, day, digest, line, minor, need, packed, post, writable

REQUIRED = {"external_id", "booked_on", "amount", "currency", "description"}
OPTIONAL = {"kind", "ref", "category", "essential", "peer", "member"}
MAPPING = "generic-cny-account-delta/v1"


def parse(path):
    path = Path(path)
    need(path.stat().st_size <= 8_000_000, "账单过大")
    return parse_bytes(path.read_bytes())


def parse_bytes(raw, *, with_lines=False):
    need(len(raw) <= 8_000_000, "账单过大")
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""))
    fields = reader.fieldnames or []
    need(
        REQUIRED.issubset(fields) and len(set(fields)) == len(fields),
        "账单关键列缺失或重复",
    )
    rows = []
    for r in reader:
        normalized = {k: (r.get(k) or "").strip() for k in REQUIRED | OPTIONAL}
        if None in r or any(len(v) > 1024 for v in normalized.values()):
            normalized["error"] = "列数或字段长度异常"
        if with_lines:
            normalized["_line"] = reader.line_num
        rows.append(normalized)
    return digest(raw), rows


def lookup(c, account):
    return c.execute(
        "SELECT * FROM account WHERE id=? AND kind IN ('asset','liability')", (account,)
    ).fetchone()


def classify(c, r):
    if r.get("category") and (not r.get("source") or r.get("manual_category")):
        need(r.get("essential", "") in ("", "0", "1"), "必要性须为 0 或 1")
        return r["category"], int(r["essential"]) if r.get("essential") else None, None
    rules = c.execute(
        "SELECT * FROM rule WHERE instr(?,pattern)>0 AND NOT EXISTS (SELECT 1 FROM config WHERE key='disabled_rule:'||rule.id) ORDER BY priority DESC,id",
        (r["description"],),
    ).fetchall()
    if rules:
        need(
            len(rules) == 1 or rules[0]["priority"] != rules[1]["priority"],
            "同级分类规则冲突",
        )
        hit = rules[0]
        return hit["category"], hit["essential"], f"{hit['id']}@{hit['version']}"
    return r.get("category") or "待分类支出", None, None


def economic(c, profile, r):
    need(
        r.get("role") not in ("channel", "unmapped", "ignored"),
        "渠道凭证不能在钱包再次入账；请核对资金来源或关联扣款凭证",
    )
    d = day(r["booked_on"])
    need(lookup(c, profile), "来源须为已登记经济账户")
    need(not r.get("error"), "输入行结构异常")
    need(r["currency"] == "CNY", "异币或缺币种")
    n = minor(r["amount"])
    need(n != 0, "零金额行须核查")
    kind = r.get("kind")
    ref = r.get("ref") or None
    peer = r.get("peer")
    base = line(profile, n)
    rule = None
    leg = ""
    family = None
    if kind in ("income", "investment_income"):
        need(n > 0, "收入方向错误")
        other = [
            line(
                "_income",
                -n,
                "投资收入"
                if kind == "investment_income"
                else r.get("category") or "劳动收入",
            )
        ]
    elif kind == "expense":
        need(n < 0, "费用方向错误")
        cat, ess, rule = classify(c, r)
        splits = r.get("splits")
        if splits:
            need(
                all(
                    type(x["amount_minor"]) is int
                    and x["amount_minor"] > 0
                    and x["essential"] in (0, 1, None)
                    and x["category"]
                    for x in splits
                ),
                "拆分项无效",
            )
            other = [
                line(
                    "_expense",
                    x["amount_minor"],
                    x["category"],
                    x["essential"],
                    x.get("member", "household"),
                )
                for x in splits
            ]
        else:
            other = [line("_expense", -n, cat, ess, r.get("member") or "household")]
        if ref:
            need(
                not c.execute(
                    "SELECT 1 FROM relation WHERE kind='purchase' AND ref=?", (ref,)
                ).fetchone(),
                "原单号重复，需核对",
            )
            family, leg = "purchase", "purchase"
    elif kind == "refund":
        original = c.execute(
            """SELECT p.category,p.essential,p.member,p.amount,j.day FROM relation r JOIN journal j ON j.id=r.journal_id
        JOIN posting p ON p.journal_id=j.id WHERE r.kind IN ('purchase','purchase_class') AND r.ref=? AND p.account='_expense' ORDER BY j.day,j.id,p.id""",
            (ref,),
        ).fetchall()
        need(n > 0 and original and d >= original[0]["day"], "退款缺少有效原单")
        consumed = c.execute(
            "SELECT COALESCE(SUM(amount),0) FROM relation WHERE kind='refund' AND ref=?",
            (ref,),
        ).fetchone()[0]
        need(consumed + n <= sum(x["amount"] for x in original), "累计退款超过原单")
        available = {}
        for x in original:
            k = (x["category"], x["essential"], x["member"])
            available[k] = available.get(k, 0) + x["amount"]
        refunds = c.execute(
            """SELECT p.category,p.essential,p.member,p.amount FROM relation r JOIN posting p ON p.journal_id=r.journal_id
            WHERE r.kind='refund' AND r.ref=? AND p.account='_expense'""",
            (ref,),
        )
        for x in refunds:
            k = (x["category"], x["essential"], x["member"])
            available[k] = available.get(k, 0) + x["amount"]
        available = {k: v for k, v in available.items() if v > 0}
        if len(available) == 1:
            cat, ess, member = next(iter(available))
            other = [line("_expense", -n, cat, ess, member)]
        else:
            splits = r.get("splits")
            need(splits, "拆分原单退款需明确分摊")
            other = []
            for x in splits:
                k = (x["category"], x["essential"], x.get("member", "household"))
                amt = x["amount_minor"]
                need(
                    type(amt) is int and 0 < amt <= available.get(k, 0),
                    "分类退款额超过剩余额",
                )
                available[k] -= amt
                other.append(line("_expense", -amt, *k))
        family, leg = "refund", "refund"
    elif kind in ("transfer", "card_payment"):
        need(ref and peer != profile and lookup(c, peer), "互转需要配对号与另一账户")
        if kind == "card_payment":
            need(
                {lookup(c, profile)["kind"], lookup(c, peer)["kind"]}
                == {"asset", "liability"}
                and (lookup(c, profile)["kind"] == "liability") == (n > 0),
                "还卡须从资产账户转出并冲减卡债",
            )
        related = c.execute(
            """SELECT r.leg,r.amount,p.account,r.journal_id FROM relation r JOIN posting p ON p.journal_id=r.journal_id
        WHERE r.kind='transfer' AND r.ref=? AND p.account<>'_transit'""",
            (ref,),
        ).fetchall()
        leg = "in" if n > 0 else "out"
        if related:
            need(
                len(related) == 1
                and related[0]["leg"] != leg
                and related[0]["amount"] == -n
                and related[0]["account"] == peer,
                "互转配对冲突",
            )
            source = c.execute(
                """SELECT e.payload FROM evidence e JOIN relation t ON t.journal_id=e.journal_id
            WHERE t.kind='transfer' AND t.ref=? AND e.status='posted' LIMIT 1""",
                (ref,),
            ).fetchone()
            recorded = c.execute(
                """SELECT json_extract(details,'$.peer') FROM audit WHERE action='transfer_peer'
                AND json_extract(details,'$.journal')=? LIMIT 1""",
                (related[0]["journal_id"],),
            ).fetchone()
            expected_peer = (
                recorded[0]
                if recorded
                else json.loads(source[0]).get("peer")
                if source
                else None
            )
            need(expected_peer == profile, "互转目的账户不符")
        family = "transfer"
        other = [line("_transit", -n)]
    elif kind in ("advance", "reimbursement", "writeoff"):
        need(
            ref and lookup(c, peer) and lookup(c, peer)["kind"] == "asset",
            "缺应收账户或关联号",
        )
        prior = c.execute(
            """SELECT COALESCE(SUM(r.amount),0) FROM relation r JOIN journal j ON j.id=r.journal_id
          JOIN posting p ON p.journal_id=j.id AND p.account=? WHERE r.kind='advance' AND r.ref=? AND j.day<=?""",
            (peer, ref, d),
        ).fetchone()[0]
        if kind == "writeoff":
            need(profile == peer and n < 0 and prior >= -n, "核销额超过应收")
            other = [line("_expense", -n, r.get("category") or "自付", None)]
        else:
            need(
                peer != profile
                and (
                    (kind == "advance" and n < 0)
                    or (kind == "reimbursement" and 0 < n <= prior)
                ),
                "垫付或回款不能匹配",
            )
            other = [line(peer, -n)]
        family, leg = "advance", kind
    elif kind in ("broker_transfer", "loan", "repay"):
        if kind == "broker_transfer":
            need(
                ref
                and not c.execute(
                    "SELECT 1 FROM journal WHERE kind='broker_transfer' AND reference=?",
                    (ref,),
                ).fetchone(),
                "划拨回执号缺失或重复",
            )
            other = [line("_clearing", -n)]
        else:
            need(
                peer != profile
                and lookup(c, peer)
                and lookup(c, peer)["kind"] == "liability",
                "缺贷款账户",
            )
            need(
                (kind == "loan" and n > 0) or (kind == "repay" and n < 0),
                "贷款方向错误",
            )
            need(lookup(c, profile)["kind"] == "asset", "贷款收付须使用资产账户")
            interest = r.get("interest_minor", 0)
            need(
                type(interest) is int
                and 0 <= interest <= abs(n)
                and (kind == "repay" or not interest),
                "还款拆分无效",
            )
            if kind == "repay":
                future = c.execute(
                    """SELECT max(movement) FROM (SELECT sum(sum(p.amount)) OVER (ORDER BY j.day) AS movement
                    FROM posting p JOIN journal j ON j.id=p.journal_id WHERE p.account=? AND j.day>? GROUP BY j.day)""",
                    (peer, d),
                ).fetchone()[0]
                need(
                    -n - interest <= -balance(c, peer, d) - max(0, future or 0),
                    "偿还本金超过当日或后续可偿欠款",
                )
            other = [line(peer, -n - interest)] if -n != interest else []
            if interest:
                other.append(line("_expense", interest, "利息", 1))
    else:
        raise ValueError("经济类型待确认")
    jid = post(c, d, kind, [base, *other], ref)
    if family:
        relation_amount = (
            (-n if kind != "writeoff" else n) if family == "advance" else n
        )
        c.execute(
            "INSERT INTO relation VALUES(?,?,?,?,?)",
            (family, ref, jid, relation_amount, leg),
        )
    if family == "transfer":
        audit(c, "transfer_peer", {"journal": jid, "peer": peer})
    if rule:
        audit(c, "classification", {"journal": jid, "rule": rule})
    return jid


def apply(c, profile, checksum, rows):
    need(lookup(c, profile), "未知导入账户")
    source = rows[0].get("source") if rows else None
    mapping = MAPPING
    registered = settings.profile(c, profile)
    if registered:
        need((source or "generic") == registered["source"], "文件来源与该账户配置不符")
    if source:
        need(
            lookup(c, profile)["kind"]
            == ("liability" if source == "card" else "asset"),
            "信用卡请选择负债账户，支付平台请选择该平台的钱包资产账户",
        )
        mapping = source + "/v1"
        need(
            not c.execute(
                "SELECT 1 FROM batch WHERE digest=? AND mapping=? AND profile<>?",
                (checksum, mapping, profile),
            ).fetchone(),
            "同份来源账单已导入另一账户，请核对归属",
        )
        for row in rows:
            if row.get("peer") and any(
                k in row.get("payment_method", "") for k in ("借记卡", "储蓄卡")
            ):
                acc = lookup(c, row["peer"])
                need(acc and acc["kind"] == "asset", "储蓄卡付款方式应绑定资产账户")
            if row.get("peer") and "信用卡" in row.get("payment_method", ""):
                acc = lookup(c, row["peer"])
                need(acc and acc["kind"] == "liability", "信用卡付款方式应绑定负债账户")
        for peer in {r.get("peer") for r in rows if r.get("peer")}:
            need(peer != profile and lookup(c, peer), "绑定扣款账户不存在或与钱包相同")
    old = c.execute(
        "SELECT id FROM batch WHERE profile=? AND digest=? AND mapping=?",
        (profile, checksum, mapping),
    ).fetchone()
    if old:
        return summary(c, old[0], True)
    bid = c.execute(
        "INSERT INTO batch(profile,digest,mapping) VALUES(?,?,?)",
        (profile, checksum, mapping),
    ).lastrowid
    numbered = enumerate(rows, 2)
    if source:
        # Exports are often newest first. Resolve original purchases before refunds,
        # while retaining physical statement row numbers for the preview and audit.
        numbered = sorted(
            numbered,
            key=lambda pair: (pair[1]["booked_on"], pair[1].get("kind") == "refund"),
        )
    for index, original in numbered:
        r = dict(original)
        index = r.pop("_line", index)
        if source and r.get("ref"):
            r["ref"] = profile + "|" + r["ref"]
        eid = r.get("external_id") or None
        payload = packed(r)
        normalized_minor = None
        try:
            normalized_minor = minor(r.get("amount"))
        except ValueError:
            pass
        fp = digest(
            packed(
                [
                    r.get("booked_on"),
                    normalized_minor,
                    r.get("currency"),
                    " ".join(r.get("description", "").split()).casefold(),
                ]
            ).encode()
        )
        origin = c.execute(
            """SELECT id,payload,journal_id FROM evidence WHERE profile=? AND external_id=?
               AND (status='posted' OR ? IS NOT NULL) ORDER BY (status='posted') DESC,id LIMIT 1""",
            (profile, eid, source),
        ).fetchone()
        try:
            d = day(r["booked_on"])
        except ValueError:
            d = None
        channel = None
        if r.get("kind") == "channel_payment" and r.get("ref") and not origin:
            channel = c.execute(
                """SELECT e.journal_id FROM relation t JOIN evidence e ON e.journal_id=t.journal_id AND e.status='posted'
                JOIN posting p ON p.journal_id=t.journal_id AND p.account=e.profile
                WHERE t.kind='purchase' AND t.ref=? AND e.profile=? AND p.amount=? AND e.day=?""",
                (
                    r["ref"],
                    r.get("peer"),
                    normalized_minor if r["currency"] == "CNY" else None,
                    d,
                ),
            ).fetchone()
        if channel:
            status, reason, jid = "duplicate", "绑定账户直付的订单凭证", channel[0]
        elif origin and origin["payload"] == payload:
            status, reason, jid = "duplicate", "相同来源凭证", origin["journal_id"]
        elif r.get("role") == "ignored" and not origin:
            status, reason, jid = (
                "rejected",
                "来源显示未成交：" + r["source_status"],
                None,
            )
        else:
            if d:
                writable(c, d)
            status, reason, jid = "posted", None, None
            c.execute("SAVEPOINT econ")
            try:
                need(not origin, "同号内容变更")
                if eid and source in {"wechat", "alipay"}:
                    need(
                        not c.execute(
                            "SELECT 1 FROM evidence WHERE external_id=? AND profile<>? LIMIT 1",
                            (eid, profile),
                        ).fetchone(),
                        "平台订单已出现在另一账户，请核对归属",
                    )
                need(
                    eid
                    or not c.execute(
                        "SELECT 1 FROM evidence WHERE profile=? AND fingerprint=?",
                        (profile, fp),
                    ).fetchone(),
                    "无编号相似交易",
                )
                need(not r.get("needs_check"), r.get("needs_check"))
                if r.get("role") == "channel":
                    raise ValueError(channel_match.AWAITING)
                jid = economic(c, profile, r)
            except ValueError as e:
                c.execute("ROLLBACK TO econ")
                status, reason = "review", str(e)
            finally:
                c.execute("RELEASE econ")
        c.execute(
            "INSERT INTO evidence(batch,line,profile,external_id,fingerprint,payload,day,status,reason,journal_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (bid, index, profile, eid, fp, payload, d, status, reason, jid),
        )
    if source:
        channel_match.refresh(c)
    return summary(c, bid, False)


def summary(c, bid, reused):
    result = {
        "batch": bid,
        "reused": reused,
        "counts": {},
        "amount_minor": {},
        "issues": [],
    }
    for r in c.execute(
        "SELECT id,line,payload,status,reason FROM evidence WHERE batch=?", (bid,)
    ):
        key = r["status"]
        result["counts"][key] = result["counts"].get(key, 0) + 1
        try:
            n = minor(json.loads(r["payload"])["amount"])
        except ValueError:
            n = None
        total = result["amount_minor"].get(key, 0)
        result["amount_minor"][key] = (
            total + n if n is not None and total is not None else None
        )
        if key == "review":
            result["issues"].append(
                {"id": r["id"], "line": r["line"], "reason": r["reason"]}
            )
    return result


def resolve(c, ident, decision, reason, changes):
    row = c.execute(
        "SELECT * FROM evidence WHERE id=? AND status='review'", (ident,)
    ).fetchone()
    need(row and reason.strip(), "待审项或复核依据缺失")
    r = json.loads(row["payload"])
    if decision == "duplicate":
        target = c.execute(
            "SELECT * FROM evidence WHERE id=? AND status='posted'",
            (changes.get("target"),),
        ).fetchone()
        need(target and target["journal_id"], "须指定已入账凭证")
        match = json.loads(target["payload"])
        need(
            minor(match["amount"]) == minor(r["amount"])
            and match["currency"] == r["currency"],
            "重复凭证金额或币种不符",
        )
        if r.get("role") == "channel":
            need(
                any(x["id"] == target["id"] for x in channel_match.candidates(c, r)),
                "所选凭证与扣款账户、日期、币种、金额或订单号不一致",
            )
        writable(c, row["day"] or target["day"])
        status, jid = "duplicate", target["journal_id"]
    elif decision == "reject":
        if row["day"]:
            writable(c, row["day"])
        status, jid = "rejected", None
    else:
        need(
            decision == "post"
            and not set(changes)
            - {
                "kind",
                "ref",
                "peer",
                "category",
                "essential",
                "splits",
                "interest_minor",
                "booked_on",
                "member",
            },
            "不支持该修订",
        )
        r.update(changes)
        r["manual_category"] = bool(changes.get("category"))
        jid = economic(c, row["profile"], r)
        status = "posted"
    c.execute(
        "UPDATE evidence SET status=?,reason=?,day=?,journal_id=? WHERE id=?",
        (status, reason, r.get("booked_on"), jid, ident),
    )
    if decision == "post" and changes.get("category") and r.get("kind") == "expense":
        settings.propose(c, jid, changes["category"], changes.get("essential"))
    channel_match.propagate(c, ident)
    if r.get("source"):
        channel_match.refresh(c)
    audit(
        c,
        "review",
        {"row": ident, "decision": decision, "reason": reason, "changes": changes},
    )
    return {"id": ident, "status": status, "journal": jid}


def reclassify(c, ident, category, essential, reason):
    p = c.execute(
        "SELECT p.*, j.day FROM posting p JOIN journal j ON j.id=p.journal_id WHERE p.id=? AND p.account='_expense'",
        (ident,),
    ).fetchone()
    need(
        p
        and p["amount"] > 0
        and reason.strip()
        and category
        and essential in ("0", "1"),
        "缺原费用行、分类或依据",
    )
    need(
        not c.execute(
            "SELECT 1 FROM journal WHERE kind='reclassify' AND reference=?",
            (str(ident),),
        ).fetchone(),
        "该行已重分类；继续调整请指定新费用行",
    )
    purchase = c.execute(
        "SELECT ref FROM relation WHERE journal_id=? AND kind IN ('purchase','purchase_class')",
        (p["journal_id"],),
    ).fetchone()
    if purchase:
        need(
            not c.execute(
                "SELECT 1 FROM relation WHERE kind='refund' AND ref=?", (purchase[0],)
            ).fetchone(),
            "原单已有退款，须联合复核原购与退款的分类",
        )
    jid = post(
        c,
        p["day"],
        "reclassify",
        [
            line("_expense", -p["amount"], p["category"], p["essential"], p["member"]),
            line("_expense", p["amount"], category, int(essential), p["member"]),
        ],
        str(ident),
    )
    if purchase:
        c.execute(
            "INSERT INTO relation VALUES('purchase_class',?,?,0,'classification')",
            (purchase[0], jid),
        )
    audit(
        c,
        "reclassify",
        {"source_posting": ident, "journal": jid, "reason": reason},
    )
    settings.propose(c, p["journal_id"], category, essential)
    return {"journal": jid}
