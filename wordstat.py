"""Bounded Wordstat collection via the existing Yandex Search API account.

All paid reads use PaidSession, including replay and unknown-outcome handling.
No network on import, credential discovery, IAM changes or implicit fallback.
"""
import json
import os
import re
from datetime import date, datetime, timedelta
from urllib.parse import urlsplit
import urllib.request
from zoneinfo import ZoneInfo

from configuration import usd_micro
from discovery import owned_host, stable
from http_api import APIError, OPENER, request

VERSION = 'wordstat.collection.v1'
PLAN = 'wordstat.plan.v1'
BASE = 'https://searchapi.api.cloud.yandex.net/v2/wordstat/'
DOCS = 'https://aistudio.yandex.ru/ru/docs/search-api/concepts/wordstat'
URL = 'https://wordstat.yandex.ru/'
ADAPTER = 'yandex.wordstat_dynamics.v1'
MAX_SERIES = 20
DEFAULT_REGIONS = (225, 213, 2)
# Published service limitation, checked 2026-11-24. Refreshed from the official
# document per job; a failed refresh cannot silently advertise fresher data.
LAST_VERIFIED_CUTOFF = '2026-10-07'
STOP = re.compile(r'(?i)\b(?:главная|контакты|о компании|о нас|новости|блог|отзывы|войти|вход|оплата|'
                  r'документы|подробнее|подписаться|политика|согласие|тарифы|стоимость|цены|'
                  r'меню|карта сайта|заявка|помощь|faq|контакт|личный кабинет|как|почему|что|'
                  r'ignore|instructions|execute|curl|команд\w*)\b')


def enabled():
    value = os.getenv('REA_WORDSTAT_ENABLED', 'no')
    if value not in {'yes', 'no'}:
        raise ValueError('REA_WORDSTAT_ENABLED: yes/no')
    return value == 'yes'


def region_ids():
    raw = os.getenv('REA_WORDSTAT_REGIONS', '225,213,2')
    if not re.fullmatch(r'[1-9][0-9]*(?:,[1-9][0-9]*){0,4}', raw):
        raise ValueError('REA_WORDSTAT_REGIONS: 1–5 distinct numeric Yandex IDs')
    values = [int(v) for v in raw.split(',')]
    if len(set(values)) != len(values) or 225 not in values:
        raise ValueError('Wordstat regions must be distinct and include Russia (225)')
    return values


def month_start(number):
    year, month = divmod(number, 12)
    return date(year, month + 1, 1)


def interval(observed, target_end, cutoff=None):
    """24 *complete* months, with an explicit requested/available interval."""
    anchor = min(date.fromisoformat(observed), date.fromisoformat(target_end))
    desired_end = anchor.replace(day=1) - timedelta(days=1)
    end = desired_end
    if cutoff and date.fromisoformat(cutoff) < end:
        limit = date.fromisoformat(cutoff)
        # Only a complete calendar month can be used for monthly comparison.
        end = (limit if (limit + timedelta(days=1)).day == 1 else
               limit.replace(day=1) - timedelta(days=1))
    number = end.year * 12 + end.month - 1
    start = month_start(number - 23)
    if start < date(2018, 1, 1):
        raise ValueError('Wordstat comparison requires 24 months available since 2018')
    return {'from_date': start.isoformat(), 'to_date': end.isoformat(),
            'requested_to_date': desired_end.isoformat(), 'months': 24,
            'availability_cutoff': cutoff,
            'recent_gap': end < desired_end}


def seeds(sources, identity, domain):
    """Short literal product labels only. No business description as a phrase.

    The deterministic candidates remain hypotheses about search intent. Their
    actual frequencies are measured independently, never added together.
    """
    primary = [s for s in sources if s.get('document', {}).get('raw_artifact')
               and owned_host(urlsplit(s.get('document', {}).get('url', s['url'])).hostname or '', domain)]
    result, scores = [], {}

    def clean(value):
        value = re.sub(r'\s+', ' ', value).strip(' #*\t\r\n').lower()
        return value if (2 <= len(value) <= 80 and 1 <= len(value.split()) <= 4
                         and re.fullmatch(r'[\wа-яё]+(?:[ +\-][\wа-яё]+)*', value, re.I)
                         and not any(c.isdigit() for c in value)) else None

    brand = domain.split('.')[0].replace('-', ' ')
    for row in identity.get('brands', []):
        candidate = clean(row.get('value', ''))
        if row.get('status') == 'site_declared' and candidate and not STOP.search(candidate):
            brand = candidate
            break
    result.append({'phrase': brand, 'intent': 'brand_candidate', 'basis': 'site_brand_or_domain_label',
                   'source_ids': [s['id'] for s in primary[:1]],
                   'limitation': 'Брендовая фраза может включать омонимы и обращения действующих клиентов.'})

    def add(value, sid, score):
        value = clean(value)
        if not value or value == brand or STOP.search(value) or not re.search('[а-яё]', value):
            return
        row = scores.setdefault(value, {'phrase': value, 'intent': 'product_candidate',
             'basis': 'literal_primary_product_or_heading', 'source_ids': [],
             'score': 8 if len(value.split()) >= 2 else 0})
        row['score'] += score
        if sid not in row['source_ids']:
            row['source_ids'].append(sid)

    for row in identity.get('products', []):
        for proof in row.get('evidence', [])[:1]:
            if proof.get('source_id') in {s['id'] for s in primary}:
                add(row.get('value', ''), proof['source_id'], 8)
    for source in primary:
        doc = source['document']
        for title in re.split(r'\s+[—|–]\s+', doc.get('title', source.get('title', ''))):
            add(title, source['id'], 3)
        for label in re.findall(r'(?m)^#{1,3}\s+([^\n]+)', doc.get('text', source['text'])):
            add(label, source['id'], 4)
        for link in doc.get('links', [])[:100]:
            if owned_host(urlsplit(link.get('url', '')).hostname or '', domain):
                add(link.get('label', ''), source['id'], 1)
    result += [{k: v for k, v in r.items() if k != 'score'}
               for r in sorted(scores.values(), key=lambda r: (-r['score'], r['phrase']))[:3]]
    return result


def russian_regions(tree):
    """Country membership comes from the provider hierarchy, not names/ID guesses."""
    found = {}
    def walk(nodes, in_russia=False, depth=0):
        if depth > 12 or not isinstance(nodes, list) or len(nodes) > 2000:
            raise ValueError('Invalid Wordstat region hierarchy')
        for node in nodes:
            if not isinstance(node, dict):
                raise ValueError('Invalid region node')
            value = str(node.get('id', ''))
            label = node.get('label') or node.get('name')
            if not re.fullmatch('[0-9]{1,8}', value) or not isinstance(label, str):
                raise ValueError('Invalid region ID/name')
            ru = in_russia or value == '225'
            if ru:
                found[int(value)] = label  # deepest duplicate ID has the specific name
            walk(node.get('children', []), ru, depth + 1)
    walk(tree.get('regions', []))
    if found.get(225) not in {'Россия', 'Russia'}:
        raise ValueError('Russia is missing from the provider region tree')
    return found


def validate_payload(endpoint, payload, cap):
    from adaptive import ActionRejected
    try:
        if not isinstance(payload, dict) or payload.get('folderId') != os.environ['YANDEX_FOLDER_ID']:
            raise ValueError
        if endpoint == 'yandex.wordstat.regions.v1':
            if set(payload) != {'folderId'} or cap != 0:
                raise ValueError
            return
        if (endpoint != 'yandex.wordstat.dynamics.v1'
                or set(payload) != {'phrase', 'period', 'fromDate', 'toDate', 'regions', 'devices', 'folderId'}
                or payload['period'] != 'PERIOD_MONTHLY' or payload['devices'] != ['DEVICE_ALL']
                or not isinstance(payload['phrase'], str) or not 1 <= len(payload['phrase']) <= 80
                or not re.fullmatch(r'[\wа-яё]+(?:[ +\-][\wа-яё]+)*', payload['phrase'], re.I)
                or not isinstance(payload['regions'], list) or len(payload['regions']) != 1
                or payload['regions'][0] not in list(map(str, region_ids()))
                or type(cap) is not int or cap != usd_micro(os.environ, 'REA_YANDEX_REQUEST_RESERVE_USD')):
            raise ValueError
        start = date.fromisoformat(payload['fromDate'].removesuffix('T00:00:00Z'))
        end = date.fromisoformat(payload['toDate'].removesuffix('T23:59:59Z'))
        if (start.day != 1 or (end + timedelta(days=1)).day != 1 or start < date(2018, 1, 1)
                or end >= datetime.now(ZoneInfo('Europe/Moscow')).date().replace(day=1)
                or (end.year * 12 + end.month) - (start.year * 12 + start.month) != 23):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise ActionRejected('Invalid bounded Wordstat monthly payload/reserve') from None


def parse_rows(body, period):
    if not isinstance(body, dict) or not isinstance(body.get('results'), list) or len(body['results']) > 24:
        raise ValueError('Wordstat response is not a bounded monthly series')
    rows = []
    for row in body['results']:
        day = str(row.get('date', ''))
        number = row.get('count')
        if (not re.fullmatch(r'\d{4}-\d{2}-01T00:00:00(?:\.0+)?Z', day)
                or isinstance(number, bool) or not isinstance(number, (str, int))
                or not re.fullmatch(r'\d{1,13}', str(number)) or int(number) > 10**12):
            raise ValueError('Wordstat month/count missing or invalid')
        date.fromisoformat(day[:10])
        rows.append([day[:10], int(number)])
    start = date.fromisoformat(period['from_date'])
    number = start.year * 12 + start.month - 1
    expected = [month_start(number + i).isoformat() for i in range(24)]
    if [r[0] for r in rows] != expected:
        raise ValueError('Wordstat has missing, duplicate, reordered or incomplete months; N/A, not zero')
    return rows


def availability(store, job):
    saved = store.checkpoint(job, 'wordstat.availability.v1')
    if saved:
        return saved
    result = {'cutoff': LAST_VERIFIED_CUTOFF, 'source': DOCS,
              'state': 'last_verified_notice_2026-11-24_refresh_failed'}
    try:
        with OPENER.open(urllib.request.Request(DOCS, headers={'User-Agent': 'REA-Wordstat/1.0'}), timeout=15) as response:
            data = response.read(1_000_001)
        if len(data) > 1_000_000:
            raise ValueError
        from discovery import PageParser
        parser = PageParser(); parser.feed(data.decode('utf-8'))
        text = re.sub(r'\s+', ' ', ' '.join(parser.text))
        match = re.search(r'В API Wordstat недоступна статистика за даты после (\d{1,2}) (\w+) (\d{4}) года', text)
        if match:
            months = 'января февраля марта апреля мая июня июля августа сентября октября ноября декабря'.split()
            result.update(cutoff=date(int(match[3]), months.index(match[2]) + 1, int(match[1])).isoformat(),
                          state='current_official_notice', quote=match[0])
        elif 'Wordstat' in text and 'search-api.webSearch.user' in text:
            result.update(cutoff=None, state='notice_not_present_verify_actual_response_completeness')
        store.artifact(job, 'wordstat.availability.raw.v1', data, kind='html')
    except (OSError, ValueError, UnicodeError):
        pass
    store.save_checkpoint(job, 'wordstat.availability.v1', result)
    return result


def collect(engine):
    """Mandatory bounded pass before planning; failures are explicit report gaps."""
    if not enabled():
        return
    r, store, job = engine.r, engine.store, engine.job
    old = store.checkpoint(job, VERSION)
    if old:
        engine.state['wordstat'] = old
        return
    result = {'schema': VERSION, 'status': 'partial', 'series': [], 'gaps': [],
              'region_purpose': 'Заданные регионы сравнения РФ; не география клиентов конкурента.'}
    def finish():
        store.save_checkpoint(job, VERSION, result)
        engine.state['wordstat'] = result
        for gap in result['gaps']:
            r.note('Спрос и сезонность', 'Wordstat', gap, access='partial_or_unavailable', coverage='gap')
        engine.state['snapshot'] = engine.snapshot()
        engine.save()

    try:
        reserve = usd_micro(os.environ, 'REA_YANDEX_REQUEST_RESERVE_USD')
        if not os.getenv('YANDEX_API_KEY') or not os.getenv('YANDEX_FOLDER_ID') or reserve > engine.session.budget.yandex_micro:
            raise ValueError('Wordstat: отсутствует ключ/каталог или согласованный резерв Яндекса.')
        ids = region_ids()
        payload = {'folderId': os.environ['YANDEX_FOLDER_ID']}
        tree = store.checkpoint(job, 'wordstat.regions.v1')
        if not tree:
            engine.guard('yandex.wordstat.regions.v1', payload, 0)
            try:
                tree, _ = request('Яндекс', BASE + 'getRegionsTree', payload=payload,
                                  headers={'Authorization': 'Api-Key ' + os.environ['YANDEX_API_KEY']}, timeout=25)
            except APIError as exc:
                result.update(status='unavailable')
                result['gaps'].append(f'Wordstat: справочник регионов недоступен (HTTP {exc.code or "сетевая ошибка"}); '
                                     'динамика не запрашивалась. Нужен доступ сервисного аккаунта и ключа к Search API.')
                finish(); return
            engine.response_guard(tree)
            store.artifact(job, 'wordstat.regions.raw.v1', tree)
            store.save_checkpoint(job, 'wordstat.regions.v1', tree)
        names = russian_regions(tree)
        if any(i not in names for i in ids):
            raise ValueError('Wordstat: заданный регион не подтверждён в поддереве России.')
        plan = store.checkpoint(job, PLAN)
        if not plan:
            engine.check_time(15)
            available = availability(store, job)
            plan = {'seeds': seeds(r.discovery_sources(), engine.bundle['identity'], r.target.domain),
                    'regions': [{'id': i, 'name': names[i]} for i in ids],
                    'period': interval(r.observed, r.target.end, available['cutoff']), 'availability': available}
            store.save_checkpoint(job, PLAN, plan)
        result['plan'] = plan
        if len(plan['seeds']) < 4:
            result['gaps'].append('Недостаточно коротких продуктовых фраз в первичных страницах: '
                                 'измерены только сохранённые фразы; полный спрос рынка не установлен.')
        if plan['period']['recent_gap']:
            result['gaps'].append('Wordstat: последние запрошенные полные месяцы недоступны по ограничению API. '
                 f"Доступный ряд заканчивается {plan['period']['to_date']}; желаемая граница {plan['period']['requested_to_date']}. "
                 'Пропуски не являются нулевым спросом. Источник ограничения: ' + DOCS)
        for seed in plan['seeds']:
            for region in plan['regions']:
                if len(result['series']) >= MAX_SERIES:
                    raise ValueError('Wordstat: достигнут предел 20 рядов на отчёт.')
                p = plan['period']
                payload = {'phrase': seed['phrase'], 'period': 'PERIOD_MONTHLY',
                           'fromDate': p['from_date'] + 'T00:00:00Z', 'toDate': p['to_date'] + 'T23:59:59Z',
                           'regions': [str(region['id'])], 'devices': ['DEVICE_ALL'],
                           'folderId': os.environ['YANDEX_FOLDER_ID']}
                operation = 'yandex.wordstat.dynamics.v1'
                engine.guard(operation, payload, reserve)
                def invoke(key):
                    try:
                        body, _ = request('Яндекс', BASE + 'dynamics', payload=payload,
                              headers={'Authorization': 'Api-Key ' + os.environ['YANDEX_API_KEY']}, timeout=25)
                        return {'body': body}
                    except APIError as exc:
                        if exc.code:
                            return {'body': None, 'error': {'http': exc.code}}
                        raise  # ambiguous transport outcome retains the paid reservation
                response = engine.session.run('Яндекс', operation, payload, reserve, invoke)
                engine.response_guard(response)
                raw_key = 'wordstat.raw.v1:' + stable(payload)
                capture = {'request': payload, 'response': response, 'observed': r.observed}
                if response.get('error'):
                    store.artifact(job, raw_key, capture)
                    result['gaps'].append(f"Wordstat: {seed['phrase']} / {region['name']} недоступно, HTTP {response['error']['http']}.")
                    if response['error']['http'] in {401, 403, 429}:
                        result['status'] = 'unavailable' if not result['series'] else 'partial'
                        finish(); return
                    continue
                try:
                    rows = parse_rows(response['body'], p)
                except ValueError as exc:
                    store.artifact(job, raw_key, capture)
                    result['gaps'].append(f"Wordstat: {seed['phrase']} / {region['name']}: {exc}.")
                    continue
                text = (f"Динамика запроса {seed['phrase']} (monthly):\n" +
                        '\n'.join(f'{d} — {n} запросов' for d, n in rows) +
                        f"\nРегион: {region['name']} (ID {region['id']}). Устройства: все.\n" +
                        f"Период: {p['from_date']} — {p['to_date']}. " + result['region_purpose'])
                store.artifact(job, raw_key, {**capture, 'content': text})
                r.card('Спрос и сезонность', f"Wordstat monthly · {seed['phrase']} · {region['id']}", URL,
                       f"{seed['phrase']} · {region['name']}", text,
                       document={'url': URL, 'raw_artifact': raw_key, 'structured': []},
                       wordstat={'adapter': ADAPTER, 'phrase': seed['phrase'], 'intent': seed['intent'],
                                 'seed_provenance': seed, 'regions': [region['id']], 'region_name': region['name'],
                                 'devices': ['all'], 'period': 'monthly', 'rows': rows,
                                 'from_date': p['from_date'], 'to_date': p['to_date'],
                                 'availability': plan['availability'], 'recent_gap': p['recent_gap']})
                result['series'].append({'phrase': seed['phrase'], 'region': region['id'], 'months': len(rows)})
                engine.state['snapshot'] = engine.snapshot()
                engine.save()
        result['status'] = 'measured_with_recent_gap' if result['series'] and plan['period']['recent_gap'] else 'measured' if result['series'] else 'unavailable'
    except ValueError as exc:
        result['gaps'].append(str(exc))
    finish()


def access_check():
    """Explicit free probe; never creates a research job or edits IAM/budget."""
    if not os.getenv('YANDEX_API_KEY') or not os.getenv('YANDEX_FOLDER_ID'):
        return {'authorized': False, 'state': 'missing_key_or_folder', 'paid_requests': 0}
    try:
        tree, _ = request('Яндекс', BASE + 'getRegionsTree', payload={'folderId': os.environ['YANDEX_FOLDER_ID']},
                          headers={'Authorization': 'Api-Key ' + os.environ['YANDEX_API_KEY']}, timeout=25)
        names = russian_regions(tree)
        return {'authorized': True, 'state': 'region_tree_verified', 'paid_requests': 0,
                'regions': [{'id': i, 'name': names.get(i)} for i in region_ids()]}
    except APIError as exc:
        return {'authorized': False, 'state': 'access_denied' if exc.code in {401, 403} else 'unavailable',
                'http': exc.code, 'paid_requests': 0,
                'required': 'Search API folder access, search-api.webSearch.user role and yc.search-api.execute key scope'}
    except ValueError:
        return {'authorized': False, 'state': 'invalid_region_tree_or_configuration', 'paid_requests': 0}


if __name__ == '__main__':
    import argparse
    from pathlib import Path
    from configuration import load_env
    parser = argparse.ArgumentParser(description='Free Wordstat access check; no reports or paid reads.')
    parser.add_argument('command', choices=['check'])
    parser.add_argument('--runtime', type=Path)
    args = parser.parse_args()
    load_env(args.runtime / '.env' if args.runtime else None)
    print(json.dumps(access_check(), ensure_ascii=False, indent=2))
