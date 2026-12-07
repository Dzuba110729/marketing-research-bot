"""Explicitly synthetic evidence for rich report QA; no paid/live source."""
import copy
import json
from pathlib import Path

from durable import digest
from quality import entry, review_analysis
from report import SECTIONS

HTML = (Path(__file__).parent / 'fixtures/visual-page.html').read_text()
QUOTE = 'Plans start from $19 per month, billed annually. Taxes are not included. Available only in Germany.'
RUSSIAN = 'По заявлению компании, тарифы стоят от $19 в месяц при годовой оплате. Налоги не включены. Доступно только в Германии.'


def translated(text=RUSSIAN, quote=QUOTE, sid='S001'):
    c = entry(text, [sid], kind='observation', citations=[{'source': sid, 'quote': quote}],
              limitations=['Текущий снимок синтетического источника; заявление не проверено независимо.'])
    c['attribution'] = {'mode': 'translation', 'language': 'en', 'qualifiers': [
        {'quote': 'from', 'rendering': 'от'}, {'quote': 'per month', 'rendering': 'в месяц'},
        {'quote': 'billed annually', 'rendering': 'при годовой оплате'},
        {'quote': 'not included', 'rendering': 'не включены'}, {'quote': 'only in Germany', 'rendering': 'только в Германии'}]}
    return c


def seed(store, job):
    sources = []
    def source(sid, channel, text, url, structured=()):
        key = 'fixture.raw:' + digest(text)
        store.artifact(job, key, {'content': text, 'fixture': True})
        row = {'id': sid, 'channel': channel, 'text': text, 'url': url, 'title': 'SYNTHETIC FIXTURE ' + channel,
               'observed': '2026-11-18', 'kind': 'original_page_fixture', 'market': 'DE',
               'document': {'raw_artifact': key, 'url': url, 'structured': list(structured)}}
        store.source(job, row); sources.append(row)
    source('S001', 'Сайт', QUOTE, 'https://example.com/plans')
    event = 'Product launch announced on 2026-08-12. The publisher describes a team workspace.'
    source('S002', 'Медиа и ссылки', event, 'https://example.com/launch', [{'@type': 'Article', 'datePublished': '2026-08-12'}])
    social = 'SYNTHETIC FIXTURE post describes a product demo and links to the plans page.'
    source('S003', 'Telegram', social, 'https://t.me/fictional_fixture/12')
    metrics = {'id': 'S004', 'channel': 'SEO', 'text': json.dumps([{'keyword': 'team cloud', 'monthly_volume': 120}, {'keyword': 'cloud plans', 'monthly_volume': 80}]),
               'url': 'https://example.com/', 'observed': '2026-11-18', 'title': 'SYNTHETIC FIXTURE regional estimates', 'kind': 'estimated_keyword_fixture',
               'market': 'DE', 'language': 'de', 'location_code': 2276, 'metric_semantics': 'provider_estimate_current_not_analytics',
               'paid_operation': 'dataforseo.google.domain.ranked_keywords', 'provider_updated_at': '2026-11-01',
               'keyword_metrics': [{'keyword': 'team cloud', 'monthly_volume': 120}, {'keyword': 'cloud plans', 'monthly_volume': 80}]}
    store.source(job, metrics); sources.append(metrics)
    evidence = {'fixture': True, 'collection_schema': 'collection.adaptive.v2',
                'target': {'domain': 'example.com', 'url': 'https://example.com/', 'start': '2026-05-18', 'end': '2026-11-18'},
                'observed': '2026-11-18', 'sources': sources,
                'identity': {'markets': [{'value': 'DE', 'evidence': ['S001']}], 'properties': []},
                'research_plan': {'tasks': [{'id': 'task'+str(i), 'channel': channel, 'relevance': 'relevant', 'priority': 1, 'market': 'DE'}
                    for i, channel in enumerate(['Сайт', 'Медиа и ссылки', 'Telegram', 'SEO'])]},
                'coverage': [{'channel': s['channel'], 'scope': 'DE · SYNTHETIC FIXTURE', 'status': 'partial_current_sample_fixture'} for s in sources],
                'coverage_gaps': [{'task_id': 'task3', 'reasons': ['Нет временного ряда; значения синтетические.']}],
                'treg_calls': [], 'adaptive': {'generation': 0, 'stop_reason': None}, 'evidence_metadata': {}}
    return evidence


def analysis(evidence):
    result = {k: [] for k in SECTIONS}
    result['summary'] = [translated()]
    result['site'] = [translated()]
    source = evidence['sources'][1]
    result['timeline'] = [entry(source['text'], ['S002'], kind='event', when='2026-08-12',
                                citations=[{'source': 'S002', 'quote': source['text']}], limitations=['Синтетическая дата заявлена издателем.'])]
    source = evidence['sources'][2]
    result['telegram'] = [entry(source['text'], ['S003'], kind='observation', citations=[{'source': 'S003', 'quote': source['text']}],
                                limitations=['Не подтверждает историческую частоту публикаций или принадлежность аккаунта.'])]
    result['hypotheses'] = [entry('Возможно, демонстрация продукта помогает объяснить предложение.', ['S003'], kind='hypothesis', confidence='low',
        citations=[{'source': 'S003', 'quote': source['text']}], rationale='В синтетическом сообщении есть описание демонстрации продукта.',
        alternative='Сообщение может быть справочным и не влиять на конверсию.', limitations=['Синтетическая гипотеза; влияние на рост не измерялось.'])]
    return review_analysis(result, evidence)
