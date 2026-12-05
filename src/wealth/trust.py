"""Verify the local producer's Ed25519 envelope before touching the ledger."""

import base64
import json
import re
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from . import db, settings, wealth


def verify(envelope, public):
    db.need(
        set(envelope)
        == {"contract", "origin_ref", "valuation_at", "snapshot", "signature"}
        and envelope["contract"] == "household-investment-snapshot/v1"
        and re.fullmatch(r"acc_[a-f0-9]{8}", envelope["origin_ref"]),
        "未知签名信封",
    )
    body = {k: v for k, v in envelope.items() if k != "signature"}
    key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(public))
    try:
        key.verify(
            base64.b64decode(envelope["signature"], validate=True),
            db.packed(body).encode(),
        )
    except (InvalidSignature, ValueError, TypeError):
        raise ValueError("快照签名校验失败") from None
    s = body["snapshot"]
    db.need(
        s["source"] == "investment-system.local"
        and re.fullmatch("[a-zA-Z][A-Za-z0-9_-]{0,63}", s["account_ref"]),
        "来源或账号别名无效",
    )
    db.need(
        wealth.instant(s["known_at"]) <= wealth.instant(db.now()),
        "来源可知时间晚于当前时间",
    )
    if s["quality"] == "complete":
        stamp = datetime.fromisoformat(body["valuation_at"] or "")
        db.need(
            stamp.tzinfo
            and stamp.astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat()
            == s["as_of"]
            and wealth.instant(body["valuation_at"]) <= wealth.instant(s["known_at"])
            and s["currency"] == "CNY"
            and s["mode"] == "components",
            "估值时点、币种或拆分无效",
        )
    return s


def require_household(c):
    mode = c.execute("SELECT value FROM config WHERE key='book_mode'").fetchone()
    db.need(not mode or mode[0] != "synthetic", "演示库不可导入外部签名快照")


def enroll(c, envelope, public_file, alias):
    require_household(c)
    file = Path(public_file)
    db.need(file.stat().st_size <= 8192, "公钥文件过大")
    key = serialization.load_pem_public_key(file.read_bytes())
    db.need(isinstance(key, Ed25519PublicKey), "需要 Ed25519 公钥")
    public = key.public_bytes_raw().hex()
    s = verify(envelope, public)
    db.need(
        s["account_ref"] == alias
        and not c.execute("SELECT 1 FROM account WHERE id=?", (alias,)).fetchone(),
        "账户别名或资金归属冲突",
    )
    existing = settings.get(c, "trust:" + alias)
    pin = {"public_key": public, "origin": envelope["origin_ref"]}
    if existing:
        db.need(existing == pin, "来源绑定冲突")
    else:
        db.need(
            not c.execute(
                "SELECT 1 FROM snapshot WHERE account=?", (alias,)
            ).fetchone(),
            "该别名已有其他快照",
        )
        db.need(
            not any(
                json.loads(r[0])["origin"] == pin["origin"]
                for r in c.execute("SELECT value FROM config WHERE key LIKE 'trust:%'")
            ),
            "证券账户已绑定其他别名",
        )
        db.need(
            c.execute("SELECT 1 FROM config WHERE key='setup'").fetchone(),
            "请先初始化家庭账户",
        )
        settings.put(c, "trust:" + alias, pin)
        settings.put(
            c, "investment_accounts", sorted(set(wealth.expected(c)) | {alias})
        )
        db.audit(
            c,
            "investment_trust",
            {
                "alias": alias,
                "origin": pin["origin"],
                "public_fingerprint": db.digest(bytes.fromhex(public)),
            },
        )
    return ingest(c, envelope)


def ingest(c, envelope):
    require_household(c)
    alias = envelope["snapshot"]["account_ref"]
    pin = settings.get(c, "trust:" + alias)
    db.need(
        pin and pin["origin"] == envelope["origin_ref"], "证券账户来源尚未登记或不匹配"
    )
    s = verify(envelope, pin["public_key"])
    result = wealth.store_snapshot(c, s)
    if not result["reused"]:
        db.audit(
            c, "verified_envelope", {"digest": result["digest"], "envelope": envelope}
        )
    else:
        record = c.execute(
            "SELECT details FROM audit WHERE action='verified_envelope' AND json_extract(details,'$.digest')=?",
            (result["digest"],),
        ).fetchone()
        db.need(
            record and json.loads(record[0])["envelope"] == envelope,
            "同一修订签名信封有变化",
        )
    return result
