"""已有账号的资料同步队列。按邮箱串行，手机订单逐条排队，不保存令牌或请求体。"""
from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from uuid import uuid4

from config import platform_push as cfg
from core import db

logger = logging.getLogger(__name__)
_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="platform-push")
_LOCK = threading.Lock()
_PENDING: set[str] = set()
_TIMER = None
_RETRY_DELAYS = (15, 60, 300)


def scope() -> str:
    # 防止配置热更新后将旧任务转发到不同平台或渠道。Token 轮换不影响队列。
    values = [cfg.GPT_ASSET_PUSH_BASE_URL.strip().rstrip('/'), cfg.GPT_ASSET_PUSH_SOURCE.strip(),
              cfg.GPT_ASSET_REGISTRATION_SOURCE.strip()]
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()


def _ensure_queue(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS platform_push_tasks (
        id INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL, email TEXT NOT NULL,
        phone_id INTEGER, account_id INTEGER, notified INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL DEFAULT 'pending', reason TEXT,
        due REAL NOT NULL DEFAULT 0, lease TEXT, retries INTEGER NOT NULL DEFAULT 0,
        original_source TEXT, confirmed_order TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        kind TEXT NOT NULL DEFAULT 'normal', resend_count INTEGER NOT NULL DEFAULT 0,
        business_only INTEGER NOT NULL DEFAULT 0,
        UNIQUE(scope, phone_id))''')
    columns = {r[1] for r in conn.execute('PRAGMA table_info(platform_push_tasks)')}
    if 'kind' not in columns:
        conn.execute("ALTER TABLE platform_push_tasks ADD COLUMN kind TEXT NOT NULL DEFAULT 'normal'")
    if 'resend_count' not in columns:
        conn.execute("ALTER TABLE platform_push_tasks ADD COLUMN resend_count INTEGER NOT NULL DEFAULT 0")
    if 'business_only' not in columns:
        conn.execute("ALTER TABLE platform_push_tasks ADD COLUMN business_only INTEGER NOT NULL DEFAULT 0")
    conn.execute('''CREATE INDEX IF NOT EXISTS idx_platform_push_tasks_active
        ON platform_push_tasks(scope,email,id) WHERE state IN ('running','pending','waiting')''')
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_platform_push_tasks_review
        ON platform_push_tasks(scope,email,id) WHERE state='review'""")


def add_task(conn, email: str, *, phone_id: int | None = None):
    _ensure_queue(conn)
    email = email.strip().lower()
    target, now = scope(), datetime.now(timezone.utc).isoformat(timespec="microseconds")
    conn.execute("""UPDATE platform_push_tasks SET notified=1
                    WHERE scope=? AND email=? AND state='running'""", (target, email))
    conn.execute("""UPDATE platform_push_tasks SET state='pending', due=0, updated_at=?
                    WHERE scope=? AND email=? AND state='waiting'""", (now, target, email))
    # 只有尚未开始的套餐通知可以合并。重试中的任务必须保持原请求。
    if phone_id is None and conn.execute("""SELECT 1 FROM platform_push_tasks
            WHERE scope=? AND email=? AND phone_id IS NULL AND state='pending' AND retries=0
            AND lease IS NULL AND reason IS NULL LIMIT 1""", (target, email)).fetchone():
        return
    conn.execute('''INSERT INTO platform_push_tasks(scope,email,phone_id,created_at,updated_at,account_id)
                    VALUES(?,?,?,?,?,(SELECT id FROM accounts WHERE account_email_lower(email)=? ORDER BY id LIMIT 1))
                    ON CONFLICT(scope,phone_id) DO NOTHING''',
                 (target, email, phone_id, now, now, email))


def enqueue_platform_push(email: str) -> dict:
    if not cfg.GPT_ASSET_PUSH_ENABLED:
        return {"accepted": False, "reason": "disabled"}
    email = (email or '').strip().lower()
    if not email:
        return {"accepted": False, "reason": "empty_email"}
    db.ensure_sqlite()
    with closing(db.get_sqlite_conn()) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        add_task(conn, email)
    return start_pending_pushes(email)


# 保留与旧库部分索引相同的条件，在排序前排除等待资料的任务。就绪通知会将其转回 pending。
_RUNNABLE = "state IN ('running','pending','waiting') AND state<>'waiting'"
# 轮询和领取共用排序，重新唤醒的旧任务不能抢占当前租约或插入重试中间。
_ORDER = "(state='running') DESC, (retries>0) DESC, id"
_HEAD = f"""SELECT id FROM (
    SELECT id, ROW_NUMBER() OVER (PARTITION BY email ORDER BY {_ORDER}) AS position
    FROM platform_push_tasks WHERE scope=? AND {_RUNNABLE}
) WHERE position=1"""


def backfill_history() -> int:
    """启动或管理员手动扫描。旧记录只归属一个目标，切换配置不重放其他平台的订单。"""
    if not cfg.GPT_ASSET_PUSH_ENABLED:
        return 0
    db.ensure_sqlite()
    target = scope()
    now = datetime.now(timezone.utc).isoformat(timespec='microseconds')
    with closing(db.get_sqlite_conn()) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        _ensure_queue(conn)
        conn.execute("""CREATE INDEX IF NOT EXISTS idx_platform_push_phone
                        ON platform_push_tasks(phone_id) WHERE phone_id IS NOT NULL""")
        conn.execute("""CREATE INDEX IF NOT EXISTS idx_phone_verifications_order
                        ON phone_verifications(trim(provider) COLLATE NOCASE,trim(activation_id))""")
        conn.execute("""CREATE INDEX IF NOT EXISTS idx_phone_verifications_history
                        ON phone_verifications(account_email_lower(trim(email)),id)""")
        # 不调用 add_task，避免历史扫描唤醒同邮箱的其他任务或合并套餐通知。
        conn.execute("""INSERT INTO platform_push_tasks
            (scope,email,phone_id,account_id,created_at,updated_at,kind)
            SELECT ?,account_email_lower(trim(p.email)),p.id,
                   (SELECT id FROM accounts WHERE account_email_lower(email)=account_email_lower(trim(p.email))
                    ORDER BY id LIMIT 1),?,?,'history'
            FROM phone_verifications p
            WHERE NOT EXISTS (SELECT 1 FROM platform_push_tasks t WHERE t.phone_id=p.id)
            ORDER BY p.id""", (target, now, now))
        return conn.execute('SELECT changes()').fetchone()[0]


def _claim(email):
    with closing(db.get_sqlite_conn()) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        row = conn.execute(f"""SELECT * FROM platform_push_tasks WHERE scope=? AND email=?
            AND {_RUNNABLE} ORDER BY {_ORDER} LIMIT 1""", (scope(), email)).fetchone()
        if not row or row['due'] > time.time():
            return None
        lease = uuid4().hex
        kind, business_only = row['kind'], row['business_only']
        # 前序资料尚未就绪时，新任务只补本单或套餐。领取时固化范围，租约恢复和重试沿用原请求。
        if (row['state'] == 'pending' and not row['retries'] and not row['confirmed_order']
                and conn.execute("""SELECT 1 FROM platform_push_tasks
                    WHERE scope=? AND email=? AND state='waiting' AND id<? LIMIT 1""",
                    (row['scope'], email, row['id'])).fetchone()):
            business_only = 1
            if kind == 'normal':
                kind = 'business'
        elif kind == 'normal' and conn.execute("""SELECT 1 FROM platform_push_tasks
                WHERE scope=? AND email=? AND state='review' AND id<? LIMIT 1""",
                (row['scope'], email, row['id'])).fetchone():
            kind = 'business'
        conn.execute("""UPDATE platform_push_tasks SET state='running',notified=0,lease=?,due=?,updated_at=?,
                        kind=?,business_only=? WHERE id=?""",
                     (lease, time.time()+max(300, cfg.GPT_ASSET_PUSH_TIMEOUT*3),
                      db.get_now(), kind, business_only, row['id']))
        return dict(row, lease=lease, kind=kind, business_only=business_only)


def _finish(task, result):
    reason = result.get('reason') or result['status']
    retries, delay = task['retries'], 0
    state = 'review'
    if reason == 'archived':
        state = 'archived'
    elif result.get('ok'):
        state = 'done'
    elif reason in ('account_not_ready', 'twofa_not_ready'):
        state = 'waiting'
    elif (reason == 'account_not_found' and task['business_only'] and task['kind'] == 'business'
          and task['account_id'] is None and not task['resend_count']):
        # 订单可能先于本地账号入库。保留就绪通知的唤醒能力，历史补录和已关联账号仍需复核。
        state, reason = 'waiting', 'account_not_ready'
    elif reason in ('busy', 'disabled', 'scope_changed'):
        state, delay = 'pending', 15
        if task['reason'] == 'reviewed':
            reason = 'reviewed'
    elif result.get('retryable') and retries < len(_RETRY_DELAYS):
        state, delay = 'pending', _RETRY_DELAYS[retries]
        retries += 1
    with closing(db.get_sqlite_conn()) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        # 读账号后、写入 waiting 前若收到就绪通知，立即复查一次。
        if state == 'waiting' and conn.execute("""SELECT 1 FROM platform_push_tasks
                WHERE id=? AND lease=? AND notified=1""", (task['id'], task['lease'])).fetchone():
            state = 'pending'
        changed = conn.execute('''UPDATE platform_push_tasks SET state=?,reason=?,due=?,retries=?,
            lease=NULL,updated_at=? WHERE id=? AND lease=?''',
            (state, reason, time.time()+delay, retries, db.get_now(), task['id'], task['lease'])).rowcount
        if changed and state == 'archived':
            conn.execute("""UPDATE platform_push_tasks SET state='archived',reason='archived',updated_at=?
                WHERE scope=? AND email=? AND state IN ('pending','waiting')""",
                (db.get_now(), task['scope'], task['email']))
    if changed and state == 'review':
        logger.warning('平台同步任务 %s 待复核，原因 %s', task['id'], reason)
    return changed and (state in ('done', 'review', 'waiting') or (state == 'pending' and not delay))


def _run_push(email):
    from core.platform_push_service import push_account_by_email, push_business_task
    last = {"ok": False, "status": "skipped", "reason": "busy"}
    while cfg.GPT_ASSET_PUSH_ENABLED:
        task = _claim(email)
        if task is None:
            break
        try:
            if task['kind'] == 'normal':
                result = push_account_by_email(email, automatic=True, task=task)
            else:
                result = push_business_task(task)
        except Exception as exc:
            logger.warning('平台同步任务 %s 异常：%s', task['id'], type(exc).__name__)
            result = {'ok': False, 'status': 'failed', 'reason': 'validation' if isinstance(exc, ValueError)
                      else 'local_error', 'retryable': isinstance(exc, sqlite3.OperationalError)}
        if result.get('reason') != 'already_synced' or not last.get('ok'):
            last = result
        if not _finish(task, result):
            break
    return last


def _release(email, future):
    with _LOCK:
        _PENDING.discard(email)
    if not future.cancelled() and future.exception():
        logger.warning('平台同步中断，待恢复：%s', type(future.exception()).__name__)


def _submit(email):
    with _LOCK:
        if email in _PENDING or len(_PENDING) >= 200:
            return {'accepted': False, 'reason': 'busy' if email in _PENDING else 'deferred'}
        try:
            future = _EXECUTOR.submit(_run_push, email)
        except RuntimeError:
            return {'accepted': False, 'reason': 'deferred'}
        _PENDING.add(email)
    future.add_done_callback(lambda done: _release(email, done))
    return {'accepted': True, 'future': future}


def _poll():
    global _TIMER
    with _LOCK:
        _TIMER = None
    try:
        start_pending_pushes(recover_history=False)
    except sqlite3.Error as exc:
        logger.warning('平台同步恢复延迟：%s', type(exc).__name__)


def start_pending_pushes(email: str = '', *, recover_history: bool = True):
    """启动时恢复未处理任务。定时器只负责唤醒，进程退出后由下次启动接续。"""
    global _TIMER
    if not cfg.GPT_ASSET_PUSH_ENABLED:
        return {'accepted': False, 'reason': 'disabled'}
    with _LOCK:
        if _TIMER is None:
            _TIMER = threading.Timer(10, _poll)
            _TIMER.daemon = True
            _TIMER.start()
    if email:
        return _submit(email.strip().lower())
    if recover_history:
        count = backfill_history()
        if count:
            logger.info('已补入 %s 条历史订单任务', count)
    db.ensure_sqlite()
    with closing(db.get_sqlite_conn()) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        _ensure_queue(conn)
        rows = conn.execute(f'''SELECT email FROM platform_push_tasks WHERE id IN ({_HEAD})
            AND state IN ('pending','running') AND due<=? ORDER BY due,id LIMIT 200''',
            (scope(), time.time())).fetchall()
    for row in rows:
        _submit(row['email'])


def resend_platform_task(task_id: int, expected_count: int, *, business_only: bool = False) -> None:
    """复用已完成任务的订单唯一键，每次主动重发单独记录请求和重试。"""
    if not cfg.GPT_ASSET_PUSH_ENABLED:
        raise ValueError('平台同步未开启')
    db.ensure_sqlite()
    with closing(db.get_sqlite_conn()) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        _ensure_queue(conn)
        # 比较页面上的轮次，防止另一窗口在任务迅速完成后重复提交。
        row = conn.execute("""SELECT email FROM platform_push_tasks
            WHERE id=? AND scope=? AND state='done' AND resend_count=?""",
            (task_id, scope(), expected_count)).fetchone()
        if not row:
            raise ValueError('任务状态已变化或已再次入队，请刷新列表')
        # 发送范围独立于历史类型和失败原因，超时重试或重启后仍沿用本轮选择。
        conn.execute("""UPDATE platform_push_tasks SET state='pending',reason='resend',
            kind=CASE WHEN kind='history' THEN kind ELSE 'business' END,
            business_only=?, resend_count=resend_count+1, confirmed_order=NULL, original_source=NULL,
            lease=NULL, retries=0, notified=0, due=0, updated_at=? WHERE id=?""",
            (business_only, db.get_now(), task_id))
    # 持久化后再唤醒。线程池忙时仍由定时轮询接续。
    start_pending_pushes(row['email'])


def review_platform_task(task_id: int, *, original_source: str = '', new_order_id: str = '',
                         reconciled: bool = False, merge_only: bool = False, business_only: bool = False):
    """人工核对后重新提交；明确指定原注册来源及订单号才允许登记换绑。"""
    if not cfg.GPT_ASSET_PUSH_ENABLED:
        raise ValueError('平台同步未开启')
    original_source, new_order_id = original_source.strip(), new_order_id.strip()
    if type(reconciled) is not bool or (reconciled and (original_source or new_order_id)):
        raise ValueError('已人工对账与重新提交不能同时选择')
    if bool(original_source) != bool(new_order_id) or max(len(original_source), len(new_order_id)) > 100:
        raise ValueError('请同时指定原注册来源与新订单号，长度均不超过 100')
    db.ensure_sqlite()
    with closing(db.get_sqlite_conn()) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        _ensure_queue(conn)
        row = conn.execute("SELECT * FROM platform_push_tasks WHERE id=? AND scope=? AND state='review'",
                           (task_id, scope())).fetchone()
        if not row:
            raise ValueError('当前平台没有该待复核任务')
        if (merge_only or business_only) and (row['confirmed_order'] or new_order_id):
            raise ValueError('已确认的换绑任务不能作为普通补录重试')
        if business_only and row['reason'] in ('prior_order', 'historical_order'):
            raise ValueError('该订单需要人工核账')
        if row['kind'] == 'history' and new_order_id:
            raise ValueError('历史补录仅允许补缺，不能登记换绑')
        if row['confirmed_order'] and new_order_id and (row['confirmed_order'] != new_order_id or
                                                       row['original_source'] != original_source):
            raise ValueError('已确认的订单和原渠道不允许变更')
        if new_order_id and not row['confirmed_order']:
            if row['reason'] not in ('binding_review', 'different_order', 'binding_conflict') or not conn.execute(
                    'SELECT 1 FROM phone_verifications WHERE id=? AND activation_id=? AND account_email_lower(email)=?',
                    (row['phone_id'], new_order_id, row['email'])).fetchone():
                raise ValueError('该任务不允许登记此换绑订单')
        # 人工操作可能早于工作线程领取下一条，固定后续任务的业务范围。
        conn.execute("""UPDATE platform_push_tasks SET kind='business'
            WHERE scope=? AND email=? AND id>? AND kind='normal' AND state='pending' AND retries=0""",
            (row['scope'], row['email'], task_id))
        if reconciled:
            # 管理员已在工作台完成核对。保留原失败原因，不伪造平台成功日志。
            conn.execute("UPDATE platform_push_tasks SET state='reconciled',updated_at=? WHERE id=?",
                         (db.get_now(), task_id))
        else:
            conn.execute("""UPDATE platform_push_tasks SET state='pending',reason='reviewed',due=0,retries=0,updated_at=?,
                kind=CASE WHEN kind='history' THEN kind ELSE 'business' END,
                business_only=?,
                original_source=COALESCE(?,original_source),confirmed_order=COALESCE(?,confirmed_order)
                WHERE id=?""", (db.get_now(), business_only, original_source or None, new_order_id or None, task_id))
    if reconciled:
        return {'accepted': True, 'state': 'reconciled'}
    return start_pending_pushes(row['email'])
