"""Real Git/SQLite contracts for validating private correction candidates."""
from contextlib import redirect_stdout,redirect_stderr
from dataclasses import replace
import io
import json
import os
import signal
import tempfile
import time
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

import test_correction as fixtures
from kikiops.controller import drain
from kikiops.local_validation import run_local,validate_plan,digest
from kikiops.store import Queue
from kikiops import correction,validation_queue

class FixtureExecutor:
    def __init__(self,plan,root):self.plan=plan
    def fingerprint(self):return {'fixture':'trusted-python-subprocess-v1'}
    def run(self,snapshot,check,*,name,**kwargs):
        result=subprocess.run(check['argv'],cwd=snapshot,capture_output=True,timeout=10)
        return {'status':'passed' if result.returncode==0 else 'failed','exit_code':result.returncode,
                'output_tail':(result.stdout+result.stderr).decode(),'cleanup_confirmed':True}

class CorrectionValidationTests(unittest.TestCase):
    git=fixtures.CorrectionCandidateTests.git
    prepare=fixtures.CorrectionCandidateTests.prepare
    execute=fixtures.CorrectionCandidateTests.execute
    def setUp(self):
        fixtures.CorrectionCandidateTests.setUp(self)
        self.prepared=self.execute();self.preparation_digest=self.prepare()['plan_digest']
        self.plan_path=self.root/'validation.json'
        self.plan={'schema':1,'enabled':True,'isolated_host_acknowledged':True,'project':'fixture',
          'docker_socket':'/private/fixture.sock','image_id':'sha256:'+'1'*64,
          'environment_epoch':'fixture-v1','cache_hours':1,'max_snapshot_mb':8,
          'resources':{'cpus':1,'memory_mb':512,'pids':64,'workspace_mb':64},'full_paths':[],
          'checks':[{'name':'regression','argv':[sys.executable,'test_core.py'],'timeout_seconds':10,'paths':[]}]}
        self.plan=validate_plan(self.plan,self.project)
        self.plan_path.write_text(json.dumps(self.plan));self.plan_path.chmod(0o600)
        self.project=replace(self.project,validation_plan=self.plan_path)
        self.cfg=replace(self.cfg,projects={'fixture':self.project},local_validation_queue_enabled=True,
                         daily_max_local_jobs=2,daily_max_jobs=2,live_analysis=True,allow_existing_chatgpt_usage=True)
    def enqueue(self,variant='correction',**kwargs):
        from kikiops.validation_queue import enqueue_correction_validation
        return enqueue_correction_validation(self.q,self.cfg,'fixture',self.author,['test_core.py'],
            self.preparation_digest,digest(self.plan),variant=variant,**kwargs)
    def local(self,*args,**kwargs):
        return run_local(*args,**kwargs,executor_factory=FixtureExecutor)
    def run_task(self,task):
        return validation_queue.execute_queued(task,self.cfg,local=self.local)
    def test_preview_and_cli_bind_exact_candidate_without_execution(self):
        from kikiops.validation_queue import preview_correction_validation
        from kikiops.cli import main
        before=self.q.db.execute('SELECT count(*) FROM tasks').fetchone()[0]
        preview=preview_correction_validation(self.q,self.cfg,'fixture',self.author,['test_core.py'],
            self.preparation_digest,variant='correction')
        self.assertEqual(preview['plan_digest'],digest(self.plan))
        self.assertEqual(preview['candidate'],self.prepared['correction_candidate'])
        self.assertEqual(preview['base'],self.base)
        self.assertEqual(self.q.db.execute('SELECT count(*) FROM tasks').fetchone()[0],before)
        common=['fixture',str(self.author),'--regression-file','test_core.py',
                '--preparation-digest',self.preparation_digest,'--variant','correction']
        with patch('kikiops.cli.load',return_value=self.cfg):
            output=io.StringIO()
            with redirect_stdout(output):self.assertEqual(main(['correction-validation-plan']+common),0)
            self.assertEqual(json.loads(output.getvalue())['plan_digest'],digest(self.plan))
            with redirect_stdout(io.StringIO()):
                self.assertEqual(main(['queue-correction-validation']+common+['--approve-plan-digest',digest(self.plan)]),0)
        self.assertEqual(self.q.local_usage_count(),0)
        self.assertFalse((self.q.state/'validation').exists())

    def test_admission_is_exact_idempotent_and_never_creates_or_executes_candidates(self):
        usage=self.q.usage_count()
        with patch.object(correction,'_import_base',side_effect=AssertionError('must not prepare')):
            red,new=self.enqueue('regression');green,_=self.enqueue()
            again,created=self.enqueue('regression')
        self.assertTrue(new);self.assertFalse(created);self.assertEqual(red,again);self.assertNotEqual(red,green)
        self.assertEqual(self.q.usage_count(),usage);self.assertEqual(self.q.local_usage_count(),0)
        self.assertFalse((self.q.state/'validation').exists())
        self.assertEqual(self.git('status','--porcelain'),'')
    def test_actual_regression_and_correction_use_private_store_and_local_budget(self):
        red,_=self.enqueue('regression');green,_=self.enqueue()
        independent,_=self.q.enqueue('fixture','performance','other','P0','Independent',{'kind':'manual'})
        models=self.q.usage_count()
        processed,why=drain(self.q,self.cfg,lambda task:self.fail('model budget must not be used'),
            live=True,local_runner=self.run_task)
        self.assertEqual(processed,2);self.assertEqual(self.q.usage_count(),models)
        self.assertEqual(self.q.local_usage_count(),2)
        rows={r['id']:dict(r) for r in self.q.db.execute('SELECT * FROM tasks WHERE id IN (?,?,?)',(red,green,independent))}
        self.assertEqual(rows[independent]['status'],'ready')
        red_report=json.loads(rows[red]['result'])['local_validation']
        green_report=json.loads(rows[green]['result'])['local_validation']
        self.assertEqual(red_report['checks'][0]['status'],'failed')
        self.assertEqual(green_report['status'],'full_passed')
        self.assertFalse(green_report['merge_authorized'])
        receipts=[json.loads(p.read_text()) for p in (self.q.state/'validation').glob('*.json')]
        self.assertEqual(len(receipts),2)
        self.assertTrue(all(r['checkout']==self.prepared['path'] and r['cleanup_confirmed'] for r in receipts))
        self.assertIn('AssertionError',next(r['output_tail'] for r in receipts if r['status']=='failed'))
        self.assertEqual(self.git('rev-parse','HEAD'),self.base)
    def test_reopen_keeps_candidate_binding_and_does_not_spend_model_units(self):
        task_id,_=self.enqueue();state=self.q.state;self.q.close();self.q=Queue(state);self.addCleanup(self.q.close)
        task=self.q.claim(2,local_limit=2)
        self.assertEqual(task['id'],task_id)
        result=self.run_task(task);self.q.finish_local_validation(task_id,result)
        self.assertEqual(result['status'],'full_passed');self.assertEqual(self.q.usage_count(),2)
        self.assertEqual(self.q.local_usage_count(),1)
    def test_stale_base_revoked_policy_and_tampered_receipt_refuse_before_execution(self):
        task_id,_=self.enqueue();task=self.q.claim(2,local_limit=2)
        self.git('commit','--allow-empty','-qm','Source advance')
        with patch.object(validation_queue,'run_local',side_effect=AssertionError('must not run')),self.assertRaises(ValueError):
            self.run_task(task)
        self.git('update-ref','refs/heads/main',self.base)
        self.cfg=replace(self.cfg,projects={'fixture':replace(self.project,defect_policy='behavior_preserving')})
        with self.assertRaises(ValueError):self.run_task(task)
        self.cfg=replace(self.cfg,projects={'fixture':self.project})
        path=Path(self.prepared['path']).parent/'receipt.json';raw=json.loads(path.read_text())
        raw['correction_candidate']=raw['regression_candidate'];path.write_text(json.dumps(raw))
        with self.assertRaises(ValueError):self.run_task(task)
        self.assertFalse((self.q.state/'validation').exists())
    def test_missing_preparation_and_wrong_approvals_never_prepare_objects(self):
        from kikiops.validation_queue import enqueue_correction_validation
        for prep,plan in [('f'*64,digest(self.plan)),(self.preparation_digest,'f'*64)]:
            with self.subTest(prep=prep),self.assertRaises(ValueError):
                enqueue_correction_validation(self.q,self.cfg,'fixture',self.author,['test_core.py'],prep,plan,variant='correction')
        receipt=Path(self.prepared['path']).parent/'receipt.json';receipt.unlink()
        with patch.object(correction,'_import_base',side_effect=AssertionError('must not prepare')),self.assertRaises(ValueError):
            self.enqueue()
    def test_payload_cannot_substitute_candidate_variant_or_project_binding(self):
        task_id,_=self.enqueue();task=dict(self.q.claim(2,local_limit=2));payload=json.loads(task['payload'])
        for changed in [dict(payload,candidate=self.prepared['regression_candidate']),
                        dict(payload,targeted=True),dict(payload,project_binding='f'*64)]:
            with self.subTest(changed=changed),self.assertRaises(ValueError):
                self.run_task(dict(task,payload=json.dumps(changed)))
        self.assertFalse((self.q.state/'validation').exists())
    def test_coherent_durable_variant_swap_cannot_replace_original_enrollment(self):
        task_id,_=self.enqueue();task=dict(self.q.claim(2,local_limit=2));payload=json.loads(task['payload'])
        payload['candidate']=self.prepared['regression_candidate'];payload['targeted']=True
        payload['correction']['variant']='regression'
        encoded=json.dumps(payload)
        self.q.db.execute('UPDATE tasks SET payload=? WHERE id=?',(encoded,task_id));self.q.db.commit()
        with self.assertRaises(ValueError):self.run_task(dict(task,payload=encoded))
        self.assertFalse((self.q.state/'validation').exists())

    def test_explicit_retry_preserves_enrollment_and_only_spends_local_allowance(self):
        task_id,_=self.enqueue('regression');usage=self.q.usage_count()
        task=self.q.claim(2,local_limit=2);original_key=task['dedupe']
        report=validation_queue.execute_queued(task,self.cfg,local=self.local)
        self.assertEqual(report['checks'][0]['status'],'failed')
        self.assertFalse(report['checks'][0]['cached'])
        self.q.finish_local_validation(task_id,report)
        self.q.retry(task_id);retried=self.q.claim(2,local_limit=2)
        self.assertTrue(json.loads(retried['payload'])['retry_failed'])
        self.assertEqual(retried['dedupe'],original_key)
        second=validation_queue.execute_queued(retried,self.cfg,local=self.local)
        self.assertEqual(second['checks'][0]['status'],'failed')
        self.assertFalse(second['checks'][0]['cached'])
        self.q.finish_local_validation(task_id,second)
        self.assertEqual(self.q.local_usage_count(),2)
        self.assertEqual(self.q.usage_count(),usage)
        self.assertFalse(second['merge_authorized'])

    def test_private_plan_change_or_disabled_queue_blocks_dispatch(self):
        task_id,_=self.enqueue();task=self.q.claim(2,local_limit=2)
        changed=dict(self.plan,environment_epoch='fixture-v2');self.plan_path.write_text(json.dumps(changed))
        with self.assertRaises(ValueError):self.run_task(task)
        self.plan_path.write_text(json.dumps(self.plan))
        self.cfg=replace(self.cfg,local_validation_queue_enabled=False)
        with self.assertRaises(ValueError):self.run_task(task)
        self.assertFalse((self.q.state/'validation').exists())
    def test_arbitrary_variant_and_non_boolean_mode_never_enter_queue(self):
        for variant in ('head','../source',True,None):
            with self.subTest(variant=variant),self.assertRaises(ValueError):self.enqueue(variant)


CLI_INSPECTION_CHILD = r'''
import subprocess,sys
from pathlib import Path
from unittest.mock import patch
from kikiops import cli,correction,validation_queue
from kikiops.config import Config
root=Path(sys.argv[1]); command=sys.argv[2]
cli.load=lambda *args: Config(root/'state',{},1,60,60,False)
real_popen=subprocess.Popen
def tracked(command,**kwargs):
    child=real_popen([sys.executable,'-c','import time; time.sleep(30)'],**kwargs)
    (root/'child.pid').write_text(str(child.pid))
    return child
def inspection(*args,**kwargs):
    with patch.object(correction.subprocess,'Popen',side_effect=tracked):
        return correction._git(root,'rev-parse','HEAD')
validation_queue.preview_correction_validation=inspection
validation_queue.enqueue_correction_validation=inspection
args=[command,'fixture','1','--regression-file','test.py',
 '--preparation-digest','1'*64,'--variant','correction']
if command=='queue-correction-validation':args+=['--approve-plan-digest','2'*64]
raise SystemExit(cli.main(args))
'''

class CorrectionCliCancellationTests(unittest.TestCase):
    def test_sigterm_reaps_inspection_process_for_both_commands(self):
        for command in ('correction-validation-plan','queue-correction-validation'):
            with self.subTest(command=command), tempfile.TemporaryDirectory() as tmp:
                root=Path(tmp);child_pid=None
                process=subprocess.Popen([sys.executable,'-c',CLI_INSPECTION_CHILD,tmp,command],
                    cwd=Path(__file__).resolve().parents[1],stdout=subprocess.PIPE,stderr=subprocess.PIPE,start_new_session=True)
                try:
                    deadline=time.monotonic()+10
                    while not (root/'child.pid').exists():
                        self.assertIsNone(process.poll(),'CLI exited before process started')
                        self.assertLess(time.monotonic(),deadline,'Process startup timed out')
                        time.sleep(.02)
                    child_pid=int((root/'child.pid').read_text())
                    process.send_signal(signal.SIGTERM);process.communicate(timeout=5)
                    self.assertEqual(process.returncode,130)
                    with self.assertRaises(ProcessLookupError):os.kill(child_pid,0)
                finally:
                    if process.poll() is None:
                        os.killpg(process.pid,signal.SIGKILL);process.wait(timeout=5)
                    process.stdout.close();process.stderr.close()
                    if child_pid:
                        try:os.killpg(child_pid,signal.SIGKILL)
                        except ProcessLookupError:pass

if __name__=='__main__':unittest.main()
