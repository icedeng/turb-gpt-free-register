# -*- coding: utf-8 -*-
"""codex 接码的手机记录"""
import logging
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

from config import platform_push as cfg
from core import db

logger = logging.getLogger(__name__)

_ACQUIRED_META: dict[tuple[str, str], dict] = {}


def _order_key(provider: str, activation_id: str) -> tuple[str, str]:
    return str(provider or "").strip().lower(), str(activation_id or "").strip()


def set_activation_meta(
        activation_id: str,
        *,
        cost=None,
        country: str = "",
        provider: str = "",
) -> None:
    """取号成功时暂存费用、国家等元数据。"""
    key = _order_key(provider, activation_id)
    if not key[1]:
        return
    _ACQUIRED_META[key] = {
        "cost": cost,
        "country": str(country or "").strip(),
        "provider": str(provider or "").strip(),
    }


def get_activation_meta(activation_id: str, *, provider: str = "") -> dict:
    """读取取号时缓存的费用、国家等元数据。"""
    return dict(_ACQUIRED_META.get(_order_key(provider, activation_id)) or {})


def clear_activation_meta(activation_id: str, *, provider: str = "") -> None:
    """完成或取消激活时清理缓存，避免内存累积。"""
    _ACQUIRED_META.pop(_order_key(provider, activation_id), None)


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
    cost_text = None
    if cost not in (None, ""):
        try:
            amount = Decimal(str(cost))
            if amount.is_finite() and 0 <= amount < 10 ** 10:
                cost_text = str(amount)
        except InvalidOperation:
            pass
    with db.LOCK, closing(db.get_sqlite_conn()) as conn, conn:
        cur = conn.execute(
            "INSERT INTO phone_verifications(email, phone, provider, activation_id, cost, country, created_at, cost_text) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
            (
                str(email or "").strip(),
                str(phone or "").strip(),
                str(provider or "").strip(),
                str(activation_id or "").strip(),
                cost_text,
                str(country or "").strip(),
                datetime.now(timezone.utc).isoformat(timespec="microseconds"),
                cost_text,
            ),
        )
        record_id = int(cur.lastrowid)
        if cfg.GPT_ASSET_PUSH_ENABLED:
            # 订单与待处理记录同事务提交，进程退出后仍能逐笔对账。
            from core.platform_push_queue import add_task
            add_task(conn, email, phone_id=record_id)
        return record_id


def record_verified_phone(
        *,
        email: str,
        phone: str,
        provider: str,
        activation_id: str,
) -> int | None:
    """保存 Codex 手机验证记录，事务提交后再通知平台同步服务。"""
    if not email or not phone:
        return None
    meta = get_activation_meta(activation_id, provider=provider)
    try:
        record_id = insert_phone_verification(
            email=email,
            phone=phone,
            provider=meta.get("provider") or provider,
            activation_id=activation_id,
            cost=meta.get("cost"),
            country=meta.get("country", ""),
        )
    except Exception:
        logger.exception("[Codex] 手机验证记录保存失败，未提交平台同步")
        return None
    try:
        from core.platform_push_queue import start_pending_pushes
        start_pending_pushes(email)
    except Exception:
        logger.exception("[Codex] 提交平台同步任务失败，手机验证记录已保存")
    return record_id
