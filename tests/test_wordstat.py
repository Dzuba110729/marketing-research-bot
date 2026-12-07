"""Offline protocol tests: no live Wordstat, IAM changes or spend."""
import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import adaptive
import discovery
import research
import wordstat
from configuration import pilot_budget
from durable import BudgetBlocked, DurablePause, PaidSession, Store, connect
from http_api import APIError
from report_policy import wordstat_datasets
from test_discovery import APPROVED, TARGET, TODAY

TREE = {'regions': [{'id': '10000', 'label': 'Мир', 'children': [
    {'id': '225', 'label': 'Россия', 'children': [
        {'id': '213', 'label': 'Москва'}, {'id': '2', 'label': 'Санкт-Петербург'},
        {'id': '54', 'label': 'Екатеринбург'}]}, {'id': '187', 'label': 'Украина'}]}]}
ENV = {**APPROVED, 'YANDEX_API_KEY': 'offline-only', 'YANDEX_FOLDER_ID': 'offline-folder',
       'REA_YANDEX_REQUEST_RESERVE_USD': '0.001', 'REA_WORDSTAT_ENABLED': 'yes',
       'REA_WORDSTAT_REGIONS': '225,213,2'}


def series(payload):
    start = __import__('datetime').date.fromisoformat(payload['fromDate'][:10])
    n = start.year * 12 + start.month - 1
    return {'results': [{'date': wordstat.month_start(n + i).isoformat() + 'T00:00:00Z',
                         'count': str(i * 100)} for i in range(24)]}


class WordstatTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, ENV, clear=True); self.env.start()
        self.db = connect(Path(self.temp.name) / 'jobs.db')
        with self.db:
            self.db.execute('INSERT INTO jobs(id,update_id,chat,target,status) VALUES(?,?,?,?,?)',
                            ('a', 1, 42, json.dumps(TARGET), 'queued'))
        self.store = Store(self.db)
        self.calls = []

    def tearDown(self):
        self.db.close(); self.env.stop(); self.temp.cleanup()

    def engine(self, planner=None):
        session = PaidSession(self.store, 'a', pilot_budget())
        r = research.Research(research.Target(**TARGET), TODAY, 750000, 'offline', session)
        engine = adaptive.AdaptiveResearch(r, planner=planner or (lambda c: {'actions': [], 'gaps': [], 'stop': True}))
        if engine.state['snapshot']:
            engine.restore(engine.state['snapshot'])
        else:
            text = '# Образование\n## Семейное обучение\n## Заочное обучение\n## Онлайн школа'
            self.store.artifact('a', 'fixture-only', {'content': text})
            r.card('Сайт', 'Публичная страница', 'https://fixture.ru/', 'Образование', text,
                   document={'url': 'https://fixture.ru/', 'title': 'Образование', 'text': text,
                             'raw_artifact': 'fixture-only', 'structured': [], 'links': []})
            engine.bundle = discovery.persist_discovery(self.store, 'a', TARGET, TODAY, r.discovery_sources())
            engine.state['snapshot'] = engine.snapshot(); engine.save()
        return engine

    def protocol(self, service, url, *, payload, **kwargs):
        self.assertEqual(service, 'Яндекс')
        self.calls.append((url, copy.deepcopy(payload)))
        if url.endswith('getRegionsTree'):
            return copy.deepcopy(TREE), {}
        self.assertEqual(url, wordstat.BASE + 'dynamics')
        return series(payload), {}

    def collect(self, engine):
        with patch('wordstat.request', side_effect=self.protocol), patch('wordstat.availability', return_value={
                'cutoff': '2026-10-07', 'source': wordstat.DOCS, 'state': 'offline_notice'}):
            wordstat.collect(engine)

    def test_complete_months_and_provider_cutoff_are_separate_from_requested_period(self):
        p = wordstat.interval('2026-11-24', '2026-11-20', '2026-10-07')
        self.assertEqual((p['from_date'], p['to_date'], p['requested_to_date']),
                         ('2024-10-01', '2026-09-30', '2026-10-31'))
        self.assertTrue(p['recent_gap'])
        p = wordstat.interval('2024-03-01', '2024-03-01')
        self.assertEqual(p['to_date'], '2024-02-29')
        self.assertEqual(p['from_date'], '2022-03-01')

    def test_literal_seeds_and_geo_provenance_do_not_invent_customer_regions(self):
        e = self.engine()
        values = wordstat.seeds(e.r.cards, e.bundle['identity'], TARGET['domain'])
        self.assertEqual(values[0]['phrase'], 'fixture')
        self.assertEqual({v['phrase'] for v in values[1:]}, {'семейное обучение', 'заочное обучение', 'онлайн школа'})
        self.assertTrue(all(v['source_ids'] == ['S001'] for v in values[1:]))
        self.assertNotIn(187, wordstat.russian_regions(TREE))
        self.assertEqual(wordstat.russian_regions(TREE)[213], 'Москва')
        with patch.dict(os.environ, {'REA_WORDSTAT_REGIONS': '225,187'}):
            self.collect(e)
        self.assertFalse(any(u.endswith('dynamics') for u, _ in self.calls))
        self.assertIn('не подтверждён', e.state['wordstat']['gaps'][0])

    def test_automatic_pass_runs_even_when_planner_stops_and_has_report_datasets(self):
        contexts = []
        def planner(c):
            contexts.append(c)
            return {'actions': [], 'gaps': [], 'stop': True}
        e = self.engine(planner)
        with patch('wordstat.request', side_effect=self.protocol), patch('wordstat.availability', return_value={
                'cutoff': '2026-10-07', 'source': wordstat.DOCS, 'state': 'offline_notice'}):
            evidence = e.collect()
        self.assertEqual(len([u for u, _ in self.calls if u.endswith('dynamics')]), 12)
        data = wordstat_datasets(evidence)
        self.assertEqual(len(data), 12)
        self.assertTrue(all(len(d['rows']) == 24 and d['rows'][0][1] == 0 for d in data))
        self.assertTrue(any('Динамика запроса' in s['text'] for s in contexts[0]['sources']))
        self.assertEqual(evidence['wordstat_collection']['status'], 'measured_with_recent_gap')
        task = next(t for t in evidence['research_plan']['tasks'] if t['channel'] == 'Спрос и сезонность')
        self.assertEqual(task['historical_availability'], 'measured_selected_query_history')
        self.assertEqual(self.store.usage()['Яндекс']['reserved_unsettled_micro'], 12000)
        self.assertTrue(all(self.store.read_artifact('a', s['document']['raw_artifact'])
                            for s in e.r.cards if s.get('wordstat')))
        from quality import verify_captures, collection_gate
        verify_captures(self.store, 'a', evidence)
        demand_gaps = [g for g in collection_gate(evidence)['gaps'] if g['channel'] == 'Спрос и сезонность']
        self.assertTrue(any('недоступны' in reason for g in demand_gaps for reason in g['reasons']))
        self.assertFalse(any('Нет датированных оригиналов' in reason for g in demand_gaps for reason in g['reasons']))

    def test_tampered_counts_and_oversized_summary_cannot_replace_retained_history(self):
        e = self.engine(); self.collect(e)
        from quality import verify_captures
        from report import compact_evidence
        evidence = {'sources': e.r.discovery_sources()}
        verify_captures(self.store, 'a', evidence)
        evidence['sources'][-1]['wordstat']['rows'][0][1] = 123456
        with self.assertRaises(DurablePause): verify_captures(self.store, 'a', evidence)
        evidence['sources'] = copy.deepcopy(self.store.sources('a'))
        evidence['sources'] += [{**evidence['sources'][0], 'id': f'X{i:03}'} for i in range(100)]
        compact = compact_evidence(evidence)
        self.assertEqual(len(compact['sources']), 60)
        self.assertEqual(len([s for s in compact['sources'] if s.get('wordstat')]), 12)

    def test_saved_results_replay_without_network_or_duplicate_sources(self):
        e = self.engine(); self.collect(e)
        count = len(e.r.cards)
        with patch('wordstat.request', side_effect=AssertionError('No repeated HTTP')):
            fresh = self.engine(); wordstat.collect(fresh)
        self.assertEqual(len(fresh.r.cards), count)
        self.assertEqual(len(wordstat_datasets({'sources': fresh.r.cards})), 12)

    def test_denied_free_probe_causes_no_paid_calls_and_explicit_gap(self):
        e = self.engine()
        with patch('wordstat.request', side_effect=APIError('Яндекс', 403)):
            wordstat.collect(e)
        self.assertEqual(e.state['wordstat']['status'], 'unavailable')
        self.assertIn('403', e.state['wordstat']['gaps'][0])
        self.assertEqual(self.db.execute('SELECT count(*) FROM paid_calls').fetchone()[0], 0)
        self.assertFalse(wordstat_datasets({'sources': e.r.cards}))

    def test_missing_or_invalid_months_cannot_become_zero_or_chart(self):
        p = wordstat.interval(TODAY, TARGET['end'], '2026-10-07')
        payload = {'fromDate': p['from_date'] + 'T00:00:00Z'}
        body = series(payload)
        self.assertEqual(wordstat.parse_rows(body, p)[0][1], 0)
        bad = [lambda d: d['results'].pop(0),
               lambda d: d['results'][0].pop('count'),
               lambda d: d['results'][0].update(count=True),
               lambda d: d['results'][0].update(count='1.5'),
               lambda d: d['results'][1].update(date=d['results'][0]['date']),
               lambda d: d['results'].reverse()]
        for mutate in bad:
            value = copy.deepcopy(body); mutate(value)
            with self.assertRaises(ValueError): wordstat.parse_rows(value, p)

    def test_paid_transport_loss_is_never_retried_or_replaced_with_zero(self):
        e = self.engine()
        def lost(service, url, **kwargs):
            if url.endswith('getRegionsTree'): return copy.deepcopy(TREE), {}
            raise APIError('Яндекс')
        with patch('wordstat.request', side_effect=lost), patch('wordstat.availability', return_value={
                'cutoff': '2026-10-07', 'source': wordstat.DOCS, 'state': 'offline_notice'}):
            with self.assertRaises(DurablePause): wordstat.collect(e)
        self.assertEqual(self.store.usage()['Яндекс']['unknown_outcomes'], 1)
        with patch('wordstat.request', side_effect=AssertionError('No duplicate paid HTTP')):
            with self.assertRaises(DurablePause): wordstat.collect(e)
        self.assertEqual(self.db.execute('SELECT attempts FROM paid_calls').fetchone()[0], 1)

    def test_budget_and_request_limit_stop_collection_before_extra_paid_call(self):
        e = self.engine()
        with patch.dict(os.environ, {'REA_YANDEX_REQUEST_RESERVE_USD': '0.25'}):
            with self.assertRaises(BudgetBlocked): self.collect(e)
        self.assertEqual(self.db.execute('SELECT count(*) FROM paid_calls').fetchone()[0], 1)
        self.assertEqual(len(wordstat_datasets({'sources': e.r.cards})), 1)

    def test_payload_cannot_add_devices_regions_or_arbitrary_endpoint_fields(self):
        p = wordstat.interval(TODAY, TARGET['end'], '2026-10-07')
        value = {'phrase': 'семейное обучение', 'period': 'PERIOD_MONTHLY',
                 'fromDate': p['from_date'] + 'T00:00:00Z', 'toDate': p['to_date'] + 'T23:59:59Z',
                 'regions': ['225'], 'devices': ['DEVICE_ALL'], 'folderId': 'offline-folder'}
        wordstat.validate_payload('yandex.wordstat.dynamics.v1', value, 1000)
        for changes in [{'regions': []}, {'regions': ['187']}, {'phrase': '"!школа"'},
                        {'url': 'https://evil.invalid/'}, {'devices': ['DEVICE_PHONE']}, {'folderId': 'another'}]:
            with self.assertRaises(adaptive.ActionRejected):
                wordstat.validate_payload('yandex.wordstat.dynamics.v1', {**value, **changes}, 1000)


if __name__ == '__main__':
    unittest.main()
