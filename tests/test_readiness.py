import copy
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import configuration as config
import google_probe
import http_api
import readiness
import report
import research
import setup_env

APPROVED = {'REA_PILOT_BUDGET_APPROVED': 'yes', 'REA_PILOT_APPROVAL_ID': 'offline-fixture',
            'REA_COST_REVIEWED': 'yes', 'REA_PILOT_BUDGET_USD': '2', 'TREG_BUDGET_USD': '0.75',
            'REA_CODEX_ALLOWANCE_USD': '1', 'REA_YANDEX_ALLOWANCE_USD': '0.25'}


def rich_doc():
    table = {'rows': 2, 'columns': 2, 'tableRows': []}
    for row in range(2):
        table['tableRows'].append({'tableCells': [
            {'content': [{'startIndex': 100 + row * 20 + col * 10,
                          'paragraph': {'elements': [{'textRun': {'content': google_probe.CELLS[row * 2 + col] + '\n'}}]}}]}
            for col in range(2)]})
    return {'tabs': [{'tabProperties': {'tabId': 't1'}, 'documentTab': {'body': {'content': [
        {'paragraph': {'paragraphStyle': {'namedStyleType': 'HEADING_1'}, 'elements': [
            {'textRun': {'content': google_probe.TEXT, 'textStyle': {'link': {'url': google_probe.LINK}}}},
            {'inlineObjectElement': {'inlineObjectId': 'logo'}}]}}, {'table': table}]}}}]}


class SafeConfig(unittest.TestCase):
    def test_env_is_data_and_errors_hide_values(self):
        self.assertEqual(config.parse_env("TREG_TOKEN='sensitive-value'\n# comment"), {'TREG_TOKEN': 'sensitive-value'})
        for line in ("TREG_TOKEN=$(touch /tmp/no)", "TREG_TOKEN='`id`'", "export TREG_TOKEN=private",
                     'UNSUPPORTED=private', "TREG_TOKEN='private'; exit", 'TREG_TOKEN=private\nTREG_TOKEN=private'):
            with self.subTest(line=line), self.assertRaises(ValueError) as error:
                config.parse_env(line)
            self.assertNotIn('private', str(error.exception))

    def test_permissions_precedence_and_symlink(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / '.env'
            path.write_text("TREG_TOKEN='file-secret'")
            path.chmod(0o600)
            env = {'TREG_TOKEN': 'process-secret'}
            self.assertEqual(config.load_env(path, env)['TREG_TOKEN'], 'process-secret')
            path.chmod(0o644)
            with self.assertRaises(ValueError):
                config.load_env(path, {})
            path.chmod(0o600)
            link = Path(folder) / 'link'
            link.symlink_to(path)
            with self.assertRaises(ValueError):
                config.load_env(link, {})

    def test_setup_is_offline_private_and_preserves_existing(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / '.env.example').write_text("TREG_TOKEN=''\n")
            with patch('setup_env.subprocess.run') as runner:
                setup_env.setup(root, create_venv=False)
                self.assertFalse(runner.called)
            self.assertEqual((root / '.env').stat().st_mode & 0o777, 0o600)
            self.assertEqual((root / 'data').stat().st_mode & 0o777, 0o700)
            (root / '.env').write_text("TREG_TOKEN='keep-me'\n")
            setup_env.setup(root, create_venv=False)
            self.assertIn('keep-me', (root / '.env').read_text())

    def test_token_requires_scope_and_private_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'auth.json'
            path.write_text(json.dumps({'client_id': 'x', 'client_secret': 'secret', 'refresh_token': 'secret',
                                        'scopes': ['wrong']}))
            path.chmod(0o600)
            with self.assertRaises(ValueError) as error:
                config.google_token_status(path)
            self.assertNotIn('secret', str(error.exception))


class BudgetGate(unittest.TestCase):
    def test_example_is_not_approval(self):
        with patch.dict(os.environ, {'TREG_BUDGET_USD': '0.75'}, clear=True):
            with self.assertRaisesRegex(ValueError, 'не утверждён'):
                config.pilot_budget()

    def test_no_network_or_codex_without_approval(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(http_api.OPENER, 'open') as network, patch('report.subprocess.run') as model:
            for service in ('treg', 'Яндекс'):
                with self.assertRaises(ValueError):
                    http_api.request(service, 'https://unused.ru')
            with self.assertRaises(ValueError):
                report.analyze({'sources': [{'id': 'S001'}]})
            self.assertFalse(network.called)
            self.assertFalse(model.called)

    def test_allocations_precision_and_provider_pair(self):
        self.assertEqual(config.pilot_budget(APPROVED).total_micro, 2_000_000)
        for key, value in [('REA_PILOT_BUDGET_USD', '1'), ('TREG_BUDGET_USD', 'NaN'),
                           ('TREG_BUDGET_USD', 'Infinity'), ('TREG_BUDGET_USD', '0.0000001'),
                           ('REA_CODEX_ALLOWANCE_USD', '-1'), ('REA_COST_REVIEWED', 'no'),
                           ('REA_PILOT_APPROVAL_ID', ''), ('YANDEX_API_KEY', 'only-one')]:
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                config.pilot_budget({**APPROVED, key: value})
        with self.assertRaises(ValueError):
            config.pilot_budget({**APPROVED, 'YANDEX_API_KEY': 'x', 'YANDEX_FOLDER_ID': 'x', 'REA_YANDEX_ALLOWANCE_USD': '0'})

    def test_treg_http_requires_bounded_cap_before_network(self):
        with patch.dict(os.environ, APPROVED, clear=True), patch.object(http_api.OPENER, 'open') as network:
            for headers in ({}, {'X-Treg-Route-Max-Cost': '1'}, {'X-Treg-Route-Max-Cost': 'NaN'}):
                with self.assertRaises(ValueError):
                    http_api.request('treg', 'https://treg.to/call/treg.web.search', headers=headers, payload={'q': 'fixture'})
            self.assertFalse(network.called)

    def test_missing_treg_cost_is_reserved_not_reported_free(self):
        target = research.Target('fixture.ru', 'https://fixture.ru', '2026-05-18', '2026-11-18')
        task = research.Research(target, '2026-11-18', 15000, 'fixture')
        with patch('research.request', return_value=({'output': {}}, {'X-Treg-Call-Id': 'fixture'})):
            task.treg('treg.web.search', {'q': 'fixture'}, 15000)
        self.assertEqual(task.remaining, 0)
        self.assertEqual(task.calls[0]['uncertain_micro'], 15000)
        self.assertNotIn('cost_micro', task.calls[0])

    def test_above_cap_settlement_is_recorded(self):
        target = research.Target('fixture.ru', 'https://fixture.ru', '2026-05-18', '2026-11-18')
        task = research.Research(target, '2026-11-18', 15000, 'fixture')
        with patch('research.request', return_value=({'output': {}}, {'X-Treg-Cost-Micro': '16000'})):
            task.treg('treg.web.search', {'q': 'fixture'}, 15000)
        self.assertEqual(task.remaining, -1000)
        self.assertTrue(task.calls[0]['over_cap'])


class Diagnostics(unittest.TestCase):
    def test_doctor_is_offline_and_redacted(self):
        with patch.dict(os.environ, {'TREG_TOKEN': 'never-print-this'}, clear=True), patch('readiness.load_env'), patch('readiness.codex_status', return_value={'state': 'missing'}), patch('readiness.request') as network:
            result = readiness.diagnose()
        self.assertFalse(result['configuration_ready'])
        self.assertFalse(result['live_verified'])
        self.assertNotIn('never-print-this', json.dumps(result))
        self.assertFalse(network.called)

    def test_cli_only_runs_metadata_and_help(self):
        def cli(command, **kwargs):
            if command[1:] == ['--version']:
                return SimpleNamespace(returncode=0, stdout='codex-cli 0.169.0-alpha.11.1', stderr='')
            if command[1:] == ['login', 'status']:
                return SimpleNamespace(returncode=0, stdout='Logged in using API key: never-print-this', stderr='')
            if command[1:] == ['features', 'list']:
                return SimpleNamespace(returncode=0, stdout='\n'.join(f'{name} stable false' for name in readiness.FEATURES), stderr='')
            self.assertEqual(command[-1], '--help')
            return SimpleNamespace(returncode=0, stdout=' '.join(readiness.FLAGS), stderr='')
        with patch('readiness.shutil.which', return_value='/fake/codex'), patch('readiness.subprocess.run', side_effect=cli):
            result = readiness.codex_status()
        self.assertEqual(result['state'], 'compatible_locally')
        self.assertEqual(result['login'], 'api_key')
        self.assertNotIn('never-print-this', json.dumps(result))

    def test_telegram_probe_does_not_consume_updates(self):
        with patch('readiness.load_env'), patch.dict(os.environ, {'TELEGRAM_BOT_TOKEN': '123:secret'}, clear=True), patch('readiness.request', return_value=({'ok': True, 'result': {'is_bot': True}}, {})) as network:
            result = readiness.probe('telegram')
        self.assertTrue(network.call_args.args[1].endswith('/getMe'))
        self.assertNotIn('secret', json.dumps(result))

    def test_catalog_never_calls_billable_route_or_uses_keys(self):
        with patch('readiness.request', return_value=({'endpoint': {}}, {})) as network:
            result = readiness.catalog_snapshot()
        self.assertEqual(len(result['rows']), 5)
        for call in network.call_args_list:
            self.assertIn('/catalog/endpoints/', call.args[1])
            self.assertNotIn('/call/', call.args[1])
            self.assertNotIn('headers', call.kwargs)


class GoogleProbe(unittest.TestCase):
    def test_offline_plan_does_not_publish(self):
        with patch('google_probe.request') as network:
            self.assertEqual(google_probe.plan()['network_requests'], 0)
        self.assertFalse(network.called)

    def test_verification_requires_rich_content_including_table_text(self):
        self.assertTrue(google_probe.verify(rich_doc()))
        doc = rich_doc()
        cell = doc['tabs'][0]['documentTab']['body']['content'][1]['table']['tableRows'][0]['tableCells'][0]
        cell['content'][0]['paragraph']['elements'][0]['textRun']['content'] = 'unverified'
        with self.assertRaises(ValueError):
            google_probe.verify(doc)

    def test_share_only_after_full_verification(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            data = root / 'data'
            data.mkdir(mode=0o700)
            doc = rich_doc()
            doc['tabs'][0]['documentTab']['body']['content'][0]['paragraph']['paragraphStyle'] = {}
            with patch('google_probe.local_path', side_effect=lambda value: root / value), patch('google_probe.google_token_status'), patch('google_probe.GoogleDocs') as docs, patch('google_probe.request', return_value=(doc, {})) as network:
                docs.return_value.headers.return_value = {}
                docs.return_value.open_or_create.return_value = 'probe42'
                with self.assertRaisesRegex(ValueError, 'sharing'):
                    google_probe.run_probe(share=True)
                self.assertFalse(any('/permissions' in c.args[1] for c in network.call_args_list))

    def test_verified_probe_reuses_saved_id_and_verifies_public_permission(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'data').mkdir(mode=0o700)
            permissions = []
            order = []
            def network(service, url, payload=None, **kwargs):
                if '/permissions' in url:
                    order.append('permission')
                    if payload:
                        permissions.append({'id': 'public', **payload})
                        return {'id': 'public'}, {}
                    return {'permissions': permissions}, {}
                order.append('read')
                return rich_doc(), {}
            with patch('google_probe.local_path', side_effect=lambda value: root / value), patch('google_probe.google_token_status'), patch('google_probe.GoogleDocs') as docs, patch('google_probe.request', side_effect=network):
                docs.return_value.headers.return_value = {}
                docs.return_value.open_or_create.return_value = 'probe42'
                first = google_probe.run_probe(share=True)
                google_probe.run_probe(share=True)
            self.assertEqual(docs.return_value.open_or_create.call_count, 1)
            self.assertEqual(len(permissions), 1)
            self.assertEqual(order[0], 'read')
            self.assertEqual(first['sharing'], 'anyone_reader_api_verified')
            self.assertEqual((root / 'data/google-probe.json').stat().st_mode & 0o777, 0o600)

    def test_builds_from_empty_document_using_returned_cell_indexes(self):
        full = rich_doc()
        text_only = copy.deepcopy(full)
        content = text_only['tabs'][0]['documentTab']['body']['content']
        content.pop()  # no table yet
        content[0]['paragraph']['elements'].pop()  # no image yet
        empty_table = copy.deepcopy(full)
        empty_table_content = empty_table['tabs'][0]['documentTab']['body']['content']
        empty_table_content[0]['paragraph']['elements'].pop()
        for row in empty_table_content[1]['table']['tableRows']:
            for cell in row['tableCells']:
                cell['content'][0]['paragraph']['elements'][0]['textRun']['content'] = '\n'
        filled = copy.deepcopy(full)
        filled['tabs'][0]['documentTab']['body']['content'][0]['paragraph']['elements'].pop()
        snapshots = iter([{'body': {'content': []}}, text_only, empty_table, filled, full])
        mutations = []
        def network(service, url, payload=None, **kwargs):
            if payload:
                mutations.append(payload['requests'])
                return {}, {}
            return next(snapshots), {}
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'data').mkdir(mode=0o700)
            with patch('google_probe.local_path', side_effect=lambda value: root / value), patch('google_probe.google_token_status'), patch('google_probe.GoogleDocs') as docs, patch('google_probe.request', side_effect=network):
                docs.return_value.headers.return_value = {}
                docs.return_value.open_or_create.return_value = 'probe42'
                result = google_probe.run_probe()
        self.assertEqual(result['sharing'], 'not_requested')
        self.assertEqual(mutations[0][0]['insertText']['location']['index'], 1)
        self.assertEqual(mutations[1][0]['insertTable']['endOfSegmentLocation'], {'tabId': 't1'})
        self.assertEqual([item['insertText']['location']['index'] for item in mutations[2]], [130, 120, 110, 100])
        self.assertIn('insertInlineImage', mutations[3][0])


if __name__ == '__main__':
    unittest.main()
