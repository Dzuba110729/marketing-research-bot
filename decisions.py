"""Owner decisions and notification outbox. No Telegram calls inside approval transactions."""
import json
import re
import time

from adaptive import STATE, VERSION, continuation_scope, resume_collection
from configuration import model_call_policy, pilot_budget, analysis_timeout
from durable import PROVIDERS, DurablePause, atomic, digest, encoded
from discovery import stable
from quality import collection_gate

WAITING = 'quality.waiting.v1'
FINISHED = 'quality.owner_finish.v1'


def put(store, job, key, value):
    store.db.execute('INSERT INTO checkpoints VALUES(?,?,?,?) ON CONFLICT(job_id,name) DO UPDATE SET value=excluded.value,updated=excluded.updated',
                     (job, key, encoded(value), time.time()))


def offer(store, job):
    """Conservative incremental reserve envelope, still checked at every actual admission."""
    budget = pilot_budget()
    policy = model_call_policy(budget)
    pilot = store.db.execute('SELECT * FROM pilot WHERE id=1').fetchone()
    approved = store.db.execute('SELECT snapshot FROM approvals WHERE id=?', (budget.approval_id,)).fetchone()
    from dataclasses import asdict
    pinned = store.checkpoint(job, 'codex-call-policy.v1')
    if pinned and pinned != asdict(policy):
        raise ValueError('Per-call политика изменилась; нужна явная сверка.')
    if not pilot or pilot['frozen'] or not approved or json.loads(approved['snapshot']) != asdict(budget):
        raise ValueError('Нет действующего неизменённого согласия пилота.')
    usage = store.usage()
    remaining = {p: max(0, getattr(budget, key)-usage[p]['exposure_micro']) for p, key in PROVIDERS.items()}
    total = max(0, budget.total_micro - sum(v['exposure_micro'] for v in usage.values()))
    view = {'approval_id': budget.approval_id, 'remaining_micro': remaining, 'total_remaining_micro': total,
            'held_reserves_remain': usage, 'reserve_is_not_price': True}
    reason = None
    continuation = None
    estimate = None
    try:
        if store.db.execute("SELECT 1 FROM paid_calls WHERE state IN ('unknown','inflight')").fetchone():
            raise ValueError('Сначала нужна сверка неизвестного исхода платного вызова.')
        if store.db.execute("SELECT value FROM controls WHERE key='legacy_billing_hold'").fetchone():
            if store.db.execute("SELECT value FROM controls WHERE key='legacy_billing_hold'").fetchone()[0]:
                raise ValueError('Нужна сверка старого биллинга.')
        calls = store.db.execute("SELECT COUNT(*) FROM paid_calls WHERE provider='Codex'").fetchone()[0]
        if calls + 2 > policy.max_calls or remaining['Codex'] < 2 * policy.reserve_micro:
            raise ValueError('Недостаточно слотов/резерва для планировщика и последнего итогового анализа.')
        state = store.checkpoint(job, STATE)
        if not state:
            raise ValueError('Нет снимка adaptive v2 для безопасного продолжения.')
        # Two fixed Yandex actions at most; only quote unattempted queries, not a new allocation.
        yandex = 0
        snapshot = state.get('snapshot') or {}
        markets = snapshot.get('bundle', {}).get('identity', {}).get('markets', [])
        if any(r['value'] == 'RU' for r in markets):
            import os
            from configuration import usd_micro
            if os.getenv('YANDEX_API_KEY') and os.getenv('YANDEX_FOLDER_ID') and os.getenv('REA_YANDEX_REQUEST_RESERVE_USD'):
                cap = usd_micro(os.environ, 'REA_YANDEX_REQUEST_RESERVE_USD')
                done = sum(a['tool'] == 'yandex_search' for a in state['completed'].values())
                yandex = max(0, 2-done) * cap
        collection_reserve = 8 * 15000
        if (remaining['treg'] < collection_reserve or remaining['Яндекс'] < yandex
                or total < collection_reserve + yandex + 2 * policy.reserve_micro):
            raise ValueError('Недостаточно остатка согласованного бюджета для ограниченного продолжения и итогового анализа.')
        extra = max(0, min(budget.treg_micro, state['limits']['reserve_micro'] + collection_reserve) - state['limits']['reserve_micro'])
        continuation = continuation_scope(store, job, rounds=1, actions=6, per_task=2, requests=8,
                                          seconds=900, sources=48, reserve_micro=extra)
        estimate = {'extra_seconds': 1000, 'visual_seconds': 100, 'max_actions': 6, 'max_requests': 8, 'max_rounds': 1,
                    'collection_treg_reserve_micro': collection_reserve, 'collection_yandex_reserve_micro': yandex,
                    'planner_reserve_micro': policy.reserve_micro, 'final_analysis_reserve_micro': policy.reserve_micro,
                    'additional_reserve_micro': collection_reserve + yandex + policy.reserve_micro,
                    'final_analysis_seconds': analysis_timeout(policy)}
    except ValueError as exc:
        reason = str(exc)
    return {'continuation': continuation, 'estimate': estimate, 'budget': view, 'unavailable_reason': reason}


def pause(store, job, phase, evidence, analysis=None):
    """Persist reviewable snapshot before pausing; a crash cannot start extra collection."""
    store.save_checkpoint(job, 'collect', evidence)
    gate = collection_gate(evidence)
    store.artifact(job, 'quality.collection.v1:' + digest(gate), gate)
    store.save_checkpoint(job, 'quality.collection.v1', gate)
    if analysis is not None:
        store.artifact(job, 'quality.analysis.v1:' + digest(analysis), analysis)
        store.save_checkpoint(job, 'quality.analysis.pending.v1', analysis)
    store.save_checkpoint(job, WAITING, {'phase': phase, 'evidence_digest': digest(evidence),
                                       'analysis_digest': digest(analysis) if analysis is not None else None})
    store.fail_task(job, phase, 'Нужен выбор владельца: существенные пробелы/неподтверждённые утверждения.', pause=True)
    ensure(store, job)


def ensure(store, job):
    waiting = store.checkpoint(job, WAITING)
    row = store.db.execute('SELECT * FROM jobs WHERE id=?', (job,)).fetchone()
    if not waiting or not row or row['status'] != 'paused' or row['phase'] != waiting['phase']:
        return
    if store.db.execute("SELECT 1 FROM tasks WHERE job_id=? AND state='running'", (job,)).fetchone():
        return
    decision = store.db.execute('SELECT * FROM decisions WHERE job_id=? ORDER BY revision DESC LIMIT 1', (job,)).fetchone()
    if decision and decision['state'] == 'pending' and decision['expires'] > time.time():
        return
    evidence = store.checkpoint(job, 'collect')
    if not evidence or digest(evidence) != waiting['evidence_digest']:
        return
    try:
        proposal = offer(store, job)
    except ValueError as exc:
        proposal = {'continuation': None, 'estimate': None, 'budget': None, 'unavailable_reason': str(exc)}
    scope = {'kind': 'quality.v1', 'job': job, 'phase': waiting['phase'], **waiting,
             'state_revision': stable(store.checkpoint(job, STATE)), **proposal}
    options = ['finish', 'continue'] if proposal['continuation'] else ['finish']
    store.request_decision(job, row['chat'], scope, options, time.time()+86400)


def notification(store, row):
    scope = json.loads(row['scope'])
    gate = store.checkpoint(row['job_id'], 'quality.collection.v1') or {}
    channels = ', '.join(dict.fromkeys(g['channel'] for g in gate.get('gaps', []) if g['material']))
    text = 'Исследование приостановлено. Существенные пробелы: ' + (channels or 'достоверность утверждений') + '.\n'
    text += 'Без ответа новых вызовов сбора не будет. Завершение использует уже собранное, включая доступные скриншоты, с явными ограничениями.\n'
    estimate, budget = scope.get('estimate'), scope.get('budget')
    if estimate:
        text += (f"Продолжить: ещё ≤{estimate['max_rounds']} раунд, ≤{estimate['max_actions']} действий / ≤{estimate['max_requests']} запросов, "
                 f"до {(estimate['extra_seconds']+59)//60} минут (включая ≤100 секунд скриншотов). Дополнительный резерв ≤${estimate['additional_reserve_micro']/1e6:.6f}; "
                 f"отдельно сохранён резерв итогового анализа ${estimate['final_analysis_reserve_micro']/1e6:.6f} (до {estimate['final_analysis_seconds']} секунд).\n")
    else:
        text += 'Продолжение недоступно: ' + str(scope.get('unavailable_reason')) + '\n'
    if budget:
        parts = ', '.join(f'{p}: ${v/1e6:.6f}' for p, v in budget['remaining_micro'].items())
        text += f"Остаток согласованного бюджета: ${budget['total_remaining_micro']/1e6:.6f} ({parts}). Резервы не являются ценой; неизвестные списания удержаны.\n"
    text += f"Решение #{row['revision']}, действует 24 часа. Увеличение бюджета этим решением не разрешается."
    names = {'finish': 'Завершить с ограничениями', 'continue': 'Продолжить сбор'}
    buttons = [[{'text': names[c], 'callback_data': f"q5:{row['id']}:{row['revision']}:{c[0]}"}] for c in json.loads(row['options'])]
    return text[:3900], {'inline_keyboard': buttons}


def notify_pending(store, telegram, owner, *, force=False):
    if telegram is None:
        return
    # Also repairs crash between pause and decision insertion, and expired notifications.
    for job in store.db.execute("SELECT id FROM jobs WHERE chat=? AND status='paused'", (owner,)).fetchall():
        ensure(store, job['id'])
    rows = store.db.execute("SELECT * FROM decisions WHERE owner=? AND state='pending' AND expires>?", (owner, time.time())).fetchall()
    for row in rows:
        if json.loads(row['scope']).get('kind') != 'quality.v1':
            continue
        key = 'decision.delivery.v1:' + row['id']
        delivery = store.checkpoint(row['job_id'], key) or {'attempts': 0, 'next_attempt': 0}
        if delivery.get('message_id'):
            if force:
                _, markup = notification(store, row)
                try:
                    telegram.call('editMessageReplyMarkup', {'chat_id': owner, 'message_id': delivery['message_id'], 'reply_markup': markup})
                except Exception as exc:
                    if getattr(exc, 'code', None) == 400:
                        delivery.pop('message_id', None)
                    else:
                        continue
            else:
                continue
        if delivery.get('message_id') or (not force and (delivery['next_attempt'] > time.time() or delivery['attempts'] >= 5)):
            continue
        delivery.update(attempts=delivery['attempts']+1, next_attempt=time.time()+30)
        store.save_checkpoint(row['job_id'], key, delivery)  # intent before network
        text, markup = notification(store, row)
        try:
            receipt = telegram.call('sendMessage', {'chat_id': owner, 'text': text, 'reply_markup': markup,
                                                    'link_preview_options': {'is_disabled': True}})
            if not isinstance(receipt, dict) or type(receipt.get('message_id')) is not int:
                raise ValueError('No notification receipt')
            delivery.update(message_id=receipt['message_id'], chat=owner)
            store.save_checkpoint(row['job_id'], key, delivery)
        except Exception:
            # Telegram has no idempotent send. A crash/lost receipt may duplicate a notice;
            # only the persisted bound receipt can approve it. Collection remains paused.
            continue


def consume(store, owner, callback):
    message = callback.get('message') or {}
    chat, sender = message.get('chat') or {}, callback.get('from') or {}
    if chat.get('type') != 'private' or chat.get('id') != owner or sender.get('id') != owner:
        return False
    data = callback.get('data')
    match = re.fullmatch(r'q5:([a-f0-9]{32}):([1-9][0-9]{0,7}):([fc])', data) if isinstance(data, str) else None
    if not match:
        return False
    decision_id, revision, code = match.groups()
    choice = 'finish' if code == 'f' else 'continue'
    with atomic(store.db):
        row = store.db.execute('SELECT * FROM decisions WHERE id=?', (decision_id,)).fetchone()
        if not row or row['owner'] != owner or row['revision'] != int(revision) or row['state'] != 'pending' or row['expires'] <= time.time():
            return False
        latest = store.db.execute('SELECT MAX(revision) FROM decisions WHERE job_id=?', (row['job_id'],)).fetchone()[0]
        job = store.db.execute('SELECT * FROM jobs WHERE id=?', (row['job_id'],)).fetchone()
        scope = json.loads(row['scope'])
        delivery = store.checkpoint(row['job_id'], 'decision.delivery.v1:' + decision_id) or {}
        evidence = store.checkpoint(row['job_id'], 'collect')
        state = store.checkpoint(row['job_id'], STATE)
        if (latest != row['revision'] or job['chat'] != owner or job['status'] != 'paused'
                or job['phase'] not in {'collect', 'analyze'} or job['doc_id'] or job['url']
                or delivery.get('message_id') != message.get('message_id') or delivery.get('chat') != owner
                or scope.get('kind') != 'quality.v1' or scope.get('job') != job['id'] or scope.get('phase') != job['phase']
                or scope.get('evidence_digest') != digest(evidence) or scope.get('state_revision') != stable(state)
                or choice not in json.loads(row['options'])):
            return False
        if store.db.execute("SELECT 1 FROM tasks WHERE job_id=? AND state='running'", (job['id'],)).fetchone():
            return False
        if choice == 'continue':
            fresh = offer(store, job['id'])
            if fresh['continuation'] != scope.get('continuation') or fresh['estimate'] != scope.get('estimate'):
                return False
        store.db.execute("UPDATE decisions SET state='resolved',choice=?,resolved=? WHERE id=? AND state='pending'", (choice, time.time(), decision_id))
        store.event(job['id'], 'decision_resolved', decision_id, {'owner': owner, 'choice': choice, 'scope': scope})
        if choice == 'continue':
            resume_collection(store, job['id'], decision_id, in_transaction=True)
            for name in ('collect', 'analyze', 'render', 'publish', 'send'):
                store.db.execute("UPDATE tasks SET state='pending',max_attempts=attempts+3,next_attempt=0,error=NULL,finished=NULL WHERE job_id=? AND name=?", (job['id'], name))
            for name in ('collect', 'analyze', 'render', 'publish', 'send', WAITING, FINISHED,
                         'quality.collection.v1', 'quality.analysis.pending.v1', 'adaptive.planning.v2'):
                store.db.execute('DELETE FROM checkpoints WHERE job_id=? AND name=?', (job['id'], name))
            store.db.execute("UPDATE jobs SET phase='collect',status='research',document=NULL,error=NULL,updated=? WHERE id=?", (time.time(), job['id']))
        else:
            put(store, job['id'], FINISHED, {'decision_id': decision_id, 'evidence_digest': digest(evidence),
                                            'generation': state['generation'], 'limitations_accepted': True})
            state.update(status='complete')
            put(store, job['id'], STATE, state)
            put(store, job['id'], VERSION, evidence)
            phase = job['phase']
            # Legacy job reached analyze without the collection gate: consent only
            # schedules its first analysis, not a fabricated completed analysis.
            if phase == 'analyze' and scope['analysis_digest'] is None:
                store.db.execute("UPDATE tasks SET state='pending',max_attempts=attempts+3,next_attempt=0,error=NULL WHERE job_id=? AND name='analyze'", (job['id'],))
                store.db.execute("UPDATE jobs SET status='research',error=NULL WHERE id=?", (job['id'],))
                store.db.execute('DELETE FROM checkpoints WHERE job_id=? AND name=?', (job['id'], WAITING))
                store.event(job['id'], 'quality_decision_consumed', decision_id, {'choice': choice})
                return True
            value = evidence if phase == 'collect' else store.checkpoint(job['id'], 'quality.analysis.pending.v1')
            if phase == 'analyze' and (not value or digest(value) != scope['analysis_digest']):
                raise ValueError('Analysis snapshot changed')
            store._artifact(job['id'], f'checkpoint:{phase}:' + digest(value), value)
            put(store, job['id'], phase, value)
            store.db.execute("UPDATE tasks SET state='done',finished=?,error=NULL WHERE job_id=? AND name=?", (time.time(), job['id'], phase))
            next_phase = 'analyze' if phase == 'collect' else 'render'
            store.db.execute("UPDATE jobs SET phase=?,status='research',error=NULL,updated=? WHERE id=?", (next_phase, time.time(), job['id']))
            store.db.execute('DELETE FROM checkpoints WHERE job_id=? AND name=?', (job['id'], WAITING))
        store.event(job['id'], 'quality_decision_consumed', decision_id, {'choice': choice})
    return True
