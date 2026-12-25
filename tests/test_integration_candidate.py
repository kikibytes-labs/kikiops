"""Real Git and controller provenance; only provider/executor transports are fixtures."""
from dataclasses import replace
from pathlib import Path
import json
import os
import subprocess
import tempfile
import unittest
from kikiops import integration, proposal
from kikiops.config import Config, Project, ROLES
from kikiops.local_validation import digest, run_local, validate_plan
from kikiops.store import Queue

class CandidateTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.repo=self.root/'repo';self.repo.mkdir()
        self.git('init','-b','main');self.git('config','user.name','Fixture');self.git('config','user.email','fixture@example.invalid')
        (self.repo/'.gitattributes').write_text('core.py -diff\n')
        (self.repo/'core.py').write_text('value = 1\n')
        (self.repo/'untouched.py').write_text('value = 7\n')
        self.git('add','.');self.git('commit','-m','Base')
        self.base=self.git('rev-parse','HEAD')
        self.q=Queue(self.root/'state');self.addCleanup(self.q.close)
        self.project=Project('fixture',self.repo,'example/example','main',ROLES)
        self.config=Config(self.q.state,{'fixture':self.project},10,60,60,True)
        self.plan={'schema':1,'enabled':True,'isolated_host_acknowledged':True,'workspace_exec':False,'project':'fixture',
                   'docker_socket':'/fixture/docker.sock','image_id':'sha256:'+'1'*64,
                   'environment_epoch':'fixture','cache_hours':24,'max_snapshot_mb':16,
                   'resources':{'cpus':1,'memory_mb':1024,'workspace_mb':512,'pids':128},
                   'full_paths':[],'checks':[{'name':'regression','argv':['/usr/bin/python3','-c','assert __import__("core").value == 2'],
                                              'timeout_seconds':5,'paths':[]}]}
        self.plan=validate_plan(self.plan,self.project)
        self.policy={'schema':2,'mode':'distinct_task_executions','enabled':True,'repository':self.project.repository,
                     'repository_id':100,'base':'main','account_id':101,'validation_plan_digest':digest(self.plan),
                     'workflow_tree_digest':digest([]),'review_hours':24}
        self.author,_=self.q.enqueue('fixture','correctness','author','P2','Fix fixture',
                                     {'kind':'proposal','head':self.base,'paths':['core.py']})
        task=self.q.claim(12);self.q.record_provider(task,'codex')
        originals={'core.py':'value = 1\n'}
        patch=proposal.build_patch(originals,{'summary':'Fix fixture','evidence':[],
                'changes':[{'path':'core.py','original_sha256':proposal.digest(originals['core.py'].encode()),'replacement':'value = 2\n'}]})
        manifest=proposal.persist(self.q.state,task,self.base,list(originals),patch,originals)
        report={'summary':'Fix fixture','risk':'UNKNOWN','status':'waiting_owner','findings':[],
                'evidence':[],'next_step':'Review'}
        self.q.finish_proposal(self.author,report,manifest)
        (self.repo/'core.py').write_text('value = 2\n');self.git('add','.');self.git('commit','-m','Correction')
        self.head=self.git('rev-parse','HEAD');self.tree=self.git('rev-parse','HEAD^{tree}')
        self.candidate=self.git('commit-tree',self.tree,'-p',self.base,'-p',self.head,'-m','Merge fixture')
        self.git('update-ref','refs/heads/main',self.base)
        run_local(self.project,self.q.state,self.plan,self.candidate,self.base,execute=True,executor_factory=FixtureExecutor)

    def git(self,*args):
        return subprocess.check_output(['git','-C',str(self.repo),*args],stderr=subprocess.DEVNULL).decode().strip()

    def evidence(self,**changes):
        opts={'head':self.head,'base':self.base,'candidate':self.candidate,'pr':12};opts.update(changes)
        return integration.candidate_evidence(self.q,self.config,self.project,self.policy,self.plan,self.author,
                                              evidence_reader=lambda *a,**kw:run_local(*a,**kw,executor_factory=FixtureExecutor),**opts)

    def test_exact_authored_diff_and_real_regression_receipt_bind_candidate(self):
        result=self.evidence()
        self.assertEqual(result['binding']['tree'],self.tree)
        self.assertEqual(result['binding']['validation_plan_digest'],digest(self.plan))
        self.assertEqual(result['author_task'],self.author)
        self.assertEqual(result['validation']['status'],'full_passed')

    def reviewed_candidate(self):
        from kikiops.runner import run_analysis
        from kikiops.controller import drain
        from unittest.mock import patch
        plan_path=self.root/'validation-plan.json';plan_path.write_text(json.dumps(self.plan));plan_path.chmod(0o600)
        policy_path=self.root/'integration-policy.json';policy_path.write_text(json.dumps(self.policy));policy_path.chmod(0o600)
        self.project=replace(self.project,validation_plan=plan_path,integration_policy=policy_path)
        self.config=replace(self.config,projects={'fixture':self.project},allow_existing_chatgpt_usage=True)
        proof=self.evidence()
        full=self.git('diff','--text',self.base,self.candidate,'--')+'\n'
        self.assertIn('-value = 1',full);self.assertIn('+value = 2',full)
        self.assertEqual(proof['binding']['diff_digest'],proposal.digest(full.encode()))
        payload={'kind':'integration_review',**{k:proof[k] for k in ('binding','author_task','author_execution')}}
        review,_=self.q.enqueue('fixture','reviewer','integration-review','P0','Review fixture',payload)
        prompts=[]
        def invoke(config,root,tree,schema,prompt):
            prompts.append(prompt)
            self.assertIn('-value = 1',prompt);self.assertIn('+value = 2',prompt)
            self.assertIn('decision',schema['required'])
            return {'summary':'Reviewed','risk':'LOW','status':'complete','findings':[],
                    'evidence':['Fixture regression passed'],'next_step':'Integrate',
                    'decision':'merge','product_change':False,'blocking_findings':False}
        local=lambda *a,**kw:run_local(*a,**kw,executor_factory=FixtureExecutor)
        with patch('kikiops.local_validation.run_local',side_effect=local):
            drain(self.q,replace(self.config,max_jobs=1),lambda task:run_analysis(task,self.config,invoke=invoke),live=True)
        self.assertEqual(len(prompts),1)
        recorded=self.q.db.execute('SELECT status FROM tasks WHERE id=?',(review,)).fetchone()
        self.assertEqual(recorded['status'],'complete')
        evidence=integration.attest(self.q,self.project,self.policy,review,proof['binding'])
        self.assertNotEqual(evidence['author_execution'],evidence['review_execution'])
        return proof,review

    def test_binary_attribute_cannot_hide_deleted_lines_from_binding_or_reviewer(self):
        self.reviewed_candidate()

    def test_real_candidate_review_export_claim_merge_and_ack_survive_reopen(self):
        from kikiops import merge_train
        from kikiops.merge_broker import Broker, bridge_request
        from unittest.mock import patch
        proof,review=self.reviewed_candidate()
        integration.initialize(self.q)
        observe=lambda *_:{'state':'OPEN','head':self.head,'base':self.base}
        merge_train.enqueue(self.q,self.project,12,self.head,'P2',preflight_acknowledged=True,observer=observe)
        ticket=merge_train.reserve(self.q,self.project,observer=observe)['ticket']
        local=lambda *a,**kw:run_local(*a,**kw,executor_factory=FixtureExecutor)
        with patch('kikiops.local_validation.run_local',side_effect=local):
            export=integration.prepare_operation(self.q,self.config,self.project,ticket['id'],ticket['revision'],review)
            expiry=min(c['finished_at']+self.plan['cache_hours']*3600 for c in proof['validation']['checks'])
            self.assertLessEqual(export['evidence']['expires_at'],expiry)
            host=Queue(self.root/'host-state');self.addCleanup(host.close)
            enrollment={'schema':1,'controller_id':self.q.control('controller_id'),'project':'fixture','policy':self.policy}
            fixture=self
            class Bridge:
                def claim(self,envelope,claim):
                    return bridge_request(fixture.q,fixture.config,fixture.project,{'action':'claim','operation_id':envelope['operation_id'],
                                          'digest':digest(envelope),'claim_id':claim})
                def validate(self,envelope,claim):
                    return bridge_request(fixture.q,fixture.config,fixture.project,{'action':'validate','operation_id':envelope['operation_id'],
                                          'digest':digest(envelope),'claim_id':claim})
                def ack(self,envelope,claim,outcome):
                    return bridge_request(fixture.q,fixture.config,fixture.project,{'action':'ack','operation_id':envelope['operation_id'],
                                          'claim_id':claim,'outcome':outcome})
            remote=RepositoryRemote(self)
            broker=Broker(host,enrollment,Bridge(),remote)
            self.q.control('paused','0')
            other,_=self.q.enqueue('fixture','performance','independent-during-send','P0','Independent task',{'kind':'manual'})
            def during_send():
                separate=Queue(self.q.state)
                try:self.assertEqual(separate.claim(12)['id'],other)
                finally:separate.close()
            remote.during_send=during_send
            self.assertEqual(broker.step(export)['status'],'acknowledged')
            self.assertEqual(remote.sends,1)
            reopened=Queue(host.state);self.addCleanup(reopened.close)
            self.assertEqual(Broker(reopened,enrollment,Bridge(),remote).step(export)['status'],'acknowledged')
            self.assertEqual(remote.sends,1)
            self.assertEqual(merge_train.ticket(self.q,self.project,ticket['id'])['status'],'released')

    def test_unrelated_tree_change_and_reversed_merge_parents_rejected(self):
        (self.repo/'untouched.py').write_text('value = 99\n');self.git('add','.');tree=self.git('write-tree')
        bad=self.git('commit-tree',tree,'-p',self.base,'-p',self.head,'-m','Unexpected')
        with self.assertRaises(ValueError):self.evidence(candidate=bad)
        wrong=self.git('commit-tree',self.tree,'-p',self.head,'-p',self.base,'-m','Reversed')
        with self.assertRaises(ValueError):self.evidence(candidate=wrong)

    def test_missing_or_changed_validation_is_not_a_pass(self):
        for path in (self.q.state/'validation').glob('*.json'):path.unlink()
        with self.assertRaises(ValueError):self.evidence()

    def test_workflow_policy_change_stops_before_review(self):
        self.policy['workflow_tree_digest']='f'*64
        with self.assertRaises(ValueError):self.evidence()

class RepositoryRemote:
    """GitHub transport fixture backed by the real local commit graph."""
    def __init__(self,test):self.test=test;self.merged=None;self.sends=0;self.during_send=lambda:None
    def request(self,method,path,payload=None):
        t=self.test
        if method=='PUT':
            self.sends+=1;self.during_send()
            self.merged=t.git('commit-tree',t.tree,'-p',t.base,'-p',t.head,'-m','Actual server merge fixture')
            return {'status':'merged','details':{'sha':self.merged}}
        if path=='user':return {'id':101}
        suffix=path.removeprefix('repos/example/example')
        if suffix=='':return {'id':100,'full_name':'example/example','private':True,'archived':False,'allow_merge_commit':True}
        if suffix=='/pulls/12':return {'number':12,'state':'closed' if self.merged else 'open','draft':False,'mergeable':True,
            'merged':bool(self.merged),'merge_commit_sha':self.merged or t.candidate,'user':{'id':101},
            'head':{'sha':t.head,'repo':{'id':100}},'base':{'sha':t.base,'ref':'main','repo':{'id':100}}}
        if suffix=='/git/ref/heads/main':return {'object':{'sha':t.base}}
        if suffix.startswith('/git/commits/'):
            sha=suffix.rsplit('/',1)[1]
            return {'sha':sha,'tree':{'sha':t.git('rev-parse',sha+'^{tree}')},
                    'parents':[{'sha':v} for v in t.git('show','-s','--format=%P',sha).split()]}
        if suffix.startswith('/git/trees/'):
            tree=suffix.rsplit('/',1)[1].split('?')[0]
            return {'truncated':False,'tree':[{'path':p,'mode':entry[0],'type':entry[1],'sha':entry[2]}
                    for p,entry in integration.tree_entries(t.project,tree).items()]}
        if suffix=='/pulls/12/reviews?per_page=100':return []
        if suffix.endswith('/check-runs?per_page=100'):return {'total_count':0,'check_runs':[]}
        if suffix.endswith('/status'):return {'state':'pending','statuses':[],'total_count':0}
        raise AssertionError((method,path,payload))


class FixtureExecutor:
    def __init__(self,plan,root):pass
    def fingerprint(self):return {'fixture':'real-small-regression'}
    def run(self,snapshot,check,*,name):
        # Only this repository-owned disposable fixture executes outside Docker.
        result=subprocess.run(check['argv'],cwd=snapshot,capture_output=True,timeout=check['timeout_seconds'],
                              env={'PATH':'/usr/bin:/bin','PYTHONDONTWRITEBYTECODE':'1'})
        return {'status':'passed' if result.returncode==0 else 'failed','exit_code':result.returncode,'cleanup_confirmed':True}

if __name__=='__main__':unittest.main()
