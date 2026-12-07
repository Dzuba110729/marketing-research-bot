"""Evidence hygiene and mandatory research questions. No network or market-size guesses."""
import re
import json
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

VERSION = 'rf-review.v1'
SECTIONS = {
    'segments': 'Сегменты и доступность предложения',
    'pricing': 'Тарифы и условия оплаты',
    'demand': 'Региональный спрос и сезонность',
    'comparison': 'Сопоставимость конкурентных предложений',
    'reputation': 'Отзывы и причины выбора',
    'compliance': 'Проверка условий продвижения в России',
}
QUESTIONS = {
    'segments': 'Разделить продукт, класс или категорию клиента, регион, регистрацию, наличие мест и ограничения. Контекст предложения не определяет доли клиентов.',
    'pricing': 'Проверить прайс и сноски: состав тарифа, валюта, полная сумма, период оплаты и доступа, доплаты, скидки, дедлайны и противоречия страниц. Текущий снимок не восстанавливает прошлые цены.',
    'demand': 'Вордстат: брендовые и небрендовые потребности по регионам за 12–24 месяца, сравнение одинаковых месяцев. Запросы не равны посетителям; вкладка регионов за 30 дней не является историей полугодия.',
    'comparison': 'Сравнивать одинаковый продукт и объём сопровождения: полный период, услуги, аттестация или аналогичный обязательный результат, пробный доступ, доплаты, оплата и возвраты. Не назначать конкурентов по совпадению названия.',
    'reputation': 'Проверить принадлежность карточек и датированные отзывы, причины выбора и отказа, ответы компании, размер и смещение выборки. Собственные отзывы компании не представляют весь рынок.',
    'compliance': 'Перед будущей закупкой сверить правовой статус площадки на дату кампании, маркировку erid и ОРД/ЕРИР, роли по рекламным отчислениям, данные и согласия, локализацию, проверяемость лицензий и обещаний. Это план проверки, а не вывод о нарушении конкурента. Переходный период не равен отмене запрета; нормы не фиксируются навсегда в шаблоне.',
}


def canonical_url(url):
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if not k.lower().startswith('utm_') and k.lower() not in {'roistat_visit', 'yclid', 'gclid', 'fbclid'}]
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower().removeprefix('www.'),
                       parts.path.rstrip('/') or '/', urlencode(sorted(query)), ''))


def source_audit(evidence):
    """Keep immutable cards, but never count copies/loading screens as channel coverage."""
    result, groups = {}, {}
    target = evidence.get('target', {}).get('domain')
    for source in evidence.get('sources', []):
        text = re.sub(r'<[^>]+>', ' ', source.get('text', ''))
        words = ' '.join(text.split())
        loading = bool(len(words) < 180 and re.search(r'загружается|loading|access denied|captcha|войдите|sign in', words, re.I))
        channel = source.get('channel', '')
        parts = urlsplit(source['url'])
        review_page = bool(re.search(r'yandex\.[^/]+/maps|2gis\.|otzovik\.|irecommend\.|/reviews?\b|/otzyv|/otziv|/kontakty|/contacts?', source['url'], re.I))
        topical = channel != 'Карты и отзывы' or review_page
        final_host = urlsplit(source.get('document', {}).get('url', source['url'])).hostname or ''
        owned = bool(target and (final_host == target or final_host.endswith('.' + target)))
        related = (not target or owned or target in source.get('text', '')
                   or bool(source.get('metric_semantics')) or bool(source.get('wordstat'))
                   or channel in {'Сравнение предложений', 'Условия продвижения РФ', 'Методика измерения', 'Спрос и сезонность'}
                   or any((urlsplit(link.get('url', '')).hostname or '').removeprefix('www.') == target
                          for link in source.get('document', {}).get('links', []))
                   or any(p.get('affiliation') == 'official_supported' and p.get('url') == canonical_url(source['url']).rstrip('/')
                          for p in evidence.get('identity', {}).get('properties', [])))
        seo_case = bool(re.search(r'кейс|case', source.get('title', '') + ' ' + words[:300], re.I)
                        and re.search(r'SEO|поисков\w*\s+трафик', source.get('title', '') + ' ' + words[:300], re.I))
        topical = topical and related and not (channel == 'Реклама' and seo_case)
        # Explicit contact pages count as address evidence, never as read reviews.
        key = canonical_url(source['url'])
        dataset = source.get('wordstat')
        dedup_key = key + ('#' + json.dumps({k: dataset.get(k) for k in ('phrase', 'regions', 'period')}, sort_keys=True, ensure_ascii=False)
                           if isinstance(dataset, dict) else '')
        original = bool(source.get('document', {}).get('raw_artifact')) and not loading
        result[source['id']] = {'canonical_url': key, 'dedup_key': dedup_key, 'loading': loading, 'topical': topical,
                                'original': original, 'duplicate_of': None, 'seo_case': seo_case,
                                'reason': 'Экран загрузки или доступа' if loading else
                                'Связь с исследуемым доменом не подтверждена; кандидат не засчитывается в охват' if not related else
                                'SEO-кейс; не подтверждает рекламное размещение' if channel == 'Реклама' and seo_case else
                                'Не подтверждает карты или отзывы; нужна проверка назначения источника' if not topical else ''}
        groups.setdefault(dedup_key, []).append(source)
    for group in groups.values():
        preferred = max(group, key=lambda s: (result[s['id']]['original'], result[s['id']]['topical'], len(s.get('text', ''))))
        for source in group:
            if source['id'] != preferred['id']:
                result[source['id']]['duplicate_of'] = preferred['id']
    return result


def channel_sources(evidence, channel):
    audit = source_audit(evidence)
    channels = {'Сайт'} if channel == 'Идентичность' else {channel}
    rows = [s for s in evidence.get('sources', [])
            if ((s.get('channel') in channels and audit[s['id']]['topical'])
                or (channel == 'SEO' and audit[s['id']]['seo_case'] and audit[s['id']]['original']))
            and not audit[s['id']]['loading']]
    # A URL can legitimately support different questions; deduplicate within a channel.
    unique = {}
    for source in rows:
        key = audit[source['id']]['dedup_key']
        if key not in unique or audit[source['id']]['original']:
            unique[key] = source
    return list(unique.values())


def offer_contexts(sources, domain):
    """Russian education signals identify the offer context, never customer geography."""
    from discovery import host, owned_host
    proofs = []
    for source in sources:
        doc = source.get('document', {})
        if not doc.get('raw_artifact') or not owned_host(host(doc.get('url', source['url'])), domain):
            continue
        text = source.get('text', '') + '\n' + '\n'.join(doc.get('statements', []))
        match = re.search(r'[^\n.!?]{0,90}(?:ФГОС|подготовк\w*\s+к\s+(?:ОГЭ|ЕГЭ)|субсиди\w*\s+Правительства\s+Москвы|аттестат\w*\s+(?:РФ|государственного\s+образца))[^\n.!?]{0,90}', text, re.I)
        if match:
            proofs.append({'source_id': source['id'], 'quote': match.group().strip(), 'observed': source['observed']})
    return [{'value': 'RU', 'status': 'offer_context_only', 'evidence': proofs,
             'limitation': 'Российский контекст предложения; распределение клиентов и основной рынок не установлены.'}] if proofs else []


def excerpt(text, limit=1600):
    """Select actual contiguous content near offers instead of repeatedly sending menus."""
    if len(text) <= limit:
        return text
    signals = re.compile(r'(?im)^\s*(?:#{1,4}\s*)?(?:стоимость|цены|тарифы|с\s+1\s+сентября|закончились места|plans?\b|pricing\b)|\d[\d\s]*(?:₽|руб\.|\$|€)|datePublished')
    match = signals.search(text)
    start = max(0, match.start() - 120) if match else 0
    start = min(start, max(0, len(text) - limit))
    return text[start:start + limit]


def research_checklist(analysis):
    result = []
    for key, label in SECTIONS.items():
        entries = analysis.get(key, [])
        if any(c.get('claim_type') in {'observation', 'event', 'estimate'} for c in entries):
            state = 'Есть подтверждённые фрагменты; полнота проверки не установлена. '
        elif entries:
            state = 'Есть только гипотезы; проверенных наблюдений недостаточно. '
        else:
            state = 'Не исследовано в достаточной мере. '
        result.append((label, state + QUESTIONS[key]))
    return result


def wordstat_datasets(evidence):
    """Only retained adapter responses with declared phrase, region and exact rows."""
    result = []
    for source in evidence.get('sources', []):
        measure = source.get('wordstat', {})
        if (measure.get('adapter') not in {'lidfly.wordstat_dynamics', 'yandex.wordstat_dynamics.v1'} or not source.get('document', {}).get('raw_artifact')
                or not isinstance(measure.get('phrase'), str) or not measure.get('phrase')
                or not isinstance(measure.get('regions'), list) or not measure['regions']
                or any(type(r) is not int or r <= 0 for r in measure['regions'])
                or measure.get('period') != 'monthly'):
            continue
        if f"Динамика запроса {measure['phrase']} (monthly):" not in source.get('text', ''):
            continue
        rows = measure.get('rows', [])
        from publication_dates import day
        if not isinstance(rows, list) or len(rows) < 12 or len(rows) > 120:
            continue
        if any(not isinstance(r, list) or len(r) != 2 or not day(r[0]) or not r[0].endswith('-01')
               or type(r[1]) is not int or r[1] < 0 or r[1] > 10**12 for r in rows):
            continue
        if [r[0] for r in rows] != sorted({r[0] for r in rows}):
            continue
        from datetime import date
        months = [date.fromisoformat(r[0]).year * 12 + date.fromisoformat(r[0]).month for r in rows]
        if any(b - a != 1 for a, b in zip(months, months[1:])):
            continue
        normalized = ' '.join(source['text'].split())
        if any(not re.search(re.escape(d) + r'\s*—\s*' + r'\s*'.join(map(re.escape, str(n))) + r'\s+запросов', normalized)
               for d, n in rows):
            continue
        result.append({'provider': 'wordstat', 'source': source['id'], 'temporal': True,
                       'market': measure.get('region_name') or str(measure['regions']), 'language': 'ru',
                       'measured_at': source['observed'], 'phrase': measure['phrase'], 'rows': rows,
                       'unit': 'поисковых запросов в календарный месяц',
                       'limitations': 'Вордстат, указанная фраза без операторов точного соответствия и выбранный регион. Запросы не равны уникальным пользователям, трафику сайта или продажам; брендовая аббревиатура может включать омонимы. Регионы и пересекающиеся фразы не складываются.' +
                       (' Последние месяцы недоступны по ограничению API; ряд заканчивается ' + rows[-1][0][:7] + '. Пропуски не являются нулём.' if measure.get('recent_gap') else '')})
    return result
