"""Read committed work, estimate conservatively, deliver an independent status outbox.

No collection/model/publication entry points. Network happens outside SQLite
transactions. Each thread owns its connection; a durable lease also protects /status
and initial delivery from concurrent reporters. Percent is work, never elapsed time.
"""
import json
import logging
import math
import re
import time
from uuid import uuid4

from durable import Store, PHASES, atomic, connect, digest, encoded

LOG = logging.getLogger('rea-bot')
KEY = 'progress.delivery.v1'
MIN_INTERVAL = 15
LEASE = 45                 # Telegram timeout is 20 seconds
MAX_CREATES = 5            # consecutive unconfirmed sends; Telegram has no idempotency key
LABELS = dict(collect='Сбор источников', analyze='Анализ и проверка выводов',
              render='Подготовка отчёта', publish='Проверка и публикация Google Документа',
              send='Доставка ссылки')


def put(store, job, key, value, now):
    """Caller owns the transaction."""
    store.db.execute('INSERT INTO checkpoints VALUES(?,?,?,?) ON CONFLICT(job_id,name) '
                     'DO UPDATE SET value=excluded.value,updated=excluded.updated',
                     (job, key, encoded(value), now))


def valid_receipt(receipt, chat):
    return (isinstance(receipt, dict) and type(receipt.get('message_id')) is int
            and receipt['message_id'] > 0
            and (not receipt.get('chat') or (isinstance(receipt['chat'], dict) and receipt['chat'].get('id') == chat
                 and receipt['chat'].get('type', 'private') == 'private')))


def publication_ready(row, checkpoints):
    """A rich payload is an object; bind both verification receipts to its digest."""
    try:
        payload = json.loads(row['document']) if row['document'] else None
    except (ValueError, TypeError):
        return False
    if not isinstance(payload, dict) or payload.get('schema') != 'rich.report.v1':
        return False
    verified = checkpoints.get('publication.verified.v1') or {}
    shared = checkpoints.get('publication.sharing.v1') or {}
    return bool(row['doc_id'] and row['url'] and payload.get('sha256')
                and checkpoints.get('render') == payload
                and payload.get('evidence_digest') == digest(checkpoints.get('collect'))
                and payload.get('analysis_digest') == digest(checkpoints.get('analyze'))
                and all(r.get('doc_id') == row['doc_id'] and r.get('sha256') == payload['sha256']
                        for r in (verified, shared))
                and shared.get('anyone') == 'reader' and shared.get('allowFileDiscovery') is False)


def _phase_samples(store, row, state, phase):
    """Only clean completed attempts on similar saved plans; pauses/restarts discarded."""
    samples = []
    signature = state.get('limits')
    for prior in store.db.execute("SELECT id FROM jobs WHERE id<>? AND status='done' ORDER BY rowid DESC LIMIT 20", (row['id'],)):
        other = store.checkpoint(prior['id'], 'adaptive.state.v2') or {}
        other_plan = ((other.get('snapshot') or {}).get('bundle') or {}).get('research_plan', {})
        this_plan = ((state.get('snapshot') or {}).get('bundle') or {}).get('research_plan', {})
        if (not signature or other.get('limits') != signature or other.get('generation', 0) != state.get('generation', 0)
                or len(other_plan.get('tasks', [])) != len(this_plan.get('tasks', []))):
            continue
        events = store.db.execute("SELECT kind,created FROM events WHERE job_id=? AND reference=? "
                                  "AND kind IN ('task_started','task_completed','task_failed','task_recovered') ORDER BY seq",
                                  (prior['id'], phase)).fetchall()
        # Owner finish is intentionally excluded: it has no task_completed event.
        if [e['kind'] for e in events] == ['task_started', 'task_completed']:
            elapsed = events[1]['created'] - events[0]['created']
            if elapsed > 0:
                samples.append(elapsed)
    return samples


def _range(seconds):
    # Round outward in whole minutes. This is a heuristic range, not a confidence interval.
    low, high = seconds
    lower, upper = max(0, math.floor(low / 60)), max(1, math.ceil(high / 60))
    return f'до {upper} мин' if lower == 0 else f'{lower}–{upper} мин'


def snapshot(store, job, now=None):
    """A coherent read transaction, closed before any network call or outbox claim."""
    now = time.time() if now is None else now
    if store.db.in_transaction:
        raise RuntimeError('Progress needs its own completed read transaction')
    store.db.execute('BEGIN')
    try:
        return _snapshot(store, job, now)
    finally:
        store.db.rollback()


def _snapshot(store, job, now):
    row = store.db.execute('SELECT * FROM jobs WHERE id=?', (job,)).fetchone()
    if row is None:
        raise ValueError('Unknown job')
    cp = {r['name']: json.loads(r['value']) for r in store.db.execute('SELECT name,value FROM checkpoints WHERE job_id=?', (job,))}
    tasks = {r['name']: dict(r) for r in store.db.execute('SELECT * FROM tasks WHERE job_id=?', (job,))}
    state = cp.get('adaptive.state.v2') or {}
    completed = state.get('completed', {})
    pending = (state.get('pending') or {}).get('actions', {})
    remaining = set(pending) - set(completed)
    plan = ((state.get('snapshot') or {}).get('bundle') or {}).get('research_plan', {})
    task_ids = {t['id'] for t in plan.get('tasks', [])}
    touched = {a['task_id'] for a in completed.values()}
    untouched = task_ids - touched
    generation = state.get('generation', 0)
    visual = cp.get('visual.collection.v1:' + str(generation)) or {}
    visual_total = len(visual.get('planned_sources', []))
    visual_done = len(visual.get('items', []))
    calls = store.db.execute("SELECT key,provider,state FROM paid_calls WHERE job_id=? AND state IN ('inflight','unknown')", (job,)).fetchall()
    unknown = any(c['state'] == 'unknown' for c in calls)
    decision = store.db.execute("SELECT id FROM decisions WHERE job_id=? AND state='pending'", (job,)).fetchone()
    paused = row['status'] == 'paused' or unknown
    status = 'paused' if paused else row['status']
    phase = row['phase']
    done = lambda name: tasks.get(name, {}).get('state') == 'done'
    # 60/20/8/10/2 are declared workflow weights, not predicted time or evidence quality.
    # Collection: bootstrap 5, committed adaptive work 45, resolved visual scope 10.
    core = 0
    if state.get('snapshot'):
        core = 5 + 45 * len(completed) / max(1, len(completed) + len(remaining) + len(untouched) + 1)
    if state.get('status') == 'complete':
        core = 50
    visuals = 10 if visual.get('complete') else 10 * visual_done / max(1, visual_total)
    percent = 60 if done('collect') else min(60, core + visuals)
    percent += 20 if done('analyze') else 0
    percent += 8 if done('render') else 0
    percent += 2 if row['doc_id'] else 0
    percent += 5 if cp.get('publication.verified.v1') else 0
    percent += 3 if cp.get('publication.sharing.v1') else 0
    sent = cp.get('send') or {}
    final = cp.get('telegram.final.v1') or {}
    finished = (not paused and row['status'] == 'done' and done('send') and publication_ready(row, cp)
                and valid_receipt(sent.get('receipt'), row['chat'])
                and final.get('receipt') == sent['receipt']
                and final.get('signature') == digest([row['url'], row['document']]))
    # Coarse five-point estimates, with the final two points explicitly reserved for delivery.
    percent = 100 if finished else min(98, int(percent // 5) * 5)
    previous = cp.get('progress.snapshot.v1') or {}
    if paused and previous.get('status') == 'paused' and previous.get('generation') == generation:
        percent = previous['percent']
    plan_signature = digest([generation, sorted(task_ids), sorted(set(completed) | set(pending)),
                             visual.get('planned_sources', []), state.get('limits')])
    change = previous.get('plan_signature') not in (None, plan_signature)
    revision = previous.get('plan_revision', 1) + int(change)
    changed = change or previous.get('plan_changed', False)
    active = tasks.get(phase, {})
    retry = active.get('state') == 'retry'
    stage = LABELS.get(phase, 'Ожидание запуска')
    if phase == 'collect' and visual and not visual.get('complete'):
        stage = 'Скриншоты и проверка визуальных примеров'
    elif phase == 'collect' and any(c['provider'] == 'Codex' and c['state'] == 'inflight' for c in calls):
        stage = 'Планирование следующего раунда (модель)'
    elif phase == 'collect' and state.get('status') == 'bootstrap':
        stage = 'Определение конкурента и каналов'
    elapsed_min = max(0, int((now - (active.get('started') or now)) // 60)) if active.get('state') == 'running' else 0
    eta = 'Недостаточно измерений для общего ETA.'
    eta_seconds = None
    if finished:
        eta = 'Доставка подтверждена.'
        eta_seconds = [0, 0]
    elif paused:
        eta = 'ETA приостановлен; ожидание владельца/сверки не входит в рабочее время. После решения оценка будет пересчитана.'
    elif row['status'] == 'failed':
        eta = 'ETA недоступен до восстановления.'
    elif row['status'] == 'queued':
        eta = 'ETA после запуска; время в очереди пока неизвестно.'
    else:
        # Forecast remaining phases only if each has >=2 comparable clean local samples.
        outstanding = [p for p in PHASES if not done(p)]
        durations = [_phase_samples(store, row, state, p) for p in outstanding]
        if durations and all(len(d) >= 2 for d in durations):
            low = sum(min(d) * .5 for d in durations)
            high = sum(max(d) * 2 for d in durations)
            elapsed = now - (active.get('started') or now) if active.get('state') == 'running' else 0
            current_high = max(durations[0]) * 2
            if elapsed < current_high:
                eta_seconds = [max(0, low - elapsed), max(0, high - elapsed)]
                eta = 'Осталось ориентировочно ' + _range(eta_seconds) + '; по завершённым похожим фазам, без ожидания владельца/очереди.'
            else:
                eta = 'Текущая фаза дольше измеренного диапазона; общий ETA пока неизвестен.'
        elif remaining and phase == 'collect':
            samples = []
            starts = {}
            for e in store.db.execute("SELECT kind,reference,value,created FROM events WHERE job_id=? AND kind IN ('action_started','action_completed','task_recovered') ORDER BY seq", (job,)):
                if e['kind'] == 'task_recovered':
                    starts.clear()
                    continue
                v = json.loads(e['value'])
                if v.get('generation') != generation:
                    continue
                if e['kind'] == 'action_started':
                    starts[e['reference']] = e['created']
                elif e['reference'] in starts:
                    samples.append(max(.01, e['created'] - starts.pop(e['reference'])))
            if len(samples) >= 2:
                # Selected actions are known; future replanning remains unbounded within its guard.
                package = [len(remaining) * min(samples) * .5, len(remaining) * max(samples) * 2]
                eta = 'Текущий выбранный пакет: примерно ' + _range(package) + '; общий ETA неизвестен: возможны новые раунды и ещё не измеренные фазы.'
    if retry:
        eta += f" Повтор не раньше чем через {max(0, math.ceil((active.get('next_attempt', now)-now)/60))} мин."
    result = dict(schema='progress.snapshot.v1', job=job, phase=phase, status=status,
                  stage=stage, percent=percent, remaining=100-percent, eta=eta, eta_seconds=eta_seconds,
                  generation=generation, plan_signature=plan_signature, plan_revision=revision,
                  plan_changed=changed, actions_done=len(completed), actions_pending=len(remaining),
                  tasks_touched=len(touched & task_ids), tasks_total=len(task_ids), rounds=state.get('round', 0),
                  visual_done=visual_done, visual_total=visual_total,
                  visual_inflight=len(set(visual.get('intents', [])) - {i['source'] for i in visual.get('items', [])}),
                  inflight=len([c for c in calls if c['state'] == 'inflight']),
                  elapsed_min=0 if paused else elapsed_min, retry=retry, owner_wait=bool(decision),
                  verified_delivery=finished)
    # No raw provider errors, source text, target query, token or arbitrary URL enters the status.
    domain = json.loads(row['target']).get('domain', '')
    domain = domain if re.fullmatch(r'[a-z0-9.-]{1,253}', domain) else ''
    lines = [f"Задание {job[:8]} · {domain} · {stage}",
             'Пауза — ожидается решение владельца.' if paused and decision else
             'Пауза — требуется сверка расходов/исхода операции.' if paused else
             'Ошибка — /retry для сохранённой публикации/доставки.' if status == 'failed' else
             'В очереди.' if status == 'queued' else 'Готово.' if finished else
             'Ожидание повтора.' if retry else 'Выполняется.',
             f"Примерно выполнено {percent}%, осталось {100-percent}%.",
             'Оценка по сохранённым действиям и этапам; это не полнота найденных фактов.',
             f"Раундов завершено: {result['rounds']}; действий: {len(completed)}, выбрано ещё: {len(remaining)}."]
    if task_ids:
        lines.append(f"Направлений с выполненным действием: {result['tasks_touched']}/{len(task_ids)}; это не гарантия полноты данных.")
    if visual:
        lines.append(f"Визуальных исходов: {visual_done}/{visual_total or '?'}; выполняется: {result['visual_inflight']}.")
    if result['inflight'] and not paused:
        lines.append(f"Вызовов в работе: {result['inflight']}; текущая фаза ≥{elapsed_min} мин. Без результата процент не растёт.")
    elif elapsed_min and not paused and not finished:
        lines.append(f"Текущая фаза ≥{elapsed_min} мин; ожидаю следующий сохранённый результат.")
    lines.append(eta)
    if changed:
        lines.append(f"План изменился (ревизия {revision}); оценка может уменьшиться при расширении.")
    if status == 'done' and not finished:
        lines.append('100% недоступны: нет связанной проверки публикации, доступа или подтверждённой доставки.')
    if publication_ready(row, cp) and re.fullmatch(r'https://docs\.google\.com/document/d/[A-Za-z0-9_-]+/(?:edit|view)', row['url']):
        lines.append(row['url'])
    if not finished:
        lines.append('/status — фактический снимок. Выбор при паузе — в отдельном сообщении с кнопками.')
    result['text'] = '\n'.join(lines)
    return result


def refresh(store, telegram, owner, job, now=None):
    """Claim → network → receipt. Durable throttle/lease shared by all callers."""
    now = time.time() if now is None else now
    row = store.db.execute('SELECT chat FROM jobs WHERE id=?', (job,)).fetchone()
    if not row or row['chat'] != owner:
        return False
    snap = snapshot(store, job, now)
    signature = digest(snap['text'])
    token = uuid4().hex
    with atomic(store.db):
        delivery = store.checkpoint(job, KEY) or {}
        if store.checkpoint(job, 'progress.snapshot.v1') != snap:
            put(store, job, 'progress.snapshot.v1', snap, now)
        cooldown = store.db.execute("SELECT value FROM controls WHERE key='progress:telegram_not_before'").fetchone()
        if (delivery.get('disabled') or delivery.get('lease_until', 0) > now
                or delivery.get('next_attempt', 0) > now or (cooldown and cooldown['value'] > now)
                or delivery.get('text_sha') == signature):
            return False
        method = 'editMessageText' if delivery.get('message_id') else 'sendMessage'
        if method == 'sendMessage' and delivery.get('unconfirmed_creates', 0) >= MAX_CREATES:
            return False
        revision = delivery.get('revision', 0) + 1
        if method == 'sendMessage':
            delivery['creates'] = delivery.get('creates', 0) + 1
            delivery['unconfirmed_creates'] = delivery.get('unconfirmed_creates', 0) + 1
        delivery.update(intent=dict(token=token, method=method, revision=revision, text_sha=signature,
                                    message_id=delivery.get('message_id'), created=now),
                        revision=revision, lease_until=now+LEASE, next_attempt=now+MIN_INTERVAL)
        put(store, job, KEY, delivery, now)
        # All progress sends in this owner chat share a minimum spacing, including after restart.
        store.db.execute("INSERT INTO controls VALUES('progress:telegram_not_before',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (math.ceil(now+MIN_INTERVAL),))
        store.event(job, 'progress_intent', str(revision), delivery['intent'])
    payload = dict(chat_id=owner, text=snap['text'], link_preview_options={'is_disabled': True})
    if method == 'editMessageText':
        payload['message_id'] = delivery['message_id']
    error = None
    receipt = None
    try:
        receipt = telegram.call(method, payload)
        if (not valid_receipt(receipt, owner)
                or method == 'editMessageText' and receipt['message_id'] != delivery['message_id']):
            raise ValueError('Missing progress receipt')
    except Exception as exc:
        error = exc
    # Do not catch persistence failures as API failures: the intent survives for recovery.
    with atomic(store.db):
        latest = store.checkpoint(job, KEY)
        if latest.get('intent', {}).get('token') != token:
            return False
        latest['lease_until'] = 0
        if error is None or getattr(error, 'reason', None) == 'not_modified' and method == 'editMessageText':
            latest.update(message_id=receipt['message_id'] if receipt else delivery['message_id'],
                          chat=owner, text_sha=signature, failures=0, last_success=now,
                          receipt=dict(revision=revision, message_id=receipt['message_id'] if receipt else delivery['message_id'],
                                       text_sha=signature, confirmed_at=now))
            if method == 'sendMessage':
                latest['unconfirmed_creates'] = 0
            store.event(job, 'progress_receipt', str(revision), latest['receipt'])
        else:
            code = getattr(error, 'code', None)
            reason = getattr(error, 'reason', None)
            failures = latest.get('failures', 0) + 1
            delay = max(MIN_INTERVAL, min(300, 5 * 2**min(failures, 6)), getattr(error, 'retry_after', None) or 0)
            latest.update(failures=failures, next_attempt=now+delay,
                          error={'code': code, 'reason': reason or 'transport_or_receipt', 'at': now})
            if reason == 'message_missing' and method == 'editMessageText':
                latest.setdefault('retired_ids', []).append(latest.pop('message_id'))
                latest.pop('text_sha', None)
            elif code in (401, 403) or (code == 400 and reason not in {'not_modified', 'message_missing'}):
                latest['disabled'] = True
            if code == 429:
                if method == 'sendMessage':
                    latest['unconfirmed_creates'] = max(0, latest.get('unconfirmed_creates', 0)-1)
                store.db.execute("UPDATE controls SET value=MAX(value,?) WHERE key='progress:telegram_not_before'", (math.ceil(now+delay),))
            store.event(job, 'progress_error', str(revision), latest['error'])
        put(store, job, KEY, latest, now)
    return error is None


def report_loop(path, telegram, owner, stop):
    """Independent of the blocked research worker; never shares its SQLite connection."""
    db = connect(path)
    store = Store(db)
    errors = {}
    try:
        while not stop.is_set():
            try:
                # Round-robin by last attempt prevents one long job starving the queued ones.
                jobs = db.execute('SELECT id FROM jobs WHERE chat=? ORDER BY rowid', (owner,)).fetchall()
                def last_attempt(row):
                    try:
                        return (store.checkpoint(row['id'], KEY) or {}).get('intent', {}).get('created', 0)
                    except (ValueError, TypeError, AttributeError):
                        return 0
                jobs = sorted(jobs, key=last_attempt)
                for row in jobs:
                    if stop.is_set():
                        break
                    try:
                        refresh(store, telegram, owner, row['id'])
                    except Exception as exc:
                        if time.time() - errors.get(row['id'], 0) >= 60:
                            LOG.warning('Progress snapshot %s: %s', row['id'], type(exc).__name__)
                            errors[row['id']] = time.time()
            except Exception as exc:
                # No exception bodies: network URLs may include a token; retry DB contention safely.
                LOG.warning('Progress reporter: %s', type(exc).__name__)
            stop.wait(1)
    finally:
        db.close()
