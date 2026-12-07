"""Conservative evidence gate. Exact quotations are checked; entailment is not guessed.

Attributed translations/paraphrases retain exact quotes; semantic equivalence is explicitly unverified.
Passing these checks does not establish independent truth or complete history.
"""
import copy
import re
from datetime import date

from discovery import account, host, owned_host
from durable import digest
from research import public_url
from report_policy import SECTIONS as REVIEW_SECTIONS, source_audit, channel_sources
from publication_dates import publisher_dates, dates_in_text

LIMITATION = ('Проверены фрагменты, происхождение и даты; независимая истинность и семантика '
              'интерпретаций автоматически не установлены. Текущие снимки не доказывают прошлые события.')
FIELDS = {'text', 'sources', 'date', 'claim_type', 'citations', 'confidence', 'rationale', 'alternative', 'limitations'}
TYPES = {'observation', 'event', 'estimate', 'hypothesis', 'limitation'}


def day(value):
    try:
        return date.fromisoformat(value).isoformat() if isinstance(value, str) and re.fullmatch(r'\d{4}-\d{2}-\d{2}', value) else None
    except ValueError:
        return None


def registry(evidence):
    result = {}
    audit = source_audit(evidence)
    for source in evidence.get('sources', []):
        sid = source['id']
        doc = source.get('document', {})
        url = public_url(doc.get('url') or source.get('url'))
        primary = bool(url and owned_host(host(url), evidence['target']['domain']))
        profile = account(url) if url else None
        props = evidence.get('identity', {}).get('properties', [])
        official = bool(profile and any(p.get('affiliation') == 'official_supported'
                        and p.get('url') == profile['url'] and p.get('evidence') for p in props))
        meta = evidence.get('evidence_metadata', {}).get(sid, {})
        captured = day(source.get('observed'))
        valid = bool(url and captured and captured <= evidence['observed'] and isinstance(source.get('text'), str)
                     and source['text'] and not audit[sid]['loading'])
        # Dates retain publisher-declared provenance. Search capture date is never an event date.
        dates = [item['date'] for item in publisher_dates(doc)]
        result[sid] = {'valid': valid, 'captured_at': captured, 'url': url,
                       'role': 'provider_wordstat_query_counts' if source.get('wordstat') else 'provider_estimate_or_sample' if source.get('metric_semantics') else 'competitor_primary' if primary else 'site_supported_official_profile' if official else 'external_unverified_affiliation',
                       'original': bool(doc and doc.get('raw_artifact')), 'raw_artifact': doc.get('raw_artifact'),
                       'dates': dates, 'text': source.get('text', ''), 'channel': source.get('channel'),
                       'estimate': bool(source.get('metric_semantics')), 'history_complete': False}
    return result


def collection_gate(evidence):
    rows = registry(evidence)
    gaps = []
    tasks = evidence.get('research_plan', {}).get('tasks', [])
    for task in tasks:
        if task.get('relevance') == 'irrelevant':
            continue
        channels = {'Сайт'} if task['channel'] == 'Идентичность' else {task['channel']}
        selected_ids = {r['id'] for r in channel_sources(evidence, task['channel'])}
        matches = [r for sid, r in rows.items() if r['valid'] and sid in selected_ids]
        reasons = []
        if task['channel'] == 'Спрос и сезонность' and evidence.get('wordstat_collection'):
            from report_policy import wordstat_datasets
            demand = evidence['wordstat_collection']
            reasons = list(demand.get('gaps', []))
            if not wordstat_datasets(evidence):
                reasons.append('Нет проверенного помесячного ряда Вордстата; частотность и сезонность не установлены.')
            if reasons:
                gaps.append({'task_id': task['id'], 'channel': task['channel'], 'relevance': task.get('relevance'),
                             'material': True, 'reasons': reasons})
            continue
        if not any(r['original'] for r in matches):
            reasons.append('Нет прочитанного оригинала; выдача/оценка не подтверждает содержание.')
        if task.get('relevance') == 'unknown':
            reasons.append('Релевантность канала ещё не установлена; отсутствие находок не доказывает отсутствие канала.')
        if task['channel'] != 'Идентичность' and not any(
                evidence['target']['start'] <= d <= evidence['target']['end'] for r in matches for d in r['dates']):
            reasons.append('Нет датированных оригиналов в исследуемом периоде.')
        # No adapter currently proves an exhaustive historical series. Do not turn current pages into history.
        if task['channel'] != 'Идентичность':
            reasons.append('Полнота шестимесячной истории не установлена.')
        if reasons:
            gaps.append({'task_id': task['id'], 'channel': task['channel'], 'relevance': task.get('relevance'),
                         'material': task.get('relevance') == 'relevant' or task.get('priority', 3) <= 2,
                         'reasons': reasons})
    for sid, row in rows.items():
        if not row['valid']:
            gaps.append({'channel': row['channel'], 'material': True, 'source': sid,
                         'reasons': ['Источник не имеет допустимого URL, текста или даты захвата.']})
    for image in evidence.get('visuals', {}).get('items', []):
        if image.get('status') != 'captured':
            gaps.append({'channel': 'Визуальные материалы', 'material': True, 'source': image.get('source'),
                         'reasons': [image.get('reason', 'Скриншот недоступен')]})
    stop = evidence.get('adaptive', {}).get('stop_reason')
    boundary = bool(stop and ('limit' in stop or 'slot' in stop))
    if not rows or not tasks:
        gaps.append({'channel': 'Охват', 'material': True, 'reasons': ['Недостаточен план или набор источников.']})
    return {'schema': 'quality.collection.v1', 'evidence_digest': digest(evidence),
            'generation': evidence.get('adaptive', {}).get('generation'), 'sources': rows,
            'gaps': gaps, 'requires_decision': boundary or any(g['material'] for g in gaps),
            'boundary_reason': stop, 'limitations': [LIMITATION],
            'semantic_verification': 'not_established_by_source_id_or_quote_match'}


def entry(text, refs=(), *, kind='limitation', citations=(), when='', confidence='not_applicable', rationale='', alternative='', limitations=()):
    return dict(text=text, sources=list(refs), date=when, claim_type=kind, citations=list(citations),
                confidence=confidence, rationale=rationale, alternative=alternative, limitations=list(limitations))


# This is a falsifiable presentation/grounding contract, not a semantic oracle.
# Nonliteral claims must retain all numbers and explicitly project qualification
# spans. The complete quote is printed alongside the rendering for human review.
QUALIFIERS = re.compile(r"\b(?:may|might|could|approximately|estimated|estimate|up to|at least|from|starting|if|when|only|except|excluding|including|per|annually|monthly|subject to|not|no|never|must|should|can)\b|\b(?:возможно|примерно|только|если|при|без|не|кроме)\b|\bоценоч\w*|\b(?:до|от)\s+\d", re.I)
CAUSAL = re.compile(r"благодаря|прив[её]л[аои]?\s+к|обусловл|вызвал|обеспечил|из-за|за сч[её]т|because|caused|resulted in", re.I)

def numbers(text):
    # Canonical decimal comma/point; years/dates and signs are not discarded.
    return sorted(n.replace(',', '.') for n in re.findall(r"(?<!\w)[+−-]?\d+(?:[.,]\d+)?(?:%|\b)", text.replace('−', '-')))


def check_attribution(claim, supports):
    attr = claim.get('attribution')
    if (not isinstance(attr, dict) or set(attr) != {'mode', 'language', 'qualifiers'}
            or attr['mode'] not in {'translation', 'paraphrase'}
            or not isinstance(attr['language'], str) or not re.fullmatch(r'[a-z]{2,3}', attr['language'])
            or len(supports) != 1 or not isinstance(attr['qualifiers'], list)):
        raise ValueError('Пересказ требует явной атрибуции, одного точного фрагмента и проекции оговорок.')
    quote, text = supports[0]['quote'], claim['text']
    if CAUSAL.search(text):
        raise ValueError('Причинное объяснение оформляется гипотезой.')
    if numbers(text) != numbers(quote):
        raise ValueError('Числа/даты перевода или пересказа отличаются от полного подтверждающего фрагмента.')
    spans = []
    for item in attr['qualifiers']:
        if (not isinstance(item, dict) or set(item) != {'quote', 'rendering'}
                or not all(isinstance(item[k], str) and item[k].strip() for k in item)
                or item['quote'] not in quote or item['rendering'] not in text):
            raise ValueError('Оговорка должна сохранять исходный фрагмент и явно присутствовать в пересказе.')
        spans.append(item['quote'].lower())
    cue_map = {
        'may': r'мож|возмож', 'might': r'мож|возмож', 'could': r'мож|возмож', 'can': r'мож|способ',
        'approximately': r'примерно|около|приблиз', 'estimated': r'оцен', 'estimate': r'оцен',
        'up to': r'до\b', 'at least': r'не менее|как минимум', 'from': r'от\b', 'starting': r'от\b|начин',
        'if': r'если|при\b', 'when': r'когда|при\b', 'only': r'только',
        'except': r'кроме|исключ', 'excluding': r'без|исключ|не включ', 'including': r'включ',
        'per': r'за\b|в\b|ежемесяч|ежегод', 'annually': r'год', 'monthly': r'месяц|ежемесяч',
        'subject to': r'при\b|услов', 'not': r'не\b|нет|без', 'no': r'не\b|нет|без',
        'never': r'никогда|не\b', 'must': r'долж|необходим', 'should': r'следует|долж',
    }
    for match in QUALIFIERS.finditer(quote):
        cue = match.group().lower()
        projected = [item['rendering'] for item in attr['qualifiers'] if cue in item['quote'].lower()]
        if not projected or (cue in cue_map and not any(re.search(cue_map[cue], r, re.I) for r in projected)):
            raise ValueError('В пересказе не сохранена оговорка исходного заявления.')
    # Units, currency and direction cannot disappear or change silently.
    pairs = [(r'[$]|\bUSD\b', r'[$]|\bUSD\b|доллар'),
             (r'[€]|\bEUR\b', r'[€]|\bEUR\b|евро'),
             (r'[%]|percent', r'[%]|процент'),
             (r'\b(?:increase|grew|growth)\b', r'рост|вырос|увелич'),
             (r'\b(?:decrease|fell|decline)\b', r'сни[жз]|сократ|упал')]
    for original, translated in pairs:
        if re.search(original, quote, re.I) and not re.search(translated, text, re.I):
            raise ValueError('В пересказе потеряна единица или направление показателя.')


def check_entry(section, claim, rows, evidence):
    if not isinstance(claim, dict) or set(claim) - {'attribution'} != FIELDS:
        raise ValueError('Нужен тип утверждения, точные цитаты, уверенность и ограничения.')
    text, refs, kind = claim['text'], claim['sources'], claim['claim_type']
    if not isinstance(text, str) or not text.strip() or len(text) > 1800 or not isinstance(kind, str) or kind not in TYPES:
        raise ValueError('Некорректное утверждение.')
    if not isinstance(refs, list) or not all(isinstance(r, str) and r in rows for r in refs) or len(refs) != len(set(refs)):
        raise ValueError('Источник отсутствует или повторяется.')
    if not isinstance(claim['limitations'], list) or not claim['limitations'] or not all(isinstance(x, str) and 0 < len(x) <= 1000 for x in claim['limitations']):
        raise ValueError('Нужны явные ограничения утверждения.')
    if not all(isinstance(claim[k], str) for k in ('date', 'rationale', 'alternative', 'confidence')):
        raise ValueError('Некорректная дата/уверенность/обоснование.')
    if kind in {'hypothesis', 'limitation'} and claim.get('attribution') is not None:
        raise ValueError('Атрибуция перевода относится к заявлениям, не к гипотезам или пробелам.')
    if kind == 'limitation':
        if section != 'gaps' or refs or claim['citations'] or claim['date']:
            raise ValueError('Ограничение не является фактом/событием.')
        return []
    if section == 'gaps' or not refs or not isinstance(claim['citations'], list):
        raise ValueError('Факт требует подтверждающих фрагментов.')
    supports = []
    for citation in claim['citations']:
        if not isinstance(citation, dict) or set(citation) != {'source', 'quote'}:
            raise ValueError('Некорректная цитата.')
        sid, quote = citation['source'], citation['quote']
        if not isinstance(sid, str) or sid not in refs or not isinstance(quote, str) or not 12 <= len(quote) <= 1600:
            raise ValueError('Некорректный подтверждающий фрагмент.')
        row = rows[sid]
        if not row['valid'] or quote not in row['text']:
            raise ValueError('Цитата не найдена в сохранённом источнике/дата захвата недопустима.')
        supports.append({**citation, **{k: row[k] for k in ('captured_at', 'role', 'raw_artifact', 'url')}})
    if {c['source'] for c in supports} != set(refs):
        raise ValueError('Каждый ID должен иметь проверенную цитату.')
    if kind == 'hypothesis':
        if section not in {'hypotheses', 'experiments', 'growth', 'ads', 'search', 'site', 'links', 'vk', 'telegram'} | set(REVIEW_SECTIONS):
            raise ValueError('Гипотеза не допускается как факт в summary/timeline.')
        if claim['confidence'] not in {'low', 'medium'} or len(claim['rationale'].strip()) < 20 or len(claim['alternative'].strip()) < 20:
            raise ValueError('Гипотезе нужны умеренная уверенность, обоснование и конкурирующее объяснение.')
        if claim['confidence'] == 'medium' and (len({host(rows[r]['url']) for r in refs}) < 2 or not any(rows[r]['original'] for r in refs)):
            raise ValueError('Средняя уверенность требует оригинала и нескольких доменов; независимость всё ещё не доказана.')
        if claim['date']:
            raise ValueError('Гипотеза не получает дату исторического события.')
    else:
        if claim['confidence'] != 'not_applicable':
            raise ValueError('Атрибутированный факт не получает уверенность гипотезы.')
        if not any(text == c['quote'] for c in supports) or claim.get('attribution'):
            check_attribution(claim, supports)
        if kind == 'estimate':
            if not all(rows[r]['estimate'] for r in refs) or claim['date']:
                raise ValueError('Оценка не является аналитикой или историческим событием.')
        elif not all(rows[r]['original'] and not rows[r]['estimate'] for r in refs):
            raise ValueError('Сниппет/оценка не подтверждает факт об оригинальной странице.')
        if section == 'timeline' or kind == 'event':
            when = day(claim['date'])
            if (kind != 'event' or section != 'timeline' or not when
                    or not evidence['target']['start'] <= when <= evidence['target']['end']
                    or not any(when in rows[c['source']]['dates'] and when in dates_in_text(c['quote']) for c in supports)):
                raise ValueError('Событию нужны точная дата в цитате и датированный оригинал в периоде; снимок не является событием.')
        elif claim['date']:
            raise ValueError('Дата захвата не является датой события.')
    return supports


def review_analysis(analysis, evidence, *, require_reader=False):
    from report import SECTIONS
    # Existing persisted analyses keep their IDs/quotes; new sections are additive.
    if isinstance(analysis, dict):
        analysis = copy.deepcopy(analysis)
        for key in REVIEW_SECTIONS:
            analysis.setdefault(key, [])
    if not isinstance(analysis, dict) or set(analysis) - {'_quality', 'reader'} != set(SECTIONS):
        raise ValueError('Неполная структура анализа.')
    rows = registry(evidence)
    accepted = {k: [] for k in SECTIONS}
    rejected, support, index_map = [], [], {}
    for section in SECTIONS:
        entries = analysis[section]
        if not isinstance(entries, list) or len(entries) > (60 if '_quality' in analysis else 30):
            raise ValueError('Некорректный раздел анализа.')
        for index, claim in enumerate(entries):
            try:
                citations = check_entry(section, claim, rows, evidence)
                accepted[section].append(copy.deepcopy(claim))
                index_map[(section, index)] = len(accepted[section]) - 1
                if claim.get('attribution'):
                    warning = 'Атрибутированный перевод или пересказ источника; семантическая эквивалентность автоматически не доказана. См. точную цитату.'
                    if warning not in accepted[section][-1]['limitations']:
                        accepted[section][-1]['limitations'].append(warning)
                if claim['claim_type'] == 'event':
                    warning = 'Дата заявлена издателем и указана в цитате; независимое подтверждение исторического события/публикации отсутствует.'
                    if warning not in accepted[section][-1]['limitations']:
                        accepted[section][-1]['limitations'].append(warning)
                support.append({'section': section, 'index': len(accepted[section])-1, 'citations': citations})
            except ValueError as exc:
                rejected.append({'section': section, 'index': index, 'reason': str(exc), 'claim': claim})
    if not accepted['summary']:
        for sid, row in rows.items():
            if row['valid'] and row['original'] and not row['estimate'] and len(row['text']) >= 12:
                quote = row['text'][:300]
                accepted['summary'] = [entry(quote, [sid], kind='observation', citations=[{'source': sid, 'quote': quote}],
                    limitations=['Буквальный фрагмент текущего источника; самостоятельная проверка заявления не выполнена.'])]
                support.append({'section': 'summary', 'index': 0, 'citations': [{'source': sid, 'quote': quote,
                               **{k: row[k] for k in ('captured_at', 'role', 'raw_artifact', 'url')}}]})
                break
    if 'reader' in analysis:
        from reader_report import review
        accepted['reader'], reader_rejected = review(analysis['reader'], accepted, index_map, evidence)
        rejected.extend(reader_rejected)
        if require_reader and not accepted['reader']['conclusions'] and any(
                c['claim_type'] in {'observation', 'event', 'estimate'} for key in SECTIONS if key != 'gaps' for c in accepted[key]):
            rejected.append({'section': 'reader.conclusions', 'index': None,
                             'reason': 'Есть наблюдения, но нет обоснованных читательских выводов и решений.'})
        if require_reader and accepted['experiments'] and not accepted['reader']['experiments']:
            rejected.append({'section': 'reader.experiments', 'index': None,
                             'reason': 'Предложенная тактика требует структурированного основания, метрик и критериев решения.'})
        if require_reader:
            grouped_prices = {ref['index'] for offer in accepted['reader']['offers']
                              for ref in offer['price_refs'] + offer['condition_refs'] if ref['section'] == 'pricing'}
            if any(index not in grouped_prices for index, claim in enumerate(accepted['pricing'])
                   if claim['claim_type'] in {'observation', 'estimate'}):
                rejected.append({'section': 'reader.offers', 'index': None,
                                 'reason': 'Проверенные тарифы и условия нужно включить в таблицу предложения с опорными ссылками.'})
    elif require_reader:
        from reader_report import VERSION
        accepted['reader'] = {'version': VERSION, 'conclusions': [], 'offers': [], 'experiments': []}
        rejected.append({'section': 'reader', 'index': None,
                         'reason': 'Новый отчёт требует обоснованных выводов и решений читательского слоя.'})
    limitations = [LIMITATION]
    if len(evidence.get('sources', [])) > 60:
        limitations.append('Модельный контекст ограничен 60 карточками (первые 20/последние 40), до 1600 символов каждая; полные оригиналы сохранены отдельно, исчерпывающий синтез не выполнен.')
    gate = collection_gate(evidence)
    limitations += [g['channel'] + ': ' + '; '.join(g['reasons']) for g in gate['gaps']]
    if rejected:
        limitations.append(f'Исключено неподтверждённых утверждений: {len(rejected)}. Они не вошли в факты/хронологию.')
    limitations = list(dict.fromkeys(limitations))
    existing = {c['text'] for c in accepted['gaps']}
    accepted['gaps'] += [entry(text, limitations=[text]) for text in limitations if text not in existing]
    accepted['timeline'].sort(key=lambda c: c['date'])
    accepted['_quality'] = {'schema': 'quality.analysis.v1', 'evidence_digest': digest(evidence),
                            'rejected': rejected, 'supports': support, 'limitations': limitations,
                            'requires_decision': bool(rejected),
                            'semantic_verification': 'quotes_provenance_numeric_qualifier_checks_only_semantic_entailment_unverified'}
    return accepted


def verify_captures(store, job, evidence):
    """Check durable provenance before trusting an original-page marker."""
    from durable import DurablePause
    saved = {r['id']: r for r in store.sources(job)}
    for source in evidence.get('sources', []):
        old = saved.get(source['id'])
        if not old or any(old.get(k) != source.get(k) for k in ('text', 'url', 'observed', 'kind', 'channel', 'keyword_metrics', 'paid_operation', 'paid_request',
                            'market', 'language', 'location_code', 'provider_updated_at', 'metric_semantics', 'wordstat')):
            raise DurablePause('Evidence source differs from the durable captured source.')
        pointer = source.get('document', {}).get('raw_artifact')
        if pointer:
            raw = store.read_artifact(job, pointer)
            body = json_load_capture(raw)
            if not body or source['text'] not in body.get('content', ''):
                raise DurablePause('Original quote is missing from the checksummed raw capture.')
            measure = source.get('wordstat', {})
            if measure.get('adapter') == 'yandex.wordstat_dynamics.v1':
                from wordstat import parse_rows
                try:
                    req = body['request']
                    rows = parse_rows(body['response']['body'], measure)
                    if (rows != measure['rows'] or req['phrase'] != measure['phrase']
                            or req['regions'] != list(map(str, measure['regions']))
                            or req['devices'] != ['DEVICE_ALL'] or req['period'] != 'PERIOD_MONTHLY'
                            or req['fromDate'] != measure['from_date'] + 'T00:00:00Z'
                            or req['toDate'] != measure['to_date'] + 'T23:59:59Z'
                            or body['observed'] != source['observed']):
                        raise ValueError
                except (KeyError, TypeError, ValueError):
                    raise DurablePause('Wordstat counts/dimensions differ from the retained API response.') from None


def json_load_capture(raw):
    import json
    try:
        value = json.loads(raw['content']) if raw else None
        return value if isinstance(value, dict) else None
    except (ValueError, TypeError):
        return None
