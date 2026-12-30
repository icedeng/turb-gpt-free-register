"""平台同步复核页面。沿用控制台登录和 API 鉴权。"""
from contextlib import closing

from flask import jsonify, make_response, render_template, request

from config import platform_push as cfg
from core import db, platform_push_queue as queue


STATES = {'review': '待复核', 'pending': '排队中', 'running': '处理中', 'waiting': '等待资料',
          'done': '同步完成', 'reconciled': '人工已核账', 'archived': '已归档', 'all': '全部状态'}
REASONS = {
    'binding_incomplete': '缺少订单、渠道、号码或绑定时间', 'binding_cost_unknown': '费用或币种不明',
    'binding_review': '已有其他绑定订单', 'different_order': '平台已有其他绑定订单',
    'binding_conflict': '平台绑定资料不一致', 'duplicate_order': '本地渠道和订单号重复',
    'prior_order': '旧日志已有费用提交记录，请核账',
    'historical_order': '历史绑定，请单独核账', 'order_conflict': '订单归属或费用冲突',
    'account_not_found': '缺少本地账号', 'account_changed': '账号归属有变或不唯一',
    'local_archived': '本地账号已归档', 'account_missing': '平台未登记账号',
    'stale_binding': '绑定时间过早', 'stale_event': '业务时间或版本过期',
    'retry_data_changed': '重试资料发生变化', 'timeout': '请求超时，请先查平台记录',
    'plan_unknown': '套餐未知', 'validation': '本地校验失败', 'unauthorized': '平台鉴权失败',
    'unavailable': '平台暂不可用', 'invalid_fields': '平台字段校验失败',
    'updated': '平台已更新', 'unchanged': '平台无变化', 'already_synced': '已同步',
}


def register_platform_review_routes(app):
    @app.get('/platform-reviews')
    def platform_reviews():
        state = request.args.get('state', 'review')
        if state not in STATES:
            state = 'review'
        history = request.args.get('history') == '1'
        page = max(1, request.args.get('page', 1, type=int))
        query = request.args.get('q', '').strip()[:100]
        where, args = ['t.scope=?'], [queue.scope()]
        if state != 'all':
            where.append('t.state=?')
            args.append(state)
        if history:
            where.append("t.kind='history'")
        if query:
            where.append('(p.activation_id=? OR t.email=? OR CAST(t.account_id AS TEXT)=?)')
            args.extend([query, query.lower(), query])
        source = """FROM platform_push_tasks t LEFT JOIN phone_verifications p
            ON p.id=t.phone_id AND account_email_lower(trim(p.email))=t.email WHERE """ + ' AND '.join(where)
        db.ensure_sqlite()
        with closing(db.get_sqlite_conn()) as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            queue._ensure_queue(conn)
            total = conn.execute('SELECT count(*) ' + source, args).fetchone()[0]
            pages = max(1, (total + 49) // 50)
            page = min(page, pages)
            rows = conn.execute("""SELECT t.id,t.account_id,t.state,t.kind,t.reason,t.phone_id,t.updated_at,
                t.confirmed_order IS NOT NULL AS confirmed, p.provider,p.activation_id,
                COALESCE(NULLIF(p.cost_text,''),p.cost) AS cost,p.created_at AS bound_at
                """ + source + ' ORDER BY t.id DESC LIMIT 50 OFFSET ?', [*args, (page - 1) * 50]).fetchall()
        response = make_response(render_template('platform_reviews.html', rows=rows, states=STATES,
            reasons=REASONS, page=page, pages=pages, total=total, state=state, history=history,
            query=query, enabled=cfg.GPT_ASSET_PUSH_ENABLED))
        response.headers['Cache-Control'] = 'no-store'
        return response

    @app.post('/api/platform-reviews')
    def api_platform_review():
        data = request.get_json(silent=True)
        if not request.is_json or not isinstance(data, dict):
            return jsonify(ok=False, error='请提交 JSON 对象'), 400
        if not cfg.GPT_ASSET_PUSH_ENABLED:
            return jsonify(ok=False, error='平台同步未开启'), 409
        action, task_id = data.get('action'), data.get('id')
        if action == 'scan':
            return jsonify(ok=True, added=queue.backfill_history())
        if action not in ('retry', 'reconcile') or type(task_id) is not int or not 0 < task_id < 2**63:
            return jsonify(ok=False, error='操作或任务编号无效'), 400
        try:
            queue.review_platform_task(task_id, reconciled=action == 'reconcile', merge_only=action == 'retry')
        except ValueError as exc:
            return jsonify(ok=False, error=str(exc)), 409
        return jsonify(ok=True)
