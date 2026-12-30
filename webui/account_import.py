# -*- coding: utf-8 -*-
# coding=utf-8
# coding: utf-8

from flask import Flask, jsonify, request
from core import account_import_db as db
from webui.account_search import register_account_search  # 本地扩展：批量邮箱搜索


def register_account_import_routes(app: Flask):
    # 本地扩展：批量邮箱搜索沿用账号模块注册入口，避免改动上游 app.py。
    register_account_search(app)

    @app.post("/api/accounts/import-local")
    def api_import_local_accounts():
        data = request.get_json(silent=True) or {}
        if set(data) == {"emails"} and isinstance(data["emails"], list):
            records = [{"email": email} for email in data["emails"]]
        elif set(data) == {"records"} and isinstance(data["records"], list):
            records = data["records"]
        else:
            records = []
        if not records:
            return jsonify(ok=False, error="请提交账号列表"), 400
        try:
            result = db.import_local_accounts(records)
        except ValueError as exc:
            return jsonify(ok=False, error=str(exc)), 400
        return jsonify(ok=True, **result)
