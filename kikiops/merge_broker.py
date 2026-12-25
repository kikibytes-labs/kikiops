"""Host-only durable integration. VM workers never receive GitHub write authority.

One uncertain send permanently occupies its lane until GET reconciliation proves
an outcome. Never retry PUT after its durable send intent, even after restart.
"""
from __future__ import annotations
import json
from pathlib import Path
import time
import uuid
from urllib.parse import quote
from .config import Project, integer
from .github import SHA
from .integration import BINDING, HEX, routine_policy, validate_binding, workflow_digest
from .local_validation import digest
from .publisher import leaves

EVIDENCE=BINDING|{'schema','controller_id','author_task','author_execution','author_result_digest',
                  'review_task','review_execution','review_result_digest','decision','risk',
                  'product_change','blocking_findings','reviewed_at','expires_at'}


def identity(value):
    if not isinstance(value,str) or str(uuid.UUID(value))!=value:raise ValueError('Canonical operation UUID required')
    return value


def validate_export(envelope,enrollment,now):
    if (not isinstance(enrollment,dict) or set(enrollment)!={'schema','controller_id','project','policy'}
            or type(enrollment['schema']) is not int or enrollment['schema']!=1):
        raise ValueError('Explicit private host enrollment required')
    identity(enrollment['controller_id'])
    policy=enrollment['policy']
    project=Project(enrollment['project'],Path('/unused'),policy['repository'],policy['base'],('reviewer',))
    routine_policy(policy,project)
    if (not isinstance(envelope,dict) or set(envelope)!={'schema','operation_id','project','target','ticket','revision','evidence'}
            or type(envelope['schema']) is not int or envelope['schema']!=1
            or envelope['project']!=enrollment['project'] or envelope['target']!=policy['base']):
        raise ValueError('Invalid enrolled controller export')
    identity(envelope['operation_id'])
    for key in ('ticket','revision'):integer(envelope[key],1,2**63-1,key)
    e=envelope['evidence']
    if (not isinstance(e,dict) or set(e)!=EVIDENCE or type(e['schema']) is not int or e['schema']!=1
            or e['controller_id']!=enrollment['controller_id'] or e['decision']!='merge'
            or e['risk'] not in ('LOW','MEDIUM') or e['product_change'] is not False
            or e['blocking_findings'] is not False):
        raise ValueError('Explicit independent routine merge decision required')
    validate_binding({k:e[k] for k in BINDING},project,policy)
    for key in ('author_task','review_task'):integer(e[key],1,2**63-1,key)
    for key in ('author_execution','review_execution'):identity(e[key])
    for key in ('author_result_digest','review_result_digest'):
        if not isinstance(e[key],str) or not HEX.fullmatch(e[key]):raise ValueError('Exact execution result required')
    if (e['author_task']==e['review_task'] or e['author_execution']==e['review_execution']
            or any(type(e[k]) not in (int,float) for k in ('reviewed_at','expires_at'))
            or not e['reviewed_at']<=now<e['expires_at']<=e['reviewed_at']+policy['review_hours']*3600):
        raise ValueError('Separate current author/reviewer executions required')
    return e


class Broker:
    def __init__(self,queue,enrollment,vm,transport,*,now=time.time):
        self.queue=queue;self.enrollment=enrollment;self.vm=vm;self.transport=transport;self.now=now
        queue.db.executescript('''
        CREATE TABLE IF NOT EXISTS broker_operations (
            id TEXT PRIMARY KEY, repository TEXT NOT NULL, target TEXT NOT NULL,
            envelope TEXT NOT NULL, digest TEXT NOT NULL, claim_id TEXT NOT NULL,
            status TEXT NOT NULL, request_id TEXT, outcome TEXT
        );
        CREATE UNIQUE INDEX IF NOT EXISTS broker_one_unresolved_lane
            ON broker_operations(repository,target) WHERE status!='acknowledged';
        ''')

    def row(self,operation):
        row=self.queue.db.execute('SELECT * FROM broker_operations WHERE id=?',(operation,)).fetchone()
        if not row:raise ValueError('Unknown host operation')
        return dict(row)

    def api(self,envelope,suffix,method='GET',payload=None):
        return self.transport.request(method,'repos/'+envelope['evidence']['repository']+suffix,payload)

    def step(self,envelope=None):
        if envelope is not None:
            op=identity(envelope['operation_id'])
            row=self.queue.db.execute('SELECT * FROM broker_operations WHERE id=?',(op,)).fetchone()
            if row:
                if row['digest']!=digest(envelope):raise ValueError('Host operation cannot be rebound')
            else:
                e=validate_export(envelope,self.enrollment,self.now())
                with self.queue.transaction():
                    if self.queue.db.execute("SELECT 1 FROM broker_operations WHERE repository=? AND target=? AND status!='acknowledged'",
                            (e['repository'].lower(),envelope['target'])).fetchone():
                        raise ValueError('An unresolved host operation owns this integration lane')
                    self.queue.db.execute("INSERT INTO broker_operations(id,repository,target,envelope,digest,claim_id,status) VALUES(?,?,?,?,?,?,'claim_intent')",
                        (op,e['repository'].lower(),envelope['target'],json.dumps(envelope,sort_keys=True),digest(envelope),str(uuid.uuid4())))
        else:
            rows=self.queue.db.execute("SELECT id FROM broker_operations WHERE status!='acknowledged' ORDER BY rowid LIMIT 1").fetchall()
            if not rows:return {'status':'idle'}
            op=rows[0]['id']
        row=self.row(op);envelope=json.loads(row['envelope'])
        if row['status']=='acknowledged':return {'operation_id':op,'status':'acknowledged'}
        if row['status']=='claim_intent':
            validate_export(envelope,self.enrollment,self.now())
            claimed=self.vm.claim(envelope,row['claim_id'])
            if claimed!={'operation_id':op,'digest':row['digest'],'claim_id':row['claim_id'],'status':'claimed'}:
                raise ValueError('VM claim readback does not match exact host intent')
            with self.queue.transaction():
                self.queue.db.execute("UPDATE broker_operations SET status='claimed' WHERE id=? AND status='claim_intent'",(op,))
            row=self.row(op)
        if row['status']=='claimed':
            validate_export(envelope,self.enrollment,self.now())
            current=self.vm.validate(envelope,row['claim_id'])
            if current!={'operation_id':op,'digest':row['digest'],'claim_id':row['claim_id'],'status':'claimed'}:
                raise ValueError('Current VM claim/authority unavailable before send')
            self.ready(envelope)
            # Persist BEFORE sending. Only the successful compare-and-set owner may send.
            with self.queue.transaction():
                validate_export(envelope,self.enrollment,self.now())
                changed=self.queue.db.execute("UPDATE broker_operations SET status='sent' WHERE id=? AND status='claimed'",(op,)).rowcount
            if changed:
                response=self.api(envelope,f"/pulls/{envelope['evidence']['pr']}/merge-async",'PUT',
                    {'sha':envelope['evidence']['head'],'merge_method':'merge','merge_action':'direct_merge',
                     'bypass_rules':False,'commit_title':'Integrate reviewed candidate [skip ci]'})
                self.response(envelope,response)
            row=self.row(op)
        if row['status']=='sent':
            if row['request_id']:
                try:response=self.api(envelope,f"/pulls/{envelope['evidence']['pr']}/merge-async/{row['request_id']}")
                except RuntimeError:
                    # GitHub expires UUID results after 24 hours. Exact merged
                    # PR/commit reads below still reconcile without another PUT.
                    response=None
                if response is not None:self.response(envelope,response)
            # Also resolves lost response UUIDs. An open PR is not proof of failure.
            if self.row(op)['status']=='sent':
                outcome=self.merged(envelope)
                if outcome:self.terminal(op,outcome)
            row=self.row(op)
        if row['status']=='terminal':
            outcome=json.loads(row['outcome'])
            if self.vm.ack(envelope,row['claim_id'],outcome)!=outcome:
                raise ValueError('VM acknowledgment is not exact')
            with self.queue.transaction():
                self.queue.db.execute("UPDATE broker_operations SET status='acknowledged' WHERE id=? AND status='terminal'",(op,))
        return {'operation_id':op,'status':self.row(op)['status']}

    def cancel(self,operation):
        identity(operation)
        with self.queue.transaction():
            row=self.row(operation)
            if row['status']!='claimed':raise ValueError('Only a confirmed unsent host claim can be cancelled')
            outcome={'status':'refused','reason':'cancelled_before_send'}
            self.queue.db.execute("UPDATE broker_operations SET status='terminal',outcome=? WHERE id=? AND status='claimed'",
                                  (json.dumps(outcome,sort_keys=True),operation))
        return self.step(json.loads(row['envelope']))

    def ready(self,envelope):
        e=envelope['evidence'];p=self.enrollment['policy'];number=e['pr']
        repo=self.api(envelope,'');account=self.transport.request('GET','user')
        if (repo.get('id')!=p['repository_id'] or repo.get('full_name')!=p['repository']
                or repo.get('private') is not True or repo.get('archived') is not False
                or repo.get('allow_merge_commit') is not True or account.get('id')!=p['account_id']):
            raise ValueError('Allowlisted repository/account/method mismatch')
        pr=self.api(envelope,f'/pulls/{number}')
        self.pr_identity(pr,envelope)
        if pr.get('state')!='open' or pr.get('draft') is not False or pr.get('mergeable') is not True or pr.get('merge_commit_sha')!=e['candidate']:
            raise ValueError('Current open mergeable candidate required')
        candidate=self.api(envelope,'/git/commits/'+e['candidate'])
        head=self.api(envelope,'/git/commits/'+e['head'])
        base=self.api(envelope,'/git/commits/'+e['base'])
        for record,sha,parents in ((candidate,e['candidate'],[e['base'],e['head']]),(head,e['head'],[e['base']])):
            if record.get('sha')!=sha or record.get('tree',{}).get('sha')!=e['tree'] or [r.get('sha') for r in record.get('parents',[])]!=parents:
                raise ValueError('Remote tree or ordered parents differ from reviewed candidate')
        if base.get('sha')!=e['base'] or not SHA.fullmatch(base.get('tree',{}).get('sha','')):raise ValueError('Remote base unavailable')
        for tree in (base['tree']['sha'],e['tree']):
            entries=leaves(self.api(envelope,'/git/trees/'+tree+'?recursive=1'))
            if workflow_digest(entries)!=p['workflow_tree_digest']:raise ValueError('Workflow spending policy changed')
        reviews=self.api(envelope,f'/pulls/{number}/reviews?per_page=100')
        if not isinstance(reviews,list) or len(reviews)>=100:raise ValueError('Complete bounded review history required')
        latest={}
        for review in reviews:
            if review.get('state') in ('APPROVED','CHANGES_REQUESTED','DISMISSED'):
                reviewer=review.get('user',{}).get('id')
                integer(reviewer,1,2**63-1,'review account');latest[reviewer]=review['state']
        if 'CHANGES_REQUESTED' in latest.values():raise ValueError('Unresolved requested changes')
        checks=self.api(envelope,f"/commits/{e['head']}/check-runs?per_page=100")
        runs=checks.get('check_runs')
        if (not isinstance(runs,list) or len(runs)>=100 or checks.get('total_count')!=len(runs)
                or any(c.get('status')!='completed' or c.get('conclusion') not in ('success','skipped','neutral') for c in runs)):
            raise ValueError('Failed, pending or incomplete check-run evidence')
        statuses=self.api(envelope,f"/commits/{e['head']}/status")
        rows=statuses.get('statuses')
        if (not isinstance(rows,list) or len(rows)>=100 or statuses.get('total_count')!=len(rows)
                or any(c.get('state')!='success' for c in rows)):
            raise ValueError('Failed, pending or incomplete commit-status evidence')
        # GitHub has no expected-base merge precondition. This fences cooperating
        # writers; the final merged parents/tree are checked separately below.
        if self.api(envelope,'/git/ref/heads/'+quote(envelope['target'],safe='')) .get('object',{}).get('sha')!=e['base']:
            raise ValueError('Target advanced; rebuild and revalidate the candidate')
        if self.api(envelope,f'/pulls/{number}')!=pr:raise ValueError('PR changed during final validation')

    def pr_identity(self,pr,envelope):
        e=envelope['evidence'];p=self.enrollment['policy']
        if (pr.get('number')!=e['pr'] or pr.get('head',{}).get('sha')!=e['head']
                or pr.get('base',{}).get('ref')!=envelope['target']
                or pr.get('head',{}).get('repo',{}).get('id')!=p['repository_id']
                or pr.get('base',{}).get('repo',{}).get('id')!=p['repository_id']
                or pr.get('user',{}).get('id')!=p['account_id']):
            raise ValueError('PR identity changed or foreign author/repository')

    def response(self,envelope,response):
        if not isinstance(response,dict):raise ValueError('Unrecognized merge response; retain lane')
        status=response.get('status');details=response.get('details',{})
        if status=='pending':
            request=identity(details.get('uuid'))
            if (details.get('expected_head_sha')!=envelope['evidence']['head'] or details.get('merge_method')!='merge'
                    or details.get('merge_action')!='direct_merge' or details.get('bypass_rules') is not False):
                raise ValueError('Pending request options differ; retain lane')
            with self.queue.transaction():
                row=self.row(envelope['operation_id'])
                if row['request_id'] not in (None,request):raise ValueError('Asynchronous merge request changed')
                self.queue.db.execute('UPDATE broker_operations SET request_id=? WHERE id=?',(request,envelope['operation_id']))
        elif status=='merged':
            outcome=self.merged(envelope)
            if not outcome or details.get('sha')!=outcome['commit']:raise ValueError('Reported merge is not independently verified')
            self.terminal(envelope['operation_id'],outcome)
        elif status=='failed':
            # A failure is authoritative only for a previously recorded request.
            if not self.row(envelope['operation_id'])['request_id']:raise ValueError('Unbound refusal; retain uncertain lane')
            self.terminal(envelope['operation_id'],{'status':'refused','reason':'server_refused'})
        elif status=='enqueued':raise ValueError('Unexpected merge queue admission; retain lane until actual merge')
        else:raise ValueError('Unrecognized merge response; retain uncertain lane')

    def merged(self,envelope):
        e=envelope['evidence'];pr=self.api(envelope,f"/pulls/{e['pr']}")
        self.pr_identity(pr,envelope)
        if pr.get('merged') is not True:return None
        sha=pr.get('merge_commit_sha')
        if not isinstance(sha,str) or not SHA.fullmatch(sha):raise ValueError('Merged commit unavailable')
        commit=self.api(envelope,'/git/commits/'+sha)
        if (commit.get('sha')!=sha or commit.get('tree',{}).get('sha')!=e['tree']
                or [p.get('sha') for p in commit.get('parents',[])]!=[e['base'],e['head']]):
            raise ValueError('Merged parents/tree differ; retain lane and escalate')
        return {'status':'merged','commit':sha,'tree':e['tree']}

    def terminal(self,operation,outcome):
        with self.queue.transaction():
            row=self.row(operation)
            if row['status']!='sent':raise ValueError('Merge was not sent by this journal')
            self.queue.db.execute("UPDATE broker_operations SET status='terminal',outcome=? WHERE id=?",
                                  (json.dumps(outcome,sort_keys=True),operation))


class GhMergeTransport:
    """Fixed API version, account CLI authentication, no tokens inherited by subprocess."""
    def request(self,method,path,payload=None):
        import os
        import re
        import subprocess
        if method not in ('GET','PUT') or (method=='PUT' and not re.fullmatch(r'repos/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pulls/[1-9][0-9]*/merge-async',path)):
            raise ValueError('Broker transport only permits reads and the exact non-bypass merge endpoint')
        if method=='PUT' and (not isinstance(payload,dict) or payload.get('bypass_rules') is not False
                or payload.get('merge_action')!='direct_merge' or payload.get('merge_method')!='merge'):
            raise ValueError('Repository rules must remain enforced')
        env={k:os.environ[k] for k in ('HOME','USER','LOGNAME','PATH','TMPDIR','LANG','LC_ALL') if k in os.environ}
        env['GH_PROMPT_DISABLED']='1'
        # Ordinary PR metadata lost merge_commit_sha in the 2026 contract.
        # Pin its established read schema; only async merge endpoints use 2026.
        version='2026-03-10' if re.fullmatch(r'repos/[^/]+/[^/]+/pulls/[1-9][0-9]*/merge-async(?:/[0-9a-f-]+)?',path) else '2022-11-28'
        command=['gh','api','--hostname','github.com','--method',method,'-H','Accept: application/vnd.github+json',
                 '-H','X-GitHub-Api-Version: '+version,path]
        if payload is not None:command+=['--input','-']
        try:
            result=subprocess.run(command,input=json.dumps(payload).encode() if payload is not None else None,
                                  capture_output=True,env=env,timeout=60)
        except (OSError,subprocess.TimeoutExpired):raise RuntimeError('GitHub outcome uncertain; reconcile with GET only') from None
        if result.returncode or len(result.stdout)>8_000_000:raise RuntimeError('GitHub unavailable or outcome uncertain; retain lane')
        try:return json.loads(result.stdout)
        except ValueError:raise RuntimeError('GitHub response unavailable; retain lane') from None


class LimaBridge:
    """Host pulls metadata through one fixed guest command; no shared state mounts."""
    def __init__(self,settings):
        import re
        from .config import NAME
        self.settings=settings
        for key in ('limactl','source','config'):
            value=settings.get(key)
            if not isinstance(value,str) or not re.fullmatch(r'/[A-Za-z0-9_./-]+',value) or '..' in Path(value).parts:
                raise ValueError('Fixed absolute bridge executable/source/config paths required')
        for key in ('vm','project'):
            if not isinstance(settings.get(key),str) or not NAME.fullmatch(settings[key]):raise ValueError('Invalid fixed bridge target')

    def call(self,request):
        import os
        import subprocess
        data=json.dumps(request,sort_keys=True,allow_nan=False).encode()
        if len(data)>20_000:raise ValueError('Bridge request exceeds limit')
        s=self.settings
        command=[s['limactl'],'shell','--workdir',s['source'],'--preserve-env=false','--reconnect=false',s['vm'],'--',
                 '/usr/bin/python3','-m','kikiops','--config',s['config'],'integration-bridge',s['project']]
        env={k:os.environ[k] for k in ('HOME','USER','LOGNAME','PATH','TMPDIR','LANG','LC_ALL') if k in os.environ}
        try:result=subprocess.run(command,input=data,capture_output=True,env=env,timeout=90)
        except (OSError,subprocess.TimeoutExpired):raise RuntimeError('VM bridge outcome unknown; retain durable host intent') from None
        limit=402_000 if request.get('action')=='publication' else 20_000
        if result.returncode or len(result.stdout)>limit:raise RuntimeError('VM bridge unavailable; inspect privately')
        try:return json.loads(result.stdout)
        except ValueError:raise RuntimeError('Invalid bounded bridge response') from None

    def publication(self,author_task):return self.call({'action':'publication','author_task':author_task})
    def ack_publication(self,author_task,approval_digest,receipt):
        return self.call({'action':'publication_ack','author_task':author_task,'approval_digest':approval_digest,'receipt':receipt})
    def next(self):return self.call({'action':'next'})
    def claim(self,envelope,claim):
        return self.call({'action':'claim','operation_id':envelope['operation_id'],'digest':digest(envelope),'claim_id':claim})
    def validate(self,envelope,claim):
        return self.call({'action':'validate','operation_id':envelope['operation_id'],'digest':digest(envelope),'claim_id':claim})
    def ack(self,envelope,claim,outcome):
        return self.call({'action':'ack','operation_id':envelope['operation_id'],'claim_id':claim,'outcome':outcome})


def bridge_request(queue,config,project,request):
    from . import integration
    integration.initialize(queue)
    if not isinstance(request,dict):raise ValueError('Invalid fixed bridge request')
    action=request.get('action')
    if action=='publication_ack' and set(request)=={'action','author_task','approval_digest','receipt'}:
        from .correction import ack_publication
        integer(request['author_task'],1,2**63-1,'author_task')
        row=queue.db.execute('SELECT project FROM tasks WHERE id=?',(request['author_task'],)).fetchone()
        if not row or row['project']!=project.name:raise ValueError('Exact enrolled publication project required')
        return ack_publication(queue,request['author_task'],request['approval_digest'],request['receipt'])
    if action=='publication' and set(request)=={'action','author_task'}:
        from .store import controller_lock
        from .correction import publication_export
        integer(request['author_task'],1,2**63-1,'author_task')
        row=queue.db.execute('SELECT project FROM tasks WHERE id=?',(request['author_task'],)).fetchone()
        if not row or row['project']!=project.name:raise ValueError('Exact enrolled publication project required')
        with controller_lock(config.state):return publication_export(queue,config,request['author_task'])
    if action=='next' and set(request)=={'action'}:
        row=queue.db.execute("""SELECT o.envelope FROM merge_operations o JOIN merge_train t ON t.id=o.ticket_id
            WHERE o.status='ready' AND t.status='reserved' AND t.revision=o.revision AND t.repository=? AND t.target=?
            ORDER BY o.rowid LIMIT 1""",(project.repository.lower(),project.base)).fetchone()
        return json.loads(row['envelope']) if row else None
    if action=='claim' and set(request)=={'action','operation_id','digest','claim_id'}:
        return integration.claim_operation(queue,project,request['operation_id'],request['digest'],request['claim_id'],config=config)
    if action=='validate' and set(request)=={'action','operation_id','digest','claim_id'}:
        return integration.validate_operation(queue,config,project,request['operation_id'],request['digest'],request['claim_id'])
    if action=='ack' and set(request)=={'action','operation_id','claim_id','outcome'}:
        return integration.ack_operation(queue,project,request['operation_id'],request['claim_id'],request['outcome'])
    raise ValueError('Unknown or malformed bridge action')


def outside_source(path):
    resolved=Path(path).expanduser().resolve()
    source=Path(__file__).resolve().parent.parent
    if resolved==source or source in resolved.parents or any((parent/'.git').exists() or (parent/'.git').is_symlink()
                                                           for parent in (resolved,*resolved.parents)):
        raise ValueError('Private broker configuration/state must remain outside source checkouts')
    return resolved


def run_host(path,*,cancel=None):
    from .config import read_private
    from .store import Queue
    outside_source(path)
    raw=json.loads(read_private(path,32_000))
    keys={'schema','state','limactl','vm','source','config','project','enrollment'}
    if not isinstance(raw,dict) or set(raw)!=keys or type(raw['schema']) is not int or raw['schema']!=1:
        raise ValueError('Invalid private host broker configuration')
    state=outside_source(raw['state']);source=Path(__file__).resolve().parent.parent
    if state==source or source in state.parents or state==path.resolve().parent:
        raise ValueError('Host broker state must remain outside source and private configuration')
    if raw['enrollment']['project']!=raw['project']:raise ValueError('VM project and enrollment differ')
    bridge=LimaBridge(raw);queue=Queue(state)
    try:
        broker=Broker(queue,raw['enrollment'],bridge,GhMergeTransport())
        if cancel is not None:return broker.cancel(cancel)
        pending=queue.db.execute("SELECT 1 FROM broker_operations WHERE status!='acknowledged'").fetchone()
        if pending:return broker.step()
        envelope=bridge.next()
        return broker.step(envelope) if envelope else {'status':'idle'}
    finally:queue.close()
