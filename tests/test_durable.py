"""Offline protocol/fault fixtures only. No real company/provider acceptance."""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import bot
import durable
import http_api
import report
import research
from configuration import pilot_budget
from durable import BudgetBlocked, DurablePause, PaidSession, Store, connect
from http_api import APIError

APPROVED = {
    'REA_CODEX_POLICY_ID': 'offline-per-call', 'REA_CODEX_UNKNOWN_ACTUAL_ACK': 'reserve_is_not_price',
    'REA_CODEX_CALL_RESERVE_USD': '0.2', 'REA_CODEX_MAX_CALLS': '5',
    'REA_PILOT_BUDGET_APPROVED': 'yes', 'REA_PILOT_APPROVAL_ID': 'offline-fixture',
    'REA_COST_REVIEWED': 'yes', 'REA_PILOT_BUDGET_USD': '2', 'TREG_BUDGET_USD': '0.75',
    'REA_CODEX_ALLOWANCE_USD': '1', 'REA_YANDEX_ALLOWANCE_USD': '0.25',
    'YANDEX_API_KEY': '', 'YANDEX_FOLDER_ID': '',
}
TARGET = vars(research.parse_target('fixture.ru', date(2026, 11, 18)))


def job(db, name='a', status='queued', phase='collect', document=None, url=None):
    with db:
        db.execute('INSERT INTO jobs(id,update_id,chat,target,status,phase,document,url) VALUES(?,?,?,?,?,?,?,?)',
                   (name, int.from_bytes(name.encode(), 'big') % (2**63 - 1), 42, json.dumps(TARGET), status, phase, document, url))
    Store(db).ensure_tasks(name)


def success(body=None, cost='1000'):
    return {'body': body or {'output': {'text': 'offline response'}},
            'headers': {'X-Treg-Cost-Micro': cost, 'X-Treg-Call-Id': 'offline-receipt'}}


class DurableTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'jobs.db'
        self.env = patch.dict(os.environ, APPROVED)
        self.env.start()
        self.no_network = patch('http_api.OPENER.open', side_effect=AssertionError('Offline test forbids network'))
        self.no_network.start()
        self.db = connect(self.path)
        self.store = Store(self.db)
        self.budget = pilot_budget()
        job(self.db)
        self.session = PaidSession(self.store, 'a', self.budget)

    def tearDown(self):
        self.db.close()
        self.no_network.stop()
        self.env.stop()
        self.temp.cleanup()

    def test_private_schema_and_checkpoints_are_atomic_and_immutable(self):
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.db.execute('PRAGMA user_version').fetchone()[0], 2)
        self.assertTrue(self.store.start_task('a', 'collect'))
        self.store.complete_task('a', 'collect', {'long': 'raw' * 10000})
        self.assertEqual(self.store.checkpoint('a', 'collect')['long'], 'raw' * 10000)
        self.assertEqual(self.db.execute('SELECT phase FROM jobs').fetchone()[0], 'analyze')
        with self.assertRaises(ValueError):
            self.store.artifact('a', 'checkpoint:collect', {'different': True})
        self.assertFalse(self.store.start_task('a', 'collect'))
        self.assertEqual(self.db.execute('PRAGMA integrity_check').fetchone()[0], 'ok')

    def test_migration_preserves_legacy_and_pauses_unjournaled_research(self):
        path = Path(self.temp.name) / 'legacy.db'
        db = sqlite3.connect(path)
        db.row_factory = sqlite3.Row
        db.executescript('''CREATE TABLE jobs(id TEXT PRIMARY KEY,update_id INTEGER UNIQUE NOT NULL,
            chat INTEGER NOT NULL,target TEXT NOT NULL,status TEXT NOT NULL,document TEXT,doc_id TEXT,url TEXT,error TEXT);
            CREATE TABLE controls(key TEXT PRIMARY KEY,value INTEGER NOT NULL);
            INSERT INTO controls VALUES('offset',73);''')
        for index, status in enumerate(('research', 'queued', 'publish', 'send', 'done', 'failed')):
            db.execute('INSERT INTO jobs VALUES(?,?,?,?,?,?,?,?,?)',
                       (str(index), index, 42, '{}', status, '["title","text",[]]' if index >= 2 else None,
                        'saved-doc' if index >= 3 else None, 'https://doc' if index in (3, 4) else None, None))
        db.commit()
        # A denied DDL proves all migrations roll back together, including ALTER/jobs.
        db.set_authorizer(lambda action, first, *_: sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_CREATE_TABLE and first == 'sources' else sqlite3.SQLITE_OK)
        with self.assertRaises(sqlite3.DatabaseError):
            durable.migrate(db)
        self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 0)
        self.assertNotIn('phase', [row['name'] for row in db.execute('PRAGMA table_info(jobs)')])
        db.set_authorizer(None)
        durable.migrate(db)
        durable.migrate(db)
        self.assertEqual(db.execute('SELECT value FROM controls').fetchone()[0], 73)
        self.assertEqual(db.execute("SELECT status FROM jobs WHERE id='0'").fetchone()[0], 'paused')
        self.assertEqual(db.execute("SELECT status FROM jobs WHERE id='1'").fetchone()[0], 'queued')
        self.assertEqual(db.execute("SELECT phase FROM jobs WHERE id='3'").fetchone()[0], 'send')
        self.assertEqual(db.execute('SELECT COUNT(*) FROM schema_migrations').fetchone()[0], 2)
        legacy_store = Store(db)
        with db:
            db.execute("INSERT INTO jobs(id,update_id,chat,target,status) VALUES('new',99,42,'{}','queued')")
        legacy_session = PaidSession(legacy_store, 'new', self.budget)
        invoke = Mock(return_value=success())
        with self.assertRaisesRegex(BudgetBlocked, 'legacy'):
            legacy_session.run('treg', 'search', {}, 10000, invoke)
        invoke.assert_not_called()
        legacy_store.import_legacy_billing(self.budget,
            {'treg': 2000, 'Codex': 0, 'Яндекс': 0},
            {'treg': 10000, 'Codex': 0, 'Яндекс': 0}, 'offline legacy billing fixture receipt')
        self.assertEqual(legacy_store.usage()['treg']['exposure_micro'], 12000)
        self.assertEqual(db.execute("SELECT status FROM jobs WHERE id='0'").fetchone()[0], 'paused')
        legacy_session.run('treg', 'search', {}, 10000, invoke)
        self.assertEqual(invoke.call_count, 1)
        with self.assertRaises(ValueError):
            legacy_store.import_legacy_billing(self.budget,
                {'treg': 0, 'Codex': 0, 'Яндекс': 0},
                {'treg': 0, 'Codex': 0, 'Яндекс': 0}, 'duplicate import forbidden')
        db.close()

    def test_refuses_newer_schema(self):
        with self.db:
            self.db.execute('PRAGMA user_version=99')
        with self.assertRaises(ValueError):
            durable.migrate(self.db)
        self.assertEqual(self.db.execute('PRAGMA user_version').fetchone()[0], 99)

    def test_response_replayed_after_restart_without_second_paid_invocation(self):
        invoke = Mock(return_value=success({'output': 'all text' * 20000}))
        saved = self.session.run('treg', 'search.v1', {'q': 'fixture'}, 15000, invoke)
        key = invoke.call_args.args[0]
        self.db.close()
        self.db = connect(self.path)
        self.store = Store(self.db)
        self.session = PaidSession(self.store, 'a', self.budget)
        self.assertEqual(self.session.run('treg', 'search.v1', {'q': 'fixture'}, 15000, invoke), saved)
        self.assertEqual(invoke.call_count, 1)
        row = self.db.execute('SELECT * FROM paid_calls').fetchone()
        self.assertEqual(row['key'], key)
        self.assertEqual(row['actual_micro'], 1000)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM artifacts WHERE key=?', ('raw-call:' + key,)).fetchone()[0], 1)

    def test_all_transport_failures_hold_reservation_and_forbid_retry(self):
        for code in (None, 400, 429, 503):
            with self.subTest(code=code):
                invoke = Mock(side_effect=APIError('treg', code))
                with self.assertRaises(DurablePause):
                    self.session.run('treg', 'search', {'code': code}, 10000, invoke)
                with self.assertRaises(DurablePause):
                    self.session.run('treg', 'search', {'code': code}, 10000, invoke)
                self.assertEqual(invoke.call_count, 1)
        usage = self.store.usage()['treg']
        self.assertEqual(usage['confirmed_micro'], 0)
        self.assertEqual(usage['reserved_unsettled_micro'], 40000)
        self.assertEqual(usage['unknown_outcomes'], 4)

    def test_verified_idempotent_recovery_preserves_original_charge_and_attempts(self):
        invoke = Mock(side_effect=APIError('treg'))
        with self.assertRaises(DurablePause):
            self.session.run('treg', 'search', {'q': 'fixture'}, 10000, invoke)
        row = self.db.execute('SELECT * FROM paid_calls').fetchone()
        receipt = {'key': row['key'], 'status': 200, 'body': {'output': 'REAL PROTOCOL FIXTURE'},
                   'headers': {'X-Treg-Cost-Micro': '0', 'X-Treg-Original-Cost-Micro': '2000',
                               'X-Treg-Call-Id': 'fixture123', 'X-Treg-Idempotent-Replay': 'true'}}
        self.store.restore_treg_response(row['key'], receipt, proof='fixture operator verified server receipt')
        recovered = self.session.run('treg', 'search', {'q': 'fixture'}, 10000, invoke)
        self.assertEqual(recovered['body'], receipt['body'])
        self.assertEqual(invoke.call_count, 1)
        row = self.db.execute('SELECT * FROM paid_calls').fetchone()
        self.assertEqual(row['attempts'], 1)
        self.assertEqual(row['actual_micro'], 2000)
        self.assertEqual(self.store.usage()['treg']['reserved_unsettled_micro'], 0)
        with self.assertRaises(ValueError):
            self.store.restore_treg_response(row['key'], receipt, proof='duplicate')

    def test_unverified_or_mismatched_recovery_leaves_unknown_outcome_held(self):
        with self.assertRaises(DurablePause):
            self.session.run('treg', 'search', {}, 10000, Mock(side_effect=APIError('treg')))
        key = self.db.execute('SELECT key FROM paid_calls').fetchone()[0]
        receipt = {'key': key, 'status': 200, 'body': {}, 'headers': {
            'X-Treg-Cost-Micro': '0', 'X-Treg-Original-Cost-Micro': '2000',
            'X-Treg-Call-Id': 'fixture123', 'X-Treg-Idempotent-Replay': 'true'}}
        for changed in ({'key': 'other'}, {'status': 410}, {'headers': {}}, {'body': None}):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                self.store.restore_treg_response(key, {**receipt, **changed}, proof='fixture')
        self.assertEqual(self.store.usage()['treg']['unknown_outcomes'], 1)
        self.assertEqual(self.store.usage()['treg']['reserved_unsettled_micro'], 10000)

    def test_missing_cost_retains_response_and_reserve_not_fake_actual(self):
        invoke = Mock(return_value=success(cost=''))
        self.session.run('treg', 'search', {}, 10000, invoke)
        self.session.run('treg', 'search', {}, 10000, invoke)
        row = self.db.execute('SELECT * FROM paid_calls').fetchone()
        self.assertIsNone(row['actual_micro'])
        self.assertEqual(row['state'], 'response')
        self.assertEqual(self.store.usage()['treg']['reserved_unsettled_micro'], 10000)
        self.assertEqual(invoke.call_count, 1)

    def test_over_estimate_settlement_freezes_other_jobs_and_providers(self):
        self.session.run('treg', 'variable_catalog_estimate', {}, 10000, lambda key: success(cost='20000'))
        self.assertEqual(self.store.usage()['treg']['confirmed_micro'], 20000)
        job(self.db, 'b')
        other = PaidSession(self.store, 'b', self.budget)
        invoke = Mock()
        with self.assertRaises(BudgetBlocked):
            other.run('Codex', 'analyze', {}, 1000000, invoke)
        invoke.assert_not_called()

    def test_pilot_aggregates_across_jobs_and_new_approval_id_cannot_reset_it(self):
        self.session.run('treg', 'search', {}, 500000, lambda key: success(cost='500000'))
        job(self.db, 'b')
        # Different owner approval IDs remain attached to the same pilot account.
        with patch.dict(os.environ, {'REA_PILOT_APPROVAL_ID': 'second-offline-fixture'}):
            other = PaidSession(self.store, 'b', pilot_budget())
            invoke = Mock()
            with self.assertRaises(BudgetBlocked):
                other.run('treg', 'search', {}, 300000, invoke)
            invoke.assert_not_called()
        with self.assertRaises(BudgetBlocked):
            self.store.register_budget(replace(self.budget, total_micro=3000000), 'b')
        self.assertEqual(self.store.usage()['treg']['confirmed_micro'], 500000)

    def test_atomic_competing_reservations_and_duplicate_start(self):
        job(self.db, 'b')
        PaidSession(self.store, 'b', self.budget)
        barrier = threading.Barrier(2)
        results = []
        def reserve(name):
            db = connect(self.path)
            try:
                barrier.wait()
                results.append(Store(db).reserve(name, self.budget.approval_id, 'treg', 'search', {}, 500000)['key'])
            except BudgetBlocked:
                results.append('blocked')
            finally:
                db.close()
        threads = [threading.Thread(target=reserve, args=(name,)) for name in ('a', 'b')]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(3)
            self.assertFalse(thread.is_alive())
        self.assertEqual(results.count('blocked'), 1)
        key = next(value for value in results if value != 'blocked')
        self.store.begin_call(key)
        with self.assertRaises(DurablePause):
            self.store.begin_call(key)
        self.assertEqual(self.store.usage()['treg']['exposure_micro'], 500000)

    def test_revocation_denies_even_cached_response(self):
        invoke = Mock(return_value=success())
        self.session.run('treg', 'search', {}, 10000, invoke)
        with patch.dict(os.environ, {'REA_PILOT_BUDGET_APPROVED': 'no'}), self.assertRaises(ValueError):
            self.session.run('treg', 'search', {}, 10000, invoke)
        self.assertEqual(invoke.call_count, 1)

    def test_safe_reserved_not_sent_recovery_vs_inflight_unknown(self):
        self.store.start_task('a', 'collect')
        reserved = self.store.reserve('a', self.budget.approval_id, 'treg', 'search', {}, 10000)
        self.store.recover()
        self.assertEqual(self.db.execute('SELECT state FROM paid_calls').fetchone()[0], 'reserved')
        self.assertTrue(self.store.start_task('a', 'collect'))
        self.store.begin_call(reserved['key'])
        self.store.recover()
        self.assertEqual(self.db.execute('SELECT status FROM jobs').fetchone()[0], 'paused')
        self.assertEqual(self.db.execute('SELECT state FROM paid_calls').fetchone()[0], 'unknown')
        self.assertFalse(self.store.start_task('a', 'collect'))
        self.assertFalse(self.store.resume_reconciled('a'))

    def test_proven_non_execution_allows_bounded_retry_with_same_key(self):
        self.store.start_task('a', 'collect')
        invoke = Mock(side_effect=APIError('treg'))
        with self.assertRaises(DurablePause):
            self.session.run('treg', 'search', {}, 10000, invoke)
        key = invoke.call_args.args[0]
        self.store.fail_task('a', 'collect', 'fixture timeout', pause=True)
        with self.assertRaises(ValueError):
            self.store.reconcile(key, proof='', not_executed=True)
        self.store.reconcile(key, proof='offline provider non-execution receipt', not_executed=True)
        self.assertEqual(self.store.usage()['treg']['exposure_micro'], 0)
        self.assertTrue(self.store.resume_reconciled('a'))
        self.assertTrue(self.store.start_task('a', 'collect'))
        with self.assertRaises(DurablePause):
            self.session.run('treg', 'search', {}, 10000, invoke)
        self.assertEqual(invoke.call_args.args[0], key)
        self.store.reconcile(key, proof='second offline non-execution receipt', not_executed=True)
        with self.assertRaises(DurablePause):
            self.session.run('treg', 'search', {}, 10000, invoke)
        self.assertEqual(invoke.call_count, 2)

    def test_billing_receipt_does_not_invent_lost_response_or_authorize_rerun(self):
        invoke = Mock(side_effect=APIError('treg'))
        with self.assertRaises(DurablePause):
            self.session.run('treg', 'search', {}, 10000, invoke)
        key = invoke.call_args.args[0]
        self.store.reconcile(key, proof='offline receipt $0.002', actual_micro=2000)
        self.assertEqual(self.store.usage()['treg']['confirmed_micro'], 2000)
        with self.assertRaises(DurablePause):
            self.session.run('treg', 'search', {}, 10000, invoke)
        self.assertEqual(invoke.call_count, 1)

    def test_paused_decisions_reject_wrong_owner_stale_duplicate_and_expired(self):
        first, rev1 = self.store.request_decision('a', 42, {'extra_micro': 100}, ['finish', 'continue'], time.time() + 100)
        second, rev2 = self.store.request_decision('a', 42, {'extra_micro': 200}, ['finish', 'continue'], time.time() + 100)
        self.assertFalse(self.store.start_task('a', 'collect'))
        self.assertFalse(self.store.resolve_decision(first, 42, rev1, 'continue'))
        self.assertFalse(self.store.resolve_decision(second, 7, rev2, 'continue'))
        self.assertFalse(self.store.resolve_decision(second, 42, rev1, 'continue'))
        self.assertFalse(self.store.resolve_decision(second, 42, rev2, 'unbounded'))
        self.assertTrue(self.store.resolve_decision(second, 42, rev2, 'continue'))
        self.assertFalse(self.store.resolve_decision(second, 42, rev2, 'continue'))
        self.assertEqual(self.db.execute('SELECT status FROM jobs').fetchone()[0], 'paused')
        third, rev3 = self.store.request_decision('a', 42, {}, ['finish'], time.time() + 1)
        with patch('durable.time.time', return_value=time.time() + 2):
            self.assertFalse(self.store.resolve_decision(third, 42, rev3, 'finish'))
        self.assertEqual(self.store.usage()['treg']['exposure_micro'], 0)

    def test_raw_malformed_http_response_saved_before_json_decode_without_auth_headers(self):
        class Wire:
            headers = {'X-Treg-Cost-Micro': '2000', 'Authorization': 'secret-not-to-persist'}
            status = 200
            def __enter__(self):
                return self
            def __exit__(self, *_):
                pass
            def read(self, _):
                return b'full invalid JSON response'
        with patch('http_api.OPENER.open', return_value=Wire()):
            with self.assertRaises(DurablePause):
                self.session.run('treg', 'search', {}, 10000, lambda key: http_api.request('treg',
                    'https://treg.to/call/treg.web.search', payload={}, headers={
                        'X-Treg-Token': 'secret-not-to-persist', 'X-Treg-Route-Max-Cost': '0.010000'}))
        artifact = self.db.execute("SELECT * FROM artifacts WHERE kind='http-response'").fetchone()
        self.assertEqual(artifact['content'], b'full invalid JSON response')
        self.assertNotIn('secret-not-to-persist', artifact['metadata'])
        self.assertEqual(self.db.execute('SELECT state FROM paid_calls').fetchone()[0], 'unknown')

    def test_research_rebuilds_cards_from_cached_full_response_after_phase_crash(self):
        target = research.Target(**TARGET)
        invoke = Mock(return_value=({'output': {'markdown': 'page text ' * 3000}}, {'X-Treg-Cost-Micro': '1000'}))
        with patch('research.request', invoke):
            first = research.Research(target, '2026-11-18', 750000, 'offline-secret', session=self.session)
            first.extract('Сайт', target.url)
            second = research.Research(target, '2026-11-18', 750000, 'offline-secret', session=self.session)
            second.extract('Сайт', target.url)
        self.assertEqual(first.cards, second.cards)
        self.assertEqual(invoke.call_count, 1)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM sources').fetchone()[0], 1)
        raw = json.loads(self.db.execute('SELECT response_json FROM paid_calls').fetchone()[0])
        self.assertEqual(len(raw['body']['output']['markdown']), 30000)
        headers = invoke.call_args.kwargs['headers']
        self.assertEqual(headers['Idempotency-Key'], self.db.execute('SELECT key FROM paid_calls').fetchone()[0])

    def test_model_invalid_output_is_retained_without_second_inference_or_fake_cost(self):
        evidence = {'sources': [{'id': 'S001'}]}
        def inference(command, **_):
            Path(command[command.index('--output-last-message') + 1]).write_text('{malformed model result')
            return SimpleNamespace(returncode=0)
        with patch('report.shutil.which', return_value='/offline/codex'), patch('report.subprocess.run', side_effect=inference) as run:
            for _ in range(2):
                with self.assertRaisesRegex(ValueError, 'JSON'):
                    report.analyze(evidence, session=self.session)
        self.assertEqual(run.call_count, 1)
        row = self.db.execute('SELECT * FROM paid_calls').fetchone()
        self.assertIsNone(row['actual_micro'])
        self.assertEqual(self.store.usage()['Codex']['reserved_unsettled_micro'], 1000000)
        self.assertIn('{malformed model result', row['response_json'])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM artifacts WHERE kind='model-output'").fetchone()[0], 1)

    def test_source_drift_cannot_be_swallowed_as_an_ordinary_coverage_gap(self):
        target = research.Target(**TARGET)
        first = research.Research(target, '2026-11-18', 750000, '', session=self.session)
        first.card('Сайт', 'Публичная страница', target.url, 'original', 'original text')
        second = research.Research(target, '2026-11-18', 750000, '', session=self.session)
        with self.assertRaises(DurablePause):
            second.card('Сайт', 'Публичная страница', target.url, 'changed', 'changed text')
        self.assertEqual(second.cards, [])
        self.assertEqual(self.store.sources('a'), first.cards)

    def test_failed_response_commit_preserves_unknown_reservation(self):
        self.db.set_authorizer(lambda action, first, *_: sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_INSERT and first == 'artifacts' else sqlite3.SQLITE_OK)
        with self.assertRaises(DurablePause):
            self.session.run('treg', 'search', {}, 10000, lambda key: success())
        self.db.set_authorizer(None)
        row = self.db.execute('SELECT * FROM paid_calls').fetchone()
        self.assertEqual(row['state'], 'unknown')
        self.assertIsNone(row['actual_micro'])
        self.assertEqual(self.store.usage()['treg']['reserved_unsettled_micro'], 10000)

    def test_retry_after_is_persisted_without_early_retry(self):
        self.store.start_task('a', 'collect')
        before = time.time()
        self.assertEqual(self.store.fail_task('a', 'collect', 'fixture 429', retry=True, retry_after=120), 'retry')
        row = self.db.execute("SELECT next_attempt FROM tasks WHERE name='collect'").fetchone()
        self.assertGreaterEqual(row['next_attempt'], before + 120)
        self.assertFalse(self.store.start_task('a', 'collect'))

    def test_actual_process_exit_recovers_durable_paid_state(self):
        for outcome in ('response', 'inflight'):
            path = Path(self.temp.name) / (outcome + '.db')
            script = '''
import os
from durable import connect, Store, PaidSession
from configuration import pilot_budget
import sys
s=Store(connect(sys.argv[1]))
with s.db:
    s.db.execute("INSERT INTO jobs(id,update_id,chat,target,status) VALUES('child',1,42,'{}','queued')")
s.ensure_tasks('child')
s.start_task('child','collect')
p=PaidSession(s,'child',pilot_budget())
if sys.argv[2]=='response':
    p.run('treg','fixture',{},10000,lambda key: {'body': {'complete': True}, 'headers': {'X-Treg-Cost-Micro': '1000'}})
else:
    row=s.reserve('child',p.budget.approval_id,'treg','fixture',{},10000)
    s.begin_call(row['key'])
os._exit(9)
'''
            result = subprocess.run([sys.executable, '-c', script, str(path), outcome], capture_output=True)
            self.assertEqual(result.returncode, 9, result.stderr.decode())
            db = connect(path)
            store = Store(db)
            store.recover()
            state = db.execute('SELECT state FROM paid_calls').fetchone()[0]
            self.assertEqual(state, outcome if outcome == 'response' else 'unknown')
            self.assertEqual(db.execute('SELECT status FROM jobs').fetchone()[0], 'research' if outcome == 'response' else 'paused')
            if outcome == 'response':
                invoke = Mock()
                self.assertEqual(PaidSession(store, 'child', self.budget).run('treg', 'fixture', {}, 10000, invoke)['body'], {'complete': True})
                invoke.assert_not_called()
            db.close()

    def test_delivery_retry_bound_and_manual_retry_never_researches_or_publishes(self):
        with self.db:
            self.db.execute("UPDATE jobs SET status='send',phase='send',document='[\"title\",\"body\",[]]',url='https://saved-doc' WHERE id='a'")
        telegram = SimpleNamespace(send=Mock(side_effect=APIError('Telegram', 503)))
        docs = SimpleNamespace(publish=Mock())
        for attempt in range(3):
            self.assertTrue(self.store.start_task('a', 'send'))
            row = self.db.execute('SELECT * FROM jobs').fetchone()
            with self.assertRaises(APIError):
                bot.run_phase(self.store, row, telegram, docs, '', 0)
            state = self.store.fail_task('a', 'send', 'fixture 503', retry=True)
            with self.db:
                self.db.execute('UPDATE tasks SET next_attempt=0')
        self.assertEqual(state, 'failed')
        self.assertFalse(self.store.start_task('a', 'send'))
        self.assertTrue(self.store.retry_publication('a'))
        telegram.send = Mock(return_value={'message_id': 99})
        self.assertTrue(self.store.start_task('a', 'send'))
        with patch('bot.Research') as collect, patch('bot.analyze') as analyze:
            bot.run_phase(self.store, self.db.execute('SELECT * FROM jobs').fetchone(), telegram, docs, '', 0)
            collect.assert_not_called()
            analyze.assert_not_called()
        docs.publish.assert_not_called()
        self.assertEqual(self.store.checkpoint('a', 'send'), {'receipt': {'message_id': 99}})
        self.assertEqual(self.db.execute('SELECT status FROM jobs').fetchone()[0], 'done')

    def test_publication_intent_survives_lost_create_response_and_blocks_duplicate(self):
        with self.db:
            self.db.execute("UPDATE jobs SET status='publish',phase='publish',document='[\"title\",\"body\",[]]' WHERE id='a'")
        google = report.GoogleDocs('unused')
        # Use real publication flow with fixture headers, preserving legacy 32-hex job validation.
        name = 'c' * 32
        job(self.db, name, 'publish', 'publish', '["title","body",[]]')
        def fake(service, url, **kwargs):
            if kwargs.get('payload'):
                raise APIError('Google Drive')  # Server may have created the document.
            return {'files': []}, {}
        for attempt in range(2):
            self.assertTrue(self.store.start_task(name, 'publish'))
            with patch.object(google, 'headers', return_value={}), patch('report.request', side_effect=fake) as request:
                with self.assertRaises((APIError, DurablePause)):
                    bot.run_phase(self.store, self.db.execute('SELECT * FROM jobs WHERE id=?', (name,)).fetchone(), None, google, '', 0)
                self.assertEqual(sum(bool(call.kwargs.get('payload')) for call in request.call_args_list), 1 if attempt == 0 else 0)
            self.store.fail_task(name, 'publish', 'lost create', retry=True)
            with self.db:
                self.db.execute('UPDATE tasks SET next_attempt=0')
        self.assertTrue(self.store.checkpoint(name, 'publication_create_intent'))

    def test_checkpoint_failure_rolls_back_artifact_task_and_job_together(self):
        self.store.start_task('a', 'collect')
        self.db.set_authorizer(lambda action, first, *_: sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_UPDATE and first == 'jobs' else sqlite3.SQLITE_OK)
        with self.assertRaises(sqlite3.DatabaseError):
            self.store.complete_task('a', 'collect', {'response': 'offline fixture'})
        self.db.set_authorizer(None)
        self.assertIsNone(self.store.checkpoint('a', 'collect'))
        self.assertIsNone(self.store.read_artifact('a', 'checkpoint:collect'))
        self.assertEqual(self.db.execute("SELECT state FROM tasks WHERE name='collect'").fetchone()[0], 'running')
        self.store.complete_task('a', 'collect', {'response': 'offline fixture'})
        self.assertEqual(self.store.read_artifact('a', 'checkpoint:collect')['kind'], 'json')

    def test_publication_reconciles_lost_create_by_finding_existing_document(self):
        name = 'd' * 32
        job(self.db, name, 'publish', 'publish', '["title","body",[]]')
        self.store.save_checkpoint(name, 'publication_create_intent', True)
        self.store.start_task(name, 'publish')
        google = report.GoogleDocs('unused')
        def get(service, url, **kwargs):
            self.assertIsNone(kwargs.get('payload'))
            if service == 'Google Drive':
                return {'files': [{'id': 'recovered-doc'}]}, {}
            return {'body': {'content': [{'paragraph': {'elements': [{'textRun': {'content': 'body\n'}}]}}]}}, {}
        with patch.object(google, 'headers', return_value={}), patch('report.request', side_effect=get):
            bot.run_phase(self.store, self.db.execute('SELECT * FROM jobs WHERE id=?', (name,)).fetchone(), None, google, '', 0)
        row = self.db.execute('SELECT * FROM jobs WHERE id=?', (name,)).fetchone()
        self.assertEqual(row['doc_id'], 'recovered-doc')
        self.assertEqual(row['status'], 'send')
        self.assertIn('recovered-doc', row['url'])

    def test_manual_redelivery_update_is_idempotent_and_cannot_bypass_owner_pause(self):
        with self.db:
            self.db.execute("UPDATE jobs SET status='failed',phase='send',document='[]',url='https://saved' WHERE id='a'")
        self.assertTrue(self.store.retry_publication('a', 101))
        with self.db:
            self.db.execute("UPDATE jobs SET status='failed' WHERE id='a'")
        self.assertFalse(self.store.retry_publication('a', 101))
        self.store.request_decision('a', 42, {}, ['finish'], time.time() + 100)
        self.assertFalse(self.store.retry_publication('a', 102))

    def test_worker_recovers_saved_document_and_delivers_without_paid_research(self):
        with self.db:
            self.db.execute("UPDATE jobs SET status='publish',phase='publish',document='[\"title\",\"body\",[]]',doc_id='saved-doc' WHERE id='a'")
        self.store.start_task('a', 'publish')
        stop = threading.Event()
        def publish(job, title, contents, styles, doc_id, callback, **kwargs):
            self.assertEqual(doc_id, 'saved-doc')
            callback(doc_id)
            return 'https://saved-doc'
        def send(chat, text):
            stop.set()
            return {'message_id': 7}
        docs = SimpleNamespace(publish=Mock(side_effect=publish))
        telegram = SimpleNamespace(send=Mock(side_effect=send))
        with patch.dict(os.environ, {'REA_PILOT_BUDGET_APPROVED': 'no'}), patch('bot.Research') as collect, patch('bot.analyze') as analyze:
            thread = threading.Thread(target=bot.worker, args=(self.path, telegram, docs, '', 0, stop))
            thread.start()
            thread.join(3)
            stop.set()
            self.assertFalse(thread.is_alive())
            collect.assert_not_called()
            analyze.assert_not_called()
        self.assertEqual(self.db.execute('SELECT status FROM jobs').fetchone()[0], 'done')
        self.assertEqual(docs.publish.call_count, 1)
        self.assertEqual(telegram.send.call_count, 1)
        self.assertEqual(self.store.checkpoint('a', 'send'), {'receipt': {'message_id': 7}})

    def test_worker_unknown_paid_outcome_stays_paused_on_restart(self):
        stop = threading.Event()
        telegram = SimpleNamespace(send=Mock(side_effect=lambda *_: stop.set()))
        docs = SimpleNamespace(publish=Mock())
        with patch('research.request', side_effect=APIError('treg')) as paid:
            thread = threading.Thread(target=bot.worker, args=(self.path, telegram, docs, '', 750000, stop))
            thread.start()
            thread.join(3)
            stop.set()
            self.assertFalse(thread.is_alive())
            self.assertEqual(self.db.execute('SELECT status FROM jobs').fetchone()[0], 'paused')
            self.assertEqual(self.store.usage()['treg']['reserved_unsettled_micro'], 15000)
            # Second worker is an offline restart fixture, stopped after one idle wait.
            class IdleStop:
                stopped = False
                def is_set(self):
                    return self.stopped
                def wait(self, _):
                    self.stopped = True
            bot.worker(self.path, telegram, docs, '', 750000, IdleStop())
            self.assertEqual(paid.call_count, 1)
            docs.publish.assert_not_called()


if __name__ == '__main__':
    unittest.main()
