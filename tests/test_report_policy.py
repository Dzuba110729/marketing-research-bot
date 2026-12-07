import copy
import unittest

import discovery
import quality
import report
from report_policy import channel_sources, excerpt, offer_contexts, source_audit, wordstat_datasets


def source(sid, url, text, channel='Сайт'):
    return {'id': sid, 'url': url, 'text': text, 'title': sid, 'channel': channel,
            'kind': 'Публичная страница', 'observed': '2026-11-24',
            'document': {'url': url, 'raw_artifact': 'retained:' + sid}}


class ReportPolicyTests(unittest.TestCase):
    def test_russian_offer_context_does_not_invent_customer_market(self):
        rows = [source('S001', 'https://school.example/price', 'Программа соответствует ФГОС.')]
        context = offer_contexts(rows, 'school.example')
        self.assertEqual(context[0]['value'], 'RU')
        self.assertEqual(context[0]['status'], 'offer_context_only')
        self.assertEqual(offer_contexts([source('S002', 'https://other.example/', 'Программа соответствует ФГОС.')], 'school.example'), [])
        self.assertEqual(offer_contexts([source('S003', 'https://school.example/', 'Москва. Русский язык. Цена 1000 ₽.')], 'school.example'), [])

    def test_loading_and_tech_stack_do_not_count_as_reviews(self):
        evidence = {'sources': [source('S001', 'https://vk.com/school', 'Загружается... Go up', 'VK'),
                    source('S002', 'https://tech.example/school', 'School tech stack', 'Карты и отзывы'),
                    source('S003', 'https://school.example/otzyvy', 'Отзывы родителей о школе', 'Карты и отзывы')]}
        self.assertEqual(channel_sources(evidence, 'VK'), [])
        self.assertEqual([s['id'] for s in channel_sources(evidence, 'Карты и отзывы')], ['S003'])
        self.assertTrue(source_audit(evidence)['S001']['loading'])

    def test_duplicate_urls_preserve_ids_but_count_once(self):
        rows = [source('S001', 'https://school.example/price?utm_source=ad', 'Стоимость обучения'),
                source('S002', 'https://school.example/price', 'Стоимость обучения подробнее')]
        unchanged = copy.deepcopy(rows)
        self.assertEqual(len(channel_sources({'sources': rows}, 'Сайт')), 1)
        self.assertEqual(rows, unchanged)
        self.assertEqual(source_audit({'sources': rows})['S001']['duplicate_of'], 'S002')

    def test_offers_beyond_navigation_survive_bounded_model_context(self):
        text = 'Меню сайта\n' * 700 + 'Стоимость обучения\n20 000 ₽ / класс\nДоступ на 15 месяцев.'
        selected = excerpt(text, 800)
        self.assertIn('20 000 ₽', selected)
        self.assertIn(selected, text)
        self.assertLessEqual(len(selected), 800)

    def test_explicit_publication_time_supports_russian_date_but_not_deadline(self):
        raw = '<article><time datetime="2026-08-12">12 августа 2026</time><p>Объявлен запуск программы.</p></article>'
        doc = discovery.parse_document('https://example.com/news/program', raw)
        row = source('S001', 'https://example.com/news/program', '12 августа 2026 объявлен запуск программы.')
        row['document'].update(doc)
        evidence = {'target': {'domain': 'example.com', 'start': '2026-05-20', 'end': '2026-11-20'},
                    'observed': '2026-11-24', 'sources': [row]}
        claim = quality.entry(row['text'], ['S001'], kind='event', when='2026-08-12',
                              citations=[{'source': 'S001', 'quote': row['text']}], limitations=['Дата заявлена издателем.'])
        quality.check_entry('timeline', claim, quality.registry(evidence), evidence)
        del row['document']['publication_times']
        with self.assertRaises(ValueError):
            quality.check_entry('timeline', claim, quality.registry(evidence), evidence)
        row['document'].update(discovery.parse_document(row['url'], '<p>Подать заявку до <time datetime="2026-08-12">12 августа 2026</time></p>'))
        self.assertEqual(quality.registry(evidence)['S001']['dates'], [])

    def test_wordstat_rows_require_exact_retained_counts_and_dimensions(self):
        rows = [[f'2026-{m:02}-01', 1000 + m] for m in range(1, 13)]
        text = 'Динамика запроса школа (monthly):\n' + '\n'.join(f'{d} — {n} запросов' for d, n in rows)
        row = source('S001', 'https://wordstat.yandex.ru/', text)
        row['wordstat'] = {'adapter': 'lidfly.wordstat_dynamics', 'phrase': 'школа', 'regions': [225], 'period': 'monthly', 'rows': rows}
        evidence = {'sources': [row]}
        self.assertEqual(len(wordstat_datasets(evidence)), 1)
        row['wordstat']['rows'][0][1] = 999
        self.assertEqual(wordstat_datasets(evidence), [])
        row['wordstat']['rows'][0][1] = 1001
        row['wordstat']['regions'] = []
        self.assertEqual(wordstat_datasets(evidence), [])

    def test_old_analysis_migrates_without_inventing_new_findings(self):
        evidence = {'target': {'domain': 'school.example', 'start': '2026-05-20', 'end': '2026-11-20'},
                    'observed': '2026-11-24', 'sources': []}
        old = {k: [] for k in report.SECTIONS if k not in {'segments', 'pricing', 'demand', 'comparison', 'reputation', 'compliance'}}
        checked = quality.review_analysis(old, evidence)
        self.assertEqual(checked['pricing'], [])
        self.assertEqual(checked['demand'], [])


if __name__ == '__main__':
    unittest.main()
