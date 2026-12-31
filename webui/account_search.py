"""本地扩展：账号页批量邮箱搜索。只返回展示字段，不写入账号或队列。"""
import json
import re
from contextlib import closing

from flask import Flask, jsonify, request

from core import db


_EMAIL = re.compile(r"[a-zA-Z0-9_%+-]+(?:\.[a-zA-Z0-9_%+-]+)*@[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+")
_FILTERS = {"archived", "plan", "codex", "totp", "q", "dateFrom", "dateTo"}
# 对齐原账号表的展示列，避免把密码、密钥、支付链接或整个 payload 带回页面。
_FIELDS = (
    "id", "email", "original_email", "user_name", "email_source", "archived", "created_at",
    "note", "password", "registration_stage", "extra_json",
    "email_change_status", "email_change_error",
    "codex_status", "codex_error",
    "totp_setup_status", "totp_setup_message", "totp_setup_error",
    "live_check_status", "live_check_error", "live_checked_at", "live_check_fingerprint_text",
    "current_plan_type", "plan_type", "plan_check_status", "plan_check_ok", "plan_check_error",
    "plan_check_trigger", "plan_check_queued_at", "plan_check_started_at",
    "plan_check_network_route", "plan_check_proxy_used", "plan_check_proxy_fallback_reason",
    "plan_checked_at", "plan_last_success_at", "plan_expires_at", "expires_at", "plan_renews_at", "renews_at",
    "billing_period", "billing_currency", "discount_amount", "discount_type",
    "discount_expires_at", "discount_promo_campaign_id",
    "eligible_promo_campaigns", "plus_trial_eligible", "plus_trial_discount_percentage",
    "extract_link_status", "extract_link_type", "extract_link_expires_at",
    "extract_link_long_url", "extract_link_copy_paste",
    "extract_link_image_url_png", "extract_link_image_url_svg",
    "extract_link_error", "extract_link_message", "extract_link_job_id",
)

def _list_item(row):
    item = {key: row[key] for key in _FIELDS if row.get(key) is not None}
    item["has_access_token"] = bool(str(row.get("access_token") or "").strip())
    item["totp_enabled"] = bool(row.get("totp_secret"))
    return item


def _valid_email(value):
    if not isinstance(value, str) or len(value) > 254 or "----" in value or not _EMAIL.fullmatch(value):
        return False
    return all(len(label) <= 63 and not label.startswith("-") and not label.endswith("-")
               for label in value.split("@")[1].split("."))


def _search(emails, filters, page, size):
    # 上游合并检查点：复用账号列表的条件构造与分页，只追加完整邮箱匹配。
    where, params = db._account_filter_sql(
        plan_filter=filters.get("plan"), codex_filter=filters.get("codex"),
        totp_filter=filters.get("totp"),
    )
    addresses = json.dumps(emails)
    where.append("account_email_lower(email) IN (SELECT value FROM json_each(?))")
    params.append(addresses)
    rows, total, _ = db._query_collection_page(
        "accounts", archived=filters.get("archived", "0"), q=filters.get("q"),
        date_from=filters.get("dateFrom"), date_to=filters.get("dateTo"),
        extra_where=where, extra_params=params, limit=size, offset=(page - 1) * size,
    )
    # 未入库名单不受归档、分页、日期等条件影响。
    with closing(db.get_sqlite_conn()) as conn:
        missing = [row[0] for row in conn.execute("""
            SELECT input.value FROM json_each(?) AS input
            WHERE NOT EXISTS (
                SELECT 1 FROM accounts WHERE account_email_lower(email) = input.value
            )
        """, (addresses,))]
    return {"items": [_list_item(row) for row in rows], "total": total, "missing": missing}


def register_account_search(app: Flask):
    @app.post("/api/accounts/batch-search")
    def api_account_batch_search():
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or data.keys() - {"emails", "filters", "page", "size"}:
            return jsonify(ok=False, error="仅支持邮箱列表及筛选条件"), 400
        emails = data.get("emails")
        if not isinstance(emails, list) or not emails or not all(map(_valid_email, emails)):
            return jsonify(ok=False, error="请提交有效的邮箱列表"), 400
        filters = data.get("filters", {})
        if (not isinstance(filters, dict) or filters.keys() - _FILTERS
                or not all(isinstance(value, str) for value in filters.values())):
            return jsonify(ok=False, error="筛选条件无效"), 400
        page, size = data.get("page", 1), data.get("size", 20)
        if (type(page) is not int or type(size) is not int or not 1 <= size <= 500
                or not 1 <= page <= (2**63 - 1) // size):
            return jsonify(ok=False, error="分页参数无效"), 400
        unique = list(dict.fromkeys(email.lower() for email in emails))
        response = jsonify(ok=True, **_search(unique, filters, page, size))
        response.cache_control.no_store = True
        return response
