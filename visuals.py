"""Bounded read-only screenshot collection, BEFORE any owner Finish.

Chromium never performs external network I/O: a dead proxy + resolver deny rule
backstop routing. A pinned-IP Python transport supplies public GET responses.
No credentials, cookies, service workers, downloads or persistent profile.
JavaScript executes only in the sandboxed ephemeral renderer; all HTTP requests
are read-only and go through the same pinned public-address transport.
"""
import base64
import hashlib
import http.client
import importlib.metadata
import ipaddress
import json
import os
import re
import socket
import signal
import ssl
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, urljoin, urlunsplit

ROOT = Path(__file__).resolve().parent
from configuration import ROOT as STATE_ROOT
BROWSERS = STATE_ROOT / 'data/browsers'
SCHEMA = 'visual.collection.v1'
MAX_IMAGES, TOTAL_SECONDS, CAPTURE_SECONDS = 6, 100, 18
CAPTURE_WALL_SECONDS = CAPTURE_SECONDS + 5
MAX_RESOURCE, MAX_TOTAL, MAX_REQUESTS, MAX_PNG = 2_000_000, 8_000_000, 40, 4_000_000


class CaptureGap(ValueError):
    pass


def checked_url(url):
    if not isinstance(url, str) or len(url) > 2048 or re.search(r'[\x00-\x20\\]', url):
        raise CaptureGap('unsafe_url')
    try:
        p = urlsplit(url)
        if (p.scheme not in {'http', 'https'} or p.username or p.password or not p.hostname
                or p.port not in {None, 443 if p.scheme == 'https' else 80}):
            raise ValueError
        host = p.hostname.rstrip('.').encode('idna').decode('ascii').lower()
        if ('.' not in host or host.endswith(('.local', '.internal', '.localhost', '.test', '.invalid'))
                or '%' in host):
            raise ValueError
        return urlunsplit((p.scheme, host, p.path or '/', p.query, ''))
    except (ValueError, UnicodeError):
        raise CaptureGap('unsafe_url') from None


def public_addresses(host, port, resolver=socket.getaddrinfo):
    try:
        addresses = list(dict.fromkeys(r[4][0] for r in resolver(host, port, type=socket.SOCK_STREAM)))
        if not addresses:
            raise ValueError
        for address in addresses:
            ip = ipaddress.ip_address(address)
            if (not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_unspecified
                    or ip.is_loopback or ip.is_link_local or ip.is_private
                    or (isinstance(ip, ipaddress.IPv6Address) and (ip.ipv4_mapped is not None or ip.is_site_local))):
                raise ValueError
        # Reject transition mechanisms too; never let embedded addresses bypass validation.
        if any(isinstance(ipaddress.ip_address(a), ipaddress.IPv6Address) and
               (ipaddress.ip_address(a).sixtofour or ipaddress.ip_address(a).teredo) for a in addresses):
            raise ValueError
        return addresses
    except (OSError, ValueError):
        raise CaptureGap('dns_or_private_network_blocked') from None


class PinnedConnection(http.client.HTTPConnection):
    def __init__(self, host, port, address, secure, timeout):
        super().__init__(host, port, timeout=timeout)
        self.address, self.secure = address, secure

    def connect(self):
        # Numeric address prevents a second DNS lookup / DNS rebinding.
        family = socket.AF_INET6 if ':' in self.address else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect((self.address, self.port))
            self.sock = ssl.create_default_context().wrap_socket(sock, server_hostname=self.host) if self.secure else sock
        except BaseException:
            sock.close()
            raise


class PublicTransport:
    def __init__(self, deadline, resolver=None, connection=None):
        self.deadline, self.bytes, self.requests = deadline, 0, 0
        self.resolver = resolver or socket.getaddrinfo
        self.connection = connection or PinnedConnection
        self.redirects = []

    def fetch(self, url, max_redirects=3):
        for redirect in range(4):
            url = checked_url(url)
            p = urlsplit(url)
            port = 443 if p.scheme == 'https' else 80
            if self.requests >= MAX_REQUESTS or time.monotonic() >= self.deadline:
                raise CaptureGap('request_or_time_limit')
            addresses = public_addresses(p.hostname, port, self.resolver)
            conn = self.connection(p.hostname, port, addresses[0], p.scheme == 'https',
                                   max(.1, min(4, self.deadline-time.monotonic())))
            self.requests += 1
            try:
                conn.request('GET', p.path + ('?' + p.query if p.query else ''),
                             headers={'User-Agent': 'REA-Growth-Screenshot/1.0', 'Accept-Encoding': 'identity',
                                      'Accept': 'text/html,text/css,image/*;q=0.8', 'Connection': 'close'})
                response = conn.getresponse()
                headers = {k.lower(): v for k, v in response.getheaders()}
                if response.status in {301, 302, 303, 307, 308}:
                    if redirect >= max_redirects or not headers.get('location'):
                        raise CaptureGap('redirect_limit')
                    destination = checked_url(urljoin(url, headers['location']))
                    self.redirects.append({'from': url, 'to': destination})
                    url = destination
                    continue
                if response.status != 200:
                    raise CaptureGap('http_' + str(response.status))
                if headers.get('content-encoding', 'identity').lower() != 'identity':
                    raise CaptureGap('compressed_resource_blocked')
                if int(headers.get('content-length', '0')) > MAX_RESOURCE:
                    raise CaptureGap('resource_size_limit')
                body = bytearray()
                while True:
                    if time.monotonic() >= self.deadline:
                        raise CaptureGap('capture_timeout')
                    chunk = response.read(min(65536, MAX_RESOURCE-len(body)+1))
                    if not chunk:
                        break
                    body.extend(chunk)
                    self.bytes += len(chunk)
                    if len(body) > MAX_RESOURCE or self.bytes > MAX_TOTAL:
                        raise CaptureGap('resource_or_total_size_limit')
                mime = headers.get('content-type', '').split(';')[0].lower()
                if mime not in {'text/html', 'application/xhtml+xml', 'text/css', 'text/javascript', 'application/javascript',
                                'application/json', 'text/plain', 'font/woff', 'font/woff2',
                                'image/png', 'image/jpeg', 'image/webp', 'image/gif', 'image/svg+xml'}:
                    raise CaptureGap('unsupported_resource_type')
                if mime in {'image/png', 'image/jpeg', 'image/webp', 'image/gif'}:
                    from PIL import Image
                    import io
                    with Image.open(io.BytesIO(body)) as image:
                        if image.width*image.height > 20_000_000:
                            raise CaptureGap('image_pixel_limit')
                return {'url': url, 'body': bytes(body), 'mime': mime, 'redirects': list(self.redirects)}
            finally:
                conn.close()
        raise CaptureGap('redirect_limit')


def isolated_args(proxy_port):
    return [f'--proxy-server=http://127.0.0.1:{proxy_port}', '--proxy-bypass-list=<-loopback>',
            '--host-resolver-rules=MAP * ~NOTFOUND', '--disable-background-networking',
            '--disable-quic', '--dns-prefetch-disable', '--disable-features=WebTransport',
            '--force-webrtc-ip-handling-policy=disable_non_proxied_udp']


def launch_options(proxy_port):
    # Full Chrome's new headless mode. Current macOS headless-shell builds hang
    # at captureScreenshot even for local HTML; never work around via no-sandbox.
    return dict(headless=True, chromium_sandbox=True, channel='chromium', timeout=8000,
                args=isolated_args(proxy_port))


def _engine(url=None, html=None, javascript=True):
    from playwright.sync_api import sync_playwright
    os.environ['PLAYWRIGHT_BROWSERS_PATH'] = str(BROWSERS)
    deadline = time.monotonic() + CAPTURE_SECONDS - 2
    transport, blocked = PublicTransport(deadline), []
    main = None
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as guard, sync_playwright() as pw:
        # Reserve a non-listening loopback socket: no other process can occupy
        # the deny proxy address while the browser lives. Nothing is served.
        guard.bind(('127.0.0.1', 0))
        proxy_port = guard.getsockname()[1]
        browser = pw.chromium.launch(**launch_options(proxy_port))
        try:
            context = browser.new_context(viewport={'width': 1280, 'height': 800}, device_scale_factor=1,
                java_script_enabled=javascript, service_workers='block', accept_downloads=False,
                locale='ru-RU', timezone_id='Europe/Moscow', ignore_https_errors=False)
            context.clear_cookies()
            context.route_web_socket('**/*', lambda ws: ws.close())
            context.add_init_script("""(() => {
              for (const key of ['RTCPeerConnection', 'webkitRTCPeerConnection', 'WebTransport', 'WebSocket', 'Worker', 'SharedWorker']) {
                Object.defineProperty(globalThis, key, {value: undefined, configurable: false, writable: false});
              }
              Object.defineProperty(Document.prototype, 'cookie', {get: () => '', set: () => {}, configurable: false});
              Object.defineProperty(window, 'open', {value: () => null, configurable: false, writable: false});
            })();""")
            csp = ("default-src 'none'; script-src http: https: 'unsafe-inline'; style-src http: https: 'unsafe-inline'; "
                   "img-src http: https: data: blob:; font-src http: https: data:; connect-src http: https:; "
                   "frame-src 'none'; object-src 'none'; form-action 'none'; worker-src 'none'; base-uri 'none'") if javascript else (
                   "script-src 'none'; connect-src 'none'; frame-src 'none'; object-src 'none'; form-action 'none'; worker-src 'none'")
            def route(route):
                nonlocal main
                req = route.request
                try:
                    allowed = {'document', 'stylesheet', 'image', 'font'} | ({'script', 'xhr', 'fetch'} if javascript else set())
                    if html is not None or req.method != 'GET' or req.resource_type not in allowed:
                        raise CaptureGap('resource_policy_blocked')
                    if req.resource_type == 'document' and req.frame != page.main_frame:
                        raise CaptureGap('frame_blocked')
                    if req.is_navigation_request() and req.frame == page.main_frame and main is not None:
                        raise CaptureGap('secondary_navigation_blocked')
                    response = transport.fetch(req.url)
                    if req.is_navigation_request() and req.frame == page.main_frame:
                        if main is not None:
                            raise CaptureGap('secondary_navigation_blocked')
                        if response['mime'] not in {'text/html', 'application/xhtml+xml'}:
                            raise CaptureGap('main_page_not_html')
                        main = response
                    if req.resource_type == 'script' and response['mime'] not in {'text/javascript', 'application/javascript'}:
                        raise CaptureGap('script_mime_blocked')
                    route.fulfill(status=200, body=response['body'], headers={'Content-Type': response['mime'],
                        'Content-Security-Policy': csp, 'X-Content-Type-Options': 'nosniff'})
                except Exception as exc:
                    blocked.append(str(exc) if isinstance(exc, CaptureGap) else 'resource_transport_error')
                    route.abort()
            context.route('**/*', route)
            page = context.new_page()
            page.set_default_timeout(5000)
            page.on('dialog', lambda dialog: dialog.dismiss())
            if html is None:
                try:
                    page.goto(checked_url(url), wait_until='load', timeout=12000)
                except Exception:
                    if main is None and blocked:
                        raise CaptureGap('main_page_blocked:' + blocked[0]) from None
                    raise
                if javascript:
                    # Bounded settling window, never unbounded networkidle on hostile pages.
                    page.wait_for_timeout(min(1000, max(0, (deadline-time.monotonic())*1000)))
                if main is None:
                    raise CaptureGap('main_page_unavailable')
                text = page.locator('body').inner_text(timeout=1000)
                if len(text.strip()) < 40 or re.search(r'captcha|verify you are human|access denied|just a moment|провер[кь].{0,15}(робот|человек)|войдите.{0,25}(просмотр|продолж)|sign in to continue|enable javascript|javascript is required|включите javascript|log in to (view|continue)', text, re.I):
                    raise CaptureGap('access_challenge_or_empty_page')
            else:
                if len(html.encode()) > MAX_RESOURCE or 'SYNTHETIC FIXTURE' not in html:
                    raise CaptureGap('fixture_requires_explicit_label')
                page.set_content(html, wait_until='load', timeout=5000)
            png = page.screenshot(type='png', full_page=False, animations='disabled', timeout=5000)
            if len(png) > MAX_PNG:
                raise CaptureGap('png_size_limit')
            return {'png': base64.b64encode(png).decode(), 'final_url': main['url'] if main else None,
                    'browser_version': browser.version,
                    'redirects': transport.redirects, 'blocked_resources': sorted(set(blocked)),
                    'bytes': transport.bytes, 'requests': transport.requests, 'fixture': html is not None,
                    'mode': 'isolated_javascript' if javascript else 'static',
                    'limitations': ['Текущий снимок верхней области 1280×800; вход, cookies, формы, видео и постоянные соединения недоступны; вид может отличаться от обычного браузера.',
                                    'Снимок не подтверждает историческое размещение, принадлежность или эффективность.']}
        finally:
            browser.close()


def capture(url=None, *, fixture_html=None, javascript=True):
    """Killable child bounds DNS, renderer, and wall time. Child inherits NO secrets."""
    env = {k: os.environ[k] for k in ('PATH', 'HOME', 'TMPDIR', 'SYSTEMROOT') if k in os.environ}
    env['PLAYWRIGHT_BROWSERS_PATH'] = str(BROWSERS)
    env['REA_RUNTIME_ROOT'] = str(STATE_ROOT)  # path only; no config/credentials inherited
    try:
        with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
            process = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), '_child'],
                stdin=subprocess.PIPE, stdout=output, stderr=errors, env=env, start_new_session=True)
            from ops import process_table, descendants, signal_tracked
            tracked = {}
            end = time.monotonic() + CAPTURE_WALL_SECONDS
            payload = json.dumps({'url': url, 'html': fixture_html, 'javascript': javascript}).encode()
            try:
                while True:
                    tracked.update(descendants(process.pid, process_table()))
                    remaining = end - time.monotonic()
                    if remaining <= 0: raise subprocess.TimeoutExpired('screenshot', CAPTURE_WALL_SECONDS)
                    try:
                        process.communicate(payload, timeout=min(.5, remaining))
                        break
                    except subprocess.TimeoutExpired:
                        payload = None  # communicate already wrote the input
            except subprocess.TimeoutExpired:
                # Playwright/Chrome can create independent sessions. A process
                # group kill alone leaves their renderer (and hostile JS) alive.
                tracked.update(descendants(process.pid, process_table()))
                signal_tracked(tracked, signal.SIGKILL)
                try: os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError: pass
                process.wait(timeout=5)
                raise
            finally:
                try:
                    signal_tracked(tracked, signal.SIGKILL)  # only matching retained PID identities
                finally:
                    # Reap our direct child even if process inventory/cleanup
                    # itself failed; never leave a live engine after a local error.
                    if process.poll() is None:
                        try: os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError: pass
                    process.wait(timeout=5)
            output.seek(0)
            raw = output.read(6_000_001)
        if process.returncode or len(raw) > 6_000_000:
            raise CaptureGap('capture_engine_failed_run_visuals_doctor')
        data = json.loads(raw)
        if data.get('gap'):
            raise CaptureGap(data['gap'])
        png = base64.b64decode(data.pop('png'), validate=True)
        if not png.startswith(b'\x89PNG\r\n\x1a\n') or len(png) > MAX_PNG:
            raise CaptureGap('invalid_png')
        return data, png
    except (subprocess.TimeoutExpired, OSError, ValueError) as exc:
        raise CaptureGap(str(exc) if isinstance(exc, CaptureGap) else 'capture_timeout_or_engine_unavailable') from None


def candidates(evidence):
    # Round-robin channel/market coverage, not the first N repeated root pages.
    groups, seen = {}, set()
    for row in evidence.get('sources', []):
        if not row.get('document', {}).get('raw_artifact') or row.get('metric_semantics') or row.get('wordstat'):
            continue
        url = row.get('document', {}).get('url') or row.get('url')
        if url in seen:
            continue
        seen.add(url)
        groups.setdefault((row['channel'], row.get('market', 'unknown')), []).append(row)
    rows = []
    while any(groups.values()):
        for group in groups.values():
            if group:
                rows.append(group.pop(0))
    return rows


def collect(store, job, evidence, capture_fn=None):
    """Durable bounded subphase. Never starts after Finish or during render/publish.

    Intent without receipt becomes an explicit gap on recovery, not hidden replay.
    A new owner-approved collection generation permits a fresh bounded attempt.
    """
    from durable import digest, DurablePause
    if store.checkpoint(job, 'quality.owner_finish.v1'):
        raise DurablePause('Finish does not authorize new screenshot collection.')
    phase = store.db.execute('SELECT phase FROM jobs WHERE id=?', (job,)).fetchone()
    if not phase or phase['phase'] != 'collect':
        raise DurablePause('Screenshots require the collect boundary.')
    capture_fn = capture_fn or capture
    version = str(evidence.get('adaptive', {}).get('generation', 0))
    key = SCHEMA + ':' + version
    saved = store.checkpoint(job, key)
    if saved and saved.get('evidence_digest') != digest(evidence):
        raise DurablePause('Visual collection input changed inside the same generation.')
    if saved and saved.get('complete'):
        return {**evidence, 'visuals': saved}
    state = saved or {'schema': SCHEMA, 'generation': version, 'evidence_digest': digest(evidence),
                      'deadline': time.time()+TOTAL_SECONDS, 'items': [], 'intents': [], 'complete': False}
    options = candidates(evidence)
    state.setdefault('planned_sources', [r['id'] for r in options])
    store.save_checkpoint(job, key, state)
    completed = {r['source'] for r in state['items']}
    for index, row in enumerate(options):
        sid = row['id']
        if sid in completed:
            continue
        item = {'source': sid, 'url': row.get('document', {}).get('url') or row['url'],
                'channel': row['channel'], 'market': row.get('market', 'unknown'), 'status': 'gap'}
        if sid in state['intents']:
            item['reason'] = 'capture_outcome_unknown_not_replayed'
        elif index >= MAX_IMAGES or time.time()+CAPTURE_SECONDS+5 > state['deadline']:
            item['reason'] = 'bounded_visual_scope_limit'
        else:
            state['intents'].append(sid)
            store.save_checkpoint(job, key, state)
            try:
                meta, png = capture_fn(item['url'])
                stamp = datetime.now(timezone.utc).isoformat(timespec='seconds')
                artifact = 'screenshot.v1:' + digest({'sha256': hashlib.sha256(png).hexdigest(), 'source': sid, 'meta': meta, 'captured_at': stamp})
                store.artifact(job, artifact, png, kind='image/png', metadata={'source': sid, 'captured_at': stamp, **meta})
                item.update(status='captured', artifact=artifact, sha256=hashlib.sha256(png).hexdigest(),
                            captured_at=stamp, **meta)
            except CaptureGap as exc:
                item['reason'] = str(exc)
        state['items'].append(item)
        store.save_checkpoint(job, key, state)
    if not options:
        state['items'].append({'source': None, 'status': 'gap', 'reason': 'no_original_pages_for_screenshots'})
    state['complete'] = True
    store.save_checkpoint(job, key, state)
    store.artifact(job, key, state)
    return {**evidence, 'visuals': state}


def doctor():
    try:
        version = importlib.metadata.version('playwright')
        result, png = capture(fixture_html='<html><body><h1>SYNTHETIC FIXTURE</h1><p>Offline renderer readiness</p></body></html>')
        return {'ready': True, 'playwright': version, 'browser_path': str(BROWSERS),
                'browser_version': result['browser_version'], 'mode': result['mode'],
                'engine_test': 'offline_html_real_chromium', 'network_requests': result['requests'], 'png_bytes': len(png)}
    except (CaptureGap, importlib.metadata.PackageNotFoundError):
        return {'ready': False, 'install': '.venv/bin/python -m pip install -r requirements-rich.lock; PLAYWRIGHT_BROWSERS_PATH=data/browsers .venv/bin/python -m playwright install chromium --no-shell --no-remove'}


if __name__ == '__main__':
    if len(sys.argv) == 2 and sys.argv[1] == '_child':
        try:
            args = json.loads(sys.stdin.buffer.read(2_100_000))
            print(json.dumps(_engine(args['url'], args['html'], args.get('javascript', True))))
        except Exception as exc:
            print(json.dumps({'gap': str(exc) if isinstance(exc, CaptureGap) else 'engine_unavailable_or_page_timeout'}))
    else:
        status = doctor()
        print(json.dumps(status, indent=2))
        raise SystemExit(0 if status['ready'] else 2)
