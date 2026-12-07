"""Durable local workflow and conservative pilot exposure ledger.

Money is integer USD micro-units. A reservation is exposure, never measured spend.
Only recorded settlement evidence can reduce an ambiguous paid-call reservation.
"""
import hashlib
import json
import os
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import asdict
from uuid import uuid4

SCHEMA_VERSION = 2
PHASES = ('collect', 'analyze', 'render', 'publish', 'send')
PROVIDERS = {'treg': 'treg_micro', 'Codex': 'codex_micro', 'Яндекс': 'yandex_micro'}


class DurablePause(RuntimeError):
    """Requires reconciliation/owner action; never a collection coverage error."""


class BudgetBlocked(DurablePause):
    pass


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def digest(value):
    return hashlib.sha256(encoded(value).encode()).hexdigest()


@contextmanager
def atomic(db):
    if db.in_transaction:
        raise RuntimeError('Nested durable transaction')
    db.execute('BEGIN IMMEDIATE')
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


def connect(path):
    if str(path) != ':memory:':
        from configuration import private_file
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        private_file(path)
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    db.execute('PRAGMA busy_timeout=10000')
    db.execute('PRAGMA journal_mode=WAL')
    db.execute('PRAGMA synchronous=FULL')
    try:
        migrate(db)
    except BaseException:
        db.close()
        raise
    return db


def migrate(db):
    """Atomic, restartable upgrade of the original jobs/controls database."""
    with atomic(db):
        version = db.execute('PRAGMA user_version').fetchone()[0]
        if version > SCHEMA_VERSION:
            raise ValueError('База создана более новой версией приложения.')
        db.execute('CREATE TABLE IF NOT EXISTS schema_migrations(version INTEGER PRIMARY KEY, applied REAL NOT NULL)')
        if version < 1:
            db.execute('''CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, update_id INTEGER UNIQUE NOT NULL, chat INTEGER NOT NULL,
                target TEXT NOT NULL, status TEXT NOT NULL, document TEXT, doc_id TEXT, url TEXT, error TEXT)''')
            db.execute('CREATE TABLE IF NOT EXISTS controls(key TEXT PRIMARY KEY, value INTEGER NOT NULL)')
            db.execute('INSERT INTO schema_migrations VALUES (1, ?)', (time.time(),))
        if version < 2:
            columns = {r['name'] for r in db.execute('PRAGMA table_info(jobs)')}
            for name, spec in [('phase', "TEXT NOT NULL DEFAULT 'collect'"), ('observed', 'TEXT'),
                               ('approval_id', 'TEXT'), ('created', 'REAL'), ('updated', 'REAL')]:
                if name not in columns:
                    db.execute(f'ALTER TABLE jobs ADD COLUMN {name} {spec}')
            statements = [
                '''CREATE TABLE tasks(job_id TEXT NOT NULL REFERENCES jobs(id), name TEXT NOT NULL,
                   state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
                   max_attempts INTEGER NOT NULL DEFAULT 3, next_attempt REAL NOT NULL DEFAULT 0,
                   error TEXT, started REAL, finished REAL, PRIMARY KEY(job_id,name))''',
                '''CREATE TABLE checkpoints(job_id TEXT NOT NULL REFERENCES jobs(id), name TEXT NOT NULL,
                   value TEXT NOT NULL, updated REAL NOT NULL, PRIMARY KEY(job_id,name))''',
                '''CREATE TABLE artifacts(job_id TEXT NOT NULL REFERENCES jobs(id), key TEXT NOT NULL,
                   kind TEXT NOT NULL, content BLOB NOT NULL, sha256 TEXT NOT NULL, metadata TEXT NOT NULL,
                   created REAL NOT NULL, PRIMARY KEY(job_id,key))''',
                '''CREATE TABLE sources(job_id TEXT NOT NULL REFERENCES jobs(id), source_id TEXT NOT NULL,
                   fingerprint TEXT NOT NULL, value TEXT NOT NULL, created REAL NOT NULL,
                   PRIMARY KEY(job_id,source_id), UNIQUE(job_id,fingerprint))''',
                '''CREATE TABLE approvals(id TEXT PRIMARY KEY, snapshot TEXT NOT NULL, source TEXT NOT NULL,
                   created REAL NOT NULL)''',
                '''CREATE TABLE pilot(id INTEGER PRIMARY KEY CHECK(id=1), limits TEXT NOT NULL,
                   frozen INTEGER NOT NULL DEFAULT 0)''',
                '''CREATE TABLE paid_calls(key TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(id),
                   approval_id TEXT NOT NULL REFERENCES approvals(id), provider TEXT NOT NULL,
                   operation TEXT NOT NULL, request_json TEXT NOT NULL, state TEXT NOT NULL,
                   reserve_micro INTEGER NOT NULL CHECK(reserve_micro>=0), actual_micro INTEGER,
                   attempts INTEGER NOT NULL DEFAULT 0, max_attempts INTEGER NOT NULL DEFAULT 2,
                   response_json TEXT, billing TEXT, provider_id TEXT, updated REAL NOT NULL)''',
                '''CREATE TABLE events(seq INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT,
                   kind TEXT NOT NULL, reference TEXT, value TEXT NOT NULL, created REAL NOT NULL)''',
                '''CREATE TABLE decisions(id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(id),
                   owner INTEGER NOT NULL, revision INTEGER NOT NULL, scope TEXT NOT NULL,
                   options TEXT NOT NULL, expires REAL NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
                   choice TEXT, created REAL NOT NULL, resolved REAL, UNIQUE(job_id,revision))''',
                'CREATE INDEX tasks_ready ON tasks(state,next_attempt)',
                'CREATE INDEX calls_budget ON paid_calls(provider,state)',
            ]
            for statement in statements:
                db.execute(statement)
            legacy = db.execute("SELECT id FROM jobs WHERE status!='queued'").fetchall()
            if legacy:
                db.execute("INSERT INTO controls(key,value) VALUES('legacy_billing_hold',?)", (len(legacy),))
                for row in legacy:
                    db.execute('INSERT INTO events(job_id,kind,value,created) VALUES(?,?,?,?)',
                               (row['id'], 'legacy_unjournaled', encoded({'requires_explicit_billing_import': True}), time.time()))
            db.execute("UPDATE jobs SET phase=CASE WHEN url IS NOT NULL THEN 'send' WHEN document IS NOT NULL THEN 'publish' ELSE 'collect' END, created=?, updated=?", (time.time(), time.time()))
            # Old interrupted research had no durable provider journal. Never silently repeat it.
            db.execute("UPDATE jobs SET status='paused', error='Legacy interrupted research: billing reconciliation required' WHERE status='research'")
            db.execute('INSERT INTO schema_migrations VALUES (2, ?)', (time.time(),))
        db.execute(f'PRAGMA user_version={SCHEMA_VERSION}')


class Store:
    def __init__(self, db):
        self.db = db

    def event(self, job, kind, reference=None, value=None):
        self.db.execute('INSERT INTO events(job_id,kind,reference,value,created) VALUES(?,?,?,?,?)',
                        (job, kind, reference, encoded(value), time.time()))

    def _artifact(self, job, key, value, kind='json', metadata=None):
        content = value if isinstance(value, bytes) else encoded(value).encode()
        checksum = hashlib.sha256(content).hexdigest()
        old = self.db.execute('SELECT sha256 FROM artifacts WHERE job_id=? AND key=?', (job, key)).fetchone()
        if old and old['sha256'] != checksum:
            raise ValueError('Артефакт с этим ключом уже содержит другие данные.')
        self.db.execute('INSERT OR IGNORE INTO artifacts VALUES(?,?,?,?,?,?,?)',
                        (job, key, kind, content, checksum, encoded(metadata or {}), time.time()))

    def artifact(self, job, key, value, kind='json', metadata=None):
        with atomic(self.db):
            self._artifact(job, key, value, kind, metadata)

    def read_artifact(self, job, key):
        row = self.db.execute('SELECT * FROM artifacts WHERE job_id=? AND key=?', (job, key)).fetchone()
        if row is None:
            return None
        result = dict(row)
        if hashlib.sha256(result['content']).hexdigest() != result['sha256']:
            raise ValueError('Контрольная сумма артефакта не совпала.')
        result['metadata'] = json.loads(result['metadata'])
        return result

    def sources(self, job):
        return [json.loads(row['value']) for row in self.db.execute(
            'SELECT value FROM sources WHERE job_id=? ORDER BY created,source_id', (job,))]

    def checkpoint(self, job, name):
        row = self.db.execute('SELECT value FROM checkpoints WHERE job_id=? AND name=?', (job, name)).fetchone()
        return json.loads(row['value']) if row else None

    def save_checkpoint(self, job, name, value):
        with atomic(self.db):
            self.db.execute('INSERT INTO checkpoints VALUES(?,?,?,?) ON CONFLICT(job_id,name) DO UPDATE SET value=excluded.value,updated=excluded.updated',
                            (job, name, encoded(value), time.time()))
            self.event(job, 'checkpoint_saved', name)

    def source(self, job, value):
        fingerprint = digest([value['channel'], value['kind'], value['url']])
        with atomic(self.db):
            old = self.db.execute('SELECT * FROM sources WHERE job_id=? AND (source_id=? OR fingerprint=?)',
                                  (job, value['id'], fingerprint)).fetchone()
            if old and (old['fingerprint'] != fingerprint or old['value'] != encoded(value)):
                raise DurablePause('Источник с этим ID уже содержит другие данные; используйте новую ревизию.')
            self.db.execute('INSERT OR IGNORE INTO sources VALUES(?,?,?,?,?)',
                            (job, value['id'], fingerprint, encoded(value), time.time()))

    def ensure_tasks(self, job):
        with atomic(self.db):
            for phase in PHASES:
                self.db.execute('INSERT OR IGNORE INTO tasks(job_id,name) VALUES(?,?)', (job, phase))

    def observed(self, job, today):
        with atomic(self.db):
            self.db.execute('UPDATE jobs SET observed=COALESCE(observed,?), created=COALESCE(created,?), updated=? WHERE id=?',
                            (today, time.time(), time.time(), job))
        return self.db.execute('SELECT observed FROM jobs WHERE id=?', (job,)).fetchone()[0]

    def recover(self):
        """Call once under the bot's exclusive DB process lock, before starting worker."""
        with atomic(self.db):
            for row in self.db.execute("SELECT * FROM paid_calls WHERE state='inflight'").fetchall():
                self.db.execute("UPDATE paid_calls SET state='unknown',billing='process_interrupted',updated=? WHERE key=?", (time.time(), row['key']))
                self.event(row['job_id'], 'call_unknown', row['key'], {'reason': 'process_interrupted'})
            for row in self.db.execute("SELECT * FROM tasks WHERE state='running'").fetchall():
                uncertain = self.db.execute("SELECT 1 FROM paid_calls WHERE job_id=? AND state='unknown'", (row['job_id'],)).fetchone()
                state = 'paused' if uncertain else ('failed' if row['attempts'] >= row['max_attempts'] else 'retry')
                self.db.execute('UPDATE tasks SET state=?,error=? WHERE job_id=? AND name=?',
                                (state, 'process_interrupted', row['job_id'], row['name']))
                status = 'paused' if uncertain else ('failed' if state == 'failed' else ('research' if row['name'] in PHASES[:3] else row['name']))
                self.db.execute('UPDATE jobs SET status=?,error=? WHERE id=?', (status, 'process_interrupted', row['job_id']))
                self.event(row['job_id'], 'task_recovered', row['name'], {'state': state})

    def start_task(self, job, phase):
        with atomic(self.db):
            changed = self.db.execute("""UPDATE tasks SET state='running', attempts=attempts+1, started=?
                WHERE job_id=? AND name=? AND state IN ('pending','retry') AND attempts<max_attempts AND next_attempt<=?
                AND EXISTS(SELECT 1 FROM jobs WHERE jobs.id=tasks.job_id AND jobs.phase=tasks.name
                           AND jobs.status IN ('queued','research','publish','send'))""",
                (time.time(), job, phase, time.time())).rowcount
            if changed:
                self.db.execute('UPDATE jobs SET phase=?,status=?,updated=?,error=NULL WHERE id=?',
                                (phase, 'research' if phase in PHASES[:3] else phase, time.time(), job))
                self.event(job, 'task_started', phase)
            return bool(changed)

    def complete_task(self, job, phase, value, **fields):
        allowed = {'document', 'url', 'doc_id'}
        if not fields.keys() <= allowed:
            raise ValueError('Invalid checkpoint fields')
        with atomic(self.db):
            task = self.db.execute('SELECT state FROM tasks WHERE job_id=? AND name=?', (job, phase)).fetchone()
            if not task or task['state'] != 'running':
                raise ValueError('Task is not running')
            key = f'checkpoint:{phase}'
            old = self.db.execute('SELECT sha256 FROM artifacts WHERE job_id=? AND key=?', (job, key)).fetchone()
            if old and old['sha256'] != digest(value):
                key += ':' + digest(value)
            self._artifact(job, key, value)
            self.db.execute('INSERT INTO checkpoints VALUES(?,?,?,?) ON CONFLICT(job_id,name) DO UPDATE SET value=excluded.value,updated=excluded.updated',
                            (job, phase, encoded(value), time.time()))
            self.db.execute("UPDATE tasks SET state='done',finished=?,error=NULL WHERE job_id=? AND name=?", (time.time(), job, phase))
            index = PHASES.index(phase)
            next_phase = PHASES[index + 1] if index + 1 < len(PHASES) else phase
            status = 'done' if phase == 'send' else ('research' if next_phase in PHASES[:3] else next_phase)
            self.db.execute('UPDATE jobs SET phase=?,status=?,updated=?,error=NULL WHERE id=?', (next_phase, status, time.time(), job))
            for key, field in fields.items():
                self.db.execute(f'UPDATE jobs SET {key}=? WHERE id=?', (field, job))
            self.event(job, 'task_completed', phase)

    def fail_task(self, job, phase, reason, *, retry=False, pause=False, retry_after=0):
        with atomic(self.db):
            task = self.db.execute('SELECT * FROM tasks WHERE job_id=? AND name=?', (job, phase)).fetchone()
            state = 'paused' if pause else ('retry' if retry and task['attempts'] < task['max_attempts'] else 'failed')
            delay = max(retry_after, min(2 ** task['attempts'], 60))
            self.db.execute('UPDATE tasks SET state=?,error=?,next_attempt=? WHERE job_id=? AND name=?',
                            (state, reason, time.time() + delay, job, phase))
            status = 'paused' if pause else ('failed' if state == 'failed' else ('research' if phase in PHASES[:3] else phase))
            self.db.execute('UPDATE jobs SET status=?,error=?,updated=? WHERE id=?', (status, reason, time.time(), job))
            self.event(job, 'task_failed', phase, {'state': state, 'reason': reason})
            return state

    def retry_publication(self, job, update_id=None):
        with atomic(self.db):
            if update_id is not None:
                if not self.db.execute('INSERT OR IGNORE INTO controls(key,value) VALUES(?,?)',
                                       ('retry_update:' + str(update_id), int(time.time()))).rowcount:
                    return False
            row = self.db.execute('SELECT * FROM jobs WHERE id=?', (job,)).fetchone()
            if (not row or row['status'] not in {'failed', 'paused'} or not row['document']
                    or row['phase'] not in {'publish', 'send'}
                    or self.db.execute("SELECT 1 FROM decisions WHERE job_id=? AND state='pending'", (job,)).fetchone()):
                return False
            phase = 'send' if row['url'] else 'publish'
            self.db.execute("UPDATE tasks SET state='pending',attempts=0,next_attempt=0,error=NULL WHERE job_id=? AND name=?", (job, phase))
            self.db.execute('UPDATE jobs SET status=?,phase=?,error=NULL WHERE id=?', (phase, phase, job))
            self.event(job, 'manual_redelivery', phase, {'update_id': update_id})
            return True

    def resume_reconciled(self, job):
        """Explicit operator recovery after recorded proof of non-execution/usage.

        Never accepts an unresolved transport outcome or an open owner decision.
        Task and paid-call attempt bounds are retained.
        """
        with atomic(self.db):
            row = self.db.execute('SELECT * FROM jobs WHERE id=?', (job,)).fetchone()
            if (not row or row['status'] != 'paused'
                    or self.db.execute("SELECT 1 FROM paid_calls WHERE job_id=? AND state='unknown'", (job,)).fetchone()
                    or self.db.execute("SELECT 1 FROM decisions WHERE job_id=? AND state='pending'", (job,)).fetchone()
                    or not self.db.execute("SELECT 1 FROM events WHERE job_id=? AND kind='call_reconciled'", (job,)).fetchone()):
                return False
            changed = self.db.execute("UPDATE tasks SET state='retry',next_attempt=0,error=NULL WHERE job_id=? AND name=? AND state='paused' AND attempts<max_attempts", (job, row['phase'])).rowcount
            if not changed:
                return False
            self.db.execute('UPDATE jobs SET status=?,error=NULL WHERE id=?',
                            ('research' if row['phase'] in PHASES[:3] else row['phase'], job))
            self.event(job, 'reconciled_resume', row['phase'])
            return True

    def register_budget(self, budget, job):
        snapshot = asdict(budget)
        limits = {key: value for key, value in snapshot.items() if key != 'approval_id'}
        with atomic(self.db):
            amendment = self.db.execute("SELECT value FROM events WHERE kind='budget_amended' ORDER BY seq DESC LIMIT 1").fetchone()
            if amendment and json.loads(amendment['value'])['budget']['approval_id'] != budget.approval_id:
                raise BudgetBlocked('Согласие заменено явным operator amendment; старый ID не действует.')
            bound = self.db.execute('SELECT approval_id FROM jobs WHERE id=?', (job,)).fetchone()
            if amendment and bound and bound['approval_id'] and bound['approval_id'] != budget.approval_id:
                raise BudgetBlocked('Старое задание нельзя переносить в новое согласие.')
            old = self.db.execute('SELECT snapshot FROM approvals WHERE id=?', (budget.approval_id,)).fetchone()
            if old and old['snapshot'] != encoded(snapshot):
                raise BudgetBlocked('Согласие с этим ID уже сохранено с другими лимитами.')
            pilot = self.db.execute('SELECT limits FROM pilot WHERE id=1').fetchone()
            if pilot and pilot['limits'] != encoded(limits):
                raise BudgetBlocked('Изменение бюджета требует явной сверки пилота; автоматический сброс запрещён.')
            self.db.execute('INSERT OR IGNORE INTO pilot(id,limits) VALUES(1,?)', (encoded(limits),))
            self.db.execute('INSERT OR IGNORE INTO approvals VALUES(?,?,?,?)', (budget.approval_id, encoded(snapshot), 'explicit_local_configuration', time.time()))
            self.db.execute('UPDATE jobs SET approval_id=? WHERE id=?', (budget.approval_id, job))
            self.event(job, 'budget_checked', budget.approval_id)

    def usage(self):
        result = {}
        for provider in PROVIDERS:
            rows = self.db.execute('SELECT actual_micro,reserve_micro,state FROM paid_calls WHERE provider=?', (provider,)).fetchall()
            confirmed = sum(r['actual_micro'] or 0 for r in rows)
            held = sum(r['reserve_micro'] for r in rows if r['actual_micro'] is None)
            result[provider] = {'confirmed_micro': confirmed, 'reserved_unsettled_micro': held,
                                'exposure_micro': confirmed + held,
                                'unknown_outcomes': sum(r['state'] == 'unknown' for r in rows)}
        return result

    def import_legacy_billing(self, budget, confirmed_micro, held_micro, proof):
        """Operator-only aggregate import backed by billing/reconciliation evidence.

        Explicit zero means the operator has checked that provider, never a default.
        Unknown usage stays held; lost legacy research remains paused (no invented raw data).
        """
        if (not isinstance(proof, str) or not proof.strip()
                or set(confirmed_micro) != set(PROVIDERS) or set(held_micro) != set(PROVIDERS)
                or any(type(v) is not int or v < 0 for v in [*confirmed_micro.values(), *held_micro.values()])):
            raise ValueError('Нужны доказательство сверки и явные суммы/резервы каждого провайдера.')
        legacy = self.db.execute("SELECT job_id FROM events WHERE kind='legacy_unjournaled' ORDER BY seq LIMIT 1").fetchone()
        if not legacy:
            raise ValueError('Нет legacy-заданий для сверки.')
        self.register_budget(budget, legacy['job_id'])
        with atomic(self.db):
            hold = self.db.execute("SELECT value FROM controls WHERE key='legacy_billing_hold'").fetchone()
            if not hold or hold['value'] == 0:
                raise ValueError('Legacy-сверка уже сохранена.')
            for provider in PROVIDERS:
                for kind, amount in [('confirmed', confirmed_micro[provider]), ('held', held_micro[provider])]:
                    if amount:
                        self.db.execute('''INSERT INTO paid_calls(key,job_id,approval_id,provider,operation,
                            request_json,state,reserve_micro,actual_micro,billing,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?)''',
                            (digest(['legacy-import', provider, kind]), legacy['job_id'], budget.approval_id, provider,
                             'legacy.billing_import', '{}', 'response' if kind == 'confirmed' else 'unknown', amount,
                             amount if kind == 'confirmed' else None, proof, time.time()))
            self.db.execute("UPDATE controls SET value=0 WHERE key='legacy_billing_hold'")
            usage = self.usage()
            limits = json.loads(self.db.execute('SELECT limits FROM pilot WHERE id=1').fetchone()[0])
            if (sum(row['exposure_micro'] for row in usage.values()) > limits['total_micro']
                    or any(usage[provider]['exposure_micro'] > limits[field] for provider, field in PROVIDERS.items())):
                self.db.execute('UPDATE pilot SET frozen=1 WHERE id=1')
            self.event(legacy['job_id'], 'legacy_billing_imported', value={
                'proof': proof, 'confirmed_micro': confirmed_micro, 'held_micro': held_micro})

    def reserve(self, job, approval, provider, operation, payload, reserve_micro):
        if provider not in PROVIDERS or type(reserve_micro) is not int or reserve_micro < 0:
            raise ValueError('Invalid provider reservation')
        if reserve_micro == 0:
            from dataclasses import asdict
            from configuration import model_call_policy
            policy = model_call_policy()
            if (provider != 'Codex' or policy.billing_mode != 'chatgpt_subscription'
                    or not isinstance(payload, dict) or payload.get('call_policy') != asdict(policy)):
                raise ValueError('Zero reservation requires the configured subscription policy')
        key = digest(['paid-v1', job, provider, operation, payload])
        with atomic(self.db):
            legacy = self.db.execute("SELECT value FROM controls WHERE key='legacy_billing_hold'").fetchone()
            if legacy and legacy['value']:
                raise BudgetBlocked('Старая база не содержит журнала расходов: требуется явная сверка legacy-биллинга.')
            row = self.db.execute('SELECT * FROM paid_calls WHERE key=?', (key,)).fetchone()
            if row and row['state'] == 'response':
                return row
            if row and row['state'] not in {'reserved', 'retryable'}:
                raise DurablePause('Исход платного вызова неизвестен; требуется сверка, повтор запрещён.')
            if row and row['state'] == 'reserved':
                return row
            policy = payload.get('call_policy') if isinstance(payload, dict) and provider == 'Codex' else None
            if policy and not row:
                count = self.db.execute("SELECT COUNT(*) FROM paid_calls WHERE provider='Codex'").fetchone()[0]
                if count >= policy['max_calls']:
                    raise BudgetBlocked('Лимит количества вызовов Codex пилота исчерпан.')
            pilot = self.db.execute('SELECT * FROM pilot WHERE id=1').fetchone()
            if not pilot or pilot['frozen']:
                raise BudgetBlocked('Пилот не согласован или остановлен после превышения оценки.')
            limits = json.loads(pilot['limits'])
            usage = self.usage()
            if (usage[provider]['exposure_micro'] + reserve_micro > limits[PROVIDERS[provider]]
                    or sum(r['exposure_micro'] for r in usage.values()) + reserve_micro > limits['total_micro']):
                raise BudgetBlocked('Общий резерв/подтверждённый расход пилота исчерпал согласованный лимит.')
            if row:
                if row['attempts'] >= row['max_attempts']:
                    raise DurablePause('Число попыток платного вызова исчерпано.')
                self.db.execute("UPDATE paid_calls SET state='reserved',reserve_micro=?,actual_micro=NULL,billing=NULL,updated=? WHERE key=?", (reserve_micro, time.time(), key))
            else:
                self.db.execute('''INSERT INTO paid_calls(key,job_id,approval_id,provider,operation,request_json,state,reserve_micro,updated)
                    VALUES(?,?,?,?,?,?,'reserved',?,?)''', (key, job, approval, provider, operation, encoded(payload), reserve_micro, time.time()))
            self.event(job, 'call_reserved', key, {'reserve_micro': reserve_micro, 'provider': provider, 'estimate_is_not_hard_cap': True})
            return self.db.execute('SELECT * FROM paid_calls WHERE key=?', (key,)).fetchone()

    def begin_call(self, key):
        with atomic(self.db):
            changed = self.db.execute("UPDATE paid_calls SET state='inflight',attempts=attempts+1,updated=? WHERE key=? AND state='reserved' AND attempts<max_attempts", (time.time(), key)).rowcount
            if not changed:
                raise DurablePause('Вызов уже выполнялся; повтор запрещён.')
            row = self.db.execute('SELECT job_id FROM paid_calls WHERE key=?', (key,)).fetchone()
            self.event(row['job_id'], 'call_started', key)

    def unknown(self, key, reason='transport_or_execution_failure'):
        with atomic(self.db):
            self.db.execute("UPDATE paid_calls SET state='unknown',billing=?,updated=? WHERE key=? AND state='inflight'", (reason, time.time(), key))
            row = self.db.execute('SELECT job_id FROM paid_calls WHERE key=?', (key,)).fetchone()
            self.event(row['job_id'], 'call_unknown', key, {'reason': reason})

    def response(self, key, response, actual_micro=None, provider_id=None, proof='response_cost_header'):
        if actual_micro is not None and (type(actual_micro) is not int or actual_micro < 0):
            raise ValueError('Invalid settlement')
        with atomic(self.db):
            row = self.db.execute('SELECT * FROM paid_calls WHERE key=?', (key,)).fetchone()
            if row['state'] != 'inflight':
                raise ValueError('Call is not inflight')
            self._artifact(row['job_id'], 'raw-call:' + key, response, metadata={'provider': row['provider'], 'operation': row['operation']})
            self.db.execute("UPDATE paid_calls SET state='response',response_json=?,actual_micro=?,billing=?,provider_id=?,updated=? WHERE key=?",
                            (encoded(response), actual_micro, proof if actual_micro is not None else 'unsettled_usage', provider_id, time.time(), key))
            if actual_micro is not None and actual_micro > row['reserve_micro']:
                self.db.execute('UPDATE pilot SET frozen=1 WHERE id=1')
            self.event(row['job_id'], 'call_response', key, {'actual_micro': actual_micro, 'reserve_micro': row['reserve_micro'], 'proof': proof if actual_micro is not None else 'unsettled_usage'})

    def reconcile(self, key, *, proof, actual_micro=None, not_executed=False):
        """Operator/provider receipt, never invoked automatically after a timeout.

        Billing-only reconciliation does not invent a lost response or authorize rerun.
        Proven non-execution permits at most one additional attempt with the same key.
        """
        if not isinstance(proof, str) or not proof.strip() or (not_executed and actual_micro is not None):
            raise ValueError('Нужно отдельное подтверждение исхода вызова.')
        if not not_executed and (type(actual_micro) is not int or actual_micro < 0):
            raise ValueError('Нужно подтверждённое списание.')
        with atomic(self.db):
            row = self.db.execute('SELECT * FROM paid_calls WHERE key=?', (key,)).fetchone()
            if not row or row['state'] not in {'unknown', 'response'} or row['actual_micro'] is not None:
                raise ValueError('Вызов не требует сверки.')
            if not_executed and row['state'] != 'unknown':
                raise ValueError('Полученный ответ нельзя объявить невыполненным.')
            self.db.execute('UPDATE paid_calls SET state=?,actual_micro=?,reserve_micro=?,billing=?,updated=? WHERE key=?',
                            ('retryable' if not_executed else row['state'], 0 if not_executed else actual_micro,
                             0 if not_executed else row['reserve_micro'], proof, time.time(), key))
            if actual_micro is not None and actual_micro > row['reserve_micro']:
                self.db.execute('UPDATE pilot SET frozen=1 WHERE id=1')
            self.event(row['job_id'], 'call_reconciled', key, {'proof': proof, 'actual_micro': actual_micro, 'not_executed': not_executed})

    def restore_subscription_capture(self, key, artifact_key, *, proof):
        """Account for an operator-verified terminated local subscription attempt.

        Its captured bytes are explicitly incomplete, never a valid analysis.
        Quota usage stays unmeasured; neither USD settlement nor non-execution
        is invented. A subsequent configured attempt consumes a new call slot.
        """
        if not isinstance(proof, str) or not proof.strip():
            raise ValueError('Local execution closure proof required')
        with atomic(self.db):
            row = self.db.execute('SELECT * FROM paid_calls WHERE key=?', (key,)).fetchone()
            if (not row or row['provider'] != 'Codex' or row['state'] != 'unknown'
                    or row['reserve_micro'] != 0
                    or json.loads(row['request_json']).get('call_policy', {}).get('billing_mode') != 'chatgpt_subscription'
                    or not artifact_key.startswith('model-output:' + key + ':')):
                raise ValueError('Only the captured zero-cash subscription attempt can be closed')
            artifact = self.read_artifact(row['job_id'], artifact_key)
            if not artifact or artifact['kind'] != 'model-output':
                raise ValueError('Recorded model capture required')
            text = json.loads(artifact['content'].decode('utf-8'))
            if not isinstance(text, str):
                raise ValueError('Recorded model text required')
            response = {'text': text,
                        'execution': {'complete': False, 'reason': 'local_process_terminated',
                                      'quota_usage': 'unknown', 'capture': artifact_key}}
            self._artifact(row['job_id'], 'raw-call:' + key, response,
                           metadata={'provider': 'Codex', 'operator_proof': proof, 'incomplete_capture': True})
            self.db.execute("UPDATE paid_calls SET state='response',response_json=?,billing=?,updated=? WHERE key=?",
                            (encoded(response), proof, time.time(), key))
            self.event(row['job_id'], 'call_reconciled', key,
                       {'proof': proof, 'actual_micro': None, 'not_executed': False,
                        'execution_complete': False, 'quota_usage': 'unknown', 'capture': artifact_key})

    def restore_treg_response(self, key, replay, *, proof):
        """Restore an operator-verified idempotent receipt without a provider call.

        Settle the original charge, not the replay's zero fee. Preserve the
        original request, attempt count, approvals and all task bounds.
        """
        if not isinstance(replay, dict) or not isinstance(replay.get('headers'), dict):
            raise ValueError('Verified idempotent receipt required')
        headers = replay['headers']
        original = headers.get('X-Treg-Original-Cost-Micro', '')
        provider_id = headers.get('X-Treg-Call-Id', '')
        if (not isinstance(proof, str) or not proof.strip() or replay.get('key') != key
                or replay.get('status') != 200 or headers.get('X-Treg-Idempotent-Replay') != 'true'
                or headers.get('X-Treg-Cost-Micro') != '0' or not isinstance(replay.get('body'), dict)
                or not isinstance(original, str) or not original.isascii() or not original.isdigit()
                or not isinstance(provider_id, str) or not provider_id.isalnum()):
            raise ValueError('Verified idempotent receipt with original charge required')
        actual = int(original)
        response = {'body': replay['body'], 'headers': {'X-Treg-Cost-Micro': original,
                                                       'X-Treg-Call-Id': provider_id}}
        with atomic(self.db):
            row = self.db.execute('SELECT * FROM paid_calls WHERE key=?', (key,)).fetchone()
            if not row or row['provider'] != 'treg' or row['state'] != 'unknown':
                raise ValueError('Only an unknown treg call can be restored')
            self._artifact(row['job_id'], 'recovery-receipt:' + key, replay,
                           metadata={'proof': proof, 'kind': 'original_idempotent_response'})
            self._artifact(row['job_id'], 'raw-call:' + key, response,
                           metadata={'provider': 'treg', 'operation': row['operation'], 'recovered': True})
            self.db.execute("UPDATE paid_calls SET state='response',response_json=?,actual_micro=?,billing=?,provider_id=?,updated=? WHERE key=?",
                            (encoded(response), actual, proof, provider_id, time.time(), key))
            if actual > row['reserve_micro']:
                self.db.execute('UPDATE pilot SET frozen=1 WHERE id=1')
            self.event(row['job_id'], 'call_reconciled', key,
                       {'proof': proof, 'actual_micro': actual, 'not_executed': False})
            self.event(row['job_id'], 'call_response_recovered', key,
                       {'provider_id': provider_id, 'actual_micro': actual, 'no_new_provider_call': True})

    def request_decision(self, job, owner, scope, options, expires):
        if not options or len(set(options)) != len(options) or expires <= time.time():
            raise ValueError('Invalid decision scope')
        with atomic(self.db):
            row = self.db.execute('SELECT chat FROM jobs WHERE id=?', (job,)).fetchone()
            if not row or row['chat'] != owner:
                raise ValueError('Unauthorized decision owner')
            if self.db.execute("SELECT 1 FROM tasks WHERE job_id=? AND state='running'", (job,)).fetchone():
                raise ValueError('Decisions must be requested at a durable phase boundary')
            revision = self.db.execute('SELECT COALESCE(MAX(revision),0)+1 FROM decisions WHERE job_id=?', (job,)).fetchone()[0]
            self.db.execute("UPDATE decisions SET state='superseded' WHERE job_id=? AND state='pending'", (job,))
            decision = uuid4().hex
            self.db.execute('INSERT INTO decisions(id,job_id,owner,revision,scope,options,expires,created) VALUES(?,?,?,?,?,?,?,?)',
                            (decision, job, owner, revision, encoded(scope), encoded(options), expires, time.time()))
            self.db.execute("UPDATE jobs SET status='paused' WHERE id=?", (job,))
            self.event(job, 'decision_requested', decision, {'revision': revision, 'scope': scope})
            return decision, revision

    def resolve_decision(self, decision, owner, revision, choice):
        with atomic(self.db):
            row = self.db.execute('SELECT * FROM decisions WHERE id=?', (decision,)).fetchone()
            if (not row or row['owner'] != owner or row['revision'] != revision or row['state'] != 'pending'
                    or row['expires'] <= time.time() or choice not in json.loads(row['options'])):
                return False
            self.db.execute("UPDATE decisions SET state='resolved',choice=?,resolved=? WHERE id=?", (choice, time.time(), decision))
            self.event(row['job_id'], 'decision_resolved', decision, {'owner': owner, 'choice': choice, 'scope': json.loads(row['scope'])})
            # A decision alone must not restart paid collection or expand the pilot.
            return True


class PaidSession:
    def __init__(self, store, job, budget):
        self.store, self.job, self.budget = store, job, budget
        store.register_budget(budget, job)

    def run_model(self, operation, payload, invoke):
        """Multi-pass Codex policy; unknown actuals continue to hold each reserve.

        The single-worker lock serializes admission. The ordinary atomic ledger
        remains the authoritative exposure gate, including concurrent sessions.
        """
        from dataclasses import asdict
        from configuration import model_call_policy
        policy = model_call_policy(self.budget)
        snapshot = asdict(policy)
        with atomic(self.store.db):
            amendment = self.store.db.execute("SELECT kind,value FROM events WHERE kind IN ('budget_amended','model_policy_registered') ORDER BY seq DESC LIMIT 1").fetchone()
            if amendment and json.loads(amendment['value'])['policy'] != snapshot:
                raise BudgetBlocked('Политика не соответствует сохранённому operator approval.')
            if not amendment:
                self.store.event(self.job, 'model_policy_registered', value={'policy':snapshot})
        old = self.store.checkpoint(self.job, 'codex-call-policy.v1')
        if old and old != snapshot:
            raise BudgetBlocked('Per-call политика задания изменилась; нужна явная сверка.')
        if not old:
            self.store.save_checkpoint(self.job, 'codex-call-policy.v1', snapshot)
        payload = {**payload, 'call_policy': snapshot}
        key = digest(['paid-v1', self.job, 'Codex', operation, payload])
        cached = self.store.db.execute('SELECT state FROM paid_calls WHERE key=?', (key,)).fetchone()
        count = self.store.db.execute("SELECT COUNT(*) FROM paid_calls WHERE provider='Codex'").fetchone()[0]
        if not cached and count >= policy.max_calls:
            raise BudgetBlocked('Лимит количества вызовов Codex пилота исчерпан.')
        return self.run('Codex', operation, payload, policy.reserve_micro, invoke)

    def run(self, provider, operation, payload, reserve_micro, invoke):
        # Recheck local approval on every attempt/replay; revocation takes effect immediately.
        from configuration import require_paid
        if require_paid(provider) != self.budget:
            raise BudgetBlocked('Согласие изменено во время задания.')
        row = self.store.reserve(self.job, self.budget.approval_id, provider, operation, payload, reserve_micro)
        if row['state'] == 'response':
            return json.loads(row['response_json'])
        self.store.begin_call(row['key'])
        from http_api import response_observer
        observer_token = response_observer.set(lambda data, headers, status:
            self.store.artifact(self.job, f"wire:{row['key']}:{row['attempts'] + 1}", data,
                                kind='http-response', metadata={'headers': headers, 'status': status,
                                                                'truncated': len(data) > 5_000_000}))
        try:
            response = invoke(row['key'])
            actual, call_id = None, None
            if provider == 'treg':
                headers = response.get('headers', {})
                value = headers.get('X-Treg-Cost-Micro', '')
                if isinstance(value, str) and value.isascii() and value.isdigit():
                    actual = int(value)
                call_id = headers.get('X-Treg-Call-Id')
            self.store.response(row['key'], response, actual, call_id)
            return response
        except Exception as exc:
            self.store.unknown(row['key'])
            raise DurablePause('Платный вызов прерван; резерв сохранён, автоматический повтор запрещён.') from exc
        finally:
            response_observer.reset(observer_token)
