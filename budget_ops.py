"""Explicit stopped-runtime cumulative budget amendments; no external calls.

Never resets accounting, old approvals, holds, call count or a frozen pilot.
A fail-closed gate spans the SQLite commit and atomic private config replacement.
"""
from contextlib import closing
from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import re
import time

from configuration import private_file, parse_env, pilot_budget, model_call_policy
from durable import Store, atomic, digest, encoded
from ops_support import exclusive, safe_path, write_private, read_db, sha, private_dir

FIELDS = frozenset({'REA_PILOT_BUDGET_APPROVED', 'REA_PILOT_APPROVAL_ID', 'REA_COST_REVIEWED',
    'REA_PILOT_BUDGET_USD', 'TREG_BUDGET_USD', 'REA_CODEX_ALLOWANCE_USD', 'REA_YANDEX_ALLOWANCE_USD',
    'REA_CODEX_POLICY_ID', 'REA_CODEX_CALL_RESERVE_USD', 'REA_CODEX_MAX_CALLS', 'REA_CODEX_UNKNOWN_ACTUAL_ACK'})
ACKS = ('owner_approved_exact_cumulative_limits', 'prices_and_model_policy_reviewed',
        'all_existing_costs_and_holds_remain', 'no_automatic_paid_replay')


def proposal_template(root, path):
    root, path = safe_path(root), safe_path(path)
    with exclusive(root/'operation.lock'), exclusive(root/'supervisor.lock'):
        if path.exists(): raise ValueError('proposal_file_exists')
        private_file(root/'.env')
        values = parse_env((root/'.env').read_text())
        write_private(path, {k:values.get(k,'') for k in sorted(FIELDS)})
    return {'proposal_template':str(path),'budget_changed':False,'network_requests':0,
            'next':'Edit exact new cumulative limits and new approval ID locally; then budget-preview.'}


def read_private(path):
    private_file(path)
    if Path(path).stat().st_size > 64*1024: raise ValueError('budget_file_too_large')
    return json.loads(Path(path).read_text())


def config_matches_ledger(root):
    """Read-only activation gate; first approved setup has no ledger yet."""
    with closing(read_db(root/'data/jobs.sqlite3')) as db:
        pilot = db.execute('SELECT limits,frozen FROM pilot WHERE id=1').fetchone()
        if not pilot: return True
        try:
            values = parse_env((root/'.env').read_text())
            budget = asdict(pilot_budget(values))
            if pilot[1] or json.loads(pilot[0]) != {k:v for k,v in budget.items() if k != 'approval_id'}: return False
            approved = db.execute('SELECT snapshot FROM approvals WHERE id=?',(budget['approval_id'],)).fetchone()
            if not approved or json.loads(approved[0]) != budget: return False
            registered = db.execute("SELECT kind,value FROM events WHERE kind IN ('budget_amended','model_policy_registered') ORDER BY seq DESC LIMIT 1").fetchone()
            if registered:
                saved = json.loads(registered[1])
                if saved['policy'] != asdict(model_call_policy(environ=values)): return False
                if registered[0] == 'budget_amended' and saved['budget'] != budget: return False
        except (ValueError,KeyError,TypeError): return False
    return True


def database_sha(root, undo=None, proof_sha=None):
    # Logical fingerprint includes committed WAL data, schema, all rows and BLOB
    # content digests, independent of SQLite backup header/page bookkeeping.
    h = hashlib.sha256()
    with closing(read_db(root/'data/jobs.sqlite3')) as db:
        tables = db.execute("SELECT name,sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name").fetchall()
        for name, sql in tables:
            if not re.fullmatch(r'[a-z_]+', name): raise ValueError('unexpected_database_table')
            h.update(encoded([name, sql]).encode())
            cursor = db.execute('SELECT * FROM '+name+' ORDER BY rowid')
            names = [d[0] for d in cursor.description]
            for row in cursor:
                values = dict(zip(names, row))
                if undo:
                    if name == 'approvals' and values['id'] == undo['budget']['approval_id']: continue
                    if name == 'events' and values['kind'] == 'budget_amended' and values['reference'] == proof_sha: continue
                    if name == 'pilot': values['limits'] = encoded({k:v for k,v in undo['old_budget'].items() if k != 'approval_id'})
                cells = [[k, {'blob_sha256':hashlib.sha256(v).hexdigest(),'length':len(v)} if isinstance(v,bytes) else v] for k,v in values.items()]
                h.update(encoded(cells).encode())
    return h.hexdigest()


def snapshot(root, proposal):
    private_file(root/'.env')
    values = parse_env((root/'.env').read_text())
    if not re.fullmatch(r'[1-9][0-9]*', values.get('TELEGRAM_OWNER_ID', '')):
        raise ValueError('configured_owner_required')
    if not isinstance(proposal, dict) or set(proposal) != FIELDS or any(type(v) is not str for v in proposal.values()):
        raise ValueError('exact_budget_proposal_fields_required')
    # Same parser as runtime: prohibit shell syntax/control chars/unknown fields.
    rendered = ''.join(k+'='+json.dumps(v)+'\n' for k,v in proposal.items())
    if parse_env(rendered) != proposal: raise ValueError('invalid_budget_proposal')
    old = pilot_budget(values)
    current_policy = model_call_policy(old, values)
    new = pilot_budget({**values, **proposal})
    policy = model_call_policy(new, {**values, **proposal})
    old_limits, new_limits = [dict(total_micro=b.total_micro, treg_micro=b.treg_micro,
        codex_micro=b.codex_micro, yandex_micro=b.yandex_micro) for b in (old, new)]
    if (old.approval_id == new.approval_id or new.total_micro <= old.total_micro
            or any(new_limits[k] < v for k,v in old_limits.items())
            or policy.max_calls < current_policy.max_calls):
        raise ValueError('new_id_and_monotonic_cumulative_limits_required')
    with closing(read_db(root/'data/jobs.sqlite3')) as db:
        db.row_factory = __import__('sqlite3').Row
        if db.execute("SELECT 1 FROM jobs WHERE status NOT IN ('done','failed')").fetchone():
            raise ValueError('finish_or_reconcile_pending_jobs_first')
        if db.execute("SELECT 1 FROM tasks WHERE state='running'").fetchone() or db.execute("SELECT 1 FROM decisions WHERE state='pending'").fetchone():
            raise ValueError('pending_work_blocks_budget_change')
        if db.execute("SELECT 1 FROM paid_calls WHERE state IN ('unknown','inflight','reserved','retryable')").fetchone():
            raise ValueError('unknown_execution_requires_reconciliation')
        legacy = db.execute("SELECT value FROM controls WHERE key='legacy_billing_hold'").fetchone()
        if legacy and legacy[0]: raise ValueError('legacy_billing_requires_reconciliation')
        pilot = db.execute('SELECT * FROM pilot WHERE id=1').fetchone()
        if not pilot or pilot['frozen']: raise ValueError('pilot_absent_or_frozen')
        if json.loads(pilot['limits']) != old_limits: raise ValueError('current_configuration_differs_from_ledger')
        approval = db.execute('SELECT snapshot FROM approvals WHERE id=?', (old.approval_id,)).fetchone()
        if not approval or json.loads(approval[0]) != asdict(old): raise ValueError('current_approval_not_registered')
        registered = db.execute("SELECT value FROM events WHERE kind IN ('budget_amended','model_policy_registered') ORDER BY seq DESC LIMIT 1").fetchone()
        if registered and json.loads(registered[0])['policy'] != asdict(current_policy):
            raise ValueError('current_policy_differs_from_ledger')
        if db.execute('SELECT 1 FROM approvals WHERE id=?', (new.approval_id,)).fetchone(): raise ValueError('new_approval_id_already_used')
        calls = db.execute("SELECT COUNT(*) FROM paid_calls WHERE provider='Codex'").fetchone()[0]
        if policy.max_calls < calls+2: raise ValueError('at_least_two_new_model_slots_required')
        usage = Store(db).usage()
    return {'schema': 'rea.budget-review.v1', 'owner': int(values['TELEGRAM_OWNER_ID']),
        'database_sha': database_sha(root), 'config_sha': sha(root/'.env'), 'proposal': proposal,
        'old_budget': asdict(old), 'budget': asdict(new), 'policy': asdict(policy), 'model_calls_used': calls,
        'usage_preserved': usage, 'additional_limits_micro': {k: new_limits[k]-v for k,v in old_limits.items()},
        'expires': int(time.time())+86400}


def amendment(root, proof_file, proposal_file=None, *, apply=False):
    root, proof_file = safe_path(root), safe_path(proof_file)
    gate_file = root/'budget-change-required.json'
    with exclusive(root/'operation.lock'), exclusive(root/'supervisor.lock'), exclusive(root/'data/jobs.sqlite3.lock'):
        if (root/'recovery-required.json').exists(): raise ValueError('recovery_review_required_first')
        if not apply:
            if gate_file.exists(): raise ValueError('budget_change_incomplete')
            if proof_file.exists(): raise ValueError('review_file_exists')
            scope = snapshot(root, read_private(safe_path(proposal_file)))
            scope['review_id'] = __import__('uuid').uuid4().hex
            private_dir(root/'data/budget-previews')
            write_private(root/'data/budget-previews'/(scope['review_id']+'.json'), scope)
            write_private(proof_file, {**scope, **{k:'no' for k in ACKS}, 'proof_reference':''})
            return {'review_template':str(proof_file), 'preview':scope, 'budget_changed':False, 'network_requests':0}
        proof = read_private(proof_file)
        review_id = proof.get('review_id', '')
        if not isinstance(review_id,str) or not re.fullmatch(r'[a-f0-9]{32}', review_id): raise ValueError('invalid_review_id')
        original = read_private(root/'data/budget-previews'/(review_id+'.json'))
        if any(proof.get(k) != v for k,v in original.items()): raise ValueError('modified_budget_review')
        if (any(proof.get(k) != 'yes' for k in ACKS) or not isinstance(proof.get('proof_reference'), str)
                or not 1 <= len(proof['proof_reference'].strip()) <= 1000
                or (not gate_file.exists() and proof.get('expires',0) <= time.time())):
            raise ValueError('explicit_owner_review_required')
        ident = digest(proof)
        if gate_file.exists():
            gate = read_private(gate_file)
            if gate.get('proof_sha') != ident: raise ValueError('different_incomplete_budget_change')
            # A committed amendment can finish its config replacement, retaining
            # the gate if anything changed after the interrupted application.
            with closing(read_db(root/'data/jobs.sqlite3')) as db:
                event = db.execute("SELECT value FROM events WHERE kind='budget_amended' ORDER BY seq DESC LIMIT 1").fetchone()
            committed = bool(event and json.loads(event[0]).get('proof_sha') == ident)
            fingerprint = database_sha(root, undo=proof, proof_sha=ident) if committed else database_sha(root)
            if fingerprint != proof['database_sha']: raise ValueError('database_changed_during_budget_change')
        else:
            fresh = snapshot(root, proof.get('proposal'))
            fresh['expires'] = proof['expires']
            fresh['review_id'] = proof['review_id']
            if any(proof.get(k) != v for k,v in fresh.items()): raise ValueError('stale_or_modified_budget_review')
            current = parse_env((root/'.env').read_text())
            desired = ''.join(k+'='+json.dumps(v,ensure_ascii=False)+'\n' for k,v in {**current, **proof['proposal']}.items()).encode()
            gate = {'proof_sha':ident, 'before_config_sha':proof['config_sha'], 'desired_config_sha':hashlib.sha256(desired).hexdigest()}
            write_private(gate_file, gate)
            committed = False
        if not committed:
            # Open the existing schema directly, without migration/recovery side effects.
            import sqlite3
            db = sqlite3.connect(root/'data/jobs.sqlite3'); db.row_factory=sqlite3.Row
            try:
                with atomic(db):
                    db.execute('INSERT INTO approvals VALUES(?,?,?,?)', (proof['budget']['approval_id'],
                        encoded(proof['budget']), 'explicit_operator_budget_review', time.time()))
                    limits = {k:v for k,v in proof['budget'].items() if k != 'approval_id'}
                    db.execute('UPDATE pilot SET limits=? WHERE id=1', (encoded(limits),))  # frozen flag untouched
                    Store(db).event(None, 'budget_amended', ident, {**proof, 'proof_sha':ident})
            finally: db.close()
        values = parse_env((root/'.env').read_text())
        desired = ''.join(k+'='+json.dumps(v,ensure_ascii=False)+'\n' for k,v in {**values, **proof['proposal']}.items()).encode()
        if sha(root/'.env') not in {proof['config_sha'], gate['desired_config_sha']}:
            raise ValueError('config_changed_during_budget_change')
        write_private(root/'.env', desired)
        write_private(root/('budget-review-'+proof['budget']['approval_id']+'.json'), {'proof_sha':ident,'proof':proof})
        gate_file.unlink()
        return {'budget_changed':True,'approval_id':proof['budget']['approval_id'], 'accounting':'all_history_and_holds_preserved',
                'active':False,'network_requests':0, 'model_calls':0}
