"""Stage 6 synthetic protocols; no provider/account calls or real competitor."""
import copy
import io
import json
import socket
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch, Mock

from PIL import Image

import bot
import google_rich
import quality
import report
import rich_report
import visuals
from durable import Store, connect, DurablePause, digest
from http_api import APIError
from rich_fixtures import seed, translated, analysis, HTML, QUOTE, RUSSIAN
from rich_protocol import GoogleProtocol, converted_docx


def fixture_png(color='#eeeeee'):
    b = io.BytesIO(); Image.new('RGB', (1280, 800), color).save(b, 'PNG'); return b.getvalue()


def capture_fixture(url):
    return {'fixture': True, 'final_url': None, 'redirects': [], 'limitations': ['SYNTHETIC FIXTURE mock capture protocol'],
            'blocked_resources': [], 'requests': 0, 'bytes': 0}, fixture_png()


class Harness(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = connect(Path(self.temp.name) / 'test.db')
        self.job = 'e'*32
        with self.db:
            self.db.execute("INSERT INTO jobs(id,update_id,chat,target,status) VALUES(?,1,42,'{}','queued')", (self.job,))
        self.store = Store(self.db)
        self.store.ensure_tasks(self.job)
        self.evidence = seed(self.store, self.job)

    def tearDown(self):
        self.db.close(); self.temp.cleanup()

    def rendered(self, images=True):
        evidence = self.evidence
        if images: evidence = visuals.collect(self.store, self.job, evidence, capture_fixture)
        a = analysis(evidence)
        self.store.save_checkpoint(self.job, 'collect', evidence)
        self.store.save_checkpoint(self.job, 'analyze', a)
        payload = rich_report.render(self.store, self.job, a, evidence)
        self.store.save_checkpoint(self.job, 'render', payload)
        return payload

    def publish(self, proto, payload):
        google = report.GoogleDocs('not-used')
        def saved(doc_id):
            with self.db: self.db.execute('UPDATE jobs SET doc_id=? WHERE id=?', (doc_id, self.job))
        with patch.object(google, 'headers', return_value={}), patch('report.request', side_effect=proto), patch('google_rich.fetch_google_image', side_effect=proto.fetch_image):
            return google.publish_rich(self.store, self.job, payload, saved)


class AttributedFactTests(Harness):
    def checked(self, claim):
        return quality.check_entry('summary', claim, quality.registry(self.evidence), self.evidence)

    def test_russian_summary_from_english_quote_is_attributed_not_hypothesis(self):
        result = analysis(self.evidence)
        self.assertEqual(result['summary'][0]['text'], RUSSIAN)
        self.assertEqual(result['summary'][0]['claim_type'], 'observation')
        self.assertEqual(result['summary'][0]['citations'][0]['quote'], QUOTE)
        self.assertFalse(result['_quality']['requires_decision'])
        self.assertIn('entailment_unverified', result['_quality']['semantic_verification'])
        self.assertIn('эквивалентность', ';'.join(result['summary'][0]['limitations']))

    def test_unmarked_paraphrase_still_rejected(self):
        c = translated(); del c['attribution']
        with self.assertRaises(ValueError): self.checked(c)

    def test_numbers_units_and_date_fabrication_rejected(self):
        for text in [RUSSIAN.replace('19', '9'), RUSSIAN.replace('$', '€'), RUSSIAN+' В 2026 году.', RUSSIAN.replace('$19', '19')]:
            with self.subTest(text=text), self.assertRaises(ValueError): self.checked(translated(text=text))

    def test_annual_billing_and_tax_caveats_cannot_disappear(self):
        for rendering in ['при годовой оплате', 'не включены', 'только в Германии']:
            c = translated(); c['text'] = c['text'].replace(rendering, '')
            with self.subTest(rendering=rendering), self.assertRaises(ValueError): self.checked(c)

    def test_misprojected_modal_is_rejected(self):
        self.evidence['sources'][0]['text'] = 'Plans may improve team workflows.'
        c = translated('План точно улучшает процессы команды.', self.evidence['sources'][0]['text'])
        c['attribution']['qualifiers'] = [{'quote': 'may', 'rendering': 'точно'}]
        with self.assertRaises(ValueError): self.checked(c)
        c['text'] = 'План может улучшать процессы команды.'
        c['attribution']['qualifiers'][0]['rendering'] = 'может'
        self.assertTrue(self.checked(c))

    def test_forged_support_and_unattributed_extra_source_rejected(self):
        c = translated(); c['citations'][0]['quote'] = 'Completely unrelated invented source quote.'
        with self.assertRaises(ValueError): self.checked(c)
        c = translated(); c['sources'].append('S003')
        with self.assertRaises(ValueError): self.checked(c)

    def test_causal_explanation_is_a_hypothesis(self):
        c = translated(RUSSIAN + ' Благодаря этому выросли продажи.')
        with self.assertRaises(ValueError): self.checked(c)

    def test_translated_timeline_keeps_original_iso_date_and_publisher_caveat(self):
        e = copy.deepcopy(self.evidence)
        q = e['sources'][1]['text']
        c = translated('Издатель сообщил о запуске продукта 2026-08-12 и описал рабочее пространство команды.', q, 'S002')
        c.update(claim_type='event', date='2026-08-12'); c['attribution']['qualifiers'] = []
        a = {k: [] for k in report.SECTIONS}; a['timeline'] = [c]
        result = quality.review_analysis(a, e)
        self.assertEqual(result['timeline'][0]['date'], '2026-08-12')
        self.assertIn('Дата заявлена издателем', ';'.join(result['timeline'][0]['limitations']))
        c['date'] = '2025-08-12'
        self.assertFalse(quality.review_analysis(a, e)['timeline'])

    def test_numeric_equality_does_not_claim_semantic_verification(self):
        a = analysis(self.evidence)
        self.assertIn('unverified', a['_quality']['semantic_verification'])
        self.assertIn('семантика', quality.LIMITATION)


class PublicTransportTests(unittest.TestCase):
    @staticmethod
    def resolve(address):
        return lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, '', (address, 443))]

    def test_private_mixed_and_transition_dns_denied(self):
        for address in ['127.0.0.1', '10.1.2.3', '169.254.169.254', '::1', 'fc00::1', '::ffff:8.8.8.8', '2002:0808:0808::1', '0.0.0.0', '224.0.0.1', 'ff02::1', 'fec0::1']:
            with self.subTest(address=address), self.assertRaises(visuals.CaptureGap):
                visuals.public_addresses('example.com', 443, self.resolve(address))
        mixed = lambda *a, **k: self.resolve('8.8.8.8')()+self.resolve('127.0.0.1')()
        with self.assertRaises(visuals.CaptureGap): visuals.public_addresses('example.com', 443, mixed)

    def test_bad_urls_credentials_ports_schemes_denied(self):
        for url in ['file:///etc/passwd', 'https://a:b@example.com', 'https://example.com:444', 'https://x.local/a', 'https://localhost', 'http://foo.internal/', 'https://example.com\\@127.0.0.1', 'https://example.com/\nx']:
            with self.subTest(url=url), self.assertRaises(visuals.CaptureGap): visuals.checked_url(url)

    def make(self, responses, resolver=None):
        connections = []
        def connection(host, port, address, secure, timeout):
            status, headers, body = responses.pop(0)
            response = SimpleNamespace(status=status, getheaders=lambda: list(headers.items()), read=io.BytesIO(body).read)
            conn = SimpleNamespace(request=Mock(), getresponse=lambda: response, close=Mock())
            connections.append((host, address, conn))
            return conn
        return visuals.PublicTransport(time.monotonic()+10, resolver or self.resolve('8.8.8.8'), connection), connections

    def test_connection_uses_validated_ip_not_second_hostname_resolution(self):
        t, conns = self.make([(200, {'Content-Type': 'text/html'}, b'<html>fixture</html>')])
        self.assertEqual(t.fetch('https://example.com')['body'], b'<html>fixture</html>')
        self.assertEqual(conns[0][:2], ('example.com', '8.8.8.8'))
        headers = conns[0][2].request.call_args.kwargs['headers']
        self.assertNotIn('Cookie', headers); self.assertNotIn('Authorization', headers)

    def test_private_redirect_denied_before_second_connection(self):
        resolver = lambda host, *a, **k: self.resolve('127.0.0.1' if host == '127.0.0.1' else '8.8.8.8')()
        t, conns = self.make([(302, {'Location': 'https://127.0.0.1/secret'}, b'')], resolver)
        with self.assertRaises(visuals.CaptureGap): t.fetch('https://example.com/')
        self.assertEqual(len(conns), 1)

    def test_dns_rebinding_on_redirect_is_rechecked(self):
        answers = ['8.8.8.8', '127.0.0.1']
        resolver = lambda *a, **k: self.resolve(answers.pop(0))()
        t, conns = self.make([(302, {'Location': '/next'}, b'')], resolver)
        with self.assertRaises(visuals.CaptureGap): t.fetch('https://example.com/')
        self.assertEqual(len(conns), 1)

    def test_loop_size_compression_and_request_limits(self):
        for responses in [[(302, {'Location': '/loop'}, b'')]*4,
                          [(200, {'Content-Type': 'text/html', 'Content-Length': '2000001'}, b'')],
                          [(200, {'Content-Type': 'text/html', 'Content-Encoding': 'gzip'}, b'x')],
                          [(200, {'Content-Type': 'text/html'}, b'x'*2000001)]]:
            t, _ = self.make(responses)
            with self.assertRaises(visuals.CaptureGap): t.fetch('https://example.com')
        t, conns = self.make([]); t.requests = visuals.MAX_REQUESTS
        with self.assertRaises(visuals.CaptureGap): t.fetch('https://example.com')
        self.assertFalse(conns)

    def test_image_verification_redirects_never_followed(self):
        t, conns = self.make([(302, {'Location': 'https://public.example.org/x'}, b'')])
        with self.assertRaises(visuals.CaptureGap): t.fetch('https://lh3.googleusercontent.com/x', max_redirects=0)
        self.assertEqual(len(conns), 1)


class VisualCollectionTests(Harness):
    def test_checkpoint_reuse_no_repeated_capture(self):
        capture = Mock(side_effect=capture_fixture)
        result = visuals.collect(self.store, self.job, self.evidence, capture)
        self.assertEqual(len(result['visuals']['items']), 3)
        self.assertEqual(capture.call_count, 3)
        with patch('visuals.capture', side_effect=AssertionError('no replay')):
            self.assertEqual(visuals.collect(self.store, self.job, self.evidence), result)
        for item in result['visuals']['items']:
            self.assertEqual(self.store.read_artifact(self.job, item['artifact'])['metadata']['source'], item['source'])

    def test_capture_gaps_are_not_placeholder_images(self):
        result = visuals.collect(self.store, self.job, self.evidence, Mock(side_effect=visuals.CaptureGap('http_403')))
        self.assertTrue(all(i['status'] == 'gap' and 'artifact' not in i for i in result['visuals']['items']))
        self.assertIn('http_403', json.dumps(quality.collection_gate(result)))

    def test_finish_and_render_phase_forbid_collection(self):
        capture = Mock(side_effect=capture_fixture)
        self.store.save_checkpoint(self.job, 'quality.owner_finish.v1', {'limitations_accepted': True})
        with self.assertRaises(DurablePause): visuals.collect(self.store, self.job, self.evidence, capture)
        capture.assert_not_called()
        with self.db:
            self.db.execute('DELETE FROM checkpoints')
            self.db.execute("UPDATE jobs SET phase='render'")
        with self.assertRaises(DurablePause): visuals.collect(self.store, self.job, self.evidence, capture)

    def test_intent_without_receipt_becomes_gap_never_replayed(self):
        key = visuals.SCHEMA + ':0'
        self.store.save_checkpoint(self.job, key, {'schema': visuals.SCHEMA, 'generation': '0', 'evidence_digest': digest(self.evidence),
            'deadline': time.time()+100, 'intents': ['S001'], 'items': [], 'complete': False})
        capture = Mock(side_effect=capture_fixture)
        result = visuals.collect(self.store, self.job, self.evidence, capture)
        self.assertEqual(capture.call_count, 2)
        self.assertEqual(result['visuals']['items'][0]['reason'], 'capture_outcome_unknown_not_replayed')

    def test_changed_input_same_generation_cannot_restart_visual_scope(self):
        visuals.collect(self.store, self.job, self.evidence, capture_fixture)
        self.evidence['observed'] = '2026-11-19'
        with self.assertRaises(DurablePause): visuals.collect(self.store, self.job, self.evidence, capture_fixture)

    def test_capture_scope_is_bounded_and_omissions_explicit(self):
        self.evidence['sources'] = [dict(self.evidence['sources'][0], id=f'S{n:03}', url=f'https://example.com/page/{n}',
            document={**self.evidence['sources'][0]['document'], 'url': f'https://example.com/page/{n}'}) for n in range(12)]
        capture = Mock(side_effect=capture_fixture)
        result = visuals.collect(self.store, self.job, self.evidence, capture)
        self.assertEqual(capture.call_count, 6)
        self.assertEqual(sum(i['status'] == 'gap' for i in result['visuals']['items']), 6)

    def test_render_uses_stored_images_and_never_captures(self):
        p = self.rendered()
        with patch('visuals.capture', side_effect=AssertionError('render cannot capture')):
            p2 = rich_report.render(self.store, self.job, self.store.checkpoint(self.job, 'analyze'), self.store.checkpoint(self.job, 'collect'))
        self.assertEqual(p, p2)
        self.assertEqual(len(p['manifest']['images']), 4)  # 1 actual chart + 3 synthetic protocol images

    def test_modified_screenshot_provenance_or_chart_values_refused(self):
        self.rendered()
        e = self.store.checkpoint(self.job, 'collect'); a = self.store.checkpoint(self.job, 'analyze')
        e['sources'][3]['keyword_metrics'][0]['monthly_volume'] = 999999
        a['_quality']['evidence_digest'] = digest(e)
        with self.assertRaises(DurablePause): rich_report.render(self.store, self.job, a, e)


class RichPublicationTests(Harness):
    def test_native_tables_links_images_roundtrip_then_reader_sharing(self):
        p = self.rendered(); proto = GoogleProtocol()
        url = self.publish(proto, p)
        self.assertIn('fixtureDoc', url)
        self.assertEqual(proto.uploads, 1); self.assertEqual(proto.shares, 1)
        self.assertEqual(self.store.checkpoint(self.job, 'publication.verified.v1')['images'], 4)
        self.assertEqual(self.store.checkpoint(self.job, 'publication.sharing.v1')['anyone'], 'reader')
        self.publish(proto, p)
        self.assertEqual(proto.uploads, 1); self.assertEqual(proto.shares, 1)

    def test_lost_create_response_reconciles_without_second_import(self):
        p = self.rendered(); proto = GoogleProtocol(); proto.lose_create = True
        with self.assertRaises(APIError): self.publish(proto, p)
        self.assertTrue(self.store.checkpoint(self.job, 'publication_create_intent'))
        self.publish(proto, p)
        self.assertEqual(proto.uploads, 1)

    def test_unknown_create_not_found_never_blindly_recreates(self):
        p = self.rendered(); proto = GoogleProtocol(); proto.lose_create = True
        with self.assertRaises(APIError): self.publish(proto, p)
        proto.files = []
        with self.assertRaises(DurablePause): self.publish(proto, p)
        self.assertEqual(proto.uploads, 1); self.assertEqual(proto.shares, 0)

    def test_lost_share_response_rechecks_permissions_without_duplicate(self):
        p = self.rendered(); proto = GoogleProtocol(); proto.lose_share = True
        with self.assertRaises(APIError): self.publish(proto, p)
        self.publish(proto, p)
        self.assertEqual(proto.uploads, 1); self.assertEqual(proto.shares, 1)

    def test_unknown_share_outcome_not_listed_does_not_repeat_permission_create(self):
        p = self.rendered(); proto = GoogleProtocol(); proto.lose_share = True
        with self.assertRaises(APIError): self.publish(proto, p)
        proto.permissions = []
        with self.assertRaises(DurablePause): self.publish(proto, p)
        self.assertEqual(proto.shares, 1)

    def test_missing_text_table_link_or_image_prevents_sharing(self):
        mutations = [lambda d: d['tabs'][0]['documentTab']['body']['content'].pop(0),
                     lambda d: next(n['table'] for n in d['tabs'][0]['documentTab']['body']['content'] if 'table' in n)['tableRows'].pop(),
                     lambda d: d['tabs'][0]['documentTab']['inlineObjects'].clear()]
        for mutation in mutations:
            with self.subTest(mutation=mutation):
                p = self.rendered(); proto = GoogleProtocol(); proto.corrupt = mutation
                # New independent publication attempt for each mutation.
                with self.db:
                    self.db.execute('UPDATE jobs SET doc_id=NULL')
                    self.db.execute("DELETE FROM checkpoints WHERE name IN ('publication_create_intent','publication.share_intent.v1')")
                with self.assertRaises(DurablePause): self.publish(proto, p)
                self.assertEqual(proto.shares, 0)

    def test_different_image_pixels_prevent_public_sharing(self):
        p = self.rendered(); proto = GoogleProtocol()
        proto.fetch_image = lambda url: fixture_png('#d00000')
        with self.assertRaises(DurablePause): self.publish(proto, p)
        self.assertEqual(proto.shares, 0)

    def test_wrong_generation_multiple_files_or_writer_permission_blocked(self):
        p = self.rendered()
        for mode in ['generation', 'duplicate', 'writer']:
            proto = GoogleProtocol()
            self.publish(proto, p)
            with self.db:
                self.db.execute('UPDATE jobs SET doc_id=NULL')
            if mode == 'generation': proto.files[0]['appProperties']['rea_sha256'] = 'other'
            elif mode == 'duplicate': proto.files *= 2
            else: proto.permissions[0]['role'] = 'writer'
            with self.subTest(mode=mode), self.assertRaises(DurablePause): self.publish(proto, p)
            # Restore database intent for next independent fixture service.
            with self.db:
                self.db.execute("DELETE FROM checkpoints WHERE name IN ('publication_create_intent','publication.share_intent.v1')")
                self.db.execute('UPDATE jobs SET doc_id=NULL')

    def test_changed_collection_after_render_cannot_publish_old_generation(self):
        p = self.rendered(); proto = GoogleProtocol()
        e = self.store.checkpoint(self.job, 'collect'); e['adaptive']['generation'] = 1
        self.store.save_checkpoint(self.job, 'collect', e)
        with self.assertRaises(DurablePause): self.publish(proto, p)
        self.assertFalse(proto.calls)

    def test_changed_render_payload_cannot_be_published(self):
        p = self.rendered(); proto = GoogleProtocol(); p['title'] = 'changed'
        with self.assertRaises(DurablePause): self.publish(proto, p)
        self.assertFalse(proto.calls)

    def test_rich_docx_contains_no_external_images_or_personal_experiments(self):
        p = self.rendered()
        data = self.store.read_artifact(self.job, p['artifact'])['content']
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            xml = archive.read('word/document.xml').decode()
            rels = archive.read('word/_rels/document.xml.rels').decode()
        self.assertIn('SYNTHETIC FIXTURE', xml)
        self.assertIn('Краткое резюме', xml)
        self.assertNotIn('Тактики конкурента для проверки', xml)
        self.assertNotIn('r:link=', xml)
        self.assertIn('Target="media/image1.png"', rels)
        google_rich.verify(converted_docx(data), p['manifest'])

    def test_dropped_source_hyperlinks_fail_readback(self):
        p = self.rendered(); data = self.store.read_artifact(self.job, p['artifact'])['content']
        doc = converted_docx(data)
        def strip(node):
            if isinstance(node, dict):
                node.pop('textStyle', None)
                for value in node.values(): strip(value)
            elif isinstance(node, list):
                for value in node: strip(value)
        strip(doc)
        with self.assertRaises(DurablePause): google_rich.verify(doc, p['manifest'])

    def test_single_snapshot_not_chart_of_dynamics_and_estimates_labeled(self):
        data, gaps = rich_report.datasets(self.evidence)
        self.assertEqual(len(data), 1); self.assertFalse(data[0]['temporal'])
        self.assertIn('не трафик', data[0]['limitations'])
        self.assertEqual(quality.registry(self.evidence)['S004']['role'], 'provider_estimate_or_sample')
        self.evidence['sources'][3]['keyword_metrics'] = [{'keyword': 'x', 'monthly_volume': float('nan')}]
        data, gaps = rich_report.datasets(self.evidence)
        self.assertFalse(data); self.assertIn('временной ряд отсутствует', ' '.join(gaps))


class ReadinessTests(unittest.TestCase):
    def test_rich_readiness_reports_missing_dependencies_without_network(self):
        import readiness
        from importlib.metadata import PackageNotFoundError
        with patch('importlib.metadata.version', side_effect=PackageNotFoundError), patch('http_api.OPENER.open', side_effect=AssertionError('no network')):
            result = readiness.rich_status()
        self.assertEqual(result['state'], 'needs_setup')
        self.assertTrue(all(v is None for v in result['packages'].values()))


class RealChromiumFixtureTests(Harness):
    def test_real_offline_chromium_captures_html_not_a_drawn_placeholder(self):
        # Must run with installed pinned browser, outside restrictive host sandbox.
        meta, png = visuals.capture(fixture_html=HTML)
        self.assertTrue(meta['fixture']); self.assertEqual(meta['requests'], 0)
        with Image.open(io.BytesIO(png)) as image:
            self.assertEqual(image.size, (1280, 800))
            self.assertGreater(len(image.getcolors(1_000_000)), 100)
        # Full rich publication protocol with actual Chromium PNG bytes, not a
        # drawn mock. Google is the only protocol fixture in this part.
        evidence = visuals.collect(self.store, self.job, self.evidence, lambda url: (meta, png))
        analyzed = analysis(evidence)
        self.store.save_checkpoint(self.job, 'collect', evidence)
        self.store.save_checkpoint(self.job, 'analyze', analyzed)
        payload = rich_report.render(self.store, self.job, analyzed, evidence)
        self.store.save_checkpoint(self.job, 'render', payload)
        proto = GoogleProtocol()
        self.publish(proto, payload)
        self.assertEqual(len(payload['manifest']['images']), 4)
        self.assertEqual(proto.uploads, 1); self.assertEqual(proto.shares, 1)
        # Javascript, WebSockets and CSS private-resource references cannot get
        # network access in offline fixture mode; this still uses real Chromium.
        hostile = HTML.replace('</head>', '<script>fetch("http://127.0.0.1:1")</script><style>body{background-image:url(http://169.254.169.254/metadata)}</style></head>')
        meta, _ = visuals.capture(fixture_html=hostile)
        self.assertEqual(meta['requests'], 0)
        self.assertIn('resource_policy_blocked', meta['blocked_resources'])

    def test_real_url_mode_routes_through_guarded_transport_without_public_network(self):
        def local_response(transport, url, **kwargs):
            return {'url': url, 'body': HTML.encode(), 'mime': 'text/html', 'redirects': []}
        with patch.object(visuals.PublicTransport, 'fetch', local_response), patch('visuals.public_addresses', side_effect=AssertionError('no DNS in offline route fixture')):
            meta = visuals._engine(url='https://example.com/synthetic-fixture')
        self.assertEqual(meta['final_url'], 'https://example.com/synthetic-fixture')
        self.assertEqual(meta['requests'], 0)
        self.assertTrue(meta['png'])


if __name__ == '__main__': unittest.main()
