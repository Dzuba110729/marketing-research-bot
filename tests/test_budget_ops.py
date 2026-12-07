"""Only fixture approvals, never approves the actual installed runtime."""
from dataclasses import asdict
import copy
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import budget_ops
from configuration import pilot_budget, model_call_policy
from durable import Store, PaidSession, BudgetBlocked
import ops_support as support
from test_ops import OperationFixture
from test_discovery import APPROVED


class BudgetAmendmentTests(OperationFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.values = {**APPROVED, 'TELEGRAM_OWNER_ID':'42', 'REA_CODEX_MAX_CALLS':'2'}
        support.write_private(self.root/'.env', ''.join(k+'='+json.dumps(v)+'\n' for k,v in self.values.items()).encode())
        with patch.dict(os.environ, self.values, clear=True):
            session = PaidSession(self.store, 'a', pilot_budget())
            for n in range(2): session.run_model('fixture', {'n':n}, lambda key:{'text':'SYNTHETIC FIXTURE'})
        with self.db:
            self.db.execute("UPDATE jobs SET status='done'")
            self.db.execute("INSERT INTO controls VALUES('offset',987)")
        self.old_usage = self.store.usage()
        self.assertTrue(budget_ops.config_matches_ledger(self.root))

    def proposal(self, ident='fixture-second', calls='25', allowance='5', total='6'):
        return {k:v for k,v in {**self.values, 'REA_PILOT_APPROVAL_ID':ident, 'REA_CODEX_POLICY_ID':ident,
            'REA_CODEX_MAX_CALLS':calls, 'REA_CODEX_ALLOWANCE_USD':allowance,
            'REA_PILOT_BUDGET_USD':total}.items() if k in budget_ops.FIELDS}

    def preview(self, proposal=None):
        p=self.base/('proposal-'+str(len(list(self.base.glob('proposal-*'))))+'.json')
        proof=p.with_name(p.stem+'-proof.json')
        support.write_private(p, proposal or self.proposal())
        budget_ops.amendment(self.root, proof, p)
        return proof

    def approve_fixture(self, proof):
        value=json.loads(proof.read_text())
        value.update({k:'yes' for k in budget_ops.ACKS}); value['proof_reference']='SYNTHETIC FIXTURE owner review, not real approval'
        support.write_private(proof,value)
        return value

    def test_subsequent_series_exceed_twenty_with_all_previous_holds_and_receipts(self):
        before = self.db.execute('SELECT COUNT(*) FROM paid_calls').fetchone()[0]
        proof=self.preview(); self.approve_fixture(proof)
        result=budget_ops.amendment(self.root,proof,apply=True)
        self.assertTrue(result['budget_changed'])
        self.assertTrue(budget_ops.config_matches_ledger(self.root))
        self.assertEqual(self.store.usage(), self.old_usage)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM paid_calls').fetchone()[0], before)
        self.assertEqual(self.db.execute("SELECT value FROM controls WHERE key='offset'").fetchone()[0],987)
        self.assertEqual(self.store.checkpoint('a','publication.sharing.v1'), {'receipt':'retained'})
        self.assertEqual(self.store.read_artifact('a','image')['content'],b'pixel-data')
        self.values=__import__('configuration').parse_env((self.root/'.env').read_text())
        with self.db:
            self.db.execute("INSERT INTO jobs(id,update_id,chat,target,status) VALUES('b',2,42,'{}','queued')")
        with patch.dict(os.environ,self.values,clear=True):
            session=PaidSession(self.store,'b',pilot_budget())
            for n in range(21): session.run_model('fixture',{'n':n},lambda key:{'text':'SYNTHETIC FIXTURE'})
        with self.db: self.db.execute("UPDATE jobs SET status='done' WHERE id='b'")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM paid_calls WHERE provider='Codex'").fetchone()[0],23)
        second=self.preview(self.proposal('fixture-third','50','10','11')); self.approve_fixture(second)
        budget_ops.amendment(self.root,second,apply=True)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM approvals").fetchone()[0],3)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM events WHERE kind='budget_amended'").fetchone()[0],2)
        self.assertEqual(self.store.usage()['Codex']['reserved_unsettled_micro'],4_600_000)
        with self.assertRaises(ValueError): budget_ops.amendment(self.root,proof,apply=True)
        old = {**APPROVED,'REA_CODEX_MAX_CALLS':'2'}
        with patch.dict(os.environ,old,clear=True), self.assertRaises(BudgetBlocked):
            PaidSession(self.store,'a',pilot_budget())

    def test_modified_proof_proposal_stale_db_config_expired_and_missing_ack_rejected(self):
        for change in ('proposal','budget','db','config','expiry','ack'):
            with self.subTest(change=change):
                proof=self.preview(); value=self.approve_fixture(proof)
                if change=='proposal': value['proposal']['REA_CODEX_MAX_CALLS']='24'
                if change=='budget': value['budget']['total_micro']+=1
                if change=='expiry': value['expires']=1
                if change=='ack': value[budget_ops.ACKS[0]]='no'
                if change=='db':
                    with self.db: self.db.execute("UPDATE controls SET value=value+1 WHERE key='offset'")
                if change=='config':
                    with (self.root/'.env').open('a') as f: f.write('# changed after review\n')
                support.write_private(proof,value)
                with self.assertRaises(ValueError): budget_ops.amendment(self.root,proof,apply=True)
                self.assertFalse((self.root/'budget-change-required.json').exists())
                self.assertEqual(self.store.usage(),self.old_usage)

    def test_pending_inflight_unknown_and_frozen_cannot_be_bypassed(self):
        for state in ('pending','inflight','unknown','reserved','frozen','decision'):
            with self.subTest(state=state):
                with self.db:
                    if state=='pending': self.db.execute("UPDATE jobs SET status='paused'")
                    elif state=='frozen': self.db.execute('UPDATE pilot SET frozen=1')
                    elif state=='decision': self.db.execute("INSERT INTO decisions VALUES('x','a',42,1,'{}','[]',9999999999,'pending',NULL,0,NULL)")
                    else: self.db.execute("UPDATE paid_calls SET state=? WHERE rowid=1",(state,))
                with self.assertRaises(ValueError): self.preview()
                with self.db:
                    self.db.execute("UPDATE jobs SET status='done'")
                    self.db.execute('UPDATE pilot SET frozen=0')
                    self.db.execute("UPDATE paid_calls SET state='response'")
                    self.db.execute('DELETE FROM decisions')
        self.assertEqual(self.store.usage(),self.old_usage)

    def test_crash_after_db_commit_keeps_gate_and_can_complete_same_proof_only(self):
        proof=self.preview(); self.approve_fixture(proof)
        original=budget_ops.write_private
        def fail(path,value):
            if Path(path)==self.root/'.env': raise OSError('SYNTHETIC FIXTURE interrupted config write')
            return original(path,value)
        with patch('budget_ops.write_private',side_effect=fail), self.assertRaises(OSError):
            budget_ops.amendment(self.root,proof,apply=True)
        self.assertTrue((self.root/'budget-change-required.json').exists())
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM events WHERE kind='budget_amended'").fetchone()[0],1)
        with patch('configuration.ROOT',self.root), patch.dict(os.environ,self.values,clear=True), self.assertRaises(ValueError):
            __import__('configuration').require_paid('Codex')
        self.assertTrue(budget_ops.amendment(self.root,proof,apply=True)['budget_changed'])
        self.assertFalse((self.root/'budget-change-required.json').exists())
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM events WHERE kind='budget_amended'").fetchone()[0],1)
        self.assertEqual(self.store.usage(),self.old_usage)

    def test_future_job_cannot_silently_change_global_call_policy(self):
        with self.db:
            self.db.execute("INSERT INTO jobs(id,update_id,chat,target,status) VALUES('b',2,42,'{}','queued')")
        with patch.dict(os.environ,{**self.values,'REA_CODEX_MAX_CALLS':'4'},clear=True):
            session=PaidSession(self.store,'b',pilot_budget())
            with self.assertRaises(BudgetBlocked): session.run_model('fixture',{},lambda key:self.fail('no inference'))
        self.assertEqual(self.store.usage(),self.old_usage)
        values={**self.values,'REA_CODEX_MAX_CALLS':'4'}
        support.write_private(self.root/'.env',''.join(k+'='+json.dumps(v)+'\n' for k,v in values.items()).encode())
        self.assertFalse(budget_ops.config_matches_ledger(self.root))

    def test_operator_template_has_only_budget_fields_and_no_approval(self):
        template=self.base/'new-proposal.json'
        result=budget_ops.proposal_template(self.root,template)
        self.assertFalse(result['budget_changed'])
        self.assertEqual(set(json.loads(template.read_text())),budget_ops.FIELDS)
        self.assertNotIn('TELEGRAM_OWNER_ID',template.read_text())
