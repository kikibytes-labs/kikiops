"""Real Git and controller provenance; only provider/executor transports are fixtures."""
from dataclasses import replace
from pathlib import Path
import base64
import json
import os
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch
import test_correction_validation as corrections
from kikiops import correction, integration, merge_train, proposal
from kikiops.controller import drain
from kikiops.merge_broker import Broker, bridge_request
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

class IntegrationContinuationTests(unittest.TestCase):
    """One published correction from host observation to verified merge, on real Git and SQLite."""
    git=corrections.CorrectionValidationTests.git
    prepare=corrections.CorrectionValidationTests.prepare
    execute=corrections.CorrectionValidationTests.execute
    local=corrections.CorrectionValidationTests.local
    run_task=corrections.CorrectionValidationTests.run_task
    validated_continuation=corrections.CorrectionValidationTests.validated_continuation
    enroll_publication=corrections.CorrectionValidationTests.enroll_publication

    def setUp(self):
        corrections.CorrectionValidationTests.setUp(self)
        self.policy={'schema':2,'mode':'distinct_task_executions','enabled':True,'repository':'example/example','repository_id':100,
            'base':'main','account_id':101,'validation_plan_digest':digest(self.plan),'workflow_tree_digest':digest([]),'review_hours':24}
        self.policy_path=self.root/'integration-policy.json';self.policy_path.write_text(json.dumps(self.policy));self.policy_path.chmod(0o600)
        self.project=replace(self.project,integration_policy=self.policy_path)
        self.cfg=replace(self.cfg,projects={'fixture':self.project},daily_max_jobs=50,daily_max_local_jobs=50)
        reader=patch('kikiops.local_validation.run_local',side_effect=self.local);reader.start();self.addCleanup(reader.stop)
        self.validated_continuation();publication=self.enroll_publication()
        correction.advance_publications(self.q,self.cfg,local=self.local)
        bundle=correction.publication_export(self.q,self.cfg,self.author,local=self.local)['bundle']
        # The remote holds what publication created; the managed source has none of it.
        self.remote_repo=self.root/'remote.git'
        subprocess.run(['git','clone','-q','--bare',str(self.repo),str(self.remote_repo)],check=True,capture_output=True)
        self.remote('fetch','-q',self.prepared['path'],'refs/kikiops/correction')
        self.tree=self.prepared['correction_tree']
        self.head=self.remote('commit-tree',self.tree,'-p',self.base,'-m','KikiOps scoped proposal [skip ci]')
        self.candidate=self.remote('commit-tree',self.tree,'-p',self.base,'-p',self.head,'-m','Merge fixture')
        correction.ack_publication(self.q,self.author,publication['plan_digest'],{'state':'draft_created',
            'plan_sha256':bundle['plan_sha256'],'number':12,'head':self.head,'base':self.base})
        self.github=RepositoryRemote(self,draft=True)
        self.host=Queue(self.root/'host-state');self.addCleanup(self.host.close)
        self.enrollment={'schema':1,'controller_id':self.q.control('controller_id'),'project':'fixture','policy':self.policy}
        self.reviews=[];self.decision='merge'

    def remote(self,*args):
        return self.git(*args,cwd=self.remote_repo) if args[0]!='commit-tree' else subprocess.run(
            ['git','-C',str(self.remote_repo),'-c','user.name=Fixture','-c','user.email=fixture@example.invalid',*args],
            check=True,capture_output=True).stdout.decode().strip()

    def broker(self):
        test=self
        class Bridge:
            def call(self,**request):
                assert len(json.dumps(request).encode())<=20_000
                return json.loads(json.dumps(bridge_request(test.q,test.cfg,test.project,request)))
            def candidate(self,request):return self.call(action='candidate',request=request)
            def claim(self,envelope,claim):return self.call(action='claim',operation_id=envelope['operation_id'],digest=digest(envelope),claim_id=claim)
            def validate(self,envelope,claim):return self.call(action='validate',operation_id=envelope['operation_id'],digest=digest(envelope),claim_id=claim)
            def retire(self,envelope,claim):return self.call(action='retire',operation_id=envelope['operation_id'],digest=digest(envelope),claim_id=claim)
            def ack(self,envelope,claim,outcome):return self.call(action='ack',operation_id=envelope['operation_id'],claim_id=claim,outcome=outcome)
        return Broker(self.host,self.enrollment,Bridge(),self.github)

    def raw(self,oid):return subprocess.run(['git','-C',str(self.remote_repo),'cat-file','commit',oid],check=True,capture_output=True).stdout
    def request(self):return bridge_request(self.q,self.cfg,self.project,{'action':'next_candidate'})
    def observe(self):return self.broker().candidate(self.request(),lambda repository,revisions:[self.raw(r) for r in revisions])

    def enroll(self,**kwargs):
        plan=correction.integration_plan(self.q,self.cfg,self.author,**kwargs)
        return correction.enroll_integration(self.q,self.cfg,plan['plan'],plan['plan_digest'])

    def state(self):
        row=self.q.db.execute('SELECT status,result FROM correction_integrations').fetchone()
        return row['status'],json.loads(row['result'] or '{}')

    def lane(self):return [(t['pr'],t['status']) for t in merge_train.list_train(self.q,self.project)['entries']]

    def restart(self):
        state=self.q.state;self.q.close();self.q=Queue(state);self.addCleanup(self.q.close)

    def model(self,task):
        self.reviews.append((task['title'],json.loads(task['payload']).get('kind')))
        report={'summary':'Fixture','risk':'LOW','status':'complete','findings':[],'evidence':[],'next_step':'Integrate'}
        if self.reviews[-1][1]!='integration_review':return report
        return {**report,'decision':self.decision,'product_change':False,'blocking_findings':False}

    def run_controller(self):return drain(self.q,self.cfg,self.model,live=True,local_runner=self.run_task)

    def source_state(self):
        return (self.git('rev-parse','HEAD'),self.git('for-each-ref'),(self.repo/'.git/index').read_bytes(),
                self.git('status','--porcelain'),{p.name:p.read_bytes() for p in self.repo.iterdir() if p.is_file()})

    def test_published_correction_reaches_a_verified_merge_through_separate_gates(self):
        usage=self.q.usage_count();source=self.source_state();store=sorted(str(p) for p in Path(self.prepared['path']).rglob('*'))
        self.assertIsNone(self.request());self.assertTrue(self.enroll());self.assertFalse(self.enroll())
        with self.assertRaises(subprocess.CalledProcessError):self.git('cat-file','-e',self.head)
        self.assertEqual(self.observe()['status'],'validating')
        self.assertEqual(self.source_state(),source);self.assertEqual(sorted(str(p) for p in Path(self.prepared['path']).rglob('*')),store)
        self.assertEqual(self.git('rev-parse',self.candidate+'^{tree}'),self.tree);self.git('fsck','--connectivity-only',self.candidate)
        self.assertEqual(self.lane(),[(12,'reserved')]);self.assertIsNone(self.request())
        self.restart()
        other,_=self.q.enqueue('fixture','maintenance','independent','P3','Independent work',{'kind':'manual'})
        self.run_controller()
        status,result=self.state();self.assertEqual(status,'exported',result)
        # The reserved lane never stopped unrelated work, and only one new review ran.
        self.assertEqual(sorted(kind for _,kind in self.reviews),['integration_review','manual'])
        self.assertEqual(self.q.usage_count(),usage+2)
        envelope=bridge_request(self.q,self.cfg,self.project,{'action':'next'});broker=self.broker()
        with self.assertRaisesRegex(ValueError,'Draft PR refused'):broker.step(envelope)
        self.assertEqual(self.github.writes,[])
        self.assertEqual(broker.mark_ready(envelope['operation_id'],'push_pull_request_only')['status'],'ready_for_review')
        self.assertEqual(self.broker().step()['status'],'acknowledged');self.assertEqual(self.github.writes,['POST','PUT'])
        self.restart();self.run_controller()
        self.assertEqual(self.state()[0],'integrated');self.assertEqual(self.lane(),[])
        self.assertEqual((self.q.usage_count(),len(self.reviews),self.github.writes),(usage+2,2,['POST','PUT']))

    def test_repeated_or_lost_host_response_changes_nothing(self):
        self.enroll();request=self.request();self.observe();before=self.state(),self.lane(),self.q.snapshot()['counts']
        again=self.broker().candidate(request,lambda repository,revisions:[self.raw(r) for r in revisions])
        self.assertEqual(again['status'],'validating');self.assertEqual((self.state(),self.lane(),self.q.snapshot()['counts']),before)

    def test_changed_remote_facts_block_without_acquiring_or_reserving(self):
        integration.initialize(self.q)
        for field,value in (('base',None),('head',None),('closed',True),('target','release'),('author',5)):
            self.enroll()
            if value is not None:setattr(self.github,field,value)
            else:setattr(self.github,field,self.remote('commit-tree',self.tree,'-p',self.base,'-m','Moved '+field))
            with self.subTest(field=field):
                self.assertEqual(self.observe()['status'],'blocked');self.assertEqual(self.lane(),[])
                with self.assertRaises(subprocess.CalledProcessError):self.git('cat-file','-e',self.head)
            self.github=RepositoryRemote(self,draft=True)
        # Only an explicit new approval of the same work reopens it.
        self.run_controller();self.assertEqual(self.state()[0],'blocked');self.assertIsNone(self.request())
        self.assertTrue(self.enroll());self.assertEqual(self.observe()['status'],'validating')

    def test_pending_mergeability_is_retried_later(self):
        self.enroll();self.github.mergeable=None
        self.assertEqual(self.observe()['status'],'mergeability_pending');self.assertEqual(self.state()[0],'enrolled')
        self.github.mergeable=True;self.assertEqual(self.observe()['status'],'validating')

    def test_foreign_repository_account_or_controller_is_refused_by_the_host(self):
        self.enroll();request=self.request();fetch=lambda *_:self.fail('must not read objects')
        for field,value in (('account',999),('repository_id',7)):
            old=getattr(self.github,field);setattr(self.github,field,value)
            with self.subTest(field=field),self.assertRaises(ValueError):self.broker().candidate(request,fetch)
            setattr(self.github,field,old)
        for change in ({'controller_id':'00000000-0000-4000-8000-000000000000'},{'project':'other'},{'pr':0},{'head':'x'},{'extra':1}):
            with self.subTest(change=change),self.assertRaises(ValueError):self.broker().candidate({**request,**change},fetch)
        self.assertEqual(self.state()[0],'enrolled')

    def accept(self,commits,candidate=None,**observation):
        approval=self.request()['approval_digest']
        return correction.accept_candidate(self.q,self.cfg,self.project,{'author_task':self.author,'approval_digest':approval,
            'observation':{'state':'OPEN','head':self.head,'base':self.base,'candidate':candidate or self.candidate,**observation},'commits':commits})

    def test_tampered_or_oversized_commits_never_enter_the_lane(self):
        encode=lambda data:base64.b64encode(data).decode()
        head,merge=self.raw(self.head),self.raw(self.candidate)
        reversed_merge=self.remote('commit-tree',self.tree,'-p',self.head,'-p',self.base,'-m','Reversed')
        wrong_tree=self.remote('commit-tree',self.base+'^{tree}','-p',self.base,'-p',self.head,'-m','Wrong tree')
        big=self.remote('commit-tree',self.tree,'-p',self.base,'-p',self.head,'-m','x'*5000)
        integration.initialize(self.q)
        for name,commits,candidate in (('swapped',[encode(merge),encode(head)],None),('altered',[encode(head+b'x'),encode(merge)],None),
                ('missing',[encode(head)],None),('text',['!!!!',encode(merge)],None),('same',[encode(head)]*2,self.head),
                ('reversed',[encode(head),encode(self.raw(reversed_merge))],reversed_merge),
                ('tree',[encode(head),encode(self.raw(wrong_tree))],wrong_tree),('big',[encode(head),encode(self.raw(big))],big)):
            self.enroll()
            with self.subTest(name=name):
                self.assertEqual(self.accept(commits,candidate)['status'],'blocked');self.assertEqual(self.lane(),[])
                with self.assertRaises(subprocess.CalledProcessError):self.git('cat-file','-e',self.head)
        self.assertEqual(self.q.snapshot()['counts'].get('ready',0),0)

    def test_enrollment_binds_policy_plan_publication_and_priority(self):
        plan=correction.integration_plan(self.q,self.cfg,self.author)
        for value,approved in ((plan['plan'],'f'*64),({**plan['plan'],'priority':'P0'},plan['plan_digest'])):
            with self.assertRaises(ValueError):correction.enroll_integration(self.q,self.cfg,value,approved)
        for change in ({'review_hours':1},):
            self.policy_path.write_text(json.dumps({**self.policy,**change}))
            with self.assertRaisesRegex(ValueError,'changed'):correction.enroll_integration(self.q,self.cfg,plan['plan'],plan['plan_digest'])
        for change in ({'enabled':False},{'validation_plan_digest':'1'*64},{'workflow_tree_digest':'2'*64}):
            self.policy_path.write_text(json.dumps({**self.policy,**change}))
            with self.subTest(change=change),self.assertRaises(ValueError):correction.integration_plan(self.q,self.cfg,self.author)
        self.policy_path.write_text(json.dumps(self.policy));self.enroll()
        with self.assertRaisesRegex(ValueError,'cannot be replaced'):self.enroll(priority='P0')
        # A policy change after approval stops the work at its next step.
        self.policy_path.write_text(json.dumps({**self.policy,'review_hours':1}))
        with patch.object(correction,'_acquire',side_effect=AssertionError('must not acquire')):
            self.assertEqual(self.accept([])['status'],'blocked')
        self.q.withdraw_proposal(self.author);self.policy_path.write_text(json.dumps(self.policy))
        with self.assertRaises(ValueError):self.enroll()

    def test_busy_lane_waits_without_taking_or_changing_the_other_ticket(self):
        integration.initialize(self.q)
        seen=lambda *_:{'state':'OPEN','head':'b'*40,'base':self.base}
        merge_train.enqueue(self.q,self.project,7,'b'*40,'P3',preflight_acknowledged=True,observer=seen)
        other=merge_train.reserve(self.q,self.project,observer=seen)['ticket'];self.enroll(priority='P0')
        for _ in range(2):self.assertEqual(self.observe()['status'],'waiting_lane')
        self.assertEqual(self.lane(),[(7,'reserved'),(12,'queued')]);self.assertEqual(merge_train.ticket(self.q,self.project,other['id']),other)
        merge_train.release(self.q,self.project,other['id'],other['revision'],'deferred',observer=seen)
        # A more urgent queued ticket is not reserved on the strength of this PR's observation.
        urgent=merge_train.enqueue(self.q,self.project,8,'c'*40,'P0',preflight_acknowledged=True,observer=lambda *_:{'state':'OPEN','head':'c'*40,'base':self.base})['ticket']
        self.q.db.execute('UPDATE merge_train SET rank=-1 WHERE id=?',(urgent['id'],))
        self.assertEqual(self.observe()['status'],'waiting_lane');self.assertEqual(self.lane(),[(8,'queued'),(12,'queued')])
        merge_train.release(self.q,self.project,urgent['id'],urgent['revision'],'withdrawn',observer=seen)
        self.assertEqual(self.observe()['status'],'validating');self.assertEqual(self.lane(),[(12,'reserved')])

    def test_declined_review_frees_the_lane_and_is_never_asked_again(self):
        self.enroll();self.observe();self.decision='changes_requested';self.run_controller()
        self.assertEqual((self.state()[0],self.lane()),('blocked',[]));self.assertIsNone(bridge_request(self.q,self.cfg,self.project,{'action':'next'}))
        # The same declined review is reused, so reopening cannot shop for another answer.
        self.enroll();self.observe();self.decision='merge';self.run_controller()
        self.assertEqual((self.state()[0],self.lane()),('blocked',[]));self.assertEqual(len(self.reviews),1)

    def test_failed_validation_never_reaches_a_reviewer(self):
        self.enroll();self.observe();task=self.state()[1]['validation_task']
        self.q.db.execute("UPDATE tasks SET status='running' WHERE id=?",(task,));self.q.finish(task,'waiting_owner',{'summary':'Incomplete'})
        self.run_controller()
        self.assertEqual((self.state()[0],self.lane(),self.reviews),('blocked',[],[]))

    def test_unsent_export_is_released_on_withdrawal_or_expiry_but_a_claim_keeps_its_lane(self):
        self.enroll();self.observe();self.run_controller();self.assertEqual(self.state()[0],'exported')
        operation=self.state()[1]['operation'];envelope=bridge_request(self.q,self.cfg,self.project,{'action':'next'})
        claim='00000000-0000-4000-8000-000000000001';row=self.q.db.execute('SELECT * FROM correction_integrations').fetchone()
        self.q.db.execute("UPDATE merge_operations SET status='claimed',claim_id=?",(claim,))
        self.q.withdraw_proposal(self.author);correction.advance_integrations(self.q,self.cfg)
        self.assertEqual((self.state()[0],self.lane()),('exported',[(12,'reserved')]))
        # A claim that lands while the controller is stopping this work wins.
        held=correction._block_integration(self.q,self.cfg,row,self.state()[1],'Race fixture')
        self.assertEqual((held['status'],self.state()[0],self.lane()),('exported','exported',[(12,'reserved')]))
        self.q.db.execute("UPDATE merge_operations SET status='ready',claim_id=NULL")
        correction.advance_integrations(self.q,self.cfg)
        self.assertEqual((self.state()[0],self.lane()),('blocked',[]))
        with self.assertRaises(ValueError):integration.claim_operation(self.q,self.project,operation,digest(envelope),claim,config=self.cfg)

    def test_expired_unsent_export_is_released(self):
        self.enroll();self.observe();self.run_controller();self.assertEqual(self.state()[0],'exported')
        expires=json.loads(self.q.db.execute('SELECT envelope FROM merge_operations').fetchone()[0])['evidence']['expires_at']
        with patch.object(correction.time,'time',return_value=expires-1):correction.advance_integrations(self.q,self.cfg)
        self.assertEqual(self.state()[0],'exported')
        with patch.object(correction.time,'time',return_value=expires):correction.advance_integrations(self.q,self.cfg)
        self.assertEqual((self.state()[0],self.lane()),('blocked',[]))

    def test_policy_change_before_review_stops_the_work(self):
        self.enroll();self.observe()
        self.policy_path.write_text(json.dumps({**self.policy,'review_hours':1}));self.run_controller()
        self.assertEqual((self.state()[0],self.lane(),self.reviews),('blocked',[],[]))

    def test_refused_claim_can_be_cancelled_and_never_wedges_the_host(self):
        self.enroll();self.observe();self.run_controller()
        envelope=bridge_request(self.q,self.cfg,self.project,{'action':'next'});operation=envelope['operation_id']
        self.q.withdraw_proposal(self.author)
        for _ in range(2):
            with self.assertRaisesRegex(ValueError,operation+'.*--cancel'):self.broker().step(envelope)
        self.assertEqual(self.broker().cancel(operation)['status'],'acknowledged')
        self.assertEqual(self.broker().step(),{'status':'idle'});self.assertEqual(self.github.writes,[])
        claim='00000000-0000-4000-8000-000000000001'
        with self.assertRaises(ValueError):integration.claim_operation(self.q,self.project,operation,digest(envelope),claim,config=self.cfg)
        self.assertIsNone(bridge_request(self.q,self.cfg,self.project,{'action':'next'}))
        correction.advance_integrations(self.q,self.cfg);self.assertEqual((self.state()[0],self.lane()),('blocked',[]))

    def test_cancel_after_a_lost_claim_response_settles_the_claim_that_landed(self):
        self.enroll();self.observe();self.run_controller()
        envelope=bridge_request(self.q,self.cfg,self.project,{'action':'next'});broker=self.broker();claim=broker.vm.claim
        def lost(*args):claim(*args);raise RuntimeError('Lost claim response')
        broker.vm.claim=lost
        with self.assertRaisesRegex(RuntimeError,'--cancel'):broker.step(envelope)
        self.assertEqual(self.broker().cancel(envelope['operation_id'])['status'],'acknowledged')
        self.assertEqual(self.q.db.execute('SELECT status FROM merge_operations').fetchone()[0],'acknowledged')
        correction.advance_integrations(self.q,self.cfg);self.assertEqual((self.state()[0],self.lane()),('blocked',[]))

    def test_unreadable_pull_request_does_not_starve_other_corrections(self):
        self.enroll();row=self.q.db.execute('SELECT * FROM correction_integrations').fetchone()
        published=self.q.db.execute('SELECT * FROM correction_publications').fetchone();other=self.author+100
        self.q.db.execute('INSERT INTO correction_integrations VALUES(?,?,?,?,?)',(other,row['approval'],'enrolled',None,row['updated']))
        self.q.db.execute('INSERT INTO correction_publications VALUES(?,?,?,?,?)',(other,*tuple(published)[1:]))
        self.assertEqual([self.request()['author_task'] for _ in range(4)],[self.author,other]*2)

    def test_ticket_admitted_just_before_an_interruption_is_not_leaked(self):
        self.enroll();real=merge_train.enqueue
        def stop(*args,**kwargs):real(*args,**kwargs);raise KeyboardInterrupt
        with patch.object(merge_train,'enqueue',side_effect=stop),self.assertRaises(KeyboardInterrupt):self.observe()
        self.restart();self.run_controller();self.q.resume(acknowledge_recovery=True)
        self.assertEqual(self.lane(),[(12,'queued')]);self.github.closed=True
        self.assertEqual(self.observe()['status'],'blocked');self.assertEqual(self.lane(),[])

    def test_refused_admission_never_releases_an_operators_own_ticket(self):
        integration.initialize(self.q);seen=lambda *_:{'state':'OPEN','head':self.head,'base':self.base}
        merge_train.enqueue(self.q,self.project,12,self.head,'P3',preflight_acknowledged=True,observer=seen)
        own=merge_train.reserve(self.q,self.project,observer=seen)['ticket'];self.enroll(priority='P1')
        self.assertEqual(self.observe()['status'],'blocked')
        self.assertEqual(merge_train.ticket(self.q,self.project,own['id']),own)

    def test_work_blocked_with_a_stuck_lane_is_never_offered_again(self):
        self.enroll();self.observe();self.run_controller()
        envelope=bridge_request(self.q,self.cfg,self.project,{'action':'next'})
        correction.advance_integrations(self.q,replace(self.cfg,projects={}))
        self.assertEqual((self.state()[0],self.lane()),('blocked',[(12,'reserved')]))
        self.assertIsNone(bridge_request(self.q,self.cfg,self.project,{'action':'next'}))
        # A host that had already tried this export can still settle it.
        with self.assertRaisesRegex(ValueError,'--cancel'):self.broker().step(envelope)
        self.assertEqual(self.broker().cancel(envelope['operation_id'])['status'],'acknowledged')
        self.assertEqual((self.broker().step(),self.github.writes),({'status':'idle'},[]))

    def test_retired_operation_is_refused_instead_of_reused(self):
        self.enroll();self.observe();self.run_controller();result=self.state()[1]
        self.q.db.execute("UPDATE merge_operations SET status='retired'")
        with self.assertRaisesRegex(ValueError,'retired'):
            integration.prepare_operation(self.q,self.cfg,self.project,result['ticket'],result['revision'],result['review_task'])

    def test_ticket_released_during_admission_blocks_without_pausing_everything(self):
        self.enroll();real=merge_train.enqueue
        def release(*args,**kwargs):
            admitted=real(*args,**kwargs);ticket=admitted['ticket']
            merge_train.release(self.q,self.project,ticket['id'],ticket['revision'],'withdrawn');return admitted
        with patch.object(merge_train,'enqueue',side_effect=release):self.assertEqual(self.observe()['status'],'blocked')
        self.assertNotEqual(self.q.control('paused'),'1')

    def test_export_committed_before_an_interruption_is_adopted_not_lost(self):
        self.enroll();self.observe();real=integration.prepare_operation
        def stop(*args):real(*args);raise KeyboardInterrupt
        with patch.object(integration,'prepare_operation',side_effect=stop),self.assertRaises(KeyboardInterrupt):self.run_controller()
        envelope=bridge_request(self.q,self.cfg,self.project,{'action':'next'});self.github.draft=False
        self.assertEqual(self.broker().step(envelope)['status'],'acknowledged')
        self.restart();self.run_controller();self.q.resume(acknowledge_recovery=True);self.run_controller()
        self.assertEqual((self.state()[0],self.lane(),self.github.writes),('integrated',[],['PUT']))

    def test_status_stays_readable_after_the_approval_is_no_longer_current(self):
        from contextlib import redirect_stdout,redirect_stderr
        import io
        from kikiops import cli
        def run():
            out=io.StringIO()
            with patch.object(cli,'load',return_value=self.cfg),redirect_stdout(out),redirect_stderr(io.StringIO()):code=cli.main(['integration-continuation-plan',str(self.author)])
            return code,out.getvalue()
        self.assertEqual(json.loads(run()[1])['status'],'not_enrolled');self.enroll();self.q.withdraw_proposal(self.author)
        code,out=run();self.assertEqual(code,0);self.assertEqual((json.loads(out)['status'],json.loads(out)['plan']),('enrolled',None))

    def test_interrupted_acquisition_pauses_then_resumes_the_same_work(self):
        self.enroll();real=correction._git;calls=[]
        def interrupt(root,*args,**kwargs):
            if args[0]=='hash-object':
                calls.append(args)
                if len(calls)==2:raise KeyboardInterrupt
            return real(root,*args,**kwargs)
        with patch.object(correction,'_git',side_effect=interrupt),self.assertRaises(KeyboardInterrupt):self.observe()
        self.restart();self.assertEqual(self.lane() if self.q.db.execute("SELECT 1 FROM sqlite_master WHERE name='merge_train'").fetchone() else [],[])
        self.run_controller();self.assertEqual(self.q.control('recovery_pending'),'1');self.assertEqual(self.state()[0],'inspection_interrupted')
        self.assertIsNone(self.request())
        with self.assertRaises(ValueError):self.q.resume()
        self.q.resume(acknowledge_recovery=True);self.assertEqual(self.observe()['status'],'validating')
        self.git('fsck','--connectivity-only',self.candidate)

    def test_interrupted_validation_resumes_after_operator_retry_without_new_admission(self):
        self.enroll();self.observe();before=self.state();task=before[1]['validation_task']
        claimed=self.q.claim(50,local_limit=50);self.assertEqual(claimed['id'],task)
        self.restart();self.run_controller()
        self.assertEqual((self.state(),self.lane(),self.q.control('paused')),(before,[(12,'reserved')],'1'))
        self.q.resume(acknowledge_recovery=True);self.q.retry(task);self.run_controller()
        self.assertEqual(self.state()[0],'exported')

    def test_owned_pull_request_gets_no_duplicate_advisory_review(self):
        from kikiops.github import sync
        pr={'number':12,'title':'Owned','url':'https://example.invalid/12','headRefName':'kikiops/fixture','headRefOid':self.head,
            'baseRefName':'main','baseRefOid':self.base,'isDraft':True,'author':{'login':'worker'},'mergeable':'MERGEABLE','reviewDecision':'','statusCheckRollup':[]}
        other={**pr,'number':13,'headRefOid':'c'*40};self.enroll()
        with patch('kikiops.github.gh_json',return_value=[pr,other]):self.assertEqual(sync(self.q,self.project),1)
        # New commits on that PR are no longer the enrolled correction.
        with patch('kikiops.github.gh_json',return_value=[{**pr,'headRefOid':'d'*40},other]):self.assertEqual(sync(self.q,self.project),1)


class RepositoryRemote:
    """GitHub transport fixture backed by the real local commit graph."""
    def __init__(self,test,draft=False):
        self.test=test;self.merged=None;self.sends=0;self.during_send=lambda:None;self.draft=draft;self.writes=[];self.closed=False
        self.git=getattr(test,'remote',test.git);self.head=test.head;self.base=test.base;self.mergeable=True
        self.branch=None;self.at=test.head;self.lost=None;self.account=101;self.author=101;self.repository_id=100;self.target='main';self.number=12
    def request(self,method,path,payload=None):
        t=self.test
        if method!='GET':self.writes.append(method)
        if method=='POST':self.draft=False;return {'data':{}}
        if method=='DELETE':
            assert path=='repos/example/example/git/refs/heads/'+self.branch,path
            # GitHub's answer may get lost after the deletion, or the request before it.
            if self.lost!='request':self.at=None
            if self.lost:from kikiops.github import Unreachable;raise Unreachable('Connection lost')
            return {}
        if '/git/matching-refs/heads/' in path:return [{'ref':'refs/heads/'+self.branch,'object':{'sha':self.at}}] if self.at else []
        if '/pulls?state=open&head=example:' in path:return []
        if method=='PUT':
            self.sends+=1;self.during_send()
            self.merged=self.git('commit-tree',t.tree,'-p',t.base,'-p',t.head,'-m','Actual server merge fixture')
            return {'status':'merged','details':{'sha':self.merged}}
        if path=='user':return {'id':self.account}
        suffix=path.removeprefix('repos/example/example')
        if suffix=='':return {'id':self.repository_id,'full_name':'example/example','private':True,'archived':False,'allow_merge_commit':True}
        if suffix==f'/pulls/{self.number}':return {'number':self.number,'state':'closed' if self.merged or self.closed else 'open','draft':self.draft,'mergeable':self.mergeable,'node_id':'PR_node12',
            'merged':bool(self.merged),'merge_commit_sha':self.merged or t.candidate,'user':{'id':self.author},
            'head':{'sha':self.head,'repo':{'id':100},**({'ref':self.branch} if self.branch else {})},'base':{'sha':t.base,'ref':self.target,'repo':{'id':100}}}
        if suffix=='/git/ref/heads/main':return {'object':{'sha':self.base}}
        if suffix.startswith('/git/commits/'):
            sha=suffix.rsplit('/',1)[1]
            return {'sha':sha,'message':self.git('show','-s','--format=%B',sha),'tree':{'sha':self.git('rev-parse',sha+'^{tree}')},
                    'parents':[{'sha':v} for v in self.git('show','-s','--format=%P',sha).split()]}
        if suffix.startswith('/git/trees/'):
            tree=suffix.rsplit('/',1)[1].split('?')[0]
            return {'truncated':False,'tree':[{'path':p,'mode':entry[0],'type':entry[1],'sha':entry[2]}
                    for p,entry in integration.tree_entries(t.project,tree).items()]}
        if suffix==f'/pulls/{self.number}/reviews?per_page=100':return []
        if suffix.endswith('/check-runs?per_page=100'):return {'total_count':0,'check_runs':[]}
        if suffix.startswith('/actions/runs?'):return {'total_count':0}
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
