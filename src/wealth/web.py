"""Loopback-only HTML and API. All business requests use a read-only connection."""

import hmac
import os
import secrets
from contextlib import closing
from datetime import date
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.middleware.sessions import SessionMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import db, insights, reports, views, wealth
from . import workbench as ledger_ui
from .views import frame, section, table


def latest(c):
    return (
        c.execute(
            "SELECT MAX(d) FROM (SELECT MAX(end) AS d FROM statement UNION ALL SELECT MAX(day) FROM journal UNION ALL SELECT MAX(day) FROM evidence)"
        ).fetchone()[0]
        or date.today().isoformat()
    )


def review(c):
    return [
        dict(r)
        for r in c.execute(
            "SELECT id,profile,line,day,reason FROM evidence WHERE status='review' ORDER BY id"
        )
    ]


def create_app(path, login_secret, session_secret=None, *, workbench=False):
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
                "Referrer-Policy": "same-origin",
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; script-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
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
        req.session["write_csrf"] = secrets.token_urlsafe(32)
        return RedirectResponse("/", 303)

    ledger_ui.register(app, path, workbench)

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
        shock: str | None = None,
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
                if (
                    workbench
                    and not api
                    and name in ("", "setup")
                    and (
                        name == "setup"
                        or not c.execute(
                            "SELECT 1 FROM config WHERE key='setup'"
                        ).fetchone()
                    )
                ):
                    m = month or date.today().isoformat()[:7]
                    return HTMLResponse(
                        frame(
                            "账户初始化与来源",
                            ledger_ui.setup_page(c, m, req.session["write_csrf"]),
                            workbench=True,
                        )
                    )
                if name.startswith("months/"):
                    report_month = name.split("/", 1)[1]
                    _, report_end = db.bounds(report_month)
                    d = db.day(as_of or report_end)
                    db.need(d[:7] == report_month, "月报与截止日不一致")
                    obj = reports.month_report(c, report_month, version, as_of=d)
                    if api:
                        return JSONResponse(obj)
                    title = "家庭月报"
                    body = f'<p class="sub">截止 {d}</p>' + views.month_body(obj)
                    if version is None:
                        v = insights.period(c, d)
                        body += views.spending(v) + views.cash(v) + views.trend(v)
                else:
                    if month:
                        db.bounds(month)
                    d = db.day(as_of or (db.bounds(month)[1] if month else latest(c)))
                    db.need(not month or month == d[:7], "月份与报告日不一致")
                    m = d[:7]
                    if name == "payment" and not api:
                        title, body = (
                            "付款依据",
                            views.payment_basis(c, d, req.query_params.get("item")),
                        )
                    elif name == "wealth":
                        obj = wealth.overview(c, d)
                        if api:
                            return JSONResponse(obj)
                        title, body = (
                            "资产负债",
                            views.net_worth(obj, insights.period(c, d)),
                        )
                    elif name == "safety":
                        qs = req.query_params

                        def money_arg(key, old):
                            val = qs.get(key + "_yuan")
                            return db.minor(val) if val else old

                        selected_shock = int(qs["shock"]) if qs.get("shock") else None
                        args = (
                            money_arg("monthly", monthly),
                            money_arg("extra", extra),
                            money_arg("retained", retained),
                            selected_shock,
                            money_arg("exposure", exposure),
                        )
                        if api:
                            return JSONResponse(wealth.scenario(c, d, *args))
                        obj = insights.outlook(c, d, *args)
                        inputs = dict(qs)
                        for key, value in zip(
                            (
                                "monthly_yuan",
                                "extra_yuan",
                                "retained_yuan",
                                "shock",
                                "exposure_yuan",
                            ),
                            args,
                            strict=True,
                        ):
                            if value is not None and key != "shock":
                                inputs[key] = str(Decimal(value) / 100)
                        title, body = "财务安全", views.scenario_page(obj, d, inputs)
                    elif name == "review":
                        obj = [r for r in review(c) if not r["day"] or r["day"] <= d]
                        if api:
                            return JSONResponse(obj)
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
                            if obj
                            else "当前无待审凭证。",
                        )
                        if workbench:
                            body += views.link("办理账务", "/workbench", month=m)
                    elif name == "transactions":
                        if api:
                            start, _ = db.bounds(m)
                            sql = """SELECT e.id,e.day,e.profile,e.line,e.status,e.journal_id,p.account,p.amount,p.category,p.member FROM evidence e LEFT JOIN posting p ON p.journal_id=e.journal_id WHERE e.day BETWEEN ? AND ?"""
                            args = [start, d]
                            for col, val in (
                                ("p.category", category),
                                ("p.member", member),
                                ("e.status", status),
                            ):
                                if val is not None:
                                    sql += " AND " + col + "=?"
                                    args.append(val)
                            return JSONResponse(
                                [
                                    dict(r)
                                    for r in c.execute(
                                        sql + " ORDER BY e.day,e.id,p.id", args
                                    )
                                ]
                            )
                        obj = insights.journals(
                            c,
                            d,
                            category,
                            req.query_params.get("account"),
                            req.query_params.get("journal"),
                        )
                        title, body = "流水与凭证", views.evidence(obj, d)
                    elif name == "workbench" and not api and workbench:
                        title, body = (
                            "办理账务",
                            ledger_ui.workspace(
                                c,
                                m,
                                req.session["write_csrf"],
                                req.query_params.get("sample"),
                            ),
                        )
                    elif name in ("", "review-period"):
                        v = insights.period(c, d)
                        if api:
                            return JSONResponse(v)
                        title, body = (
                            "家庭财富总览",
                            views.summary(
                                c,
                                v,
                                wealth.overview(c, d),
                                reports.reserve(c, d),
                                workbench,
                            ),
                        )
                    else:
                        return JSONResponse({"error": "不存在"}, 404)
                return HTMLResponse(frame(title, body, d=d, workbench=workbench))
        except ValueError as e:
            return JSONResponse({"error": str(e)}, 422)
        except KeyError:
            return JSONResponse({"error": "版本不存在"}, 404)

    return app


def serve(path, host, port, *, workbench=False):
    import uvicorn

    db.need(host == "127.0.0.1", "仅支持本机回环地址")
    path = db.private_target(path)
    db.need(
        not path.is_symlink()
        and path.stat().st_uid == os.getuid()
        and not path.stat().st_mode & 0o077,
        "账本文件须为当前用户私有",
    )
    with closing(db.connect(path, True)) as c:
        db.need(c.execute("PRAGMA user_version").fetchone()[0] == 3, "请先迁移数据库")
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
        uvicorn.run(
            create_app(path, token, workbench=workbench),
            host=host,
            port=port,
            access_log=False,
        )
    finally:
        Path(keypath).unlink(missing_ok=True)
