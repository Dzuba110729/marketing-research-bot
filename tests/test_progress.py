"""Offline status/Telegram protocol fixtures; never sends or buys research."""
import copy
import io
import json
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import bot
import http_api
import progress
from durable import Store, atomic, connect, digest
from test_durable import job


class Telegram:
    def __init__(self):
        self.calls = []
        self.fail = None
        self.serial = 100
        self.received = threading.Event()

    def call(self, method, payload):
        self.calls.append((method, copy.deepcopy(payload)))
        self.received.set()
        if self.fail:
            raise self.fail
        if method == 'sendMessage':
            self.serial += 1
        return {'message_id': payload.get('message_id', self.serial),
                'chat': {'id': payload['chat_id'], 'type': 'private'}}

    def send(self, chat, text):
        return self.call('sendMessage', {'chat_id': chat, 'text': text})


def state(done=0, pending=3, generation=0):
    actions = {f'a{i}': {'task_id': f'p{i % 3}', 'tool': 'extract'} for i in range(done+pending)}
    return {'generation': generation, 'status': 'collecting', 'round': 1,
            'limits': {'rounds': 12, 'actions': 144},
            'completed': {k: a for k, a in list(actions.items())[:done]},
            'pending': {'actions': actions},
            'snapshot': {'bundle': {'research_plan': {'tasks': [{'id': f'p{i}'} for i in range(3)]}}}}


class ProgressTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'jobs.db'
        self.db = connect(self.path)
        self.store = Store(self.db)
        job(self.db)
        self.telegram = Telegram()
        self.no_network = patch('http_api.OPENER.open', side_effect=AssertionError('Offline only'))
        self.no_network.start()
        self.now = time.time()

    def tearDown(self):
        self.db.close()
        self.no_network.stop()
        self.temp.cleanup()

    def saved(self, value=None):
        self.store.save_checkpoint('a', 'adaptive.state.v2', value or state())

    def snap(self, now=None):
        return progress.snapshot(self.store, 'a', self.now if now is None else now)

    def refresh(self, after=0):
        return progress.refresh(self.store, self.telegram, 42, 'a', self.now+after)

    def running(self, phase='collect'):
        with self.db:
            self.db.execute("UPDATE jobs SET phase=?,status='research' WHERE id='a'", (phase,))
        self.store.start_task('a', phase)

    def test_first_job_no_sla_and_elapsed_time_does_not_create_percent(self):
        self.running()
        self.saved(state(1, 3))
        first = self.snap()
        later = self.snap(self.now+3600)
        self.assertEqual(first['percent'], later['percent'])
        self.assertIsNone(later['eta_seconds'])
        self.assertIn('Недостаточно измерений', first['eta'])
        self.assertIn('Примерно', first['text'])
        self.assertEqual(first['remaining'], 100-first['percent'])

    def test_real_action_receipts_advance_selected_work_not_inflight_intents(self):
        self.saved(state(0, 6))
        initial = self.snap()['percent']
        self.saved(state(2, 4))
        self.assertGreater(self.snap()['percent'], initial)
        self.assertEqual(self.snap()['actions_pending'], 4)

    def test_more_selected_work_revises_plan_and_can_reduce_estimate(self):
        self.saved(state(3, 0))
        self.refresh()
        old = self.snap()
        self.saved(state(3, 12))
        new = self.snap()
        self.assertLess(new['percent'], old['percent'])
        self.assertTrue(new['plan_changed'])
        self.assertGreater(new['plan_revision'], old['plan_revision'])
        self.assertIn('План изменился', new['text'])

    def test_visual_intent_is_visible_but_only_receipts_advance(self):
        s = state()
        s['status'] = 'complete'
        self.saved(s)
        visual = {'planned_sources': ['s1', 's2'], 'intents': ['s1'], 'items': [], 'complete': False}
        self.store.save_checkpoint('a', 'visual.collection.v1:0', visual)
        old = self.snap()
        self.assertEqual(old['visual_inflight'], 1)
        self.assertIn('Скриншоты', old['stage'])
        self.assertEqual(self.snap(self.now+90)['percent'], old['percent'])
        visual['items'] = [{'source': 's1', 'status': 'gap', 'reason': 'blocked'}]
        self.store.save_checkpoint('a', 'visual.collection.v1:0', visual)
        self.assertGreater(self.snap()['percent'], old['percent'])
        self.assertEqual(self.snap()['visual_inflight'], 0)

    def test_paused_owner_or_reconciliation_freezes_work_and_excludes_waiting_eta(self):
        self.saved(state(2, 2))
        with self.db:
            self.db.execute("UPDATE jobs SET status='paused',error='SECRET https://key' WHERE id='a'")
        self.refresh()
        first = self.snap()
        future = self.snap(self.now+86400)
        self.assertEqual(first['percent'], future['percent'])
        self.assertEqual(first['text'], future['text'])
        self.assertIn('сверка', future['text'])
        self.assertIn('ожидание', future['eta'])
        self.assertNotIn('SECRET', future['text'])
        self.assertFalse(self.refresh(86400))
        self.assertEqual(len(self.telegram.calls), 1)
        with self.db:
            self.db.execute("INSERT INTO decisions(id,job_id,owner,revision,scope,options,expires,state,created) VALUES('d','a',42,1,'{}','[]',?,'pending',?)", (self.now+1, self.now))
        self.assertIn('решение владельца', self.snap()['text'])

    def test_continue_generation_invalidates_old_work_and_plan_is_explicit(self):
        s = state(2, 0)
        s['status'] = 'complete'
        self.saved(s)
        self.refresh()
        with self.db:
            self.db.execute("UPDATE jobs SET status='research' WHERE id='a'")
        self.saved(state(2, 6, generation=1))
        self.assertTrue(self.snap()['plan_changed'])
        self.assertEqual(self.snap()['generation'], 1)
        self.assertLess(self.snap()['percent'], 60)

    def test_model_inflight_visible_without_growing_percent(self):
        self.running()
        self.saved()
        with self.db:
            self.db.execute("INSERT INTO approvals VALUES('fixture','{}','offline',?)", (self.now,))
            self.db.execute("INSERT INTO paid_calls(key,job_id,approval_id,provider,operation,request_json,state,reserve_micro,updated) VALUES('c','a','fixture','Codex','fixture','{}','inflight',1,?)", (self.now,))
        snap = self.snap()
        self.assertIn('модель', snap['stage'])
        self.assertEqual(snap['inflight'], 1)
        self.assertEqual(self.snap(self.now+300)['percent'], snap['percent'])
        with self.db:
            self.db.execute("UPDATE paid_calls SET state='unknown'")
        self.assertEqual(self.snap()['status'], 'paused')

    def test_measured_action_eta_is_partial_never_claims_total_from_ceiling(self):
        self.running()
        self.saved(state(2, 3))
        with atomic(self.db):
            for i in range(2):
                for kind, stamp in [('action_started', self.now-100), ('action_completed', self.now-60)]:
                    self.db.execute('INSERT INTO events(job_id,kind,reference,value,created) VALUES(?,?,?,?,?)',
                                    ('a', kind, str(i), '{"generation":0}', stamp))
        self.assertIn('Текущий выбранный пакет', self.snap()['eta'])
        self.assertIn('общий ETA неизвестен', self.snap()['eta'])
        self.assertIsNone(self.snap()['eta_seconds'])
        self.assertEqual(progress._range([.5, 2]), 'до 1 мин')

    def test_clean_similar_phase_history_produces_broad_total_eta(self):
        self.saved()
        self.running()
        for name in ('b', 'c'):
            job(self.db, name=name, status='done', phase='send')
            self.store.save_checkpoint(name, 'adaptive.state.v2', state())
            with atomic(self.db):
                for p in ('collect', 'analyze', 'render', 'publish', 'send'):
                    self.db.execute('INSERT INTO events(job_id,kind,reference,value,created) VALUES(?,?,?,?,?)',
                                    (name, 'task_started', p, '{}', self.now-100))
                    self.db.execute('INSERT INTO events(job_id,kind,reference,value,created) VALUES(?,?,?,?,?)',
                                    (name, 'task_completed', p, '{}', self.now-40))
        self.assertIsNotNone(self.snap()['eta_seconds'])
        self.assertIn('похожим фазам', self.snap()['eta'])
        with atomic(self.db):
            self.store.event('b', 'task_failed', 'collect', {})
        self.assertIsNone(self.snap()['eta_seconds'])

    def test_retry_state_reports_delay_without_completion_or_secret(self):
        self.running()
        self.saved()
        self.store.fail_task('a', 'collect', 'credential=SECRET', retry=True, retry_after=125)
        snap = self.snap()
        self.assertTrue(snap['retry'])
        self.assertIn('Повтор не раньше', snap['eta'])
        self.assertNotIn('SECRET', snap['text'])

    def complete_rich(self):
        collect, analyze = {'fixture': 'evidence'}, {'fixture': 'analysis'}
        payload = {'schema': 'rich.report.v1', 'sha256': 'fixture-sha',
                   'evidence_digest': digest(collect), 'analysis_digest': digest(analyze)}
        with self.db:
            self.db.execute("UPDATE jobs SET status='done',phase='send',document=?,doc_id='doc',url='https://docs.google.com/document/d/doc/edit' WHERE id='a'", (json.dumps(payload),))
            self.db.execute("UPDATE tasks SET state='done' WHERE job_id='a'")
        for key, value in [('render', payload), ('collect', collect), ('analyze', analyze),
                           ('publication.verified.v1', {'doc_id': 'doc', 'sha256': 'fixture-sha'}),
                           ('publication.sharing.v1', {'doc_id': 'doc', 'sha256': 'fixture-sha', 'anyone': 'reader', 'allowFileDiscovery': False}),
                           ('send', {'receipt': {'message_id': 99}})]:
            self.store.save_checkpoint('a', key, value)
        row = self.db.execute('SELECT * FROM jobs').fetchone()
        self.store.save_checkpoint('a', 'telegram.final.v1', {'signature': digest([row['url'], row['document']]),
                                                           'receipt': {'message_id': 99}})

    def test_100_only_verified_shared_current_rich_generation_and_final_receipt(self):
        self.complete_rich()
        self.assertEqual(self.snap()['percent'], 100)
        self.assertTrue(self.snap()['verified_delivery'])
        for key in ('publication.verified.v1', 'publication.sharing.v1', 'send', 'telegram.final.v1'):
            old = self.store.checkpoint('a', key)
            self.store.save_checkpoint('a', key, {})
            self.assertLess(self.snap()['percent'], 100)
            self.store.save_checkpoint('a', key, old)
        self.store.save_checkpoint('a', 'collect', {'generation': 'changed'})
        self.assertLess(self.snap()['percent'], 100)

    def test_legacy_created_file_and_unshared_link_never_100(self):
        self.complete_rich()
        with self.db:
            self.db.execute("UPDATE jobs SET document='[\"title\",\"contents\",[]]' WHERE id='a'")
        self.assertLess(self.snap()['percent'], 100)
        self.assertIn('100% недоступны', self.snap()['text'])

    def test_one_message_is_edited_and_intent_receipt_revision_are_persisted(self):
        self.assertTrue(self.refresh())
        first = self.store.checkpoint('a', progress.KEY)
        self.assertEqual(first['intent']['method'], 'sendMessage')
        self.saved(state(2, 1))
        self.assertTrue(self.refresh(16))
        latest = self.store.checkpoint('a', progress.KEY)
        self.assertEqual(first['message_id'], latest['message_id'])
        self.assertEqual(latest['revision'], 2)
        self.assertEqual(latest['receipt']['revision'], 2)
        self.assertEqual([m for m, _ in self.telegram.calls], ['sendMessage', 'editMessageText'])
        self.assertFalse(self.refresh(80))

    def test_min_interval_and_global_chat_throttle_survive_restart(self):
        self.refresh()
        self.saved(state(2, 2))
        self.assertFalse(self.refresh(10))
        job(self.db, name='b')
        self.assertFalse(progress.refresh(self.store, self.telegram, 42, 'b', self.now+10))
        self.db.close()
        self.db = connect(self.path)
        self.store = Store(self.db)
        self.assertFalse(self.refresh(12))
        self.assertTrue(self.refresh(16))
        self.assertEqual(self.telegram.calls[-1][0], 'editMessageText')

    def test_429_retry_after_is_durable_and_applies_to_other_progress_jobs(self):
        self.telegram.fail = http_api.APIError('Telegram', 429, retry_after=120)
        self.assertFalse(self.refresh())
        delivery = self.store.checkpoint('a', progress.KEY)
        self.assertEqual(delivery['next_attempt'], self.now+120)
        job(self.db, name='b')
        self.telegram.fail = None
        self.assertFalse(progress.refresh(self.store, self.telegram, 42, 'b', self.now+80))
        self.assertFalse(self.refresh(119))
        self.assertTrue(self.refresh(121))

    def test_deleted_status_gets_replacement_without_touching_owner_buttons(self):
        self.refresh()
        self.store.save_checkpoint('a', 'decision.delivery.v1:d', {'message_id': 999, 'chat': 42})
        self.saved()
        self.telegram.fail = http_api.APIError('Telegram', 400, reason='message_missing')
        self.refresh(16)
        delivery = self.store.checkpoint('a', progress.KEY)
        self.assertEqual(delivery['retired_ids'], [101])
        self.assertNotIn('message_id', delivery)
        self.telegram.fail = None
        self.refresh(32)
        self.assertEqual(self.telegram.calls[-1][0], 'sendMessage')
        self.assertEqual(self.store.checkpoint('a', 'decision.delivery.v1:d')['message_id'], 999)
        self.assertTrue(all(p.get('message_id') != 999 and 'reply_markup' not in p for _, p in self.telegram.calls))

    def test_not_modified_counts_as_edit_receipt(self):
        self.refresh()
        self.saved()
        self.telegram.fail = http_api.APIError('Telegram', 400, reason='not_modified')
        self.refresh(16)
        delivery = self.store.checkpoint('a', progress.KEY)
        self.assertEqual(delivery['failures'], 0)
        self.assertEqual(delivery['receipt']['revision'], 2)

    def test_restart_during_visual_intent_only_reports_and_never_replays_capture(self):
        self.saved()
        self.store.save_checkpoint('a', 'visual.collection.v1:0', {
            'planned_sources': ['s1'], 'intents': ['s1'], 'items': [], 'complete': False})
        self.refresh()
        self.db.close()
        self.db = connect(self.path)
        self.store = Store(self.db)
        with patch('visuals.capture') as capture, patch('bot.Research') as collect, patch('bot.analyze') as analyze:
            self.assertEqual(self.snap()['visual_inflight'], 1)
            self.refresh(16)
        capture.assert_not_called()
        collect.assert_not_called()
        analyze.assert_not_called()

    def test_foreign_edit_receipt_cannot_rebind_status_message(self):
        self.refresh()
        self.saved()
        self.telegram.call = lambda *_: {'message_id': 999}
        self.assertFalse(self.refresh(16))
        self.assertEqual(self.store.checkpoint('a', progress.KEY)['message_id'], 101)

    def test_transient_edit_retries_same_message_after_backoff(self):
        self.refresh()
        self.saved()
        self.telegram.fail = http_api.APIError('Telegram', 503)
        self.refresh(16)
        self.telegram.fail = None
        self.assertFalse(self.refresh(20))
        self.assertTrue(self.refresh(32))
        self.assertEqual(self.telegram.calls[-1][1]['message_id'], 101)

    def test_unknown_creates_are_bounded_and_never_reset_by_new_snapshots(self):
        self.telegram.fail = OSError('SECRET token')
        for index in range(9):
            self.saved(state(index, 3))
            self.refresh(index*400)
        self.assertEqual(len(self.telegram.calls), progress.MAX_CREATES)
        saved = self.store.checkpoint('a', progress.KEY)
        self.assertNotIn('SECRET', json.dumps(saved))

    def test_confirmed_replacements_do_not_exhaust_unknown_send_bound(self):
        self.refresh()
        for index in range(7):
            self.saved(state(index+1, 3))
            self.telegram.fail = http_api.APIError('Telegram', 400, reason='message_missing')
            self.refresh(16+index*100)
            self.telegram.fail = None
            self.assertTrue(self.refresh(32+index*100))
        saved = self.store.checkpoint('a', progress.KEY)
        self.assertEqual(saved['unconfirmed_creates'], 0)
        self.assertGreater(saved['creates'], progress.MAX_CREATES)

    def test_repeated_429_is_not_an_ambiguous_new_message(self):
        self.telegram.fail = http_api.APIError('Telegram', 429, retry_after=30)
        for index in range(7):
            self.refresh(index*400)
        self.assertEqual(self.store.checkpoint('a', progress.KEY)['unconfirmed_creates'], 0)
        self.telegram.fail = None
        self.assertTrue(self.refresh(3200))

    def test_forbidden_disables_automatic_attempts(self):
        self.telegram.fail = http_api.APIError('Telegram', 403)
        self.refresh()
        self.telegram.fail = None
        self.saved()
        self.assertFalse(self.refresh(1000))
        self.assertEqual(len(self.telegram.calls), 1)

    def test_crash_after_intent_keeps_lease_then_safe_edit_recovery(self):
        self.refresh()
        self.saved()
        original = self.store.event
        def fail(job_id, kind, *args):
            if kind == 'progress_receipt':
                raise RuntimeError('fixture receipt persistence crash')
            return original(job_id, kind, *args)
        with patch.object(self.store, 'event', side_effect=fail):
            with self.assertRaises(RuntimeError):
                self.refresh(16)
        self.assertFalse(self.refresh(25))
        self.refresh(62)
        edits = [p['message_id'] for m, p in self.telegram.calls if m == 'editMessageText']
        self.assertEqual(edits, [101, 101])

    def test_concurrent_reporters_claim_only_one_network_attempt_and_no_open_transaction(self):
        entered = threading.Event()
        release = threading.Event()
        errors = []
        def slow_call(method, payload):
            entered.set()
            self.assertTrue(release.wait(2))
            return {'message_id': 51}
        def one():
            db = connect(self.path)
            try:
                progress.refresh(Store(db), SimpleNamespace(call=slow_call), 42, 'a', self.now)
            except Exception as exc:
                errors.append(exc)
            finally:
                db.close()
        thread = threading.Thread(target=one)
        thread.start()
        try:
            self.assertTrue(entered.wait(2))
            # Writes succeed during network: no SQLite writer is held by the reporter.
            self.saved()
            self.assertFalse(self.refresh())
        finally:
            release.set()
            thread.join(3)
        self.assertFalse(errors)
        self.assertEqual(self.store.checkpoint('a', progress.KEY)['message_id'], 51)

    def test_status_same_factual_snapshot_and_private_owner_only(self):
        self.saved()
        item = {'message': {'chat': {'id': 42, 'type': 'private'}, 'from': {'id': 42}, 'text': '/status'}}
        with patch('progress.time.time', return_value=self.now):
            expected = self.snap()['text']
            bot.handle(self.db, self.telegram, 42, item)
        self.assertEqual(self.telegram.calls[0][1]['text'], expected)
        calls = len(self.telegram.calls)
        item['message']['from']['id'] = 99
        bot.handle(self.db, self.telegram, 42, item)
        self.assertEqual(len(self.telegram.calls), calls)
        self.assertFalse(progress.refresh(self.store, self.telegram, 99, 'a', self.now))

    def test_final_receipt_recovery_skips_send_and_never_researches(self):
        with self.db:
            self.db.execute("UPDATE jobs SET phase='send',status='send',document='{}',url='https://saved' WHERE id='a'")
        row = self.db.execute('SELECT * FROM jobs').fetchone()
        self.store.save_checkpoint('a', 'telegram.final.v1', {'signature': digest([row['url'], row['document']]), 'receipt': {'message_id': 77}})
        self.store.start_task('a', 'send')
        with patch('bot.Research') as collect, patch('bot.analyze') as analyze:
            bot.run_phase(self.store, row, self.telegram, None, '', 0)
        collect.assert_not_called()
        analyze.assert_not_called()
        self.assertFalse(self.telegram.calls)
        self.assertEqual(self.store.checkpoint('a', 'send')['receipt']['message_id'], 77)

    def test_missing_final_receipt_is_not_success_or_100(self):
        with self.db:
            self.db.execute("UPDATE jobs SET phase='send',status='send',url='https://saved' WHERE id='a'")
        self.store.start_task('a', 'send')
        with self.assertRaises(http_api.APIError):
            bot.run_phase(self.store, self.db.execute('SELECT * FROM jobs').fetchone(), SimpleNamespace(send=lambda *_: None), None, '', 0)
        self.assertIsNone(self.store.checkpoint('a', 'send'))
        self.assertLess(self.snap()['percent'], 100)

    def test_production_reporter_updates_during_blocked_collect_model_visual_and_render(self):
        # Real worker + real reporter threads/connections, only phase body and Telegram are fixtures.
        for scenario, phase in [('collect', 'collect'), ('model', 'analyze'), ('visual', 'collect'), ('render', 'render')]:
            with self.subTest(scenario=scenario):
                with self.db:
                    self.db.execute('DELETE FROM checkpoints WHERE job_id=?', ('a',))
                    self.db.execute('DELETE FROM controls')
                    self.db.execute("UPDATE tasks SET state='pending',attempts=0,next_attempt=0")
                    self.db.execute("UPDATE jobs SET status='research',phase=? WHERE id='a'", (phase,))
                stop, entered, release = threading.Event(), threading.Event(), threading.Event()
                telegram = Telegram()
                def blocked(store, row, *_):
                    self.assertEqual(row['phase'], phase)
                    store.save_checkpoint('a', 'adaptive.state.v2', state())
                    if scenario == 'visual':
                        store.save_checkpoint('a', 'visual.collection.v1:0', {'planned_sources': ['s'], 'intents': ['s'], 'items': [], 'complete': False})
                    entered.set()
                    release.wait(4)
                with patch('bot.run_phase', side_effect=blocked), patch('progress.MIN_INTERVAL', 0), patch('bot.Research') as collect, patch('bot.analyze') as analyze:
                    thread = threading.Thread(target=bot.worker, args=(self.path, telegram, None, '', 0, stop, 42))
                    thread.start()
                    try:
                        self.assertTrue(entered.wait(2))
                        until = time.monotonic()+3
                        while time.monotonic() < until and not any('действий:' in p['text'] and 'выбрано ещё: 3' in p['text'] for _, p in telegram.calls):
                            telegram.received.wait(.05)
                            telegram.received.clear()
                        self.assertTrue(any('выбрано ещё: 3' in p['text'] for _, p in telegram.calls), telegram.calls)
                        self.assertFalse(release.is_set())
                        if scenario == 'visual':
                            self.assertIn('Скриншоты', telegram.calls[-1][1]['text'])
                        # A second committed result must be edited while the phase body is
                        # STILL blocked, not deferred until run_phase returns.
                        self.saved(state(2, 1))
                        until = time.monotonic()+3
                        while time.monotonic() < until and not any(m == 'editMessageText' and 'выбрано ещё: 1' in p['text'] for m, p in telegram.calls):
                            telegram.received.wait(.05)
                            telegram.received.clear()
                        self.assertTrue(any(m == 'editMessageText' and 'выбрано ещё: 1' in p['text'] for m, p in telegram.calls), telegram.calls)
                        self.assertFalse(release.is_set())
                    finally:
                        stop.set()
                        release.set()
                        thread.join(4)
                    self.assertFalse(thread.is_alive())
                collect.assert_not_called()
                analyze.assert_not_called()


class TelegramErrors(unittest.TestCase):
    def test_http_429_uses_maximum_header_and_json_retry_after(self):
        body = io.BytesIO(b'{"ok":false,"parameters":{"retry_after":125}}')
        error = urllib.error.HTTPError('https://redacted', 429, 'rate', {'Retry-After': '90'}, body)
        with patch('http_api.OPENER.open', side_effect=error):
            with self.assertRaises(http_api.APIError) as caught:
                http_api.request('Telegram', 'https://invalid.test')
        self.assertEqual(caught.exception.retry_after, 125)

    def test_body_error_not_modified_or_missing_uses_safe_enum(self):
        for message, reason in [('Bad Request: message is not modified', 'not_modified'),
                                ('Bad Request: message to edit not found', 'message_missing')]:
            with patch('bot.request', return_value=({'ok': False, 'error_code': 400, 'description': message}, {})):
                with self.assertRaises(http_api.APIError) as caught:
                    bot.Telegram('fixture').call('editMessageText', {})
            self.assertEqual(caught.exception.reason, reason)
            self.assertNotIn(message, str(caught.exception))

    def test_retry_after_http_date(self):
        from email.utils import formatdate
        with patch('http_api.time.time', return_value=1000):
            self.assertEqual(http_api.retry_seconds(formatdate(1060, usegmt=True)), 61)


if __name__ == '__main__':
    unittest.main()
