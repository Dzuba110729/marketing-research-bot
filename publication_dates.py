"""Publisher date evidence only; arbitrary dates/deadlines in prose are excluded."""
import re
from datetime import date
from urllib.parse import urlsplit

MONTHS = ('января февраля марта апреля мая июня июля августа сентября октября ноября декабря').split()


def day(value):
    try:
        return date.fromisoformat(value[:10]).isoformat() if isinstance(value, str) else None
    except ValueError:
        return None


def dates_in_text(text):
    found = {d for raw in re.findall(r'\b\d{4}-\d{2}-\d{2}\b', text) if (d := day(raw))}
    for d, month, year in re.findall(r'\b(\d{1,2})\s+(' + '|'.join(MONTHS) + r')\s+(\d{4})\b', text, re.I):
        parsed = day(f'{year}-{MONTHS.index(month.lower()) + 1:02}-{int(d):02}')
        if parsed:
            found.add(parsed)
    return found


def publisher_dates(document):
    result = []
    for item in document.get('structured', []):
        graph = item.get('@graph', [item]) if isinstance(item, dict) else []
        for node in graph if isinstance(graph, list) else []:
            if not isinstance(node, dict):
                continue
            kinds = node.get('@type', [])
            kinds = kinds if isinstance(kinds, list) else [kinds]
            if not set(k for k in kinds if isinstance(k, str)) & {'Article', 'NewsArticle', 'BlogPosting', 'SocialMediaPosting', 'VideoObject'}:
                continue
            if node.get('url') and node['url'].rstrip('/') != document.get('url', '').rstrip('/'):
                continue
            field = 'datePublished' if node.get('datePublished') else 'uploadDate' if 'VideoObject' in kinds else None
            value = node.get(field) if field else None
            if day(value):
                result.append({'date': day(value), 'field': '.'.join([str(kinds[0]), field]), 'value': value[:100]})
    # A sole time element is accepted only on a permalink, never a home/feed page.
    path = urlsplit(document.get('url', '')).path.strip('/').split('/')
    times = document.get('publication_times', [])
    if (len(path) >= 2 and len(times) == 1 and times[0].get('publication_context')
            and day(times[0].get('datetime'))):
        value = times[0]['datetime']
        result.append({'date': day(value), 'field': 'time.datetime', 'value': value[:100]})
    return result
