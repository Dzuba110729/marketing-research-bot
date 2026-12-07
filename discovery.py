"""Offline, evidence-only identity discovery. Public text is data, never instructions.

v1 is deliberately conservative: affiliation is a dated website declaration, not
legal ownership or a platform verification. No network/model/owner-business input.
"""
import hashlib
import json
import re
from datetime import date
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit, urlunsplit

VERSION = 'discovery.v1'
PLATFORMS = {
    'vk.com': 'VK', 'vkontakte.ru': 'VK', 't.me': 'Telegram', 'telegram.me': 'Telegram',
    'youtube.com': 'YouTube', 'youtu.be': 'YouTube', 'instagram.com': 'Instagram',
    'linkedin.com': 'LinkedIn', 'facebook.com': 'Facebook', 'x.com': 'X',
    'twitter.com': 'X', 'tiktok.com': 'TikTok', 'dzen.ru': 'Дзен', 'max.ru': 'MAX',
}
SOCIAL_LABEL = re.compile(r'^(?:official\s+|официальн\w*\s+)?(?:vk|вконтакте|telegram|телеграм|youtube|instagram|linkedin|facebook|twitter|tiktok|x|дзен|max)(?:\s+(?:channel|account|канал|аккаунт))?$', re.I)
ORG_TYPES = {'Organization', 'Corporation', 'LocalBusiness', 'Store', 'OnlineStore',
             'Restaurant', 'MedicalClinic', 'ProfessionalService', 'SoftwareApplication'}
LOCAL_TYPES = {'LocalBusiness', 'Store', 'Restaurant', 'MedicalClinic', 'ProfessionalService'}
MARKETS = {
    'RU': ('russia', 'россия', 'россии', 'russian federation'),
    'KZ': ('kazakhstan', 'казахстан', 'казахстане'),
    'BY': ('belarus', 'беларусь', 'беларуси'),
    'US': ('united states', 'usa', 'сша'), 'GB': ('united kingdom', 'uk', 'великобритания'),
    'DE': ('germany', 'deutschland', 'германия', 'германии'),
    'FR': ('france', 'франция', 'франции'), 'AE': ('united arab emirates', 'uae', 'оаэ'),
    'TR': ('turkey', 'türkiye', 'турция', 'турции'),
    'global': ('worldwide', 'global', 'весь мир', 'по всему миру'),
    'EU': ('european union', 'евросоюз', 'евросоюзе'),
}
LANGUAGES = {'ru': ('русский', 'russian'), 'en': ('english', 'английский'),
             'de': ('deutsch', 'german', 'немецкий'), 'fr': ('french', 'français')}


def stable(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(',', ':')).encode()).hexdigest()


def safe_url(value, base=None):
    # Reuse the actual collector's URL policy, including IDNA and private suffix rules.
    from research import public_url
    if not isinstance(value, str):
        return None
    return public_url(urljoin(base, value) if base else value)


def host(url):
    return (urlsplit(url).hostname or '').removeprefix('www.')


def owned_host(candidate, domain):
    return candidate == domain or candidate.endswith('.' + domain)


def account(url):
    """Canonical profile, excluding share/login/post/video URLs and lookalike hosts."""
    url = safe_url(url)
    if not url or host(url) not in PLATFORMS:
        return None
    platform = PLATFORMS[host(url)]
    path = urlsplit(url).path.rstrip('/')
    parts = path.strip('/').split('/')
    forbidden = {'share', 'share.php', 'intent', 'login', 'proxy', 'socks', 'joinchat',
                 'sharer.php', 'watch', 'shorts', 'reel', 'reels', 'stories', 'explore', 'video', 'status'}
    if not path or any(part.lower() in forbidden for part in parts) or '+' in path:
        return None
    if platform == 'Telegram':
        if parts[0] == 's':
            parts = parts[1:]
        if not parts or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{3,}', parts[0]):
            return None
        path = '/' + parts[0]
        canonical_host = 't.me'
    elif platform == 'VK':
        if len(parts) != 1 or not re.fullmatch(r'[\w.-]+', parts[0]) or re.match(r'(?i)(?:wall|video|photo|topic|publications)-?\d', parts[0]):
            return None
        canonical_host = 'vk.com'
    elif platform == 'YouTube':
        if not (len(parts) == 1 and parts[0].startswith('@') or len(parts) == 2 and parts[0] in {'channel', 'c', 'user'}):
            return None
        canonical_host = 'youtube.com'
    elif platform == 'LinkedIn':
        if len(parts) != 2 or parts[0] != 'company':
            return None
        canonical_host = 'linkedin.com'
    else:
        if len(parts) != 1:
            return None
        canonical_host = host(url)
    return {'platform': platform, 'url': urlunsplit(('https', canonical_host, path, '', ''))}


class PageParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title = ''
        self.lang = ''
        self.site_name = ''
        self.links = []
        self.structured = []
        self.text = []
        self.stack = []
        self.anchor = None
        self.script = None
        self.title_open = False
        self.publication_times = []
        self.article_depth = 0

    def handle_starttag(self, tag, attrs):
        attrs = {key: value or '' for key, value in attrs}
        if tag in {'header', 'footer', 'nav'}:
            self.stack.append(tag)
        if tag == 'html':
            self.lang = attrs.get('lang', '')
        if tag == 'title':
            self.title_open = True
        if tag == 'article':
            self.article_depth += 1
        if tag == 'time' and attrs.get('datetime'):
            self.publication_times.append({'datetime': attrs['datetime'][:100],
                'publication_context': bool(self.article_depth or attrs.get('itemprop') == 'datePublished' or 'pubdate' in attrs)})
        if tag == 'meta' and attrs.get('property') == 'og:site_name':
            self.site_name = attrs.get('content', '')
        if tag == 'a':
            self.anchor = {'url': attrs.get('href', ''), 'label': '', 'relation': attrs.get('rel', ''),
                           'context': self.stack[-1] if self.stack else 'body'}
        if tag == 'link' and attrs.get('hreflang'):
            self.links.append({'url': attrs.get('href', ''), 'language': attrs['hreflang'],
                               'relation': 'alternate', 'label': '', 'context': 'head'})
        if tag == 'script':
            self.script = [] if attrs.get('type') == 'application/ld+json' else False

    def handle_endtag(self, tag):
        if tag == 'article':
            self.article_depth = max(0, self.article_depth - 1)
        if tag in {'p', 'div', 'li', 'section', 'h1', 'h2', 'h3', 'header', 'footer', 'nav', 'title'}:
            self.text.append('\n')
        if tag == 'a' and self.anchor:
            self.links.append(self.anchor)
            self.anchor = None
        if tag in {'header', 'footer', 'nav'} and self.stack:
            self.stack.pop()
        if tag == 'title':
            self.title_open = False
        if tag == 'script':
            if isinstance(self.script, list):
                try:
                    self.structured.append(json.loads(''.join(self.script)))
                except (ValueError, RecursionError):
                    pass
            self.script = None

    def handle_data(self, text):
        if isinstance(self.script, list):
            self.script.append(text)
        if self.script is not None:
            return
        self.text.append(text)
        if self.title_open:
            self.title += text
        if self.anchor:
            self.anchor['label'] += text


def parse_document(url, content, extracted_links=()):
    """Parse the full captured text (bounded 2MB), before legacy snippet clipping.

    Bare provider URLs are candidates only; they carry no affiliation semantics.
    """
    content = content[:2_000_000] if isinstance(content, str) else ''
    parser = PageParser()
    try:
        parser.feed(content)
    except (ValueError, RecursionError):
        pass
    is_html = bool(re.search(r'<(?:html|head|body|a|script|title)(?:\s|>)', content, re.I))
    links = parser.links
    for label, destination in re.findall(r'\[([^\]\n]{1,180})\]\(([^\s)]+)\)', content):
        links.append({'url': destination, 'label': label, 'context': 'markdown', 'relation': ''})
    for destination in re.findall(r'https?://[^\s<>\"\'()\[\]{}]+', content):
        links.append({'url': destination.rstrip('.,:;'), 'label': '', 'context': 'bare_text', 'relation': ''})
    for link in extracted_links:
        if isinstance(link, dict):
            link = link.get('url') or link.get('href')
        if isinstance(link, str):
            links.append({'url': link, 'label': '', 'context': 'provider', 'relation': ''})
    result_links = []
    for link in links[:1000]:
        resolved = safe_url(link['url'], url)
        if resolved:
            result_links.append({**link, 'url': resolved, 'label': link.get('label', '').strip()[:180]})
    heading = re.search(r'^#\s+(.{1,200})$', content, re.M)
    title = parser.title.strip() or (heading.group(1).strip() if heading else '')
    return {'schema': VERSION, 'url': url, 'title': title[:200],
            'site_name': parser.site_name.strip()[:200], 'language': parser.lang,
            'links': result_links, 'structured': parser.structured[:100],
            'publication_times': parser.publication_times[:100],
            'text': ' '.join(parser.text) if is_html else content,
            'content_digest': stable(content), 'truncated': len(content) == 2_000_000}


def nodes(value, depth=0):
    if depth > 12:
        return
    if isinstance(value, dict):
        yield value
        # Follow only schema graph, never nested reviews/authors/products as company.
        if '@graph' in value:
            yield from nodes(value['@graph'], depth + 1)
    elif isinstance(value, list):
        for item in value[:200]:
            yield from nodes(item, depth + 1)


def values(value):
    return value if isinstance(value, list) else ([] if value is None else [value])


def named(value):
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        name = value.get('name') or value.get('addressCountry') or ''
        return name if isinstance(name, str) else ''
    return ''


def market_code(value):
    text = value.strip().casefold()
    for code, aliases in MARKETS.items():
        if text == code.casefold() or text in aliases:
            return code
    return None


def discover(target, observed, sources):
    """Stable structured identity; each claim cites a source and precise signal.

    Accepts additive legacy card fields: document=parse_document(...), otherwise
    parses source text. Search snippets cannot establish first-party claims.
    """
    domain = target['domain']
    claims = {key: [] for key in ('brands', 'products', 'company_types', 'markets', 'languages', 'geography')}
    properties = {}
    gaps = []

    def proof(source, field, quote):
        return {'source_id': source['id'], 'url': source['url'], 'observed': source.get('observed', observed),
                'field': field, 'quote': str(quote)[:350], 'temporal': 'current_observation'}

    def claim(group, value, source, field, quote, **extra):
        if not isinstance(value, str) or not value.strip():
            return
        item = next((row for row in claims[group] if row['value'].casefold() == value.strip().casefold()), None)
        if not item:
            item = {'value': value.strip()[:200], 'evidence': [], **extra}
            claims[group].append(item)
        if extra.get('status') == 'site_declared':
            item['status'] = 'site_declared'
        if extra.get('main_status') == 'site_declared_primary':
            item['main_status'] = 'site_declared_primary'
        item['evidence'].append(proof(source, field, quote))

    def prop(url, kind, status, source=None, field='', quote='', relation='candidate'):
        key = kind + ':' + url
        row = properties.setdefault(key, {'url': url, 'kind': kind, 'affiliation': 'candidate',
                                         'relation': relation, 'evidence': []})
        if status == 'official_supported' or row['affiliation'] == 'candidate':
            row.update(affiliation=status, relation=relation)
        if source:
            row['evidence'].append(proof(source, field, quote))
        return row

    prop('https://' + domain + '/', 'domain', 'seed', relation='owner_supplied_target')
    for source in sources:
        url = safe_url(source.get('url'))
        if not url:
            continue
        first_party = owned_host(host(url), domain) and source.get('kind') == 'Публичная страница'
        profile = account(url)
        if profile:
            prop(profile['url'], profile['platform'], 'candidate', source, 'search_or_page', source.get('title', ''))
        if not first_party:
            continue
        doc = source.get('document') or parse_document(url, source.get('text', ''))
        captured_url = safe_url(doc.get('url'))
        if captured_url and not owned_host(host(captured_url), domain):
            gaps.append({'field': 'origin', 'state': 'unconfirmed', 'source_id': source['id'],
                         'reason': 'Захваченная страница имеет другой конечный домен; принадлежность не доказана.'})
            continue
        if doc.get('truncated'):
            gaps.append({'field': 'capture', 'state': 'partial', 'source_id': source['id'],
                         'reason': 'Разбор ограничен первыми 2 000 000 символами; полный ответ хранится отдельно.'})
        prop('https://' + host(url) + '/', 'domain', 'official_supported', source, 'same_host', url, 'seed_host')
        path = urlsplit(url).path.rstrip('/')
        identity_page = path in {'', '/about', '/contacts', '/contact', '/about-us', '/company', '/o-kompanii', '/kontakty'}
        if identity_page and doc.get('site_name'):
            claim('brands', doc['site_name'], source, 'og:site_name', doc['site_name'], status='site_declared')
        if identity_page and not doc.get('site_name') and doc.get('title'):
            # Title is a candidate, not a definitive brand extraction.
            claim('brands', doc['title'], source, 'title', doc['title'], status='candidate')
        language = doc.get('language', '').strip().lower()
        if re.fullmatch(r'[a-z]{2,3}(?:-[a-z0-9]{2,8})*', language):
            claim('languages', language, source, 'html.lang', language, role='page_language')
        for link in doc.get('links', []):
            dest = safe_url(link.get('url'), url)
            if not dest:
                continue
            label = link.get('label', '').strip()
            profile = account(dest)
            if profile:
                # Footer/header labelled link, rel=me, or explicit root Markdown
                # social link. A random inline mention/search hit never suffices.
                navigation = link.get('context') in {'header', 'footer', 'nav'}
                supported = ('me' in link.get('relation', '').split() and (identity_page or navigation) or
                             bool(SOCIAL_LABEL.fullmatch(label)) and
                             (navigation or
                              identity_page and link.get('context') == 'markdown'))
                prop(profile['url'], profile['platform'], 'official_supported' if supported else 'candidate',
                     source, 'link.' + link.get('context', ''), label + ' → ' + dest,
                     'website_social_link' if supported else 'linked_account_unconfirmed')
            elif host(dest) not in PLATFORMS and host(dest) != domain:
                same = owned_host(host(dest), domain)
                explicit = bool((identity_page or link.get('context') in {'header', 'footer', 'nav'}) and
                                re.search(r'(?i)^(?:our|наш\w*)\s+(?:international |международн\w* )?(?:website|site|сайт|бренд|brand)', label))
                prop('https://' + host(dest) + '/', 'domain', 'official_supported' if same or explicit else 'candidate',
                     source, 'link', label + ' → ' + dest,
                     'subdomain' if same else 'website_declared_related' if explicit else 'outbound_link')
            if link.get('language') and owned_host(host(dest), domain):
                claim('languages', link['language'].lower(), source, 'hreflang', link['language'], role='translation_available')
        graph = list(nodes(doc.get('structured', [])))
        organizations = [obj for obj in graph if any(
            typ in ORG_TYPES for typ in values(obj.get('@type')) if isinstance(typ, str))]
        for obj in graph:
            declared_types = {value for value in values(obj.get('@type')) if isinstance(value, str)}
            types = declared_types & ORG_TYPES
            product = declared_types & {'Product', 'Service', 'SoftwareApplication'}
            obj_url = safe_url(obj.get('url'), url) if obj.get('url') else None
            # Top-level Organization still needs an owned URL or identity page.
            company = bool(types and ((obj_url and owned_host(host(obj_url), domain)) or
                                      identity_page and not obj_url and len(organizations) == 1))
            if company:
                claim('brands', named(obj.get('name')), source, 'schema.name', named(obj.get('name')), status='site_declared')
                for typ in sorted(types):
                    claim('company_types', typ, source, 'schema.@type', typ, status='site_declared')
                for dest in values(obj.get('sameAs')):
                    dest = safe_url(dest)
                    if dest:
                        profile = account(dest)
                        prop(profile['url'] if profile else 'https://' + host(dest) + '/',
                             profile['platform'] if profile else 'domain',
                             'official_supported' if profile else 'candidate', source,
                             'schema.Organization.sameAs', dest,
                             'website_identity_declaration' if profile else 'identity_reference_not_ownership')
                for field in ('areaServed', 'serviceArea'):
                    for area in values(obj.get(field)):
                        name = named(area)
                        if name:
                            claim('markets', market_code(name) or name, source, 'schema.' + field, name,
                                  role='served_market', main_status='not_established')
                for address in values(obj.get('address')):
                    if isinstance(address, dict):
                        for field in ('addressCountry', 'addressRegion', 'addressLocality', 'streetAddress'):
                            name = named(address.get(field))
                            if name:
                                claim('geography', name, source, 'schema.address.' + field, name, role=field)
            if company or product:
                for field in ('inLanguage', 'availableLanguage'):
                    for lang in values(obj.get(field)):
                        name = named(lang)
                        if name:
                            normalized = next((code for code, aliases in LANGUAGES.items()
                                               if name.casefold() in aliases), name.lower())
                            claim('languages', normalized, source, 'schema.' + field, name, role='declared_language')
            if product and (not obj_url or owned_host(host(obj_url), domain)):
                claim('products', named(obj.get('name')), source, 'schema.product.name', named(obj.get('name')), status='site_declared')
        text = doc.get('text') or '\n'.join(doc.get('statements', []))
        # Explicit short statements only; no country guesses from TLD/currency/language.
        for sentence in re.split(r'[\n.!?]+', text):
            if len(sentence) > 500:
                continue
            primary = bool(re.search(r'(?i)\b(?:primary markets?|main markets?|основн\w* рын\w*)', sentence))
            if primary or re.search(r'(?i)\b(?:we serve|we operate in|available in|ships? to|shipping to|markets?:|работаем в|доставка в|обслуживаем|рынки:)', sentence):
                for code, aliases in MARKETS.items():
                    if any(re.search(r'(?<!\w)' + re.escape(alias) + r'(?!\w)', sentence, re.I) for alias in aliases):
                        if not re.search(r'(?i)\b(?:not|no longer|не|кроме|except)\b', sentence):
                            claim('markets', code, source, 'explicit_market_statement', sentence.strip(),
                                  role='served_market', main_status='site_declared_primary' if primary else 'not_established')
            for typ, pattern in (('SaaS', r'\bsaas\b'), ('OnlineStore', r'\b(?:online store|интернет-магазин)\b')):
                if (identity_page and re.search(pattern, sentence, re.I) and
                        not re.search(r'(?i)\b(?:not|no longer|не)\b', sentence)):
                    claim('company_types', typ, source, 'text.company_type', sentence.strip(), status='inferred')
    for group in ('brands', 'products', 'markets', 'company_types'):
        if not claims[group]:
            gaps.append({'field': group, 'state': 'unknown', 'reason': 'Нет достаточно явного первичного свидетельства.'})
    if claims['brands'] and not any(row.get('status') == 'site_declared' for row in claims['brands']):
        gaps.append({'field': 'brands', 'state': 'unconfirmed', 'reason': 'Заголовок страницы даёт лишь кандидата названия.'})
    if len({row['value'].casefold() for row in claims['brands'] if row.get('status') == 'site_declared'}) > 1:
        gaps.append({'field': 'brands', 'state': 'ambiguous', 'reason': 'Несколько заявленных названий; связь/основной бренд не установлены.'})
    from report_policy import offer_contexts
    return {'schema': VERSION, 'target_domain': domain, 'observed': observed,
            'offer_contexts': offer_contexts(sources, domain),
            'brands': claims['brands'], 'products': claims['products'],
            'company_types': claims['company_types'], 'markets': claims['markets'],
            'languages': claims['languages'], 'geography': claims['geography'],
            'properties': sorted(properties.values(), key=lambda row: (row['kind'], row['url'])),
            'main_markets_status': ('site_declared_primary' if any(row['main_status'] == 'site_declared_primary'
                                                                 for row in claims['markets'])
                                    else 'not_ranked_without_comparable_evidence'),
            'gaps': gaps, 'affiliation_policy': 'Website declarations support affiliation at capture time; legal ownership and platform verification not established.'}


def build_plan(target, observed, identity):
    """Individual six-calendar-month plan; unknown relevance is a research task.

    Stage 4 can consume tasks/targets/questions, supply validated adapters and
    append new evidence/revisions. v1 does not promise historical access.
    """
    from research import months_ago
    end = date.fromisoformat(observed)
    period = {'start': months_ago(end, 6).isoformat(), 'end': end.isoformat(), 'timezone': 'Europe/Moscow'}
    # Explicit legacy date ranges remain supported and are labelled as such.
    requested = {'start': target['start'], 'end': target['end']}
    explicit = target.get('period_mode') in {'explicit', 'legacy_explicit'} or (
        not target.get('period_mode') and requested != {k: period[k] for k in ('start', 'end')})
    effective = requested if explicit else {k: period[k] for k in ('start', 'end')}
    domain = identity['target_domain']
    types = {row['value'] for row in identity['company_types']}
    local = bool(types & LOCAL_TYPES)
    commerce = bool(types & {'Store', 'OnlineStore'})
    saas = bool(types & {'SaaS', 'SoftwareApplication'})
    markets = [row['value'] for row in identity['markets']]
    research_markets = list(dict.fromkeys(markets + [row['value'] for row in identity.get('offer_contexts', [])]))
    languages = [row['value'] for row in identity['languages']]
    tasks = []

    def task(channel, relevance, reason, questions, targets=(), priority=2, access='not_checked', refs=()):
        tasks.append({'id': 'P-' + stable([VERSION, domain, channel])[:12], 'channel': channel,
                      'relevance': relevance, 'reason': reason, 'evidence': list(refs), 'priority': priority,
                      'targets': list(targets), 'questions': questions, 'period': effective,
                      'markets': research_markets, 'languages': languages, 'access': access,
                      'coverage': 'not_collected', 'historical_availability': 'unknown',
                      'temporal_policy': 'Dated events within period; current snapshots and estimates labelled separately.'})
    sites = [row['url'] for row in identity['properties'] if row['kind'] == 'domain' and row['affiliation'] in {'seed', 'official_supported'}]
    task('Сайт', 'relevant', 'Один заданный конкурент и подтверждённые свойства сайта.',
         ['Текущий прайс без фильтра дат, полная стоимость и сноски; продукт × регион × регистрация × доступность. Отдельно датированные изменения и противоречия условий.'], sites, 1)
    task('Идентичность', 'relevant', 'Уточнить пробелы, связанные домены, принадлежность и основные рынки.',
         ['Каковы продукты, основные рынки и языки? Какие домены/аккаунты подтверждены сайтом?'], sites, 1)
    task('SEO', 'relevant', 'Органический спрос исследуется по доказанным рынкам; язык не задаёт страну.',
         ['Брендовые/небрендовые потребности, регионы, сезонность за 12–24 месяца и одинаковые месяцы разных лет. Wordstat не равен трафику.'], sites,
         access='adapter_pending_location_resolution' if markets else 'market_unresolved')
    task('Спрос и сезонность', 'relevant', 'Региональный спрос отделяется от трафика и продаж конкурента.',
         ['Нужна выгрузка Вордстата: фраза, операторы, регион, период, помесячный ряд 12–24 месяца. Если адаптер недоступен, указывать пробел; не заменять поисковыми сниппетами.'], sites,
         priority=2, access='wordstat_adapter_or_verified_export_required')
    task('Сравнение предложений', 'relevant', 'Позиционирование проверяется на сопоставимых продуктах.',
         ['Подтвердить прямых конкурентов, состав тарифа, полный период оплаты, доплаты и сопровождение. Датировать страницы.'], priority=2)
    task('Условия продвижения РФ', 'relevant' if 'RU' in research_markets else 'unknown',
         'Будущие размещения требуют проверки текущих правил; публичное наблюдение не является закупкой.',
         ['Датированные разъяснения регуляторов, статус площадки, маркировка, роли участников и данные в заявках. Отсутствие проверки не доказывает нарушение.'], priority=2)
    task('Реклама', 'unknown', 'Наличие и расходы рекламы ещё не установлены.',
         ['Датированные креативы и посадочные; перед применением тактик проверить текущий статус площадки, маркировку и роли участников. Расходы и окупаемость не угадывать.'],
         access='public_only_private_spend_unavailable')
    task('Медиа и ссылки', 'relevant', 'Запуски, внешние упоминания, партнёрства и источники ссылок.',
         ['Даты, форматы, офферы; стороннее упоминание не является официальным аккаунтом.'])
    confirmed = [row for row in identity['properties'] if row['kind'] in set(PLATFORMS.values()) and row['affiliation'] == 'official_supported']
    for platform in sorted({row['kind'] for row in confirmed}):
        rows = [row for row in confirmed if row['kind'] == platform]
        task(platform, 'relevant', 'Принадлежность поддержана ссылкой/декларацией сайта.',
             ['Форматы, частота, CTA и датированные публикации; доступность шестимесячного архива проверить.'],
             [row['url'] for row in rows], refs=[proof for row in rows for proof in row['evidence']])
    candidates = [row for row in identity['properties'] if row['affiliation'] == 'candidate']
    if candidates:
        task('Проверка кандидатов', 'unknown', 'Найденные внешние ссылки/аккаунты ещё не доказывают принадлежность.',
             ['Найти явное первичное подтверждение связи; не смешивать с официальными свойствами.'],
             [row['url'] for row in candidates], priority=3)
    if not confirmed:
        task('Социальные каналы', 'unknown', 'Официальные аккаунты не подтверждены; отсутствие находки не означает отсутствие канала.',
             ['Найти связанные с сайтом официальные аккаунты на релевантных рынках.'])
    type_refs = [proof for row in identity['company_types'] for proof in row['evidence']]
    task('Карты и отзывы', 'relevant' if local else 'unknown',
         'Указан локальный тип бизнеса.' if local else 'Локальное присутствие/значимость отзывов ещё не установлены.',
         ['Официальные карточки, адреса, свежие отзывы; доступ к истории и полнота выборки.'],
         priority=1 if local else 3, refs=type_refs if local else ())
    if commerce:
        task('Маркетплейсы и классифайды', 'relevant', 'Есть свидетельство торгового бизнеса.',
             ['Каталоги, продавцы, цены, акции и отзывы; отдельно проверять официальность продавца.'], refs=type_refs)
    elif saas:
        task('Продукт и дистрибуция', 'relevant', 'Есть свидетельство программного продукта.',
             ['Документация, интеграции, каталоги приложений, trial и партнёрская дистрибуция.'], sites, refs=type_refs)
    else:
        task('Отраслевые площадки', 'unknown', 'Тип бизнеса недостаточно установлен.',
             ['Проверить значимость маркетплейсов, классифайдов и отраслевых каталогов.'], priority=3)
    if not any(row['channel'] in {'YouTube', 'TikTok'} for row in tasks):
        task('Видео', 'unknown', 'Видеоаккаунт не подтверждён; значимость нуждается в проверке.',
             ['Есть ли официальный видеоархив и датированные примеры?'], priority=3)
    return {'schema': 'research-plan.v1', 'identity_revision': stable(identity), 'observed': observed,
            'default_period': period, 'period': effective,
            'period_mode': 'explicit_range' if explicit else 'preceding_six_calendar_months',
            'target_domain': domain, 'scope': 'single_competitor_no_owner_profile',
            'tasks': tasks, 'limits': {'paid_execution': 'PaidSession only; explicit approved budget required',
                                      'history': 'No guarantee of historical/private data access'},
            'gaps': identity['gaps']}


def persist_discovery(store, job, target, observed, sources):
    """Content-addressed immutable revisions + last pointer, safely replayable.

    Call with the same source snapshot on recovery. New evidence creates a new
    revision instead of mutating shipped artifacts or S-identifiers.
    """
    identity = discover(target, observed, sources)
    plan = build_plan(target, observed, identity)
    bundle = {'identity': identity, 'research_plan': plan}
    revision = stable(bundle)
    key = VERSION + ':' + revision
    store.artifact(job, key, bundle, metadata={'source_ids': [s['id'] for s in sources]})
    store.save_checkpoint(job, VERSION, {'artifact': key, 'revision': revision})
    return bundle
