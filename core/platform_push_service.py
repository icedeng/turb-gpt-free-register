"""向管理平台补全已登记账号。队列逐笔读取手机记录，普通通知只补套餐。

自动任务只做 merge。换绑需人工复核具体订单和平台原注册来源。
日志只保存摘要、请求标识和脱敏结果，用于恢复超时请求和核对费用。
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit
from uuid import uuid4

import requests

from config import platform_push as cfg
from core import db
from core.platform_push_queue import enqueue_platform_push, scope

__all__ = ["enqueue_platform_push", "push_account_by_email", "push_account_metadata"]

logger = logging.getLogger(__name__)

# 平台接受的个人套餐名称。匹配本地数据时忽略大小写，发送时保留这里的拼写。
_PLANS = ("Free", "Go", "Plus", "Pro", "ProLite", "ProMax", "other", "unknown")


def _event_time(value: str | None) -> str | None:
    """旧库由 db.get_now() 写入本机时间。按事件当天的本机时区补齐偏移，再统一为 UTC。"""
    if not value:
        return None
    try:
        stamp = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        return stamp.astimezone(timezone.utc).isoformat()
    except (ValueError, OverflowError, OSError):
        return None

def _normalize_email_url(value: str | None) -> str | None:
    """仅接受邮箱池维护的有效 HTTP/HTTPS 取件地址；为空或无效时返回 None（调用方省略）。"""
    if not isinstance(value, str):
        return None
    url = value.strip()
    if url.startswith("-"):
        candidate = url.lstrip("-")
        if candidate.lower().startswith(("http://", "https://")):
            url = candidate
    if not url or len(url) > 4096 or len(url.splitlines()) != 1:
        return None
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    return url

def _phone_fields(row: dict) -> dict:
    """只发送指定订单的业务字段。没有记录时不推断解绑，也不填零费用。"""
    number = (row["phone_number"] or "").strip()
    if not number:
        return {}
    channel = (row["phone_channel"] or "").strip()
    order = (row["phone_order_id"] or "").strip()
    country = (row["phone_country"] or "").strip()
    verified_at = _event_time(row["phone_verified_at"])
    fields = {"phone_bound": True, "phone_number": number}
    if verified_at:
        fields["phone_bound_at"] = verified_at
    if country:
        fields["phone_country"] = country
    if channel:
        fields["phone_channel"] = channel
    if order:
        fields["phone_order_id"] = order
    # 账本中的 SMSBower 费用是美元原价，手续费和汇率由平台计算。
    # 其他渠道没有币种依据，不能套用 SMSBower 的计价方式。
    if row["phone_cost"] is not None and channel.lower() == "smsbower":
        fields["phone_cost"] = _amount(str(row["phone_cost"]), 10)
        fields["phone_currency"] = "USD"

    phone_data: dict[str, str] = {}
    if order:
        phone_data["activation_id"] = order
    if channel:
        phone_data["provider"] = channel
    if country:
        phone_data["country"] = country
    if "phone_cost" in fields:
        phone_data["cost"] = fields["phone_cost"]
        phone_data["currency"] = fields["phone_currency"]
    if verified_at:
        phone_data["verified_at"] = verified_at
    fields["phone_data"] = phone_data
    return fields


def _plan_name(value) -> str | None:
    key = re.sub(r"[\s_-]+", "", str(value or "").lower()).removeprefix("chatgpt")
    return next((name for name in _PLANS if name != "unknown" and name.lower() == key), None)


def push_business_task(task: dict) -> dict:
    """处理历史补录和复核任务，按本轮发送范围读取资料。"""
    def skipped(reason):
        return {"ok": False, "status": "skipped", "reason": reason}

    email, phone_id = task['email'], task['phone_id']
    if not email:
        return skipped('binding_incomplete')
    business_only = task.get('business_only', False)
    if business_only and task['confirmed_order']:
        return skipped('binding_review')
    with closing(db.get_sqlite_conn()) as conn:
        if business_only:
            account_sql = """
                SELECT id, archived,
                       CASE WHEN ? IS NULL AND json_valid(payload) THEN
                           COALESCE(NULLIF(trim(json_extract(payload, '$.current_plan_type')), ''),
                                    json_extract(payload, '$.plan_type'))
                       END AS plan_type
                FROM accounts WHERE account_email_lower(email)=? ORDER BY id LIMIT 2
            """
        else:
            account_sql = """
                    SELECT id, archived,
                           CASE WHEN ? IS NULL AND json_valid(payload) THEN
                               COALESCE(NULLIF(trim(json_extract(payload, '$.current_plan_type')), ''),
                                        json_extract(payload, '$.plan_type'))
                           END AS plan_type,
                           CASE WHEN json_valid(payload) THEN
                               (length(trim(COALESCE(json_extract(payload, '$.totp_secret'), ''))) > 0
                                AND CASE COALESCE(json_extract(payload, '$.totp_setup_status'), '')
                                    WHEN 'success' THEN json_extract(payload, '$.totp_setup_ok') = 1
                                    WHEN '' THEN CASE
                                        WHEN json_valid(json_extract(payload, '$.extra_json'))
                                        THEN json_extract(json_extract(payload, '$.extra_json'),
                                                          '$.pending_totp_enrollment') IS NULL
                                        ELSE 1 END
                                    ELSE 0 END)
                           ELSE 0 END AS twofa_ready,
                           CASE WHEN json_valid(payload) THEN
                               COALESCE(
                                   CASE WHEN json_valid(json_extract(payload, '$.extra_json'))
                                        THEN NULLIF(json_extract(json_extract(payload, '$.extra_json'),
                                                                 '$.registration_password'), '')
                                        ELSE NULL END,
                                   NULLIF(json_extract(payload, '$.registration_password'), '')
                               )
                           END AS account_password,
                           CASE WHEN json_valid(payload) THEN
                               NULLIF(trim(COALESCE(json_extract(payload, '$.totp_secret'), '')), '')
                           END AS totp_secret,
                           (SELECT json_extract(ep.payload, '$.code_url')
                            FROM email_pool ep
                            WHERE ep.source = 'generic_api'
                              AND account_email_lower(ep.email) = account_email_lower(accounts.email)
                            ORDER BY ep.id LIMIT 1) AS email_url
                    FROM accounts WHERE account_email_lower(email)=? ORDER BY id LIMIT 2
                """
        accounts = conn.execute(account_sql, (phone_id, email)).fetchall()
        if not accounts:
            return skipped('account_not_found')
        account = accounts[0]
        if len(accounts) != 1 or task['account_id'] not in (None, account['id']):
            return skipped('account_changed')
        if account['archived']:
            return skipped('local_archived')
        confirmed = task['confirmed_order']
        if phone_id is None:
            plan = _plan_name(account['plan_type'])
            if not plan:
                return skipped('plan_unknown')
            fields = {'plan': plan}
        else:
            row = conn.execute("""
                SELECT phone AS phone_number, provider AS phone_channel, activation_id AS phone_order_id,
                       country AS phone_country, COALESCE(NULLIF(cost_text,''),cost) AS phone_cost,
                       created_at AS phone_verified_at FROM phone_verifications
                WHERE id=? AND account_email_lower(trim(email))=?
            """, (phone_id, email)).fetchone()
            if not row:
                return skipped('binding_incomplete')
            fields = _phone_fields(row)
            if not all(fields.get(k) for k in ('phone_number', 'phone_channel', 'phone_order_id', 'phone_bound_at')):
                return skipped('binding_incomplete')
            if 'phone_cost' not in fields:
                return skipped('binding_cost_unknown')
            if confirmed and (task['kind'] == 'history' or confirmed != fields['phone_order_id']):
                return skipped('order_changed')
            if conn.execute("""SELECT 1 FROM phone_verifications WHERE id<>?
                    AND trim(provider)=? COLLATE NOCASE AND trim(activation_id)=? LIMIT 1""",
                    (phone_id, fields['phone_channel'], fields['phone_order_id'])).fetchone():
                return skipped('duplicate_order')
            # 旧单不能作为当前绑定写入。保留复核记录，不自动改成换绑。
            if task['kind'] == 'history' or task.get('resend_count'):
                # 导入顺序不一定等于绑定顺序。仅有一笔明确最新的订单才可自动补缺。
                current = datetime.fromisoformat(fields['phone_bound_at'])
                for other in conn.execute("""SELECT created_at FROM phone_verifications
                        WHERE account_email_lower(trim(email))=? AND id<>?""", (email, phone_id)):
                    stamp = _event_time(other['created_at'])
                    if not stamp or datetime.fromisoformat(stamp) >= current:
                        return skipped('historical_order')

    if business_only:
        return push_account_metadata(
            email, business_id=str(account['id']), task=task, from_local=True,
            deduplicate=True, duplicate_action='merge', **fields,
        )
    return push_account_metadata(
        email,
        business_id=str(account['id']),
        task=task,
        from_local=True,
        deduplicate=True,
        duplicate_action='update' if confirmed else 'merge',
        new_binding=bool(confirmed),
        registration_source=task['original_source'] if confirmed else None,
        password=None if confirmed else (account['account_password'] or None),
        secret=None if confirmed else (account['totp_secret'] if account['twofa_ready'] else None),
        email_url=None if confirmed else _normalize_email_url(account['email_url']),
        **fields,
    )


def push_account_by_email(email: str, *, automatic: bool = False, task: dict | None = None) -> dict:
    """同步已有账号。队列传入指定记录，直接按邮箱调用仍可补全最近的资料。"""
    email = email.strip().lower()
    if not email:
        raise ValueError("邮箱不能为空")
    if task and (task['scope'] != scope() or task['email'] != email):
        return {"ok": False, "status": "skipped", "reason": "scope_changed"}
    phone_id = (task['phone_id'] or 0) if task else None
    row = _get_push_metadata(email, phone_id)
    if row is None:
        if automatic:
            return {"ok": False, "status": "skipped", "reason": "account_not_ready"}
        raise ValueError("本地未找到该邮箱对应的账号")
    if task and task['account_id'] is not None and task['account_id'] != row['account_id']:
        return {"ok": False, "status": "skipped", "reason": "account_changed"}
    if automatic and not row["twofa_ready"]:
        return {"ok": False, "status": "skipped", "reason": "twofa_not_ready"}

    if row["archived"]:
        return {"ok": False, "status": "skipped", "reason": "local_archived"}
    if phone_id and not all(row[key] for key in ("phone_number", "phone_order_id", "phone_channel")):
        return {"ok": False, "status": "skipped", "reason": "binding_incomplete"}
    # 例如 “ChatGPT Pro_Lite” 先统一成 “prolite”，再映射回平台要求的 “ProLite”。
    # 无法识别的值（如 Team）映射为 None，组装请求时省略，保留平台原值。
    plan = None if phone_id else _plan_name(row["plan_type"])
    # 旧账号表精度只有秒。队列事件用入队时间参与排序，绑定时间始终来自订单。
    events = [_event_time(row[key]) for key in ("account_updated_at", "phone_verified_at")]
    if task:
        events.append(_event_time(task["created_at"]))
    occurred_at = max(filter(None, events), default=None, key=datetime.fromisoformat)
    confirmed = task and task['confirmed_order']
    if confirmed and confirmed != row['phone_order_id']:
        return {"ok": False, "status": "skipped", "reason": "order_changed"}
    if confirmed and (row["phone_cost"] is None or row["phone_channel"].lower() != "smsbower"):
        return {"ok": False, "status": "skipped", "reason": "binding_cost_unknown"}
    # 仅允许本地记录编号作为业务编号。
    return push_account_metadata(
        email,
        business_id=str(row["account_id"]),
        duplicate_action="update" if confirmed else "merge",
        registration_source=task['original_source'] if confirmed else None,
        password=None if confirmed else (row["account_password"] or None),
        secret=None if confirmed else (row["totp_secret"] if row["twofa_ready"] else None),
        email_url=None if confirmed else _normalize_email_url(row["email_url"]),
        new_binding=bool(confirmed),
        task=task,
        plan=plan,
        occurred_at=occurred_at,
        from_local=True,
        deduplicate=automatic,
        **_phone_fields(row),
    )


def _amount(value: str | Decimal | int, digits: int) -> str:
    """按接口要求校验非负金额，digits 限制整数位数，返回普通十进制字符串。

    先转字符串再构造 Decimal，避免引入二进制浮点尾差。超过三位小数直接
    拒绝，避免悄悄改变账面金额。零金额统一写成 "0.000"，未知费用由调用方省略。
    """
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        raise ValueError("费用必须是十进制金额") from None
    if (not amount.is_finite() or amount < 0 or amount >= 10 ** digits
            or amount.as_tuple().exponent < -3):
        raise ValueError(f"费用须非负，整数最多 {digits} 位，小数最多 3 位")
    return format(amount, "f") if amount else "0.000"


def push_account_metadata(
    email: str,
    *,
    duplicate_action: str = "merge",
    registration_source: str | None = None,
    password: str | None = None,
    secret: str | None = None,
    email_url: str | None = None,
    task: dict | None = None,
    plan: str | None = None,
    phone_bound: bool | None = None,
    phone_number: str | None = None,
    phone_country: str | None = None,
    phone_channel: str | None = None,
    phone_order_id: str | None = None,
    new_binding: bool = False,
    phone_bound_at: str | None = None,
    phone_cost: str | Decimal | int | None = None,
    phone_currency: str | None = None,
    phone_data: dict | list | str | None = None,
    other_cost: str | Decimal | int | None = None,
    other_currency: str | None = None,
    request_id: str | None = None,
    business_id: str | None = None,
    occurred_at: str | None = None,
    source_version: int | None = None,
    deduplicate: bool = False,
    from_local: bool = False,
) -> dict:
    """校验业务资料并同步一条已有记录。除 email 外，所有参数都按名称传入。

    写入和去重参数
        duplicate_action 决定平台如何写数据。merge 只补缺失项，update 会更新
        明确传入的值。换绑和解绑必须提供原注册来源，不能夹带套餐修改。
        deduplicate 决定本地是否检查运行中的请求和上次成功提交的内容。
        from_local 用于按邮箱同步，在写日志的事务中分配版本号并恢复重试参数。

    如何读返回值
        status 为 updated 表示平台写入成功，skipped 表示本次跳过，failed 表示失败。
        跳过时结合 reason 判断原因。例如 already_synced 是本地判重，unchanged
        是平台收到请求后确认无需更改。两者都可能返回 ok=True。
        http_status 记录收到的 HTTP 状态码。本地跳过或网络异常时可能为 None。
        retryable 只给出重试建议。重发同一请求时应保持原始参数、来源和
        request_id 一致，新的业务操作使用新编号。

    配置或字段校验失败会在登记发送日志之前抛出 ValueError。
    """
    # 沿用管理平台配置的协议，具体接口路径在 _send_metadata 中统一追加。
    base = cfg.GPT_ASSET_PUSH_BASE_URL.strip().rstrip("/")
    url = urlsplit(base)
    if (url.scheme not in ("http", "https") or not url.hostname or url.username is not None
            or url.query or url.fragment):
        raise ValueError("GPT_ASSET_PUSH_BASE_URL 须为 HTTP 或 HTTPS 基址，不能包含凭据、查询参数或片段")
    token = cfg.GPT_ASSET_PUSH_TOKEN.strip()
    if not token or not token.isascii() or not token.isprintable() or " " in token:
        raise ValueError("请配置有效的 GPT_ASSET_PUSH_TOKEN")
    if cfg.GPT_ASSET_PUSH_TIMEOUT <= 0:
        raise ValueError("GPT_ASSET_PUSH_TIMEOUT 必须大于 0")
    email = email.strip().lower()
    if not email or len(email) > 254 or "----" in email or len(email.splitlines()) != 1:
        raise ValueError("邮箱须为最多 254 字符的单行文本，不能包含 ----")
    if duplicate_action not in ("skip", "merge", "update"):
        raise ValueError("duplicate_action 须为 skip、merge 或 update")
    if duplicate_action == "skip" and (password is None or secret is None):
        raise ValueError("skip 模式必须提交 password 和 secret")
    if duplicate_action == "update" and not registration_source:
        raise ValueError("更新时必须明确提交平台原注册来源或要更正的注册来源")
    if phone_bound is False and duplicate_action != "update":
        raise ValueError("登记解绑必须显式使用 update")
    if (new_binding or phone_bound is False) and plan is not None:
        raise ValueError("换绑或解绑不能同时变更套餐")
    if phone_bound is False and any(v is not None for v in (
            phone_number, phone_country, phone_channel, phone_order_id, phone_bound_at,
            phone_cost, phone_currency, phone_data)):
        raise ValueError("解绑只改变绑定状态，保留原订单及费用")
    if plan is not None and plan not in _PLANS:
        raise ValueError("不支持的个人套餐，请检查名称和大小写")

    # 只组装接口允许的业务字段。None 表示没有这项资料，不能随意替换成 0 或 False。
    # registration_source 是账号注册渠道，source 是发送系统标识。
    # 平台使用 source 和 request_id 联合识别同一请求，business_id 只用于检索。
    payload = {"email": email, "duplicate_action": duplicate_action}
    for key, value in (
        ("registration_source", registration_source if registration_source is not None else cfg.GPT_ASSET_REGISTRATION_SOURCE),
        ("source", cfg.GPT_ASSET_PUSH_SOURCE),
        ("request_id", uuid4().hex if request_id is None else request_id),
        ("business_id", business_id), ("plan", plan), ("phone_number", phone_number),
        ("phone_country", phone_country), ("phone_channel", phone_channel),
        ("phone_order_id", phone_order_id),
    ):
        if value is None:
            continue
        limit = 64 if key == "phone_number" else 100
        if not isinstance(value, str) or not 1 <= len(value.strip()) <= limit:
            raise ValueError(f"{key} 须为 1 至 {limit} 个字符")
        payload[key] = value.strip()

        # 校验并写入 password（保留首尾空格）、secret、email_url
    if password is not None:
        if (not isinstance(password, str) or not password or len(password) > 4096
                or "----" in password or "\n" in password or "\r" in password):
            raise ValueError("password 须为 1 至 4096 字符的单行文本，不能包含 ----")
        payload["password"] = password
    if secret is not None:
        if not isinstance(secret, str):
            raise ValueError("secret 须为字符串")
        cleaned_secret = secret.strip()
        if (not cleaned_secret or len(cleaned_secret) > 512 or "----" in cleaned_secret
                or len(secret.splitlines()) != 1
                or cleaned_secret.startswith("-") or cleaned_secret.endswith("-")):
            raise ValueError("secret 须为 1 至 512 字符的单行文本，不能包含 ----，且两端不能有连字符")
        payload["secret"] = cleaned_secret
    if email_url is not None:
        if not isinstance(email_url, str):
            raise ValueError("email_url 须为字符串")
        if email_url.strip():
            normalized_url = _normalize_email_url(email_url)
            if not normalized_url:
                raise ValueError("email_url 须为最多 4096 字符的有效 HTTP/HTTPS 地址")
            payload["email_url"] = normalized_url


    # 版本和业务发生时间可用于平台的更新顺序检查。版本 0 有效，不能用真假判断。
    # Python 的 bool 是 int 的子类，这里用 type 精确判断，避免把 True 当作版本 1。
    if source_version is not None:
        if type(source_version) is not int or not 0 <= source_version < 2 ** 63:
            raise ValueError("source_version 须为非负的 64 位有符号整数")
        payload["source_version"] = source_version
    # 将 UTC 后缀 Z 转为 +00:00 仅用于解析校验，实际发送仍保留调用方的原始时间。
    for key, value in (("occurred_at", occurred_at), ("phone_bound_at", phone_bound_at)):
        if value is None:
            continue
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except (AttributeError, TypeError, ValueError):
            raise ValueError(f"{key} 须为 ISO 8601 时间") from None
        if parsed.utcoffset() is None:
            raise ValueError(f"{key} 必须包含时区")
        payload[key] = value
    # 省略绑定状态表示未知，明确提交 False 在 update 模式下可能登记解绑。
    if phone_bound is not None:
        if type(phone_bound) is not bool:
            raise ValueError("phone_bound 须为布尔值")
        payload["phone_bound"] = phone_bound
    if phone_order_id is not None and not phone_channel:
        raise ValueError("登记订单时必须提供 phone_channel")
    # 旧调用方仍可传 other_cost 和 other_currency。新版平台统一记账，请求中省略两项。
    if phone_cost is not None:
        payload["phone_cost"] = _amount(phone_cost, 10)
    if phone_currency is not None:
        if phone_cost is None or not isinstance(phone_currency, str) or not re.fullmatch("[A-Z]{3}", phone_currency):
            raise ValueError("phone_currency 须为三位大写字母并与金额一起提交")
        payload["phone_currency"] = phone_currency
    if phone_data is not None:
        if not isinstance(phone_data, (str, dict, list)):
            raise ValueError("phone_data 须为字符串、对象或数组")
        text = phone_data if isinstance(phone_data, str) else json.dumps(
            phone_data, ensure_ascii=False, separators=(",", ":"), allow_nan=False,
        )
        if len(text) > 65536:
            raise ValueError("phone_data 最多 65536 个字符")
        payload["phone_data"] = phone_data
    if type(new_binding) is not bool:
        raise ValueError("new_binding 须为布尔值")
    # 换绑会产生新订单，不能仅凭检测到不同手机号就自动换绑。免费订单也要传 0。
    if new_binding:
        if (duplicate_action != "update" or phone_bound is not True or not phone_order_id
                or not phone_number or not phone_bound_at or phone_cost is None):
            raise ValueError("换绑须使用 update 并提供绑定状态、订单、渠道、号码、时间和费用")
        payload["new_binding"] = True

    # 热加载后不能将队列中的任务发往新目标。
    if task and (task['scope'] != scope() or not cfg.GPT_ASSET_PUSH_ENABLED
                 or base != cfg.GPT_ASSET_PUSH_BASE_URL.strip().rstrip('/')
                 or token != cfg.GPT_ASSET_PUSH_TOKEN.strip()):
        return {"ok": False, "status": "skipped", "reason": "scope_changed"}
    log_id, skipped = _start_log(base, payload, deduplicate=deduplicate, from_local=from_local, task=task)
    if skipped:
        return {"ok": skipped == "already_synced", "status": "skipped", "reason": skipped,
                "http_status": None}
    # 预置失败状态，确保即使发送过程中出现意外异常，finally 也有结果可写。
    result = {
        "request_id": payload["request_id"], "ok": False, "status": "failed",
        "http_status": None, "retryable": False,
    }
    try:
        result = _send_metadata(base, token, payload, result)
        return result
    finally:
        # 平台可能已处理请求，写日志失败不能把成功的操作变成可重试的失败。
        try:
            _finish_log(log_id, result)
        except sqlite3.Error:
            logger.exception("平台推送结果写入失败，记录 ID=%s", log_id)


def _ensure_platform_push_logs(conn: sqlite3.Connection) -> None:
    """按需建表和升级旧表，使用 _start_log 已开启的写事务。

    日志表记录每次实际尝试发送的结果，不承担任务排队功能。一次请求重试多次时，
    source 和 request_id 不变，retry_count 从 0 递增，组合唯一约束保留每次历史。
    账号和邮箱索引支持按 id 倒序查询。新增日志字段时还要考虑已存在的表，
    CREATE TABLE IF NOT EXISTS 不会自动补列。
    """
    conn.execute("""
        CREATE TABLE IF NOT EXISTS platform_push_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id INTEGER,
            task_id INTEGER,
            resend_count INTEGER NOT NULL DEFAULT 0,
            sent_plan TEXT,
            email TEXT NOT NULL COLLATE NOCASE,
            source TEXT NOT NULL,
            request_id TEXT NOT NULL,
            payload_hash TEXT,
            target_hash TEXT,
            source_version INTEGER,
            occurred_at TEXT,
            retryable INTEGER,
            binding_key TEXT,
            binding_time TEXT,
            binding_priced INTEGER,
            new_binding INTEGER,
            retry_count INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'running',
            http_status INTEGER,
            reason TEXT,
            error_message TEXT,
            created_at TEXT NOT NULL,
            completed_at TEXT,
            UNIQUE(source, request_id, retry_count)
        )
    """)
    # 按列升级已有日志。老记录没有这些值，不据此推断换绑或重试。
    existing = {row[1] for row in conn.execute("PRAGMA table_info(platform_push_logs)")}
    for name, kind in (
        ("task_id", "INTEGER"), ("sent_plan", "TEXT"),
        ("resend_count", "INTEGER NOT NULL DEFAULT 0"),
        ("payload_hash", "TEXT"), ("target_hash", "TEXT"),
        ("source_version", "INTEGER"), ("occurred_at", "TEXT"),
        ("retryable", "INTEGER"), ("binding_key", "TEXT"), ("binding_time", "TEXT"),
        ("binding_priced", "INTEGER"), ("new_binding", "INTEGER"),
    ):
        if name not in existing:
            conn.execute(f"ALTER TABLE platform_push_logs ADD COLUMN {name} {kind}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_platform_push_logs_task ON platform_push_logs(task_id, id DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_platform_push_logs_account ON platform_push_logs(account_id, id DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_platform_push_logs_email ON platform_push_logs(email, id DESC)")


def _get_push_metadata(email: str, phone_id: int | None = None) -> dict | None:
    db.ensure_sqlite()
    with closing(db.get_sqlite_conn()) as conn:
        row = conn.execute("""
            SELECT a.id AS account_id, a.archived, COALESCE(NULLIF(a.updated_at, ''), a.created_at) AS account_updated_at,
                   (length(trim(COALESCE(json_extract(a.payload, '$.totp_secret'), ''))) > 0
                    AND CASE COALESCE(json_extract(a.payload, '$.totp_setup_status'), '')
                        WHEN 'success' THEN json_extract(a.payload, '$.totp_setup_ok') = 1
                        WHEN '' THEN CASE
                            WHEN json_valid(json_extract(a.payload, '$.extra_json'))
                            THEN json_extract(json_extract(a.payload, '$.extra_json'),
                                              '$.pending_totp_enrollment') IS NULL
                            ELSE 1 END
                        ELSE 0 END) AS twofa_ready,
                   COALESCE(
                       CASE WHEN json_valid(json_extract(a.payload, '$.extra_json'))
                            THEN NULLIF(json_extract(json_extract(a.payload, '$.extra_json'),
                                                     '$.registration_password'), '')
                            ELSE NULL END,
                       NULLIF(json_extract(a.payload, '$.registration_password'), '')
                   ) AS account_password,
                   NULLIF(trim(COALESCE(json_extract(a.payload, '$.totp_secret'), '')), '') AS totp_secret,
                   (SELECT json_extract(ep.payload, '$.code_url')
                    FROM email_pool ep
                    WHERE ep.source = 'generic_api'
                      AND account_email_lower(ep.email) = account_email_lower(a.email)
                    ORDER BY ep.id LIMIT 1) AS email_url,
                   COALESCE(NULLIF(trim(json_extract(a.payload, '$.current_plan_type')), ''),
                            json_extract(a.payload, '$.plan_type')) AS plan_type,
                   p.phone AS phone_number, p.provider AS phone_channel,
                   p.activation_id AS phone_order_id, p.country AS phone_country,
                   COALESCE(p.cost_text,p.cost) AS phone_cost, p.created_at AS phone_verified_at
            FROM accounts a
            LEFT JOIN phone_verifications p ON p.id = (
                SELECT id FROM phone_verifications
                WHERE email = a.email COLLATE NOCASE AND (? IS NULL OR id=?) ORDER BY id DESC LIMIT 1
            )
            WHERE account_email_lower(a.email) = ?
            ORDER BY a.id LIMIT 1
        """, (phone_id, phone_id, email.strip().lower())).fetchone()
        return dict(row) if row is not None else None


def _digest(*values) -> str:
    """用稳定摘要比较目标、订单和业务资料，日志里不再存一份完整请求。"""
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


# unchanged 也能推进平台时序。归档、请求冲突、超时等均不能作为成功依据。
# created、updated 和 unchanged 都能推进平台时序。
_ACCEPTED = "(status IN ('created', 'updated') OR (status='skipped' AND reason='unchanged'))"


def _prepare_local_request(
    conn: sqlite3.Connection, payload: dict, target: str, binding: str | None,
    retry: sqlite3.Row | None,
) -> str | None:
    """在同一写事务内补齐本地请求的时序和换绑字段。返回字符串表示应停止发送。"""
    # 将自动生成的时序字段固定放到末尾，确保超时重发时 JSON 字段顺序也一致。
    event = payload.pop("occurred_at", None)
    if retry is not None:
        # 只恢复同一业务快照最近一次未确认的请求。绝不为重试重新分配版本或订单。
        payload["request_id"] = retry["request_id"]
        payload["occurred_at"] = retry["occurred_at"]
        payload["source_version"] = retry["source_version"]
        return None

    account = (payload["email"], payload["source"])
    # 失败的请求也占用版本号。允许跳号，避免超时但实际已入账时重复分配同一版本。
    previous = conn.execute("""
        SELECT COALESCE(MAX(source_version), 0) FROM platform_push_logs
        WHERE email=? AND source=?
    """, account).fetchone()[0]
    if previous >= 2 ** 63 - 1:
        return "version_exhausted"
    event = event or datetime.now(timezone.utc).isoformat()
    last_event = conn.execute(f"""
        SELECT occurred_at FROM platform_push_logs
        WHERE email=? AND source=? AND target_hash=? AND {_ACCEPTED} AND occurred_at IS NOT NULL
        ORDER BY id DESC LIMIT 1
    """, (*account, target)).fetchone()
    if last_event and datetime.fromisoformat(event) < datetime.fromisoformat(last_event[0].replace("Z", "+00:00")):
        return "stale_event"
    payload.update(occurred_at=event, source_version=previous + 1)

    if not binding:
        return None
    # 本地历史用于拦截潜在覆盖。无历史时自动任务仍只执行 merge。
    old = conn.execute(f"""
        SELECT binding_key, binding_time FROM platform_push_logs
        WHERE email=? AND source=? AND target_hash=? AND {_ACCEPTED} AND binding_key IS NOT NULL
        ORDER BY id DESC LIMIT 1
    """, (*account, target)).fetchone()
    if not old:
        return None
    if old["binding_key"] == binding:
        return "historical_order" if payload.get("new_binding") else None
    if conn.execute(f"""
        SELECT 1 FROM platform_push_logs WHERE email=? AND source=? AND target_hash=?
        AND binding_key=? AND {_ACCEPTED} LIMIT 1
    """, (*account, target, binding)).fetchone():
        return "historical_order"
    # 日志只证明曾提交过订单，不能证明平台原注册来源、费用或汇率。
    # 由操作员核对后显式登记换绑，最终的订单归属、费用和报价由平台原子校验。
    if not payload.get("new_binding"):
        return "binding_review"
    if old["binding_time"]:
        previous_time = datetime.fromisoformat(old["binding_time"].replace("Z", "+00:00"))
        if datetime.fromisoformat(payload["phone_bound_at"].replace("Z", "+00:00")) <= previous_time:
            return "stale_binding"
    return None


def _start_log(
    base: str, payload: dict, *, deduplicate: bool, from_local: bool = False, task: dict | None = None,
) -> tuple[int | None, str | None]:
    """检查历史并登记发送尝试，返回 (日志 ID, 跳过原因)，两项只有一项有值。

    _PENDING 只在当前进程内有效。CLI 和 WebUI 共用 SQLite 文件时，还要在同一
    写事务里完成检查和插入，防止两个进程同时判断可以发送。退出 with 后事务
    已提交并关闭连接，HTTP 请求不会长时间占用数据库写锁。
    """
    email, source = payload["email"], payload["source"]
    # 按邮箱同步时只比较业务内容。账号表 updated_at 单独变化不触发重发。
    task_id = task["id"] if task else None
    resend_count = task.get('resend_count', 0) if task else 0
    ignored = {"request_id", "occurred_at", "source_version"} if from_local else {"request_id"}
    target = _digest(base, cfg.GPT_ASSET_REGISTRATION_SOURCE.strip() if task else payload["registration_source"])
    binding = None
    if "phone_order_id" in payload:
        binding = _digest(payload["phone_channel"].lower(), payload["phone_order_id"])
    db.ensure_sqlite()
    with closing(db.get_sqlite_conn()) as conn, conn:
        # 先取得写锁再检查表结构和历史记录，其他写入者需等待本次事务结束。
        conn.execute("BEGIN IMMEDIATE")
        _ensure_platform_push_logs(conn)
        prior = None
        if task:
            if not conn.execute("SELECT 1 FROM platform_push_tasks WHERE id=? AND lease=? AND state='running'",
                                (task_id, task['lease'])).fetchone():
                return None, 'busy'
            # 同一轮的超时、租约恢复仍复用原请求。手动再次推送开启新的一轮。
            prior = conn.execute(f"""SELECT *, {_ACCEPTED} AS accepted FROM platform_push_logs
                WHERE task_id=? AND resend_count=? ORDER BY id DESC LIMIT 1""",
                (task_id, resend_count)).fetchone()
            if (prior and prior['status'] == 'failed' and not prior['retryable']
                    and task['reason'] != 'reviewed'):
                return None, prior['reason'] or 'failed'
            if prior and prior['accepted']:
                return None, 'already_synced'
            if task.get('kind') == 'history' and not prior and binding and not resend_count:
                # 旧日志可能早于队列表。已发送过的有价订单不再自动重发，
                # 仅凭日志无法确认远端的实际金额和当前归属。
                if conn.execute(f"""SELECT 1 FROM platform_push_logs WHERE target_hash=?
                        AND source=? AND binding_key=? AND binding_priced=1 AND {_ACCEPTED} LIMIT 1""",
                        (target, source, binding)).fetchone():
                    return None, 'prior_order'
            if prior and (prior['status'] == 'running' or prior['retryable']):
                # 同一业务重试固定套餐，手机号明文不复制到日志，重新读取后核对摘要。
                if prior['sent_plan'] is None:
                    payload.pop('plan', None)
                else:
                    payload['plan'] = prior['sent_plan']
        digest = _digest(base, from_local, {k: v for k, v in payload.items() if k not in ignored})
        if deduplicate or from_local:
            # running 占位有效期取 5 分钟和 3 倍请求超时中的较大值。
            # 过期后只忽略这条占位，保留原日志。窗口过短可能让慢请求重复发送。
            cutoff = datetime.now() - timedelta(seconds=max(300, cfg.GPT_ASSET_PUSH_TIMEOUT * 3))
            if conn.execute("""
                SELECT 1 FROM platform_push_logs WHERE email=? AND source=?
                AND status='running' AND created_at>=? LIMIT 1
            """, (email, source, cutoff.isoformat(timespec="seconds"))).fetchone():
                return None, "busy"
            # 比较最近一次尝试。A 成功后 B 超时，平台可能已收到 B，不能跳过后续的 A。
            latest = conn.execute(f"""
                SELECT *, {_ACCEPTED} AS accepted FROM platform_push_logs
                WHERE email=? AND source=? AND target_hash=?
                ORDER BY id DESC LIMIT 1
            """, (email, source, target)).fetchone()
            if deduplicate and latest and latest["reason"] == "archived":
                return None, "archived"
            retry = None
            if prior and (prior['status'] == 'running' or prior['retryable']):
                if prior['payload_hash'] != digest:
                    return None, 'retry_data_changed'
                retry = prior
            elif latest and latest["payload_hash"] == digest:
                if deduplicate and latest["accepted"] and not resend_count:
                    return None, "already_synced"
                if deduplicate and latest["http_status"] == 409 and not (task and task['reason'] == 'reviewed'):
                    return None, latest['reason'] or 'conflict'
                if (latest["status"] == "running" or latest["retryable"]) and not task:
                    if bool(latest["new_binding"]) != bool(payload.get("new_binding")):
                        return None, "binding_review"
                    retry = latest
            if from_local:
                reason = _prepare_local_request(conn, payload, target, binding, retry)
                if reason:
                    return None, reason
        # 同一来源和请求编号下，首次尝试编号为 0，后续每次重发各新增一行。
        request_id = payload["request_id"]
        cur = conn.execute("""
            INSERT INTO platform_push_logs(
                account_id, email, source, request_id, payload_hash, retry_count, created_at,
                target_hash, source_version, occurred_at, binding_key, binding_time, binding_priced, new_binding,
                task_id, sent_plan, resend_count
            )
            VALUES (
                (SELECT id FROM accounts WHERE account_email_lower(email)=? ORDER BY id LIMIT 1),
                ?, ?, ?, ?,
                (SELECT COALESCE(MAX(retry_count) + 1, 0) FROM platform_push_logs
                 WHERE source=? AND request_id=?),
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
            )
        """, (email, email, source, request_id, digest, source, request_id, db.get_now(),
              target, payload.get("source_version"), payload.get("occurred_at"), binding,
              payload.get("phone_bound_at"), int("phone_cost" in payload), int(bool(payload.get("new_binding"))),
              task_id, payload.get("plan"), resend_count))
        return int(cur.lastrowid), None


def _finish_log(log_id: int, result: dict) -> None:
    """只更新本次尝试的 running 行，避免同一邮箱的不同请求互相覆盖。"""
    # 服务端 detail 可能回显输入，只保存本地定义的错误摘要和已知跳过原因。
    code = result["http_status"]
    error = None
    if result["status"] == "failed":
        if code is None:
            error = result.get("message", "请求执行异常")
        else:
            error = {
                200: "平台响应格式或状态异常",
                401: "平台鉴权失败",
                409: "请求或账号资料冲突",
                422: "平台字段校验失败",
                503: "平台暂不可用" if result["retryable"] else "平台推送未启用",
            }.get(code, f"平台返回 HTTP {code}")
    reason = result.get("reason")
    # reason 已在 HTTP 边界按白名单分类。不得记录远端原始 detail。
    with closing(db.get_sqlite_conn()) as conn, conn:
        conn.execute("""
            UPDATE platform_push_logs
            SET status=?, http_status=?, reason=?, error_message=?, completed_at=?, retryable=?
            WHERE id=? AND status='running'
        """, (result["status"], code, reason, error, db.get_now(), int(bool(result.get("retryable"))), log_id))


def _send_metadata(base: str, token: str, payload: dict, result: dict) -> dict:
    """执行一次同步 HTTP 请求，解析平台结果。自动流程在工作线程中调用这里。

    排查失败时先看 http_status，再看 message。没有收到 HTTP 响应时只返回
    异常类型。收到响应后还要检查 JSON 格式和业务状态，不能只凭 HTTP 200 判定。
    """
    try:
        with requests.Session() as session:
            # 不继承环境代理或 .netrc 认证，不自动跟随重定向。若服务地址迁移，
            # 直接更新配置的基址。timeout 分别约束连接和读取等待，并非任务总时长。
            session.trust_env = False
            response = session.post(
                f"{base}/api/v1/gpt-assets/push",
                headers={"Authorization": f"Bearer {token}"},
                json=payload, timeout=cfg.GPT_ASSET_PUSH_TIMEOUT, allow_redirects=False,
            )
    except requests.RequestException as exc:
        # 超时或普通连接异常可能是暂时故障，TLS 校验问题需要先排查证书和地址。
        retryable = isinstance(exc, (requests.Timeout, requests.ConnectionError))
        return {
            **result, "retryable": retryable and not isinstance(exc, requests.exceptions.SSLError),
            "reason": "timeout" if isinstance(exc, requests.Timeout) else "transport_error",
            "message": f"平台请求失败：{type(exc).__name__}",
        }

    code = response.status_code
    # 503 先按暂时不可用处理。若后面的错误详情明确写了“未启用”，取消重试建议。
    result.update(http_status=code, retryable=code == 503)
    try:
        body = response.json()
    except ValueError:
        body = None
    if code != 200:
        detail = body.get("detail") if isinstance(body, dict) else None
        reason = {401: "unauthorized", 422: "invalid_fields", 503: "unavailable"}.get(code, "http_error")
        if code == 503 and "未启用" in str(detail):
            result["retryable"] = False
            reason = "not_enabled"
        elif code == 409:
            reason = _conflict_reason(detail)
        return {**result, "reason": reason, "message": f"平台返回 HTTP {code} ({reason})"}
    if isinstance(body, dict):
        status, reason = body.get("status"), body.get("reason")
        if ((status in ("created", "updated") and reason is None) or
                (status == "skipped" and reason in (None, "archived", "unchanged"))):
            return {**result, "ok": True, "status": status, "reason": reason}
    return {**result, "reason": "invalid_response", "message": "平台响应格式或资料同步状态异常"}


def _conflict_reason(detail) -> str:
    # 不拼接服务器返回的内容，只记录已知的业务类别。
    if isinstance(detail, str):
        for reason, fragments in (
            ("request_conflict", ("请求编号",)),
            ("stale_event", ("业务时间", "数据版本")),
            ("account_missing", ("账号不存在", "尚未登记")),
            ("binding_cost_unknown", ("费用或报价",)),
            ("different_order", ("已有其他绑定订单",)),
            ("stale_binding", ("绑定时间早于", "绑定时间须晚于")),
            ("binding_conflict", ("手机绑定资料不一致",)),
            ("order_conflict", ("订单", "费用明细")),
        ):
            if any(fragment in detail for fragment in fragments):
                return reason
    return "conflict"
