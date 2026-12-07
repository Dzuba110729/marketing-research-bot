"""Subscription billing guards; synthetic invocations and no account traffic."""
from dataclasses import asdict
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from configuration import model_call_policy, pilot_budget, analysis_timeout
from durable import BudgetBlocked, DurablePause, PaidSession, Store, connect
import report
from test_durable import APPROVED, job


SUBSCRIPTION = {**APPROVED, 'REA_CODEX_BILLING_MODE': 'chatgpt_subscription',
                'REA_CODEX_ALLOWANCE_USD': '0', 'REA_CODEX_CALL_RESERVE_USD': '0',
                'REA_CODEX_UNKNOWN_ACTUAL_ACK': 'subscription_quota_no_api_fallback',
                'REA_CODEX_MAX_CALLS': '2'}


class SubscriptionTests(unittest.TestCase):
    def test_final_analysis_timeout_is_separate_bounded_and_subscription_only(self):
        env = {**SUBSCRIPTION, 'REA_ANALYSIS_TIMEOUT_SECONDS': '600'}
        policy = model_call_policy(environ=env)
        self.assertEqual(policy.timeout_seconds, 120)
        self.assertEqual(analysis_timeout(policy, env), 600)
        for value in ('0', '119', '1801', 'NaN'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                analysis_timeout(policy, {**env, 'REA_ANALYSIS_TIMEOUT_SECONDS': value})
        with self.assertRaises(ValueError):
            analysis_timeout(environ={**APPROVED, 'REA_ANALYSIS_TIMEOUT_SECONDS': '600'})

    def test_terminated_capture_stays_incomplete_and_new_attempt_uses_another_slot(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, SUBSCRIPTION, clear=True):
            db = connect(Path(folder) / 'jobs.db')
            self.addCleanup(db.close)
            job(db)
            store = Store(db)
            session = PaidSession(store, 'a', pilot_budget())
            captured = []
            def interrupted(key):
                report._save_model_output(session, key, '{}')
                captured.append(key)
                raise TimeoutError('synthetic terminated local process')
            with self.assertRaises(DurablePause):
                session.run_model('analyze.v3', {'execution_timeout_seconds': 120}, interrupted)
            key = captured[0]
            artifact = db.execute("SELECT key FROM artifacts WHERE kind='model-output'").fetchone()[0]
            with self.assertRaises(ValueError):
                store.restore_subscription_capture(key, 'model-output:other:fake', proof='fixture')
            store.restore_subscription_capture(key, artifact, proof='fixture operator verified process termination')
            old = session.run_model('analyze.v3', {'execution_timeout_seconds': 120}, interrupted)
            self.assertEqual(old['text'], '{}')
            self.assertFalse(old['execution']['complete'])
            self.assertEqual(old['execution']['quota_usage'], 'unknown')
            self.assertEqual(len(captured), 1)
            session.run_model('analyze.v3', {'execution_timeout_seconds': 600}, lambda key: {'text': 'SYNTHETIC'})
            self.assertEqual(db.execute("SELECT COUNT(*) FROM paid_calls WHERE provider='Codex'").fetchone()[0], 2)
            self.assertIsNone(db.execute('SELECT actual_micro FROM paid_calls WHERE key=?', (key,)).fetchone()[0])
            with self.assertRaises(BudgetBlocked):
                session.run_model('analyze.v3', {'execution_timeout_seconds': 900}, lambda key: {'text': 'NO'})

    def test_final_analysis_override_does_not_extend_planner_timeout(self):
        timeouts = []
        def run(command, **kwargs):
            if command[1:] == ['login', 'status']:
                return SimpleNamespace(returncode=0, stdout='Logged in using ChatGPT', stderr='')
            timeouts.append(kwargs['timeout'])
            Path(command[command.index('--output-last-message') + 1]).write_text('{}')
            return SimpleNamespace(returncode=0)
        with patch.dict(os.environ, {**SUBSCRIPTION, 'REA_ANALYSIS_TIMEOUT_SECONDS': '600'}, clear=True), \
             patch('report.shutil.which', return_value='/fixture/codex'), patch('report.subprocess.run', side_effect=run):
            report._codex_raw({}, 'fixture', {}, policy=model_call_policy(), execution_timeout=600)
            report._codex_raw({}, 'fixture', {}, policy=model_call_policy())
        self.assertEqual(timeouts, [600, 120])

    def test_zero_cash_requires_explicit_subscription_mode_and_acknowledgement(self):
        policy = model_call_policy(environ=SUBSCRIPTION)
        self.assertEqual(policy.reserve_micro, 0)
        self.assertEqual(policy.billing_mode, 'chatgpt_subscription')
        for change in ({'REA_CODEX_BILLING_MODE': 'metered'},
                       {'REA_CODEX_BILLING_MODE': 'unknown'},
                       {'REA_CODEX_ALLOWANCE_USD': '1'},
                       {'REA_CODEX_CALL_RESERVE_USD': '0.1'},
                       {'REA_CODEX_UNKNOWN_ACTUAL_ACK': 'reserve_is_not_price'}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                model_call_policy(environ={**SUBSCRIPTION, **change})

    def test_subscription_preserves_global_count_replay_and_unknown_outcome_gates(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, SUBSCRIPTION, clear=True):
            db = connect(Path(folder) / 'jobs.db')
            self.addCleanup(db.close)
            job(db)
            store = Store(db)
            session = PaidSession(store, 'a', pilot_budget())
            called = []
            def invoke(key):
                called.append(key)
                return {'text': 'SYNTHETIC'}
            session.run_model('fixture', {'n': 1}, invoke)
            session.run_model('fixture', {'n': 1}, invoke)
            self.assertEqual(len(called), 1)
            session.run_model('fixture', {'n': 2}, invoke)
            with self.assertRaises(BudgetBlocked):
                session.run_model('fixture', {'n': 3}, invoke)
            self.assertEqual(store.usage()['Codex']['exposure_micro'], 0)
            # No provider or forged model payload can claim a zero reservation.
            for provider, payload in [('treg', {}), ('Яндекс', {}), ('Codex', {})]:
                with self.subTest(provider=provider), self.assertRaises(ValueError):
                    store.reserve('a', session.budget.approval_id, provider, 'fake', payload, 0)
            with db:
                db.execute("UPDATE paid_calls SET state='unknown' WHERE key=?", (called[0],))
            with self.assertRaises(DurablePause):
                session.run_model('fixture', {'n': 1}, invoke)
            self.assertEqual(len(called), 2)

    def test_zero_reserve_cannot_forge_policy_to_raise_model_count(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, SUBSCRIPTION, clear=True):
            db = connect(Path(folder) / 'jobs.db')
            self.addCleanup(db.close)
            job(db)
            store = Store(db)
            budget = pilot_budget()
            store.register_budget(budget, 'a')
            policy = {**asdict(model_call_policy()), 'max_calls': 999}
            with self.assertRaises(ValueError):
                store.reserve('a', budget.approval_id, 'Codex', 'fake', {'call_policy': policy}, 0)

    def test_api_login_is_rejected_before_inference(self):
        with patch.dict(os.environ, SUBSCRIPTION, clear=True), patch('report.shutil.which', return_value='/fixture/codex'), \
             patch('report.subprocess.run', return_value=SimpleNamespace(returncode=0, stdout='Logged in using API key', stderr='')) as run:
            with self.assertRaisesRegex(ValueError, 'API fallback'):
                report._codex_raw({}, 'fixture', {}, policy=model_call_policy())
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.args[0][1:], ['login', 'status'])

    def test_chatgpt_inference_removes_api_key_and_forces_chatgpt_provider(self):
        calls = []
        def run(command, **kwargs):
            calls.append(command)
            self.assertNotIn('OPENAI_API_KEY', kwargs['env'])
            if command[1:] == ['login', 'status']:
                return SimpleNamespace(returncode=0, stdout='Logged in using ChatGPT', stderr='')
            self.assertIn('forced_login_method="chatgpt"', command)
            self.assertIn('model_provider="openai"', command)
            Path(command[command.index('--output-last-message') + 1]).write_text('{"fixture":true}')
            return SimpleNamespace(returncode=0)
        with patch.dict(os.environ, {**SUBSCRIPTION, 'OPENAI_API_KEY': 'SYNTHETIC-KEY'}, clear=True), \
             patch('report.shutil.which', return_value='/fixture/codex'), patch('report.subprocess.run', side_effect=run):
            self.assertEqual(report._codex_raw({}, 'fixture', {}, policy=model_call_policy()), '{"fixture":true}')
        self.assertEqual(len(calls), 2)


if __name__ == '__main__':
    unittest.main()
