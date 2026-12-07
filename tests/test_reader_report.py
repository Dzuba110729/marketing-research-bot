import copy
import json
import unittest
from unittest.mock import patch

import quality
import report
import reader_report
import rich_report
from report_policy import research_checklist
from reader_fixtures import reader
from rich_fixtures import analysis as legacy_analysis
from test_rich import Harness


class ReaderContractTests(unittest.TestCase):
    def setUp(self):
        quote = 'Тариф Базовый стоит 20 000 ₽ за класс. Доступ к платформе на 15 месяцев.'
        self.evidence = {'target': {'domain': 'example.com', 'start': '2026-05-20', 'end': '2026-11-20'},
                         'observed': '2026-11-24', 'sources': [{'id': 'S001', 'url': 'https://example.com/price',
                         'title': 'Синтетический прайс', 'text': quote, 'observed': '2026-11-24', 'channel': 'Сайт',
                         'kind': 'original_page_fixture', 'document': {'raw_artifact': 'synthetic-capture'}}]}
        self.claim = quality.entry(quote, ['S001'], kind='observation',
            citations=[{'source': 'S001', 'quote': quote}], limitations=['Условия снимка; доплаты и применимость к покупателю не установлены.'])
        self.analysis = {key: [] for key in report.SECTIONS}
        self.analysis['summary'] = [copy.deepcopy(self.claim)]
        self.analysis['pricing'] = [copy.deepcopy(self.claim)]
        self.analysis['reader'] = reader()
        self.analysis['reader']['offers'] = [{'product': 'Базовый',
            'price_refs': [{'section': 'pricing', 'index': 0}], 'condition_refs': []}]

    def checked(self, value=None, **kwargs):
        return quality.review_analysis(self.analysis if value is None else value, self.evidence, **kwargs)

    def test_new_schema_requires_structured_reader_but_stored_legacy_is_readable(self):
        old = copy.deepcopy(self.analysis); del old['reader']
        self.assertIn('reader', report.QUALITY_SCHEMA['required'])
        self.assertNotIn('reader', self.checked(old))
        self.assertFalse(self.checked(old)['_quality']['requires_decision'])
        self.assertTrue(self.checked(old, require_reader=True)['_quality']['requires_decision'])
        self.assertEqual(self.checked(old, require_reader=True)['reader']['conclusions'], [])

    def test_valid_reader_is_idempotent_and_does_not_claim_semantic_truth(self):
        before = copy.deepcopy(self.analysis)
        checked = self.checked(require_reader=True)
        self.assertFalse(checked['_quality']['requires_decision'])
        self.assertEqual(self.checked(checked)['reader'], checked['reader'])
        self.assertEqual(self.analysis, before)
        self.assertIn('unverified', checked['_quality']['semantic_verification'])

    def test_each_missing_reason_action_metric_or_stop_rule_blocks_recommendation(self):
        for group, field in [('conclusions', 'rationale'), ('conclusions', 'decision'),
                             ('conclusions', 'priority_reason'), ('experiments', 'metric'),
                             ('experiments', 'stop_if'), ('experiments', 'prerequisites')]:
            value = copy.deepcopy(self.analysis)
            del value['reader'][group][0][field]
            with self.subTest(group=group, field=field):
                checked = self.checked(value)
                self.assertTrue(checked['_quality']['requires_decision'])
                self.assertEqual(checked['reader'][group], [])

    def test_forged_missing_negative_and_boolean_references_are_rejected(self):
        for ref in [{'section': 'summary', 'index': 1}, {'section': 'summary', 'index': -1},
                    {'section': 'summary', 'index': True}, {'section': 'gaps', 'index': 0}]:
            value = copy.deepcopy(self.analysis)
            value['reader']['conclusions'][0]['basis'] = [ref]
            with self.subTest(ref=ref):
                self.assertEqual(self.checked(value)['reader']['conclusions'], [])

    def test_rejected_fact_cannot_support_a_decision(self):
        self.analysis['summary'][0]['citations'][0]['quote'] = 'Invented quote that does not occur in capture.'
        checked = self.checked()
        self.assertEqual(checked['reader']['conclusions'], [])
        self.assertEqual(checked['reader']['experiments'], [])

    def test_references_remap_after_rejection_and_stay_stable_on_retry(self):
        bad = copy.deepcopy(self.claim); bad['citations'][0]['quote'] = 'Not an actual retained quote.'
        self.analysis['summary'].insert(0, bad)
        self.analysis['reader'] = reader(index=1)
        checked = self.checked()
        self.assertEqual(checked['reader']['conclusions'][0]['basis'], [{'section': 'summary', 'index': 0}])
        self.assertEqual(self.checked(checked)['reader'], checked['reader'])

    def test_hypothesis_is_not_an_observation_basis(self):
        claim = self.analysis['summary'][0]
        claim.update(claim_type='hypothesis', confidence='low', text='Условия могут повлиять на понимание предложения.',
                     rationale='Синтетический источник показывает условия предложения.',
                     alternative='Посетители могли узнать условия до посещения страницы.')
        self.analysis['site'] = [claim]; self.analysis['summary'] = []
        self.analysis['reader'] = reader(section='site')
        self.assertEqual(self.checked()['reader']['conclusions'], [])

    def test_fabricated_budget_or_numeric_target_is_not_hidden_in_recommendation(self):
        self.analysis['reader']['experiments'][0]['continue_if'] = 'Продолжать при росте конверсии на 25% и бюджете 500 долларов.'
        checked = self.checked()
        self.assertEqual(checked['reader']['experiments'], [])
        self.assertIn('новые числа', checked['_quality']['rejected'][0]['reason'])

    def test_offer_renders_accepted_price_and_caveats_without_new_price_text(self):
        self.analysis['reader']['offers'] = [{'product': 'Базовый',
            'price_refs': [{'section': 'pricing', 'index': 0}], 'condition_refs': []}]
        checked = self.checked()
        _, blocks = rich_report.blocks_for(checked, self.evidence)
        offer = next(b for b in blocks if b['kind'] == 'table' and b['rows'][0][0] == 'Продукт')
        self.assertIn('20 000 ₽', offer['rows'][1][1])
        self.assertIn('15 месяцев', offer['rows'][1][1])
        self.assertIn('доплаты', offer['rows'][1][2])
        self.assertEqual(offer['links'][1][1], [('[S001]', 'https://example.com/price')])

    def test_unrelated_product_or_price_field_is_rejected(self):
        item = {'product': 'Премиум', 'price_refs': [{'section': 'pricing', 'index': 0}], 'condition_refs': []}
        for value in [item, {**item, 'product': 'Базовый', 'price': '1 ₽'}]:
            self.analysis['reader']['offers'] = [value]
            self.assertEqual(self.checked()['reader']['offers'], [])

    def test_new_analysis_cannot_silently_omit_retained_prices_from_matrix(self):
        self.analysis['reader']['offers'] = []
        checked = self.checked(require_reader=True)
        self.assertTrue(checked['_quality']['requires_decision'])
        self.assertTrue(any(r['section'] == 'reader.offers' for r in checked['_quality']['rejected']))

    def test_reader_omits_failed_capture_spam_and_keeps_source_specific_caveat(self):
        self.evidence['visuals'] = {'items': [{'status': 'gap', 'reason': 'bounded_visual_scope_limit'}] * 19}
        checked = self.checked()
        _, blocks = rich_report.blocks_for(checked, self.evidence)
        text = json.dumps(blocks, ensure_ascii=False)
        self.assertNotIn('bounded_visual_scope_limit', text)
        self.assertEqual(text.count('записей о недоступности 19'), 1)
        self.assertIn('применимость к покупателю не установлены', text)
        self.assertIn('Альтернативное объяснение', text)

    def test_actions_precede_the_detail_appendix_and_manifest_is_json_stable(self):
        self.analysis['site'] = [copy.deepcopy(self.claim)]
        self.analysis['site'][0]['text'] = self.claim['text']
        checked = self.checked()
        _, blocks = rich_report.blocks_for(checked, self.evidence)
        headings = [b['text'] for b in blocks if b.get('heading')]
        self.assertLess(headings.index('Предлагаемые проверки и критерии решения'), headings.index('Что ограничивает решения'))
        _, manifest = rich_report.build_docx('Synthetic reader', blocks, lambda _: None)
        self.assertEqual(json.loads(json.dumps(manifest)), manifest)

    def test_empty_reader_does_not_fabricate_ready_decisions_or_experiments(self):
        self.analysis['reader'] = {'version': reader_report.VERSION, 'conclusions': [], 'offers': [], 'experiments': []}
        _, blocks = rich_report.blocks_for(self.checked(), self.evidence)
        text = json.dumps(blocks, ensure_ascii=False)
        self.assertIn('Обоснованные выводы и решения пока не подготовлены', text)
        self.assertIn('Подготовленных экспериментов недостаточно', text)

    def test_hypothesis_only_section_is_not_marked_researched(self):
        states = dict(research_checklist({'reputation': [{'claim_type': 'hypothesis'}]}))
        self.assertIn('только гипотезы', states['Отзывы и причины выбора'])

    def test_comparison_uses_exact_same_month_and_handles_zero_without_infinity(self):
        dataset = {'provider': 'wordstat', 'rows': [[f'{y}-{m:02}-01', 100 * (y - 2024) + m]
                    for y in (2025, 2026) for m in range(1, 13)]}
        original = copy.deepcopy(dataset)
        rows = reader_report.year_comparisons(dataset)
        self.assertEqual(rows[-1]['previous_month'], '2025-12-01')
        self.assertAlmostEqual(rows[-1]['change_percent'], (212 / 112 - 1) * 100)
        self.assertEqual(dataset, original)
        dataset['rows'][11][1] = 0
        self.assertIsNone(reader_report.year_comparisons(dataset)[-1]['change_percent'])
        self.assertEqual(reader_report.year_comparisons({'provider': 'wordstat', 'rows': dataset['rows'][:12]}), [])
        self.assertEqual(reader_report.year_comparisons({'provider': 'other', 'rows': []}), [])


class ReaderPublicationTests(Harness):
    def test_new_reader_survives_actual_docx_protocol_publication_without_new_collection(self):
        checked = legacy_analysis(self.evidence)
        checked['reader'] = reader()
        checked = quality.review_analysis(checked, self.evidence, require_reader=True)
        self.assertFalse(checked['_quality']['requires_decision'])
        self.store.save_checkpoint(self.job, 'collect', self.evidence)
        self.store.save_checkpoint(self.job, 'analyze', checked)
        with patch('reader_report.blocks_for', wraps=reader_report.blocks_for) as layout:
            payload = rich_report.render(self.store, self.job, checked, self.evidence)
            self.assertTrue(layout.called)
        self.store.save_checkpoint(self.job, 'render', payload)
        from rich_protocol import GoogleProtocol
        self.publish(GoogleProtocol(), payload)
        self.assertIn('Почему этот тест.', '\n'.join(payload['manifest']['paragraphs']))


if __name__ == '__main__':
    unittest.main()
