from decimal import Decimal
from html import escape
from urllib.parse import urlencode

from . import insights, reports

STYLE = """
:root{color-scheme:light;--ink:#172e28;--muted:#53655c;--line:#d3dbcf;--paper:#f6f7f0;--accent:#216753}
*{box-sizing:border-box}body{margin:0;background:var(--paper);color:var(--ink);font:16px/1.55 "PingFang SC","Microsoft YaHei",sans-serif}
header{background:#193e32;color:white}header div,main{max-width:1100px;margin:auto;padding:20px 28px}header div,nav,.bar{display:flex;align-items:center;gap:20px;flex-wrap:wrap}
header strong{margin-right:auto;font-size:19px}nav a{color:inherit;text-decoration:none}a{color:var(--accent);text-underline-offset:4px}a:hover{text-decoration:underline}
main{padding-top:36px}h1{font-size:clamp(28px,5vw,48px);letter-spacing:-.045em;margin:0 0 8px}h2{font-size:20px;margin:0 0 13px}p{margin:6px 0 16px}
.sub,small{color:var(--muted)}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,218px),1fr));gap:14px;margin:20px 0}
.card,section{background:#fff;border:1px solid var(--line);border-radius:12px;padding:22px}.card b{font:600 clamp(23px,3.1vw,38px)/1.5 ui-monospace,monospace;display:block}.card:first-child{background:#dbebe0}
section{margin:16px 0;overflow:auto}table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}td,th{padding:10px 8px;border-bottom:1px solid var(--line);text-align:left;white-space:nowrap}th{color:var(--muted);font-size:13px}td:last-child,th:last-child{text-align:right}
input,button,select{font:inherit;padding:8px 12px;border:1px solid var(--line);border-radius:6px}button{background:var(--accent);color:white;cursor:pointer}.warn{border-left:4px solid #b8772d;padding-left:12px}
@media(max-width:600px){main,header div{padding:16px}nav{gap:12px}.grid{grid-template-columns:1fr 1fr}.card,section{padding:14px}}
"""


def safe(x):
    return escape(str(x), quote=True)


def yuan(n):
    return "待补全" if n is None else f"¥{Decimal(n) / 100:,.2f}"


def table(headers, rows):
    head = "".join("<th>" + safe(v) + "</th>" for v in headers)
    body = "".join(
        "<tr>" + "".join("<td>" + safe(v) + "</td>" for v in row) + "</tr>"
        for row in rows
    )
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def frame(title, content, links=True, *, d=None, workbench=False):
    nav = ""
    if links:
        when = ("?as_of=" + d) if d else ""
        items = [
            ("/", "总览"),
            ("/months/" + d[:7] if d else "/", "月报"),
            ("/wealth", "资产负债"),
            ("/safety", "财务安全"),
            ("/transactions", "流水"),
        ]
        if workbench:
            items.append(("/workbench", "办理账务"))
        else:
            items.append(("/review", "待审"))
        nav = "".join(f'<a href="{url}{when}">{label}</a>' for url, label in items)
    return f'<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>{safe(title)} · 个人财务驾驶舱</title><style>{STYLE}</style></head><body><header><div><strong>个人财务驾驶舱</strong><nav>{nav}</nav></div></header><main><h1>{safe(title)}</h1>{content}</main></body></html>'


def cards(items):
    return (
        '<div class="grid">'
        + "".join(
            f'<div class="card"><span>{safe(k)}</span><b>{safe(v)}</b></div>'
            for k, v in items
        )
        + "</div>"
    )


def section(title, body):
    return "<section><h2>" + safe(title) + "</h2>" + body + "</section>"


def issues(rows):
    return "".join('<p class="warn">' + safe(i) + "</p>" for i in rows)


def month_body(r):
    badge = "已结 v" + str(r["version"]) if r["version"] else "草稿"
    return (
        f'<p class="sub">{safe(r["month"])} · {badge} · CNY</p>'
        + issues(r["issues"])
        + cards(
            [
                ("家庭收入", yuan(r["income_minor"])),
                ("分类净支出", yuan(r["expense_minor"])),
                ("家庭结余", yuan(r["surplus_minor"])),
                (
                    "储蓄率",
                    (r["savings_pct"] + "%")
                    if r["savings_pct"] is not None
                    else "无可用收入分母",
                ),
            ]
        )
        + section(
            "支出与预算",
            table(
                ["类别", "实际", "预算", "剩余"],
                [
                    (
                        k,
                        yuan(x["actual_minor"]),
                        yuan(x["limit_minor"])
                        if x["limit_minor"] is not None
                        else "未设",
                        yuan(x["remaining_minor"])
                        if x["remaining_minor"] is not None
                        else "—",
                    )
                    for k, x in r["budgets"].items()
                ],
            ),
        )
        + section(
            "逐户对账",
            table(
                ["账户", "账单余额或欠款", "状态"],
                [
                    (k, yuan(x["balance_minor"]), "待核对" if x["issues"] else "已核对")
                    for k, x in r["accounts"].items()
                ],
            ),
        )
    )


STYLE += """
:root{--accent:#136650;--ink:#17382d;--paper:#f3f5ef}body{font-family:Inter,"PingFang SC",system-ui,sans-serif}
main{padding-bottom:70px}header strong{letter-spacing:.03em}nav a{font-size:14px}.pair{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px}.pair section{margin:0}
.keyline{font-size:19px;font-weight:570;margin-bottom:10px}.entry{display:flex;align-items:baseline;justify-content:space-between;gap:16px;padding:10px 0;border-bottom:1px solid var(--line)}
.entry b,.entry span:last-child{font-variant-numeric:tabular-nums}.entry:last-child{border:0}.plot{display:grid;grid-template-columns:64px 1fr 108px;align-items:center;gap:12px;margin:12px 0}.plot i{background:#52937c;height:12px;border-radius:2px}.plot span{text-align:right;font-variant-numeric:tabular-nums}
.controls,form.fields{display:flex;align-items:end;flex-wrap:wrap;gap:12px;margin:14px 0}form label{display:grid;gap:4px;font-size:14px}textarea{max-width:100%;width:100%;font:14px/1.5 ui-monospace,monospace}
details{border-bottom:1px solid var(--line);padding:10px 0}summary{cursor:pointer}.tag{font-size:13px;color:var(--muted)}
@media(max-width:720px){.pair{grid-template-columns:1fr}.card b{font-size:22px}.plot{grid-template-columns:60px 1fr 90px}nav{column-gap:10px}main{padding-bottom:40px}}
"""

NAMES = {
    "bank": "银行",
    "wallet": "钱包",
    "card": "信用卡",
    "_transit": "在途资金",
    "_clearing": "银证划拨",
    "receivable": "待报销款",
    "_expense": "家庭费用",
    "_income": "收入",
    "_equity": "期初权益",
}
KINDS = {
    "expense": "消费",
    "transfer": "内部转账",
    "card_payment": "信用卡还款",
    "income": "收入",
    "advance": "垫付",
    "reimbursement": "报销到账",
    "broker_transfer": "银证划拨",
    "refund": "退款",
    "opening": "期初余额",
    "reclassify": "分类调整",
}
TREAT = {"reserve": "一次性预留", "monthly": "另计月付款", "included": "已计入生活费"}


def label(k):
    return NAMES.get(k, k)


def link(text, path, **params):
    query = urlencode({k: v for k, v in params.items() if v is not None})
    return f'<a href="{safe(path + ("?" + query if query else ""))}">{safe(text)}</a>'


def entry(left, right):
    return f'<div class="entry"><span>{left}</span><b>{right}</b></div>'


def signed(n):
    return ("+" if n > 0 else "−" if n < 0 else "") + yuan(abs(n))


def toolbar(d, action, scope):
    return f'<form class="controls" action="{action}"><label>报告截止日<input name="as_of" type="date" value="{d}" required></label><button>切换日期</button><span class="tag">{safe(scope)}</span></form>'


def spending(v):
    d = v["as_of"]
    r = v["report"]
    delta = v["expense_change_minor"]
    intro = "需要两个相邻的完整已结月才能比较。"
    if delta is not None:
        direction = "增加" if delta >= 0 else "减少"
        intro = (
            f"较 {v['prior_month']} {direction} {yuan(abs(delta))}"
            if delta
            else "与上月支出持平"
        )
    parts = [
        f'<p class="keyline">{intro}</p>',
        '<p class="tag">类别 · 本期净支出 / 较上月变化</p>'
        if delta is not None
        else "",
    ]
    cats = r["categories_minor"]
    for k in sorted(
        cats.keys() | v["category_change_minor"].keys(),
        key=lambda k: (-abs(v["category_change_minor"].get(k, 0)), -cats.get(k, 0), k),
    ):
        change = v["category_change_minor"].get(k)
        comparison = (" · " + signed(change)) if change is not None else ""
        parts.append(
            entry(
                link(k, "/transactions", as_of=d, category=k),
                yuan(cats.get(k, 0)) + comparison,
            )
        )
    parts.append(
        table(
            ["净支出构成", "本期", "较上月"],
            [
                (
                    x["kind"],
                    yuan(x["amount_minor"]),
                    signed(x["change_minor"])
                    if x["change_minor"] is not None
                    else "待比较",
                )
                for x in v["expense_components"]
            ],
        )
    )
    return section("支出变化与来源", "".join(parts))


def trend(v):
    h = v["history"]
    if not h:
        return section("近三个月净支出", "尚无完整已结月。")
    scale = max(1, max(abs(x["expense_minor"]) for x in h))
    bars = "".join(
        f'<div class="plot">{link(x["month"], "/months/" + x["month"])}<i style="width:{100 * abs(x["expense_minor"]) / scale:.1f}%"></i><span>{yuan(x["expense_minor"])}</span></div>'
        for x in h
    )
    categories = sorted({k for x in h for k in x["categories"]})
    details = table(
        ["类别", *[x["month"] for x in h]],
        [[k, *[yuan(x["categories"].get(k, 0)) for x in h]] for k in categories],
    )
    return section(
        "近三个月净支出",
        bars + "<details><summary>比较各月分类</summary>" + details + "</details>",
    )


def cash(v):
    r = v["report"]
    d = v["as_of"]
    content = entry("家庭结余", yuan(r["surplus_minor"]))
    for k, x in v["cash_factors"].items():
        content += entry(
            link(
                (
                    (
                        "本期刷卡超过还款"
                        if x["amount_minor"] > 0
                        else "本期还款超过刷卡"
                    )
                    if k == "card"
                    else ("券商净入金" if x["amount_minor"] < 0 else "券商净出金")
                    if k == "_clearing"
                    else label(k) + "变动"
                ),
                "/transactions",
                as_of=d,
                account=k,
            ),
            signed(x["amount_minor"]),
        )
    content += entry("银行、钱包等可用现金净变动", signed(r["cash_change_minor"]))
    return section("结余去了哪里", content)


def payments(rows, d):
    if not rows:
        return "<p>截至该日没有已登记的待付款。</p>"
    return "".join(
        entry(
            link(
                x["due"] + " · " + label(x["account"]) + " / " + x["id"],
                "/payment",
                as_of=d,
                item=x["id"],
            ),
            yuan(x["amount"]) + " · " + TREAT[x["treatment"]],
        )
        for x in rows
    )


def payment_basis(c, d, ident):
    rows = reports.obligations(c, d)
    x = next((v for v in rows if v["id"] == ident), None)
    if x is None:
        raise KeyError("该截止日无此待付款")
    statement = c.execute(
        "SELECT end,closing FROM statement WHERE account=? AND end<=? ORDER BY end DESC LIMIT 1",
        (x["account"], d),
    ).fetchone()
    body = (
        entry("计划编号", safe(ident))
        + entry("账户", safe(label(x["account"])))
        + entry("到期日", safe(x["due"]))
        + entry("预留或付款金额", yuan(x["amount"]))
        + entry("储备处理", TREAT[x["treatment"]])
    )
    if statement:
        body += entry(
            "最近已登记账单余额 · " + statement["end"], yuan(statement["closing"])
        )
        body += link(
            "查看该账期的账户凭证",
            "/transactions",
            as_of=statement["end"],
            account=x["account"],
        )
    return section("付款依据", body)


STYLE += """
.card b{font-size:clamp(19px,2.25vw,30px);letter-spacing:-.035em;white-space:nowrap}
.plot{grid-template-columns:80px 1fr 110px}.plot a{white-space:nowrap}
.next{background:#e7eee4;border:1px solid #c8d6c6;border-radius:10px;margin:14px 0;padding:14px 20px;display:flex;justify-content:space-between;gap:12px;flex-wrap:wrap}
@media(max-width:720px){.card b{font-size:clamp(16px,5vw,22px)}.plot{grid-template-columns:72px 1fr 88px}.next{padding:12px}}
"""


def summary(c, v, w, s, workbench):
    d = v["as_of"]
    r = v["report"]
    mode = (
        "已结 v" + str(r["version"])
        if r["version"]
        else "期中累计"
        if r["status"] == "to_date"
        else "未结"
    )
    synth = c.execute(
        "SELECT 1 FROM config WHERE key='synthetic_quarter' OR (key='book_mode' AND value='synthetic')"
    ).fetchone()
    body = toolbar(
        d, "/", ("合成家庭账本 · " if synth else "家庭账本 · ") + mode + " · 人民币"
    )
    body += cards(
        [
            ("家庭净资产", yuan(w["net_asset_minor"])),
            ("本期结余", yuan(r["surplus_minor"])),
            ("本期净支出", yuan(r["expense_minor"])),
            (
                "账面储备（待核）" if s["coverage_issues"] else "可用储备",
                yuan(s["available_minor"]),
            ),
        ]
    )
    body += issues(w["issues"])
    pending = c.execute(
        "SELECT count(*) FROM evidence WHERE status='review' AND (day IS NULL OR day<=?)",
        (d,),
    ).fetchone()[0]
    if pending:
        body += section(
            "待核实的金额",
            f"<p>当前有 {pending} 条来源凭证待复核，月报金额可能变化。</p>"
            + link("查看待审项", "/workbench" if workbench else "/review", month=d[:7]),
        )
    upcoming = v["obligations"]
    if upcoming:
        x = upcoming[0]
        when = "逾期待复核" if x["due"] < d else "下一笔付款"
        body += (
            '<div class="next"><strong>'
            + safe(
                when
                + " · "
                + x["due"]
                + "　"
                + label(x["account"])
                + "　"
                + yuan(x["amount"])
            )
            + "</strong>"
            + link("查看付款依据", "/payment", as_of=d, item=x["id"])
            + "</div>"
        )
    else:
        body += '<p class="sub">截至所选日期，未登记待付款。</p>'
    body += '<div class="pair">' + spending(v) + cash(v) + "</div>" + trend(v)
    body += (
        link("打开当期月报", "/months/" + d[:7], as_of=d)
        + "　"
        + link("核实净资产变化", "/wealth", as_of=d)
    )
    if workbench:
        body += "　" + link(
            "办理下月账务", "/workbench", month=insights.next_month(d[:7])
        )
    return body


def net_worth(w, v):
    d = v["as_of"]
    b = v["bridge"]
    body = toolbar(d, "/wealth", "人民币 · 资产与融资同日汇总") + issues(w["issues"])
    body += cards(
        [
            ("家庭净资产", yuan(w["net_asset_minor"])),
            ("总资产", yuan(w["assets_minor"])),
            ("总负债", yuan(w["liabilities_minor"])),
        ]
    )
    chart = entry(
        link("家庭结余", "/months/" + d[:7], as_of=d), yuan(b["surplus_minor"])
    )
    for name, k in [
        ("投资净变化（已扣净入金）", "investment_change_ex_flow_minor"),
        ("直接投资收入", "direct_investment_income_minor"),
        ("期内新增账户期初净额", "opening_equity_minor"),
        ("非投资重估", "revaluation_change_minor"),
        ("未解释差额", "unexplained_minor"),
    ]:
        n = b[k]
        if n or k in ("investment_change_ex_flow_minor", "unexplained_minor"):
            chart += entry(safe(name), "待补全" if n is None else signed(n))
    chart += entry("家庭净资产变化", yuan(b["net_change_minor"]))
    body += section("从期初到现在", chart)
    body += section(
        "家庭账户余额",
        "".join(
            entry(link(label(k), "/transactions", as_of=d, account=k), yuan(n))
            for k, n in w["local_balances_minor"].items()
        ),
    )
    for k, x in w["accounts"].items():
        snap = x["snapshot"]
        if not snap:
            body += section("投资账户 · " + k, "缺少可用快照。")
            continue
        body += section(
            "投资账户 · " + k,
            f'<p class="sub">{safe(snap["source"])} · {snap["as_of"]} · 修订 {snap["revision"]} · {safe(snap["currency"])} · {safe(snap["quality"])} · {safe(x.get("valuation_at") or "仅有账单日期")}</p>'
            + table(
                ["现金", "证券市值", "融资", "券商净值"],
                [
                    [
                        yuan(snap[key])
                        for key in (
                            "cash_minor",
                            "securities_market_value_minor",
                            "debt_minor",
                            "net_asset_minor",
                        )
                    ]
                ],
            )
            + link("核对本期银证划拨", "/transactions", as_of=d, account="_clearing"),
        )
    return body


def scenario_page(v, d, inputs):
    reason = v["reason"]
    body = toolbar(d, "/safety", "自动基线为最近三个完整已结月的必要支出均值。")
    body += cards(
        [
            ("现金余额", yuan(v["cash_minor"])),
            ("一次性付款预留", yuan(v["reserved_minor"])),
            ("可用储备", yuan(v["available_minor"])),
            ("可支撑月数", v["months"] or "待估"),
        ]
    ) + issues([reason] if reason else [])
    cover = v["statement_coverage"]
    body += f"<p>截止日已对平 {cover['reconciled_accounts']} / {cover['expected_accounts']} 个应核账户。</p>"
    body += section("付款计划", payments(v["obligations"], d))
    controls = ""
    for k, title in [
        ("monthly_yuan", "每月必要开支（元）"),
        ("extra_yuan", "每月新增开支（元）"),
        ("retained_yuan", "每月保留收入（元）"),
        ("exposure_yuan", "受冲击证券市值（元）"),
        ("shock", "证券跌幅（%）"),
    ]:
        controls += f'<label>{title}<input name="{k}" type="number" step="{1 if k == "shock" else "0.01"}" min="0" value="{safe(inputs.get(k) or "")}" placeholder="{"自动" if k == "monthly_yuan" else "可选"}"></label>'
    body += section(
        "停薪与市场下跌试算",
        f'<form class="fields"><input type="hidden" name="as_of" value="{d}">{controls}<button>重新试算</button></form>'
        + f"<p>必要开支 {yuan(v['monthly_minor'])} / 月 · {'手工假设' if v['basis'] == 'assumption' else '历史均值'} · 月净消耗 {yuan(v['burn_minor'])}</p>",
    )
    if "shock" in v:
        x = v["shock"]
        body += section(
            "证券冲击结果",
            safe(x["reason"])
            if x.get("reason")
            else entry("证券市值损失", yuan(x["loss_minor"]))
            + entry("冲击后家庭净资产", yuan(x["household_net_after_minor"])),
        )
    if v["projection"]:
        msg = (
            "首次出现月末缺口：" + v["first_shortfall"]
            if v["first_shortfall"]
            else "未来 24 个月未出现月末缺口"
        )
        body += section(
            "逐月现金余额",
            f'<p class="keyline">{msg}</p><p class="sub">期中按当月剩余天数折算生活费和收入，以后按整月计算。假设不出售证券，一次性付款仅扣一次。</p>'
            + table(
                ["月份", "当月额外到期付款", "月末预计余额"],
                [
                    (x["month"], yuan(x["payments_minor"]), yuan(x["end_minor"]))
                    for x in v["projection"][:12]
                ],
            )
            + "<details><summary>查看第 13–24 个月</summary>"
            + table(
                ["月份", "到期付款", "月末预计余额"],
                [
                    (x["month"], yuan(x["payments_minor"]), yuan(x["end_minor"]))
                    for x in v["projection"][12:]
                ],
            )
            + "</details>",
        )
    return body


def evidence(rows, d):
    body = toolbar(d, "/transactions", "每件事项可展开核对来源和借贷分录。")
    for x in rows:
        sources = x["sources"]
        caption = " / ".join(
            dict.fromkeys(y["description"] for y in sources if y["description"])
        ) or KINDS.get(x["kind"], x["kind"])
        source_text = "　".join(
            f"{safe(label(y['profile']))} · 来源行 {y['line']} · {safe(y['external_id'] or '无来源编号')}"
            for y in sources
        )
        body += (
            f'<details><summary>{x["day"]}　{safe(caption)}　<span class="tag">#{x["id"]}</span></summary><p>{source_text or "账本内部记录"}</p>'
            + table(
                ["账户", "分类", "归属", "借方为正"],
                [
                    (
                        label(p["account"]),
                        p["category"] or "—",
                        p["member"],
                        yuan(p["amount"]),
                    )
                    for p in x["postings"]
                ],
            )
            + "</details>"
        )
    return body if rows else body + "<p>本期间没有匹配的分录。</p>"
