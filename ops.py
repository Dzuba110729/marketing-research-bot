"""REA macOS operator. Inactive install and explicit gated activation are separate."""
import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path
import plistlib
import shutil
import signal
import subprocess
import sys
import threading
import time

from configuration import ROOT, load_env, parse_env, private_file, local_path, require_runtime
from ops_support import (private_dir, safe_path, write_private, exclusive, backup, restore,
                         sha, configure_logging, read_db, verify_database, sqlite_snapshot)
from ops_support import recovery_review

SOURCE = Path(__file__).resolve().parent
LABEL = 'ru.rea.growth-bot'
DEFAULT_RUNTIME = Path.home() / 'Library/Application Support/REA Growth'
DEFAULT_AGENTS = Path.home() / 'Library/LaunchAgents'
SAFE_PATH = '/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin'


def read_json(path):
    private_file(path)
    return json.loads(Path(path).read_text())


def installation(root):
    root = safe_path(root)
    info = read_json(root / 'installation.json')
    release = safe_path(info['release'])
    if release.parent != root / 'releases' or not release.is_dir():
        raise ValueError('invalid_release')
    for name, checksum in info['files'].items():
        path = safe_path(release / name)
        if not path.is_relative_to(release) or sha(path) != checksum:
            raise ValueError('release_integrity')
    return info


def environment(root, info):
    # launchd does not inherit an interactive shell. Never source .env or copy it
    # into the plist; the app reads private data itself with known precedence.
    env = {k: os.environ[k] for k in ('HOME', 'USER', 'LOGNAME') if k in os.environ}
    env.update({'HOME': str(Path.home()), 'PATH': info['path'], 'LANG': 'en_US.UTF-8',
                'REA_RUNTIME_ROOT': str(safe_path(root)), 'PYTHONUNBUFFERED': '1',
                'TMPDIR': str(root / 'data/tmp'), 'MPLCONFIGDIR': str(root / 'data/matplotlib')})
    return env


def command(root, info, *args):
    release = Path(info['release'])
    return [str(release / '.venv/bin/python'), str(release / 'ops.py'), '--runtime', str(root), *args]


def run_checked(args, **kwargs):
    result = subprocess.run(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=600, **kwargs)
    if result.returncode: raise ValueError('subprocess_failed')


def source_files(source):
    # Explicit code/resources only: no .env, token, DB, .venv, caches or arbitrary scripts.
    files = list(source.glob('*.py')) + list(source.glob('requirements*.lock')) + [source / '.env.example']
    files += list((source / 'diagnostics').glob('*.json')) + list((source / 'diagnostics').glob('*.csv'))
    files += [source / '.agents/skills/rea-growth-ru/SKILL.md']
    for file in files:
        safe_path(file)
        if not file.is_file(): raise ValueError('source_resource_missing')
    return sorted(files)


def stage(source, root, python, wheelhouse):
    source, root = safe_path(source), safe_path(root)
    if root == source or source.is_relative_to(root) or root.is_relative_to(source / '.venv'):
        raise ValueError('unsafe_runtime_location')
    python = Path(python).expanduser().absolute()
    if not python.is_file(): raise ValueError('python_missing')
    run_checked([str(python), '-c', 'from sys import version_info; assert version_info[:2] == (3,12)'])
    if not (source / 'requirements-runtime.lock').is_file(): raise ValueError('lock_missing')
    private_dir(root)
    with exclusive(root / 'operation.lock'), exclusive(root / 'supervisor.lock'):
        # Also hold the bot's DB lock: updates cannot swap code under a foreground bot.
        private_dir(root / 'data')
        private_dir(root / 'data/tmp')
        private_dir(root / 'data/matplotlib')
        with exclusive(root / 'data/jobs.sqlite3.lock'):
            files = source_files(source)
            checksums = {str(p.relative_to(source)): sha(p) for p in files}
            ident = hashlib.sha256(json.dumps(checksums, sort_keys=True).encode()).hexdigest()[:20]
            release = private_dir(root / 'releases') / ident
            if not (release / 'complete.json').exists():
                if release.exists():
                    # Interrupted builds are retained for diagnosis, never treated as installed.
                    release.rename(release.with_name(ident + '-incomplete-' + str(time.time_ns())))
                private_dir(release)
                for name in checksums:
                    dest = release / name
                    private_dir(dest.parent)
                    write_private(dest, (source / name).read_bytes())
                run_checked([str(python), '-m', 'venv', str(release / '.venv')])
                run_checked([str(release / '.venv/bin/python'), '-m', 'pip', 'install', '--disable-pip-version-check',
                             '--no-index', '--find-links', str(safe_path(wheelhouse)), '--require-hashes',
                             '-r', str(release / 'requirements-runtime.lock')])
                run_checked([str(release / '.venv/bin/python'), '-m', 'pip', 'check'])
                write_private(release / 'complete.json', {'built': time.time(), 'files': checksums})
            else:
                if read_json(release / 'complete.json')['files'] != checksums:
                    raise ValueError('release_manifest')
                for name, checksum in checksums.items():
                    if sha(release / name) != checksum: raise ValueError('release_integrity')
            # Initial state transfer only. Future updates NEVER overwrite operator state.
            if not (root / '.env').exists():
                source_env = source / '.env'
                private_file(source_env)
                values = parse_env(source_env.read_text())
                source_db = source / 'data/jobs.sqlite3'
                if values.get('REA_DB_FILE'):
                    source_db = Path(values['REA_DB_FILE']).expanduser()
                    if not source_db.is_absolute(): source_db = source / source_db
                source_token = Path(values.get('GOOGLE_TOKEN_FILE') or 'data/google-token.json').expanduser()
                if not source_token.is_absolute(): source_token = source / source_token
                if (root / 'data/jobs.sqlite3').exists(): raise ValueError('partial_initial_stage_requires_review')
                if source_db.exists():
                    with exclusive(source_db.with_suffix(source_db.suffix + '.lock')):
                        sqlite_snapshot(source_db, root / 'data/jobs.sqlite3')
                else:
                    from durable import connect
                    connect(root / 'data/jobs.sqlite3').close()
                if source_token.exists():
                    private_file(source_token)
                    write_private(root / 'data/google-token.json', source_token.read_bytes())
                values.update({'REA_DB_FILE': 'data/jobs.sqlite3', 'GOOGLE_TOKEN_FILE': 'data/google-token.json'})
                write_private(root / '.env', ''.join(k + '=' + json.dumps(v, ensure_ascii=False) + '\n' for k, v in values.items()).encode())
            private_file(root / '.env')
            values = parse_env((root / '.env').read_text())
            # Operational transfer/restoration currently owns exactly these state paths.
            if values.get('REA_DB_FILE', 'data/jobs.sqlite3') != 'data/jobs.sqlite3' or values.get('GOOGLE_TOKEN_FILE', 'data/google-token.json') != 'data/google-token.json':
                raise ValueError('runtime_state_paths_must_be_local_defaults')
            browsers = source / 'data/browsers'
            destination = root / 'data/browsers'
            if not browsers.is_dir(): raise ValueError('browser_cache_missing')
            # Dependency updates need their matching browser revision even when
            # a previous release already populated the runtime cache.
            if not destination.exists() or any(not (destination / p.name).exists() for p in browsers.iterdir() if p.name != '.links'):
                # Playwright's browser tree contains framework symlinks. Copy their
                # resolved bytes only when every target stays inside the browser cache.
                for p in browsers.rglob('*'):
                    if p.is_symlink() and not p.resolve().is_relative_to(browsers.resolve()):
                        raise ValueError('browser_external_symlink')
                if destination.exists():
                    safe_path(destination)
                    mode = destination.stat()
                    # Earlier releases copied the public binary cache as 755.
                    # Tighten that owner-owned, non-writable-by-others cache on
                    # update; never accept an attacker-writable/external cache.
                    if not destination.is_dir() or mode.st_uid != os.getuid() or mode.st_mode & 0o022:
                        raise ValueError('unsafe_browser_cache')
                    destination.chmod(0o700)
                private_dir(destination)
                for p in browsers.iterdir():
                    if p.name == '.links' or (destination / p.name).exists(): continue
                    if p.is_dir(): shutil.copytree(p, destination / p.name, symlinks=False)
                    else: shutil.copyfile(p, destination / p.name)
            codex = shutil.which(values.get('CODEX_BIN') or 'codex')
            if not codex or not Path(codex).is_absolute(): raise ValueError('absolute_codex_missing')
            info = {'schema': 'rea.installation.v1', 'release': str(release), 'files': checksums,
                    'base_python': str(python), 'path': str(Path(codex).parent) + ':' + SAFE_PATH,
                    'staged': time.time(), 'source': str(source)}
            # Exercise imports, private state/DB/browser lookup and dependencies in
            # the new interpreter, sanitized environment and new absolute paths.
            run_checked([str(release / '.venv/bin/python'), '-c',
                         'import sys; sys.path.insert(0,sys.argv[1]); import bot,ops,google_auth_oauthlib; '
                         'from pathlib import Path; assert Path(bot.__file__).parent == Path(sys.argv[1]); '
                         'from configuration import ROOT,load_env; load_env(); '
                         'from readiness import rich_status; assert rich_status()["state"] == "installed_unverified"; '
                         'from ops_support import verify_database; verify_database(ROOT / "data/jobs.sqlite3")', str(release)],
                        cwd=root, env=environment(root, info))
            run_checked([str(release / '.venv/bin/python'), str(release / 'visuals.py')],
                        cwd=root, env=environment(root, info))
            old = root / 'installation.json'
            if old.exists(): write_private(root / 'previous-installation.json', old.read_bytes())
            write_private(old, info)
    return {'staged': True, 'runtime': str(root), 'release': str(release), 'activated': False}


class Launchctl:
    """Tests inject a fake; production always uses the absolute Apple binary."""
    def __call__(self, *args):
        return subprocess.run(['/bin/launchctl', *args], capture_output=True, text=True,
                              timeout=270 if args and args[0] == 'bootout' else 30)


def target(): return 'gui/' + str(os.getuid()) + '/' + LABEL


def service_loaded(ctl):
    result = ctl('print', target())
    if result.returncode == 0: return True, result.stdout
    if result.returncode == 113: return False, ''  # ESRCH, observed absent service/domain
    raise ValueError('launchctl_service_state_unobservable')


def plist(root, info):
    return {'Label': LABEL, 'ProgramArguments': command(root, info, '_supervise'),
            'WorkingDirectory': str(root), 'RunAtLoad': True, 'Disabled': True,
            'KeepAlive': False, 'ThrottleInterval': 60, 'ExitTimeOut': 260,
            'ProcessType': 'Background', 'Umask': 0o077,
            'EnvironmentVariables': environment(root, info),
            'StandardOutPath': '/dev/null', 'StandardErrorPath': '/dev/null'}


def status(root, agents=DEFAULT_AGENTS, ctl=None):
    root = safe_path(root)
    ctl = ctl or Launchctl()
    installed = safe_path(agents) / (LABEL + '.plist')
    staged, matched = False, False
    try:
        info = installation(root)
        staged = True
        if installed.exists():
            private_file(installed)
            p = plistlib.loads(installed.read_bytes())
            expected = plist(root, info)
            matched = all(p.get(k) == expected[k] for k in ('Label', 'ProgramArguments', 'WorkingDirectory',
                          'RunAtLoad', 'Disabled', 'KeepAlive', 'ExitTimeOut', 'Umask',
                          'EnvironmentVariables', 'StandardOutPath', 'StandardErrorPath'))
    except (ValueError, OSError, KeyError): pass
    try:
        loaded, output = service_loaded(ctl)
        running = loaded and 'state = running' in output
        observed = True
        disabled_result = ctl('print-disabled', 'gui/' + str(os.getuid()))
        disabled = None
        if disabled_result.returncode == 0:
            import re
            m = re.search(r'"' + re.escape(LABEL) + r'"\s*=>\s*(true|false|disabled|enabled)\b', disabled_result.stdout)
            disabled = m.group(1) in ('true', 'disabled') if m else None
    except (OSError, ValueError, subprocess.SubprocessError):
        loaded = running = None
        observed = False
        disabled = None
    return {'staged': staged, 'installed': installed.exists(), 'installed_matches_runtime': matched,
            'launchctl_observed': observed, 'loaded': loaded, 'active': running, 'disabled_override': disabled,
            'login_launch_verified': False, 'health': health(root)}


def install(root, agents=DEFAULT_AGENTS, ctl=None):
    root = safe_path(root)
    info = installation(root)
    ctl = ctl or Launchctl()
    with exclusive(root / 'operation.lock'), exclusive(root / 'supervisor.lock'):
        if service_loaded(ctl)[0]: raise ValueError('deactivate_before_install')
        agents = safe_path(agents)
        agents.mkdir(parents=True, mode=0o700, exist_ok=True)
        # LaunchAgents can already be 755; protect the file, don't change shared dir mode.
        path = agents / (LABEL + '.plist')
        if path.exists():
            private_file(path)
            old = plistlib.loads(path.read_bytes())
            if old.get('WorkingDirectory') != str(root): raise ValueError('another_runtime_installed')
        data = plistlib.dumps(plist(root, info))
        fd, name = __import__('tempfile').mkstemp(dir=agents, prefix='.rea-plist-')
        try:
            with os.fdopen(fd, 'wb') as stream: stream.write(data)
            os.replace(name, path)
        finally:
            if os.path.exists(name): os.unlink(name)
        # Persistently disabled even if an earlier install had an enable override.
        if ctl('disable', target()).returncode != 0: raise ValueError('launchctl_disable_failed_plist_is_still_disabled')
    return {'installed': True, 'staged': True, 'active': False, 'login_launch_verified': False}


def preflight(root, live=False):
    if safe_path(root) != ROOT: raise ValueError('run_preflight_in_staged_environment')
    if (root / 'recovery-required.json').exists():
        return {'ready': False, 'reason': 'recovery_reconciliation_required', 'network_requests': 0}
    if (root / 'budget-change-required.json').exists():
        return {'ready': False, 'reason': 'budget_change_incomplete', 'network_requests': 0}
    try:
        private_dir(root / 'data')
        private_file(root / '.env')
        values = parse_env((root / '.env').read_text())
        if values.get('REA_DB_FILE', 'data/jobs.sqlite3') != 'data/jobs.sqlite3' or values.get('GOOGLE_TOKEN_FILE', 'data/google-token.json') != 'data/google-token.json':
            raise ValueError('runtime_state_paths_must_be_local_defaults')
        verify_database(root / 'data/jobs.sqlite3')
    except Exception:
        return {'ready': False, 'reason': 'private_runtime_state_invalid', 'network_requests': 0}
    from readiness import diagnose, probe
    result = diagnose()
    if not result['configuration_ready']:
        return {'ready': False, 'reason': 'configuration_not_ready', 'diagnostic': result, 'network_requests': 0}
    from budget_ops import config_matches_ledger
    if not config_matches_ledger(root):
        return {'ready': False, 'reason': 'budget_ledger_review_required', 'network_requests': 0}
    from visuals import doctor
    if not doctor()['ready']: return {'ready': False, 'reason': 'browser_engine_failed', 'network_requests': 0}
    if not live: return {'ready': False, 'reason': 'fresh_live_preconditions_required', 'network_requests': 0}
    try:
        probes = [probe('telegram'), probe('google')]
        # getWebhookInfo neither polls updates nor sends messages. An active webhook
        # is incompatible with getUpdates; don't delete it automatically.
        from bot import Telegram
        webhook = Telegram(os.environ['TELEGRAM_BOT_TOKEN']).call('getWebhookInfo', {})
        if not isinstance(webhook, dict) or not isinstance(webhook.get('url'), str):
            return {'ready': False, 'reason': 'telegram_webhook_check_invalid'}
        if webhook['url']: return {'ready': False, 'reason': 'telegram_webhook_present'}
    except Exception as exc:
        from http_api import APIError
        transient = isinstance(exc, APIError) and (exc.code == 429 or
            (exc.code is not None and exc.code >= 500) or
            (exc.code is None and exc.reason in (None, 'network')))
        return {'ready': False, 'reason': 'temporary_network' if transient else 'live_preconditions_failed',
                'retryable': transient,
                'retry_after': min(3600, max(0, exc.retry_after or 0)) if transient else 0}
    return {'ready': True, 'preconditions': probes, 'webhook': 'absent',
            'not_verified': ['owner_delivery', 'paid_provider_credentials_quota', 'model_inference_quota',
                             'google_write_conversion_sharing', 'login_TCC', 'competitor_pilot']}


def activate(root, agents=DEFAULT_AGENTS, ctl=None, live=False):
    root = safe_path(root)
    ctl = ctl or Launchctl()
    info = installation(root)
    if not live: raise ValueError('activate_requires_explicit_live_preconditions')
    with exclusive(root / 'operation.lock'):
        current = status(root, agents, ctl)
        if not current['launchctl_observed']: raise ValueError('launchctl_service_state_unobservable')
        if not current['installed_matches_runtime']: raise ValueError('install_current_release_first')
        if current['loaded']: raise ValueError('deactivate_before_activate')
        # Re-run all gates in the exact staged interpreter/environment.
        if not fresh_preflight(root, info).get('ready'): raise ValueError('activation_preconditions_not_ready')
        if ctl('enable', target()).returncode: raise ValueError('launchctl_enable_failed')
        if ctl('bootstrap', 'gui/' + str(os.getuid()), str(Path(agents) / (LABEL + '.plist'))).returncode:
            ctl('disable', target())
            raise ValueError('bootstrap_failed_disabled_again')
    # Observe actual state; a successful bootstrap isn't an active/healthy bot claim.
    return status(root, agents, ctl)


def deactivate(root, agents=DEFAULT_AGENTS, ctl=None, uninstall=False):
    root = safe_path(root)
    ctl = ctl or Launchctl()
    path = safe_path(agents) / (LABEL + '.plist')
    if path.exists():
        private_file(path)
        if plistlib.loads(path.read_bytes()).get('WorkingDirectory') != str(root):
            raise ValueError('another_runtime_installed')
    with exclusive(root / 'operation.lock'):
        if ctl('disable', target()).returncode: raise ValueError('launchctl_disable_failed')
        loaded, _ = service_loaded(ctl)
        if loaded and ctl('bootout', target()).returncode: raise ValueError('bootout_failed')
        deadline = time.monotonic() + 250
        while True:
            try:
                with exclusive(root / 'supervisor.lock'), exclusive(root / 'data/jobs.sqlite3.lock'): pass
                break
            except ValueError:
                if time.monotonic() >= deadline: raise ValueError('shutdown_still_in_progress')
                time.sleep(.2)
        if service_loaded(ctl)[0]: raise ValueError('service_still_loaded')
        if uninstall and path.exists(): path.unlink()
    return {'installed': path.exists(), 'active': False, 'data': 'preserved', 'runtime': 'preserved'}


def health(root):
    """Read-only local diagnostics. Liveness != remote service or useful progress."""
    result = {'network_requests': 0, 'model_calls': 0, 'telegram_updates': 0,
              'heartbeat': 'absent', 'database': 'absent', 'remote_health': 'not_probed'}
    try:
        hb = read_json(root / 'heartbeat.json')
        result['heartbeat'] = 'recent' if 0 <= time.time() - hb['time'] <= 30 else 'stale'
        result['process_state'] = hb['state']
        result['heartbeat_note'] = 'supervisor liveness only; no claim of research progress'
    except (OSError, ValueError, KeyError, TypeError): pass
    try:
        hb = read_json(root / 'data/bot-heartbeat.json')
        result['bot_heartbeat'] = 'recent' if 0 <= time.time() - hb['time'] <= 30 else 'stale'
        result['worker_alive_at_heartbeat'] = hb['worker_alive']
        result['last_poll_success'] = hb['last_poll_success']
    except (OSError, ValueError, KeyError, TypeError): result['bot_heartbeat'] = 'absent'
    try:
        with contextlib.closing(read_db(root / 'data/jobs.sqlite3')) as db:
            db.execute('BEGIN')
            result['jobs_by_status'] = dict(db.execute('SELECT status,COUNT(*) FROM jobs GROUP BY status'))
            result['unsettled_calls'] = db.execute("SELECT COUNT(*) FROM paid_calls WHERE state IN ('unknown','inflight')").fetchone()[0]
            result['database'] = 'readable'
    except Exception: result['database'] = 'absent_or_unreadable'
    result['recovery_blocked'] = (root / 'recovery-required.json').exists()
    return result


def process_table():
    # Identity includes lstart, so a recycled PID is never signalled on cleanup.
    result = subprocess.run(['/bin/ps', '-axo', 'pid=,ppid=,lstart='], capture_output=True, text=True, timeout=5)
    if result.returncode: raise ValueError('process_inventory_failed')
    rows = {}
    for line in result.stdout.splitlines():
        parts = line.split(maxsplit=2)
        if len(parts) == 3: rows[int(parts[0])] = (int(parts[1]), parts[2])
    return rows


def descendants(pid, table):
    found = {pid}
    while True:
        more = {p for p, (parent, _) in table.items() if parent in found}
        if more <= found: return {p: table[p][1] for p in found if p in table}
        found |= more


def signal_tracked(tracked, sig):
    current = process_table()
    for pid, started in tracked.items():
        if pid in current and current[pid][1] == started:
            with contextlib.suppress(ProcessLookupError): os.kill(pid, sig)


def wait_child(child, stop, heartbeat, tracked):
    while child.poll() is None and not stop.is_set():
        tracked.update(descendants(child.pid, process_table()))
        heartbeat('running', child.pid)
        stop.wait(5)
    return child.poll()


def fresh_preflight(root, info, stop=None):
    # Each restart reads the CURRENT private .env; supervisor never retains secrets
    # from an earlier diagnose/load_env call or an interactive shell environment.
    child = None
    try:
        child = subprocess.Popen(command(root, info, '_preflight', '--live'), cwd=root, env=environment(root, info),
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, start_new_session=True)
        deadline = time.monotonic() + 150
        while True:
            if stop is not None and stop.is_set(): return {'ready': False, 'reason': 'shutdown'}
            if time.monotonic() >= deadline: return {'ready': False, 'reason': 'preflight_timeout'}
            try:
                output, _ = child.communicate(timeout=.25)
                break
            except subprocess.TimeoutExpired: pass
        result = json.loads(output)
        if child.returncode == 0 and result.get('ready') is True: return result
        # Exit 2 is the documented not-ready result, not a broken invocation.
        if child.returncode == 2 and result.get('ready') is False: return result
        return {'ready': False, 'reason': 'preflight_failed'}
    except (OSError, ValueError, subprocess.SubprocessError):
        return {'ready': False, 'reason': 'preflight_failed'}
    finally:
        if child is not None and child.poll() is None:
            tracked = descendants(child.pid, process_table())
            signal_tracked(tracked, signal.SIGKILL)
            child.kill()
            child.wait(timeout=5)


def supervise(root, max_failures=5, backoffs=(5, 15, 60, 180, 300), shutdown_seconds=235,
              network_backoffs=(5, 15, 60, 180, 300)):
    root = safe_path(root)
    info = installation(root)
    logger = configure_logging(root / 'data/logs')
    stop = threading.Event()
    heartbeat_stop = threading.Event()
    heartbeat_lock = threading.Lock()
    current = {'state': 'starting', 'child': None}
    monitor = None
    previous = {s: signal.signal(s, lambda *_: stop.set()) for s in (signal.SIGTERM, signal.SIGINT)}
    def beat(state, child=None, **details):
        with heartbeat_lock:
            current.clear()
            current.update(state=state, child=child, **details)
            write_private(root / 'heartbeat.json', {'time': time.time(), 'supervisor': os.getpid(), **current})
    def pulse():
        while not heartbeat_stop.wait(5):
            with heartbeat_lock:
                write_private(root / 'heartbeat.json', {'time': time.time(), 'supervisor': os.getpid(), **current})
    try:
        with exclusive(root / 'supervisor.lock'):
            monitor = threading.Thread(target=pulse, daemon=True)
            monitor.start()
            for attempt in range(max_failures + 1):
                if stop.is_set(): break
                network_attempt = 0
                while not stop.is_set():
                    beat('checking')
                    checked = fresh_preflight(root, info, stop=stop)
                    if checked['ready']: break
                    if stop.is_set(): break
                    # Only an explicit temporary read-only network failure waits.
                    # Missing setup/auth/recovery/engine failures block immediately.
                    if checked.get('reason') != 'temporary_network' or checked.get('retryable') is not True:
                        logger.warning('preconditions_failed')
                        beat('blocked')
                        return 78
                    delay = max(network_backoffs[min(network_attempt, len(network_backoffs)-1)],
                                min(3600, max(0, checked.get('retry_after', 0))))
                    network_attempt += 1
                    beat('waiting_network', retry_at=time.time()+delay, network_attempt=network_attempt)
                    stop.wait(delay)  # pulse thread keeps heartbeat alive; SIGTERM interrupts
                if stop.is_set(): break
                child = subprocess.Popen([str(Path(info['release']) / '.venv/bin/python'),
                                          str(Path(info['release']) / 'bot.py'), 'run'],
                                         cwd=root, env=environment(root, info), start_new_session=True,
                                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                tracked = descendants(child.pid, process_table())
                logger.info('child_started')
                try:
                    code = wait_child(child, stop, beat, tracked)
                    if stop.is_set() and child.poll() is None:
                        beat('stopping', child.pid)
                        child.terminate()  # let current bounded phase checkpoint first
                        deadline = time.monotonic() + shutdown_seconds
                        while child.poll() is None and time.monotonic() < deadline:
                            tracked.update(descendants(child.pid, process_table()))
                            beat('stopping', child.pid)
                            time.sleep(.2)
                finally:
                    # Covers independent sessions used by screenshot/model children.
                    signal_tracked(tracked, signal.SIGTERM)
                    try: child.wait(timeout=3)
                    except subprocess.TimeoutExpired: pass
                    signal_tracked(tracked, signal.SIGKILL)
                    child.wait(timeout=5)
                if stop.is_set(): break
                if code in (0, 2, 78):
                    beat('stopped' if code == 0 else 'blocked')
                    return code
                if attempt >= max_failures:
                    logger.error('restart_limit_reached')
                    beat('restart_exhausted')
                    return 75
                delay = backoffs[min(attempt, len(backoffs)-1)]
                logger.warning('child_failed_backoff_%s', delay)
                end = time.monotonic() + delay
                while not stop.is_set() and time.monotonic() < end:
                    beat('backoff')
                    stop.wait(min(5, max(0, end - time.monotonic())))
            beat('stopped')
            return 0
    finally:
        heartbeat_stop.set()
        if monitor is not None: monitor.join(timeout=6)
        for sig, handler in previous.items(): signal.signal(sig, handler)


def main(argv=None):
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime', type=Path, default=DEFAULT_RUNTIME)
    parser.add_argument('--agents', type=Path, default=DEFAULT_AGENTS)
    parser.add_argument('command', choices=('stage', 'install', 'activate', 'deactivate', 'restart', 'uninstall',
                        'status', 'health', 'dry-run', 'check', 'backup', 'restore', 'auth-google',
                        'recovery-review', 'reconcile-recovery', 'budget-template', 'budget-preview', 'budget-apply', '_supervise', '_preflight'))
    parser.add_argument('--source', type=Path, default=SOURCE)
    parser.add_argument('--python', type=Path, default=Path('/opt/homebrew/bin/python3.12'))
    parser.add_argument('--wheelhouse', type=Path, default=SOURCE / 'data/wheelhouse')
    parser.add_argument('--archive', type=Path)
    parser.add_argument('--client-file', type=Path)
    parser.add_argument('--proof-file', type=Path)
    parser.add_argument('--proposal-file', type=Path)
    parser.add_argument('--live', action='store_true')
    parser.add_argument('--quarantine-existing', action='store_true')
    args = parser.parse_args(argv)
    root = safe_path(args.runtime)
    try:
        require_runtime()
        if args.command == 'stage': result = stage(args.source, root, args.python, args.wheelhouse)
        elif args.command == 'install': result = install(root, args.agents)
        elif args.command in ('activate', 'restart'):
            if args.command == 'restart':
                if not args.live: raise ValueError('restart_requires_live')
                deactivate(root, args.agents)
            result = activate(root, args.agents, live=args.live)
        elif args.command in ('deactivate', 'uninstall'):
            result = deactivate(root, args.agents, uninstall=args.command == 'uninstall')
        elif args.command == 'status': result = status(root, args.agents)
        elif args.command == 'health': result = health(root)
        elif args.command == 'auth-google':
            if not args.client_file: raise ValueError('client_file_required')
            client = safe_path(args.client_file)
            private_file(client)
            info = installation(root)
            release = Path(info['release'])
            return subprocess.run([str(release / '.venv/bin/python'), str(release / 'bot.py'),
                                   'auth-google', '--client-file', str(client)], cwd=root,
                                  env=environment(root, info)).returncode
        elif args.command == 'dry-run':
            result = {'mutation': False, 'runtime': str(root), 'plist': str(args.agents / (LABEL + '.plist')),
                      'paths_absolute': root.is_absolute(), 'source_in_documents_TCC': str(args.source).startswith(str(Path.home() / 'Documents')),
                      'launch': 'explicit activate --live only; install is disabled', 'keepalive': False,
                      'data_policy': 'initial import; subsequent stages preserve private state',
                      'checklist': ['stage', 'check', 'install', 'owner setup', 'check --live', 'activate --live', 'status', 'login verification']}
        elif args.command in ('check', '_preflight'):
            if args.command == 'check':
                info = installation(root)
                result = subprocess.run(command(root, info, '_preflight', *(['--live'] if args.live else [])),
                                        cwd=root, env=environment(root, info), timeout=150, capture_output=True, text=True)
                print(result.stdout, end='')
                return result.returncode
            result = preflight(root, args.live)
        elif args.command == '_supervise': return supervise(root)
        elif args.command == 'budget-template':
            from budget_ops import proposal_template
            if not args.proposal_file: raise ValueError('proposal_file_required')
            result = proposal_template(root,args.proposal_file)
        elif args.command in ('budget-preview', 'budget-apply'):
            from budget_ops import amendment
            if not args.proof_file: raise ValueError('proof_file_required')
            if args.command == 'budget-preview' and not args.proposal_file: raise ValueError('proposal_file_required')
            result = amendment(root, args.proof_file, args.proposal_file, apply=args.command == 'budget-apply')
        elif args.command in ('recovery-review', 'reconcile-recovery'):
            if not args.proof_file: raise ValueError('proof_file_required')
            result = recovery_review(root, args.proof_file, acknowledge=args.command == 'reconcile-recovery')
        elif args.command in ('backup', 'restore'):
            if not args.archive: raise ValueError('archive_required')
            with exclusive(root / 'operation.lock'), exclusive(root / 'supervisor.lock'):
                result = backup(root, args.archive) if args.command == 'backup' else restore(root, args.archive, args.quarantine_existing)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 2 if result.get('ready') is False else 0
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        # Fixed local enums only; never upstream bodies, auth/config values or stderr.
        enums = str(exc) if type(exc) is ValueError and str(exc).isascii() and str(exc).replace('_', '').isalnum() else type(exc).__name__
        print(json.dumps({'state': 'failed', 'reason': enums, 'active_claimed': False}))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
