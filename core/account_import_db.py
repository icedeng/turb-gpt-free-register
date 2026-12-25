# -*- coding: utf-8 -*-
# coding=utf-8
# coding: utf-8

import re
import json
from core import db


def import_local_accounts(records: list[dict]) -> dict:
    """账号与本地资料同事务写入。旧版仅有邮箱的本地记录允许补齐一次。"""
    parsed = []
    for i, record in enumerate(records, 1):
        if not isinstance(record, dict) or set(record) not in (
                {"email"}, {"email", "registration_password", "totp_secret"}, {"email", "registration_password", "totp_secret", "code_url"}
        ):
            raise ValueError(f"第 {i} 行数据格式有误")
        email = record["email"]
        if (not isinstance(email, str) or len(email) > 254
                or not re.fullmatch(r"[a-zA-Z0-9_.%+-]+@[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+", email)
                or any(sep in email for sep in ("----", "====", ".."))):
            raise ValueError(f"第 {i} 行邮箱无效")
        if "registration_password" in record:
            if any(not isinstance(record[k], str) or not record[k].strip() for k in ("registration_password", "totp_secret")):
                raise ValueError(f"第 {i} 行缺少 ChatGPT 密码或 2FA")
            url = record.get("code_url", "")
            if not isinstance(url, str) or (url and not re.fullmatch(r"https?://[^\s/]+(?:[/?#]\S*)?", url, re.I)):
                raise ValueError(f"第 {i} 行取码接口地址无效")
        parsed.append((email, record))
    db.ensure_sqlite()
    inserted = updated = 0
    with db.LOCK, db.closing(db.get_sqlite_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        now = db.get_now()
        cipher = None
        for email, record in parsed:
            # 按照邮箱查询 accounts 表。
            row = db.select_account(conn, email=email)
            if row is not None:
                # 已存在账号
                if row.get("email_source") != "local_import":
                    # - 账号不是导入产生的账号
                    continue
                # 如果是以前只导入过邮箱的本地记录，就补充
                row["registration_password"] = record.get("registration_password", row.get("registration_password", ""))
                row["totp_secret"] = record.get("totp_secret", row.get("totp_secret", ""))
                row["code_url"] = record.get("code_url", row.get("code_url", ""))
                row["updated_at"] = now
                db.write_account_row(conn, row)
                updated += 1
            else:
                # 新账号
                row = dict(
                    id=db.next_account_id_in_transaction(conn),
                    email=email,
                    email_source="local_import",
                    registration_password=record.get("registration_password", ""),
                    totp_secret=record.get("totp_secret", ""),
                    code_url=record.get("code_url", ""),
                    created_at=now,
                    updated_at=now
                )
                conn.execute(
                    """
                        INSERT INTO accounts(
                            id, email, status, archived,
                            created_at, updated_at, payload
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                    (
                        row["id"],
                        row["email"],
                        row.get("status", ""),
                        int(bool(row.get("archived"))),
                        row["created_at"],
                        row["updated_at"],
                        json.dumps(row, ensure_ascii=False),
                    ),
                )
                inserted += 1
    return dict(inserted=inserted, updated=updated, skipped=len(parsed) - inserted - updated)
