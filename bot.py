import argparse
import fcntl
import json
import logging
import os
import re
import shutil
import signal
import threading
import time
from datetime import date, datetime
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from http_api import APIError, request, telegram_reason, retry_seconds
from report import GoogleDocs, analyze, render
from research import Research, Target, budget_micro, parse_target, months_ago
from configuration import load_env, local_path, require_runtime, private_file, pilot_budget
from durable import connect, Store, PaidSession, DurablePause, digest
import decisions
import visuals
import rich_report
import progress
from quality import collection_gate, review_analysis, verify_captures, entry as quality_entry

LOG = logging.getLogger("rea-bot")
HELP = (
    "Пришлите ссылку на сайт конкурента или домен. По умолчанию разберу последние шесть месяцев; рынки определю по источникам.\n\n"
    "Свой период: site.ru 2026-05-01 2026-10-31\n"
    "/status — состояние последнего задания\n"
    "/retry — повторить публикацию последнего готового отчёта"
)


class Telegram:
    def __init__(self, token):
        self.base = f"https://api.telegram.org/bot{token}"

    def call(self, method, payload, timeout=20):
        data, headers = request("Telegram", f"{self.base}/{method}", payload=payload, timeout=timeout)
        if not data.get("ok"):
            raise APIError("Telegram", data.get("error_code"),
                           retry_after=max(retry_seconds(data.get('parameters', {}).get('retry_after')) or 0,
                                           retry_seconds(headers.get('Retry-After', '')) or 0) or None,
                           reason=telegram_reason(data.get('description', '')))
        return data["result"]

    def send(self, chat, text):
        return self.call("sendMessage", {"chat_id": chat, "text": text,
                         "link_preview_options": {"is_disabled": True}})


def db_connect(path):
    return connect(path)


def update(db, statement, args=()):
    with db:
        return db.execute(statement, args).rowcount


def run_phase(store, row, telegram, docs, token, budget):
    """One durable phase. Successful phases never repeat paid collection/analysis."""
    db = store.db
    job, phase = row['id'], row['phase']
    if phase == 'collect':
        target = Target(**json.loads(row['target']))
        observed = store.observed(job, datetime.now(ZoneInfo('Europe/Moscow')).date().isoformat())
        if target.period_mode == 'preceding_six_calendar_months':
            from dataclasses import replace
            end = date.fromisoformat(observed)
            target = replace(target, start=months_ago(end, 6).isoformat(), end=observed)
        session = PaidSession(store, job, pilot_budget())
        from adaptive import CollectionLimit, ActionRejected, saved_collection
        from durable import BudgetBlocked
        try:
            evidence = Research(target, observed, budget, token, session=session).collect()
        except (CollectionLimit, BudgetBlocked, ActionRejected):
            evidence = saved_collection(store, job)
            verify_captures(store, job, evidence)
            evidence = visuals.collect(store, job, evidence)
            decisions.pause(store, job, phase, evidence)
            return
        verify_captures(store, job, evidence)
        evidence = visuals.collect(store, job, evidence)
        gate = collection_gate(evidence)
        store.save_checkpoint(job, 'quality.collection.v1', gate)
        store.artifact(job, 'quality.collection.v1:' + gate['evidence_digest'], gate)
        if gate['requires_decision']:
            decisions.pause(store, job, phase, evidence)
            return
        store.complete_task(job, phase, evidence)
    elif phase == 'analyze':
        evidence = store.checkpoint(job, 'collect')
        if evidence.get('collection_schema') != 'collection.adaptive.v2':
            raise DurablePause('Сбор старой версии: глубокое исследование v2 не выполнено. Нужна явная передача в collect; старые ответы сохранены.')
        collection = store.checkpoint(job, 'adaptive.state.v2')
        if collection and (collection['status'] != 'complete' or
                           evidence.get('adaptive', {}).get('generation') != collection['generation']):
            raise DurablePause('Продолжение сбора ещё не завершено; старый collect checkpoint нельзя анализировать как новый.')
        verify_captures(store, job, evidence)
        gate = collection_gate(evidence)
        accepted = store.checkpoint(job, decisions.FINISHED) or {}
        if gate['requires_decision'] and accepted.get('evidence_digest') != gate['evidence_digest']:
            # Old jobs entering analyze also pass the real quality boundary.
            decisions.pause(store, job, phase, evidence)
            return
        if not evidence['sources']:
            from report import SECTIONS
            analysis = review_analysis({k: [] for k in SECTIONS}, evidence)
            store.complete_task(job, phase, analysis)
            return
        session = PaidSession(store, job, pilot_budget())
        try:
            analysis = analyze(evidence, session=session)
        except ValueError as exc:
            # Invalid structured output/input never turns into a factual report.
            # Raw received model output stays in PaidSession; owner can accept a
            # literal-only snapshot report without another inference/collection.
            from report import SECTIONS
            analysis = review_analysis({k: [] for k in SECTIONS}, evidence)
            reason = 'Модельный анализ не прошёл проверку: ' + str(exc)[:220]
            analysis['_quality']['requires_decision'] = True
            analysis['_quality']['rejected'].append({'section': 'analysis', 'index': None, 'reason': reason})
            analysis['_quality']['limitations'].append(reason)
            analysis['gaps'].append(quality_entry(reason, limitations=[reason]))
        if '_quality' not in analysis:
            analysis = review_analysis(analysis, evidence)
        store.artifact(job, 'quality.analysis.v1:' + digest(analysis), analysis)
        if analysis['_quality']['requires_decision']:
            decisions.pause(store, job, phase, evidence, analysis)
            return
        store.complete_task(job, phase, analysis)
    elif phase == 'render':
        evidence, analysis = store.checkpoint(job, 'collect'), store.checkpoint(job, 'analyze')
        if evidence.get('collection_schema') == 'collection.adaptive.v2':
            verify_captures(store, job, evidence)
            if not analysis.get('_quality') or analysis['_quality']['evidence_digest'] != digest(evidence):
                raise DurablePause('Analysis quality/generation is stale; render refused.')
            checked = review_analysis(analysis, evidence)
            if checked['_quality']['requires_decision']:
                raise DurablePause('Analysis contains unsupported claims; render refused.')
        result = (rich_report.render(store, job, analysis, evidence)
                  if evidence.get('collection_schema') == 'collection.adaptive.v2' else render(analysis, evidence))
        store.complete_task(job, phase, result, document=json.dumps(result, ensure_ascii=False))
    elif phase == 'publish':
        document = json.loads(row['document'])
        def save_id(doc_id):
            update(db, 'UPDATE jobs SET doc_id=? WHERE id=?', (doc_id, job))
        if isinstance(document, dict) and document.get('schema') == rich_report.SCHEMA:
            url = docs.publish_rich(store, job, document, save_id)
        else:
            title, contents, styles = document
            url = docs.publish(job, title, contents, styles, row['doc_id'], save_id,
                               allow_create=not bool(store.checkpoint(job, 'publication_create_intent')),
                               before_create=lambda: store.save_checkpoint(job, 'publication_create_intent', True))
        store.complete_task(job, phase, {'url': url}, url=url)
    elif phase == 'send':
        # A stored receipt permits recovery after the network succeeds but task completion crashes.
        delivery = store.checkpoint(job, 'telegram.final.v1') or {}
        signature = digest([row['url'], row['document']])
        if delivery.get('signature') == signature and progress.valid_receipt(delivery.get('receipt'), row['chat']):
            store.complete_task(job, phase, {'receipt': delivery['receipt']})
            return
        store.save_checkpoint(job, 'telegram.final.v1', {'signature': signature, 'intent': True})
        receipt = telegram.send(row['chat'], f"Отчёт готов.\n{row['url']}")
        if not progress.valid_receipt(receipt, row['chat']):
            raise APIError('Telegram')
        store.save_checkpoint(job, 'telegram.final.v1', {'signature': signature, 'receipt': receipt})
        # Telegram sendMessage has no idempotency key: delivery is bounded at-least-once.
        store.complete_task(job, phase, {'receipt': receipt})


def worker(path, telegram, docs, token, budget, stop, owner=None):
    db = db_connect(path)
    store = Store(db)
    reporter_stop = threading.Event()
    reporter = None
    try:
        # polling/main holds the exclusive process lock for the whole worker lifetime.
        store.recover()
        if owner is not None:
            reporter = threading.Thread(target=progress.report_loop, args=(path, telegram, owner, reporter_stop), daemon=True)
            reporter.start()
        next_notice = 0
        while not stop.is_set():
            if owner is not None and time.time() >= next_notice:
                decisions.notify_pending(store, telegram, owner)
                next_notice = time.time() + 5
            for job in db.execute('SELECT id FROM jobs WHERE NOT EXISTS (SELECT 1 FROM tasks WHERE tasks.job_id=jobs.id)').fetchall():
                store.ensure_tasks(job['id'])
            row = db.execute("""SELECT jobs.* FROM jobs JOIN tasks ON tasks.job_id=jobs.id AND tasks.name=jobs.phase
                WHERE jobs.status IN ('queued','research','publish','send')
                AND tasks.state IN ('pending','retry') AND tasks.attempts<tasks.max_attempts
                AND tasks.next_attempt<=? ORDER BY jobs.rowid LIMIT 1""", (time.time(),)).fetchone()
            if row is None:
                stop.wait(.25)
                continue
            job, phase = row['id'], row['phase']
            if stop.is_set():
                break
            if not store.start_task(job, phase):
                continue
            try:
                run_phase(store, row, telegram, docs, token, budget)
            except Exception as exc:
                detail = str(exc) if isinstance(exc, (APIError, ValueError, DurablePause)) else type(exc).__name__
                LOG.warning('Задание %s, этап %s: %s', job, phase, type(exc).__name__)
                transient = isinstance(exc, APIError) and (exc.code is None or exc.code == 429 or exc.code >= 500)
                state = store.fail_task(job, phase, detail[:250], retry=transient,
                                        pause=isinstance(exc, DurablePause), retry_after=getattr(exc, 'retry_after', None) or 0)
                if state == 'retry':
                    continue
                msg = 'Задание приостановлено; требуется сверка расходов/исхода вызова.' if state == 'paused' else 'Не удалось закончить разбор.'
                if phase in ('publish', 'send'):
                    msg = 'Отчёт сохранён. Повторить публикацию или доставку: /retry.'
                    if row['url']:
                        msg += f"\n{row['url']}"
                try:
                    telegram.send(row['chat'], f'{msg}\n{detail[:250]}')
                except Exception:
                    LOG.warning('Telegram не принял сообщение об ошибке для задания %s', job)
    finally:
        reporter_stop.set()
        if reporter is not None:
            reporter.join(timeout=25)
        db.close()


def handle(db, telegram, owner, item):
    if 'callback_query' in item:
        callback = item['callback_query']
        try:
            accepted = decisions.consume(Store(db), owner, callback)
        except (ValueError, DurablePause):
            accepted = False
        if isinstance(callback.get('id'), str):
            telegram.call('answerCallbackQuery', {'callback_query_id': callback['id'],
                          'text': 'Решение сохранено.' if accepted else 'Решение недоступно, устарело или уже принято.'})
        return
    message = item.get("message") or {}
    chat = message.get("chat") or {}
    sender = message.get("from") or {}
    if chat.get("type") != "private" or chat.get("id") != owner or sender.get("id") != owner:
        return
    text = message.get("text")
    if not isinstance(text, str):
        telegram.send(chat["id"], HELP)
        return
    text = text.strip()
    if text in {"/start", "/help"}:
        telegram.send(chat["id"], HELP)
        return

    row = db.execute("SELECT * FROM jobs WHERE chat=? ORDER BY rowid DESC LIMIT 1", (chat["id"],)).fetchone()
    if text == "/status":
        if not row:
            telegram.send(chat["id"], "Заданий пока нет.")
            return
        telegram.send(chat["id"], progress.snapshot(Store(db), row['id'])['text'])
        decisions.notify_pending(Store(db), telegram, owner, force=True)
        return
    if text == "/retry":
        if row:
            Store(db).ensure_tasks(row['id'])
        if not row or not Store(db).retry_publication(row['id'], item.get('update_id')):
            telegram.send(chat["id"], "Готового отчёта для повторной публикации нет.")
            return
        telegram.send(chat["id"], "Повторяю доставку отчёта.")
        return

    try:
        target = parse_target(text, datetime.now(ZoneInfo("Europe/Moscow")).date())
    except ValueError as exc:
        telegram.send(chat["id"], str(exc))
        return
    active = db.execute("SELECT COUNT(*) FROM jobs WHERE status NOT IN ('failed', 'done')").fetchone()[0]
    if active >= 3:
        telegram.send(chat["id"], "В очереди уже три задания. Статус последнего — /status.")
        return
    added = update(db, "INSERT OR IGNORE INTO jobs(id, update_id, chat, target, status) VALUES (?, ?, ?, ?, 'queued')",
                   (uuid4().hex, item["update_id"], chat["id"], json.dumps(vars(target), ensure_ascii=False)))
    if added:
        job = db.execute('SELECT id FROM jobs WHERE update_id=?', (item['update_id'],)).fetchone()['id']
        Store(db).ensure_tasks(job)
        progress.refresh(Store(db), telegram, owner, job)


def polling(telegram, owner, path, docs, token, budget, stop=None, join_timeout=160):
    db = db_connect(path)
    saved = db.execute("SELECT value FROM controls WHERE key='offset'").fetchone()
    offset = saved["value"] if saved else 0
    stop = stop or threading.Event()
    thread = threading.Thread(target=worker, args=(path, telegram, docs, token, budget, stop, owner), daemon=True)
    thread.start()
    poll_state = {'last_poll_success': None}
    def heartbeat():
        from ops_support import write_private
        while not stop.is_set():
            write_private(local_path('data/bot-heartbeat.json'), {'time': time.time(),
                          'worker_alive': thread.is_alive(), **poll_state})
            stop.wait(5)
    monitor = threading.Thread(target=heartbeat, daemon=True)
    monitor.start()
    delay = 3
    try:
        while not stop.is_set():
            if not thread.is_alive():
                raise RuntimeError('worker_stopped')
            try:
                items = telegram.call("getUpdates", {"offset": offset, "timeout": 25, "allowed_updates": ["message", "callback_query"]}, 35)
                poll_state['last_poll_success'] = time.time()
                delay = 3
                if stop.is_set():
                    break  # no new update/paid task after a shutdown request
                for item in items:
                    try:
                        handle(db, telegram, owner, item)
                    except APIError as exc:
                        LOG.warning("Ошибка ответа Telegram: %s", exc)
                    offset = item["update_id"] + 1
                    update(db, "INSERT INTO controls VALUES ('offset', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (offset,))
            except APIError as exc:
                if exc.code in (401, 404, 409):
                    raise
                LOG.warning("Ошибка чтения Telegram: %s", exc)
                stop.wait(min(exc.retry_after or delay, 60))
                delay = min(delay * 2, 60)
    finally:
        stop.set()
        # Keep the DB process lock until the worker/reporter have actually exited.
        # On an unresponsive operation the supervisor kills the entire process tree;
        # durable recovery retains unknown paid outcomes rather than replaying them.
        thread.join(timeout=join_timeout)
        monitor.join(timeout=6)
        if thread.is_alive():
            LOG.error('shutdown_deadline_exceeded')
            # Do not release the process lock while a daemon worker is still alive.
            # The supervisor observes failure and terminates retained descendants.
            os._exit(75)
        db.close()


def auth_google(client_file, token_file):
    private_file(client_file)
    try:
        from google_auth_oauthlib.flow import InstalledAppFlow
    except ImportError:
        raise ValueError("Для разовой авторизации установите google-auth-oauthlib.") from None
    flow = InstalledAppFlow.from_client_secrets_file(client_file, ["https://www.googleapis.com/auth/drive.file"])
    credentials = flow.run_local_server(port=0, prompt="consent")
    if not credentials.refresh_token:
        raise ValueError("Google не выдал refresh token. Повторите согласие через auth-google.")
    dest = Path(token_file)
    dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    file_descriptor = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(file_descriptor, "w", encoding="utf-8") as output:
        output.write(credentials.to_json())
    print(f"Доступ к Google сохранён в {dest}")


def main():
    os.umask(0o077)
    from ops_support import configure_logging
    configure_logging(local_path('data/logs'))
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("run", "auth-google", "telegram-id", "doctor"))
    parser.add_argument("--client-file")
    parser.add_argument("--token-file")
    args = parser.parse_args()
    if args.command == "doctor":
        from readiness import diagnose
        print(json.dumps(diagnose(), ensure_ascii=False, indent=2))
        return
    require_runtime()
    load_env()
    args.token_file = str(local_path(args.token_file or os.getenv("GOOGLE_TOKEN_FILE", "data/google-token.json")))
    if args.command == "auth-google":
        if not args.client_file:
            parser.error("Укажите --client-file с OAuth JSON типа Desktop app.")
        if Path(args.token_file).exists():
            parser.error("Файл токена уже существует. Выберите другой --token-file.")
        auth_google(args.client_file, args.token_file)
        return
    token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        parser.error("Задайте TELEGRAM_BOT_TOKEN.")
    telegram = Telegram(token)
    if args.command == "telegram-id":
        messages = telegram.call("getUpdates", {"limit": 100, "allowed_updates": ["message"]})
        senders = {}
        for item in messages:
            message = item.get("message") or {}
            sender = message.get("from") or {}
            if (message.get("chat") or {}).get("type") == "private" and sender.get("id"):
                senders[sender["id"]] = sender.get("username") or sender.get("first_name") or ""
        for sender_id, name in senders.items():
            print(f"{sender_id}  {name}")
        if not senders:
            print("Откройте своего бота, отправьте /start и повторите команду.")
        return
    owner = os.getenv("TELEGRAM_OWNER_ID", "")
    treg = os.getenv("TREG_TOKEN", "")
    if not owner.isascii() or not owner.isdigit() or not treg:
        parser.error("Задайте числовой TELEGRAM_OWNER_ID и TREG_TOKEN.")
    if not shutil.which(os.getenv("CODEX_BIN", "codex")):
        parser.error("Codex CLI не найден в PATH или CODEX_BIN.")
    if not Path(args.token_file).is_file():
        parser.error("Сначала выполните auth-google или задайте --token-file.")
    if bool(os.getenv("YANDEX_FOLDER_ID")) != bool(os.getenv("YANDEX_API_KEY")):
        parser.error("Для Яндекса задайте одновременно YANDEX_FOLDER_ID и YANDEX_API_KEY.")
    budget = budget_micro()
    from configuration import model_call_policy
    model_call_policy()  # multi-pass reserve policy must exist before polling starts
    from readiness import codex_status
    cli = codex_status()
    if cli['state'] != 'compatible_locally' or cli.get('login') == 'unknown':
        parser.error('Codex CLI не прошёл локальную проверку совместимости/входа. Выполните bot.py doctor.')
    from readiness import rich_status
    if rich_status()['state'] != 'installed_unverified':
        parser.error('Установите rich dependencies по requirements-rich.lock; выполните visuals.py doctor.')
    if not visuals.doctor()['ready']:
        parser.error('Chromium не прошёл реальный offline HTML тест. Выполните visuals.py перед запуском.')
    private_file(args.token_file)
    path = local_path(os.getenv("REA_DB_FILE", "data/jobs.sqlite3")).resolve()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.with_suffix(path.suffix + ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error("Для этой базы уже запущен другой процесс бота.")
        profile = telegram.call("getMe", {})
        print(f"Запущен @{profile['username']}", flush=True)
        stop = threading.Event()
        previous = {s: signal.signal(s, lambda *_: stop.set()) for s in (signal.SIGTERM, signal.SIGINT)}
        try:
            polling(telegram, int(owner), path, GoogleDocs(args.token_file), treg, budget, stop=stop)
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, APIError) as error:
        raise SystemExit(str(error)) from None
    except KeyboardInterrupt:
        pass
