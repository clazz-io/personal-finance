"""Loopback-only HTML and API. All business requests use a read-only connection."""

import hmac
import os
import secrets
from contextlib import closing
from datetime import date
from decimal import Decimal
from html import escape
from pathlib import Path
from urllib.parse import parse_qs

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.middleware.sessions import SessionMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import db, reports, wealth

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
NAV = [
    ("/", "总览"),
    ("/transactions", "流水"),
    ("/review", "待审"),
    ("/wealth", "资产负债"),
    ("/safety", "财务安全"),
]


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


def frame(title, content, links=True):
    nav = "".join(f'<a href="{url}">{label}</a>' for url, label in NAV) if links else ""
    return f'<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>{safe(title)} · 个人财务驾驶舱</title><style>{STYLE}</style><header><div><strong>个人财务驾驶舱</strong><nav>{nav}</nav></div></header><main><h1>{safe(title)}</h1>{content}</main></html>'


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


def latest(c):
    d = c.execute("SELECT max(end) FROM statement").fetchone()[0]
    if d:
        return d
    return (
        c.execute("SELECT max(day) FROM journal").fetchone()[0]
        or date.today().isoformat()
    )


def review(c):
    return [
        dict(r)
        for r in c.execute(
            "SELECT id,profile,line,day,reason FROM evidence WHERE status='review' ORDER BY id"
        )
    ]


def create_app(path, login_secret, session_secret=None):
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(
        SessionMiddleware,
        secret_key=session_secret or secrets.token_urlsafe(48),
        same_site="strict",
        max_age=3600,
        session_cookie="wealth_session",
    )
    app.add_middleware(
        TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "[::1]"]
    )

    @app.middleware("http")
    async def headers(req, call):
        resp = await call(req)
        resp.headers.update(
            {
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
            }
        )
        return resp

    @app.get("/login", response_class=HTMLResponse)
    def login_page(req: Request):
        csrf = secrets.token_urlsafe()
        req.session["csrf"] = csrf
        return frame(
            "本机登录",
            f'<section><form method="post" action="/login"><input type="hidden" name="csrf" value="{csrf}"><label>本机访问口令 <input type="password" required name="token" autocomplete="current-password"></label> <button>进入驾驶舱</button></form></section>',
            False,
        )

    @app.post("/login")
    async def login(req: Request):
        b = await req.body()
        if len(b) > 4096 or req.headers.get("origin") != str(req.base_url).rstrip("/"):
            return JSONResponse({"error": "无效请求"}, 403)
        f = parse_qs(b.decode("utf-8", errors="replace"))

        def valid(a, b):
            return hmac.compare_digest(a.encode(), b.encode())

        if (
            not req.session.get("csrf")
            or not valid(f.get("csrf", [""])[0], req.session["csrf"])
            or not valid(f.get("token", [""])[0], login_secret)
        ):
            return JSONResponse({"error": "登录失败"}, 403)
        req.session.clear()
        req.session["ok"] = True
        return RedirectResponse("/", 303)

    @app.get("/{route:path}")
    def route(
        req: Request,
        route: str,
        as_of: str | None = None,
        month: str | None = None,
        version: int | None = None,
        monthly: int | None = None,
        extra: int = 0,
        retained: int = 0,
        shock: int | None = None,
        exposure: int | None = None,
        category: str | None = None,
        member: str | None = None,
        status: str | None = None,
    ):
        api = route.startswith("api/v1/")
        if not req.session.get("ok"):
            return (
                JSONResponse({"error": "请先登录"}, 401)
                if api
                else RedirectResponse("/login", 303)
            )
        name = route[7:] if api else route
        try:
            with closing(db.connect(path, True)) as c:
                c.execute("BEGIN")
                d = db.day(as_of or latest(c))
                m = month or d[:7]
                start, end = db.bounds(m)
                if name.startswith("months/"):
                    obj = reports.month_report(c, name.split("/")[1], version)
                    title, body = "家庭月报", month_body(obj)
                elif name == "wealth":
                    obj = wealth.overview(c, d)
                    title = "资产负债"
                    body = (
                        f'<p class="sub">截至 {d} · CNY</p>'
                        + issues(obj["issues"])
                        + cards(
                            [
                                ("家庭净资产", yuan(obj["net_asset_minor"])),
                                ("总资产", yuan(obj["assets_minor"])),
                                ("总负债", yuan(obj["liabilities_minor"])),
                            ]
                        )
                    )
                    body += section(
                        "财务账户 · 正为资产，负为欠款",
                        table(
                            ["账户", "账面金额"],
                            [
                                (k, yuan(v))
                                for k, v in obj["local_balances_minor"].items()
                            ],
                        ),
                    )
                    body += section(
                        "投资快照",
                        table(
                            ["账户", "估值日", "模式", "净值"],
                            [
                                (
                                    k,
                                    (x["snapshot"] or {}).get("as_of", "—"),
                                    (x["snapshot"] or {}).get("mode", "缺失"),
                                    yuan((x["snapshot"] or {}).get("net_asset_minor")),
                                )
                                for k, x in obj["accounts"].items()
                            ],
                        ),
                    )
                elif name == "safety":
                    obj = wealth.scenario(
                        c, d, monthly, extra, retained, shock, exposure
                    )
                    title = "财务安全"
                    body = (
                        f'<p class="sub">截至 {d} · '
                        + ("使用手工假设" if monthly is not None else "最近三个已结月")
                        + "</p>"
                        + cards(
                            [
                                ("可用储备", yuan(obj["available_minor"])),
                                ("每月净消耗", yuan(obj["burn_minor"])),
                                ("支撑月数", obj["months"] or "待估"),
                            ]
                        )
                        + issues([obj["reason"]] if obj["reason"] else [])
                    )
                    body += section(
                        "停薪情景试算",
                        f'<form><input type="hidden" name="as_of" value="{d}"><label>每月必要生活费（分） <input name="monthly" type="number" min="0" required></label> <button>试算</button></form>',
                    )
                elif name == "review":
                    obj = review(c)
                    title = "待审凭证"
                    body = section(
                        "处理清单",
                        table(
                            ["编号", "账户", "来源行", "原因"],
                            [
                                (x["id"], x["profile"], x["line"], x["reason"])
                                for x in obj
                            ],
                        )
                        + "<p>使用 <code>wealth review resolve --help</code> 查看配对、拆分与驳回参数。</p>"
                        if obj
                        else "<p>当前没有待审凭证。</p>",
                    )
                elif name == "transactions":
                    params = [start, end]
                    query = """SELECT e.id,e.day,e.profile,e.line,e.status,e.journal_id,p.account,p.amount,p.category,p.member FROM evidence e
                    LEFT JOIN posting p ON p.journal_id=e.journal_id WHERE e.day BETWEEN ? AND ?"""
                    for column, value in (
                        ("p.category", category),
                        ("p.member", member),
                        ("e.status", status),
                    ):
                        if value is not None:
                            query += " AND " + column + "=?"
                            params.append(value)
                    obj = [
                        dict(r)
                        for r in c.execute(query + " ORDER BY e.day,e.id,p.id", params)
                    ]
                    title = "流水与分录"
                    body = (
                        f'<p class="sub">{m} · 按来源凭证追溯，不合计凭证行</p>'
                        + table(
                            ["日期", "来源 / 行", "事件", "账户", "分类", "借正贷负"],
                            [
                                (
                                    x["day"],
                                    f"{x['profile']} / {x['line']}",
                                    x["journal_id"],
                                    x["account"],
                                    x["category"] or "—",
                                    yuan(x["amount"]),
                                )
                                for x in obj
                            ],
                        )
                    )
                elif name == "" and not api:
                    r = reports.month_report(c, m)
                    w = wealth.overview(c, d)
                    sec = reports.reserve(c, d)
                    obj = {}
                    title = "家庭财富总览"
                    health = "已结 v" + str(r["version"]) if r["version"] else "未结"
                    body = (
                        f'<p class="sub">报告日 {d}　·　{m} {health}　·　人民币</p>'
                        + issues(w["issues"])
                        + cards(
                            [
                                ("家庭净资产", yuan(w["net_asset_minor"])),
                                ("本月结余", yuan(r["surplus_minor"])),
                                ("当月净支出", yuan(r["expense_minor"])),
                                ("可用储备", yuan(sec["available_minor"])),
                            ]
                        )
                        + section(
                            "这个月钱花在哪",
                            table(
                                ["类别", "净支出"],
                                [
                                    (k, yuan(v))
                                    for k, v in sorted(
                                        r["categories_minor"].items(),
                                        key=lambda kv: -kv[1],
                                    )
                                ],
                            )
                            + f'<p><a href="/months/{m}">查看完整月报与预算 →</a></p>',
                        )
                        + section(
                            "现金储备能支撑多久",
                            safe(
                                sec["months"] + " 个月"
                                if sec["months"]
                                else sec["reason"]
                            )
                            + f' · <a href="/safety?as_of={d}">调整假设</a>',
                        )
                        + f'<form class="bar"><label>切换报告日 <input name="as_of" type="date" value="{d}" required></label><button>查看</button></form>'
                        + f'<p><a href="/review">待审凭证 {len(review(c))} 条</a>　<a href="/wealth?as_of={d}">核对资产与投资来源 →</a></p>'
                    )
                else:
                    return JSONResponse({"error": "不存在"}, 404)
                return JSONResponse(obj) if api else HTMLResponse(frame(title, body))
        except ValueError as e:
            return JSONResponse({"error": str(e)}, 422)
        except KeyError:
            return JSONResponse({"error": "版本不存在"}, 404)

    return app


def serve(path, host, port):
    import uvicorn

    db.need(host == "127.0.0.1", "仅支持本机回环地址")
    with closing(db.connect(path, True)) as c:
        db.need(c.execute("PRAGMA user_version").fetchone()[0] == 2, "请先迁移数据库")
    private = Path(path).absolute().parent
    db.need(private.stat().st_mode & 0o077 == 0, "请将库放在 0700 的私有运行目录")
    # Each server process has its own opaque login capability, removed on shutdown.
    import tempfile

    fd, keypath = tempfile.mkstemp(prefix=".wealth-login-", dir=private, text=True)
    token = secrets.token_urlsafe(32)
    with os.fdopen(fd, "w") as f:
        f.write(token)
    print("本机口令文件（仅本次运行有效）：" + keypath, flush=True)
    try:
        uvicorn.run(create_app(path, token), host=host, port=port, access_log=False)
    finally:
        Path(keypath).unlink(missing_ok=True)
