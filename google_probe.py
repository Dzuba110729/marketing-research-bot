"""Explicit diagnostic document, not a competitor report or an acceptance run."""
import json
import os
import re
import tempfile
from pathlib import Path
from uuid import uuid4

from configuration import google_token_status, local_path, private_file
from http_api import request
from report import GoogleDocs, utf16

TITLE = 'REA Growth — DIAGNOSTIC ONLY / не исследование'
TEXT = TITLE + '\nПроверка ссылки, таблицы и изображения. Не данные конкурента.\n'
LINK = 'https://developers.google.com/workspace/docs/api'
IMAGE = 'https://fonts.gstatic.com/s/i/productlogos/docs_2020q4/v6/web-64dp/logo_docs_2020q4_color_1x_web_64dp.png'
CELLS = ('Поле', 'Значение', 'Тип', 'Диагностика')


def plan():
    return {'mode': 'offline_plan', 'network_requests': 0, 'creates_document': False,
            'live_command': 'python readiness.py google-probe --live',
            'sharing_command': 'python readiness.py google-probe --live --share-link',
            'features': ['heading', 'hyperlink', 'native_2x2_table', 'inline_public_image',
                         'read_back_verification', 'optional_anyone_reader_after_verification'],
            'image': IMAGE, 'image_kind': 'diagnostic_logo_not_research_evidence',
            'state_file': 'data/google-probe.json',
            'limitations': ['No chart or screenshot acquisition in stage 1.',
                            'Anonymous browser access and visual layout require manual verification.',
                            'Organization policy may prohibit anyone sharing.']}


def walk(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from walk(child)


def tab_body(doc):
    if doc.get('tabs'):
        for node in walk(doc['tabs']):
            if 'documentTab' in node:
                return node['documentTab'], node.get('tabProperties', {}).get('tabId')
        raise ValueError('Google не вернул documentTab.')
    return doc, None


def features(doc):
    body, _ = tab_body(doc)
    nodes = list(walk(body))
    text = ''.join(node['textRun'].get('content', '') for node in nodes if 'textRun' in node)
    tables = [node['table'] for node in nodes if 'table' in node]
    return {'text': text, 'tables': tables,
            'heading': any(node.get('namedStyleType') == 'HEADING_1' for node in nodes),
            'link': any(node.get('link', {}).get('url') == LINK for node in nodes),
            'image': any('inlineObjectElement' in node for node in nodes)}


def verify(doc):
    found = features(doc)
    if (not all(word in found['text'] for word in (TITLE, *CELLS))
            or not found['heading'] or not found['link'] or not found['image']
            or len(found['tables']) != 1 or found['tables'][0].get('rows') != 2
            or found['tables'][0].get('columns') != 2):
        raise ValueError('Google Docs probe: богатая структура не прошла read-back проверку; sharing запрещён.')
    return True


def run_probe(share=False):
    token = local_path(os.getenv('GOOGLE_TOKEN_FILE', 'data/google-token.json'))
    google_token_status(token)
    docs = GoogleDocs(token)
    headers = docs.headers()
    state_path = local_path('data/google-probe.json')
    if not state_path.parent.is_dir() or state_path.parent.is_symlink() or state_path.parent.stat().st_mode & 0o077:
        raise ValueError('Сначала setup_env.py: data должна быть private.')
    if state_path.is_symlink():
        raise ValueError('Probe state не должен быть symlink.')
    if state_path.exists():
        private_file(state_path)
        state = json.loads(state_path.read_text(encoding='utf-8'))
        if not re.fullmatch(r'[a-f0-9]{32}', state.get('job_id', '')):
            raise ValueError('Некорректный probe state.')
    else:
        state = {'job_id': uuid4().hex}
    def save():
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=state_path.parent,
                                         prefix='.google-probe-', delete=False) as stream:
            temporary = Path(stream.name)
            try:
                json.dump(state, stream)
                stream.flush()
                os.fsync(stream.fileno())
                temporary.replace(state_path)
            finally:
                temporary.unlink(missing_ok=True)
    # Save key before create; Drive appProperties permits recovery after uncertain create.
    save()
    doc_id = state.get('doc_id') or docs.open_or_create(headers, state['job_id'], TITLE)
    if not re.fullmatch(r'[A-Za-z0-9_-]+', doc_id):
        raise ValueError('Неверный ID probe документа.')
    state['doc_id'] = doc_id
    save()
    url = f'https://docs.googleapis.com/v1/documents/{doc_id}'
    def read():
        return request('Google Docs', url + '?includeTabsContent=true', headers=headers)[0]
    def batch(items):
        request('Google Docs', url + ':batchUpdate', payload={'requests': items}, headers=headers)
    doc = read()
    body, tab_id = tab_body(doc)
    tab = {'tabId': tab_id} if tab_id else {}
    found = features(doc)
    if not found['text'].strip():
        batch([{'insertText': {'location': {'index': 1, **tab}, 'text': TEXT}},
               {'updateParagraphStyle': {'range': {'startIndex': 1, 'endIndex': utf16(TITLE) + 1, **tab},
                                         'paragraphStyle': {'namedStyleType': 'HEADING_1'}, 'fields': 'namedStyleType'}},
               {'updateTextStyle': {'range': {'startIndex': 1, 'endIndex': utf16(TITLE) + 1, **tab},
                                    'textStyle': {'link': {'url': LINK}}, 'fields': 'link'}}])
        doc = read()
    elif TITLE not in found['text']:
        raise ValueError('Probe документ содержит чужой текст; остановка без изменений.')
    # Re-read may expose the tab representation even when the initial response did not.
    body, tab_id = tab_body(doc)
    tab = {'tabId': tab_id} if tab_id else {}
    if not features(doc)['tables']:
        batch([{'insertTable': {'rows': 2, 'columns': 2, 'endOfSegmentLocation': tab}}])
        doc = read()
    tables = features(doc)['tables']
    if len(tables) != 1:
        raise ValueError('Неожиданная структура таблицы probe.')
    cells = [cell for row in tables[0].get('tableRows', []) for cell in row.get('tableCells', [])]
    if len(cells) != 4:
        raise ValueError('Неожиданное число ячеек probe.')
    inserts = []
    for cell, expected in zip(cells, CELLS):
        paragraphs = [node for node in cell.get('content', []) if 'paragraph' in node]
        if not paragraphs:
            raise ValueError('Google не вернул индекс ячейки.')
        existing = ''.join(node.get('textRun', {}).get('content', '') for node in walk(cell)).strip()
        if existing and existing != expected:
            raise ValueError('Probe ячейка содержит неожиданный текст.')
        if not existing:
            inserts.append({'insertText': {'location': {'index': paragraphs[0]['startIndex'], **tab}, 'text': expected}})
    if inserts:
        batch(sorted(inserts, key=lambda item: item['insertText']['location']['index'], reverse=True))
        doc = read()
    if not features(doc)['image']:
        batch([{'insertInlineImage': {'uri': IMAGE, 'location': {'index': 1, **tab},
                                     'objectSize': {'width': {'magnitude': 32, 'unit': 'PT'},
                                                    'height': {'magnitude': 32, 'unit': 'PT'}}}}])
        doc = read()
    verify(doc)  # Never grant public access before read-back passes.
    sharing = 'not_requested'
    if share:
        base = f'https://www.googleapis.com/drive/v3/files/{doc_id}/permissions'
        permission = {'type': 'anyone', 'role': 'reader', 'allowFileDiscovery': False}
        def public_reader():
            result, _ = request('Google Drive', base + '?fields=permissions(id,type,role,allowFileDiscovery)', headers=headers)
            return any(all(item.get(k) == v for k, v in permission.items()) for item in result.get('permissions', []))
        if not public_reader():
            request('Google Drive', base + '?fields=id', payload=permission, headers=headers)
        if not public_reader():
            raise ValueError('Google не подтвердил anyone/reader.')
        sharing = 'anyone_reader_api_verified'
    state['verified'] = True
    state['sharing'] = sharing
    save()
    return {'state': 'live_api_verified', 'kind': 'diagnostic_not_competitor_report',
            'url': f'https://docs.google.com/document/d/{doc_id}/edit', 'sharing': sharing,
            'anonymous_browser_and_visual_review': 'pending_manual_check',
            'cleanup': 'Удалите диагностический документ и data/google-probe.json вручную после проверки.'}
