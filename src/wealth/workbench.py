"""Local opt-in write surface. All mutations use the same domain commands as the CLI."""

import base64
import csv
import hmac
import json
import secrets
import sqlite3
from contextlib import closing
from urllib.parse import parse_qs

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from . import channel_match, db, exports, imports, insights, reports, settings, views
from .quarter import FIXTURES
from .views import frame, issues, label, link, safe, section, table, yuan

FILE_LIMIT = 700_000


def field(name, title, value="", kind="text", required=False):
    return f'<label>{safe(title)}<input name="{name}" type="{kind}" value="{safe(value)}" {"required" if required else ""}></label>'


def hidden(k, v):
    return f'<input type="hidden" name="{k}" value="{safe(v)}">'


def options(name, items, chosen=None):
    return (
        '<select name="'
        + name
        + '">'
        + "".join(
            f'<option value="{safe(k)}" {"selected" if k == chosen else ""}>{safe(v)}</option>'
            for k, v in items
        )
        + "</select>"
    )


def form(action, m, csrf, fields, button):
    return (
        f'<form class="fields" method="post" action="/actions/{action}">'
        + hidden("csrf", csrf)
        + hidden("month", m)
        + fields
        + f"<button>{safe(button)}</button></form>"
    )


def setup_page(c, m, csrf):
    start, _ = db.bounds(m)
    sources = list(exports.NAMES.items())

    def profile_fields(config):
        return (
            field(
                "owner",
                "资金归属（家庭或成员别名）",
                config.get("owner", "家庭"),
                required=True,
            )
            + "<label>账单来源"
            + options("source", sources, config.get("source"))
            + "</label>"
            + '<label>钱包付款方式映射，每行填 付款方式=扣款账户<textarea name="bindings">'
            + safe(
                "\n".join(k + "=" + v for k, v in config.get("bindings", {}).items())
            )
            + "</textarea></label>"
        )

    new = (
        field("account", "账户别名（英文字母开头）", required=True)
        + "<label>类型"
        + options("kind", [("asset", "资产"), ("liability", "负债")])
        + "</label>"
    )
    new += field("opening_day", "建账日", start, "date", True) + field(
        "opening", "建账日交易前的余额（元，欠款填正数）", "0", required=True
    )
    new += (
        '<label><input type="checkbox" name="liquid" value="yes">可动用现金</label>'
        + profile_fields({})
    )
    body = section(
        "建立账户",
        "<p>先建扣款的银行卡，再建钱包。每户分别填写独立账单的起点。</p>"
        + form("account-create", m, csrf, new, "创建账户"),
    )
    for a in c.execute(
        "SELECT id FROM account WHERE kind IN ('asset','liability') ORDER BY id"
    ):
        config = settings.profile(c, a[0])
        body += section(
            "账户 " + a[0],
            form(
                "account-profile",
                m,
                csrf,
                hidden("account", a[0]) + profile_fields(config),
                "保存归属与来源",
            ),
        )
    return body + link("进入账务工作台", "/workbench", month=m)


def rule_forms(c, m, csrf):
    items = [
        (r["id"], dict(r))
        for r in c.execute("SELECT * FROM rule ORDER BY priority DESC,id")
    ]
    items += [
        (r["key"], json.loads(r["value"]))
        for r in c.execute("SELECT * FROM config WHERE key LIKE 'proposal:%'")
    ]
    controls = ""
    for ident, v in [*items, ("", {})]:
        controls += form(
            "rule-save",
            m,
            csrf,
            hidden("ident", ident)
            + field("pattern", "商户或摘要关键词", v.get("pattern", ""), required=True)
            + field("category", "费用类别", v.get("category", ""), required=True)
            + options(
                "essential", [("1", "必要"), ("0", "可选")], str(v.get("essential", 1))
            )
            + field("priority", "优先级", v.get("priority", 100), "number", True),
            "确认建议规则" if ident.startswith("proposal:") else "保存规则",
        )
        if ident:
            controls += form(
                "rule-remove",
                m,
                csrf,
                hidden("ident", ident),
                "忽略建议" if ident.startswith("proposal:") else "停用规则",
            )
    return "<details><summary>分类规则与待确认建议</summary>" + controls + "</details>"


def workspace(c, m, csrf, sample=None):
    start, end = db.bounds(m)
    accounts = [
        x[0]
        for x in c.execute(
            "SELECT id FROM account WHERE statement_required=1 AND opening_day<=? ORDER BY id",
            (end,),
        )
    ]
    if not accounts:
        return setup_page(c, m, csrf)
    locked = c.execute(
        "SELECT version FROM closed WHERE month=? AND active=1", (m,)
    ).fetchone()
    body = f'<form class="controls"><label>办理月份<input name="month" type="month" required value="{m}"></label><button>切换月份</button></form>'
    body += link("账户、归属与账单来源", "/setup", month=m)
    if locked:
        return body + section(
            "本月已结",
            f"<p>冻结版本 v{locked[0]}。</p>"
            + link("查看本月报告", "/months/" + m)
            + "　"
            + link("办理下月", "/workbench", month=insights.next_month(m)),
        )
    practice = (
        m == "2026-07"
        and c.execute("SELECT 1 FROM config WHERE key='synthetic_quarter'").fetchone()
    )
    samples = {"bank", "wallet", "card", "statements"}
    db.need(sample is None or practice and sample in samples, "练习样本不可用")
    raw = (
        (FIXTURES / "2026-07" / (sample + ".csv")).read_text()
        if sample in {"bank", "card", "wallet"}
        else ""
    )
    fields = (
        "<label>来源账户"
        + options("profile", [(a, label(a)) for a in accounts], sample)
        + "</label>"
    )
    fields += (
        '<label>选择账单文件<input type="file" id="csv-file" accept=".csv,.xlsx,.tsv,.txt"></label>'
        + '<label>绑卡映射（每行一个）<textarea name="funding" rows="2" placeholder="合成银行信用卡(1234)=card"></textarea></label>'
        + hidden("upload", "")
        + '<label style="width:100%">账单文本或所选文件<textarea name="csv" rows="5" placeholder="粘贴通用 CSV 或选择文件">'
        + safe(raw)
        + '</textarea></label><script defer src="/local/import.js"></script>'
    )
    if practice:
        body += section(
            "7 月合成练习",
            "按银行、信用卡分别预览并确认，钱包本月无流水。银行账单有一笔 180 元门诊扣款待分类。<p>"
            + link("载入银行样例", "/workbench", month=m, sample="bank")
            + "　"
            + link("载入信用卡样例", "/workbench", month=m, sample="card")
            + "　"
            + link("载入独立对账单", "/workbench", month=m, sample="statements")
            + "</p>",
        )
    body += section(
        "导入账单",
        '<p>支持微信、支付宝、人民币信用卡的 CSV 或 XLSX，以及通用 CSV。支付平台选钱包，信用卡选负债账户。映射使用导出文件内的付款方式原文及本地账户编号。</p><p class="sub">本地账户：'
        + safe("、".join(accounts))
        + "</p>"
        + form("preview", m, csrf, fields, "预览账单"),
    )
    reviews = c.execute(
        "SELECT * FROM evidence WHERE status='review' AND (day IS NULL OR day<=?) ORDER BY id",
        (end,),
    ).fetchall()
    queue = ""
    for r in reviews:
        rec = json.loads(r["payload"])
        if rec.get("role") == "channel":
            matches = channel_match.candidates(c, rec)
            choices = [
                (
                    str(x["id"]),
                    f"#{x['id']} · {x['profile']} · 交易 {x['trade_day']} / 入账 {x['day']} · {x['description']} · {x['bank_ref'] or '无银行流水号'} · {x['order'] or '无渠道订单号'}",
                )
                for x in matches
            ]
            queue += f"<h3>#{r['id']} · {safe(rec['description'])} · {safe(rec['amount'])} 元</h3><p>{safe(rec['trade_day'])} · 钱包订单 {safe(rec.get('network_id') or '无编号')} · 付款方式 {safe(rec['payment_method'])}。请依据原始凭证选择扣款记录。</p>"
            if choices:
                fields = (
                    hidden("id", r["id"])
                    + hidden("decision", "duplicate")
                    + "<label>扣款凭证"
                    + options("target", [("", "请选择"), *choices])
                    + "</label>"
                    + field("reason", "关联依据", required=True)
                )
                queue += form("resolve", m, csrf, fields, "确认关联，不再记账")
            else:
                queue += "<p>暂无可关联凭证，请先导入对应银行卡明细，或核实付款方式与账期。</p>"
            queue += form(
                "resolve",
                m,
                csrf,
                hidden("id", r["id"])
                + hidden("decision", "reject")
                + field("reason", "排除依据", required=True),
                "排除此凭证",
            )
            continue
        content = (
            hidden("id", r["id"])
            + "<label>决定"
            + options(
                "decision",
                [
                    ("post", "确认入账"),
                    ("duplicate", "关联已有凭证"),
                    ("reject", "驳回"),
                ],
            )
            + "</label>"
        )
        content += (
            "<label>经济类型"
            + options(
                "kind",
                [
                    (k, views.KINDS.get(k, k))
                    for k in (
                        "expense",
                        "income",
                        "refund",
                        "transfer",
                        "card_payment",
                        "advance",
                        "reimbursement",
                        "broker_transfer",
                        "loan",
                        "repay",
                        "investment_income",
                    )
                ],
                rec.get("kind"),
            )
            + "</label>"
        )
        content += (
            field("category", "分类", rec.get("category", ""))
            + "<label>必要性"
            + options("essential", [("1", "必要"), ("0", "可选"), ("", "待定")])
            + "</label>"
        )
        content += (
            field("reason", "处理依据", required=True)
            + "<details><summary>关联凭证、拆分与补充字段</summary>"
            + field("ref", "原单或配对号", rec.get("ref", ""))
            + field("peer", "对侧账户", rec.get("peer", ""))
            + field("target", "已有凭证编号")
            + field("booked_on", "修正入账日", r["day"] or "", "date")
            + field("splits", "分类拆分 JSON")
            + field("interest", "还款利息（元）")
            + "</details>"
        )
        queue += (
            f"<h3>#{r['id']} {safe(rec.get('description', ''))} · {safe(rec.get('amount', ''))} {safe(rec.get('currency', ''))}</h3><p>{safe(label(r['profile']))} · 来源行 {r['line']} · {safe(r['reason'])}</p>"
            + form("resolve", m, csrf, content, "保存复核决定")
        )
    body += section("待审凭证", queue or "<p>当前无待审凭证。</p>")
    unclassified = c.execute(
        """SELECT p.id,p.amount,j.day FROM posting p JOIN journal j ON j.id=p.journal_id WHERE p.category='待分类支出' AND p.account='_expense'
        AND j.day BETWEEN ? AND ? AND j.kind<>'reclassify' AND NOT EXISTS(SELECT 1 FROM journal r WHERE r.kind='reclassify' AND r.reference=CAST(p.id AS TEXT))""",
        (start, end),
    ).fetchall()
    if unclassified:
        controls = ""
        for row in unclassified:
            controls += form(
                "classify",
                m,
                csrf,
                hidden("id", row["id"])
                + f"<p>{row['day']} · {yuan(row['amount'])}</p>"
                + field("category", "费用类别", required=True)
                + "<label>必要性"
                + options("essential", [("1", "必要"), ("0", "可选")])
                + "</label>"
                + field("reason", "分类依据", required=True),
                "确认分类",
            )
        body += section("已入账待分类费用", controls)
    classified = c.execute(
        """SELECT p.id,p.category,p.amount,j.day FROM posting p JOIN journal j ON j.id=p.journal_id
        WHERE p.account='_expense' AND p.amount>0 AND p.category<>'待分类支出' AND j.day BETWEEN ? AND ? AND NOT EXISTS(
        SELECT 1 FROM journal r WHERE r.kind='reclassify' AND r.reference=CAST(p.id AS TEXT)) ORDER BY j.day DESC,p.id""",
        (start, end),
    ).fetchall()
    if classified:
        choices = [
            (
                str(x["id"]),
                f"#{x['id']} · {x['day']} · {x['category']} · {yuan(x['amount'])}",
            )
            for x in classified
        ]
        body += (
            "<details><summary>纠正已入账费用的分类</summary>"
            + form(
                "classify",
                m,
                csrf,
                "<label>费用行"
                + options("id", choices)
                + "</label>"
                + field("category", "正确类别", required=True)
                + options("essential", [("1", "必要"), ("0", "可选")])
                + field("reason", "纠正依据", required=True),
                "保存分类并生成建议",
            )
            + "</details>"
        )
    matches = reports.payment_matches(c, m)
    if matches:
        controls = ""
        for x in matches:
            controls += form(
                "settle",
                m,
                csrf,
                hidden("plan", x["id"])
                + hidden("journal", x["journal"])
                + f"<p>{safe(x['id'])} · {x['day']} · {yuan(x['amount'])}　"
                + link("核对付款凭证", "/transactions", as_of=end, journal=x["journal"])
                + "</p>",
                "确认已付",
            )
        body += section("匹配到期付款", controls)
    stored = {
        x["account"]: x
        for x in c.execute(
            "SELECT * FROM statement WHERE start>=? AND end=? ORDER BY start",
            (start, end),
        )
    }
    example = {}
    if sample == "statements":
        example = {
            v["account"]: v
            for v in json.loads((FIXTURES / "2026-07" / "statements.json").read_text())[
                "statements"
            ]
        }
    fields = ""
    for a in accounts:
        x = example.get(a) or stored.get(a)
        opening = (
            (x.get("opening_minor") if a in example else x["opening"]) if x else None
        )
        ending = (
            (x.get("closing_minor") if a in example else x["closing"]) if x else None
        )
        shown = lambda n: "" if n is None else f"{n / 100:.2f}"
        fields += (
            "<fieldset><legend>"
            + safe(label(a))
            + "</legend>"
            + field("opening_" + a, "账单期初（元）", shown(opening), required=True)
            + field("closing_" + a, "账单期末（元）", shown(ending), required=True)
            + "</fieldset>"
        )
    check = reports.reconcile(c, m)
    body += section(
        "逐户对账",
        "<p>填写来源账单的期初和期末金额。信用卡按正欠款填写。</p>"
        + form("statements", m, csrf, fields, "核对并保存账单")
        + issues(check["issues"])
        + table(
            ["账户", "期初差额", "期末差额"],
            [
                (
                    label(k),
                    yuan(v["statements"][-1]["opening_diff_minor"]),
                    yuan(v["statements"][-1]["closing_diff_minor"]),
                )
                for k, v in check["accounts"].items()
                if v["statements"]
            ],
        ),
    )
    body += rule_forms(c, m, csrf)
    body += form(
        "inventory-review",
        m,
        csrf,
        field("basis", "核对家庭全部现金、负债及付款计划的依据", required=True)
        + "".join(
            field(
                "margin_" + a, a + " 券商账户内已核实专用于还融资的可用现金（元）", ""
            )
            for a in settings.get(c, "investment_accounts", [])
        ),
        "确认本期盘点",
    )
    body += section(
        "确认月结",
        form(
            "close",
            m,
            csrf,
            "<p>结清后保留该版本；仍有差异时会列出原因。</p>",
            "结清本月",
        ),
    )
    extra = form(
        "budget",
        m,
        csrf,
        field("category", "预算类别", required=True)
        + field("amount", "本月额度（元）", required=True),
        "保存预算",
    )
    extra += form(
        "plan",
        m,
        csrf,
        field("item", "付款项目", required=True)
        + "<label>账户"
        + options("account", [(a, label(a)) for a in accounts])
        + "</label>"
        + field("amount", "应付金额（元）", required=True)
        + field("effective", "生效日", start, "date", True)
        + field("due", "到期或月付结束日", "", "date", True)
        + "<label>储备处理"
        + options("treatment", views.TREAT.items())
        + "</label>",
        "登记付款计划",
    )
    extra += form(
        "proof",
        m,
        csrf,
        "<label>确认类型"
        + options(
            "kind",
            [("in_transit", "内部转账在途"), ("broker_received", "银证划拨到账")],
        )
        + "</label>"
        + field("ref", "原配对号或划拨号", required=True)
        + field("date", "凭证日期", "", "date", True)
        + field("amount", "金额（元）", required=True)
        + field("basis", "凭证依据", required=True),
        "登记划拨依据",
    )
    body += (
        "<details><summary>预算、付款计划与划拨依据</summary>" + extra + "</details>"
    )
    return body


async def submitted(req):
    db.need(
        req.headers.get("content-type", "").split(";")[0]
        == "application/x-www-form-urlencoded",
        "表单类型无效",
    )
    raw = bytearray()
    async for chunk in req.stream():
        db.need(len(raw) + len(chunk) <= 4_000_000, "输入过大")
        raw.extend(chunk)
    parsed = parse_qs(raw.decode(), keep_blank_values=True, max_num_fields=300)
    db.need(all(len(v) == 1 for v in parsed.values()), "表单字段重复")
    return {k: v[0] for k, v in parsed.items()}


def import_effects(c, batch):
    detail = [
        dict(row)
        for row in c.execute(
            "SELECT line,status,reason,journal_id FROM evidence WHERE batch=? ORDER BY line",
            (batch,),
        )
    ]
    by_journal = {}
    for row in c.execute(
        """SELECT DISTINCT p.id,p.journal_id,p.account,p.category,p.essential,p.amount,p.member FROM posting p JOIN evidence e ON e.journal_id=p.journal_id WHERE e.batch=? ORDER BY p.id""",
        (batch,),
    ):
        by_journal.setdefault(row["journal_id"], []).append(dict(row))
    for r in detail:
        r["postings"] = by_journal.get(r["journal_id"], [])
    linked = [
        dict(row)
        for row in c.execute(
            """SELECT e.profile,e.line,e.external_id,e.journal_id
        FROM evidence e JOIN evidence a ON a.journal_id=e.journal_id
        WHERE a.batch=? AND a.status='posted' AND e.batch<>?
        AND e.status='duplicate' AND json_extract(e.payload,'$.role')='channel'
        ORDER BY e.id""",
            (batch, batch),
        )
    ]
    return detail, linked


def simulation(c, profile, checksum, rows):
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as tmp:
        c.backup(tmp)
        tmp.row_factory = sqlite3.Row
        tmp.execute("PRAGMA foreign_keys=ON")
        with db.tx(tmp):
            result = imports.apply(tmp, profile, checksum, rows)
            return result, import_effects(tmp, result["batch"])


def register(app, path, enabled):
    signing_key = secrets.token_bytes(32)

    @app.get("/local/import.js")
    def file_loader():
        script = """const file=document.getElementById('csv-file');if(file)file.onchange=async()=>{
        const f=file.files[0];if(!f)return;const area=file.form.elements.csv,raw=file.form.elements.upload,button=file.form.querySelector('button');
        raw.value='';if(f.size>700000){area.value='';alert('文件超过 700 KB');return}
        button.disabled=true;try{const bytes=new Uint8Array(await f.arrayBuffer());let binary='';for(const b of bytes)binary+=String.fromCharCode(b);
        raw.value=btoa(binary);area.value="已选择："+f.name;area.oninput=()=>{raw.value=''};}catch{raw.value='';area.value='';alert('无法读取所选文件')}finally{button.disabled=false}
        };"""
        return Response(script, media_type="application/javascript")

    @app.post("/actions/{action}")
    async def actions(req: Request, action: str):
        if not req.session.get("ok"):
            return JSONResponse({"error": "请先登录"}, 401)
        if not enabled:
            return JSONResponse({"error": "当前以只读模式运行"}, 403)
        if req.headers.get("origin") != str(req.base_url).rstrip("/"):
            return JSONResponse({"error": "来源无效"}, 403)
        m = None
        try:
            f = await submitted(req)
            csrf = req.session.get("write_csrf", "")
            if not csrf or not hmac.compare_digest(
                csrf.encode(), f.get("csrf", "").encode()
            ):
                return JSONResponse({"error": "表单已失效"}, 403)
            m = f["month"]
            start, end = db.bounds(m)
            back = link("返回账务工作台", "/workbench", month=m)
            with closing(db.connect(path, readonly=action == "preview")) as c:
                if action in ("preview", "commit"):
                    profile = f["profile"]
                    raw = (
                        base64.b64decode(f["upload"], validate=True)
                        if f.get("upload")
                        else f.get("csv", "").encode()
                    )
                    db.need(
                        0 < len(raw) <= FILE_LIMIT, "请选择有效的账单文件，最大 700 KB"
                    )
                    funding = f.get("funding", "")
                    bill = exports.read(
                        raw,
                        ledger=c,
                        month=m,
                        bindings=settings.profile(c, profile).get("bindings", {})
                        | exports.funding_map(funding.splitlines()),
                    )
                    checksum, rows = bill.checksum, bill.rows
                    db.need(
                        rows
                        and all(
                            not r["booked_on"] or r["booked_on"][:7] == m for r in rows
                        ),
                        "文件为空或月份与当前工作台不符",
                    )

                    def seal(plan):
                        return hmac.digest(
                            signing_key,
                            db.packed(
                                [csrf, m, profile, checksum, funding, plan]
                            ).encode(),
                            "sha256",
                        ).hex()

                    if action == "preview":
                        _, plan = simulation(c, profile, checksum, rows)
                        detail, linked = plan
                        fields = (
                            hidden("profile", profile)
                            + hidden("upload", base64.b64encode(raw).decode())
                            + hidden("proof", seal(plan))
                            + hidden("funding", funding)
                        )
                        statuses = {
                            "posted": "可入账",
                            "review": "待复核",
                            "duplicate": "重复凭证",
                            "rejected": "已驳回",
                        }
                        preview = (
                            f"<p>{exports.NAMES[bill.source]} · 当前账期 {m} · {len(rows)} 行；其他月份 {bill.outside} 行未纳入。</p>"
                            + table(
                                [
                                    "来源行",
                                    "入账日",
                                    "说明",
                                    "付款方式",
                                    "金额（元）",
                                    "费用类别",
                                    "状态 / 原因",
                                ],
                                [
                                    (
                                        v["line"],
                                        r["booked_on"],
                                        r["description"],
                                        r.get("payment_method", "") or "—",
                                        r["amount"],
                                        "、".join(
                                            x["category"]
                                            for x in v["postings"]
                                            if x["account"] == "_expense"
                                            and x["category"]
                                        )
                                        or "—",
                                        statuses.get(v["status"], v["status"])
                                        + (" · " + v["reason"] if v["reason"] else ""),
                                    )
                                    for v, r in zip(detail, rows, strict=True)
                                ],
                            )
                        )
                        if linked:
                            preview += section(
                                "关联到本批扣款的既有渠道凭证",
                                table(
                                    ["钱包", "来源行", "渠道订单号"],
                                    [
                                        (
                                            x["profile"],
                                            x["line"],
                                            x["external_id"] or "—",
                                        )
                                        for x in linked
                                    ],
                                ),
                            )
                        return HTMLResponse(
                            frame(
                                "账单预览",
                                section("提交前核对", preview)
                                + form("commit", m, csrf, fields, "确认导入")
                                + back,
                                d=end,
                                workbench=True,
                            )
                        )
                    with db.tx(c):
                        result = imports.apply(c, profile, checksum, rows)
                        plan = import_effects(c, result["batch"])
                        db.need(
                            hmac.compare_digest(f.get("proof", ""), seal(plan)),
                            "预览已变化，请重新预览",
                        )
                else:
                    with db.tx(c):
                        if action in ("account-create", "account-profile"):
                            a = f["account"].strip()
                            if action == "account-create":
                                account = {
                                    "id": a,
                                    "kind": f["kind"],
                                    "opening_day": f["opening_day"],
                                    "opening_minor": db.minor(f["opening"]),
                                    "statement_required": True,
                                    "liquid": f.get("liquid") == "yes",
                                }
                                if not c.execute(
                                    "SELECT 1 FROM config WHERE key='setup'"
                                ).fetchone():
                                    db.setup(c, {"accounts": [account]})
                                else:
                                    db.account_add(c, account)
                            settings.set_profile(
                                c,
                                a,
                                f["owner"],
                                f["source"],
                                exports.funding_map(f.get("bindings", "").splitlines()),
                            )
                            return RedirectResponse("/setup?month=" + m, 303)
                        elif action == "rule-save":
                            settings.maintain_rule(
                                c,
                                f["ident"],
                                f["pattern"],
                                f["category"],
                                f["essential"],
                                int(f["priority"]),
                            )
                        elif action == "rule-remove":
                            ident = f["ident"]
                            if ident.startswith("proposal:"):
                                c.execute("DELETE FROM config WHERE key=?", (ident,))
                            else:
                                db.need(
                                    c.execute(
                                        "SELECT 1 FROM rule WHERE id=?", (ident,)
                                    ).fetchone(),
                                    "未知规则",
                                )
                                settings.put(c, "disabled_rule:" + ident, True)
                            db.audit(c, "rule_removed", {"id": ident})
                        elif action == "inventory-review":
                            reports.record_statements(
                                c,
                                {
                                    "statements": [],
                                    "plan_reviews": [
                                        {
                                            "as_of": end,
                                            "basis": f["basis"],
                                            "broker_cash_reserved": {
                                                a: db.minor(f["margin_" + a])
                                                for a in settings.get(
                                                    c, "investment_accounts", []
                                                )
                                                if f.get("margin_" + a)
                                            },
                                        }
                                    ],
                                },
                            )
                        elif action == "resolve":
                            row = c.execute(
                                "SELECT day FROM evidence WHERE id=? AND status='review'",
                                (int(f["id"]),),
                            ).fetchone()
                            db.need(
                                row and (not row["day"] or row["day"] <= end),
                                "待审项不属于本次复核",
                            )
                            changes = {
                                k: f[k]
                                for k in (
                                    "kind",
                                    "ref",
                                    "peer",
                                    "category",
                                    "essential",
                                    "booked_on",
                                )
                                if f.get(k)
                            }
                            if f.get("splits"):
                                changes["splits"] = json.loads(f["splits"])
                            if f.get("interest"):
                                changes["interest_minor"] = db.minor(f["interest"])
                            if f["decision"] == "duplicate":
                                changes = {"target": int(f["target"])}
                            imports.resolve(
                                c, int(f["id"]), f["decision"], f["reason"], changes
                            )
                        elif action == "budget":
                            reports.set_budget(
                                c, m, f["category"].strip(), db.minor(f["amount"])
                            )
                        elif action == "plan":
                            db.need(
                                start <= db.day(f["effective"]) <= end,
                                "生效日必须位于办理月份",
                            )
                            reports.add_obligation(
                                c,
                                {
                                    "id": f["item"].strip(),
                                    "account": f["account"],
                                    "amount_minor": db.minor(f["amount"]),
                                    "effective_on": f["effective"],
                                    "due": f["due"],
                                    "treatment": f["treatment"],
                                },
                            )
                        elif action == "proof":
                            proof_day = db.day(f["date"])
                            db.need(start <= proof_day <= end, "凭证日期不在办理月份")
                            amount = db.minor(f["amount"])
                            kind = f["kind"]
                            if kind == "broker_received":
                                match = c.execute(
                                    """SELECT 1 FROM journal j JOIN posting p ON p.journal_id=j.id WHERE j.kind='broker_transfer' AND j.reference=? AND j.day<=? AND p.account='_clearing' AND abs(p.amount)=?""",
                                    (f["ref"], proof_day, amount),
                                ).fetchone()
                            else:
                                match = c.execute(
                                    """SELECT 1 FROM relation r JOIN journal j ON j.id=r.journal_id WHERE r.kind='transfer' AND r.ref=? AND j.day<=? GROUP BY r.ref HAVING sum(r.amount)=?""",
                                    (f["ref"], proof_day, -amount),
                                ).fetchone()
                            db.need(match, "缺少匹配的划拨或在途凭证")
                            reports.record_statements(
                                c,
                                {
                                    "statements": [],
                                    "confirmations": [
                                        {
                                            "kind": kind,
                                            "reference": f["ref"],
                                            "day": proof_day,
                                            "amount_minor": amount,
                                            "basis": f["basis"],
                                        }
                                    ],
                                },
                            )
                        elif action == "settle":
                            reports.settle_payment(c, m, f["plan"], int(f["journal"]))
                        elif action == "classify":
                            row = c.execute(
                                "SELECT j.day FROM posting p JOIN journal j ON j.id=p.journal_id WHERE p.id=?",
                                (int(f["id"]),),
                            ).fetchone()
                            db.need(row and start <= row[0] <= end, "类别调整月份不符")
                            imports.reclassify(
                                c,
                                int(f["id"]),
                                f["category"],
                                f["essential"],
                                f["reason"],
                            )
                        elif action == "statements":
                            accounts = [
                                r[0]
                                for r in c.execute(
                                    "SELECT id FROM account WHERE statement_required=1 AND opening_day<=?",
                                    (end,),
                                )
                            ]
                            obj = {
                                "statements": [
                                    {
                                        "account": a,
                                        "start": max(
                                            start, imports.lookup(c, a)["opening_day"]
                                        ),
                                        "end": end,
                                        "opening_minor": db.minor(f["opening_" + a]),
                                        "closing_minor": db.minor(f["closing_" + a]),
                                    }
                                    for a in accounts
                                ]
                            }
                            reports.record_statements(c, obj)
                        elif action == "close":
                            reports.close(c, m)
                            return RedirectResponse("/months/" + m, 303)
                        else:
                            return JSONResponse({"error": "不存在"}, 404)
            return RedirectResponse("/workbench?month=" + m, 303)
        except (ValueError, KeyError, TypeError, sqlite3.Error, csv.Error) as exc:
            msg = (
                str(exc)
                if isinstance(exc, ValueError)
                else "输入不完整、记录冲突或存储暂不可用"
            )
            return HTMLResponse(
                frame(
                    "请复核本次操作",
                    issues([msg]) + link("返回工作台", "/workbench", month=m),
                    links=False,
                ),
                422,
            )
