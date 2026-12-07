"""Private DOCX import, exact rich-structure readback, then link-reader sharing.

Unknown create outcome is reconciled by appProperties; absence is NOT permission
to create again. No public image hosting or source-image URL fetch by Google.
"""
import hashlib
import json
import io
import zipfile
import time
import re
from urllib.parse import urlencode

from durable import DurablePause, digest
from http_api import APIError

DOCX = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
NATIVE = 'application/vnd.google-apps.document'
BASE = 'https://www.googleapis.com/drive/v3/files'


def norm(text):
    return ' '.join(text.split())


def inspect_document(doc):
    paragraphs, tables, links, images = [], [], [], []
    inline = dict(doc.get('inlineObjects', {}))
    def nodes(content, output):
        for node in content:
            if 'paragraph' in node:
                parts = []
                for el in node['paragraph'].get('elements', []):
                    if 'textRun' in el:
                        run = el['textRun']; parts.append(run.get('content', ''))
                        url = run.get('textStyle', {}).get('link', {}).get('url')
                        if url: links.append(url)
                    if 'inlineObjectElement' in el:
                        images.append(el['inlineObjectElement']['inlineObjectId'])
                if norm(''.join(parts)): output.append(norm(''.join(parts)))
            if 'table' in node:
                cells = []
                for row in node['table'].get('tableRows', []):
                    cellrow = []
                    for cell in row.get('tableCells', []):
                        text = []; nodes(cell.get('content', []), text); cellrow.append(norm(' '.join(text)))
                    cells.append(cellrow)
                tables.append(cells)
    def tab(data):
        dt = data.get('documentTab', {})
        inline.update(dt.get('inlineObjects', {}))
        if dt: nodes(dt.get('body', {}).get('content', []), paragraphs)
        for child in data.get('childTabs', []): tab(child)
    if doc.get('tabs'):
        for item in doc['tabs']: tab(item)
    else:
        nodes(doc.get('body', {}).get('content', []), paragraphs)
    return paragraphs, tables, links, images, inline


def verify(doc, manifest):
    paragraphs, tables, links, images, inline = inspect_document(doc)
    if paragraphs != [norm(p) for p in manifest['paragraphs'] if norm(p)]:
        raise DurablePause('Google import paragraph readback mismatch; not shared')
    if tables != [[[norm(c) for c in row] for row in t] for t in manifest['tables']]:
        raise DurablePause('Google import table readback mismatch; not shared')
    if not set(manifest['links']).issubset(links):
        raise DurablePause('Google import source hyperlinks missing; not shared')
    if len(images) != len(manifest['images']) or len(set(images)) != len(images):
        raise DurablePause('Google import inline images missing; not shared')
    # Presence alone is insufficient: each image retains its alt token, order,
    # content URI and size. No fetching Google's temporary contentUri is needed.
    for image_id, expected in zip(images, manifest['images']):
        obj = inline.get(image_id, {}).get('inlineObjectProperties', {}).get('embeddedObject', {})
        if (expected['token'] not in {obj.get('title'), obj.get('description')}
                or not obj.get('imageProperties', {}).get('contentUri') or not obj.get('size')):
            raise DurablePause('Google image identity/structure did not survive conversion; not shared')
    return {'paragraphs': len(paragraphs), 'tables': len(tables), 'images': len(images),
            'source_links': len(set(links)), 'verification': 'exact_text_cells_links_image_alt_and_structure',
            'pixel_fidelity': 'requires_live_visual_review'}


def fetch_google_image(url):
    from urllib.parse import urlsplit
    from visuals import PublicTransport
    host = urlsplit(url).hostname or ''
    if not url.startswith('https://') or not host.endswith('.googleusercontent.com'):
        raise DurablePause('Unexpected imported-image host; no credential forwarding')
    transport = PublicTransport(time.monotonic()+10)
    result = transport.fetch(url, max_redirects=0)
    # PublicTransport guards redirect/IP/size, but published-image verification
    # additionally disallows host changes, even to other public websites.
    if result['redirects'] or result['mime'] not in {'image/png', 'image/jpeg', 'image/webp', 'image/gif'}:
        raise DurablePause('Imported-image redirect/type refused')
    return result['body']


def verify_pixels(doc, manifest, docx, fetch=None):
    from PIL import Image, ImageChops, ImageStat
    fetch = fetch or fetch_google_image
    _, _, _, ids, inline = inspect_document(doc)
    with zipfile.ZipFile(io.BytesIO(docx)) as archive:
        originals = {hashlib.sha256(archive.read(n)).hexdigest(): archive.read(n)
                     for n in archive.namelist() if n.startswith('word/media/')}
    for image_id, expected in zip(ids, manifest['images']):
        source = originals.get(expected['sha256'])
        if not source: raise DurablePause('Original embedded image absent')
        url = inline[image_id]['inlineObjectProperties']['embeddedObject']['imageProperties']['contentUri']
        received = fetch(url)
        if len(received) > 4_000_000: raise DurablePause('Imported image size limit')
        with Image.open(io.BytesIO(source)) as a, Image.open(io.BytesIO(received)) as b:
            if b.width*b.height > 20_000_000 or min(b.size) < 100 or abs(a.width/a.height-b.width/b.height) > .02:
                raise DurablePause('Imported image dimensions changed; not shared')
            # Native conversion may recompress/rescale; compare decoded content,
            # not container bytes. Small tolerance is explicit in verification.
            delta = ImageChops.difference(a.convert('RGB').resize((96, 96)), b.convert('RGB').resize((96, 96)))
            if max(ImageStat.Stat(delta).mean) > 4.0:
                raise DurablePause('Imported image pixel verification failed; not shared')
    return {'image_pixels': 'decoded_96x96_mean_channel_error_at_most_4_of_255', 'visual_review': 'live_layout_pending'}


def multipart(metadata, data):
    boundary = 'rea_' + hashlib.sha256(data).hexdigest()
    body = (f'--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n'.encode() +
            json.dumps(metadata, ensure_ascii=False).encode() +
            f'\r\n--{boundary}\r\nContent-Type: {DOCX}\r\n\r\n'.encode() + data + f'\r\n--{boundary}--\r\n'.encode())
    return body, 'multipart/related; boundary=' + boundary


def permissions(request, headers, doc_id):
    result = []; token = None
    for _ in range(10):
        params = {'fields': 'permissions(id,type,role,allowFileDiscovery),nextPageToken', 'pageSize': 100}
        if token: params['pageToken'] = token
        data, _ = request('Google Drive', BASE + '/' + doc_id + '/permissions?' + urlencode(params), headers=headers)
        result.extend(data.get('permissions', [])); token = data.get('nextPageToken')
        if not token: return result
    raise DurablePause('Permission pagination exceeded; sharing not verified')


def publish(docs, store, job, payload, on_create, request):
    if not re.fullmatch(r'[a-f0-9]{32}', job) or payload.get('schema') != 'rich.report.v1':
        raise ValueError('Invalid rich publication payload')
    artifact = store.read_artifact(job, payload['artifact'])
    if not artifact or artifact['sha256'] != payload['sha256'] or len(artifact['content']) > 35_000_000:
        raise DurablePause('Publication artifact absent/changed/oversized')
    # Binding to render checkpoint prevents replacing the document during retry.
    rendered = store.checkpoint(job, 'render')
    if rendered != payload:
        raise DurablePause('Publication payload differs from rendered checkpoint')
    if (digest(store.checkpoint(job, 'collect')) != payload['evidence_digest']
            or digest(store.checkpoint(job, 'analyze')) != payload['analysis_digest']):
        raise DurablePause('Publication evidence/analysis generation changed')
    headers = docs.headers()
    signature = payload['sha256']
    row = store.db.execute('SELECT doc_id FROM jobs WHERE id=?', (job,)).fetchone()
    doc_id = row['doc_id']
    intent = store.checkpoint(job, 'publication_create_intent')
    if intent and (not isinstance(intent, dict) or intent.get('sha256') != signature):
        raise DurablePause('Legacy/changed create intent requires reconciliation')
    if not doc_id:
        query = urlencode({'q': "trashed = false and appProperties has { key='rea_job_id' and value='" + job + "' }",
                           'fields': 'files(id,mimeType,appProperties),nextPageToken', 'pageSize': 2})
        found, _ = request('Google Drive', BASE + '?' + query, headers=headers)
        files = found.get('files', [])
        if len(files) > 1 or found.get('nextPageToken'):
            raise DurablePause('Multiple documents for job; reconcile before sharing')
        if files:
            file = files[0]
            if file.get('mimeType') != NATIVE or file.get('appProperties', {}).get('rea_sha256') != signature:
                raise DurablePause('Existing document generation does not match import')
            doc_id = file['id']
        else:
            if intent:
                raise DurablePause('Unknown Google create outcome; no blind create retry')
            about, _ = request('Google Drive', 'https://www.googleapis.com/drive/v3/about?fields=importFormats', headers=headers)
            if NATIVE not in about.get('importFormats', {}).get(DOCX, []):
                raise DurablePause('Account does not advertise DOCX conversion')
            # Intent precedes the only create call and survives network ambiguity.
            store.save_checkpoint(job, 'publication_create_intent', {'sha256': signature, 'mode': 'docx_import.v1'})
            metadata = {'name': payload['title'], 'mimeType': NATIVE,
                        'appProperties': {'rea_job_id': job, 'rea_sha256': signature}}
            body, mime = multipart(metadata, artifact['content'])
            result, _ = request('Google Drive', 'https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart&fields=id',
                                raw=body, method='POST', headers={**headers, 'Content-Type': mime}, timeout=60)
            doc_id = result.get('id')
    if not isinstance(doc_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', doc_id):
        raise DurablePause('Invalid Google document ID')
    on_create(doc_id)
    meta, _ = request('Google Drive', BASE + '/' + doc_id + '?fields=id,mimeType,appProperties', headers=headers)
    if meta.get('mimeType') != NATIVE or meta.get('appProperties') != {'rea_job_id': job, 'rea_sha256': signature}:
        raise DurablePause('Google document provenance mismatch')
    document, _ = request('Google Docs', f'https://docs.googleapis.com/v1/documents/{doc_id}?includeTabsContent=true', headers=headers)
    checked = verify(document, payload['manifest'])
    checked.update(verify_pixels(document, payload['manifest'], artifact['content']))
    store.save_checkpoint(job, 'publication.verified.v1', {'doc_id': doc_id, 'sha256': signature, **checked})
    current = permissions(request, headers, doc_id)
    public = [p for p in current if p.get('type') == 'anyone']
    if public and (len(public) != 1 or public[0].get('role') != 'reader' or public[0].get('allowFileDiscovery') is not False):
        raise DurablePause('Unexpected existing public permission; reconcile explicitly')
    if not public:
        share_intent = store.checkpoint(job, 'publication.share_intent.v1')
        if share_intent:
            raise DurablePause('Unknown public-permission outcome; reread permissions before retry')
        store.save_checkpoint(job, 'publication.share_intent.v1', {'doc_id': doc_id, 'sha256': signature})
        request('Google Drive', BASE + '/' + doc_id + '/permissions?fields=id', headers=headers,
                payload={'type': 'anyone', 'role': 'reader', 'allowFileDiscovery': False})
    # A lost create-permission response is harmless: retry starts with full
    # content verification, then list/ensure permission; never duplicates blindly.
    final = [p for p in permissions(request, headers, doc_id) if p.get('type') == 'anyone']
    if len(final) != 1 or final[0].get('role') != 'reader' or final[0].get('allowFileDiscovery') is not False:
        raise APIError('Google sharing verification')
    store.save_checkpoint(job, 'publication.sharing.v1', {'doc_id': doc_id, 'sha256': signature, 'anyone': 'reader', 'allowFileDiscovery': False})
    return f'https://docs.google.com/document/d/{doc_id}/edit'
