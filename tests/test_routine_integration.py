from pathlib import Path
from tempfile import TemporaryDirectory
from copy import deepcopy
import json
import unittest
from unittest.mock import patch
from kikiops.config import Project, ROLES
from kikiops.store import Queue
from kikiops import integration
from kikiops.local_validation import digest

BASE='a'*40
HEAD='b'*40
CANDIDATE='c'*40
TREE='d'*40

class RoutineIntegrationTests(unittest.TestCase):
    def setUp(self):
        clock=patch("time.time",return_value=99);clock.start();self.addCleanup(clock.stop)
        self.tmp=TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.q=Queue(Path(self.tmp.name)/'state');self.addCleanup(self.q.close)
        self.project=Project('fixture',Path(self.tmp.name)/'repo','example/example','main',ROLES)
        self.policy={'schema':2,'mode':'distinct_task_executions','enabled':True,
                     'repository':'example/example','repository_id':100,'base':'main','account_id':101,
                     'validation_plan_digest':'1'*64,'workflow_tree_digest':'2'*64,'review_hours':24}
        self.binding={'repository':'example/example','pr':12,'head':HEAD,'base':BASE,
                      'candidate':CANDIDATE,'tree':TREE,'diff_digest':'3'*64,
                      'policy_digest':digest(self.policy),'validation_plan_digest':'1'*64,
                      'validation_receipt_digest':'4'*64}
        self.report={'summary':'Exact change reviewed','risk':'LOW','status':'complete',
                     'findings':[],'evidence':['Fixture regression passed'],'next_step':'Integrate',
                     'decision':'merge','product_change':False,'blocking_findings':False}

    def author(self):
        i,_=self.q.enqueue('fixture','correctness','author','P2','Scoped author',{'kind':'proposal','head':BASE,'paths':['core.py']})
        task=self.q.claim(12)
        self.q.record_provider(task,'codex')
        self.q.finish(i,'complete',{'summary':'Authored fixture','proposal_digest':'5'*64})
        return i,task['execution_id']

    def reviewed(self):
        author,execution=self.author()
        payload={'kind':'integration_review','binding':self.binding,'author_task':author,'author_execution':execution}
        review,_=self.q.enqueue('fixture','reviewer','review','P2','Review candidate',payload)
        task=self.q.claim(12);self.q.record_provider(task,'codex')
        self.q.finish(review,'complete',self.report)
        return author,review

    def test_solo_policy_is_explicit_and_never_relaxes_strict_mode(self):
        self.assertEqual(integration.routine_policy(self.policy,self.project),self.policy)
        for change in ({'schema':1},{'enabled':False},{'mode':'same_task'}, {'repository_id':True},
                       {'review_hours':0},{'account_id':0},{'unexpected':'field'}):
            with self.subTest(change=change),self.assertRaises(ValueError):
                integration.routine_policy(self.policy|change,self.project)

    def test_provenance_is_controller_issued_and_survives_restart(self):
        author,review=self.reviewed()
        envelope=integration.attest(self.q,self.project,self.policy,review,self.binding,now=100)
        self.assertNotEqual(envelope['author_execution'],envelope['review_execution'])
        self.assertNotEqual(author,review)
        self.assertEqual(envelope['decision'],'merge')
        self.assertTrue(envelope['controller_id'])
        other=Queue(self.q.state);self.addCleanup(other.close)
        self.assertEqual(integration.attest(other,self.project,self.policy,review,self.binding,now=100),envelope)

    def test_legacy_low_complete_never_becomes_merge_permission(self):
        self.report={k:v for k,v in self.report.items() if k not in ('decision','product_change','blocking_findings')}
        _,review=self.reviewed()
        with self.assertRaises(ValueError):integration.attest(self.q,self.project,self.policy,review,self.binding)

    def test_high_product_blocking_and_reviewer_escalations_stop(self):
        for change in ({'risk':'HIGH'},{'risk':'UNKNOWN'},{'product_change':True},
                       {'blocking_findings':True},{'decision':'changes_requested'},
                       {'decision':'escalate'},{'status':'waiting_owner'}):
            with self.subTest(change=change):
                self.assertFalse(integration.merge_recommended(self.report|change))
        self.assertTrue(integration.merge_recommended(self.report|{'risk':'MEDIUM'}))

    def test_unreserved_model_fixture_cannot_attest(self):
        author,_=self.q.enqueue('fixture','correctness','a','P2','a',{'kind':'manual'})
        self.q.claim();self.q.finish(author,'complete',{'summary':'synthetic'})
        review,_=self.q.enqueue('fixture','reviewer','r','P2','r',{'kind':'integration_review','binding':self.binding,'author_task':author,'author_execution':'invented'})
        self.q.claim();self.q.finish(review,'complete',self.report)
        with self.assertRaises(ValueError):integration.attest(self.q,self.project,self.policy,review,self.binding)

    def test_altered_result_binding_or_identity_rejected(self):
        _,review=self.reviewed()
        with self.assertRaises(ValueError):integration.attest(self.q,self.project,self.policy,review,self.binding|{'base':'e'*40})
        row=self.q.db.execute('SELECT result FROM tasks WHERE id=?',(review,)).fetchone()
        changed=json.loads(row['result']);changed['summary']='changed after completion'
        self.q.db.execute('UPDATE tasks SET result=? WHERE id=?',(json.dumps(changed),review))
        with self.assertRaises(ValueError):integration.attest(self.q,self.project,self.policy,review,self.binding)

    def test_retry_gets_new_execution_and_cannot_reuse_terminal_digest(self):
        i,_=self.q.enqueue('fixture','correctness','failed','P2','a',{'kind':'manual'})
        first=self.q.claim(12);self.q.record_provider(first,'codex')
        self.q.finish(i,'failed',{'summary':'Failed fixture'})
        self.q.retry(i)
        second=self.q.claim(12);self.q.record_provider(second,'codex')
        self.assertNotEqual(first['execution_id'],second['execution_id'])
        self.q.finish(i,'complete',{'summary':'Second execution'})
        rows=self.q.db.execute('SELECT status FROM executions WHERE task_id=? ORDER BY started',(i,)).fetchall()
        self.assertEqual([r['status'] for r in rows],['failed','complete'])

if __name__=='__main__':unittest.main()
