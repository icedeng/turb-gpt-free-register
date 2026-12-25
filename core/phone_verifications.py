# -*- coding: utf-8 -*-
"""codex 接码的手机记录"""
from contextlib import closing
from core import db

_ACQUIRED_META: dict[str, dict] = {}


def set_activation_meta(
        activation_id: str,
        *,
        cost=None,
        country: str = "",
        provider: str = "",
) -> None:
    """取号成功时暂存费用、国家等元数据。"""
    key = str(activation_id or "").strip()
    if not key:
        return
    _ACQUIRED_META[key] = {
        "cost": cost,
        "country": str(country or "").strip(),
        "provider": str(provider or "").strip(),
    }


def get_activation_meta(activation_id: str) -> dict:
    """读取取号时缓存的费用、国家等元数据。"""
    return dict(_ACQUIRED_META.get(str(activation_id or "").strip()) or {})


def clear_activation_meta(activation_id: str) -> None:
    """完成或取消激活时清理缓存，避免内存累积。"""
    _ACQUIRED_META.pop(str(activation_id or "").strip(), None)


def insert_phone_verification(
        *,
        email: str,
        phone: str,
        provider: str = "",
        activation_id: str = "",
        cost=None,
        country: str = "",
) -> int:
    """记录验证成功的邮箱、手机号及接码费用。"""
    db.ensure_sqlite()
    cost_val = None
    if cost not in (None, ""):
        try:
            cost_val = float(cost)
        except (TypeError, ValueError):
            cost_val = None
    with db.LOCK, closing(db.get_sqlite_conn()) as conn, conn:
        cur = conn.execute(
            "INSERT INTO phone_verifications(email, phone, provider, activation_id, cost, country, created_at) "
            "VALUES(?, ?, ?, ?, ?, ?, ?)",
            (
                str(email or "").strip(),
                str(phone or "").strip(),
                str(provider or "").strip(),
                str(activation_id or "").strip(),
                cost_val,
                str(country or "").strip(),
                db.get_now(),
            ),
        )
        return int(cur.lastrowid)


def record_verified_phone(
        *,
        email: str,
        phone: str,
        provider: str,
        activation_id: str,
) -> int | None:
    """读取缓存的费用元数据并写入数据库，适合在验证通过处一行调用。"""
    if not email or not phone:
        return None
    meta = get_activation_meta(activation_id)
    return insert_phone_verification(
        email=email,
        phone=phone,
        provider=meta.get("provider") or provider,
        activation_id=activation_id,
        cost=meta.get("cost"),
        country=meta.get("country", ""),
    )
