"""Offline operations fixtures. Fake launchctl never establishes real installation."""
import hashlib
import json
import logging
import os
from pathlib import Path
import plistlib
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import bot
import ops
import ops_support as support
import visuals
from durable import Store, PaidSession, connect
from test_durable import job, APPROVED
from configuration import pilot_budget


class FakeLaunchctl:
    def __init__(self):
        self.calls = []
        self.loaded = self.running = False
        self.disabled = False
        self.fail = None

    def __call__(self, *args):
        self.calls.append(args)
        code, out = 0, ''
        if args[0] == self.fail: return SimpleNamespace(returncode=5, stdout='', stderr='fixture')
        if args[0] == 'print': code, out = (0, 'state = running' if self.running else 'state = waiting') if self.loaded else (113, '')
        if args[0] == 'print-disabled': out = '"' + ops.LABEL + '" => ' + ('disabled' if self.disabled else 'enabled')
        if args[0] == 'disable': self.disabled = True
        if args[0] == 'enable': self.disabled = False
        if args[0] == 'bootstrap': self.loaded = self.running = True
        if args[0] == 'bootout': self.loaded = self.running = False
        return SimpleNamespace(returncode=code, stdout=out, stderr='')


class OperationFixture:
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.root = support.private_dir(self.base / 'runtime with spaces')
        self.agents = self.base / 'Agents'
        self.release = support.private_dir(self.root / 'releases/test')
        support.write_private(self.root / 'installation.json', {'release': str(self.release), 'files': {}, 'path': '/usr/bin:/bin'})
        support.private_dir(self.root / 'data')
        support.write_private(self.root / '.env', b'REA_DB_FILE=data/jobs.sqlite3\n')
        self.path = self.root / 'data/jobs.sqlite3'
        self.db = connect(self.path)
        self.store = Store(self.db)
        job(self.db)
        self.store.save_checkpoint('a', 'progress.delivery.v1', {'intent': {'hash': 'saved'}, 'receipt': {'message_id': 123}})
        self.store.save_checkpoint('a', 'publication.sharing.v1', {'receipt': 'retained'})
        self.store.artifact('a', 'image', b'pixel-data', kind='image/png')
        self.ctl = FakeLaunchctl()

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()


class OperationTests(OperationFixture, unittest.TestCase):
    def test_plist_absolute_no_secrets_or_keepalive(self):
        p = ops.plist(self.root, ops.installation(self.root))
        self.assertTrue(all(Path(s).is_absolute() for s in p['ProgramArguments'][:2]))
        self.assertTrue(p['Disabled'])
        self.assertTrue(p['RunAtLoad'])
        self.assertFalse(p['KeepAlive'])
        self.assertEqual(p['StandardErrorPath'], '/dev/null')
        self.assertNotIn('TELEGRAM_BOT_TOKEN', p['EnvironmentVariables'])
        self.assertNotIn('Documents', p['WorkingDirectory'])
        self.assertEqual(p['EnvironmentVariables']['TMPDIR'], str(self.root / 'data/tmp'))

    def test_environment_does_not_inherit_shell_secrets_or_old_tmp(self):
        with patch.dict(os.environ, {'TELEGRAM_BOT_TOKEN': 'SENSITIVE', 'PYTHONPATH': '/untrusted',
                                    'TMPDIR': '/expired-session', 'REA_PILOT_BUDGET_APPROVED': 'yes'}):
            env = ops.environment(self.root, ops.installation(self.root))
        self.assertNotIn('TELEGRAM_BOT_TOKEN', env)
        self.assertNotIn('REA_PILOT_BUDGET_APPROVED', env)
        self.assertNotIn('PYTHONPATH', env)
        self.assertEqual(env['TMPDIR'], str(self.root / 'data/tmp'))

    def test_capture_child_inherits_runtime_location_without_credentials(self):
        with patch('visuals.STATE_ROOT', self.root), patch('visuals.BROWSERS', self.root / 'data/browsers'), \
             patch.dict(os.environ, {'TELEGRAM_BOT_TOKEN': 'SENSITIVE', 'REA_RUNTIME_ROOT': str(self.root)}), \
             patch('visuals.subprocess.Popen', side_effect=OSError) as create:
            with self.assertRaises(visuals.CaptureGap): visuals.capture(fixture_html='<p>fixture</p>')
        env = create.call_args.kwargs['env']
        self.assertEqual(env['REA_RUNTIME_ROOT'], str(self.root))
        self.assertEqual(env['PLAYWRIGHT_BROWSERS_PATH'], str(self.root / 'data/browsers'))
        self.assertNotIn('TELEGRAM_BOT_TOKEN', env)

    def test_install_inactive_status_then_uninstall_preserves_all_state(self):
        before = support.sha(self.path)
        result = ops.install(self.root, self.agents, self.ctl)
        self.assertFalse(result['active'])
        self.assertTrue(self.ctl.disabled)
        self.assertNotIn('bootstrap', [c[0] for c in self.ctl.calls])
        st = ops.status(self.root, self.agents, self.ctl)
        self.assertTrue(st['installed_matches_runtime'])
        self.assertFalse(st['login_launch_verified'])
        self.assertFalse(st['active'])
        ops.deactivate(self.root, self.agents, self.ctl, uninstall=True)
        self.assertFalse((self.agents / (ops.LABEL + '.plist')).exists())
        self.assertEqual(support.sha(self.path), before)
        self.assertEqual(self.store.checkpoint('a', 'progress.delivery.v1')['receipt']['message_id'], 123)

    def test_installed_file_does_not_imply_loaded_or_active(self):
        ops.install(self.root, self.agents, self.ctl)
        self.ctl.loaded = True
        st = ops.status(self.root, self.agents, self.ctl)
        self.assertTrue(st['loaded'])
        self.assertFalse(st['active'])

    def test_unobservable_launchctl_does_not_claim_inactive(self):
        self.ctl.fail = 'print'
        st = ops.status(self.root, self.agents, self.ctl)
        self.assertFalse(st['launchctl_observed'])
        self.assertIsNone(st['active'])
        with self.assertRaises(ValueError): ops.install(self.root, self.agents, self.ctl)

    def test_disabled_override_parses_real_and_legacy_formats_without_guessing(self):
        for text, expected in [('disabled', True), ('true', True), ('enabled', False), ('false', False), ('unrecognized', None)]:
            def ctl(*args):
                if args[0] == 'print-disabled':
                    return SimpleNamespace(returncode=0, stdout='"'+ops.LABEL+'" => '+text)
                return self.ctl(*args)
            self.assertIs(ops.status(self.root, self.agents, ctl)['disabled_override'], expected)

    def test_install_refuses_running_supervisor_and_loaded_service(self):
        with support.exclusive(self.root / 'supervisor.lock'):
            with self.assertRaises(ValueError): ops.install(self.root, self.agents, self.ctl)
        self.ctl.loaded = True
        with self.assertRaises(ValueError): ops.install(self.root, self.agents, self.ctl)

    def test_activation_missing_live_never_enables(self):
        ops.install(self.root, self.agents, self.ctl)
        with self.assertRaises(ValueError): ops.activate(self.root, self.agents, self.ctl)
        self.assertTrue(self.ctl.disabled)

    def test_activation_bad_fresh_preflight_never_enables(self):
        ops.install(self.root, self.agents, self.ctl)
        with patch('ops.fresh_preflight', return_value={'ready': False}):
            with self.assertRaises(ValueError): ops.activate(self.root, self.agents, self.ctl, live=True)
        self.assertNotIn('enable', [c[0] for c in self.ctl.calls])

    def test_activation_observes_fake_state_bootstrap_failure_disables_again(self):
        ops.install(self.root, self.agents, self.ctl)
        with patch('ops.fresh_preflight', return_value={'ready': True}):
            self.ctl.fail = 'bootstrap'
            with self.assertRaises(ValueError): ops.activate(self.root, self.agents, self.ctl, live=True)
            self.assertTrue(self.ctl.disabled)
            self.ctl.fail = None
            self.assertTrue(ops.activate(self.root, self.agents, self.ctl, live=True)['active'])
        ops.deactivate(self.root, self.agents, self.ctl)
        self.assertTrue(self.ctl.disabled)
        self.assertFalse(self.ctl.loaded)

    def test_uninstall_does_not_touch_other_runtime_plist(self):
        ops.install(self.root, self.agents, self.ctl)
        with self.assertRaises(ValueError): ops.deactivate(self.base / 'another', self.agents, self.ctl, uninstall=True)
        self.assertTrue((self.agents / (ops.LABEL + '.plist')).exists())

    def test_release_corruption_is_rejected(self):
        support.write_private(self.release / 'ops.py', b'good')
        info = ops.installation(self.root)
        info['files'] = {'ops.py': support.sha(self.release / 'ops.py')}
        support.write_private(self.root / 'installation.json', info)
        (self.release / 'ops.py').write_text('bad')
        with self.assertRaises(ValueError): ops.installation(self.root)

    def test_backup_includes_committed_wal_holds_receipts_artifacts_not_cache(self):
        with patch.dict(os.environ, APPROVED):
            session = PaidSession(self.store, 'a', pilot_budget())
            # Real conservative reservation from the existing budget implementation.
            row = session.store.reserve('a', pilot_budget().approval_id, 'treg', 'backup-fixture', {'x': 1}, 1000)
        archive = self.base / 'archive'
        data = support.backup(self.root, archive)
        self.assertEqual(data['counts']['artifacts'], 1)
        self.assertEqual(data['counts']['paid_calls'], 1)
        self.assertEqual(data['counts']['checkpoints'], 2)
        self.assertFalse((archive / 'browsers').exists())
        self.assertEqual((archive / 'jobs.sqlite3').stat().st_mode & 0o777, 0o600)
        support.verify_backup(archive)
        with support.read_db(archive / 'jobs.sqlite3') as db:
            self.assertEqual(db.execute('SELECT reserve_micro FROM paid_calls').fetchone()[0], 1000)
            self.assertEqual(db.execute('SELECT value FROM checkpoints WHERE name=?', ('progress.delivery.v1',)).fetchone()[0],
                             self.db.execute('SELECT value FROM checkpoints WHERE name=?', ('progress.delivery.v1',)).fetchone()[0])

    def test_backup_refuses_active_writer_lock(self):
        with support.exclusive(self.path.with_suffix('.sqlite3.lock')):
            with self.assertRaises(ValueError): support.backup(self.root, self.base / 'archive')

    def test_corrupt_backup_rejected_before_state_changes(self):
        archive = self.base / 'archive'
        support.backup(self.root, archive)
        (archive / 'jobs.sqlite3').write_bytes(b'corrupt')
        dest = self.base / 'recovery'
        with self.assertRaises(ValueError): support.restore(dest, archive)
        self.assertFalse((dest / 'recovery-required.json').exists())

    def test_restore_preserves_receipts_and_blocks_activation_until_reconciliation(self):
        archive = self.base / 'archive'
        support.backup(self.root, archive)
        dest = self.base / 'recovery'
        result = support.restore(dest, archive)
        self.assertEqual(result['activation'], 'blocked_pending_reconciliation')
        self.assertTrue((dest / 'recovery-required.json').exists())
        with support.read_db(dest / 'data/jobs.sqlite3') as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM checkpoints').fetchone()[0], 2)
            self.assertEqual(bytes(db.execute('SELECT content FROM artifacts').fetchone()[0]), b'pixel-data')

    def test_restore_never_silently_overwrites_existing_or_current_config(self):
        archive = self.base / 'archive'
        support.backup(self.root, archive)
        self.db.close()
        support.write_private(self.root / '.env', b'REA_PILOT_APPROVAL_ID=NEWER\n')
        with self.assertRaises(ValueError): support.restore(self.root, archive)
        support.restore(self.root, archive, quarantine_existing=True)
        self.assertEqual((self.root / '.env').read_text(), 'REA_PILOT_APPROVAL_ID=NEWER\n')
        self.assertEqual(len(list(self.root.glob('quarantine-*'))), 1)

    def test_explicit_recovery_review_binds_current_snapshot_and_never_resets_budget(self):
        archive = self.base / 'archive'
        support.backup(self.root, archive)
        dest = self.base / 'recovery'
        support.restore(dest, archive)
        proof_file = dest / 'owner-review.json'
        support.recovery_review(dest, proof_file)
        with self.assertRaises(ValueError): support.recovery_review(dest, proof_file, acknowledge=True)
        proof = json.loads(proof_file.read_text())
        for name in ('post_backup_remote_outcomes_reviewed', 'budget_exposure_reconciled',
                     'publication_and_delivery_outcomes_reconciled'): proof[name] = 'yes'
        proof['proof_reference'] = 'OFFLINE FIXTURE ONLY: no remote activity'
        support.write_private(proof_file, proof)
        before = support.sha(dest / 'data/jobs.sqlite3')
        result = support.recovery_review(dest, proof_file, acknowledge=True)
        self.assertEqual(result['budget'], 'unchanged')
        self.assertFalse((dest / 'recovery-required.json').exists())
        self.assertEqual(before, support.sha(dest / 'data/jobs.sqlite3'))

    def test_recovery_review_fails_when_database_changed_after_template(self):
        archive = self.base / 'archive'
        support.backup(self.root, archive)
        dest = self.base / 'recovery'
        support.restore(dest, archive)
        proof_file = dest / 'owner-review.json'
        support.recovery_review(dest, proof_file)
        proof = json.loads(proof_file.read_text())
        for key in ('post_backup_remote_outcomes_reviewed', 'budget_exposure_reconciled',
                    'publication_and_delivery_outcomes_reconciled'): proof[key] = 'yes'
        proof['proof_reference'] = 'fixture'
        support.write_private(proof_file, proof)
        changed = connect(dest / 'data/jobs.sqlite3')
        Store(changed).save_checkpoint('a', 'new-hold', {'reserve': 1})
        changed.close()
        with self.assertRaises(ValueError): support.recovery_review(dest, proof_file, acknowledge=True)
        self.assertTrue((dest / 'recovery-required.json').exists())

    def test_symlink_backup_manifest_path_rejected(self):
        archive = self.base / 'archive'
        support.backup(self.root, archive)
        path = archive / 'jobs.sqlite3'
        path.unlink()
        path.symlink_to(self.path)
        with self.assertRaises(ValueError): support.verify_backup(archive)

    def test_health_is_local_read_only_no_recovery_or_paid_call(self):
        support.write_private(self.root / 'heartbeat.json', {'time': time.time()-60, 'state': 'backoff'})
        before = self.db.total_changes
        with patch('http_api.request', side_effect=AssertionError('network')), patch('durable.Store.recover', side_effect=AssertionError('mutated')):
            result = ops.health(self.root)
        self.assertEqual(result['heartbeat'], 'stale')
        self.assertEqual(result['jobs_by_status'], {'queued': 1})
        self.assertEqual(result['network_requests'], 0)
        self.assertEqual(self.db.total_changes, before)

    def test_preflight_recovery_and_bad_config_fail_before_network(self):
        with patch('ops.ROOT', self.root), patch('readiness.diagnose', return_value={'configuration_ready': False}), \
             patch('readiness.probe', side_effect=AssertionError('network')):
            self.assertFalse(ops.preflight(self.root, live=True)['ready'])
            support.write_private(self.root / 'recovery-required.json', {})
            self.assertEqual(ops.preflight(self.root, live=True)['reason'], 'recovery_reconciliation_required')

    def test_preflight_checks_browser_and_only_free_identity_refresh_webhook(self):
        checks = Mock(return_value={'service': 'fixture', 'state': 'live_verified'})
        with patch('ops.ROOT', self.root), patch('readiness.diagnose', return_value={'configuration_ready': True}), \
             patch('readiness.probe', checks), patch('visuals.doctor', return_value={'ready': True}), \
             patch.dict(os.environ, {'TELEGRAM_BOT_TOKEN': 'fixture'}), patch('bot.Telegram.call', return_value={'url': ''}) as call:
            self.assertFalse(ops.preflight(self.root)['ready'])
            checks.assert_not_called()
            self.assertTrue(ops.preflight(self.root, live=True)['ready'])
            self.assertEqual([c.args for c in checks.call_args_list], [('telegram',), ('google',)])
            call.assert_called_once_with('getWebhookInfo', {})
            call.return_value = {'url': 'https://fixture.invalid'}
            self.assertEqual(ops.preflight(self.root, live=True)['reason'], 'telegram_webhook_present')

    def test_redacted_logs_rotate_privately_without_tracebacks(self):
        with patch.dict(os.environ, {'TREG_TOKEN': 'SENSITIVE-CREDENTIAL'}):
            logger = support.configure_logging(self.root / 'logs', max_bytes=200, backups=2)
            for _ in range(20):
                logger.warning('SENSITIVE-CREDENTIAL https://api.telegram.org/bot123456:ABC/getMe token=also-secret\ninjected')
            logger.handlers[0].flush()
        files = list((self.root / 'logs').glob('*'))
        self.assertLessEqual(len(files), 3)
        for file in files:
            text = file.read_text()
            self.assertNotIn('SENSITIVE', text)
            self.assertNotIn('also-secret', text)
            self.assertNotIn('123456:ABC', text)
            self.assertEqual(file.stat().st_mode & 0o777, 0o600)


class StagingTests(unittest.TestCase):
    def test_stage_update_preserves_config_db_and_old_release_never_copies_venv(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = support.private_dir(base / 'source')
            root = base / 'runtime'
            for name, value in {'.env': b'TREG_TOKEN=local-only\nCODEX_BIN=codex\n', '.env.example': b'TREG_TOKEN=\n',
                                'bot.py': b'# fixture', 'ops.py': b'# fixture', 'requirements-runtime.lock': b'# fixture',
                                '.agents/skills/rea-growth-ru/SKILL.md': b'# fixture',
                                'data/browsers/chromium_headless_shell-1194/chrome-mac/headless_shell': b'fixture browser',
                                '.venv/NEVER_COPY': b'source interpreter'}.items():
                support.write_private(source / name, value)
            calls = []
            def run(args, **kwargs): calls.append(args)
            with patch('ops.run_checked', side_effect=run), patch('ops.shutil.which', return_value='/usr/bin/codex'):
                first = ops.stage(source, root, Path(sys.executable), base / 'wheels')
                db = connect(root / 'data/jobs.sqlite3')
                job(db)
                Store(db).save_checkpoint('a', 'decision', {'hold': 'preserve'})
                db.close()
                support.write_private(root / '.env', b'TREG_TOKEN=operator-updated\n')
                support.write_private(source / 'bot.py', b'# updated')
                support.write_private(source / 'data/browsers/chromium_headless_shell-9999/chrome-mac/headless_shell', b'new revision fixture')
                (root / 'data/browsers').chmod(0o755)  # real stage-8 cache mode
                second = ops.stage(source, root, Path(sys.executable), base / 'wheels')
                self.assertTrue((root / 'data/browsers/chromium_headless_shell-9999/chrome-mac/headless_shell').is_file())
                self.assertEqual((root / 'data/browsers').stat().st_mode & 0o777,0o700)
                self.assertNotEqual(first['release'], second['release'])
                self.assertEqual((root / '.env').read_text(), 'TREG_TOKEN=operator-updated\n')
                with support.read_db(root / 'data/jobs.sqlite3') as saved:
                    self.assertIn('preserve', saved.execute('SELECT value FROM checkpoints').fetchone()[0])
                self.assertTrue(Path(first['release']).exists())
                self.assertFalse(any(root.rglob('NEVER_COPY')))
                self.assertEqual(len([c for c in calls if 'venv' in c]), 2)
                installs = [c for c in calls if 'install' in c]
                self.assertTrue(all('--require-hashes' in c and '--no-index' in c for c in installs))
                with support.exclusive(root / 'supervisor.lock'):
                    with self.assertRaises(ValueError): ops.stage(source, root, Path(sys.executable), base / 'wheels')
                support.write_private(source / 'bot.py', b'# build will fail')
                def fail_install(args, **kwargs):
                    if 'install' in args: raise ValueError('subprocess_failed')
                with patch('ops.run_checked', side_effect=fail_install):
                    with self.assertRaises(ValueError): ops.stage(source, root, Path(sys.executable), base / 'wheels')
                self.assertEqual(ops.installation(root)['release'], second['release'])

    def test_initial_stage_transfers_absolute_custom_db_and_token_without_changing_source(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = support.private_dir(base / 'source')
            root = base / 'runtime'
            custom = support.private_dir(base / 'private-store')
            db = connect(custom / 'custom.db')
            job(db)
            Store(db).save_checkpoint('a', 'telegram.final.v1', {'receipt': 123})
            Store(db).artifact('a', 'raw', b'persist')
            support.write_private(custom / 'token.json', b'{"fixture":"PRIVATE_SYNTHETIC_TOKEN"}')
            for name, value in {'.env': ('REA_DB_FILE="'+str(custom / 'custom.db')+'"\nGOOGLE_TOKEN_FILE="'+str(custom / 'token.json')+'"\n').encode(),
                                '.env.example': b'', 'bot.py': b'# fixture', 'ops.py': b'# fixture',
                                'requirements-runtime.lock': b'# fixture', '.agents/skills/rea-growth-ru/SKILL.md': b'# fixture',
                                'data/browsers/chromium_headless_shell-1194/chrome-mac/headless_shell': b'fixture'}.items():
                support.write_private(source / name, value)
            before = support.sha(source / '.env')
            with patch('ops.run_checked'), patch('ops.shutil.which', return_value='/usr/bin/codex'):
                ops.stage(source, root, Path(sys.executable), base / 'wheels')
            db.close()
            self.assertEqual(support.sha(source / '.env'), before)
            self.assertEqual((root / 'data/google-token.json').read_bytes(), (custom / 'token.json').read_bytes())
            self.assertIn('data/jobs.sqlite3', (root / '.env').read_text())
            self.assertNotIn(str(custom), (root / '.env').read_text())
            copied = connect(root / 'data/jobs.sqlite3')
            self.assertEqual(Store(copied).checkpoint('a', 'telegram.final.v1')['receipt'], 123)
            self.assertEqual(Store(copied).read_artifact('a', 'raw')['content'], b'persist')
            copied.close()


class ProcessTests(OperationFixture, unittest.TestCase):
    def test_supervisor_fails_closed_without_spawning_missing_config(self):
        with patch('ops.fresh_preflight', return_value={'ready': False}), patch('ops.subprocess.Popen') as child:
            self.assertEqual(ops.supervise(self.root), 78)
            child.assert_not_called()
        self.assertEqual(json.loads((self.root / 'heartbeat.json').read_text())['state'], 'blocked')

    def test_supervisor_bounded_restarts_and_permanent_exit_no_loop(self):
        child = Mock(pid=900001)
        child.poll.return_value = child.wait.return_value = 1
        with patch('ops.fresh_preflight', return_value={'ready': True}), patch('ops.subprocess.Popen', return_value=child) as create, \
             patch('ops.process_table', return_value={}), patch('ops.wait_child', return_value=1):
            self.assertEqual(ops.supervise(self.root, max_failures=2, backoffs=(0,)), 75)
            self.assertEqual(create.call_count, 3)
            child.poll.return_value = 2
            with patch('ops.wait_child', return_value=2): self.assertEqual(ops.supervise(self.root), 2)
            self.assertEqual(create.call_count, 4)

    def test_recycled_pid_is_not_signalled(self):
        with patch('ops.process_table', return_value={12: (1, 'new identity')}), patch('ops.os.kill') as kill:
            ops.signal_tracked({12: 'old identity'}, signal.SIGTERM)
            kill.assert_not_called()

    def test_real_process_tree_cleanup_including_new_session(self):
        child = subprocess.Popen([sys.executable, '-c',
            'import subprocess,sys,time; subprocess.Popen([sys.executable,"-c","import time; time.sleep(30)"],start_new_session=True); time.sleep(30)'])
        tracked = {}
        try:
            deadline = time.monotonic()+3
            while time.monotonic()<deadline:
                tracked = ops.descendants(child.pid, ops.process_table())
                if len(tracked) >= 2: break
                time.sleep(.05)
            self.assertGreaterEqual(len(tracked), 2)
            ops.signal_tracked(tracked, signal.SIGTERM)
            child.wait(timeout=5)
        finally:
            try: ops.signal_tracked(tracked, signal.SIGKILL)
            finally:
                if child.poll() is None: child.kill(); child.wait()

    def test_polling_stop_joins_worker_and_does_not_accept_updates(self):
        stop = threading.Event()
        ended = threading.Event()
        def worker(*args):
            args[5].wait(2)
            ended.set()
        def polling(*args):
            stop.set()
            return [{'update_id': 99}]
        with patch('bot.worker', side_effect=worker), patch('bot.local_path', return_value=self.root / 'data/bot-heartbeat.json'), \
             patch('bot.handle') as handle:
            telegram = Mock()
            telegram.call.side_effect = polling
            bot.polling(telegram, 42, self.path, None, '', 0, stop=stop)
            handle.assert_not_called()
        self.assertTrue(ended.is_set())

    def test_real_sigterm_supervisor_gracefully_stops_child(self):
        python = self.release / '.venv/bin/python'
        support.private_dir(python.parent)
        python.symlink_to(sys.executable)
        support.write_private(self.release / 'bot.py', (
            'import signal,time\nfrom pathlib import Path\n'
            'def stop(*args):\n Path("child-stopped").write_text("graceful")\n raise SystemExit(0)\n'
            'signal.signal(signal.SIGTERM,stop)\nPath("child-started").write_text("ready")\n'
            'while True: time.sleep(.05)\n').encode())
        helper = subprocess.Popen([sys.executable, '-c',
            'import ops; from pathlib import Path; ops.fresh_preflight=lambda *a,**k:{"ready":True}; '
            'raise SystemExit(ops.supervise(Path(__import__("sys").argv[1]),shutdown_seconds=2))', str(self.root)], cwd=ops.SOURCE)
        try:
            deadline = time.monotonic()+5
            while time.monotonic()<deadline and not (self.root / 'child-started').exists(): time.sleep(.05)
            self.assertTrue((self.root / 'child-started').exists())
            helper.terminate()
            self.assertEqual(helper.wait(timeout=8), 0)
            self.assertEqual((self.root / 'child-stopped').read_text(), 'graceful')
            with support.exclusive(self.root / 'supervisor.lock'): pass
        finally:
            if helper.poll() is None: helper.kill(); helper.wait()


if __name__ == '__main__': unittest.main()
