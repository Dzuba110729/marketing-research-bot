import json
import urllib.error
import urllib.parse
import urllib.request
from email.utils import parsedate_to_datetime
import time
from contextvars import ContextVar

# Bound only while a durable paid attempt executes. Request credentials never enter it.
response_observer = ContextVar('rea_paid_response_observer', default=None)


def observe_response(data, headers, status):
    observer = response_observer.get()
    if observer:
        observer(data, {name: headers.get(name, '') for name in
                       ('Content-Type', 'X-Treg-Cost-Micro', 'X-Treg-Call-Id')}, status)


def telegram_reason(description):
    # Never persist arbitrary server descriptions (may echo user input).
    text = str(description).lower()
    if 'message is not modified' in text:
        return 'not_modified'
    if 'message to edit not found' in text or "message can't be edited" in text:
        return 'message_missing'
    return None


def retry_seconds(value):
    if str(value).isdigit():
        return int(value)
    try:
        return max(0, int(parsedate_to_datetime(value).timestamp() - time.time()) + 1)
    except (TypeError, ValueError, OverflowError):
        return None


class APIError(Exception):
    def __init__(self, service, code=None, retry_after=None, reason=None):
        self.code = code
        self.retry_after = retry_after
        self.reason = reason
        super().__init__(f"{service}: HTTP {code}" if code else f"{service}: ошибка ответа или сети")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = urllib.request.build_opener(NoRedirect())


def request(service, url, *, payload=None, form=None, headers=None, timeout=25, raw=None, method=None):
    # Last boundary: even direct adapter use cannot bypass pilot approval.
    if service in {"treg", "Яндекс"}:
        from configuration import require_paid, usd_micro
        approved = require_paid(service)
        if service == "treg":
            cap = usd_micro({'cap': (headers or {}).get('X-Treg-Route-Max-Cost', '')}, 'cap')
            if cap > approved.treg_micro:
                raise ValueError('Лимит вызова treg превышает утверждённый лимит.')
    headers = dict(headers or {})
    if sum(v is not None for v in (payload, form, raw)) > 1:
        raise ValueError("Only one request body is allowed")
    data = raw
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode()
        headers["Content-Type"] = "application/json"
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with OPENER.open(req, timeout=timeout) as response:
            data = response.read(5_000_001)
            observe_response(data, response.headers, response.status)
            if len(data) > 5_000_000:
                raise APIError(service)
            return json.loads(data), response.headers
    except urllib.error.HTTPError as exc:
        body = exc.read(5_000_001)
        observe_response(body, exc.headers, exc.code)
        retry_after = retry_seconds(exc.headers.get("Retry-After", ""))
        reason = None
        if service == 'Telegram' and len(body) <= 5_000_000:
            try:
                error = json.loads(body)
                retry_after = max(retry_after or 0, retry_seconds(error.get('parameters', {}).get('retry_after')) or 0) or None
                reason = telegram_reason(error.get('description', ''))
            except (ValueError, TypeError, AttributeError):
                pass
        raise APIError(service, exc.code, retry_after, reason=reason) from None
    except OSError:
        raise APIError(service, reason='network') from None
    except ValueError:
        raise APIError(service, reason='invalid_response') from None
