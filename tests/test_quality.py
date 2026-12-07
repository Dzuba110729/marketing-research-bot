"""Fictional offline evidence/callback protocol tests. Never a real report acceptance."""
import base64
import copy
import json
import os
import threading
import time
import unittest
from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import patch

import adaptive
import bot
import decisions
import quality
import report
from configuration import pilot_budget
from durable import DurablePause, PaidSession, Store, connect, digest
import test_adaptive as adaptive_fixture
stop = adaptive_fixture.stop


class TelegramFixture:
    def __init__(self):
        self.calls = []
        self.message = 700
        self.fail = False

    def call(self, method, payload, *_):
        self.calls.append((method, copy.deepcopy(payload)))
        if self.fail:
            raise OSError('offline lost notification')
        if method == 'sendMessage':
            self.message += 1
            return {'message_id': self.message}
        return True

    def send(self, chat, text):
        return self.call('sendMessage', {'chat_id': chat, 'text': text})


class Harness(unittest.TestCase):
    setUp = adaptive_fixture.AdaptiveTests.setUp
    tearDown = adaptive_fixture.AdaptiveTests.tearDown
    collector = adaptive_fixture.AdaptiveTests.collector
    engine = adaptive_fixture.AdaptiveTests.engine
    protocol = adaptive_fixture.AdaptiveTests.protocol
    choose = adaptive_fixture.AdaptiveTests.choose

    def collected(self):
        self.store.start_task('a', 'collect')
        with patch('research.request', side_effect=self.protocol), patch('report.structured_plan', side_effect=stop):
            bot.run_phase(self.store, self.db.execute('SELECT * FROM jobs').fetchone(), None, None, 'offline', 750000)
        return self.store.checkpoint('a', 'collect')

    def notify(self):
        self.telegram = TelegramFixture()
        decisions.notify_pending(self.store, self.telegram, 42)
        row = self.db.execute("SELECT * FROM decisions WHERE state='pending' ORDER BY revision DESC LIMIT 1").fetchone()
        delivery = self.store.checkpoint('a', 'decision.delivery.v1:' + row['id'])
        return row, delivery

    def callback(self, row, delivery, choice='f'):
        return {'id': 'offline-callback', 'from': {'id': 42},
                'data': f"q5:{row['id']}:{row['revision']}:{choice}",
                'message': {'chat': {'type': 'private', 'id': 42}, 'message_id': delivery['message_id']}}

    def output(self, evidence):
        result = {k: [] for k in report.SECTIONS}
        source = evidence['sources'][0]
        quote = source['text'][:100]
        result['summary'] = [quality.entry(quote, [source['id']], kind='observation',
                              citations=[{'source': source['id'], 'quote': quote}], limitations=['Текущий снимок; заявление не проверено независимо.'])]
        return result


class EvidenceGateTests(Harness):
    def test_gate_is_in_worker_and_pause_precedes_analysis(self):
        evidence = self.collected()
        self.assertEqual(self.db.execute('SELECT status FROM jobs').fetchone()[0], 'paused')
        self.assertEqual(self.db.execute('SELECT phase FROM jobs').fetchone()[0], 'collect')
        self.assertTrue(self.store.checkpoint('a', 'quality.collection.v1')['requires_decision'])
        self.assertTrue(any(g['material'] for g in quality.collection_gate(evidence)['gaps']))
        self.assertIsNone(self.store.checkpoint('a', 'analyze'))
        quality.verify_captures(self.store, 'a', evidence)

    def test_exact_quote_valid_provenance_retained_without_truth_claim(self):
        evidence = self.collected()
        output = quality.review_analysis(self.output(evidence), evidence)
        self.assertFalse(output['_quality']['requires_decision'])
        proof = output['_quality']['supports'][0]['citations'][0]
        self.assertTrue(proof['raw_artifact'].startswith('document.v1:'))
        self.assertEqual(proof['role'], 'competitor_primary')
        self.assertEqual(proof['captured_at'], evidence['observed'])
        self.assertIn('unverified', output['_quality']['semantic_verification'])
        self.assertTrue(any('Полнота' in x['text'] for x in output['gaps']))

    def test_existing_source_id_does_not_validate_fabricated_quote_or_paraphrase(self):
        evidence = self.collected()
        for mutate in ('quote', 'text'):
            result = self.output(evidence)
            if mutate == 'quote':
                result['summary'][0]['citations'][0]['quote'] = 'Invented source proof for unlimited traffic'
            else:
                result['summary'][0]['text'] = 'Доказанный рост продаж на 999 процентов'
            reviewed = quality.review_analysis(result, evidence)
            self.assertTrue(reviewed['_quality']['requires_decision'])
            self.assertEqual(len(reviewed['_quality']['rejected']), 1)
            self.assertNotIn('999', json.dumps(reviewed['summary']))

    def test_deep_final_context_samples_without_discarding_saved_evidence(self):
        evidence = self.collected()
        row = evidence['sources'][0]
        evidence['sources'] = [dict(row, id=f'S{n:03}', text=row['text'] * 10) for n in range(200)]
        evidence['evidence_metadata'] = {r['id']: {'captured_at': evidence['observed']} for r in evidence['sources']}
        compact = report.compact_evidence(evidence)
        self.assertEqual(len(compact['sources']), 60)
        self.assertEqual(len(compact['evidence_metadata']), 60)
        self.assertEqual(len(evidence['sources']), 200)
        self.assertLess(len(json.dumps(compact, ensure_ascii=False).encode()), 160000)
        reviewed = quality.review_analysis({k: [] for k in report.SECTIONS}, evidence)
        self.assertTrue(any('60 карточками' in c['text'] for c in reviewed['gaps']))

    def test_capture_marker_without_durable_original_is_refused(self):
        evidence = self.collected()
        evidence['sources'][0]['document']['raw_artifact'] = 'missing'
        with self.assertRaises(DurablePause):
            quality.verify_captures(self.store, 'a', evidence)

    def test_changed_source_text_is_refused_even_with_valid_id(self):
        evidence = self.collected()
        evidence['sources'][0]['text'] = 'Fabricated full capture text'
        with self.assertRaises(DurablePause):
            quality.verify_captures(self.store, 'a', evidence)

    def test_snapshot_cannot_become_timeline_or_date_outside_period(self):
        evidence = self.collected()
        for when in (evidence['observed'], '2020-01-01', '2026-08-12'):
            result = self.output(evidence)
            event = copy.deepcopy(result['summary'][0])
            event.update(claim_type='event', date=when)
            result['timeline'] = [event]
            checked = quality.review_analysis(result, evidence)
            self.assertFalse(checked['timeline'])
            self.assertTrue(checked['_quality']['requires_decision'])

    def test_publisher_date_without_event_date_in_quote_is_not_event(self):
        with patch('research.request', side_effect=self.protocol):
            engine = self.engine()
            engine.collect()
        evidence = self.store.checkpoint('a', adaptive.VERSION)
        row = evidence['sources'][0]
        row['document']['structured'] = [{'@type': 'Article', 'datePublished': '2026-08-12'}]
        result = self.output(evidence)
        result['timeline'] = [dict(result['summary'][0], claim_type='event', date='2026-08-12')]
        self.assertFalse(quality.review_analysis(result, evidence)['timeline'])
        quote = 'Запуск продукта состоялся 2026-08-12.'
        row['text'] = quote  # fictional protocol variant, tested separately from durable capture integrity
        result['timeline'][0].update(text=quote, citations=[{'source': row['id'], 'quote': quote}])
        checked = quality.review_analysis(result, evidence)
        self.assertEqual(checked['timeline'][0]['date'], '2026-08-12')
        row['document']['structured'][0]['datePublished'] = '2020-01-01'
        self.assertFalse(quality.review_analysis(result, evidence)['timeline'])

    def test_snippets_and_estimates_are_not_original_page_facts(self):
        evidence = self.collected()
        for change in ('snippet', 'estimate'):
            revised = copy.deepcopy(evidence)
            row = revised['sources'][0]
            if change == 'snippet':
                row.pop('document')
            else:
                row['metric_semantics'] = 'provider_estimate_current_not_analytics'
            self.assertTrue(quality.review_analysis(self.output(revised), revised)['_quality']['requires_decision'])
            if change == 'estimate':
                result = self.output(revised)
                result['summary'][0]['claim_type'] = 'estimate'
                self.assertFalse(quality.review_analysis(result, revised)['_quality']['requires_decision'])

    def test_future_capture_and_unconfirmed_official_account(self):
        evidence = self.collected()
        row = evidence['sources'][0]
        row['observed'] = '2099-01-01'
        self.assertFalse(quality.registry(evidence)[row['id']]['valid'])
        row['observed'] = evidence['observed']
        row['document']['url'] = 'https://t.me/impersonator'
        evidence['evidence_metadata'][row['id']]['role'] = 'site_supported_official_profile'
        self.assertEqual(quality.registry(evidence)[row['id']]['role'], 'external_unverified_affiliation')

    def test_hypothesis_needs_support_rationale_alternative_and_confidence(self):
        evidence = self.collected()
        output = self.output(evidence)
        hyp = copy.deepcopy(output['summary'][0])
        hyp.update(text='Возможно, публикации поддерживают повторные визиты.', claim_type='hypothesis', confidence='low',
                   rationale='Есть сохранённый фрагмент продуктовой страницы.', alternative='Это может быть обычная витрина без роста аудитории.')
        output['hypotheses'] = [hyp]
        self.assertFalse(quality.review_analysis(output, evidence)['_quality']['requires_decision'])
        for key, value in [('confidence', 'high'), ('confidence', 'medium'), ('alternative', ''), ('rationale', '')]:
            bad = copy.deepcopy(output)
            bad['hypotheses'][0][key] = value
            self.assertTrue(quality.review_analysis(bad, evidence)['_quality']['requires_decision'])
        output['summary'] = [hyp]
        self.assertTrue(quality.review_analysis(output, evidence)['_quality']['requires_decision'])

    def test_relevance_and_history_gaps_are_explicit_not_universal_absence(self):
        evidence = self.collected()
        gate = quality.collection_gate(evidence)
        self.assertTrue(any(g['relevance'] == 'unknown' for g in gate['gaps']))
        self.assertTrue(any('Полнота' in ' '.join(g['reasons']) for g in gate['gaps']))
        self.assertTrue(any(g['channel'] == 'SEO' and g['material'] for g in gate['gaps']))
        evidence['research_plan']['tasks'] = [dict(t, relevance='irrelevant') for t in evidence['research_plan']['tasks']]
        evidence['adaptive']['stop_reason'] = None
        evidence['visuals'] = {'items': []}  # isolate the task-relevance gate; visual gaps are tested independently
        self.assertFalse(quality.collection_gate(evidence)['requires_decision'])

    def test_render_refuses_stale_analysis_generation(self):
        evidence = self.collected()
        bad = quality.review_analysis(self.output(evidence), evidence)
        bad['_quality']['evidence_digest'] = 'stale'
        self.store.save_checkpoint('a', 'analyze', bad)
        with self.db:
            self.db.execute("UPDATE jobs SET phase='render'")
        with patch('bot.render') as render, self.assertRaises(DurablePause):
            bot.run_phase(self.store, self.db.execute('SELECT * FROM jobs').fetchone(), None, None, '', 750000)
        render.assert_not_called()


class OwnerDecisionTests(Harness):
    def test_callback_owner_chat_message_revision_job_scope_and_expiry_security(self):
        self.collected()
        row, delivery = self.notify()
        original = self.callback(row, delivery)
        mutations = []
        for path, value in [(('from', 'id'), 7), (('message', 'chat', 'id'), 7),
                            (('message', 'chat', 'type'), 'group'), (('message', 'message_id'), 123),
                            (('data',), original['data'].replace(':1:', ':99:')),
                            (('data',), 'q5:' + 'f'*32 + ':1:f')]:
            bad = copy.deepcopy(original)
            obj = bad
            for key in path[:-1]:
                obj = obj[key]
            obj[path[-1]] = value
            mutations.append(bad)
        for bad in mutations:
            self.assertFalse(decisions.consume(self.store, 42, bad))
        with patch('decisions.time.time', return_value=row['expires']+1):
            self.assertFalse(decisions.consume(self.store, 42, original))
        self.assertEqual(self.db.execute('SELECT state FROM decisions').fetchone()[0], 'pending')
        changed = self.store.checkpoint('a', adaptive.STATE)
        changed['boundary_reason'] = 'changed'
        self.store.save_checkpoint('a', adaptive.STATE, changed)
        self.assertFalse(decisions.consume(self.store, 42, original))

    def test_finish_consumed_once_uses_snapshot_never_recollects(self):
        evidence = self.collected()
        row, delivery = self.notify()
        callback = self.callback(row, delivery)
        before = self.db.execute('SELECT COUNT(*) FROM paid_calls').fetchone()[0]
        self.assertTrue(decisions.consume(self.store, 42, callback))
        self.assertFalse(decisions.consume(self.store, 42, callback))
        self.assertEqual(self.db.execute('SELECT phase FROM jobs').fetchone()[0], 'analyze')
        self.assertEqual(self.store.checkpoint('a', 'collect'), evidence)
        self.store.start_task('a', 'analyze')
        analyzed = quality.review_analysis(self.output(evidence), evidence)
        with patch('bot.Research') as collect, patch('bot.analyze', return_value=analyzed) as analyze:
            bot.run_phase(self.store, self.db.execute('SELECT * FROM jobs').fetchone(), None, None, '', 750000)
        collect.assert_not_called()
        analyze.assert_called_once()
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM paid_calls').fetchone()[0], before)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM events WHERE kind='quality_decision_consumed'").fetchone()[0], 1)

    def test_continue_invalidates_downstream_and_real_collection_has_new_generation(self):
        initial = self.collected()
        for key in ('analyze', 'render', 'publish', 'send'):
            self.store.save_checkpoint('a', key, {'old': True})
        self.store.artifact('a', 'checkpoint:collect', initial)
        row, delivery = self.notify()
        calls = self.db.execute('SELECT COUNT(*) FROM paid_calls').fetchone()[0]
        self.assertTrue(decisions.consume(self.store, 42, self.callback(row, delivery, 'c')))
        for key in ('collect', 'analyze', 'render', 'publish', 'send'):
            self.assertIsNone(self.store.checkpoint('a', key))
        self.assertEqual(self.store.checkpoint('a', adaptive.STATE)['generation'], 1)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM paid_calls').fetchone()[0], calls)
        self.assertEqual(self.db.execute('SELECT state FROM tasks WHERE name="collect"').fetchone()[0], 'pending')
        def planner(context, *_):
            return {'actions': [self.choose(context, 'search', 'Медиа и ссылки')], 'gaps': [], 'stop': False}
        self.store.start_task('a', 'collect')
        with patch('research.request', side_effect=self.protocol), patch('report.structured_plan', side_effect=planner):
            bot.run_phase(self.store, self.db.execute('SELECT * FROM jobs').fetchone(), None, None, '', 750000)
        updated = self.store.checkpoint('a', 'collect')
        self.assertEqual(updated['adaptive']['generation'], 1)
        self.assertEqual(updated['adaptive']['rounds'], 1)  # advertised one round, not all unused old rounds
        self.assertEqual(len(self.requests), 2)  # bootstrap root was not fetched again
        self.assertIsNotNone(self.store.read_artifact('a', 'checkpoint:collect'))
        self.assertFalse(decisions.consume(self.store, 42, self.callback(row, delivery, 'c')))

    def test_continue_is_atomic_across_resolve_and_resume_crash(self):
        self.collected()
        row, delivery = self.notify()
        with patch('decisions.resume_collection', side_effect=RuntimeError('offline crash')), self.assertRaises(RuntimeError):
            decisions.consume(self.store, 42, self.callback(row, delivery, 'c'))
        self.assertEqual(self.db.execute('SELECT state FROM decisions').fetchone()[0], 'pending')
        self.assertEqual(self.store.checkpoint('a', adaptive.STATE)['generation'], 0)
        self.assertTrue(decisions.consume(self.store, 42, self.callback(row, delivery, 'c')))

    def test_no_reply_restart_and_notification_receipt_recovery(self):
        self.collected()
        row, delivery = self.notify()
        paid = self.db.execute('SELECT COUNT(*) FROM paid_calls').fetchone()[0]
        self.db.close()
        self.db = connect(self.dbpath)
        self.store = Store(self.db)
        self.store.recover()
        decisions.notify_pending(self.store, self.telegram, 42)
        self.assertEqual(sum(m == 'sendMessage' for m, _ in self.telegram.calls), 1)
        self.assertEqual(self.db.execute('SELECT status FROM jobs').fetchone()[0], 'paused')
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM paid_calls').fetchone()[0], paid)
        self.assertTrue(decisions.consume(self.store, 42, self.callback(row, delivery)))

    def test_failed_notification_retries_without_research_or_decision_reset(self):
        self.collected()
        telegram = TelegramFixture()
        telegram.fail = True
        decisions.notify_pending(self.store, telegram, 42)
        row = self.db.execute('SELECT * FROM decisions').fetchone()
        self.assertIsNone((self.store.checkpoint('a', 'decision.delivery.v1:'+row['id']) or {}).get('message_id'))
        telegram.fail = False
        with patch('decisions.time.time', return_value=time.time()+31):
            decisions.notify_pending(self.store, telegram, 42)
        self.assertIsNotNone(self.store.checkpoint('a', 'decision.delivery.v1:'+row['id'])['message_id'])
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM decisions').fetchone()[0], 1)

    def test_crash_after_pause_before_request_is_repaired(self):
        with patch('decisions.ensure', side_effect=RuntimeError('offline crash')), self.assertRaises(RuntimeError):
            self.collected()
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM decisions').fetchone()[0], 0)
        decisions.notify_pending(self.store, TelegramFixture(), 42)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM decisions').fetchone()[0], 1)
        self.assertEqual(self.db.execute('SELECT status FROM jobs').fetchone()[0], 'paused')

    def test_expired_revision_replaced_without_auto_resume_and_stale_buttons_rejected(self):
        self.collected()
        old, receipt = self.notify()
        with patch('decisions.time.time', return_value=old['expires']+1):
            decisions.notify_pending(self.store, self.telegram, 42)
        new = self.db.execute('SELECT * FROM decisions ORDER BY revision DESC LIMIT 1').fetchone()
        self.assertEqual(new['revision'], old['revision']+1)
        self.assertFalse(decisions.consume(self.store, 42, self.callback(old, receipt)))
        self.assertEqual(self.db.execute('SELECT status FROM jobs').fetchone()[0], 'paused')

    def test_unknown_outcome_blocks_continue_preserves_all_reserves_and_final_slot(self):
        self.collected()
        row, delivery = self.notify()
        with self.assertRaises(DurablePause):
            self.session.run('treg', 'offline.unknown', {}, 1000, lambda key: (_ for _ in ()).throw(OSError()))
        before = self.store.usage()
        self.assertFalse(decisions.consume(self.store, 42, self.callback(row, delivery, 'c')))
        self.assertEqual(self.store.usage(), before)
        self.assertTrue(decisions.consume(self.store, 42, self.callback(row, delivery, 'f')))
        self.assertEqual(self.store.usage(), before)

    def test_budget_offer_never_approves_more_money_and_checks_current_remaining(self):
        self.collected()
        row, delivery = self.notify()
        scope = json.loads(row['scope'])
        self.assertTrue(scope['continuation'])
        self.assertIn('no_budget_amendment', scope['continuation']['cost_policy'])
        text, markup = decisions.notification(self.store, row)
        self.assertIn('Остаток согласованного бюджета', text)
        self.assertIn('17 минут', text)
        self.assertIn('100 секунд скриншотов', text)
        self.assertLessEqual(max(len(b[0]['callback_data'].encode()) for b in markup['inline_keyboard']), 64)
        # Another job/call can consume headroom after the offer. Approval is rechecked at click.
        for n in range(4):
            self.session.run_model('offline.use', {'n': n}, lambda key: {'text': 'fixture'})
        before = self.store.usage()
        self.assertFalse(decisions.consume(self.store, 42, self.callback(row, delivery, 'c')))
        self.assertEqual(self.store.usage(), before)
        self.assertTrue(decisions.consume(self.store, 42, self.callback(row, delivery, 'f')))

    def test_insufficient_budget_or_unapproved_budget_exposes_only_finish(self):
        self.collected()
        for n in range(4):
            self.session.run_model('offline.use', {'n': n}, lambda key: {'text': 'fixture'})
        with self.db:
            self.db.execute("UPDATE decisions SET state='superseded'")
        decisions.ensure(self.store, 'a')
        row = self.db.execute('SELECT * FROM decisions ORDER BY revision DESC LIMIT 1').fetchone()
        self.assertEqual(json.loads(row['options']), ['finish'])
        self.assertFalse(json.loads(row['scope'])['continuation'])
        with patch.dict(os.environ, {'REA_PILOT_BUDGET_APPROVED': 'no'}):
            with self.db:
                self.db.execute("UPDATE decisions SET state='superseded'")
            decisions.ensure(self.store, 'a')
        row = self.db.execute('SELECT * FROM decisions ORDER BY revision DESC LIMIT 1').fetchone()
        self.assertEqual(json.loads(row['options']), ['finish'])
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM approvals').fetchone()[0], 1)

    def test_bad_analysis_pauses_and_finish_uses_sanitized_analysis_without_another_model(self):
        evidence = self.collected()
        row, receipt = self.notify()
        decisions.consume(self.store, 42, self.callback(row, receipt))
        self.store.start_task('a', 'analyze')
        invalid = self.output(evidence)
        invalid['summary'][0]['text'] = 'Fabricated growth as fact'
        with patch('bot.analyze', return_value=invalid):
            bot.run_phase(self.store, self.db.execute('SELECT * FROM jobs').fetchone(), None, None, '', 750000)
        self.assertEqual(self.db.execute('SELECT phase FROM jobs').fetchone()[0], 'analyze')
        self.assertEqual(self.db.execute('SELECT status FROM jobs').fetchone()[0], 'paused')
        row, receipt = self.notify()
        with patch('bot.analyze') as inference, patch('bot.Research') as collection:
            self.assertTrue(decisions.consume(self.store, 42, self.callback(row, receipt)))
        inference.assert_not_called()
        collection.assert_not_called()
        self.assertEqual(self.db.execute('SELECT phase FROM jobs').fetchone()[0], 'render')
        analysis = self.store.checkpoint('a', 'analyze')
        self.assertNotIn('Fabricated growth', json.dumps(analysis['summary']))
        self.store.start_task('a', 'render')
        bot.run_phase(self.store, self.db.execute('SELECT * FROM jobs').fetchone(), None, None, '', 750000)
        self.assertEqual(self.db.execute('SELECT phase FROM jobs').fetchone()[0], 'publish')

    def test_malformed_model_result_has_owner_finish_path_without_inference_retry(self):
        self.collected()
        row, receipt = self.notify()
        decisions.consume(self.store, 42, self.callback(row, receipt))
        self.store.start_task('a', 'analyze')
        with patch('bot.analyze', side_effect=ValueError('offline malformed JSON')):
            bot.run_phase(self.store, self.db.execute('SELECT * FROM jobs').fetchone(), None, None, '', 750000)
        self.assertEqual(self.db.execute('SELECT status FROM jobs').fetchone()[0], 'paused')
        row, receipt = self.notify()
        self.assertTrue(decisions.consume(self.store, 42, self.callback(row, receipt)))
        self.assertEqual(self.db.execute('SELECT phase FROM jobs').fetchone()[0], 'render')
        analysis = self.store.checkpoint('a', 'analyze')
        self.assertTrue(any('не прошёл проверку' in c['text'] for c in analysis['gaps']))

    def test_callback_dispatched_and_acknowledged_by_handle(self):
        self.collected()
        row, receipt = self.notify()
        callback = self.callback(row, receipt)
        bot.handle(self.db, self.telegram, 42, {'update_id': 100, 'callback_query': callback})
        bot.handle(self.db, self.telegram, 42, {'update_id': 101, 'callback_query': callback})
        answers = [p for m, p in self.telegram.calls if m == 'answerCallbackQuery']
        self.assertEqual(len(answers), 2)
        self.assertIn('сохранено', answers[0]['text'])
        self.assertIn('уже', answers[1]['text'])

    def test_polling_requests_callbacks_and_persists_update_offset(self):
        telegram = TelegramFixture()
        item = {'update_id': 99, 'callback_query': {'id': 'ignored', 'from': {'id': 7}}}
        count = 0
        def call(method, payload, *_):
            nonlocal count
            if method != 'getUpdates':
                return True
            self.assertIn('callback_query', payload['allowed_updates'])
            count += 1
            if count == 1:
                return [item]
            self.assertEqual(payload['offset'], 100)
            raise KeyboardInterrupt
        telegram.call = call
        with patch('bot.threading.Thread') as thread, self.assertRaises(KeyboardInterrupt):
            thread.return_value.is_alive.side_effect = [True, True, False]
            bot.polling(telegram, 42, self.dbpath, None, '', 750000)
        self.assertEqual(self.db.execute("SELECT value FROM controls WHERE key='offset'").fetchone()[0], 100)

    def test_concurrent_duplicate_callback_only_one_consumes(self):
        from concurrent.futures import ThreadPoolExecutor
        self.collected()
        row, receipt = self.notify()
        callback = self.callback(row, receipt)
        def click():
            db = connect(self.dbpath)
            try:
                return decisions.consume(Store(db), 42, callback)
            finally:
                db.close()
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(lambda _: click(), range(2))), [False, True])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM events WHERE kind='quality_decision_consumed'").fetchone()[0], 1)

    def test_worker_restart_without_reply_sends_notice_and_does_no_paid_work(self):
        self.collected()
        before = self.db.execute('SELECT COUNT(*) FROM paid_calls').fetchone()[0]
        telegram = TelegramFixture()
        stop_event = threading.Event()
        def idle_wait(_):
            stop_event.set()
        with patch.object(stop_event, 'wait', side_effect=idle_wait), patch('bot.Research') as collect, patch('bot.analyze') as analyze:
            bot.worker(self.dbpath, telegram, None, '', 750000, stop_event, owner=42)
        collect.assert_not_called()
        analyze.assert_not_called()
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM paid_calls').fetchone()[0], before)
        self.assertEqual(self.db.execute('SELECT status FROM jobs').fetchone()[0], 'paused')
        # Progress has its own message; owner-decision buttons remain separately bound.
        self.assertEqual(sum(m == 'sendMessage' and 'reply_markup' in p for m, p in telegram.calls), 1)

    def test_lost_notification_receipt_can_retry_but_old_message_cannot_authorize(self):
        self.collected()
        telegram = TelegramFixture()
        original = self.store.save_checkpoint
        def fail_receipt(job, key, value):
            if key.startswith('decision.delivery') and value.get('message_id'):
                raise RuntimeError('offline receipt commit lost')
            return original(job, key, value)
        with patch.object(self.store, 'save_checkpoint', side_effect=fail_receipt):
            decisions.notify_pending(self.store, telegram, 42)
        row = self.db.execute('SELECT * FROM decisions').fetchone()
        old_id = telegram.message
        with patch('decisions.time.time', return_value=time.time()+31):
            decisions.notify_pending(self.store, telegram, 42)
        delivery = self.store.checkpoint('a', 'decision.delivery.v1:'+row['id'])
        self.assertNotEqual(delivery['message_id'], old_id)
        self.assertFalse(decisions.consume(self.store, 42, self.callback(row, {'message_id': old_id})))
        self.assertTrue(decisions.consume(self.store, 42, self.callback(row, delivery)))

    def test_paid_budget_boundary_empty_snapshot_can_finish_without_paid_analysis(self):
        self.session.run('treg', 'offline.consume', {}, 740000,
                         lambda key: {'headers': {'X-Treg-Cost-Micro': '740000'}})
        self.store.start_task('a', 'collect')
        with patch('research.request') as network:
            bot.run_phase(self.store, self.db.execute('SELECT * FROM jobs').fetchone(), None, None, '', 750000)
        network.assert_not_called()
        self.assertEqual(self.store.checkpoint('a', 'collect')['sources'], [])
        row, receipt = self.notify()
        self.assertEqual(json.loads(row['options']), ['finish'])
        self.assertTrue(decisions.consume(self.store, 42, self.callback(row, receipt)))
        self.store.start_task('a', 'analyze')
        with patch('bot.analyze') as paid:
            bot.run_phase(self.store, self.db.execute('SELECT * FROM jobs').fetchone(), None, None, '', 750000)
        paid.assert_not_called()
        self.assertTrue(self.store.checkpoint('a', 'analyze')['gaps'])


class DeepProfileAndYandexTests(Harness):
    def test_deep_default_and_configurable_multihour_limits_keep_hard_bounds(self):
        with patch.dict(os.environ, {'REA_RESEARCH_PROFILE': 'deep'}):
            deep = adaptive.Limits.configured(pilot_budget())
        self.assertEqual(deep.seconds, 10800)
        self.assertEqual(deep.rounds, 12)
        self.assertGreater(deep.requests, adaptive.Limits().requests)
        with patch.dict(os.environ, {'REA_RESEARCH_PROFILE': 'deep', 'REA_RESEARCH_SECONDS': '21600', 'REA_RESEARCH_ROUNDS': '18'}):
            configured = adaptive.Limits.configured(pilot_budget())
        self.assertEqual(configured.seconds, 21600)
        self.assertEqual(configured.rounds, 18)
        for seconds in ('43201', 'NaN', '-1'):
            with patch.dict(os.environ, {'REA_RESEARCH_SECONDS': seconds}), self.assertRaises(ValueError):
                adaptive.Limits.configured(pilot_budget())

    def test_continue_time_is_real_fifteen_minutes_not_unused_old_hours(self):
        self.collected()
        state = self.store.checkpoint('a', adaptive.STATE)
        state['deadline'] = time.time()+10800
        self.store.save_checkpoint('a', adaptive.STATE, state)
        with self.db:
            self.db.execute("UPDATE decisions SET state='superseded'")
        decisions.ensure(self.store, 'a')
        row, receipt = self.notify()
        now = time.time()
        self.assertTrue(decisions.consume(self.store, 42, self.callback(row, receipt, 'c')))
        updated = self.store.checkpoint('a', adaptive.STATE)
        self.assertAlmostEqual(updated['deadline']-now, 900, delta=2)
        self.assertEqual(updated['generation_bounds']['rounds'], state['round']+1)
        self.assertEqual(updated['generation_bounds']['actions'], len(state['completed'])+6)

    def test_yandex_real_bounded_action_for_confirmed_ru_and_individual_paid_operations(self):
        self.markets, self.lang = ['Russia'], 'ru'
        captured = []
        def protocol(service, url, **kwargs):
            if service != 'Яндекс':
                return self.protocol(service, url, **kwargs)
            captured.append(copy.deepcopy(kwargs))
            xml = '<root><doc><url>https://fixture.ru/page</url><title>Fixture</title><passage>Публичный результат</passage></doc></root>'
            return {'rawData': base64.b64encode(xml.encode()).decode()}, {}
        def planner(context, *_):
            if context['round'] == 0:
                return {'actions': [self.choose(context, 'yandex_search')], 'gaps': [], 'stop': False}
            return stop(context)
        env = {'YANDEX_API_KEY': 'offline-key', 'YANDEX_FOLDER_ID': 'offline-folder', 'REA_YANDEX_REQUEST_RESERVE_USD': '0.01'}
        with patch.dict(os.environ, env), patch('research.request', side_effect=protocol):
            result = self.engine(planner).collect()
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0]['payload']['region'], '225')
        self.assertEqual(captured[0]['payload']['groupSpec']['groupsOnPage'], '8')
        self.assertEqual(captured[0]['timeout'], 25)
        paid = self.db.execute("SELECT * FROM paid_calls WHERE provider='Яндекс'").fetchone()
        self.assertEqual(paid['operation'], 'adaptive.web.search.v2')
        self.assertEqual(paid['reserve_micro'], 10000)
        self.assertIsNone(paid['actual_micro'])
        self.assertIn('unknown', result['billing_snapshot']['actual_model_cost'])
        source = next(r for r in result['sources'] if r.get('paid_operation') == 'adaptive.web.search.v2')
        self.assertIn('сниппет', source['kind'])
        self.assertFalse(quality.registry(result)[source['id']]['original'])
        self.assertNotIn('offline-key', json.dumps(result))
        self.assertEqual(self.store.usage()['Яндекс']['reserved_unsettled_micro'], 10000)
        # Cached completed collection never repeats Yandex.
        with patch.dict(os.environ, env), patch('research.request') as network:
            self.engine(planner).collect()
        network.assert_not_called()

    def test_yandex_absent_without_market_keys_or_reviewed_per_call_reserve(self):
        for env, market in [({}, 'Russia'), ({'YANDEX_API_KEY': 'offline', 'YANDEX_FOLDER_ID': 'folder'}, 'Russia'),
                            ({'YANDEX_API_KEY': 'offline', 'YANDEX_FOLDER_ID': 'folder', 'REA_YANDEX_REQUEST_RESERVE_USD': '0.01'}, 'Germany')]:
            self.markets = [market]
            with patch.dict(os.environ, env), patch('research.request', side_effect=self.protocol):
                engine = self.engine()
                engine.collect()
                self.assertFalse(any(a['tool'] == 'yandex_search' for a in engine.candidates().values()))
            # Use fresh checkpoint for next market fixture, preserve test ledger safely via new DB setup.
            self.tearDown()
            self.setUp()

    def test_collection_limit_keeps_snapshot_and_offers_owner_finish(self):
        # Real response followed by request boundary; materialize does no additional HTTP.
        def planner(context, *_):
            return {'actions': [self.choose(context, 'search', 'Медиа и ссылки')], 'gaps': [], 'stop': False}
        engine = self.engine(planner, limits=adaptive.Limits(requests=1))
        self.store.start_task('a', 'collect')
        with patch('bot.Research') as factory, patch('research.request', side_effect=self.protocol):
            factory.return_value.collect.side_effect = engine.collect
            bot.run_phase(self.store, self.db.execute('SELECT * FROM jobs').fetchone(), None, None, '', 750000)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.db.execute('SELECT status FROM jobs').fetchone()[0], 'paused')
        evidence = self.store.checkpoint('a', 'collect')
        self.assertTrue(evidence['sources'])
        self.assertEqual(evidence['adaptive']['stop_reason'], 'request_limit')
        row, receipt = self.notify()
        with patch('research.request') as network:
            self.assertTrue(decisions.consume(self.store, 42, self.callback(row, receipt)))
        network.assert_not_called()


if __name__ == '__main__':
    unittest.main()
