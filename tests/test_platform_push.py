"""只使用临时库和模拟的管理平台，不发送真实请求。"""
import json
import tempfile
import unittest
from contextlib import ExitStack, closing
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from core import db, phone_verifications as phones, platform_push_queue as queue, platform_push_service as service
from core.platform_push_queue import start_pending_pushes

EMAIL = 'asset@example.test'


def response(code=200, **body):
    result = Mock(status_code=code)
    result.json.return_value = body or {'status': 'updated'}
    return result


class PlatformPushTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        paths = {key: root / key for key in (
            '_OUTLOOK_JSON', '_GENERIC_API_EMAIL_JSON', '_DOMAIN_EMAIL_JSON', '_JOBS_JSON',
            '_LEGACY_ACCOUNTS_JSON', '_LEGACY_OUTLOOK_JSON', '_LEGACY_JOBS_JSON', '_LEGACY_SQLITE',
            '_LEGACY_CODEX_EXPORT_STATE', '_CODEX_DIR', '_CODEX_AGENT_DIR', '_TOKENS_TXT', '_ACCOUNTS_TXT',
            '_ACCOUNTS_JSON', '_LOG_DIR', '_DATA_DIR')}
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.multiple(db, **paths, _SQLITE_READY=False, _SQLITE_READY_PATH=None))
        stack.enter_context(patch.multiple(service.cfg, GPT_ASSET_PUSH_ENABLED=True,
            GPT_ASSET_PUSH_TOKEN='test', GPT_ASSET_PUSH_BASE_URL='https://assets.example.test',
            GPT_ASSET_REGISTRATION_SOURCE='默认渠道', GPT_ASSET_PUSH_SOURCE='test', GPT_ASSET_PUSH_TIMEOUT=5))
        stack.enter_context(patch.object(queue, 'start_pending_pushes'))
        self.post = stack.enter_context(patch.object(requests.Session, 'post', return_value=response()))
        db.ensure_sqlite()
        self.sql('INSERT INTO accounts(id,email,payload) VALUES(1,?,?)', EMAIL,
                 json.dumps({'plan_type': 'Plus', 'totp_secret': 'dummy', 'password': 'dummy'}))

    def sql(self, query, *args):
        with closing(db.get_sqlite_conn()) as conn, conn:
            return [dict(row) for row in conn.execute(query, args)]

    def tasks(self):
        return self.sql('SELECT * FROM platform_push_tasks ORDER BY id')

    def order(self, key, cost='0.125'):
        return phones.insert_phone_verification(email=EMAIL, phone='+12025550100', activation_id=key,
                                                provider='SMSBower', cost=cost)

    def test_platform_url_preserves_protocol_and_rejects_unsafe_components(self):
        for base in ('http://assets.example.test:8888', 'https://assets.example.test'):
            with self.subTest(base=base), patch.object(service.cfg, 'GPT_ASSET_PUSH_BASE_URL', base + '/'):
                result = service.push_account_metadata(EMAIL, plan='Free')
                self.assertTrue(result['ok'])
                self.assertEqual(self.post.call_args.args[0], base + '/api/v1/gpt-assets/push')
                self.assertFalse(self.post.call_args.kwargs['allow_redirects'])

        self.post.reset_mock()
        for base in ('ftp://assets.example.test', 'http://', 'http://user@assets.example.test',
                     'http://assets.example.test?x=1', 'http://assets.example.test#fragment'):
            with self.subTest(base=base), patch.object(service.cfg, 'GPT_ASSET_PUSH_BASE_URL', base):
                with self.assertRaisesRegex(ValueError, 'GPT_ASSET_PUSH_BASE_URL'):
                    service.push_account_metadata(EMAIL, plan='Free')
        self.post.assert_not_called()

    def test_order_history_and_explicit_rebind(self):
        self.order('one')
        self.order('two', '0')
        self.order('three')
        queue._run_push(EMAIL)
        first, second, third = self.tasks()
        self.assertEqual((first['state'], second['reason'], third['reason']),
                         ('done', 'binding_review', 'binding_review'))
        self.assertEqual(self.post.call_count, 1)
        with self.assertRaises(ValueError):
            queue.review_platform_task(second['id'], original_source='原渠道', new_order_id='three')
        queue.review_platform_task(second['id'], original_source='原渠道', new_order_id='two')
        queue._run_push(EMAIL)
        body = self.post.call_args.kwargs['json']
        self.assertTrue(body['new_binding'])
        self.assertEqual(body['duplicate_action'], 'update')
        self.assertEqual(body['registration_source'], '原渠道')
        self.assertEqual(body['phone_cost'], '0.000')
        self.assertNotIn('plan', body)
        self.assertEqual(body['phone_data']['activation_id'], 'two')
        self.assertEqual(body['phone_data']['cost'], '0.000')
        self.assertNotIn('dummy', json.dumps(body))
        self.assertEqual(self.tasks()[2]['reason'], 'binding_review')
        queue.review_platform_task(third['id'], original_source='原渠道', new_order_id='three')
        queue._run_push(EMAIL)
        self.assertEqual([c.kwargs['json']['phone_order_id'] for c in self.post.call_args_list], ['one','two','three'])
        self.assertTrue(all(t['state'] == 'done' for t in self.tasks()))

    def test_retry_and_later_plan_change(self):
        self.post.side_effect = [requests.Timeout(), response(503), response(), response()]
        service.enqueue_platform_push(EMAIL)
        queue._run_push(EMAIL)
        self.assertEqual(self.tasks()[0]['retries'], 1)
        self.sql("UPDATE accounts SET payload=json_set(payload,'$.plan_type','Free')")
        service.enqueue_platform_push(EMAIL)
        for _ in range(2):
            self.sql('UPDATE platform_push_tasks SET due=0')
            queue._run_push(EMAIL)
        bodies = [c.kwargs['json'] for c in self.post.call_args_list]
        self.assertEqual(bodies[:3], [bodies[0]]*3)
        self.assertEqual([b['plan'] for b in bodies], ['Plus','Plus','Plus','Free'])
        self.assertEqual(bodies[3]['source_version'], 2)
        self.assertNotIn('dummy', json.dumps(bodies))
        self.assertNotIn('dummy', str(self.sql('SELECT * FROM platform_push_logs')))

    def test_conflict_review_and_archive(self):
        self.post.side_effect = [response(409, detail='账号不存在，dummy'), response(status='skipped',reason='archived')]
        service.enqueue_platform_push(EMAIL)
        result = queue._run_push(EMAIL)
        self.assertNotIn('dummy', str(result))
        self.assertEqual(self.tasks()[0]['reason'], 'account_missing')
        # 独立的套餐变更应继续处理，相同内容的 409 请求仍受去重保护。
        self.sql("UPDATE accounts SET payload=json_set(payload,'$.plan_type','Free')")
        service.enqueue_platform_push(EMAIL)
        queue._run_push(EMAIL)
        self.assertEqual(self.post.call_count, 2)
        self.assertEqual([c.kwargs['json']['plan'] for c in self.post.call_args_list], ['Plus', 'Free'])
        self.assertEqual([t['state'] for t in self.tasks()], ['review', 'archived'])
        self.assertNotIn('dummy', json.dumps(self.post.call_args.kwargs['json']))
        queue.review_platform_task(self.tasks()[0]['id'])
        queue._run_push(EMAIL)
        self.assertTrue(all(t['state'] == 'archived' for t in self.tasks()))
        self.assertTrue(all(c.kwargs['json']['duplicate_action'] == 'merge' for c in self.post.call_args_list))
        self.assertNotIn('dummy', str(self.sql('SELECT * FROM platform_push_logs')))

    def test_claim_expiry_and_changed_order(self):
        self.order('one')
        task = queue._claim(EMAIL)
        self.assertIsNone(queue._claim(EMAIL))
        self.post.side_effect = requests.Timeout()
        service.push_account_by_email(EMAIL, automatic=True, task=task)
        self.sql("UPDATE phone_verifications SET cost_text='0.999'")
        self.sql('UPDATE platform_push_tasks SET due=0')
        queue._run_push(EMAIL)
        self.assertEqual(self.post.call_count, 1)
        self.assertEqual(self.tasks()[0]['reason'], 'retry_data_changed')
        self.assertFalse(queue._finish(task, {'ok': True, 'status':'updated'}))

    def test_unbind_uses_explicit_source(self):
        with self.assertRaises(ValueError):
            service.push_account_metadata(EMAIL, duplicate_action='update', phone_bound=False)
        service.push_account_metadata(EMAIL, duplicate_action='update', registration_source='原渠道', phone_bound=False)
        body = self.post.call_args.kwargs['json']
        self.assertFalse(body['phone_bound'])
        self.assertNotIn('phone_cost', body)
        self.assertNotIn('plan', body)

    def test_cache_isolation(self):
        with patch.object(phones, '_ACQUIRED_META', {}):
            phones.set_activation_meta('same', provider='Channel', cost='0.100')
            phones.set_activation_meta('same', provider='other', cost='0.200')
            phones.clear_activation_meta('same', provider='OTHER')
            self.assertEqual(phones.get_activation_meta('same', provider='channel')['cost'], '0.100')
            self.assertFalse(phones.get_activation_meta('same', provider='other'))

    def test_arrival_while_waiting_is_not_lost(self):
        service.enqueue_platform_push(EMAIL)
        task = queue._claim(EMAIL)
        service.enqueue_platform_push(EMAIL)
        self.assertTrue(queue._finish(task, {'status': 'skipped', 'reason': 'twofa_not_ready'}))
        queue._run_push(EMAIL)
        self.assertTrue(all(t['state'] == 'done' for t in self.tasks()))
        self.assertEqual(self.post.call_count, 1)

    def test_waiting_head_does_not_block_plan_and_order_after_restart(self):
        # 旧库中同一邮箱已有一条等待资料的通知、另一条套餐通知和一笔手机订单。
        service.enqueue_platform_push(EMAIL)
        first = queue._claim(EMAIL)
        service.enqueue_platform_push(EMAIL)
        self.order('pending-order')
        self.sql("UPDATE platform_push_tasks SET state='waiting', reason='twofa_not_ready', "
                 "lease=NULL, notified=0, due=0 WHERE id=?", first['id'])
        with patch.object(queue, '_TIMER', object()), patch.object(queue, '_submit') as submit:
            start_pending_pushes()
            submit.assert_called_once_with(EMAIL)
            with patch.object(service, 'push_account_by_email', side_effect=AssertionError):
                queue._run_push(EMAIL)
            start_pending_pushes(recover_history=False)
            submit.assert_called_once_with(EMAIL)
        self.assertEqual([t['state'] for t in self.tasks()], ['waiting', 'done', 'done'])
        self.assertIsNone(queue._claim(EMAIL))
        plan, order = [call.kwargs['json'] for call in self.post.call_args_list]
        self.assertEqual((plan['plan'], order['phone_order_id']), ('Plus', 'pending-order'))
        for body in (plan, order):
            self.assertEqual(body['duplicate_action'], 'merge')
            self.assertFalse({'password', 'secret', 'email_url', 'new_binding'} & body.keys())
        service.enqueue_platform_push(EMAIL)
        self.assertEqual(queue._claim(EMAIL)['id'], first['id'])

    def test_worker_continues_after_waiting_and_keeps_order_retry(self):
        service.enqueue_platform_push(EMAIL)
        self.order('next')
        self.post.side_effect = [requests.Timeout(), response()]
        waiting = {'status': 'skipped', 'reason': 'twofa_not_ready'}
        with patch.object(service, 'push_account_by_email', return_value=waiting) as normal:
            queue._run_push(EMAIL)
            normal.assert_called_once()
            first, order = self.tasks()
            self.assertEqual((first['state'], order['retries'], order['business_only']), ('waiting', 1, 1))
            service.enqueue_platform_push(EMAIL)
            self.assertIsNone(queue._claim(EMAIL))
            self.sql('UPDATE platform_push_tasks SET due=0 WHERE id=?', order['id'])
            retry = queue._claim(EMAIL)
            self.assertEqual(retry['id'], order['id'])
            self.assertIsNone(queue._claim(EMAIL))
            self.assertTrue(queue._finish(retry, service.push_business_task(retry)))
        bodies = [call.kwargs['json'] for call in self.post.call_args_list]
        self.assertEqual(bodies[0], bodies[1])
        self.assertFalse({'password', 'secret', 'email_url', 'new_binding'} & bodies[0].keys())

    def test_order_waits_for_missing_local_account_and_wakes_on_notification(self):
        email = 'later@example.test'
        service.enqueue_platform_push(email)
        phones.insert_phone_verification(email=email, phone='+12025550101', activation_id='late',
                                         provider='SMSBower', cost='0.125')
        waiting = {'status': 'skipped', 'reason': 'account_not_ready'}
        with patch.object(service, 'push_account_by_email', return_value=waiting):
            queue._run_push(email)
            self.assertEqual([(t['state'], t['reason']) for t in self.tasks()],
                             [('waiting', 'account_not_ready')] * 2)
            self.post.assert_not_called()
            self.sql('INSERT INTO accounts(email,payload) VALUES(?,?)', email, '{}')
            service.enqueue_platform_push(email)
            queue._run_push(email)
        self.assertEqual(self.tasks()[1]['state'], 'done')
        self.assertEqual(self.post.call_count, 1)
        self.assertEqual(self.post.call_args.kwargs['json']['phone_order_id'], 'late')

    def test_old_cost_column_and_retry_ceiling(self):
        self.sql('ALTER TABLE phone_verifications DROP COLUMN cost_text')
        self.sql('INSERT INTO phone_verifications(email,cost) VALUES(?,0.036)', EMAIL)
        db._SQLITE_READY = False
        db.ensure_sqlite()
        self.assertEqual(service._get_push_metadata(EMAIL)['phone_cost'], 0.036)
        self.post.return_value = response(503, detail='临时不可用')
        service.enqueue_platform_push(EMAIL)
        for _ in range(5):
            self.sql('UPDATE platform_push_tasks SET due=0')
            queue._run_push(EMAIL)
        self.assertEqual(self.post.call_count, 4)
        self.assertEqual(self.tasks()[0]['state'], 'review')
        self.assertEqual(len({c.kwargs['json']['request_id'] for c in self.post.call_args_list}), 1)

    def test_restart_scope_and_queue_capacity(self):
        self.order('first')
        with patch.object(queue, '_TIMER', object()), patch.object(queue, '_submit') as submit:
            with patch.object(service.cfg, 'GPT_ASSET_PUSH_SOURCE', 'different'):
                start_pending_pushes()
                submit.assert_not_called()
            start_pending_pushes()
            submit.assert_called_once_with(EMAIL)
        with patch.object(queue, '_PENDING', set(range(200))):
            self.assertEqual(queue._submit(EMAIL)['reason'], 'deferred')
        self.assertEqual(self.tasks()[0]['state'], 'pending')
        self.post.return_value = response(503, detail='账号推送未启用')
        queue._run_push(EMAIL)
        self.assertEqual(self.tasks()[0]['reason'], 'not_enabled')
        self.assertEqual(self.tasks()[0]['state'], 'review')

    def test_reconciled_order_remains_distinct_from_remote_success(self):
        self.order('one')
        self.order('two', None)
        service.enqueue_platform_push(EMAIL)
        queue._run_push(EMAIL)
        task_id = self.tasks()[1]['id']
        queue.review_platform_task(task_id, original_source='原渠道', new_order_id='two')
        queue._run_push(EMAIL)
        self.assertEqual(self.tasks()[1]['reason'], 'binding_cost_unknown')
        queue.review_platform_task(task_id, reconciled=True)
        queue._run_push(EMAIL)
        self.assertEqual([t['state'] for t in self.tasks()], ['done','reconciled','done'])
        self.assertEqual(self.sql('SELECT * FROM platform_push_logs WHERE task_id=?', task_id), [])
        self.assertNotIn('phone_bound', self.post.call_args.kwargs['json'])

    def test_review_does_not_block_poll_claim_or_plan(self):
        self.order('failed')
        self.order('next')
        service.enqueue_platform_push(EMAIL)
        first = queue._claim(EMAIL)
        self.assertTrue(queue._finish(first, {'status': 'failed', 'reason': 'conflict'}))
        with patch.object(queue, '_TIMER', object()), patch.object(queue, '_submit') as submit:
            start_pending_pushes()
            submit.assert_called_once_with(EMAIL)
        with patch.object(service, '_get_push_metadata', side_effect=AssertionError):
            queue._run_push(EMAIL)
        self.assertEqual([t['state'] for t in self.tasks()], ['review', 'done', 'done'])
        order, plan = [call.kwargs['json'] for call in self.post.call_args_list]
        self.assertEqual((order['phone_order_id'], plan['plan']), ('next', 'Plus'))
        self.assertNotIn('phone_bound', plan)
        self.assertNotIn('plan', order)
        for payload in (order, plan):
            self.assertFalse({'password', 'secret', 'email_url', 'new_binding'} & payload.keys())

    def test_review_cannot_preempt_running_lease_or_retry(self):
        self.order('failed')
        self.order('slow')
        first = queue._claim(EMAIL)
        queue._finish(first, {'status': 'failed', 'reason': 'conflict'})
        second = queue._claim(EMAIL)
        queue.review_platform_task(first['id'])
        self.assertIsNone(queue._claim(EMAIL))
        queue._finish(second, {'status': 'failed', 'reason': 'timeout', 'retryable': True})
        self.assertIsNone(queue._claim(EMAIL))
        with patch.object(queue, '_TIMER', object()), patch.object(queue, '_submit') as submit:
            start_pending_pushes()
            submit.assert_not_called()
        self.sql('UPDATE platform_push_tasks SET due=0')
        self.assertEqual(queue._claim(EMAIL)['id'], second['id'])

    def legacy_order(self, key, cost=0.036, provider='SMSBower', email=EMAIL):
        self.sql("""INSERT INTO phone_verifications(email,phone,provider,activation_id,cost,created_at)
                    VALUES(?, '+12025550100', ?, ?, ?, '2025-01-01T12:34:56')""", email, provider, key, cost)

    def test_startup_backfills_legacy_cost_once_without_credentials(self):
        self.sql('ALTER TABLE phone_verifications DROP COLUMN cost_text')
        self.legacy_order('old', email=EMAIL.upper())
        db._SQLITE_READY = False
        with patch.object(queue, '_TIMER', object()), patch.object(queue, '_submit') as submit:
            start_pending_pushes()
            submit.assert_called_once_with(EMAIL)
        self.assertEqual(queue.backfill_history(), 0)
        with patch.object(service, '_get_push_metadata', side_effect=AssertionError):
            queue._run_push(EMAIL)
        body = self.post.call_args.kwargs['json']
        self.assertEqual((body['phone_order_id'], body['phone_cost'], body['phone_currency']), ('old', '0.036', 'USD'))
        self.assertEqual(body['phone_bound_at'], service._event_time('2025-01-01T12:34:56'))
        self.assertEqual(body['duplicate_action'], 'merge')
        self.assertFalse({'password', 'secret', 'email_url', 'new_binding', 'plan'} & body.keys())
        self.assertEqual(self.tasks()[0]['state'], 'done')
        self.assertEqual(queue.backfill_history(), 0)
        with patch.object(service.cfg, 'GPT_ASSET_PUSH_SOURCE', 'another'):
            self.assertEqual(queue.backfill_history(), 0)
        self.assertEqual(len(self.tasks()), 1)

    def test_history_keeps_older_order_for_review_and_retries_latest_exactly(self):
        self.legacy_order('old')
        self.legacy_order('current', 0)
        self.sql("UPDATE phone_verifications SET created_at='2025-01-02T09:00:00' WHERE activation_id='current'")
        self.assertEqual(queue.backfill_history(), 2)
        self.post.side_effect = [requests.Timeout(), response()]
        queue._run_push(EMAIL)
        old, current = self.tasks()
        self.assertEqual((old['reason'], current['state']), ('historical_order', 'pending'))
        with self.assertRaises(ValueError):
            queue.review_platform_task(old['id'], original_source='原渠道', new_order_id='old')
        self.sql('UPDATE platform_push_tasks SET due=0')
        queue._run_push(EMAIL)
        first, second = [c.kwargs['json'] for c in self.post.call_args_list]
        self.assertEqual(first, second)
        self.assertEqual((second['phone_order_id'], second['phone_cost']), ('current', '0.000'))
        self.assertEqual([t['state'] for t in self.tasks()], ['review', 'done'])

    def test_old_queue_upgrade_and_pre_queue_receipt(self):
        self.order('live')
        self.sql("UPDATE platform_push_tasks SET state='review',reason='conflict'")
        self.sql('ALTER TABLE platform_push_tasks DROP COLUMN kind')
        self.legacy_order('prior')
        self.sql("UPDATE phone_verifications SET created_at='2024-12-23T11:00:00' WHERE activation_id='live'")
        service.push_account_metadata(EMAIL, phone_channel='smsbower', phone_order_id='prior',
                                      phone_cost='0.036', phone_currency='USD')
        self.post.reset_mock()
        self.assertEqual(queue.backfill_history(), 1)
        queue._run_push(EMAIL)
        self.assertEqual([t['reason'] for t in self.tasks()], ['conflict', 'prior_order'])
        self.post.assert_not_called()

    def test_duplicate_unknown_and_archived_history_never_auto_post(self):
        self.legacy_order('same')
        self.legacy_order('same', provider='smsbower')
        self.legacy_order('no-cost', None)
        self.legacy_order('missing', email='absent@example.test')
        self.assertEqual(queue.backfill_history(), 4)
        queue._run_push(EMAIL)
        queue._run_push('absent@example.test')
        self.assertEqual([t['reason'] for t in self.tasks()],
                         ['duplicate_order', 'duplicate_order', 'binding_cost_unknown', 'account_not_found'])
        self.sql('UPDATE accounts SET archived=1')
        self.legacy_order('archive')
        self.assertEqual(queue.backfill_history(), 1)
        queue._run_push(EMAIL)
        self.assertEqual(self.tasks()[-1]['reason'], 'local_archived')
        self.post.assert_not_called()

    def review_client(self):
        from flask import Flask
        from webui.auth import init_auth, register_auth_routes
        from webui.platform_reviews import register_platform_review_routes
        app = Flask('webui')
        init_auth(app, auth_code='local-test')
        register_auth_routes(app)
        register_platform_review_routes(app)
        return app.test_client()

    def test_batch_review_row_actions(self):
        client = self.review_client()
        client.environ_base['HTTP_X_AUTH_CODE'] = 'local-test'
        url = '/api/platform-reviews'
        filters = {'emails': EMAIL + '\nother@example.test', 'history': '1'}
        self.legacy_order('old')
        queue.backfill_history()
        self.sql("UPDATE platform_push_tasks SET state='done'")
        task_id = self.tasks()[0]['id']
        self.sql('ALTER TABLE platform_push_tasks DROP COLUMN business_only')
        page = client.post('/platform-reviews', data=filters)
        self.assertIn('<th>操作</th>', page.text)
        self.assertIn(f'data-action="resend_business" data-id="{task_id}" data-count="0"', page.text)
        self.assertIn('data-action="resend"', client.get('/platform-reviews').text)
        self.assertNotIn('只读', page.text)
        self.assertFalse(self.post.called)

        data = {'action': 'resend_business', 'id': task_id, 'resend_count': 0}
        self.assertEqual(client.post(url, json=data).status_code, 202)
        self.assertEqual(client.post(url, json=data).status_code, 409)
        self.assertNotIn('data-action="resend_business"', client.post('/platform-reviews', data=filters).text)
        self.post.side_effect = [requests.Timeout(), response()]
        queue._run_push(EMAIL)
        self.sql('UPDATE platform_push_tasks SET due=0')
        queue._run_push(EMAIL)
        first, retry = [call.kwargs['json'] for call in self.post.call_args_list]
        self.assertEqual(first, retry)
        self.assertEqual(first['phone_order_id'], 'old')
        self.assertEqual(first['duplicate_action'], 'merge')
        self.assertFalse({'password', 'secret', 'email_url', 'new_binding'} & first.keys())
        self.assertIn('data-count="1"', client.post('/platform-reviews', data=filters).text)

    def test_batch_review_plan_retry_and_reconcile(self):
        client = self.review_client()
        client.environ_base['HTTP_X_AUTH_CODE'] = 'local-test'
        url = '/api/platform-reviews'
        service.enqueue_platform_push(EMAIL)
        self.sql("UPDATE platform_push_tasks SET state='review',reason='unavailable'")
        task_id = self.tasks()[0]['id']
        page = client.post('/platform-reviews', data={'emails': EMAIL, 'state': 'review'})
        self.assertIn('data-action="retry_business"', page.text)
        self.assertIn('data-action="reconcile"', page.text)
        self.assertEqual(client.post(url, json={'action': 'retry_business', 'id': task_id}).status_code, 200)
        self.post.return_value = response(409, detail='已有其他绑定订单')
        queue._run_push(EMAIL)
        body = self.post.call_args.kwargs['json']
        self.assertEqual(body['plan'], 'Plus')
        self.assertFalse({'password', 'secret', 'email_url', 'new_binding'} & body.keys())
        self.assertEqual(client.post(url, json={'action': 'reconcile', 'id': task_id}).status_code, 200)
        self.assertEqual(self.tasks()[0]['state'], 'reconciled')
        self.assertEqual(self.post.call_count, 1)

    def test_resend_completed_history_from_console(self):
        client = self.review_client()
        url = '/api/platform-reviews'
        listing = '/platform-reviews?state=all&history=1'
        self.legacy_order('old')
        queue.backfill_history()
        task_id = self.tasks()[0]['id']
        data = {'action': 'resend', 'id': task_id, 'resend_count': 0}
        self.assertEqual(client.post(url, json=data).status_code, 401)
        client.environ_base['HTTP_X_AUTH_CODE'] = 'local-test'
        self.assertEqual(client.post(url, json=data).status_code, 409)
        queue._run_push(EMAIL)
        first = self.post.call_args.kwargs['json']
        # 模拟升级前的任务和日志。
        self.sql('ALTER TABLE platform_push_tasks DROP COLUMN resend_count')
        self.sql('ALTER TABLE platform_push_logs DROP COLUMN resend_count')
        page = client.get(listing)
        self.assertIn(EMAIL, page.text)
        self.assertIn('data-action="resend"', page.text)
        self.assertIn('data-count="0"', page.text)
        with patch.object(service.cfg, 'GPT_ASSET_PUSH_ENABLED', False):
            self.assertNotIn('data-action="resend"', client.get(listing).text)
            self.assertEqual(client.post(url, json=data).status_code, 409)
        with patch.object(service.cfg, 'GPT_ASSET_PUSH_SOURCE', 'another'):
            self.assertEqual(client.post(url, json=data).status_code, 409)
        self.assertEqual(client.post(url, json={**data, 'resend_count': False}).status_code, 400)
        self.assertEqual(client.post(url, json=data).status_code, 202)
        queue.start_pending_pushes.assert_called_once_with(EMAIL)
        self.assertEqual(client.post(url, json=data).status_code, 409)
        self.assertNotIn('data-action="resend"', client.get(listing).text)
        self.assertEqual(self.post.call_count, 1)
        self.assertEqual(self.tasks()[0]['state'], 'pending')
        self.assertEqual(queue.backfill_history(), 0)
        self.post.side_effect = [requests.Timeout(), response(status='skipped', reason='unchanged')]
        with patch.object(service, '_get_push_metadata', side_effect=AssertionError):
            queue._run_push(EMAIL)
            self.sql('UPDATE platform_push_tasks SET due=0')
            queue._run_push(EMAIL)
        second, retry = [call.kwargs['json'] for call in self.post.call_args_list[1:]]
        self.assertNotEqual(first['request_id'], second['request_id'])
        self.assertGreater(second['source_version'], first['source_version'])
        self.assertEqual(second, retry)
        self.assertEqual(second['phone_order_id'], 'old')
        self.assertEqual(second['duplicate_action'], 'merge')
        self.assertFalse({'password', 'secret', 'email_url', 'new_binding'} & second.keys())
        self.assertEqual([(t['state'], t['kind']) for t in self.tasks()], [('done', 'history')])
        self.assertEqual(client.post(url, json=data).status_code, 409)
        self.assertIn('data-count="1"', client.get(listing).text)
        logs = self.sql('SELECT resend_count FROM platform_push_logs WHERE task_id=? ORDER BY id', task_id)
        self.assertEqual([r['resend_count'] for r in logs], [0, 1, 1])

    def test_resend_plan_recovers_without_duplicate_after_worker_exit(self):
        service.enqueue_platform_push(EMAIL)
        self.sql("UPDATE platform_push_tasks SET state='done',reason='updated'")
        task_id = self.tasks()[0]['id']
        queue.resend_platform_task(task_id, 0)
        task = queue._claim(EMAIL)
        self.assertEqual(task['kind'], 'business')
        self.assertTrue(service.push_business_task(task)['ok'])
        # 请求已成功，但工作线程在写队列完成状态之前退出。
        self.sql('UPDATE platform_push_tasks SET due=0')
        queue._run_push(EMAIL)
        self.assertEqual(self.post.call_count, 1)
        self.assertEqual(self.tasks()[0]['state'], 'done')
        self.sql("UPDATE accounts SET payload=json_set(payload,'$.plan_type','Free')")
        queue.resend_platform_task(task_id, 1)
        queue._run_push(EMAIL)
        bodies = [call.kwargs['json'] for call in self.post.call_args_list]
        self.assertEqual([b['plan'] for b in bodies], ['Plus', 'Free'])
        self.assertTrue(all(not {'password', 'secret', 'email_url', 'phone_bound'} & b.keys() for b in bodies))

    def test_review_console_auth_scan_retry_and_reconcile(self):
        client = self.review_client()
        url = '/api/platform-reviews'
        self.legacy_order('old')
        self.assertEqual(client.post(url, json={'action': 'scan'}).status_code, 401)
        client.environ_base['HTTP_X_AUTH_CODE'] = 'local-test'
        self.assertEqual(client.post(url, data={'action': 'scan'}).status_code, 400)
        self.assertEqual(client.post(url, json={'action': 'scan'}).json['added'], 1)
        self.post.return_value = response(409, detail='已有其他绑定订单')
        queue._run_push(EMAIL)
        page = client.get('/platform-reviews?history=1&q=old')
        self.assertEqual(page.status_code, 200)
        self.assertIn('平台已有其他绑定订单', page.text)
        self.assertNotIn('dummy', page.text)
        task_id = self.tasks()[0]['id']
        retry = {'id': task_id, 'action': 'retry'}
        self.assertTrue(client.post(url, json=retry).json['ok'])
        self.assertEqual(client.post(url, json=retry).status_code, 409)
        queue._run_push(EMAIL)
        self.assertEqual(self.post.call_count, 2)
        self.assertTrue(all(c.kwargs['json']['duplicate_action'] == 'merge' for c in self.post.call_args_list))
        self.assertTrue(client.post(url, json={'id': task_id, 'action': 'reconcile'}).json['ok'])
        self.assertEqual(self.tasks()[0]['state'], 'reconciled')
        self.assertEqual(queue.backfill_history(), 0)
        self.assertEqual(len(self.sql("SELECT * FROM platform_push_logs WHERE status='failed'")), 2)
