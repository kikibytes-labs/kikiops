"""Durable integration claims, restart behavior and independent queue progress."""
from pathlib import Path
import json
import tempfile
import unittest
import uuid
from unittest.mock import patch
from kikiops import integration, merge_train
from kikiops.config import Project, ROLES
from kikiops.store import Queue
from kikiops.local_validation import digest

class OperationTests(unittest.TestCase):
    def setUp(self):
        freshness=patch("kikiops.integration.refresh_operation");freshness.start();self.addCleanup(freshness.stop)
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.q=Queue(Path(self.tmp.name)/'state');self.addCleanup(self.q.close)
        self.q.db.executescript(merge_train.SCHEMA)
        self.project=Project('fixture',Path(self.tmp.name)/'repo','example/example','main',ROLES)
        self.observed={'state':'OPEN','head':'b'*40,'base':'a'*40}
        observer=lambda *_:self.observed
        row=merge_train.enqueue(self.q,self.project,12,'b'*40,'P2',preflight_acknowledged=True,observer=observer)
        self.ticket=merge_train.reserve(self.q,self.project,observer=observer)['ticket']
        self.operation=str(uuid.uuid4());self.claim=str(uuid.uuid4())
        self.envelope={'operation_id':self.operation,'controller_id':self.q.control('controller_id'),
                       'ticket':self.ticket['id'],'revision':self.ticket['revision'],'repository':'example/example',
                       'target':'main','head':'b'*40,'base':'a'*40,'expires_at':99999999999}
        # Claim tests intentionally isolate transaction state; candidate export is tested separately.
        integration.initialize(self.q)
        self.q.db.execute("INSERT INTO merge_operations(id,ticket_id,revision,envelope,digest,status) VALUES(?,?,?,?,?,'ready')",
                          (self.operation,self.ticket['id'],self.ticket['revision'],json.dumps(self.envelope),digest(self.envelope)))

    def claim_it(self,claim=None):
        return integration.claim_operation(self.q,self.project,self.operation,digest(self.envelope),claim or self.claim)

    def test_exact_claim_is_idempotent_after_reopen_and_blocks_competitors(self):
        self.claim_it()
        other=Queue(self.q.state);self.addCleanup(other.close)
        self.assertEqual(integration.claim_operation(other,self.project,self.operation,digest(self.envelope),self.claim)['claim_id'],self.claim)
        with self.assertRaises(ValueError):self.claim_it(str(uuid.uuid4()))
        with self.assertRaises(ValueError):integration.claim_operation(other,self.project,self.operation,'f'*64,self.claim)

    def test_claim_fences_rebind_and_release_but_not_independent_work(self):
        self.claim_it()
        self.observed['base']='c'*40
        with self.assertRaises(ValueError):merge_train.rebind(self.q,self.project,self.ticket['id'],self.ticket['revision'],
              'b'*40,'c'*40,acknowledge_invalidated=True,observer=lambda *_:self.observed)
        with self.assertRaises(ValueError):merge_train.release(self.q,self.project,self.ticket['id'],self.ticket['revision'],
              'deferred',observer=lambda *_:self.observed)
        self.q.enqueue('fixture','maintenance','independent','P2','Independent audit',{'kind':'manual'})
        self.assertIsNotNone(self.q.claim(12))

    def test_ack_is_exact_and_idempotent_and_releases_only_claimed_ticket(self):
        self.claim_it()
        outcome={'status':'merged','commit':'e'*40,'tree':'d'*40}
        integration.ack_operation(self.q,self.project,self.operation,self.claim,outcome)
        integration.ack_operation(self.q,self.project,self.operation,self.claim,outcome)
        self.assertEqual(merge_train.ticket(self.q,self.project,self.ticket['id'])['status'],'released')
        with self.assertRaises(ValueError):integration.ack_operation(self.q,self.project,self.operation,self.claim,outcome|{'commit':'f'*40})

    def test_stale_ready_export_cannot_be_claimed(self):
        merge_train.release(self.q,self.project,self.ticket['id'],self.ticket['revision'],'withdrawn')
        with self.assertRaises(ValueError):self.claim_it()

if __name__=='__main__':unittest.main()
