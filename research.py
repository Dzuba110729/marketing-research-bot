import base64
import binascii
import json
import os
import re
import urllib.parse
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal
from uuid import uuid4

from http_api import APIError, request
from configuration import pilot_budget

DOMAIN_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
URL_PATTERN = re.compile(r"https?://[^\s<>\"'()\[\]{}]+")
SOCIAL = {"vk.com": "VK", "vkontakte.ru": "VK", "t.me": "Telegram", "telegram.me": "Telegram"}


@dataclass(frozen=True)
class Target:
    domain: str
    url: str
    start: str
    end: str
    period_mode: str = 'legacy_explicit'


def public_url(text):
    if not isinstance(text, str) or len(text) > 2048 or re.search(r"[\s\\\x00-\x1f\x7f]", text):
        return None
    try:
        parts = urllib.parse.urlsplit(text)
        host = (parts.hostname or "").rstrip(".").encode("idna").decode()
        labels = host.split(".")
        if (parts.scheme not in {"http", "https"} or not parts.netloc
                or parts.username is not None or parts.password is not None
                or parts.port not in (None, 80 if parts.scheme == "http" else 443)
                or len(host) > 253 or len(labels) < 2
                or not all(DOMAIN_LABEL.fullmatch(label) for label in labels)
                or labels[-1].isdigit()
                or labels[-1] in {"local", "localhost", "internal", "test", "invalid", "example", "onion", "lan"}):
            return None
    except (UnicodeError, ValueError):
        return None
    path = urllib.parse.quote(parts.path or "/", safe="/%:@!$&'()*+,;=-._~")
    query = urllib.parse.quote(parts.query, safe="/%?:@!$&'()*+,;=-._~")
    return urllib.parse.urlunsplit((parts.scheme, host, path, query, ""))


def months_ago(today, months):
    from calendar import monthrange

    year, month = divmod(today.year * 12 + today.month - 1 - months, 12)
    return today.replace(year=year, month=month + 1, day=min(today.day, monthrange(year, month + 1)[1]))


def parse_target(message, today):
    parts = message.strip().split()
    if len(parts) not in (1, 3):
        raise ValueError("Пришлите один домен или домен и две даты в формате ГГГГ-ММ-ДД.")
    candidate = parts[0] if "://" in parts[0] else f"https://{parts[0]}"
    url = public_url(candidate)
    if not url:
        raise ValueError("Пришлите публичную HTTP(S) ссылку или домен конкурента.")
    split = urllib.parse.urlsplit(url)
    if split.hostname.removeprefix("www.") in SOCIAL:
        raise ValueError("Пришлите сайт конкурента. Сообщества VK и каналы Telegram бот ищет по сайту.")
    if len(parts) == 3:
        if not all(re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) for value in parts[1:]):
            raise ValueError("Укажите даты в формате ГГГГ-ММ-ДД.")
        try:
            start, end = map(date.fromisoformat, parts[1:])
        except ValueError:
            raise ValueError("Проверьте даты.") from None
        if start > end or end > today or (end - start).days > 730:
            raise ValueError("Период должен быть до двух лет и заканчиваться не позже сегодняшнего дня.")
    else:
        start, end = months_ago(today, 6), today
    return Target(split.hostname.removeprefix("www."), url.split("?", 1)[0], start.isoformat(), end.isoformat(),
                  'explicit' if len(parts) == 3 else 'preceding_six_calendar_months')


def budget_micro():
    return pilot_budget().treg_micro


def clipped(value, limit):
    return value.strip()[:limit] if isinstance(value, str) else ""


def objects(value, depth=0):
    if depth > 7:
        return
    if isinstance(value, dict):
        yield value
        for key, item in value.items():
            if key not in {"raw", "_treg", "images", "metadata"}:
                yield from objects(item, depth + 1)
    elif isinstance(value, list):
        for item in value[:100]:
            yield from objects(item, depth + 1)


def search_rows(value):
    for item in objects(value):
        url = public_url(item.get("url") or item.get("link") or item.get("href"))
        title = clipped(item.get("title") or item.get("name"), 200)
        summary = clipped(item.get("snippet") or item.get("description") or item.get("content") or item.get("text"), 600)
        if url and (title or summary):
            yield url, title, summary


def yandex_rows(body):
    raw = base64.b64decode(body["rawData"], validate=True)
    if b"<!ENTITY" in raw or b"<!DOCTYPE" in raw:
        raise ValueError("Неподдерживаемый XML")
    root = ET.fromstring(raw)
    if root.find(".//error") is not None:
        raise ValueError("Яндекс вернул ошибку поиска")
    for item in root.findall(".//doc"):
        title = item.find("title")
        snippet = " ".join("".join(el.itertext()) for el in item.findall(".//passage"))
        url = public_url(item.findtext("url"))
        if url:
            yield url, clipped("".join(title.itertext()) if title is not None else "", 200), clipped(snippet, 600)


def dataforseo_result(value):
    if value.get("status_code") != 20000 or not value.get("tasks"):
        raise ValueError("DataForSEO не вернул успешную задачу")
    task = value["tasks"][0]
    if task.get("status_code") != 20000:
        raise ValueError("DataForSEO не вернул данные по запросу")
    return (task.get("result") or [{}])[0]


class Research:
    def __init__(self, target, observed, budget, token, session=None):
        self.target = target
        self.observed = observed
        self.remaining = budget
        self.token = token
        self.cards = []
        self.coverage = []
        self.calls = []
        self.known = set()
        self.session = session
        self.saved_sources = ({(row['channel'], row['kind'], row['url']): row
                               for row in session.store.sources(session.job)} if session else {})
        self.documents = {}
        self.execution_guard = None
        self.response_guard = None
        self.card_guard = None
        self.request_timeout = 25
        self.treg_timeout = 45

    def note(self, channel, scope, state, **details):
        self.coverage.append({"channel": channel, "scope": scope, "status": state, **details})

    def card(self, channel, kind, url, title, text, **details):
        url = public_url(url)
        key = channel, kind, url
        previous = self.saved_sources.get(key)
        if (key in self.known and previous and 'document' not in previous and
                'document' in details and previous['text'] == text):
            self.documents[previous['id']] = details['document']
        if url and text and key not in self.known:
            if self.card_guard:
                self.card_guard()
            numbers = [int(row['id'][1:]) for row in [*self.cards, *self.saved_sources.values()]
                       if re.fullmatch(r'S\d+', row['id'])]
            card = {
                "id": previous['id'] if previous else f"S{max(numbers, default=0) + 1:03}", "channel": channel,
                "kind": kind, "url": url, "title": title or url,
                "text": text, "observed": self.observed, **details,
            }
            # A stage 2 source is immutable. Enrich discovery independently,
            # without rewriting it or reassigning already-issued S identifiers.
            if previous and 'document' not in previous and 'document' in details and previous['text'] == text:
                self.documents[previous['id']] = details['document']
                card = previous
            if self.session:
                self.session.store.source(self.session.job, card)
            self.saved_sources[key] = card
            self.known.add(key)
            self.cards.append(card)
            return 1
        return 0

    def discovery_sources(self):
        return [{**row, 'document': self.documents[row['id']]} if row['id'] in self.documents else row
                for row in self.cards]

    def treg(self, endpoint, payload, cap_micro):
        if self.execution_guard:
            self.execution_guard(endpoint, payload, cap_micro)
            if self.remaining < cap_micro:
                from durable import BudgetBlocked
                raise BudgetBlocked('Недостаточно локального резерва для проверенного полного вызова.')
        cap = min(cap_micro, self.remaining)
        if cap <= 0:
            raise ValueError("лимит treg исчерпан")
        headers = {
            "X-Treg-Token": self.token,
            "X-Treg-Route-Max-Cost": f"{Decimal(cap) / 1_000_000:.6f}",
            "X-Treg-Meta": "feature=rea-growth-ru",
            "Idempotency-Key": str(uuid4()),
        }
        if endpoint.startswith("treg.web."):
            headers["X-Treg-Route-Prefer"] = "tinyfish"
            headers["X-Treg-Route-Waterfall"] = "0"
        if os.getenv("TREG_ORG"):
            headers["X-Treg-Org"] = os.environ["TREG_ORG"]
        def invoke(key):
            headers['Idempotency-Key'] = key
            body, response_headers = request("treg", f"https://treg.to/call/{endpoint}", payload=payload, headers=headers,
                                             timeout=self.treg_timeout)
            # Never persist authorization/request headers; retain billing metadata only.
            return {'body': body, 'headers': {name: response_headers.get(name, '') for name in
                    ('X-Treg-Cost-Micro', 'X-Treg-Call-Id')}}

        try:
            if self.session:
                saved = self.session.run('treg', endpoint, payload, cap, invoke)
                body, response_headers = saved['body'], saved['headers']
            else:
                saved = invoke(headers['Idempotency-Key'])
                body, response_headers = saved['body'], saved['headers']
        except APIError as exc:
            if exc.code is None or exc.code >= 500:
                self.remaining -= cap
                self.calls.append({"endpoint": endpoint, "uncertain_micro": cap})
            raise
        raw_cost = response_headers.get("X-Treg-Cost-Micro", "")
        call = {"endpoint": endpoint, "id": response_headers.get("X-Treg-Call-Id")}
        if isinstance(raw_cost, str) and raw_cost.isascii() and raw_cost.isdigit():
            cost = int(raw_cost)
            self.remaining -= cost
            call['cost_micro'] = cost
            if cost > cap:
                call['over_cap'] = True
        else:
            # A missing header can mean own-key billing, never evidence of free use.
            self.remaining -= cap
            call.update(uncertain_micro=cap, billing='missing_or_invalid_cost_header')
        self.calls.append(call)
        if self.response_guard:
            self.response_guard(body)
        if not isinstance(body, dict):
            raise ValueError("treg вернул неподдерживаемый ответ")
        if (body.get("_treg") or {}).get("incomplete"):
            raise ValueError("провайдер не вернул полный ответ")
        return body.get("output", body)

    def extract(self, channel, url):
        from discovery import parse_document, stable
        try:
            body = self.treg("treg.web.extract", {"url": url}, 15_000)
            if isinstance(body, str):
                content = body
                links = []
                captured_url = url
            else:
                items = list(objects(body))
                texts = [
                    item.get(key) for item in items for key in ("html", "markdown", "content", "text", "article")
                    if isinstance(item.get(key), str)
                ]
                content = max(texts, key=len, default="")
                links = [item.get("url") or item.get("href") for item in items]
                for item in items:
                    if isinstance(item.get("links"), list):
                        links.extend(item["links"][:100])
                page = body
                if isinstance(body, dict) and isinstance(body.get('pages'), list) and len(body['pages']) == 1 and isinstance(body['pages'][0], dict):
                    page = body['pages'][0]
                captured_url = (public_url(page.get('final_url') or page.get('url'))
                                if isinstance(page, dict) else None) or url
            document = parse_document(captured_url, content, links)
            parsed_text = document.pop('text')
            # Raw responses already live in PaidSession; keep full discovery input
            # separately too, without shipping it wholesale in model evidence.
            if self.session:
                raw_key = 'document.v1:' + stable([url, content])
                self.session.store.artifact(self.session.job, raw_key, {'url': url, 'content': content})
                document['raw_artifact'] = raw_key
            # Identity needs explicit statements beyond the old 5200-char snippet.
            # Store bounded statements rather than all raw content in a model card.
            document['statements'] = [s.strip() for s in re.split(r'[\n.!?]+', parsed_text)
                                      if len(s) <= 500 and re.search(
                                          r'(?i)we serve|we operate in|available in|shipping to|ships? to|markets?:|'
                                          r'primary markets?|main markets?|основн\w* рын\w*|'
                                          r'работаем в|доставка в|обслуживаем|рынки:|\bsaas\b|online store|интернет-магазин|'
                                          r'ФГОС|ОГЭ|ЕГЭ|аттестат|субсиди|регистраци', s)][:100]
            from report_policy import excerpt
            count = self.card(channel, "Публичная страница", url, document.get('title') or url,
                              excerpt(content, 5200), document=document)
            self.note(channel, url, "прочитана" if content else "нет извлечённого текста",
                      access='accessible' if content else 'no_content',
                      coverage='current_snapshot' if content else 'empty', historical_availability='unknown')
            links = [link for link in links if isinstance(link, str)]
            return clipped(content, 5200), links + [link['url'] for link in document['links']] + URL_PATTERN.findall(content)
        except (APIError, ValueError) as exc:
            self.note(channel, url, str(exc), access='error', coverage='unavailable', historical_availability='unknown')
            return "", []

    def search(self, channel, query, expected_hosts=()):
        try:
            count = 0
            payload = {'q': query, 'limit': 6, 'contents': False} if self.execution_guard else {'q': query}
            for url, title, summary in search_rows(self.treg("treg.web.search", payload, 15_000)):
                host = urllib.parse.urlsplit(url).hostname.removeprefix("www.")
                if expected_hosts and host not in expected_hosts:
                    continue
                count += self.card(channel, "Поисковый сниппет treg", url, title, summary or title)
                if count >= 6:
                    break
            self.note(channel, query, f"новых результатов: {count}",
                      access='search_accessible', coverage='search_snippets_only' if count else 'empty_search')
        except (APIError, ValueError) as exc:
            self.note(channel, query, str(exc), access='error', coverage='unavailable')

    def yandex_query(self, query):
        """One bounded v2 operation; no legacy three-query/allocation fallback."""
        from configuration import usd_micro
        from adaptive import ActionRejected
        reserve = usd_micro(os.environ, 'REA_YANDEX_REQUEST_RESERVE_USD')
        if not self.session or reserve > self.session.budget.yandex_micro:
            raise ActionRejected('Yandex reviewed reserve does not fit allocation')
        payload = {'query': {'searchType': 'SEARCH_TYPE_RU', 'queryText': query},
                   'region': '225', 'folderId': os.environ.get('YANDEX_FOLDER_ID', ''),
                   'responseFormat': 'FORMAT_XML',
                   'groupSpec': {'groupMode': 'GROUP_MODE_FLAT', 'groupsOnPage': '8'}}
        self.execution_guard('yandex.web.search.v2', payload, reserve)
        def invoke(key):
            data, _ = request('Яндекс', 'https://searchapi.api.cloud.yandex.net/v2/web/search',
                              headers={'Authorization': 'Api-Key ' + os.environ['YANDEX_API_KEY']},
                              payload=payload, timeout=self.request_timeout)
            return {'body': data}
        data = self.session.run('Яндекс', 'adaptive.web.search.v2', payload, reserve, invoke)['body']
        self.response_guard(data)
        try:
            rows = list(yandex_rows(data))
        except (KeyError, TypeError, ValueError, ET.ParseError, binascii.Error) as exc:
            raise ActionRejected('Invalid bounded Yandex XML response') from exc
        if len(rows) > 8:
            raise ActionRejected('Yandex returned more than eight results')
        for position, (url, title, snippet) in enumerate(rows, 1):
            self.card('SEO', 'Яндекс: текущий поисковый сниппет', url, title,
                      f'Позиция в полученной выдаче: {position}. {snippet}',
                      metric_semantics='search_position_current_not_history', market='RU',
                      paid_operation='adaptive.web.search.v2')
        self.note('SEO', query, f'Яндекс: получено результатов {len(rows)}',
                  access='search_accessible', coverage='search_snippets_only',
                  historical_availability='not_established')

    def yandex(self, domain):
        if not os.getenv("YANDEX_API_KEY") or not os.getenv("YANDEX_FOLDER_ID"):
            self.note("Яндекс", "Поисковая выдача", "YANDEX_API_KEY и YANDEX_FOLDER_ID не настроены")
            return
        for query in (f"site:{domain}", f'"{domain}"', f'"{domain}" -site:{domain}'):
            try:
                payload = {
                    "query": {"searchType": "SEARCH_TYPE_RU", "queryText": query},
                    "region": os.getenv("YANDEX_REGION", "225"),
                    "folderId": os.environ["YANDEX_FOLDER_ID"], "responseFormat": "FORMAT_XML",
                    "groupSpec": {"groupMode": "GROUP_MODE_FLAT", "groupsOnPage": "8"},
                }
                def invoke(key):
                    data, _ = request("Яндекс", "https://searchapi.api.cloud.yandex.net/v2/web/search", headers={
                        "Authorization": f"Api-Key {os.environ['YANDEX_API_KEY']}",
                    }, payload=payload)
                    return {'body': data}
                if self.session:
                    # Without a reviewed per-request estimate, hold the full allocation.
                    # Neither this amount nor the allocation is provider-enforced spend.
                    from configuration import usd_micro
                    reserve = (usd_micro(os.environ, 'REA_YANDEX_REQUEST_RESERVE_USD')
                               if os.getenv('REA_YANDEX_REQUEST_RESERVE_USD') else self.session.budget.yandex_micro)
                    data = self.session.run('Яндекс', 'web.search.v2', payload, reserve, invoke)['body']
                else:
                    data = invoke(None)['body']
                count = 0
                for position, (url, title, snippet) in enumerate(yandex_rows(data), 1):
                    count += self.card("Яндекс", f"Снимок выдачи • {query}", url, title,
                                       f"Позиция в полученной выдаче: {position}. {snippet}")
                self.note("Яндекс", query, f"новых результатов: {count}")
            except (APIError, ValueError, KeyError, TypeError, ET.ParseError, binascii.Error):
                self.note("Яндекс", query, "не удалось получить выдачу")

    def dataforseo(self, domain):
        try:
            result = dataforseo_result(self.treg("dataforseo.google.domain.ranked_keywords", [{
                "target": domain, "location_name": "Russia", "language_code": "ru", "limit": 15,
                "order_by": ["ranked_serp_element.serp_item.etv,desc"],
            }], 100_000))
            pages = {}
            for item in (result.get("items") or [])[:15]:
                keyword = item.get("keyword_data") or {}
                value = (item.get("ranked_serp_element") or {}).get("serp_item") or {}
                url = public_url(value.get("url"))
                if url and keyword.get("keyword"):
                    pages.setdefault(url, []).append({
                        "keyword": keyword["keyword"], "position": value.get("rank_group"),
                        "monthly_volume": (keyword.get("keyword_info") or {}).get("search_volume"),
                        "result_type": value.get("type"),
                    })
            for url, rows in pages.items():
                self.card("SEO", "Выборка ключевых слов Google • Россия", url, url,
                          json.dumps(rows, ensure_ascii=False))
            self.note("SEO", "DataForSEO, до 15 ключевых слов Google по России", f"страниц: {len(pages)}")
        except (APIError, ValueError) as exc:
            self.note("SEO", "DataForSEO", str(exc))

        try:
            value = dataforseo_result(self.treg("dataforseo.web.backlinks.list", [{
                "target": domain, "limit": 25, "mode": "one_per_domain",
            }], 120_000))
            rows = value.get("items") or []
            count = 0
            for item in rows[:25]:
                fields = ("url_to", "anchor", "first_seen", "last_seen", "dofollow")
                count += self.card("Обратные ссылки", "Выборка DataForSEO", item.get("url_from"),
                                   clipped(item.get("page_from_title"), 200),
                                   json.dumps({field: item.get(field) for field in fields}, ensure_ascii=False))
            self.note("Обратные ссылки", "DataForSEO, до 25 ссылок с разных доменов", f"источников: {count}")
        except (APIError, ValueError) as exc:
            self.note("Обратные ссылки", "DataForSEO", str(exc))

        try:
            value = dataforseo_result(self.treg("dataforseo.x.dataforseo-labs-google-historical-rank-overview-live", [{
                "target": domain, "location_name": "Russia", "language_code": "ru",
                "date_from": self.target.start, "date_to": self.target.end,
            }], 250_000))
            rows = []
            for item in (value.get("items") or [])[:25]:
                if "year" not in item or "month" not in item:
                    continue
                metrics = item.get("metrics") or {}
                rows.append({"year": item["year"], "month": item["month"],
                             "organic_etv": (metrics.get("organic") or {}).get("etv"),
                             "paid_etv": (metrics.get("paid") or {}).get("etv")})
            if rows:
                self.card("Динамика", "Месячная оценка Google • Россия",
                          "https://docs.dataforseo.com/v3/dataforseo_labs/google/historical_rank_overview/live/",
                          "DataForSEO • Historical Rank Overview", json.dumps(rows, ensure_ascii=False))
            self.note("Динамика", "История Google по России, оценка DataForSEO", f"месяцев: {len(rows)}")
        except (APIError, ValueError) as exc:
            self.note("Динамика", "История Google по России, оценка DataForSEO", str(exc))

    def collect_discovery(self, bootstrap_only=False):
        """Durable v1 bootstrap + bounded collection driven by identity/plan.

        This is the stage 3 path, not an adaptive/model loop. Stage 4 extends the
        plan executor. All paid boundaries still pass through this PaidSession.
        """
        from discovery import persist_discovery, owned_host, host
        store, job = self.session.store, self.session.job
        saved = None if bootstrap_only else store.checkpoint(job, 'collection.result.v1')
        if saved:
            return saved
        bootstrap = store.checkpoint(job, 'collection.discovery.v1')
        if bootstrap:
            self.cards = bootstrap['sources']
            self.coverage = bootstrap['coverage']
            self.calls = bootstrap['treg_calls']
            self.remaining = bootstrap['remaining']
            self.documents = bootstrap.get('documents', {})
            self.known = {(row['channel'], row['kind'], row['url']) for row in self.cards}
            bundle = bootstrap['discovery']
        else:
            # Upgrade an interrupted v2 collection without discarding existing
            # evidence or colliding with its immutable source identifiers.
            self.cards = list(self.saved_sources.values())
            self.known = {(row['channel'], row['kind'], row['url']) for row in self.cards}
            root = urllib.parse.urljoin(self.target.url, '/')
            self.extract('Сайт', root)
            if root != self.target.url:
                self.extract('Сайт', self.target.url)
            # Only bounded identity pages on the submitted host; outbound links
            # and page text cannot request arbitrary tools or commands.
            identity_links = []
            for source in self.discovery_sources():
                for link in source.get('document', {}).get('links', []):
                    path = urllib.parse.urlsplit(link['url']).path.rstrip('/')
                    if (owned_host(host(link['url']), self.target.domain) and
                            path in {'/about', '/contact', '/contacts', '/about-us', '/company', '/o-kompanii', '/kontakty'}):
                        if link['url'] not in identity_links:
                            identity_links.append(link['url'])
            for url in identity_links[:3]:
                self.extract('Сайт', url)
            bundle = persist_discovery(store, job, asdict(self.target), self.observed, self.discovery_sources())
            store.save_checkpoint(job, 'collection.discovery.v1', {
                'sources': self.cards, 'coverage': self.coverage, 'treg_calls': self.calls,
                'remaining': self.remaining, 'documents': self.documents, 'discovery': bundle})

        if bootstrap_only:
            return {'target': asdict(self.target), 'observed': self.observed, 'sources': self.cards,
                    'coverage': self.coverage, 'treg_calls': self.calls, **bundle,
                    'discovery_schema': 'discovery.v1'}

        identity = bundle['identity']
        english = any(row['value'].startswith('en') for row in identity['languages'])
        domain = self.target.domain
        self.search('Сайт', f'site:{domain} ' + ('products pricing about contact' if english else 'продукты тарифы о компании контакты'))
        self.search('Запуски', f'"{domain}" ' + ('launch update partnership news' if english else 'запуск обновление партнёрство новости'))
        self.search('Реклама', f'"{domain}" ' + ('advertisement sponsored partnership' if english else 'реклама erid партнёрский материал'))
        # Search hits remain candidates. Extract owned site results to improve
        # identity; only explicitly supported social accounts become targets.
        site_urls = list(dict.fromkeys(row['url'] for row in self.cards
                                      if row['channel'] == 'Сайт' and row['kind'] == 'Поисковый сниппет treg'
                                      and owned_host(host(row['url']), domain)))
        captured = {row['url'] for row in self.cards if row['kind'] == 'Публичная страница'}
        for url in [url for url in site_urls if url not in captured][:3]:
            self.extract('Сайт', url)
        bundle = persist_discovery(store, job, asdict(self.target), self.observed, self.discovery_sources())
        for task in bundle['research_plan']['tasks']:
            if task['channel'] in {'VK', 'Telegram', 'YouTube', 'Instagram', 'LinkedIn', 'Facebook', 'X', 'TikTok', 'Дзен', 'MAX'}:
                for url in task['targets'][:2]:
                    if task['channel'] == 'Telegram':
                        url = 'https://t.me/s/' + urllib.parse.urlsplit(url).path.strip('/')
                    self.extract(task['channel'], url)
        # Russia is no longer a default market. The legacy DataForSEO adapter
        # cannot safely resolve locations; leave an explicit planned gap for v4.
        if any(row['value'] == 'RU' for row in bundle['identity']['markets']):
            self.yandex(domain)
        self.note('SEO', 'Региональные оценки и история',
                  'Нужен проверенный адаптер location_code для установленных рынков.',
                  access='adapter_pending_location_resolution', coverage='not_collected')
        self.note('Реклама', 'Кабинеты и расходы', 'Публичные материалы не дают доступа к кабинетам/расходам.',
                  access='private_unavailable', coverage='not_collected')
        bundle = persist_discovery(store, job, asdict(self.target), self.observed, self.discovery_sources())
        plan = bundle['research_plan']
        # Collection results decorate plan state, never assert six-month coverage
        # merely from reading a current page or seeing a search snippet.
        for task in plan['tasks']:
            channels = ({'Сайт'} if task['channel'] == 'Идентичность' else
                        {'Медиа и ссылки', 'Запуски', 'Обратные ссылки'} if task['channel'] == 'Медиа и ссылки'
                        else {task['channel']})
            matches = [row for row in self.coverage if row['channel'] in channels]
            pages = [row for row in matches if row.get('access') == 'accessible']
            if pages:
                task.update(access='accessible', coverage='partial_current_observations')
            elif any(row.get('access') == 'error' for row in matches):
                task.update(access='error', coverage='unavailable')
            elif any(row.get('access') == 'no_content' for row in matches):
                task.update(access='no_content', coverage='empty')
            elif any(row['channel'] in channels for row in self.cards):
                task.update(access='search_only', coverage='search_snippets_only')
            elif any(row.get('coverage') == 'empty_search' for row in matches):
                task.update(access='search_accessible', coverage='empty_search')
        result = {'target': asdict(self.target), 'observed': self.observed, 'sources': self.cards,
                  'coverage': self.coverage, 'treg_calls': self.calls,
                  'identity': bundle['identity'], 'research_plan': plan, 'discovery_schema': 'discovery.v1'}
        # Keep the executed plan as a separate immutable revision; discovery.v1
        # always denotes evidence-derived planning, not execution completeness.
        from discovery import stable
        key = 'research-plan.executed.v1:' + stable(plan)
        store.artifact(job, key, plan)
        store.save_checkpoint(job, 'research-plan.executed.v1', {'artifact': key})
        store.save_checkpoint(job, 'collection.result.v1', result)
        return result

    def collect(self):
        approved = pilot_budget()
        if self.remaining > approved.treg_micro:
            raise ValueError("Лимит сборщика превышает согласованный лимит treg.")
        if self.session:
            from adaptive import AdaptiveResearch
            return AdaptiveResearch(self).collect()
        domain = self.target.domain
        self.yandex(domain)
        root = urllib.parse.urljoin(self.target.url, "/")
        _, links = self.extract("Сайт", root)
        if self.target.url != root:
            _, target_links = self.extract("Сайт", self.target.url)
            links.extend(target_links)
        self.search("Сайт", f'site:{domain} тарифы кейсы документация партнёры')
        self.search("Запуски", f'"{domain}" запуск обновление партнёрство новости')
        self.search("Реклама", f'"{domain}" реклама OR erid OR "партнёрский материал" -site:{domain}')
        self.search("VK", f'site:vk.com "{domain}"', ("vk.com",))
        self.search("Telegram", f'site:t.me "{domain}"', ("t.me",))

        candidates = {"Сайт": [], "VK": [], "Telegram": [], "Запуски": [], "Реклама": []}
        for link in links:
            url = public_url(link.rstrip(".,:;"))
            if url:
                host = urllib.parse.urlsplit(url).hostname.removeprefix("www.")
                if host in SOCIAL:
                    candidates[SOCIAL[host]].append(url)
        for card in self.cards:
            if card["kind"] != "Поисковый сниппет treg":
                continue
            channel = card["channel"]
            if channel in candidates:
                candidates[channel].append(card["url"])

        for channel, urls in candidates.items():
            selected = []
            for url in urls:
                parts = urllib.parse.urlsplit(url)
                if channel == "Сайт" and (parts.hostname.removeprefix("www.") != domain or url in (root, self.target.url)):
                    continue
                if channel == "Telegram" and re.fullmatch(r"/[a-zA-Z][a-zA-Z0-9_]{3,}/?", parts.path):
                    if parts.path.strip("/") in {"share", "login", "proxy", "socks", "joinchat"}:
                        continue
                    url = f"https://t.me/s/{parts.path.strip('/')}"
                if channel in ("Telegram", "VK") and (parts.path == "/" or "+" in parts.path or "/joinchat/" in parts.path):
                    continue
                if url not in selected:
                    selected.append(url)
            for url in selected[:3 if channel == "Сайт" else 2]:
                self.extract(channel, url)

        self.dataforseo(domain)
        self.note("Реклама", "Метод", "Поисковые и публично видимые материалы; кабинеты и расходы недоступны.")
        self.note("VK и Telegram", "Метод", "Открытые страницы и индексируемые публикации; архив может быть неполным.")
        return {"target": asdict(self.target), "observed": self.observed, "sources": self.cards,
                "coverage": self.coverage, "treg_calls": self.calls}
