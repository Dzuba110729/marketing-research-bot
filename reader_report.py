"""Grounded reader contract and concise report layout. No network or model calls.

Narrative reasoning is explicit interpretation, not a claim of semantic proof.
References point to accepted claims; prices are rendered from those claims and
year-over-year arithmetic is computed from checked retained datasets only.
"""
import copy
import re

VERSION = 'reader.report.v1'
FACT_SECTIONS = ('summary', 'site', 'segments', 'pricing', 'demand', 'search', 'growth',
                 'ads', 'links', 'vk', 'telegram', 'comparison', 'reputation', 'compliance', 'timeline')
REF = {'type': 'object', 'additionalProperties': False, 'required': ['section', 'index'],
       'properties': {'section': {'type': 'string', 'enum': list(FACT_SECTIONS)},
                      'index': {'type': 'integer', 'minimum': 0, 'maximum': 29}}}
REFS = {'type': 'array', 'minItems': 1, 'maxItems': 4, 'items': REF}

def object_schema(fields, extras=None):
    props = {key: {'type': 'string'} for key in fields}
    props.update(extras or {})
    return {'type': 'object', 'additionalProperties': False, 'required': list(props), 'properties': props}

CONCLUSION_FIELDS = ('title', 'interpretation', 'decision', 'rationale', 'alternative',
                     'limitations', 'applicability', 'priority_reason')
EXPERIMENT_FIELDS = ('title', 'segment', 'hypothesis', 'rationale', 'first_step', 'metric',
                     'guardrail', 'continue_if', 'stop_if', 'alternative', 'prerequisites', 'priority_reason')
PRIORITY = {'type': 'integer', 'minimum': 1, 'maximum': 3}
SCHEMA = object_schema((), {
    'version': {'type': 'string', 'enum': [VERSION]},
    'conclusions': {'type': 'array', 'maxItems': 5,
                    'items': object_schema(CONCLUSION_FIELDS, {'basis': REFS, 'priority': PRIORITY})},
    'offers': {'type': 'array', 'maxItems': 8, 'items': object_schema(('product',), {
        'price_refs': REFS, 'condition_refs': {**REFS, 'minItems': 0}})},
    'experiments': {'type': 'array', 'maxItems': 4,
                    'items': object_schema(EXPERIMENT_FIELDS, {'basis': REFS, 'priority': PRIORITY})},
})

INSTRUCTIONS = '''
Дополнительно заполни reader версии reader.report.v1 по JSON-схеме.
Это читательский слой: выводы и решения отдельно от цитируемых наблюдений.
Сначала заполни обычные разделы проверенными observation/event/estimate, затем
ссылайся на них через basis [{section,index}], индекс с нуля в исходном массиве.
Ссылка только на факт: не на гипотезу, gaps, experiments, собственный вывод или
отклонённый/недоказанный материал. Все опорные факты должны пройти обычные
проверки цитат, чисел, атрибуции и оговорок. Сниппет не заменяет оригинал.

В reader.conclusions дай до пяти важных выводов. Каждый содержит title,
interpretation (что из наблюдений допускается заключить), decision (что проверить
или сделать), rationale (почему именно это действие следует из основания),
alternative (конкурирующее объяснение), limitations, applicability (когда применимо),
priority от 1 до 3 и priority_reason (конкретная зависимость или риск, объясняющие
очередность), basis. Не называй интерпретацию доказанным результатом конкурента.
Краткий title до 120 символов, decision до 300, остальные поля до 700 символов.
Каждое объяснение содержательно, без 'это важно', обещаний роста и общих советов.

reader.offers группирует принятые наблюдения: product — название продукта из
опорного источника либо 'Продукт не уточнён'; price_refs только на pricing,
condition_refs на факты об условиях. Не пересказывай и не рассчитывай цену в этом
слое: генератор возьмёт проверенный текст и оговорки по ссылкам. Не объединяй
продукты с разным составом. Неразрешённые различия остаются ограничениями.
Каждый факт из pricing должен войти в price_refs или condition_refs таблицы.

В reader.experiments дай до четырёх проверок, только если есть основание.
Для каждой обязательны title, basis, segment, hypothesis, rationale, first_step,
metric, guardrail, continue_if, stop_if, alternative, prerequisites, priority и
priority_reason. Основание — конкретное наблюдение конкурента, а применимость к
своему продукту условная: данных о бизнесе владельца нет. Не выдумывай его CRM,
маржу, расходы, сроки, бюджет, выборку и числовые пороги. Если нет исходных данных,
укажи их в prerequisites и потребуй определить порог/выборку до запуска.
Скидочный тест оценивай по вкладу после переменных затрат, оплатам и возвратам;
роста выручки одного недостаточно. Сначала доступность и понятность продукта,
затем оформление, затем ценовые стимулы — если это следует из найденных условий.
Не делай эту последовательность обязательной для неподходящих отраслей.

Новые цифры и вычисленные проценты в reader не добавляй. Годовые изменения
Вордстата Python посчитает отдельно по точным месяцам. Сезонный подъём не доказывает
рост рынка; запросы не равны посетителям, выручке и продажам. В summary оставь
только наблюдения; интерпретации и решения находятся в reader.conclusions.
В experiments достаточно пустого массива: структурированные проверки находятся
в reader.experiments. При нехватке данных массив reader может быть пустым;
конкретный пробел опиши в gaps. Не заполняй раздел общими советами ради объёма.
Остальные разделы: до трёх наиболее полезных наблюдений на раздел, без повторов.
'''


def review(reader, accepted, index_map, evidence):
    """Sanitize references after claim rejection; remain stable on re-review."""
    empty = {'version': VERSION, 'conclusions': [], 'offers': [], 'experiments': []}
    rejected = []
    if not isinstance(reader, dict) or set(reader) != set(empty) or reader.get('version') != VERSION:
        return empty, [{'section': 'reader', 'index': None, 'reason': 'Нужна полная структура читательского отчёта ' + VERSION}]

    def fail(message):
        raise ValueError(message)

    def refs(values, *, prices=False, allow_empty=False):
        if not isinstance(values, list) or not (0 if allow_empty else 1) <= len(values) <= 4:
            fail('Основание требует от одного до четырёх проверенных наблюдений.')
        out, seen = [], set()
        for ref in values:
            if (not isinstance(ref, dict) or set(ref) != {'section', 'index'}
                    or ref['section'] not in FACT_SECTIONS or type(ref['index']) is not int
                    or ref['index'] < 0 or (prices and ref['section'] != 'pricing')):
                fail('Некорректная ссылка на опорное наблюдение.')
            key = (ref['section'], ref['index'])
            if key in seen or key not in index_map:
                fail('Основание повторяется, отсутствует или было отклонено проверкой фактов.')
            seen.add(key)
            index = index_map[key]
            claim = accepted[ref['section']][index]
            if claim['claim_type'] not in {'observation', 'estimate', 'event'}:
                fail('Основание решения должно ссылаться на наблюдение, а не гипотезу.')
            out.append({'section': ref['section'], 'index': index})
        return out

    def texts(item, fields):
        for field in fields:
            value = item[field]
            minimum = 5 if field in {'title', 'metric', 'segment'} else 20
            maximum = 120 if field == 'title' else 300 if field == 'decision' else 700
            if not isinstance(value, str) or not minimum <= len(value.strip()) <= maximum:
                fail('Нужны содержательные поля объяснения, действия и проверки: ' + field)
            if re.search(r'https?://|\[S\d+\]', value):
                fail('Ссылки в решении задаются только через проверенное основание.')

    for group, limit in [('conclusions', 5), ('offers', 8), ('experiments', 4)]:
        values = reader[group]
        if not isinstance(values, list) or len(values) > limit:
            rejected.append({'section': 'reader.' + group, 'index': None, 'reason': 'Превышен объём читательского раздела.'})
            continue
        for index, original in enumerate(values):
            try:
                fields = CONCLUSION_FIELDS if group == 'conclusions' else EXPERIMENT_FIELDS
                expected = {'product', 'price_refs', 'condition_refs'} if group == 'offers' else set(fields) | {'basis', 'priority'}
                if not isinstance(original, dict) or set(original) != expected:
                    fail('Неполная структура обоснования или рекомендации.')
                item = copy.deepcopy(original)
                if group == 'offers':
                    item['price_refs'] = refs(item['price_refs'], prices=True)
                    item['condition_refs'] = refs(item['condition_refs'], allow_empty=True)
                    name = item['product']
                    if not isinstance(name, str) or not 3 <= len(name) <= 120:
                        fail('Нужно название продукта или явный статус неизвестности.')
                    related = [accepted[r['section']][r['index']] for r in item['price_refs'] + item['condition_refs']]
                    source_text = ' '.join(claim['text'] + ' ' + ' '.join(c['quote'] for c in claim['citations']) for claim in related)
                    norm = lambda text: ' '.join(text.casefold().split())
                    if name != 'Продукт не уточнён' and norm(name) not in norm(source_text):
                        fail('Название продукта не найдено в опорном источнике.')
                else:
                    item['basis'] = refs(item['basis'])
                    texts(item, fields)
                    if type(item['priority']) is not int or item['priority'] not in {1, 2, 3}:
                        fail('Приоритет задаётся от одного до трёх с объяснением.')
                    from quality import numbers
                    grounded = ' '.join(c['quote'] for ref in item['basis']
                                        for c in accepted[ref['section']][ref['index']]['citations'])
                    allowed = set(numbers(grounded))
                    if set(numbers(' '.join(item[f] for f in fields))) - allowed:
                        fail('В обосновании появились новые числа или пороги без опорных данных.')
                empty[group].append(item)
            except ValueError as exc:
                rejected.append({'section': 'reader.' + group, 'index': index, 'reason': str(exc), 'claim': original})
    return empty, rejected


def year_comparisons(dataset):
    """Latest two observed months vs exactly twelve months earlier; zero is explicit."""
    if dataset.get('provider') != 'wordstat':
        return []
    rows = dataset['rows']
    by_date = dict(rows)
    result = []
    for month, value in rows[-2:]:
        previous = str(int(month[:4]) - 1) + month[4:]
        if previous not in by_date:
            continue
        base = by_date[previous]
        result.append({'month': month, 'previous_month': previous, 'base': base, 'value': value,
                       'change_percent': (value / base - 1) * 100 if base else None})
    return result


def blocks_for(analysis, evidence):
    from rich_report import reader_limits, reader_note, datasets, QuoteExcerpts
    from report_policy import channel_sources, research_checklist
    from report import SECTIONS
    sources = {s['id']: s for s in evidence['sources']}
    reader = analysis['reader']
    blocks, used = [], set()
    def links(text):
        output = []
        for match in re.finditer(r'\[(S\d+)\]', text):
            sid = match.group(1)
            if sid in sources:
                used.add(sid)
                output.append((match.group(), sources[sid]['url']))
        return output
    def p(text, heading=None):
        blocks.append({'kind': 'paragraph', 'text': text, 'heading': heading, 'links': links(text)})
    def h(text): p(text, 'Heading 1')
    def sub(text): p(text, 'Heading 2')
    def table(headers, rows, widths=None):
        values = [list(headers)] + [list(row) for row in rows]
        b = {'kind': 'table', 'rows': values, 'links': [[links(c) for c in row] for row in values],
             'keep_table_together': False}
        if widths: b['widths'] = widths
        blocks.append(b)
    def refs(claim): return ', '.join('[' + sid + ']' for sid in claim['sources'])
    def basis(items): return [analysis[r['section']][r['index']] for r in items]
    def text(claim):
        prefix = 'Оценка поставщика. ' if claim['claim_type'] == 'estimate' else ''
        return prefix + claim['text'] + ' ' + refs(claim)
    def limits(claim): return reader_limits(claim['limitations'])
    def observations(items):
        for claim in basis(items):
            p('Наблюдение. ' + text(claim))
            if limits(claim): p('Условия наблюдения: ' + limits(claim))

    target = evidence['target']
    title = 'Анализ предложения спроса и продвижения ' + target['domain']
    p(title, 'Title')
    if evidence.get('fixture') or any(i.get('fixture') for i in (evidence.get('visuals') or {}).get('items', [])):
        p('SYNTHETIC FIXTURE — СИНТЕТИЧЕСКИЙ ДОКУМЕНТ ДЛЯ OFFLINE ПРОВЕРКИ.')
    p(f"Период исследования {target['start']} — {target['end']}. Основной сбор {evidence.get('baseline_observed', evidence['observed'])}; последнее дополнение {evidence['observed']}. Текущие снимки не восстанавливают состояние сайта за всё полугодие.")
    p('Наблюдения передают содержание сохранённых источников. Выводы и предлагаемые действия приведены отдельно с объяснением, условиями применимости и альтернативами.')
    h('Главные выводы и решения')
    conclusions = sorted(reader['conclusions'], key=lambda item: item['priority'])
    if conclusions:
        table(['Приоритет', 'Предлагаемое решение', 'Почему в таком порядке'],
              [[str(c['priority']), c['decision'], c['priority_reason']] for c in conclusions], [1.0, 2.9, 2.97])
        for c in conclusions:
            sub(c['title'])
            observations(c['basis'])
            p('Вывод и его границы. ' + c['interpretation'] + ' ' + c['limitations'])
            p('Решение. ' + c['decision'] + ' Основание: ' + c['rationale'])
            p('Применимость: ' + c['applicability'] + ' Альтернативное объяснение: ' + c['alternative'])
    else:
        p('Обоснованные выводы и решения пока не подготовлены. Доступные наблюдения приведены ниже; недостающие объяснения нельзя заменить общими советами.')
        for claim in analysis['summary']:
            p(text(claim))
            if limits(claim): p('Ограничения: ' + limits(claim))

    h('Предложение цены и условия')
    covered = set()
    offer_rows = []
    for offer in reader['offers']:
        prices = basis(offer['price_refs'])
        conditions = basis(offer['condition_refs'])
        covered.update((r['section'], r['index']) for r in offer['price_refs'] + offer['condition_refs'])
        offer_rows.append([offer['product'], '\n'.join(c['text'] + ' ' + refs(c) for c in prices),
                           '\n'.join(c['text'] + ' ' + refs(c) for c in conditions) +
                           '\n' + '\n'.join(dict.fromkeys(limits(c) for c in prices + conditions if limits(c)))])
    for index, claim in enumerate(analysis.get('pricing', [])):
        if ('pricing', index) not in covered and claim['claim_type'] in {'observation', 'estimate'}:
            offer_rows.append(['Продукт не уточнён', claim['text'] + ' ' + refs(claim), limits(claim)])
    table(['Продукт', 'Сохранённая цена или условие', 'Применимость и ограничения'], offer_rows or [
        ['Не установлено', 'Нет проверенного прайса', 'Нужны состав, полный период оплаты, доплаты и действующие условия.']], [1.35, 2.75, 2.77])
    p('Сумма за месяц, за год и за единицу продукта не становится сопоставимой без одинакового состава и периода. Цена «от» и условия оплаты сохраняются; неизвестная полная стоимость не рассчитывается догадкой.')

    charts, chart_gaps = datasets(evidence)
    h('Спрос и годовые изменения')
    temporal = [d for d in charts if d.get('provider') == 'wordstat']
    comparisons = []
    num = lambda value: f'{value:,}'.replace(',', ' ')
    for data in temporal:
        for c in year_comparisons(data):
            change = ('Процент не определён: база равна нулю' if c['change_percent'] is None else
                      f"{c['change_percent']:+.1f}%".replace('.', ','))
            comparisons.append([data['phrase'] + ' · ' + data['market'] + ' [' + data['source'] + ']',
                                c['previous_month'][:7] + ' → ' + c['month'][:7] + ': ' + num(c['base']) + ' → ' + num(c['value']), change])
    if comparisons:
        table(['Фраза и регион', 'Одинаковые месяцы разных лет', 'Изменение'], comparisons, [2.35, 2.75, 1.77])
        p('Расчёт: (значение текущего месяца / значение того же месяца прошлого года − 1) × 100%, округление до 0,1%. Сравниваются последние два месяца каждого сохранённого ряда. При нулевой базе процент не определяется.')
        p('Изменение относится только к указанной фразе и региону. Осенний подъём относительно лета может быть сезонным и не доказывает рост рынка. Брендовый запрос может включать омонимы и обращения действующих клиентов. Запросы не равны трафику сайта, оплатам и результату рекламы; вложенные регионы и пересекающиеся фразы не складываются.')
    elif temporal:
        p('Ряды сохранены, но для последних месяцев нет пары за предыдущий год. Годовое изменение не рассчитано; отсутствующий месяц не заменяется нулём.')
    else:
        p('Проверенного помесячного ряда нет. Частотность, сезонные пики и рост спроса не установлены.')
    for gap in (evidence.get('wordstat_collection') or {}).get('gaps', []): p(reader_note(gap))

    h('Каналы и полнота проверки')
    channels = list(dict.fromkeys(t['channel'] for t in evidence.get('research_plan', {}).get('tasks', []) if t.get('relevance') != 'irrelevant'))
    rows = []
    for channel in channels:
        selected = channel_sources(evidence, channel)
        originals = [s for s in selected if s.get('document', {}).get('raw_artifact')]
        rows.append([channel, f'Уникальных релевантных страниц {len(selected)}; прочитанных оригиналов {len(originals)}.',
                     'Есть материалы; эффективность и полнота истории не установлены.' if originals else
                     'Проверка не завершена. Отсутствие прочитанного материала не означает отсутствие активности.'])
    table(['Канал', 'Доступные материалы', 'Границы вывода'], rows or [['Не установлен', 'Нет плана', 'Нельзя оценить полноту исследования.']])
    if not analysis['timeline']: p('Хронология внутри периода не восстановлена. Текущий снимок и дата обнаружения не являются датой исторического события.')

    h('Предлагаемые проверки и критерии решения')
    experiments = sorted(reader['experiments'], key=lambda item: item['priority'])
    if experiments:
        p('Применимость каждого теста зависит от своего продукта. До количественного теста нужны исходная метрика, минимальный полезный эффект, допустимое ухудшение контрольных метрик и объём наблюдений. Варианты по возможности сравниваются одновременно со случайным распределением аудитории; сравнение разных периодов требует учёта сезонности.')
    else: p('Подготовленных экспериментов недостаточно. Без основания, объяснения и критериев решения действие не выдаётся за готовый тест.')
    for item in experiments:
        sub(item['title'])
        observations(item['basis'])
        p('Сегмент и гипотеза. ' + item['segment'] + ' ' + item['hypothesis'])
        p('Почему этот тест. ' + item['rationale'] + ' Приоритет: ' + item['priority_reason'])
        p('Первый шаг. ' + item['first_step'] + ' Предпосылки: ' + item['prerequisites'])
        p('Основная метрика: ' + item['metric'] + ' Контроль: ' + item['guardrail'])
        p('Продолжать: ' + item['continue_if'] + ' Остановить или пересмотреть: ' + item['stop_if'])
        p('Альтернативное объяснение: ' + item['alternative'])

    h('Что ограничивает решения')
    auto = set(analysis.get('_quality', {}).get('limitations', []))
    for c in analysis['gaps']:
        if c['text'] not in auto: p(reader_note(c['text']))
    table(['Вопрос', 'Состояние проверки'], research_checklist(analysis), [2.2, 4.67])
    visual = (evidence.get('visuals') or {}).get('items', [])
    captured = [item for item in visual if item.get('status') == 'captured']
    if len(visual) > len(captured):
        p(f'Снимков страниц получено {len(captured)}; записей о недоступности {len(visual) - len(captured)}. Причины сохранены в исходном журнале. Текстовая выгрузка не заменяет изображение страницы.')

    already = {claim['text'] for c in conclusions for claim in basis(c['basis'])}
    extra = []
    for key in ('segments', 'site', 'comparison', 'reputation', 'compliance', 'growth', 'search', 'ads', 'links', 'vk', 'telegram', 'demand'):
        claims = [c for index, c in enumerate(analysis.get(key, [])) if c['text'] not in already and (key, index) not in covered]
        if claims:
            extra.append((key, claims))
            already.update(c['text'] for c in claims)
    if extra or analysis['timeline']:
        h('Приложение с наблюдениями по направлениям')
        p('Подробности дополняют основания основных решений. Текущая страница подтверждает показанное предложение, но сама по себе не доказывает его результативность или прошлую активность.')
    for key, claims in extra:
        sub(SECTIONS[key])
        for claim in claims:
            if claim['claim_type'] == 'hypothesis':
                p('Гипотеза. ' + claim['text'] + ' ' + refs(claim))
                p('Основание: ' + claim['rationale'] + ' Альтернатива: ' + claim['alternative'])
            else:
                p(text(claim))
            if limits(claim): p('Ограничения: ' + limits(claim))
    if analysis['timeline']:
        sub('Подтверждённые даты событий')
        table(['Дата', 'Заявление издателя', 'Источник и оговорки'],
              [[c['date'], c['text'], refs(c) + ' ' + limits(c)] for c in analysis['timeline']])

    if charts or captured:
        h('Приложение с графиками и визуальными примерами')
        for data in charts:
            p('[' + data['source'] + '] ' + data['limitations'])
            blocks.append({'kind': 'chart', 'data': data, 'caption': '[' + data['source'] + '] ' +
                           ('Вордстат · ' + data['phrase'] + ' · ' + data['market'] + ' · ' + data['rows'][0][0][:7] + ' — ' + data['rows'][-1][0][:7]
                            if data.get('provider') == 'wordstat' else 'Текущая региональная оценка Google, не история'),
                           'links': links('[' + data['source'] + ']')})
        for item in captured:
            caption = '[' + item['source'] + '] ' + item['url'] + ' · ' + item['captured_at']
            blocks.append({'kind': 'image', 'artifact': item['artifact'], 'sha256': item['sha256'],
                           'caption': caption, 'links': links(caption)})
            p('; '.join(item['limitations']))
            if item.get('blocked_resources'): p('Часть ресурсов страницы недоступна; изображение может быть неполным.')
    h('Источники и границы интерпретации')
    p('Наблюдения передают заявления источников на дату снимка. Выводы и рекомендации являются интерпретациями с явно указанными основаниями и альтернативами; автоматическая проверка ссылок и чисел не доказывает смысловую истинность. Полные ответы, отклонённые формулировки и журнал сбора сохраняются в исходном пакете.')
    excerpts = QuoteExcerpts()
    for sid in sorted(used):
        source = sources[sid]
        label = source.get('title') or source['url']
        p('[' + sid + '] ' + label.replace('**', '') + '. Снимок ' + source['observed'] + '.')
        for entries in analysis.values():
            if not isinstance(entries, list): continue
            for claim in entries:
                for citation in claim.get('citations', []):
                    if citation['source'] == sid:
                        quote = excerpts.take(source['url'], citation['quote'])
                        if quote: p('Короткий фрагмент: «' + quote + '».')
    return title, blocks
