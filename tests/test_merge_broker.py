"""Mac journal regression tests. No network, model calls, credentials or hosted CI."""
from pathlib import Path
import tempfile
import unittest
import uuid
from kikiops import integration
from kikiops.local_validation import digest
from kikiops.store import Queue
from kikiops.merge_broker import Broker

class BrokerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.q=Queue(Path(self.tmp.name)/'host');self.addCleanup(self.q.close)
        self.policy={'schema':2,'mode':'distinct_task_executions','enabled':True,'repository':'example/example',
                     'repository_id':100,'base':'main','account_id':101,'validation_plan_digest':'1'*64,
                     'workflow_tree_digest':digest([]),'review_hours':24}
        self.controller=str(uuid.uuid4());self.op=str(uuid.uuid4())
        self.enrollment={'schema':1,'controller_id':self.controller,'project':'fixture','policy':self.policy}
        self.evidence={'schema':1,'controller_id':self.controller,'repository':'example/example','pr':12,
            'head':'b'*40,'base':'a'*40,'candidate':'c'*40,'tree':'d'*40,'diff_digest':'3'*64,
            'policy_digest':digest(self.policy),'validation_plan_digest':'1'*64,'validation_receipt_digest':'4'*64,
            'author_task':1,'author_execution':str(uuid.uuid4()),'author_result_digest':'5'*64,
            'review_task':2,'review_execution':str(uuid.uuid4()),'review_result_digest':'6'*64,
            'decision':'merge','risk':'LOW','product_change':False,'blocking_findings':False,
            'reviewed_at':99,'expires_at':9999}
        self.envelope={'schema':1,'operation_id':self.op,'project':'fixture','target':'main','ticket':1,'revision':2,'evidence':self.evidence}
        self.vm=VM();self.remote=Remote();self.broker=Broker(self.q,self.enrollment,self.vm,self.remote,now=lambda:100)

    def test_merge_and_restart_reconcile_without_second_write(self):
        self.assertEqual(self.broker.step(self.envelope)['status'],'acknowledged')
        self.assertEqual(len(self.remote.writes),1)
        self.assertEqual(self.remote.writes[0][2],{'sha':'b'*40,'merge_method':'merge','merge_action':'direct_merge',
                                                'bypass_rules':False,'commit_title':'Integrate reviewed candidate [skip ci]'})
        reopened=Queue(self.q.state);self.addCleanup(reopened.close)
        Broker(reopened,self.enrollment,self.vm,self.remote,now=lambda:100).step(self.envelope)
        self.assertEqual(len(self.remote.writes),1)

    def test_lost_response_is_read_only_reconciliation_after_restart(self):
        self.remote.lose_response=True
        with self.assertRaises(RuntimeError):self.broker.step(self.envelope)
        self.remote.lose_response=False
        self.assertEqual(self.broker.step()['status'],'acknowledged')
        self.assertEqual(len(self.remote.writes),1)

    def test_ambiguous_request_keeps_lane_even_if_vm_reset(self):
        self.remote.lose_response=True;self.remote.complete=False
        with self.assertRaises(RuntimeError):self.broker.step(self.envelope)
        other=dict(self.envelope,operation_id=str(uuid.uuid4()))
        with self.assertRaises(ValueError):self.broker.step(other)
        self.assertEqual(self.broker.step()['status'],'sent')
        self.assertEqual(len(self.remote.writes),1)

    def test_lost_ack_retries_only_ack_and_reads(self):
        self.vm.lose_ack=True
        with self.assertRaises(RuntimeError):self.broker.step(self.envelope)
        self.vm.lose_ack=False
        self.assertEqual(self.broker.step()['status'],'acknowledged')
        self.assertEqual(len(self.remote.writes),1)
        self.assertEqual(self.vm.acks,2)

    def test_policy_revoked_after_send_still_allows_reconciliation(self):
        self.remote.lose_response=True
        with self.assertRaises(RuntimeError):self.broker.step(self.envelope)
        self.policy['enabled']=False
        self.assertEqual(self.broker.step()['status'],'acknowledged')
        self.assertEqual(len(self.remote.writes),1)

    def test_stale_base_or_foreign_account_cannot_send(self):
        for field,value in [('base','e'*40),('account',999),('head','e'*40),('workflow',True)]:
            with self.subTest(field=field):
                setattr(self.remote,field,value)
                with self.assertRaises(ValueError):self.broker.step(self.envelope)
                self.assertEqual(self.remote.writes,[])
                setattr(self.remote,field,{'base':'a'*40,'account':101,'head':'b'*40,'workflow':False}[field])

    def test_resumed_claim_cannot_send_after_vm_authority_revoked(self):
        self.remote.base='f'*40
        with self.assertRaises(ValueError):self.broker.step(self.envelope)
        self.remote.base='a'*40;self.vm.revoked=True
        with self.assertRaises(ValueError):self.broker.step()
        self.assertEqual(self.remote.writes,[])

    def test_expired_request_uuid_still_reconciles_verified_merge(self):
        request=str(uuid.uuid4())
        self.remote.complete=False
        original=self.remote.request
        def pending(method,path,payload=None):
            if method=='PUT':
                original(method,path,payload)
                return {'status':'pending','details':{'uuid':request,'expected_head_sha':'b'*40,
                        'merge_method':'merge','merge_action':'direct_merge','bypass_rules':False}}
            if '/merge-async/' in path:raise RuntimeError('Expired UUID fixture')
            return original(method,path,payload)
        self.remote.request=pending
        try:self.broker.step(self.envelope)
        except RuntimeError:pass
        self.remote.merged=True
        self.assertEqual(self.broker.step()['status'],'acknowledged')
        self.assertEqual(len(self.remote.writes),1)

    def test_explicit_cancellation_releases_only_confirmed_unsent_claim(self):
        self.remote.base='f'*40
        with self.assertRaises(ValueError):self.broker.step(self.envelope)
        self.assertEqual(self.broker.cancel(self.op)['status'],'acknowledged')
        self.assertEqual(self.remote.writes,[])
        self.assertEqual(self.vm.acks,1)

    def test_uncertain_send_cannot_be_cancelled(self):
        self.remote.lose_response=True;self.remote.complete=False
        with self.assertRaises(RuntimeError):self.broker.step(self.envelope)
        with self.assertRaises(ValueError):self.broker.cancel(self.op)
        self.assertEqual(self.vm.acks,0)

    def test_host_config_inside_checkout_rejected_before_bridge_or_state(self):
        from kikiops.merge_broker import run_host
        from unittest.mock import patch
        import json
        repository=Path(self.tmp.name)/'checkout';repository.mkdir();(repository/'.git').mkdir()
        config=repository/'broker.json'
        config.write_text(json.dumps({'schema':1,'state':str(Path(self.tmp.name)/'forbidden-created-state'),
            'limactl':'/usr/bin/limactl','vm':'fixture','source':'/home/fixture/kikiops','config':'/home/fixture/config.json',
            'project':'fixture','enrollment':self.enrollment}));config.chmod(0o600)
        with patch('kikiops.merge_broker.LimaBridge.next',return_value=None) as bridge,self.assertRaises(ValueError):run_host(config)
        bridge.assert_not_called()
        self.assertFalse((Path(self.tmp.name)/'forbidden-created-state').exists())

    def test_bad_merged_tree_never_releases_lane(self):
        self.remote.merge_tree='e'*40
        with self.assertRaises(ValueError):self.broker.step(self.envelope)
        self.assertEqual(self.vm.acks,0)
        self.assertEqual(len(self.remote.writes),1)

class VM:
    def __init__(self):self.acks=0;self.lose_ack=False;self.revoked=False
    def claim(self,envelope,claim):return {'operation_id':envelope['operation_id'],'digest':digest(envelope),'claim_id':claim,'status':'claimed'}
    def validate(self,envelope,claim):
        if self.revoked:raise ValueError('VM authority revoked')
        return self.claim(envelope,claim)
    def ack(self,envelope,claim,outcome):
        self.acks+=1
        if self.lose_ack:raise RuntimeError('Lost ack fixture')
        return outcome

class Remote:
    def __init__(self):
        self.writes=[];self.lose_response=False;self.complete=True;self.merged=False
        self.base='a'*40;self.head='b'*40;self.account=101;self.workflow=False;self.merge_tree='d'*40
    def request(self,method,path,payload=None):
        if method!='GET':
            self.writes.append((method,path,payload));self.merged=self.complete
            if self.lose_response:raise RuntimeError('Lost response fixture')
            return {'status':'merged','details':{'sha':'e'*40}}
        if path=='user':return {'id':self.account}
        suffix=path.removeprefix('repos/example/example')
        if suffix=='':return {'id':100,'full_name':'example/example','private':True,'archived':False,'allow_merge_commit':True}
        if suffix=='/pulls/12':return {'number':12,'state':'closed' if self.merged else 'open','draft':False,'mergeable':True,
            'merged':self.merged,'merge_commit_sha':'e'*40 if self.merged else 'c'*40,'user':{'id':101},
            'head':{'sha':self.head,'repo':{'id':100}},'base':{'sha':self.base,'ref':'main','repo':{'id':100}}}
        if suffix=='/git/ref/heads/main':return {'object':{'sha':self.base}}
        if suffix.startswith('/git/commits/'):
            sha=suffix.rsplit('/',1)[1]
            return {'sha':sha,'tree':{'sha':self.merge_tree if sha=='e'*40 else 'd'*40},
                    'parents':[{'sha':v} for v in (['a'*40,'b'*40] if sha in ('c'*40,'e'*40) else ['a'*40])]}
        if suffix.startswith('/git/trees/'):
            return {'truncated':False,'tree':[{'path':'.github/workflows/new.yml','type':'blob','mode':'100644','sha':'f'*40}] if self.workflow else []}
        if suffix=='/pulls/12/reviews?per_page=100':return []
        if suffix.endswith('/check-runs?per_page=100'):return {'total_count':0,'check_runs':[]}
        if suffix.endswith('/status'):return {'state':'pending','statuses':[],'total_count':0}
        raise AssertionError((method,path,payload))

class VersionedTransportTests(unittest.TestCase):
    def test_pull_metadata_keeps_merge_identity_and_async_uses_new_contract(self):
        import json
        from types import SimpleNamespace
        from unittest.mock import patch
        from kikiops.merge_broker import GhMergeTransport
        calls=[]
        def cli(command,**kwargs):
            headers=[command[i+1] for i,arg in enumerate(command[:-1]) if arg=='-H']
            version=next(v.split(': ',1)[1] for v in headers if v.startswith('X-GitHub-Api-Version:'))
            endpoint=next(v for v in command if v.startswith('repos/'))
            calls.append((endpoint,version))
            if endpoint.endswith('/pulls/12'):
                # GitHub deliberately removed this field from ordinary PR GET
                # in 2026-03-10. It remains required for candidate/recovery proof.
                value={'number':12,'merged':True}
                if version=='2022-11-28':value['merge_commit_sha']='e'*40
            else:
                if version!='2026-03-10':return SimpleNamespace(returncode=1,stdout=b'{}')
                value={'status':'pending','details':{'uuid':'00000000-0000-0000-0000-000000000001'}}
            return SimpleNamespace(returncode=0,stdout=json.dumps(value).encode())
        transport=GhMergeTransport()
        with patch('subprocess.run',side_effect=cli):
            self.assertEqual(transport.request('GET','repos/example/example/pulls/12').get('merge_commit_sha'),'e'*40)
            result=transport.request('PUT','repos/example/example/pulls/12/merge-async',
                    {'sha':'b'*40,'bypass_rules':False,'merge_action':'direct_merge','merge_method':'merge'})
            self.assertEqual(result['status'],'pending')
            result=transport.request('GET','repos/example/example/pulls/12/merge-async/00000000-0000-0000-0000-000000000001')
            self.assertEqual(result['status'],'pending')
        self.assertEqual([v for _,v in calls],['2022-11-28','2026-03-10','2026-03-10'])

if __name__=='__main__':unittest.main()
