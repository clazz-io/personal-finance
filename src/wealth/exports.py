"""Local consumer-export adapters. No downloads or account access."""

import csv
import io
import re
import unicodedata
import zipfile
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from xml.etree.ElementTree import ParseError

from defusedxml.common import DefusedXmlException
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from . import db, imports

NAMES = {
    "generic": "通用 CSV",
    "wechat": "微信支付",
    "alipay": "支付宝",
    "card": "人民币信用卡",
    "debit": "储蓄账户流水",
}
LIMIT = 8_000_000
LIMIT_ROWS = 50_000
CATEGORIES = {
    "餐饮美食": "餐饮",
    "餐饮": "餐饮",
    "交通出行": "交通",
    "医疗健康": "医疗",
    "日用百货": "日用品",
    "文化休闲": "娱乐",
    "服饰装扮": "服饰",
    "家居家装": "家居",
    "食品酒水": "食品",
    "教育培训": "教育",
    "充值缴费": "缴费",
    "数码电器": "数码",
    "运动户外": "运动",
    "美容美发": "个护",
    "酒店旅游": "旅行",
    "爱车养车": "交通",
}
SKIP = {
    "交易关闭",
    "交易失败",
    "支付失败",
    "已关闭",
    "已撤销",
    "支付取消",
    "对方已拒收",
    "已取消",
}
SUCCESS = {
    "交易成功",
    "支付成功",
    "已支付",
    "已完成",
    "对方已收钱",
    "已收钱",
    "转账成功",
    "退款成功",
    "已到账",
    "已收款",
}
EMPTY = {"", "/", "--", "-"}


@dataclass
class Bill:
    source: str
    checksum: str
    rows: list
    outside: int = 0


def text(v):
    if v is None:
        return ""
    if isinstance(v, (date, datetime)):
        return v.isoformat(sep=" ") if isinstance(v, datetime) else v.isoformat()
    return str(v).strip().lstrip("\ufeff")


def norm(v):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text(v)))


def val(row, *names):
    for name in names:
        v = row.get(name)
        if text(v) not in EMPTY:
            return text(v)
    return ""


def token(row, *keys):
    value = val(row, *keys)
    if not value:
        return ""
    obj = next(row[k] for k in keys if k in row and text(row[k]) == value)
    db.need(
        not isinstance(obj, float)
        and not (isinstance(obj, int) and len(value) > 15)
        and not re.fullmatch(r"\d+(?:\.\d+)?[Ee][+-]?\d+", value),
        "标识列精度不可确认，请使用文本格式",
    )
    return value


def clean_money(value):
    s = norm(value).replace("¥", "").replace("￥", "")
    db.need(
        re.fullmatch(r"[+-]?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d{1,2})?", s),
        "金额格式或精度无效",
    )
    return db.minor(s.replace(",", ""))


def money(n):
    return format(Decimal(n) / 100, ".2f")


def parsed_day(value, month, anchor=None):
    s = (
        text(value)
        .split(" ")[0]
        .split("T")[0]
        .replace("/", "-")
        .replace("年", "-")
        .replace("月", "-")
        .replace("日", "")
    )
    if re.fullmatch(r"\d{8}", s):
        s = f"{s[:4]}-{s[4:6]}-{s[6:]}"
    if re.fullmatch(r"\d{4}", s):
        s = s[:2] + "-" + s[2:]
    if re.fullmatch(r"\d{1,2}-\d{1,2}", s):
        db.need(month, "缺年份，请指定账期 --month")
        mm, dd = map(int, s.split("-"))
        year = int(month[:4])
        if anchor and mm > int(anchor[5:7]):
            year = int(anchor[:4]) - 1
        if not anchor:
            db.need(mm == int(month[5:]), "短日期跨月份，请补全四位年份")
        return date(year, mm, dd).isoformat()
    db.need(re.fullmatch(r"\d{4}-\d{1,2}-\d{1,2}", s), "无法识别账单日期")
    return date(*map(int, s.split("-"))).isoformat()


def detect(headers):
    h = set(headers)
    if {"交易日期", "收入", "支出", "交易备注", "余额", "交易类型"} <= h or {
        "交易日期",
        "记账日期",
        "摘要",
        "记账金额(收入)",
        "记账金额(支出)",
        "记账币种",
        "余额",
    } <= h:
        return "debit"
    if imports.REQUIRED <= h:
        return "generic"
    if (
        {"交易时间", "交易类型", "交易对方", "收/支", "交易单号"} <= h
        and h & {"金额(元)", "金额"}
        and h & {"支付方式", "收/付款方式"}
        and h & {"当前状态", "交易状态"}
    ):
        return "wechat"
    if (
        {"交易时间", "交易对方", "收/支", "交易状态"} <= h
        and h & {"交易订单号", "交易号"}
        and h & {"收/付款方式", "收付款方式", "付款方式"}
        and h & {"金额", "金额(元)"}
    ):
        return "alipay"
    if (
        h & {"记账日", "入账日", "记账日期", "入账日期", "账务日期"}
        and h & {"交易摘要", "交易描述", "摘要", "交易说明", "商户名称"}
        and h
        & {
            "人民币金额",
            "人民币金额(元)",
            "入账金额(人民币)",
            "交易金额(人民币)",
            "交易金额",
            "交易金额(元)",
            "记账金额",
            "借方金额",
            "支出金额",
        }
    ):
        return "card"
    return None


def tables(raw):
    if raw[:2] == b"PK":
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as z:
                files = z.infolist()
                db.need(
                    "xl/workbook.xml" in z.namelist(),
                    "请先在本机解压账单，选择 CSV 或 XLSX 明细",
                )
                db.need(
                    len(files) <= 500 and sum(x.file_size for x in files) <= 48_000_000,
                    "Excel 文件展开后过大",
                )
            book = load_workbook(
                io.BytesIO(raw), read_only=True, data_only=False, keep_links=False
            )
            try:
                for sheet in book.worksheets:
                    db.need(
                        (sheet.max_column or 0) <= 128
                        and (sheet.max_row or 0) <= LIMIT_ROWS,
                        "Excel 明细超出范围",
                    )

                    def rows(sheet):
                        for n, row in enumerate(sheet.values, 1):
                            db.need(
                                n <= LIMIT_ROWS and len(row) <= 128,
                                "Excel 明细超出范围",
                            )
                            yield n, row

                    yield rows(sheet)
            finally:
                book.close()
        except (
            zipfile.BadZipFile,
            KeyError,
            InvalidFileException,
            ParseError,
            DefusedXmlException,
            OSError,
        ) as e:
            raise ValueError("无法读取 XLSX；请选择已解密的标准明细") from e
    else:
        db.need(
            not raw.startswith((b"\xd0\xcf", b"%PDF")),
            "请选择 CSV 或 XLSX，暂不支持 XLS、PDF 或加密文件",
        )
        try:
            s = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            s = raw.decode("gb18030")
        db.need("\x00" not in s, "不支持该文本编码")
        lines = s.splitlines()
        sep = (
            "\t"
            if any(detect([norm(x) for x in line.split("\t")]) for line in lines[:100])
            else ","
        )
        reader = csv.reader(io.StringIO(s, newline=""), delimiter=sep, strict=True)

        def rows():
            for n, row in enumerate(reader, 1):
                db.need(n <= LIMIT_ROWS and len(row) <= 128, "文本明细超出范围")
                yield reader.line_num, row

        yield rows()


def funding_map(entries):
    mapping = {}
    for pair in entries:
        if not pair.strip():
            continue
        method, sep, alias = pair.rpartition("=")
        db.need(
            sep and norm(method) and alias.strip() and norm(method) not in mapping,
            "付款方式映射应为不重复的 付款方式=本地账户",
        )
        mapping[norm(method)] = alias.strip()
    return mapping


def platform(r, src, m, bindings):
    d = parsed_day(val(r, "交易时间"), m)
    status = val(r, "当前状态", "交易状态")
    method = val(r, "支付方式", "收/付款方式", "收付款方式", "付款方式")
    direction = val(r, "收/支")
    cat = val(r, "交易类型", "交易分类")
    desc = val(r, "商品", "商品说明", "商品名称")
    merchant = val(r, "交易对方")
    eid = token(r, "交易单号", "交易订单号", "交易号")
    merchant_id = token(r, "商户单号", "商家订单号")
    source_ref = f"{src}:{eid}" if eid else ""
    amount = clean_money(val(r, "金额(元)", "金额"))
    db.need(amount >= 0, "支付平台金额应为绝对额")
    refund = "退款" in cat or status == "退款成功"
    row = {
        "booked_on": d,
        "trade_day": d,
        "description": " · ".join(x for x in (merchant, desc) if x),
        "merchant": merchant,
        "external_id": source_ref,
        "gateway": src,
        "network_id": eid,
        "merchant_id": merchant_id,
        "payment_method": method,
        "amount": money(amount if direction == "收入" or refund else -amount),
        "currency": val(r, "币种", "交易币种") or "CNY",
        "kind": "",
        "ref": "",
        "peer": "",
        "role": "wallet",
        "source": src,
        "source_status": status,
        "category": CATEGORIES.get(cat, ""),
    }
    if status in SKIP:
        row["role"] = "ignored"
        return row
    own = (
        src == "wechat"
        and norm(method) in {"零钱", "零钱(默认)"}
        or src == "alipay"
        and norm(method) in {"余额", "账户余额", "支付宝余额"}
    )
    bound = norm(method) in bindings or any(
        x in method for x in ("信用卡", "储蓄卡", "借记卡", "银行卡")
    )
    if not own:
        row["role"] = "channel" if bound else "unmapped"
        row["peer"] = bindings.get(norm(method), "")
    if status not in SUCCESS:
        row["needs_check"] = "交易状态需核实"
    elif refund:
        orig = token(r, "原交易单号", "原交易订单号", "原交易号")
        row.update(kind="refund", ref=f"{src}:{orig}" if orig else "")
    elif direction == "支出" and (
        cat in CATEGORIES
        or cat in {"商户消费", "消费", "线下消费", "购物消费", "扫码支付", "商户支付"}
    ):
        row.update(kind="expense", ref=source_ref)
    else:
        row["needs_check"] = "转账、还款、收入或中性收支须确认性质"
    if any(x in method for x in ("+", "组合", "混合")):
        row.update(role="unmapped", needs_check="组合付款需按资金来源拆分")
    return row


def card(r, m):
    d = parsed_day(val(r, "记账日", "入账日", "记账日期", "入账日期", "账务日期"), m)
    t = val(r, "交易日", "交易日期", "交易时间")
    trade = parsed_day(t, d[:7], anchor=d) if t else d
    desc = val(r, "交易摘要", "交易描述", "摘要", "交易说明", "商户名称")
    typ = val(r, "交易类型", "业务类型")
    direction = val(r, "收/支", "借贷方向", "借贷标志", "收支方向")
    if "借方金额" in r or "支出金额" in r:
        debit = clean_money(val(r, "借方金额", "支出金额") or "0")
        credit = clean_money(val(r, "贷方金额", "收入金额") or "0")
        db.need(
            debit >= 0 and credit >= 0 and not (debit and credit), "借贷两列金额冲突"
        )
        n = credit - debit
    else:
        v = clean_money(
            val(
                r,
                "人民币金额",
                "人民币金额(元)",
                "入账金额(人民币)",
                "交易金额(人民币)",
                "交易金额",
                "交易金额(元)",
                "记账金额",
            )
        )
        if direction in {"支出", "借", "借方", "D", "消费"}:
            n = -abs(v)
        elif direction in {"收入", "贷", "贷方", "C", "存入"}:
            n = abs(v)
        elif not direction and set(r).intersection(
            {"人民币金额", "人民币金额(元)", "入账金额(人民币)", "交易金额(人民币)"}
        ):
            n = -v
        else:
            raise ValueError("信用卡金额方向不明确，须使用明确借贷方向或人民币金额表头")
    eid = token(r, "银行流水号", "交易流水号", "流水号", "交易参考号")
    gateway = val(r, "支付渠道", "交易渠道") + " " + desc
    channel = (
        "wechat"
        if "微信" in gateway or "财付通" in gateway
        else "alipay"
        if "支付宝" in gateway
        else ""
    )
    charge = typ + " " + desc
    kind = "expense" if n < 0 else ""
    if any(
        x in charge
        for x in (
            "还款",
            "取现",
            "分期",
            "借款",
            "转账",
            "溢缴款",
            "充值",
            "提现",
            "预借现金",
            "预授权",
        )
    ):
        kind = ""
    elif n > 0 and any(x in charge for x in ("退货", "退款", "冲正")):
        kind = "refund"
    orig = token(r, "原银行流水号", "原交易流水号")
    ref = (
        f"card:{orig}"
        if kind == "refund" and orig
        else (f"card:{eid}" if kind == "expense" and eid else "")
    )
    return {
        "booked_on": d,
        "trade_day": trade,
        "description": desc,
        "merchant": val(r, "商户名称") or desc,
        "external_id": f"card:{eid}" if eid else "",
        "gateway": channel,
        "network_id": token(r, "支付交易号", "平台交易号", "支付订单号"),
        "merchant_id": token(r, "商户单号", "商家订单号"),
        "amount": money(n),
        "currency": val(r, "记账币种", "入账币种", "币种", "交易币种") or "CNY",
        "kind": kind,
        "ref": ref,
        "source": "card",
        "role": "card",
        "category": CATEGORIES.get(val(r, "交易分类"), ""),
    }


def deposit(r, m):
    trade = parsed_day(val(r, "交易日期"), m)
    day = parsed_day(val(r, "记账日期") or trade, m)
    out = clean_money(val(r, "记账金额(支出)", "支出") or "0")
    inc = clean_money(val(r, "记账金额(收入)", "收入") or "0")
    db.need(min(out, inc) >= 0 and bool(out) != bool(inc), "收支两列须恰有一项非零")
    desc = " · ".join(
        filter(
            None,
            [
                val(r, "交易类型", "摘要"),
                val(r, "交易备注", "交易场所"),
                val(r, "对方户名"),
            ],
        )
    )
    gw = (
        "wechat"
        if "微信" in desc or "财付通" in desc
        else "alipay"
        if "支付宝" in desc
        else ""
    )
    kind = ""
    if (
        out
        and (gw or "消费" in desc)
        and not any(t in desc for t in ("转账", "还款", "提现", "充值", "理财", "划拨"))
    ):
        kind = "expense"
    elif inc and ("工资" in desc or "薪资" in desc):
        kind = "income"
    elif inc and "退款" in desc:
        kind = "refund"
    eid = token(r, "银行流水号", "交易流水号")
    original = token(r, "原交易流水号")
    return {
        "source": "debit",
        "role": "debit",
        "trade_day": trade,
        "booked_on": day,
        "description": desc,
        "merchant": val(r, "对方户名") or desc,
        "amount": money(inc - out),
        "currency": val(r, "记账币种", "币种", "交易币种") or "CNY",
        "kind": kind,
        "ref": (
            "debit:" + original
            if kind == "refund" and original
            else "debit:" + eid
            if kind == "expense" and eid
            else ""
        ),
        "external_id": "debit:" + eid if eid else "",
        "gateway": gw,
        "network_id": token(r, "支付交易号", "平台交易号"),
        "merchant_id": token(r, "商户单号", "商家订单号"),
        "balance_minor": clean_money(val(r, "余额")),
    }


def sample_digest(raw):
    # Browser textarea submission uses CRLF; a file picker preserves bytes.
    return db.digest(raw if raw.startswith(b"PK") else raw.replace(b"\r\n", b"\n"))


@lru_cache(maxsize=1)
def bundled_statements():
    root = Path(__file__).with_name("examples") / "synthetic"
    return {
        sample_digest(p.read_bytes())
        for p in root.glob("*/*")
        if p.suffix in {".csv", ".xlsx"}
    }


def read(raw, *, month=None, bindings=None, ledger=None):
    db.need(0 < len(raw) <= LIMIT, "账单为空或超过 8 MB")
    if ledger is not None:
        mode = ledger.execute(
            "SELECT value FROM config WHERE key='book_mode'"
        ).fetchone()
        demo = bool(
            mode
            and mode[0] == "synthetic"
            or ledger.execute(
                "SELECT 1 FROM config WHERE key='synthetic_quarter'"
            ).fetchone()
        )
        known = sample_digest(raw) in bundled_statements()
        db.need(demo == known, "演示库只导入随包合成账单，家庭库只导入独立来源账单")
    if month:
        db.bounds(month)
    result = None
    for rows in tables(raw):
        src = None
        for n, cells in rows:
            if n > 100:
                break
            header = [norm(x) for x in cells]
            src = detect(header)
            if src:
                break
        else:
            continue
        if not src:
            continue
        db.need(result is None, "发现多个账单明细区，请分别导出")
        if src == "generic":
            db.need(not raw.startswith(b"PK"), "通用模板使用 UTF-8 CSV")
            checksum, records = imports.parse_bytes(raw, with_lines=True)
            outside = 0
            if month:
                kept = []
                for record in records:
                    try:
                        d = db.day(record["booked_on"])
                    except ValueError:
                        kept.append(record)  # Preserve undated rows for review.
                        continue
                    if d[:7] == month:
                        kept.append(record)
                    else:
                        outside += 1
                db.need(kept, "所选月份无可导入的明细")
                if outside:
                    checksum = db.digest(db.packed([checksum, month]).encode())
                records = kept
            return Bill(src, checksum, records, outside)
        named = [h for h in header if h]
        db.need(len(named) == len(set(named)), "账单表头有重复字段")
        records = []
        outside = 0
        identities = {"卡号": set(), "本方账号": set(), "末四位": set()}
        for n, cells in rows:
            if not any(text(v) for v in cells):
                continue
            first = text(cells[0])
            if (
                src == "debit"
                and first.startswith("#")
                and not any(text(x) for x in cells[1:])
            ):
                continue
            if first.startswith(
                (
                    "-----",
                    "====",
                    "共计",
                    "支出合计",
                    "收入合计",
                    "交易记录明细列表结束",
                )
            ) and not any(text(x) for x in cells[2:]):
                continue
            r = {k: v for k, v in zip(header, cells, strict=False) if k}
            try:
                db.need(not any(text(v) for v in cells[len(header) :]), "列数超出表头")
                row = (
                    card(r, month)
                    if src == "card"
                    else deposit(r, month)
                    if src == "debit"
                    else platform(r, src, month, bindings or {})
                )
            except (ValueError, OverflowError) as e:
                raise ValueError(f"{NAMES[src]}第 {n} 行：{e}") from None
            if row["currency"] in {"人民币", "RMB", "人民币元", "156"}:
                row["currency"] = "CNY"
            if src in ("card", "debit"):
                for field in ("卡号", "本方账号"):
                    identifier = token(r, field)
                    if identifier:
                        canonical = norm(identifier).replace("-", "")
                        identities[field].add(db.digest(canonical.encode()))
                        if field == "卡号":
                            identities["末四位"].add(canonical[-4:])
                tail = val(r, "卡号末四位", "卡号后四位")
                if tail:
                    identities["末四位"].add(norm(tail)[-4:])
                db.need(
                    all(len(ids) <= 1 for ids in identities.values()),
                    "一个明细含多张卡或多个本方账户，请分开导入",
                )
            if month and row["booked_on"][:7] != month:
                outside += 1
                continue
            row["_line"] = n
            records.append(row)
        db.need(records, "所选月份无可导入的明细")
        # Slice and bindings are part of the import interpretation, not a new economic ID.
        scope = [
            db.digest(raw),
            sorted({r["booked_on"][:7] for r in records}),
            bindings or {},
        ]
        result = Bill(src, db.digest(db.packed(scope).encode()), records, outside)
    db.need(
        result is not None,
        "未识别账单表头；支持微信、支付宝、人民币信用卡明细和通用 CSV",
    )
    return result


def read_path(path, **kwargs):
    p = Path(path)
    db.need(p.stat().st_size <= LIMIT, "账单超过 8 MB")
    return read(p.read_bytes(), **kwargs)
