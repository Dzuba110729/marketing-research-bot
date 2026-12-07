"""Stage 9 local acceptance. Account protocols are fixtures; outbound HTTP denied."""
import base64
import copy
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import Mock, patch

from PIL import Image
import ops
import ops_support as support
import rich_report
import visuals
REAL_CAPTURE = visuals.capture
from http_api import APIError
from test_ops import OperationFixture
from test_rich import Harness
from rich_fixtures import analysis, QUOTE, RUSSIAN
from reader_fixtures import reader


class PreflightAcceptance(OperationFixture, unittest.TestCase):
    def test_transient_auth_and_invalid_response_classification(self):
        for exc, retry in [(APIError('fixture', reason='network'), True), (APIError('fixture', 503), True),
                           (APIError('fixture', 429, retry_after=20), True), (APIError('fixture', 401), False),
                           (APIError('fixture', 403), False), (APIError('fixture', 400), False),
                           (APIError('fixture', reason='invalid_response'), False), (ValueError('bad auth'), False)]:
            with self.subTest(error=str(exc), retry=retry), patch('ops.ROOT', self.root), \
                 patch('readiness.diagnose', return_value={'configuration_ready': True}), \
                 patch('visuals.doctor', return_value={'ready': True}), patch('readiness.probe', side_effect=exc):
                result = ops.preflight(self.root, live=True)
                self.assertEqual(result['retryable'], retry)
                self.assertFalse(result['ready'])

    def test_real_preflight_exit2_preserves_wait_result(self):
        with patch('ops.command', return_value=[sys.executable, '-c',
                  'import json; print(json.dumps({"ready":False,"reason":"temporary_network","retryable":True})); raise SystemExit(2)']):
            result = ops.fresh_preflight(self.root, ops.installation(self.root))
        self.assertTrue(result['retryable'])

    def test_supervisor_transient_ready_then_single_bot_start(self):
        child = Mock(pid=900001)
        child.poll.return_value = child.wait.return_value = 0
        checks = [{'ready': False, 'reason': 'temporary_network', 'retryable': True}] * 2 + [{'ready': True}]
        states = []
        original = support.write_private
        def record(path, value):
            if Path(path).name == 'heartbeat.json': states.append(value.copy())
            return original(path, value)
        with patch('ops.fresh_preflight', side_effect=checks) as check, patch('ops.subprocess.Popen', return_value=child) as create, \
             patch('ops.process_table', return_value={}), patch('ops.wait_child', return_value=0), patch('ops.write_private', side_effect=record):
            self.assertEqual(ops.supervise(self.root, network_backoffs=(0,)), 0)
        self.assertEqual(check.call_count, 3)
        self.assertEqual(create.call_count, 1)
        self.assertEqual([s['network_attempt'] for s in states if s['state'] == 'waiting_network'], [1, 2])
        self.assertTrue(all(s['child'] is None for s in states if s['state'] == 'waiting_network'))

    def test_permanent_or_missing_blocks_without_spawning(self):
        for reason in ['configuration_not_ready', 'live_preconditions_failed', 'preflight_timeout', 'temporary_network']:
            with self.subTest(reason=reason), patch('ops.fresh_preflight', return_value={'ready': False, 'reason': reason}), \
                 patch('ops.subprocess.Popen') as child:
                self.assertEqual(ops.supervise(self.root), 78)
                child.assert_not_called()

    def test_real_sigterm_wait_and_inflight_preflight_are_interruptible(self):
        for mode in ['waiting', 'checking']:
            script = ('import ops; from pathlib import Path; import sys; '
                + ('ops.fresh_preflight=lambda *a,**k:{"ready":False,"reason":"temporary_network","retryable":True}; ' if mode == 'waiting'
                   else 'ops.command=lambda *a:[sys.executable,"-c","import time; time.sleep(120)"]; ')
                + 'raise SystemExit(ops.supervise(Path(sys.argv[1]),network_backoffs=(120,)))')
            child = subprocess.Popen([sys.executable, '-c', script, str(self.root)], cwd=ops.SOURCE)
            try:
                deadline = time.monotonic()+5
                while time.monotonic() < deadline:
                    p = self.root/'heartbeat.json'
                    state = json.loads(p.read_text()).get('state') if p.exists() else None
                    if state == ('waiting_network' if mode == 'waiting' else 'checking'): break
                    time.sleep(.05)
                self.assertEqual(state, 'waiting_network' if mode == 'waiting' else 'checking')
                time.sleep(.3)
                child.terminate()
                self.assertEqual(child.wait(timeout=5), 0)
                self.assertEqual(json.loads((self.root/'heartbeat.json').read_text())['state'], 'stopped')
            finally:
                if child.poll() is None: child.kill(); child.wait()
                (self.root/'heartbeat.json').unlink(missing_ok=True)


class ReportReaderAcceptance(Harness):
    def test_public_report_does_not_include_owner_accounting(self):
        self.evidence['billing_snapshot'] = {'usage': {'treg': {'confirmed_micro': 123456789, 'exposure_micro': 987654321}}}
        _, blocks = rich_report.blocks_for(analysis(self.evidence), self.evidence)
        text = json.dumps(blocks, ensure_ascii=False)
        self.assertNotIn('Учёт полученных расходов', text)
        self.assertNotIn('123.456789', text)
        self.assertNotIn('987.654321', text)

    def test_copy_quotes_qualifiers_and_hyperlinks_keep_audit_inside(self):
        self.evidence['identity']['markets'][0]['evidence'] = [{'source_id': 'S001', 'quote': 'only in Germany', 'observed': '2026-11-18'}]
        a = analysis(self.evidence)
        before = copy.deepcopy(a)
        _, blocks = rich_report.blocks_for(a, self.evidence)
        text = json.dumps(blocks, ensure_ascii=False)
        self.assertNotIn('эквивалентность автоматически', text)
        self.assertNotIn("['S001']", text)
        self.assertNotIn('"source_id"', text)
        self.assertIn(QUOTE, text)
        self.assertIn(RUSSIAN, text)
        self.assertIn('SYNTHETIC FIXTURE', text)
        self.assertEqual(a, before)
        self.assertIn('эквивалентность', json.dumps(a, ensure_ascii=False))
        market = next(b for b in blocks if b['kind'] == 'table' and b['rows'][0][0] == 'Рынок по источникам')
        self.assertEqual(market['links'][1][2], [('[S001]', 'https://example.com/plans')])
        payload = self.rendered()
        self.publish(__import__('rich_protocol').GoogleProtocol(), payload)


class JavascriptBrowserAcceptance(unittest.TestCase):
    def test_real_js_only_page_uses_pinned_gets_and_denies_private_and_direct_paths(self):
        requests = []
        html = b'''<!doctype html><meta charset="utf-8"><body><script src="/app.js"></script>'''
        js = b'''document.body.style.background='rgb(11, 88, 144)';
          document.body.style.color='white'; document.body.innerHTML='<h1>SYNTHETIC FIXTURE JavaScript rendered public page</h1>';
          document.cookie='secret=never';
          document.body.dataset.cookies=document.cookie;
          fetch('/data.json').then(r=>r.json()).then(v=>document.body.append(v.label));
          fetch('http://127.0.0.1/secret').catch(()=>{});
          fetch('http://169.254.169.254/metadata').catch(()=>{});
          fetch('http://10.0.0.1/secret').catch(()=>{});
          fetch('/write', {method:'POST',body:'blocked'}).catch(()=>{});
          fetch('/redirect').catch(()=>{});
          try {new WebSocket('ws://127.0.0.1/socket')}catch(e){}
          try {new RTCPeerConnection({iceServers:[{urls:'stun:127.0.0.1:3478'}]})}catch(e){}
          try {new Worker('/worker.js')}catch(e){}
          navigator.serviceWorker?.register('/sw.js').catch(()=>{});
          var frame=document.createElement('iframe'); frame.src='http://127.0.0.1/frame'; document.body.append(frame);
          if(document.cookie || typeof WebSocket!=='undefined' || typeof RTCPeerConnection!=='undefined' || typeof Worker!=='undefined') document.body.style.background='red';
        '''
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_GET(self):
                requests.append((self.path, dict(self.headers)))
                if self.path == '/redirect':
                    self.send_response(302); self.send_header('Location','http://127.0.0.1/redirect-secret'); self.end_headers(); return
                body, mime = (html, 'text/html') if self.path == '/' else (js, 'application/javascript') if self.path == '/app.js' else (b'{"label":"SYNTHETIC FIXTURE GET data"}', 'application/json')
                self.send_response(200); self.send_header('Content-Type', mime); self.send_header('Set-Cookie', 'server=blocked'); self.end_headers(); self.wfile.write(body)
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        actual = visuals.PublicTransport
        def resolver(host, port, **kwargs):
            address = '8.8.8.8' if host == 'example.com' else host
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', (address, port))]
        def connection(host, port, address, secure, timeout):
            self.assertEqual((host, address), ('example.com', '8.8.8.8'))
            # Test-only socket mapping AFTER production URL + DNS/IP checks.
            # Production PinnedConnection is separately exercised by transport tests.
            return http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=timeout)
        try:
            with patch('visuals.PublicTransport', side_effect=lambda d: actual(d, resolver, connection)), \
                 patch('http_api.OPENER.open', side_effect=AssertionError('no account network')):
                result = visuals._engine(url='http://example.com/')
            self.assertEqual(result['mode'], 'isolated_javascript')
            self.assertIn('dns_or_private_network_blocked', result['blocked_resources'])
            self.assertIn('resource_policy_blocked', result['blocked_resources'])
            self.assertEqual({p for p, h in requests}, {'/', '/app.js', '/data.json', '/redirect'})
            self.assertTrue(all('Cookie' not in h and 'Authorization' not in h for _, h in requests))
            with Image.open(io.BytesIO(base64.b64decode(result['png']))) as image:
                self.assertEqual(image.getpixel((1200, 700)), (11, 88, 144))
        finally:
            server.shutdown(); server.server_close(); thread.join(timeout=2)

    def test_real_hung_js_is_killed_by_parent_deadline(self):
        started = time.monotonic()
        retained, groups = {}, set()
        original = ops.signal_tracked
        def record(tracked, sig):
            retained.update(tracked)
            for pid in tracked:
                try: groups.add(os.getpgid(pid))
                except ProcessLookupError: pass
            original(tracked, sig)
        with patch('ops.signal_tracked', side_effect=record), patch('visuals.CAPTURE_WALL_SECONDS', 2), self.assertRaises(visuals.CaptureGap):
            visuals.capture(fixture_html='<body>SYNTHETIC FIXTURE<script>while(true){}</script>')
        self.assertLess(time.monotonic()-started, 7)
        self.assertTrue(groups)  # proves actual deadline cleanup was reached
        deadline = time.monotonic()+3
        while time.monotonic() < deadline:
            alive = {pid for pid, start in retained.items() if ops.process_table().get(pid, (None,None))[1] == start}
            if not alive: break
            time.sleep(.05)
        self.assertFalse(alive, 'Owned screenshot descendants survived deadline')

# Exercise the actual production phase orchestration and durable model admission;
# replace only remote inference/provider/Google/Telegram boundaries with fixtures.
import bot
import decisions
import progress
import quality
import report
from durable import Store, connect, DurablePause
from rich_fixtures import HTML
from rich_protocol import GoogleProtocol
from test_quality import Harness as QualityHarness, TelegramFixture


class IntegratedPipelineAcceptance(QualityHarness):
    def test_domain_to_continue_finish_restart_failed_google_retry_delivery100(self):
        for continue_once in (False, True):
            with self.subTest(continue_once=continue_once):
                # Each request uses the genuine owner-only message entry point.
                telegram = TelegramFixture()
                before_jobs = {r['id'] for r in self.db.execute('SELECT id FROM jobs')}
                bot.handle(self.db, telegram, 42, {'update_id': 100+int(continue_once), 'message': {
                    'chat': {'type': 'private', 'id': 42}, 'from': {'id': 42}, 'text': 'fixture.ru'}})
                job = next(r['id'] for r in self.db.execute('SELECT id FROM jobs') if r['id'] not in before_jobs)
                meta, png = REAL_CAPTURE(fixture_html=HTML)
                model_calls = []
                def model(schema, instructions, context, on_result, policy):
                    model_calls.append('planner' if 'candidates' in context else 'analysis')
                    if 'candidates' in context:
                        value = {'actions': [], 'gaps': [], 'stop': True}
                        if context['generation'] == 1:
                            value = {'actions': [self.choose(context, 'search', 'Медиа и ссылки')], 'gaps': [], 'stop': False}
                    else:
                        value = self.output(context)
                        value['reader'] = reader()
                    raw = json.dumps(value, ensure_ascii=False)
                    on_result(raw)
                    return raw
                def row(): return self.db.execute('SELECT * FROM jobs WHERE id=?', (job,)).fetchone()
                def phase():
                    self.assertTrue(self.store.start_task(job, row()['phase']))
                    bot.run_phase(self.store, row(), telegram, google, 'offline', 750000)
                def owner(choice):
                    decisions.notify_pending(self.store, telegram, 42)
                    d = self.db.execute("SELECT * FROM decisions WHERE job_id=? AND state='pending' ORDER BY revision DESC", (job,)).fetchone()
                    delivery = self.store.checkpoint(job, 'decision.delivery.v1:'+d['id'])
                    callback = self.callback(d, delivery, choice)
                    forged = copy.deepcopy(callback); forged['from']['id'] = 9
                    self.assertFalse(decisions.consume(self.store, 42, forged))
                    self.assertTrue(decisions.consume(self.store, 42, callback))
                    self.assertFalse(decisions.consume(self.store, 42, callback))
                google = report.GoogleDocs('not-used')
                proto = GoogleProtocol()
                with patch('research.request', side_effect=self.protocol), patch('report._codex_raw', side_effect=model), \
                     patch('report.shutil.which', return_value='/fixture/codex'), \
                     patch('visuals.capture', return_value=(meta, png)), patch.object(google, 'headers', return_value={}), \
                     patch('report.request', side_effect=proto), patch('google_rich.fetch_google_image', side_effect=proto.fetch_image):
                    phase()
                    self.assertEqual(row()['status'], 'paused')
                    self.assertTrue(self.store.checkpoint(job, 'collect')['identity']['markets'])
                    self.assertTrue(self.store.checkpoint(job, 'collect')['visuals']['complete'])
                    self.assertFalse(self.store.checkpoint(job, 'analyze'))
                    # Restart without owner reply cannot perform another call.
                    count = len(self.requests), len(model_calls)
                    self.db.close(); self.db = connect(self.dbpath); self.store = Store(self.db)
                    self.store.recover()
                    self.assertEqual(row()['status'], 'paused')
                    self.assertEqual(count, (len(self.requests), len(model_calls)))
                    if continue_once:
                        owner('c')
                        phase()
                        self.assertEqual(self.store.checkpoint(job, 'collect')['adaptive']['generation'], 1)
                        self.assertEqual(row()['status'], 'paused')
                    owner('f')
                    paid_count = len(self.requests)
                    phase()  # real analysis policy/ledger, fixture raw output only
                    self.assertEqual(row()['phase'], 'render')
                    phase()  # real OOXML/images/manifest
                    self.assertEqual(row()['phase'], 'publish')
                    self.assertLess(progress.snapshot(self.store, job)['percent'], 100)
                    payload = json.loads(row()['document'])
                    self.assertTrue(payload['fixture'])
                    self.assertTrue(payload['manifest']['images'])
                    proto.lose_create = True
                    with self.assertRaises(APIError): phase()
                    self.store.fail_task(job, 'publish', 'fixture_failed_publication')
                    self.assertEqual(proto.shares, 0)
                    self.assertLess(progress.snapshot(self.store, job)['percent'], 100)
                    self.db.close(); self.db = connect(self.dbpath); self.store = Store(self.db)
                    self.store.recover()
                    # /retry reuses imported Doc through appProperties, never replaying research.
                    bot.handle(self.db, telegram, 42, {'update_id': 200+int(continue_once), 'message': {
                        'chat': {'type': 'private', 'id': 42}, 'from': {'id': 42}, 'text': '/retry'}})
                    proto.lose_create = False
                    phase()
                    self.assertEqual(proto.uploads, 1)
                    self.assertEqual(proto.shares, 1)
                    self.assertEqual(row()['phase'], 'send')
                    self.assertLess(progress.snapshot(self.store, job)['percent'], 100)
                    phase()
                    self.assertEqual(row()['status'], 'done')
                    self.assertEqual(progress.snapshot(self.store, job)['percent'], 100)
                    self.assertTrue(self.store.checkpoint(job, 'publication.verified.v1'))
                    self.assertTrue(self.store.checkpoint(job, 'publication.sharing.v1'))
                    self.assertTrue(self.store.checkpoint(job, 'telegram.final.v1')['receipt'])
                    self.assertEqual(len(self.requests), paid_count)

class BrowserNetworkBackstopAcceptance(unittest.TestCase):
    def test_real_unrouted_browser_cannot_bypass_proxy_for_loopback(self):
        from playwright.sync_api import sync_playwright, Error
        seen=[]
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*a): pass
            def do_GET(self):
                seen.append(self.path); self.send_response(200); self.end_headers(); self.wfile.write(b'FORBIDDEN direct browser access')
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True); thread.start()
        try:
            os.environ['PLAYWRIGHT_BROWSERS_PATH']=str(visuals.BROWSERS)
            with socket.socket() as guard, sync_playwright() as pw:
                guard.bind(('127.0.0.1',0))
                browser=pw.chromium.launch(**visuals.launch_options(guard.getsockname()[1]))
                try:
                    context=browser.new_context(service_workers='block')
                    page=context.new_page()
                    # Deliberately install NO routing handler: exercise the real
                    # deny-direct-network fallback independently of Python policy.
                    for url in [f'http://127.0.0.1:{server.server_port}/direct',
                                f'http://localhost:{server.server_port}/direct', 'http://169.254.169.254/metadata']:
                        with self.subTest(url=url), self.assertRaises(Error): page.goto(url,timeout=2000)
                finally: browser.close()
            self.assertEqual(seen,[])
        finally:
            server.shutdown(); server.server_close(); thread.join(timeout=2)

class WaitingHeartbeatAcceptance(OperationFixture, unittest.TestCase):
    def test_real_waiting_heartbeat_advances_without_starting_bot(self):
        script=('import ops; from pathlib import Path; import sys; '
                'ops.fresh_preflight=lambda *a,**k:{"ready":False,"reason":"temporary_network","retryable":True}; '
                'raise SystemExit(ops.supervise(Path(sys.argv[1]),network_backoffs=(120,)))')
        child=subprocess.Popen([sys.executable,'-c',script,str(self.root)],cwd=ops.SOURCE)
        try:
            deadline=time.monotonic()+5
            while time.monotonic()<deadline:
                p=self.root/'heartbeat.json'
                first=json.loads(p.read_text()) if p.exists() else {}
                if first.get('state')=='waiting_network': break
                time.sleep(.05)
            self.assertEqual(first['state'],'waiting_network')
            time.sleep(5.2)
            second=json.loads(p.read_text())
            self.assertGreater(second['time'],first['time'])
            self.assertEqual(second['retry_at'],first['retry_at'])
            self.assertEqual(second['network_attempt'],1)
            self.assertIsNone(second['child'])
        finally:
            child.terminate(); self.assertEqual(child.wait(timeout=5),0)
