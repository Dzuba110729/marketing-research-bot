"""Offline by default. Network probes are explicit and never collect paid research."""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from zoneinfo import ZoneInfo

from configuration import (ROOT, google_token_status, load_env, local_path,
                           pilot_budget, private_file, require_runtime, model_call_policy)
from http_api import APIError, request

ENDPOINTS = (
    'treg.web.search', 'treg.web.extract',
    'dataforseo.google.domain.ranked_keywords',
    'dataforseo.x.dataforseo-labs-google-historical-rank-overview-live',
    'dataforseo.web.backlinks.list',
)
# These capabilities match the invocation in report.analyze. No inference/model request.
FLAGS = ('--ignore-user-config', '--ignore-rules', '--ephemeral', '--skip-git-repo-check',
         '--sandbox', '--output-schema', '--output-last-message')
FEATURES = ('shell_tool', 'unified_exec', 'apps', 'plugins', 'hooks', 'browser_use',
            'computer_use', 'artifact', 'skip_host_skill_discovery', 'browser_use_external',
            'skill_mcp_dependency_install')


def codex_status():
    path = shutil.which(os.getenv('CODEX_BIN') or 'codex')
    if not path:
        return {'state': 'missing', 'hint': 'Установите Codex CLI или задайте CODEX_BIN.'}
    def run(*args):
        return subprocess.run([path, *args], capture_output=True, text=True, timeout=10, check=False)
    try:
        version, help_result, features, auth = (run('--version'), run('exec', '--help'),
                                              run('features', 'list'), run('login', 'status'))
        from report import codex_command
        with tempfile.TemporaryDirectory(prefix='rea-cli-check-') as folder:
            compatibility = subprocess.run(
                [*codex_command(path, folder, Path(folder) / 'schema.json', Path(folder) / 'result.json'), '--help'],
                capture_output=True, text=True, timeout=10, check=False)
        missing = [flag for flag in FLAGS if flag not in help_result.stdout]
        feature_names = {line.split()[0] for line in features.stdout.splitlines() if line.split()}
        missing.extend(name for name in FEATURES if name not in feature_names)
        auth_text = (auth.stdout + auth.stderr).lower()
        auth_kind = ('chatgpt' if 'logged in using chatgpt' in auth_text else
                     'api_key' if auth.returncode == 0 and 'api key' in auth_text else 'unknown')
        safe_version = re.search(r'codex-cli [A-Za-z0-9.+_-]+', version.stdout)
        compatible = not missing and all(r.returncode == 0 for r in (version, help_result, features, compatibility))
        subscription_auth = os.getenv('REA_CODEX_BILLING_MODE') != 'chatgpt_subscription' or auth_kind == 'chatgpt'
        return {'state': ('compatible_locally' if compatible and subscription_auth else
                          'subscription_login_required' if compatible else 'incompatible'),
                'version': safe_version.group() if safe_version else 'unknown',
                'missing_capabilities': missing, 'login': auth_kind,
                'model_call': 'not_performed',
                'hint': 'Локальный login status не проверяет модель, квоту или тарификацию.'}
    except (OSError, subprocess.SubprocessError):
        return {'state': 'diagnostic_failed', 'hint': 'CLI отсутствует, несовместим или превысил timeout.'}


def rich_status():
    from importlib.metadata import version, PackageNotFoundError
    expected = {'python-docx': '1.2.0', 'matplotlib': '3.10.7', 'Pillow': '12.0.0', 'playwright': '1.65.2'}
    installed = {}
    for package in expected:
        try: installed[package] = version(package)
        except PackageNotFoundError: installed[package] = None
    # Read the installed package's pinned revision, never accept an obsolete
    # cache directory just because another release once installed Chromium.
    browser_installed = False
    try:
        import importlib.util
        package = Path(next(iter(importlib.util.find_spec('playwright').submodule_search_locations)))
        manifest = json.loads((package / 'driver/package/browsers.json').read_text())
        row = next(r for r in manifest['browsers'] if r['name'] == 'chromium')
        browser = ROOT / ('data/browsers/chromium-' + str(row['revision']))
        browser_installed = any(p.is_file() for name in ('Google Chrome for Testing', 'Chromium', 'chrome', 'chrome.exe') for p in browser.rglob(name))
    except (OSError, ValueError, TypeError, AttributeError, StopIteration, KeyError): pass
    ready = installed == expected and browser_installed
    return {'state': 'installed_unverified' if ready else 'needs_setup', 'packages': installed,
            'browser_installed': browser_installed, 'engine_verification': 'run .venv/bin/python visuals.py',
            'install': '.venv/bin/python -m pip install -r requirements-rich.lock; PLAYWRIGHT_BROWSERS_PATH=data/browsers .venv/bin/python -m playwright install chromium --no-shell --no-remove'}


def diagnose():
    checks = []
    def add(name, state, **detail):
        checks.append({'name': name, 'state': state, **detail})
    try:
        load_env()
        add('local_config', 'ok', precedence='process_environment_over_dotenv')
    except (ValueError, OSError, UnicodeError):
        add('local_config', 'invalid', hint='Проверьте формат .env, владельца и права 600; значения скрыты.')
    try:
        require_runtime()
        # Verify actual timezone data rather than assuming tzdata is installed.
        datetime.now(ZoneInfo('Europe/Moscow'))
        add('python', 'ok', version='.'.join(map(str, sys.version_info[:3])), supported='3.11–3.14')
    except (ValueError, KeyError):
        add('python', 'unsupported', version='.'.join(map(str, sys.version_info[:3])), hint='Используйте Python 3.12 и setup_env.py.')
    add('codex', **codex_status())
    add('rich_report', **rich_status())
    telegram = bool(re.fullmatch(r'[0-9]+:[A-Za-z0-9_-]+', os.getenv('TELEGRAM_BOT_TOKEN', '')))
    owner = bool(re.fullmatch(r'[1-9][0-9]*', os.getenv('TELEGRAM_OWNER_ID', '')))
    add('telegram', 'configured_unverified' if telegram and owner else 'missing_or_invalid',
        token_format_ok=telegram, owner_id_ok=owner, live='not_performed')
    add('treg', 'configured_unverified' if os.getenv('TREG_TOKEN') else 'missing', live='not_performed',
        catalog='python readiness.py catalog --live (public metadata, no /call requests)')
    yandex = (bool(os.getenv('YANDEX_API_KEY')), bool(os.getenv('YANDEX_FOLDER_ID')))
    add('yandex', 'configured_unverified' if all(yandex) else 'partial' if any(yandex) else 'optional_missing',
        live='not_performed', hint='Платная выдача не является бесплатной проверкой credentials.')
    try:
        from wordstat import enabled, region_ids
        add('wordstat', 'configured_unverified' if enabled() and all(yandex) else 'disabled_or_missing',
            enabled=enabled(), region_ids=region_ids(), live='not_performed',
            probe='python wordstat.py check (free region-tree request)',
            hint='Wordstat uses Search API permissions; a chat MCP connection is not bot authorization.')
    except ValueError as exc:
        add('wordstat', 'invalid', hint=str(exc))
    try:
        google = google_token_status(local_path(os.getenv('GOOGLE_TOKEN_FILE', 'data/google-token.json')))
        add('google', 'configured_unverified', **google, live='not_performed')
    except (ValueError, OSError, UnicodeError):
        add('google', 'missing_or_invalid', hint='Desktop OAuth, Docs+Drive APIs, private refresh token, drive.file.')
    try:
        budget = pilot_budget()
        add('pilot_budget', 'approved_configuration', total_micro=budget.total_micro,
            treg_micro=budget.treg_micro, codex_reserve_micro=budget.codex_micro, yandex_reserve_micro=budget.yandex_micro,
            hard_total_enforcement='durable_exposure_not_external_invoice_cap', hint='Резервы Codex/Яндекса не серверные лимиты расходов.')
    except ValueError as exc:
        add('pilot_budget', 'blocked', hint=str(exc))  # fixed errors never include values
    try:
        policy = model_call_policy()
        add('codex_call_policy', 'configured_unverified', reserve_micro=policy.reserve_micro,
            max_calls=policy.max_calls, input_bytes=policy.input_bytes, output_bytes=policy.output_bytes,
            timeout_seconds=policy.timeout_seconds, actual=policy.actual,
            hint='Каждый неизвестный actual удерживает резерв; политика не является тарифом или provider hard cap.')
    except ValueError as exc:
        add('codex_call_policy', 'blocked', hint=str(exc))
    for name, value in (('database', os.getenv('REA_DB_FILE', 'data/jobs.sqlite3')),
                        ('google_storage', os.getenv('GOOGLE_TOKEN_FILE', 'data/google-token.json'))):
        parent = local_path(value).parent
        # No mkdir, DB open or write as a side effect of doctor.
        private = parent.is_dir() and not parent.is_symlink() and not (parent.stat().st_mode & 0o077)
        add(name, 'private_directory' if private else 'needs_setup', hint='setup_env.py создаёт data с правами 700.')
    required = {'rich_report': {'installed_unverified'}, 'local_config': {'ok'}, 'python': {'ok'}, 'codex': {'compatible_locally'},
                'telegram': {'configured_unverified'}, 'treg': {'configured_unverified'},
                'google': {'configured_unverified'}, 'pilot_budget': {'approved_configuration'},
                'database': {'private_directory'}, 'google_storage': {'private_directory'},
                'codex_call_policy': {'configured_unverified'}}
    configured = all(check['state'] in required[check['name']] for check in checks if check['name'] in required)
    if next(c for c in checks if c['name'] == 'codex').get('login') == 'unknown':
        configured = False
    return {'mode': 'offline', 'network_requests': 0, 'configuration_ready': configured,
            'live_verified': False, 'production_ready': False, 'checks': checks}


def probe(service):
    """Explicit read-only network checks, never getUpdates/consume messages or /call."""
    load_env()
    if service == 'telegram':
        token = os.getenv('TELEGRAM_BOT_TOKEN', '')
        if not re.fullmatch(r'[0-9]+:[A-Za-z0-9_-]+', token):
            raise ValueError('Задайте TELEGRAM_BOT_TOKEN локально.')
        result, _ = request('Telegram', f'https://api.telegram.org/bot{token}/getMe')
        if not result.get('ok') or not (result.get('result') or {}).get('is_bot'):
            raise ValueError('Telegram не подтвердил бота.')
        return {'service': service, 'state': 'live_verified', 'checked': 'bot_identity_only',
                'owner_delivery': 'not_verified'}
    if service == 'google':
        from report import GoogleDocs
        path = local_path(os.getenv('GOOGLE_TOKEN_FILE', 'data/google-token.json'))
        google_token_status(path)
        headers = GoogleDocs(path).headers()
        # Request only quota kind, never email/name/account data.
        request('Google Drive', 'https://www.googleapis.com/drive/v3/about?fields=kind', headers=headers)
        return {'service': service, 'state': 'live_verified', 'checked': 'refresh_and_drive_read',
                'docs_write_images_and_sharing': 'not_verified_use_google_probe'}
    raise ValueError('Неизвестный probe.')


def catalog_snapshot():
    rows = []
    for endpoint in ENDPOINTS:
        try:
            body, _ = request('Public catalog', f'https://treg.to/catalog/endpoints/{endpoint}')
            rows.append({'endpoint': endpoint, 'state': 'live_metadata_received', 'metadata': body})
        except APIError as exc:
            rows.append({'endpoint': endpoint, 'state': 'unavailable', 'http_status': exc.code})
    return {'observed': datetime.now(ZoneInfo('Europe/Moscow')).isoformat(),
            'kind': 'public_catalog_not_provider_call', 'rows': rows}


def estimate():
    """Structural baseline estimate, deliberately not a price quote or approval."""
    return {'mode': 'offline_estimate', 'network_requests': 0, 'basis': 'fixed_prototype_stage1',
            'max_requests': {'treg_search': 5, 'treg_extract': 13, 'dataforseo': 3,
                             'yandex_optional': 3, 'codex_analysis': 1},
            'sum_of_treg_request_caps_micro': 740000,
            'hard_spend_upper_bound': None,
            'additional_costs': ['Codex model/subscription usage: select billing mode and model, review quota/rate.',
                                 'Yandex: current contract, currency, tax and per-request rate must be checked.',
                                 'Own provider keys: missing treg charge header does not imply zero external cost.'],
            'limitations': ['Estimate is not approval. No paid calls were made.',
                            'Treg headers can be pre-reservation guards rather than settlement caps.',
                            'Adaptive plans must regenerate estimates and reserve cost in the durable ledger.'],
            'approval_command': 'No automatic approval command: owner records reviewed amounts in private .env.'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('doctor', 'probe', 'catalog', 'google-probe', 'estimate'), nargs='?', default='doctor')
    parser.add_argument('service', nargs='?', choices=('telegram', 'google'))
    parser.add_argument('--live', action='store_true', help='Explicit network opt-in; Google probe creates one diagnostic document.')
    parser.add_argument('--share-link', action='store_true', help='Google probe only: share verified diagnostic document as anyone/reader.')
    parser.add_argument('--require-ready', action='store_true')
    args = parser.parse_args()
    try:
        if args.command == 'doctor':
            result = diagnose()
        elif args.command == 'estimate':
            result = estimate()
        elif args.command == 'google-probe':
            from google_probe import plan, run_probe
            if args.live:
                load_env()
                result = run_probe(share=args.share_link)
            else:
                result = plan()
        elif not args.live:
            result = {'mode': 'offline', 'network_requests': 0, 'hint': 'Добавьте --live для явной проверки, исследование не запускается.'}
        elif args.command == 'catalog':
            result = catalog_snapshot()
        elif not args.service:
            parser.error('Для probe укажите telegram или google.')
        else:
            result = probe(args.service)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if args.require_ready and not result.get('configuration_ready'):
            return 2
        return 0
    except (ValueError, OSError, APIError, KeyError, TypeError):
        # Do not print upstream bodies, URLs, auth files or exception values.
        print(json.dumps({'state': 'failed', 'hint': 'Проверьте локальную конфигурацию, права, доступ и prerequisites в READINESS.md.'}, ensure_ascii=False))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
