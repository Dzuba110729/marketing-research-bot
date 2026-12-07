"""Local configuration is data, never shell code. No secret values in errors."""
import json
import os
import re
import stat
import sys
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

# Operation scripts separate immutable code from private state outside Documents/TCC.
ROOT = Path(os.environ.get('REA_RUNTIME_ROOT', Path(__file__).resolve().parent)).expanduser().absolute()
MIN_PYTHON = (3, 11)
MAX_PYTHON = (3, 14)
KEYS = frozenset({
    'TELEGRAM_BOT_TOKEN', 'TELEGRAM_OWNER_ID', 'TREG_TOKEN', 'TREG_ORG',
    'TREG_BUDGET_USD', 'YANDEX_API_KEY', 'YANDEX_FOLDER_ID', 'YANDEX_REGION',
    'CODEX_BIN', 'CODEX_MODEL', 'GOOGLE_TOKEN_FILE', 'REA_DB_FILE',
    'REA_PILOT_BUDGET_APPROVED', 'REA_PILOT_APPROVAL_ID', 'REA_PILOT_BUDGET_USD',
    'REA_CODEX_ALLOWANCE_USD', 'REA_YANDEX_ALLOWANCE_USD', 'REA_COST_REVIEWED',
    'REA_YANDEX_REQUEST_RESERVE_USD',
    'REA_CODEX_CALL_RESERVE_USD', 'REA_CODEX_MAX_CALLS', 'REA_CODEX_POLICY_ID',
    'REA_CODEX_UNKNOWN_ACTUAL_ACK', 'REA_RESEARCH_PROFILE',
    'REA_CODEX_BILLING_MODE',
    'REA_ANALYSIS_TIMEOUT_SECONDS',
    'REA_RESEARCH_ROUNDS', 'REA_RESEARCH_ACTIONS', 'REA_RESEARCH_PER_TASK',
    'REA_RESEARCH_REQUESTS', 'REA_RESEARCH_SECONDS', 'REA_RESEARCH_SOURCES',
    'REA_WORDSTAT_ENABLED', 'REA_WORDSTAT_REGIONS',
})


def require_runtime():
    if not MIN_PYTHON <= sys.version_info[:2] <= MAX_PYTHON:
        raise ValueError('Нужен Python 3.11–3.14; используйте .venv/bin/python, не системный Python 3.9.')


def local_path(value):
    path = Path(value).expanduser()
    return path if path.is_absolute() else ROOT / path


def private_file(path):
    """Reject symlinks and group/other access before reading local secrets."""
    path = Path(path)
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077
            or info.st_uid != os.getuid()
            or any(p.is_symlink() and p.lstat().st_uid != 0 for p in path.parents)):
        raise ValueError('Секретный файл должен принадлежать пользователю, иметь права 600 и не быть symlink.')


def parse_env(text):
    result = {}
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        match = re.fullmatch(r'([A-Z][A-Z0-9_]*)\s*=\s*(.*)', line)
        if not match or match[1] not in KEYS or match[1] in result:
            raise ValueError(f'Некорректная или повторная настройка .env, строка {number}.')
        value = match[2]
        if value.startswith(('"', "'")):
            if len(value) < 2 or value[-1] != value[0] or value[0] in value[1:-1]:
                raise ValueError(f'Некорректные кавычки .env, строка {number}.')
            value = value[1:-1]
        elif re.search(r'\s', value):
            raise ValueError(f'Пробелы требуют кавычек .env, строка {number}.')
        if any(ch in value for ch in ('$','`',';','\x00')):
            raise ValueError(f'Подстановки и shell-операторы запрещены в .env, строка {number}.')
        result[match[1]] = value
    return result


def load_env(path=None, environ=None):
    environ = os.environ if environ is None else environ
    path = Path(path) if path is not None else ROOT / '.env'
    if path.exists() or path.is_symlink():
        private_file(path)
        if path.stat().st_size > 64 * 1024:
            raise ValueError('Файл .env слишком большой.')
        for key, value in parse_env(path.read_text(encoding='utf-8')).items():
            environ.setdefault(key, value)  # explicit process environment wins
    return environ


def usd_micro(env, key, allow_zero=False):
    try:
        value = Decimal(env.get(key, ''))
        if (not value.is_finite() or value < (0 if allow_zero else Decimal('0.000001'))
                or value > 10000 or value * 1_000_000 != (value * 1_000_000).to_integral_value()):
            raise ValueError
        return int(value * 1_000_000)
    except (ValueError, InvalidOperation, TypeError):
        raise ValueError(f'Задайте {key}: USD, до шести знаков после точки, без NaN/Infinity.') from None


@dataclass(frozen=True)
class PilotBudget:
    approval_id: str
    total_micro: int
    treg_micro: int
    codex_micro: int
    yandex_micro: int


def pilot_budget(environ=None):
    env = os.environ if environ is None else environ
    if env.get('REA_PILOT_BUDGET_APPROVED') != 'yes':
        raise ValueError('Платное исследование запрещено: бюджет пилота не утверждён (REA_PILOT_BUDGET_APPROVED).')
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', env.get('REA_PILOT_APPROVAL_ID', '')):
        raise ValueError('Задайте REA_PILOT_APPROVAL_ID для сохранения согласия в журнале расходов.')
    if env.get('REA_COST_REVIEWED') != 'yes':
        raise ValueError('Сначала проверьте тарифы и способы оплаты: REA_COST_REVIEWED=yes.')
    total = usd_micro(env, 'REA_PILOT_BUDGET_USD')
    treg = usd_micro(env, 'TREG_BUDGET_USD')
    mode = env.get('REA_CODEX_BILLING_MODE') or 'metered'
    if mode not in {'metered', 'chatgpt_subscription'}:
        raise ValueError('Неизвестный режим оплаты Codex.')
    codex = usd_micro(env, 'REA_CODEX_ALLOWANCE_USD', allow_zero=mode == 'chatgpt_subscription')
    if mode == 'chatgpt_subscription' and codex:
        raise ValueError('Режим подписки Codex требует нулевого денежного allocation.')
    yandex = usd_micro(env, 'REA_YANDEX_ALLOWANCE_USD', allow_zero=True)
    if bool(env.get('YANDEX_API_KEY')) != bool(env.get('YANDEX_FOLDER_ID')):
        raise ValueError('YANDEX_API_KEY и YANDEX_FOLDER_ID задаются вместе.')
    if env.get('YANDEX_API_KEY') and not yandex:
        raise ValueError('Прямой Яндекс требует положительного REA_YANDEX_ALLOWANCE_USD.')
    if treg + codex + yandex > total:
        raise ValueError('Сумма лимита treg и резервов Codex/Яндекс превышает бюджет пилота.')
    return PilotBudget(env['REA_PILOT_APPROVAL_ID'], total, treg, codex, yandex)


def require_paid(service):
    if (ROOT / 'budget-change-required.json').exists():
        raise ValueError('Незавершённое изменение бюджета: завершите operator budget-apply до запуска.')
    budget = pilot_budget()
    if service == 'Яндекс' and not budget.yandex_micro:
        raise ValueError('Для Яндекса не согласован резерв расходов.')
    return budget


@dataclass(frozen=True)
class ModelCallPolicy:
    """Reviewed exposure policy, never a claim about a subscription's USD price."""
    policy_id: str
    reserve_micro: int
    max_calls: int
    input_bytes: int = 160_000
    output_bytes: int = 150_000
    timeout_seconds: int = 120
    actual: str = 'unknown_until_evidenced_reconciliation'
    billing_mode: str = 'metered'


def model_call_policy(budget=None, environ=None):
    env = os.environ if environ is None else environ
    budget = budget or pilot_budget(env)
    mode = env.get('REA_CODEX_BILLING_MODE') or 'metered'
    if mode not in {'metered', 'chatgpt_subscription'}:
        raise ValueError('Неизвестный режим оплаты Codex.')
    acknowledgement = ('subscription_quota_no_api_fallback' if mode == 'chatgpt_subscription'
                       else 'reserve_is_not_price')
    if (not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', env.get('REA_CODEX_POLICY_ID', ''))
            or env.get('REA_CODEX_UNKNOWN_ACTUAL_ACK') != acknowledgement):
        raise ValueError('Нужны ID политики Codex и подтверждение выбранного режима оплаты.')
    count = env.get('REA_CODEX_MAX_CALLS', '')
    if not re.fullmatch(r'[1-9][0-9]{0,6}', count) or not 2 <= int(count) <= 1_000_000:
        raise ValueError('REA_CODEX_MAX_CALLS: целое 2–1000000, совокупно включая итоговые анализы; увеличение только через operator budget approval.')
    reserve = usd_micro(env, 'REA_CODEX_CALL_RESERVE_USD', allow_zero=mode == 'chatgpt_subscription')
    if mode == 'chatgpt_subscription' and (reserve or budget.codex_micro):
        raise ValueError('Подписка Codex использует quota/count, а не денежные резервы.')
    if reserve * int(count) > budget.codex_micro:
        raise ValueError('Все per-call резервы Codex должны помещаться в его allocation.')
    return ModelCallPolicy(env['REA_CODEX_POLICY_ID'], reserve, int(count), billing_mode=mode)


def analysis_timeout(policy=None, environ=None):
    env = os.environ if environ is None else environ
    policy = policy or model_call_policy(environ=env)
    raw = env.get('REA_ANALYSIS_TIMEOUT_SECONDS', '')
    if not raw:
        return policy.timeout_seconds
    if (not raw.isascii() or not raw.isdigit() or not 120 <= int(raw) <= 1800
            or (int(raw) != policy.timeout_seconds and policy.billing_mode != 'chatgpt_subscription')):
        raise ValueError('Итоговый анализ: 120–1800 секунд; расширение только для текущей подписки.')
    return int(raw)


def google_token_status(path):
    private_file(path)
    if Path(path).stat().st_size > 64 * 1024:
        raise ValueError('Файл Google OAuth слишком большой.')
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
        if not all(isinstance(data.get(k), str) and data[k] for k in ('client_id', 'client_secret', 'refresh_token')):
            raise ValueError
        scopes = data.get('scopes', [])
        if isinstance(scopes, str):
            scopes = scopes.split()
        if scopes and 'https://www.googleapis.com/auth/drive.file' not in scopes:
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        raise ValueError('Файл Google OAuth повреждён или отсутствует drive.file scope.') from None
    return {'refresh_token': 'present', 'scope': 'drive.file' if scopes else 'unknown_until_live_probe'}
