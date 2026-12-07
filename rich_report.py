"""Evidence-linked Russian report -> self-contained DOCX -> verified Google import.
No network, inference or screenshot acquisition is allowed in this module.
"""
import hashlib
import io
import json
import math
import re
import zipfile
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from durable import digest, DurablePause
from report import SECTIONS, clean

SCHEMA = 'rich.report.v1'
LABELS = {'observation': 'Заявление источника на дату захвата', 'event': 'Датированное заявление издателя',
          'estimate': 'Оценка поставщика', 'hypothesis': 'Гипотеза', 'limitation': 'Ограничение'}

# Only these exact internal notices move to the reader's legend. Specific
# qualifiers and the complete audit metadata remain in analysis/SQLite.
AUDIT_NOTICES = {
    'Атрибутированный перевод или пересказ источника; семантическая эквивалентность автоматически не доказана. См. точную цитату.',
    'Дата заявлена издателем и указана в цитате; независимое подтверждение исторического события/публикации отсутствует.'}


def reader_limits(values):
    return '; '.join(dict.fromkeys(v for v in values if v not in AUDIT_NOTICES))


class QuoteExcerpts:
    """Short public excerpts per original URL; full proofs stay in the audit."""
    def __init__(self, max_words=25):
        self.max_words, self.used, self.seen = max_words, {}, set()

    def take(self, url, quote):
        key = (url, quote)
        if key in self.seen:
            return None
        self.seen.add(key)
        remaining = self.max_words - self.used.get(url, 0)
        words = list(re.finditer(r'\S+', quote))
        if remaining <= 0 or not words:
            return None
        count = min(remaining, len(words))
        self.used[url] = self.used.get(url, 0) + count
        return quote[:words[count - 1].end()] + ('…' if count < len(words) else '')


def capture_reason(reason):
    return {'http_403': 'сайт ограничил доступ', 'http_401': 'требуется вход', 'http_404': 'страница не найдена',
            'access_challenge_or_empty_page': 'страница пуста, требует входа или проверки доступа',
            'bounded_visual_scope_limit': 'исчерпан согласованный объём снимков',
            'capture_outcome_unknown_not_replayed': 'результат предыдущей попытки неизвестен; повтор не выполнялся',
            'no_original_pages_for_screenshots': 'нет доступных оригинальных страниц',
            'capture_timeout_or_engine_unavailable': 'страница не отрисовалась за отведённое время'}.get(
                reason, 'страница не прошла проверку доступности или безопасности')


def reader_note(text):
    replacements = {
        'six_month_history_not_established': 'Полнота шестимесячной истории не установлена',
        'no_dated_originals_in_period': 'Нет датированных оригиналов в периоде',
        'no_original_documents': 'Нет прочитанных оригиналов',
        'no_primary_capture': 'Нет прочитанного оригинала по этому направлению',
        'no_dated_publication_in_period': 'Нет подтверждённых дат публикаций в исследуемом периоде',
        'private_ad_accounts_spend_unavailable': 'Расходы из закрытых рекламных кабинетов недоступны',
        'search_snippets_only': 'Доступны только фрагменты поисковой выдачи',
        'engine_unavailable_or_page_timeout': 'Не удалось получить изображение страницы за отведённое время',
        'bounded_visual_scope_limit': 'Достигнут согласованный предел попыток создания снимков',
        'relevance_unknown': 'Значимость канала не установлена',
        'market_unresolved': 'Рынок не установлен',
        'historical_route_disabled_variable_settlement_above_cap': 'Исторические оценки не запрашивались из-за непредсказуемых расходов',
        'yandex_missing_keys_or_reviewed_per_call_reserve': 'Яндекс недоступен: не настроен доступ или резерв запроса',
        'dataforseo_region_unsupported:': 'Поставщик не поддерживает выбранный регион: ',
        'unverified_location_language_pair:': 'Не подтверждена поддержка региона и языка: ',
        'partial_current_sample_fixture': 'Текущая неполная выборка · SYNTHETIC FIXTURE',
    }
    for code, words in replacements.items(): text = text.replace(code, words)
    return text


def source_kind(source):
    kind = 'Выгрузка Вордстата' if source.get('wordstat') else 'Прочитанная страница' if source.get('document', {}).get('raw_artifact') else 'Оценка поставщика' if source.get('metric_semantics') else source['kind']
    return kind + (' · SYNTHETIC FIXTURE' if 'fixture' in source['kind'].lower() else '')


def datasets(evidence):
    """Only comparable regional keyword volumes; no invented temporal series.

    Structured rows originate in the checked ranked-keywords adapter, alongside
    its full raw paid-response journal. No model-created chart data accepted.
    """
    from report_policy import wordstat_datasets
    output, gaps = wordstat_datasets(evidence), []
    for source in evidence.get('sources', []):
        values = source.get('keyword_metrics')
        if not values:
            continue
        if (source.get('paid_operation') != 'dataforseo.google.domain.ranked_keywords'
                or source.get('metric_semantics') != 'provider_estimate_current_not_analytics'
                or not source.get('market') or not source.get('language') or not source.get('location_code')):
            gaps.append('Несопоставимые или неполные метаданные метрик ' + source['id'])
            continue
        rows = []
        for item in values:
            value = item.get('monthly_volume')
            keyword = item.get('keyword')
            if (isinstance(keyword, str) and 0 < len(keyword) <= 160 and type(value) in {int, float}
                    and math.isfinite(value) and 0 <= value <= 1e12):
                rows.append([keyword, value])
        if len(rows) < 2 or len({r[0] for r in rows}) != len(rows):
            gaps.append('Нет двух различных сопоставимых числовых строк ' + source['id'])
            continue
        rows = sorted(rows, key=lambda r: (-r[1], r[0]))[:10]
        output.append({'source': source['id'], 'market': source['market'], 'language': source['language'],
                       'location_code': source['location_code'], 'measured_at': source['observed'],
                       'provider_updated_at': source.get('provider_updated_at'), 'unit': 'запросов в месяц по оценке поставщика',
                       'metric': 'search_volume', 'rows': rows, 'temporal': False,
                       'limitations': 'Оценка Google DataForSEO по ключевым словам из выборки; не трафик сайта, не аналитика, не динамика и не все запросы рынка.'})
    if not output:
        gaps.append('Сопоставимых числовых данных для графиков нет. Графики динамики не построены: временной ряд отсутствует.')
    return output, gaps


def chart_png(dataset):
    import os
    import tempfile
    os.environ.setdefault('MPLCONFIGDIR', tempfile.mkdtemp(prefix='rea-mpl-'))
    import matplotlib
    matplotlib.use('Agg')
    from matplotlib.figure import Figure
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    fig = Figure(figsize=(8, 3.8), dpi=150, layout='constrained')
    FigureCanvasAgg(fig)
    ax = fig.subplots()
    if dataset.get('provider') == 'wordstat':
        rows = dataset['rows']
        ax.plot(range(len(rows)), [r[1] for r in rows], color='#426888', marker='o', markersize=3)
        ticks = list(range(0, len(rows), 3))
        ax.set_xticks(ticks, [rows[i][0][:7] for i in ticks], rotation=35, fontsize=8)
        ax.set_ylim(bottom=0)
        ax.set_ylabel('Запросов в месяц', fontsize=9)
        ax.set_title('Вордстат · ' + dataset['phrase'] + ' · ' + dataset['market'], fontsize=11)
        ax.spines[['right', 'top']].set_visible(False)
        data = io.BytesIO()
        fig.savefig(data, format='png', metadata={'Software': 'REA Growth'})
        return data.getvalue()
    labels = [r[0] for r in dataset['rows']]
    values = [r[1] for r in dataset['rows']]
    y = list(range(len(labels)))
    ax.barh(y, values, color='#426888')
    ax.set_yticks(y, labels, fontsize=9)
    ax.invert_yaxis()
    ax.set_xlim(left=0, right=max(max(values), 1)*1.22)
    ax.set_xlabel('Оценка запросов в месяц', fontsize=9)
    ax.set_title(f"Google · {dataset['market']}/{dataset['language']} · {dataset['measured_at']}", fontsize=11)
    ax.spines[['right', 'top']].set_visible(False)
    for i, value in enumerate(values):
        ax.text(value + max(max(values), 1)*.02, i, f'{value:g}', va='center', fontsize=9)
    data = io.BytesIO()
    fig.savefig(data, format='png', metadata={'Software': 'REA Growth'})
    return data.getvalue()


def blocks_for(analysis, evidence):
    if 'reader' in analysis:
        from reader_report import blocks_for as reader_blocks
        return reader_blocks(analysis, evidence)
    return audit_blocks_for(analysis, evidence)


def audit_blocks_for(analysis, evidence):
    from report_policy import SECTIONS as REVIEW_SECTIONS, QUESTIONS, channel_sources, source_audit, offer_contexts
    target = evidence['target']
    title = f"Разбор продвижения {target['domain']}"
    blocks = []
    sources = {s['id']: s for s in evidence['sources']}
    excerpts = QuoteExcerpts()
    def source_links(text):
        return [(m.group(), sources[m.group(1)]['url']) for m in re.finditer(r'\[(S\d+)\]', text) if m.group(1) in sources]
    def refs(ids):
        return ', '.join('[' + sid + ']' for sid in ids if sid in sources) or 'Нет достаточной опоры'
    def paragraph(text, heading=None, links=None):
        links = source_links(str(text)) if links is None else links
        blocks.append({'kind': 'paragraph', 'text': clean(str(text)), 'heading': heading, 'links': links or []})
    def table(headers, rows):
        cells = [[str(c) for c in headers]] + [[clean(str(c)) for c in r] for r in rows]
        blocks.append({'kind': 'table', 'rows': cells, 'links': [[source_links(c) for c in row] for row in cells]})
    def claim(c):
        label = LABELS[c['claim_type']]
        if c.get('attribution'):
            label += ' · ' + ('перевод' if c['attribution']['mode'] == 'translation' else 'пересказ')
        paragraph(f"{label}. " + (c['date'] + ' · ' if c['date'] else '') + c['text'])
        if c['claim_type'] == 'hypothesis':
            paragraph(f"Уверенность: { {'low': 'низкая', 'medium': 'средняя'}.get(c['confidence'], c['confidence']) }. Опора: {c['rationale']} Альтернатива: {c['alternative']}")
        for citation in c['citations']:
            sid = citation['source']
            row = sources[sid]
            excerpt = excerpts.take(row['url'], citation['quote'])
            paragraph(f"[{sid}] " + (f'«{excerpt}» ' if excerpt else '') + f"Снимок {row['observed']}.")
        limits = reader_limits(c['limitations'])
        if limits: paragraph('Оговорки: ' + limits)
    paragraph(title, 'Title')
    if evidence.get('fixture') or any(i.get('fixture') for i in evidence.get('visuals', {}).get('items', [])):
        paragraph('SYNTHETIC FIXTURE — СИНТЕТИЧЕСКИЙ ДОКУМЕНТ ДЛЯ OFFLINE ПРОВЕРКИ. Не исследование реальной компании.')
    paragraph(f"Период {target['start']} — {target['end']}. Основной сбор {evidence.get('baseline_observed', evidence['observed'])}. "
              + (f"Дополнение проверено {evidence['observed']}. " if evidence.get('baseline_observed') else '')
              + 'Исторические события и текущие снимки разделены; полнота истории не установлена.')
    paragraph('В цитатах приведены короткие фрагменты. Условия и оговорки сохранены в пересказах; полные формулировки доступны по ссылкам на источники.')
    paragraph('Краткое резюме', 'Heading 1')
    for c in analysis['summary']:
        claim(c)
    if not analysis['summary']:
        paragraph('Подтверждённых материалов для содержательного резюме недостаточно.')
    paragraph('Рынки и границы исследования', 'Heading 1')
    markets = evidence.get('identity', {}).get('markets', [])
    table(['Рынок по источникам', 'Статус', 'Основание и ограничения'],
          [[m['value'], sum(s.get('market') == m['value'] for s in sources.values()),
            'Заявленный рынок; язык не равен рынку. Источники: ' + refs(
                [r if isinstance(r, str) else r.get('source_id', r.get('source', '')) for r in m.get('evidence', [])])] for m in markets]
          or [['География покупателей не установлена', 'Нет распределения клиентов', 'Адрес и язык не определяют основной рынок или доли продаж.']])
    contexts = offer_contexts(evidence.get('sources', []), target['domain'])
    for context in contexts:
        paragraph('Подтверждён контекст предложения ' + context['value'] + '. ' + context['limitation'])
        for proof in context['evidence'][:2]:
            paragraph('Основание: ' + refs([proof['source_id']]) + '. Снимок ' + proof['observed'] + '.')
    for market in markets:
        for proof in market.get('evidence', []):
            if isinstance(proof, dict) and proof.get('quote'):
                sid = proof.get('source_id', proof.get('source', ''))
                excerpt = excerpts.take(sources.get(sid, {}).get('url', ''), proof['quote'])
                paragraph(market['value'] + ' · ' + refs([sid]) +
                          (' «' + excerpt + '»' if excerpt else '') + (' Захват ' + proof['observed'] if proof.get('observed') else ''))
    planned = {t['channel'] for t in evidence.get('research_plan', {}).get('tasks', []) if t.get('relevance') != 'irrelevant'}
    section_channels = {'search': 'SEO', 'ads': 'Реклама', 'links': 'Медиа и ссылки', 'vk': 'VK', 'telegram': 'Telegram'}
    for key, label in SECTIONS.items():
        if key in {'summary', 'gaps', 'experiments', 'timeline', 'pricing'}:
            continue
        if not analysis.get(key) and key not in {'site', 'hypotheses'} | set(REVIEW_SECTIONS) and section_channels.get(key) not in planned:
            continue
        paragraph(label, 'Heading 1')
        for c in analysis.get(key, []):
            claim(c)
        if not analysis.get(key):
            paragraph('Проверка не завершена. ' + QUESTIONS[key] if key in QUESTIONS else
                      'Подтверждённых материалов недостаточно; отсутствие данных не доказывает отсутствие активности.')
    for market in markets:
        value = market['value']
        paragraph('Материалы по рынку ' + value, 'Heading 2')
        local_ids = {sid for sid, row in sources.items() if row.get('market') == value}
        local_claims = [c for section in ('site', 'search', 'ads', 'links', 'vk', 'telegram') for c in analysis[section]
                        if any(sid in local_ids for sid in c['sources'])]
        for c in local_claims:
            paragraph(LABELS[c['claim_type']] + ': ' + c['text'] + ' ' + refs(c['sources']) +
                      ('. Оговорки: ' + reader_limits(c['limitations']) if reader_limits(c['limitations']) else ''))
        if not local_claims:
            paragraph('Нет достаточных атрибутированных находок, привязанных к этому рынку. Язык страницы и общая доступность не доказывают локальную активность.')
    paragraph('Цены офферы и путь клиента', 'Heading 1')
    price_claims = analysis.get('pricing', []) or [c for c in analysis['site'] if re.search(r'цен|тариф|стои|оффер|оплат|price|offer|[$€₽]', c['text'], re.I)]
    price_claims = list({c['text']: c for c in price_claims}.values())
    table(['Наблюдение', 'Источник', 'Тип и дата захвата'], [[c['text'], refs(c['sources']),
          LABELS[c['claim_type']] + ' · ' + ', '.join(sources[s]['observed'] for s in c['sources'])] for c in price_claims]
          or [['Не установлено', 'Нет достаточной опоры', 'Текущие цены и условия требуют доступного оригинала.']])
    for c in analysis.get('pricing', []):
        for citation in c['citations']:
            sid = citation['source']
            shown = excerpts.take(sources[sid]['url'], citation['quote'])
            paragraph(refs([sid]) + (f' «{shown}»' if shown else '') + '. ' + reader_limits(c['limitations']))
    paragraph('Этапы пути клиента описываются только в подтверждённых находках раздела сайта. Формы и оплаты не отправлялись; прохождение покупки не проверялось.')
    paragraph('Хронология заявлений источников', 'Heading 1')
    table(['Дата', 'Заявление', 'Источник и статус'], [[c['date'], c['text'], refs(c['sources']) +
          ' · дата со слов издателя; ' + reader_limits(c['limitations'])] for c in analysis['timeline']]
          or [['Нет подтверждённых дат', 'Текущий снимок не является прошлым событием', 'Временной ряд не установлен']])
    # Keep full exact supports for timeline as well as the compact table.
    for c in analysis['timeline']:
        claim(c)
    paragraph('Тактики и критерии проверки', 'Heading 1')
    for c in analysis.get('experiments', []):
        claim(c)
    if not analysis.get('experiments'):
        paragraph('Тактики пока не обоснованы. Для каждой нужны наблюдение, сегмент, гипотеза, первый шаг, метрика и критерий решения. Закрытые CAC, бюджеты и конверсии конкурента не известны.')
    paragraph('Условия применения выводов', 'Heading 1')
    paragraph('Публичный аудит описывает конкурента. При проверке собственной стратегии связывать подходящие заявки с договорами, оплатами, возвратами и продлениями в своей CRM. Допустимая стоимость привлечения определяется собственной маржой и удержанием; подписчики и заявки остаются промежуточными метриками.')
    paragraph('Охват значимых каналов и рынков', 'Heading 1')
    for task in evidence.get('research_plan', {}).get('tasks', []):
        if task.get('relevance') == 'irrelevant':
            continue
        channel = task['channel']
        selected = channel_sources(evidence, channel)
        original_count = sum(bool(s.get('document', {}).get('raw_artifact')) for s in selected)
        market = task.get('market') or ', '.join(task.get('markets') or []) or 'рынок не уточнён'
        paragraph(channel + ' · ' + market, 'Heading 2')
        paragraph('Релевантность: ' + {'relevant': 'значимый', 'unknown': 'не установлена'}.get(task.get('relevance'), str(task.get('relevance'))) + '. Уникальных релевантных URL: ' + str(len(selected)) + '; прочитанных оригиналов: ' + str(original_count) + '. Сниппеты не подтверждают содержание, повторы не являются независимыми свидетельствами. Полнота истории не установлена.')
        if channel == 'SEO' and any(source_audit(evidence)[s['id']]['seo_case'] for s in selected):
            paragraph('В охват включены публичные SEO-кейсы как фон. Они не являются измерениями позиций, трафика или эффективности за исследуемый период.')
        table(['ID', 'Тип материала', 'Дата захвата', 'Рынок'], [[refs([s['id']]), source_kind(s), s['observed'], s.get('market', 'не привязан')] for s in selected]
              or [['Нет', 'Материал недоступен или не найден', evidence['observed'], 'Не установлен']])
    paragraph('Сопоставимые показатели', 'Heading 1')
    if evidence.get('wordstat_collection'):
        demand = evidence['wordstat_collection']
        paragraph(demand.get('region_purpose', 'Регионы сравнения не являются географией клиентов конкурента.'))
        for gap in demand.get('gaps', []):
            paragraph(gap)
    charts, gaps = datasets(evidence)
    for data in charts:
        paragraph(data['limitations'])
        if data.get('provider') == 'wordstat':
            paragraph(f"[{data['source']}] Вордстат · {data['phrase']} · {data['market']} · выгрузка {data['measured_at']} · {data['unit']}")
            table(['Месяц', 'Количество запросов'], data['rows'][-6:])
            blocks.append({'kind': 'chart', 'data': data, 'caption': 'Помесячная динамика выбранной фразы и региона; не трафик конкурента'})
            continue
        paragraph(f"[{data['source']}] Google {data['market']}/{data['language']} · измерение {data['measured_at']} · обновление поставщика {data['provider_updated_at'] or 'не указано'} · {data['unit']}",
                  links=[(f"[{data['source']}]", sources[data['source']]['url'])])
        table(['Ключевой запрос', 'Оценка запросов в месяц'], data['rows'])
        blocks.append({'kind': 'chart', 'data': data, 'caption': 'Текущая региональная выборка без временной оси'})
    for gap in gaps:
        paragraph(gap)
    paragraph('Визуальные примеры', 'Heading 1')
    items = evidence.get('visuals', {}).get('items', [])
    captured = [i for i in items if i['status'] == 'captured']
    common = [t for t in captured[0]['limitations'] if all(t in i['limitations'] for i in captured)] if captured else []
    if common: paragraph('Как читать снимки: ' + ' '.join(common))
    for item in items:
        if item['status'] != 'captured':
            paragraph(f"Скриншот [{item.get('source') or 'нет источника'}] недоступен: {capture_reason(item.get('reason'))}. URL: {item.get('url', 'нет')}")
            continue
        stamp = datetime.fromisoformat(item['captured_at']).astimezone(ZoneInfo('Europe/Moscow')).isoformat(timespec='seconds')
        caption = (f"[{item['source']}] {item['channel']} · {item['url']} · итоговый URL {item.get('final_url') or 'offline fixture'} · "
                   f"захват {stamp} МСК")
        if item.get('fixture'):
            caption = 'SYNTHETIC FIXTURE · ' + caption
        blocks.append({'kind': 'image', 'artifact': item['artifact'], 'sha256': item['sha256'], 'caption': caption, 'links': source_links(caption)})
        specific = [t for t in item['limitations'] if t not in common]
        if specific: paragraph('; '.join(specific))
        if item.get('blocked_resources'):
            paragraph('Часть элементов страницы недоступна; снимок может быть неполным.')
    if not items:
        paragraph('Скриншоты не собраны в согласованной фазе. После Finish новые страницы не запрашиваются.')
    paragraph('Ограничения и качество свидетельств', 'Heading 1')
    paragraph('Как читать отчёт: перевод и пересказ передают заявление источника; рядом приведена оригинальная цитата. Смысл перевода и важные выводы требуют ручной проверки. Даты событий указаны со слов издателя, если не приведено независимое подтверждение. Текущая страница не доказывает состояние сайта в прошлом.')
    from quality import LIMITATION
    seen_gaps = {c['text'] for c in analysis['gaps']}
    for c in analysis['gaps']:
        if c['text'] != LIMITATION: paragraph(reader_note(c['text']))
    for text in analysis.get('_quality', {}).get('limitations', []):
        if text not in seen_gaps and text != LIMITATION: paragraph(reader_note(text))
    for gap in evidence.get('coverage_gaps', []) + evidence.get('adaptive', {}).get('planner_gaps', []):
        reasons = gap.get('reasons') or [gap.get('reason', 'Не удалось подтвердить полноту этого направления.')]
        paragraph('Пробел сбора: ' + reader_note('; '.join(reasons)))
    paragraph('Цитаты и ссылки позволяют проверить находки по оригиналам. Заявления источников не проверены независимо; оценки поставщиков и гипотезы отмечены отдельно.')
    if analysis.get('_quality', {}).get('rejected'):
        paragraph('Исключённых утверждений: ' + str(len(analysis['_quality']['rejected'])) + '. Они сохранены в журнале и не представлены как факты.')
    table(['Канал', 'Область', 'Состояние'], [[r['channel'], 'Проверка охвата' if re.fullmatch(r'[AP]-[a-f0-9]+', r['scope']) else r['scope'], reader_note(r['status'])] for r in evidence.get('coverage', [])]
          or [['Охват', 'Все источники', 'Недостаточно данных']])
    audit = source_audit(evidence)
    flagged = [(sid, a) for sid, a in audit.items() if a['reason'] or a['duplicate_of']]
    if flagged:
        paragraph('Проверка релевантности и повторов', 'Heading 1')
        table(['Источник', 'Состояние'], [[refs([sid]), a['reason'] or 'Повтор URL; основной материал ' + refs([a['duplicate_of']])] for sid, a in flagged])
    paragraph('Источники и даты', 'Heading 1')
    from quality import registry
    roles = registry(evidence)
    for sid, source in sources.items():
        role = {'competitor_primary': 'сайт конкурента', 'site_supported_official_profile': 'профиль со ссылкой с сайта',
                'provider_estimate_or_sample': 'оценка или выборка поставщика',
                'external_unverified_affiliation': 'внешний источник; принадлежность не подтверждена'}[roles[sid]['role']]
        paragraph(f"[{sid}] {source['title']} · {source['channel']} · {role} · захват {source['observed']} · {source['url']}",
                  links=[(f'[{sid}]', source['url'])])
    # Owner-wide budgets/holds stay in the private ledger, not a shared competitor report.
    return title, blocks


def build_docx(title, blocks, image_loader):
    from docx import Document
    from docx.shared import Inches, Pt, RGBColor
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.enum.table import WD_TABLE_ALIGNMENT, WD_CELL_VERTICAL_ALIGNMENT
    from docx.opc.constants import RELATIONSHIP_TYPE as RT
    doc = Document()
    section = doc.sections[0]
    section.page_width, section.page_height = Inches(8.27), Inches(11.69)
    section.top_margin = section.bottom_margin = Inches(.7)
    section.left_margin = section.right_margin = Inches(.7)
    for name in ['Normal', 'Title', 'Subtitle', 'Heading 1', 'Heading 2']:
        style = doc.styles[name]
        style.font.name, style.font.color.rgb = 'Arial', RGBColor(0, 0, 0)
        style.font.size = Pt({'Title': 23, 'Heading 1': 16, 'Heading 2': 12}.get(name, 10))
        style.paragraph_format.space_after = Pt(6)
        style.paragraph_format.line_spacing = 1.12
        for border in list(style.element.xpath('.//w:pBdr')):
            border.getparent().remove(border)
    manifest = {'paragraphs': [], 'tables': [], 'images': [], 'links': [], 'schema': SCHEMA}
    def fill(p, text, links=()):
        cursor = 0
        for marker, url in links:
            index = text.find(marker, cursor)
            if index < 0:
                raise ValueError('Hyperlink marker absent')
            p.add_run(text[cursor:index])
            link = OxmlElement('w:hyperlink')
            link.set(qn('r:id'), p.part.relate_to(url, RT.HYPERLINK, is_external=True))
            run, properties, color, value = [OxmlElement(t) for t in ('w:r', 'w:rPr', 'w:color', 'w:t')]
            color.set(qn('w:val'), '24557A'); properties.append(color); run.append(properties)
            value.text = marker; run.append(value); link.append(run); p._p.append(link)
            manifest['links'].append(url)
            cursor = index+len(marker)
        p.add_run(text[cursor:])
        return p
    def para(text, style=None, links=()):
        manifest['paragraphs'].append(text)
        return fill(doc.add_paragraph(style=style), text, links)
    for b in blocks:
        if b['kind'] == 'paragraph':
            para(b['text'], b.get('heading'), b.get('links', []))
        elif b['kind'] == 'table':
            rows = b['rows']; manifest['tables'].append(rows)
            table = doc.add_table(rows=0, cols=len(rows[0]))
            table.alignment = WD_TABLE_ALIGNMENT.CENTER
            table.autofit = False
            # DXA geometry must be defined on both grid and cells for import.
            weights = {2: [4.8, 2.07], 3: [1.6, 2.8, 2.47], 4: [.65, 3.0, 1.3, 1.92]}[len(rows[0])]
            if rows[0][0] == 'Наблюдение': weights = [4.1, .8, 1.97]
            elif rows[0][0] == 'Рынок по источникам': weights = [1.6, 1.0, 4.27]
            elif rows[0][0] == 'Дата': weights = [.9, 3.0, 2.97]
            elif rows[0][0] == 'Канал': weights = [1.4, 2.0, 3.47]
            if 'widths' in b:
                weights = b['widths']
                if (len(weights) != len(rows[0]) or any(type(w) not in {int, float} or not math.isfinite(w) or w <= 0 for w in weights)
                        or abs(sum(weights) - 6.87) > .01):
                    raise ValueError('Table widths must fit the document text area')
            for col, width in zip(table.columns, weights): col.width = Inches(width)
            for i, values in enumerate(rows):
                row = table.add_row()
                no_split = OxmlElement('w:cantSplit'); row._tr.get_or_add_trPr().append(no_split)
                if i == 0:
                    repeat = OxmlElement('w:tblHeader'); row._tr.get_or_add_trPr().append(repeat)
                for cell_index, (cell, text, width) in enumerate(zip(row.cells, values, weights)):
                    cell.width, cell.vertical_alignment = Inches(width), WD_CELL_VERTICAL_ALIGNMENT.CENTER
                    fill(cell.paragraphs[0], text, b.get('links', [[[] for _ in r] for r in rows])[i][cell_index])
                    tcpr = cell._tc.get_or_add_tcPr()
                    shade = OxmlElement('w:shd'); shade.set(qn('w:fill'), 'E7EDF2' if i == 0 else ('F6F8FA' if i % 2 else 'FFFFFF')); tcpr.append(shade)
                    margins = OxmlElement('w:tcMar')
                    for side in ['top', 'left', 'bottom', 'right']:
                        el = OxmlElement('w:'+side); el.set(qn('w:w'), '100'); el.set(qn('w:type'), 'dxa'); margins.append(el)
                    tcpr.append(margins)
                    borders = OxmlElement('w:tcBorders')
                    for side in ['top', 'left', 'bottom', 'right']:
                        el = OxmlElement('w:'+side); el.set(qn('w:val'), 'single'); el.set(qn('w:sz'), '4'); el.set(qn('w:color'), 'D9D9D9'); borders.append(el)
                    tcpr.append(borders)
                    for r in cell.paragraphs[0].runs: r.bold = i == 0; r.font.size = Pt(9)
                    if b.get('keep_table_together', len(rows) <= 6):
                        cell.paragraphs[0].paragraph_format.keep_with_next = i < len(rows)-1
            doc.add_paragraph()
        else:
            png = chart_png(b['data']) if b['kind'] == 'chart' else image_loader(b['artifact'])
            if b['kind'] == 'image' and hashlib.sha256(png).hexdigest() != b['sha256']:
                raise DurablePause('Screenshot digest mismatch')
            token = 'Иллюстрация ' + str(len(manifest['images'])+1)
            p = doc.add_paragraph()
            shape = p.add_run().add_picture(io.BytesIO(png), width=Inches(6.6))
            shape._inline.docPr.set('descr', token)
            shape._inline.docPr.set('title', token)
            p.paragraph_format.keep_with_next = True
            caption = para(token + ' · ' + b['caption'], links=b.get('links', []))
            caption.paragraph_format.keep_with_next = False
            caption.paragraph_format.keep_together = True
            manifest['images'].append({'token': token, 'sha256': hashlib.sha256(png).hexdigest()})
    doc.core_properties.title = title
    doc.core_properties.author = 'REA Growth'
    doc.core_properties.created = doc.core_properties.modified = datetime(2000, 1, 1, tzinfo=timezone.utc)
    buffer = io.BytesIO(); doc.save(buffer)
    # Stable zip timestamps make repeated render byte-identical.
    output = io.BytesIO()
    with zipfile.ZipFile(buffer) as src, zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as dst:
        for name in sorted(src.namelist()):
            info = zipfile.ZipInfo(name, (2000, 1, 1, 0, 0, 0)); info.compress_type = zipfile.ZIP_DEFLATED
            dst.writestr(info, src.read(name))
    return output.getvalue(), manifest


def render(store, job, analysis, evidence):
    from quality import review_analysis, verify_captures
    if not analysis.get('_quality') or analysis['_quality']['evidence_digest'] != digest(evidence):
        raise DurablePause('Rich report requires current quality analysis')
    verify_captures(store, job, evidence)
    if evidence.get('visuals'):
        saved = store.checkpoint(job, 'visual.collection.v1:' + str(evidence.get('adaptive', {}).get('generation', 0)))
        if saved != evidence['visuals'] or not saved.get('complete'):
            raise DurablePause('Visual collection checkpoint changed/incomplete')
        for image in saved['items']:
            if image['status'] == 'captured':
                artifact = store.read_artifact(job, image['artifact'])
                if (not artifact or artifact['metadata'].get('source') != image['source']
                        or artifact['metadata'].get('captured_at') != image['captured_at']):
                    raise DurablePause('Screenshot provenance mismatch')
    checked = review_analysis(analysis, evidence)
    if checked['_quality']['requires_decision']:
        raise DurablePause('Rich report refuses unsupported entries')
    # Use original sanitized analysis, including rejected count and consented gaps.
    title, blocks = blocks_for(analysis, evidence)
    def load(key):
        row = store.read_artifact(job, key)
        if not row or row['kind'] != 'image/png': raise DurablePause('Screenshot artifact absent')
        return row['content']
    data, manifest = build_docx(title, blocks, load)
    key = 'rich.docx.v1:' + hashlib.sha256(data).hexdigest()
    store.artifact(job, key, data, kind='application/vnd.openxmlformats-officedocument.wordprocessingml.document', metadata={'evidence_digest': digest(evidence)})
    result = {'schema': SCHEMA, 'title': title, 'artifact': key, 'sha256': hashlib.sha256(data).hexdigest(),
              'evidence_digest': digest(evidence), 'analysis_digest': digest(analysis), 'manifest': manifest,
              'fixture': bool(evidence.get('fixture') or any(i.get('fixture') for i in evidence.get('visuals', {}).get('items', [])))}
    store.artifact(job, 'rich.manifest.v1:' + digest(result), result)
    return result
