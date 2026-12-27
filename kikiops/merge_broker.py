"""Host-only durable integration. VM workers never receive GitHub write authority.

One uncertain send permanently occupies its lane until GET reconciliation proves
an outcome. Never retry PUT after its durable send intent, even after restart.
"""
from __future__ import annotations
import base64
import json
from pathlib import Path
import re
import time
import uuid
from urllib.parse import quote
from .config import Project, integer
from .github import SHA, Unreachable, request_failed
from .integration import BINDING, HEX, routine_policy, validate_binding, workflow_digest
from .local_validation import digest
from .publisher import leaves

EVIDENCE=BINDING|{'schema','controller_id','author_task','author_execution','author_result_digest',
                  'review_task','review_execution','review_result_digest','decision','risk',
                  'product_change','blocking_findings','reviewed_at','expires_at'}


# The names `publisher` gives its own branches.
BRANCH=r'kikiops/proposal-([1-9][0-9]*)-[0-9a-f]{16}(?:-[0-9a-f]{12})?(?:-[0-9]{10})?'
NODE=re.compile(r'[A-Za-z0-9_=-]{1,200}')
READY_MUTATION=('mutation($id:ID!){markPullRequestReadyForReview(input:{pullRequestId:$id})'
                '{pullRequest{number isDraft}}}')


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
        CREATE TABLE IF NOT EXISTS broker_ready (
            repository TEXT NOT NULL, pr INTEGER NOT NULL, head TEXT NOT NULL,
            status TEXT NOT NULL, updated REAL NOT NULL, PRIMARY KEY(repository,pr,head)
        );
        CREATE TABLE IF NOT EXISTS broker_branches (
            repository TEXT NOT NULL, pr INTEGER NOT NULL, head TEXT NOT NULL, author_task INTEGER NOT NULL,
            status TEXT NOT NULL, sends INTEGER NOT NULL, updated REAL NOT NULL, PRIMARY KEY(repository,pr,head)
        );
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
            try:
                validate_export(envelope,self.enrollment,self.now())
                claimed=self.vm.claim(envelope,row['claim_id'])
            except (ValueError,RuntimeError) as error:
                raise type(error)(f'{error}; operation {op} was never sent, and --cancel can retire it') from None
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
            if self.marked(envelope) not in (None,'ready'):
                raise ValueError('Unresolved draft transition; run --mark-ready to reconcile it before integration')
            # However this PR left draft, a head published without hosted CI must still have none.
            if self.skips_ci(envelope):self.no_hosted_runs(envelope)
            from .publisher import plain
            title=plain(self.api(envelope,f"/pulls/{envelope['evidence']['pr']}").get('title') or '',120) or 'Integrate reviewed candidate'
            # Persist BEFORE sending. Only the successful compare-and-set owner may send.
            with self.queue.transaction():
                validate_export(envelope,self.enrollment,self.now())
                changed=self.queue.db.execute("UPDATE broker_operations SET status='sent' WHERE id=? AND status='claimed'",(op,)).rowcount
            if changed:
                response=self.api(envelope,f"/pulls/{envelope['evidence']['pr']}/merge-async",'PUT',
                    {'sha':envelope['evidence']['head'],'merge_method':'merge','merge_action':'direct_merge',
                     'bypass_rules':False,'commit_title':title+' [skip ci]'})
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
                pr=None if outcome else self.api(envelope,f"/pulls/{envelope['evidence']['pr']}")
                # A person closing the PR is definitive: GitHub cannot merge a closed one.
                if pr and pr.get('state')=='closed':outcome=self.merged(envelope) or {'status':'refused','reason':'closed_unmerged'}
                # Nor can it merge the requested head once someone has pushed another one.
                elif pr and not self.unchanged(pr,envelope):outcome=self.merged(envelope) or {'status':'refused','reason':'taken_over'}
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
        row=self.row(identity(operation));envelope=json.loads(row['envelope'])
        if row['status']=='claim_intent':
            # Nothing was sent. The VM settles whether the claim landed, and if
            # not makes the export permanently unclaimable before the lane frees.
            settled=self.vm.retire(envelope,row['claim_id']);exact={k:row[k] for k in ('digest','claim_id')}|{'operation_id':operation}
            if settled=={**exact,'status':'retired'}:
                with self.queue.transaction():
                    self.queue.db.execute("UPDATE broker_operations SET status='acknowledged',outcome=? WHERE id=? AND status='claim_intent'",
                        (json.dumps({'status':'refused','reason':'cancelled_before_send'},sort_keys=True),operation))
                return {'operation_id':operation,'status':'acknowledged'}
            if settled!={**exact,'status':'claimed'}:raise ValueError('VM did not settle the unsent claim')
            with self.queue.transaction():
                self.queue.db.execute("UPDATE broker_operations SET status='claimed' WHERE id=? AND status='claim_intent'",(operation,))
        with self.queue.transaction():
            row=self.row(operation)
            if row['status']!='claimed':raise ValueError('Only a confirmed unsent host claim can be cancelled')
            outcome={'status':'refused','reason':'cancelled_before_send'}
            self.queue.db.execute("UPDATE broker_operations SET status='terminal',outcome=? WHERE id=? AND status='claimed'",
                                  (json.dumps(outcome,sort_keys=True),operation))
        return self.step(json.loads(row['envelope']))

    def marked(self,envelope):
        e=envelope['evidence']
        row=self.queue.db.execute('SELECT status FROM broker_ready WHERE repository=? AND pr=? AND head=?',
                                  (e['repository'].lower(),e['pr'],e['head'])).fetchone()
        return row['status'] if row else None

    def skips_ci(self,envelope):
        message=self.api(envelope,'/git/commits/'+envelope['evidence']['head']).get('message')
        return isinstance(message,str) and '[skip ci]' in message.split('\n',1)[0]

    def no_hosted_runs(self,envelope):
        runs=self.api(envelope,f"/actions/runs?head_sha={envelope['evidence']['head']}&per_page=1")
        if type(runs.get('total_count')) is not int or runs['total_count']!=0:
            raise ValueError('Hosted run observed or unknown for this head; spending policy requires inspection')

    def mark_ready(self,operation,events):
        """Deliberately move one claimed, fully reviewed draft to ready; never merge it.

        One mutation is journaled before sending and is never repeated. Uncertain
        outcomes are settled by reading the PR.
        """
        if events!='push_pull_request_only':
            raise ValueError('Operator must review that ready_for_review starts only skippable pull_request workflows')
        row=self.row(identity(operation));envelope=json.loads(row['envelope']);e=envelope['evidence']
        if row['status']!='claimed':raise ValueError('Only a confirmed unsent host claim can leave draft')
        if self.marked(envelope) is None:
            validate_export(envelope,self.enrollment,self.now())
            if self.vm.validate(envelope,row['claim_id'])!={'operation_id':operation,'digest':row['digest'],
                    'claim_id':row['claim_id'],'status':'claimed'}:
                raise ValueError('Current VM claim/authority unavailable before send')
            self.ready(envelope,draft=True)
            if not self.skips_ci(envelope):
                raise ValueError('Published head has no reviewed skip instruction')
            self.no_hosted_runs(envelope)
            node=self.api(envelope,f"/pulls/{e['pr']}").get('node_id')
            if not isinstance(node,str) or not NODE.fullmatch(node):raise ValueError('Exact PR node identity required')
            with self.queue.transaction():
                validate_export(envelope,self.enrollment,self.now())
                if self.row(operation)!=row:raise ValueError('Host claim changed before the draft transition')
                self.queue.db.execute("INSERT INTO broker_ready VALUES(?,?,?,'intent',?)",
                                      (e['repository'].lower(),e['pr'],e['head'],self.now()))
            self.transport.request('POST','graphql',{'query':READY_MUTATION,'variables':{'id':node}})
        pr=self.api(envelope,f"/pulls/{e['pr']}");self.pr_identity(pr,envelope)
        if pr.get('state')!='open' or pr.get('draft') is not False:
            raise ValueError('Draft transition unconfirmed; inspect the PR, this request is never repeated')
        self.no_hosted_runs(envelope)
        with self.queue.transaction():
            self.queue.db.execute("UPDATE broker_ready SET status='ready',updated=? WHERE repository=? AND pr=? AND head=?",
                                  (self.now(),e['repository'].lower(),e['pr'],e['head']))
        return {'operation_id':operation,'status':'ready_for_review'}

    def candidate(self,request,fetch):
        """Report current facts and two raw commits for one enrolled PR. Reads only."""
        policy=self.enrollment['policy']
        project=Project(self.enrollment['project'],Path('/unused'),policy['repository'],policy['base'],('reviewer',))
        routine_policy(policy,project)
        if (not isinstance(request,dict) or set(request)!={'schema','controller_id','project','author_task','approval_digest','pr','head','base'}
                or type(request['schema']) is not int or request['schema']!=1
                or request['controller_id']!=self.enrollment['controller_id'] or request['project']!=project.name
                or not isinstance(request['approval_digest'],str) or not HEX.fullmatch(request['approval_digest'])
                or any(not isinstance(request[k],str) or not SHA.fullmatch(request[k]) for k in ('head','base'))):
            raise ValueError('VM candidate request differs from the host enrollment')
        for key in ('author_task','pr'):integer(request[key],1,2**63-1,key)
        envelope={'evidence':{'repository':policy['repository'],'pr':request['pr']},'target':policy['base']}
        repo=self.api(envelope,'')
        if (repo.get('id')!=policy['repository_id'] or repo.get('full_name')!=policy['repository'] or repo.get('private') is not True
                or repo.get('archived') is not False or self.transport.request('GET','user').get('id')!=policy['account_id']):
            raise ValueError('Allowlisted repository or account mismatch')
        def observe():
            pr=self.api(envelope,f"/pulls/{request['pr']}");head=(pr.get('head') or {}).get('sha')
            envelope['evidence']['head']=head
            if pr.get('number')!=request['pr']:raise ValueError('Requested PR unavailable')
            base=self.api(envelope,'/git/ref/heads/'+quote(policy['base'],safe='')).get('object',{}).get('sha')
            state='MERGED' if pr.get('merged') is True else {'open':'OPEN','closed':'CLOSED'}.get(pr.get('state'))
            try:self.pr_identity(pr,envelope)
            except (ValueError,AttributeError):state='CHANGED'
            return pr,{'state':state,'head':head,'base':base,'candidate':None}
        pr,observation=observe();commits=[]
        if observation['state']=='OPEN' and all(observation[k]==request[k] for k in ('head','base')):
            # GitHub computes the test merge in the background; a later run can read it.
            if pr.get('mergeable') is None:return {'author_task':request['author_task'],'status':'mergeability_pending'}
            candidate=pr.get('merge_commit_sha')
            if pr['mergeable'] is not True or not isinstance(candidate,str) or not SHA.fullmatch(candidate):
                raise ValueError('Current mergeable candidate required')
            commits=[base64.b64encode(raw).decode() for raw in fetch(policy['repository'],[request['head'],candidate])]
            again,current=observe()
            if current!=observation or again.get('merge_commit_sha')!=candidate:raise ValueError('PR changed while reading its candidate')
            observation['candidate']=candidate
        return self.vm.candidate({'author_task':request['author_task'],'approval_digest':request['approval_digest'],
                                  'observation':observation,'commits':commits})

    def ready(self,envelope,*,draft=False):
        e=envelope['evidence'];p=self.enrollment['policy'];number=e['pr']
        repo=self.api(envelope,'');account=self.transport.request('GET','user')
        if (repo.get('id')!=p['repository_id'] or repo.get('full_name')!=p['repository']
                or repo.get('private') is not True or repo.get('archived') is not False
                or repo.get('allow_merge_commit') is not True or account.get('id')!=p['account_id']):
            raise ValueError('Allowlisted repository/account/method mismatch')
        pr=self.api(envelope,f'/pulls/{number}')
        self.pr_identity(pr,envelope)
        if not draft and pr.get('draft') is True:
            raise ValueError('Draft PR refused; run the deliberate --mark-ready operation '+envelope['operation_id'])
        if pr.get('state')!='open' or pr.get('draft') is not draft or pr.get('mergeable') is not True or pr.get('merge_commit_sha')!=e['candidate']:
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

    def unchanged(self,pr,envelope):
        return pr.get('head',{}).get('sha')==envelope['evidence']['head'] and pr.get('base',{}).get('ref')==envelope['target']

    def pr_identity(self,pr,envelope,*,exact=True):
        e=envelope['evidence'];p=self.enrollment['policy']
        if (pr.get('number')!=e['pr'] or (exact and not self.unchanged(pr,envelope))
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
            if not outcome or (outcome['status']=='merged' and details.get('sha')!=outcome['commit']):raise ValueError('Reported merge is not independently verified')
            self.terminal(envelope['operation_id'],outcome)
        elif status=='failed':
            # A failure is authoritative only for a previously recorded request.
            if not self.row(envelope['operation_id'])['request_id']:raise ValueError('Unbound refusal; retain uncertain lane')
            self.terminal(envelope['operation_id'],{'status':'refused','reason':'server_refused'})
        elif status=='enqueued':raise ValueError('Unexpected merge queue admission; retain lane until actual merge')
        else:raise ValueError('Unrecognized merge response; retain uncertain lane')

    def merged(self,envelope):
        e=envelope['evidence'];pr=self.api(envelope,f"/pulls/{e['pr']}")
        self.pr_identity(pr,envelope,exact=False)
        if pr.get('merged') is not True:return None
        if not self.unchanged(pr,envelope):return {'status':'refused','reason':'merged_differently'}
        sha=pr.get('merge_commit_sha')
        if not isinstance(sha,str) or not SHA.fullmatch(sha):raise ValueError('Merged commit unavailable')
        commit=self.api(envelope,'/git/commits/'+sha)
        parents=[p.get('sha') for p in commit.get('parents',[])]
        if commit.get('sha')!=sha or not parents:raise ValueError('Merged commit unavailable')
        if parents==[e['base'],e['head']] and commit.get('tree',{}).get('sha')!=e['tree']:
            # The reviewed parents cannot honestly produce another tree.
            raise ValueError('Merged tree differs; retain lane and escalate')
        if parents!=[e['base'],e['head']]:
            # A person merged it another way, or other code landed at the same moment. The PR is
            # finished either way, but this is never reported as the reviewed result.
            return {'status':'refused','reason':'merged_differently'}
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
        if method=='POST':
            if (path!='graphql' or not isinstance(payload,dict) or set(payload)!={'query','variables'} or payload['query']!=READY_MUTATION
                    or set(payload['variables'])!={'id'} or not NODE.fullmatch(str(payload['variables']['id']))):
                raise ValueError('Broker transport only permits the fixed ready-for-review mutation')
        elif method=='PATCH':
            if payload!={'state':'closed'} or not re.fullmatch(r'repos/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pulls/[1-9][0-9]*',path):
                raise ValueError('Broker transport only permits closing one exact PR')
        elif method=='DELETE':
            if payload is not None or not re.fullmatch(r'repos/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/git/refs/heads/'+BRANCH,path):
                raise ValueError('Broker transport only permits removing a branch KikiOps named')
        elif method not in ('GET','PUT') or (method=='PUT' and not re.fullmatch(r'repos/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pulls/[1-9][0-9]*/merge-async',path)):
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
        except (OSError,subprocess.TimeoutExpired):raise Unreachable('GitHub outcome uncertain; reconcile with GET only') from None
        if result.returncode or len(result.stdout)>8_000_000:raise request_failed('GitHub unavailable or outcome uncertain; retain lane',result.stderr)
        if method=='DELETE':return {}
        try:value=json.loads(result.stdout)
        except ValueError:raise RuntimeError('GitHub response unavailable; retain lane') from None
        if method=='POST' and (not isinstance(value,dict) or value.get('errors')):raise RuntimeError('Draft transition outcome uncertain; read the PR')
        return value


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
        data=json.dumps(request,sort_keys=True,allow_nan=False).encode()
        if len(data)>20_000:raise ValueError('Bridge request exceeds limit')
        # The export may read the whole prepared history once, which takes over a minute for a large project.
        return self._run('integration-bridge',input=data,limit=402_000 if request.get('action') in ('publication','changes') else 20_000,
                         timeout=300 if request.get('action')=='publication' else 90)

    def start_session(self):return self._run('autopilot-session')
    def accept_base(self,old,new,pack):return self._run('accept-base','--from',old,'--to',new,stdin=pack,timeout=900)

    def _run(self,command,*args,limit=20_000,timeout=90,**source):
        import os
        import subprocess
        s=self.settings
        argv=[s['limactl'],'shell','--workdir',s['source'],'--preserve-env=false','--reconnect=false',s['vm'],'--',
                 '/usr/bin/python3','-m','kikiops','--config',s['config'],command,s['project'],*args]
        env={k:os.environ[k] for k in ('HOME','USER','LOGNAME','PATH','TMPDIR','LANG','LC_ALL') if k in os.environ}
        if not source:source={'stdin':subprocess.DEVNULL}
        try:result=subprocess.run(argv,capture_output=True,env=env,timeout=timeout,**source)
        except (OSError,subprocess.TimeoutExpired):raise RuntimeError('VM bridge outcome unknown; retain durable host intent') from None
        if result.returncode or len(result.stdout)>limit:raise RuntimeError('VM bridge unavailable; inspect privately')
        try:return json.loads(result.stdout)
        except ValueError:raise RuntimeError('Invalid bounded bridge response') from None

    def publication(self,author_task):return self.call({'action':'publication','author_task':author_task})
    def ack_publication(self,author_task,approval_digest,receipt):
        return self.call({'action':'publication_ack','author_task':author_task,'approval_digest':approval_digest,'receipt':receipt})
    def next(self):return self.call({'action':'next'})
    def next_candidate(self):return self.call({'action':'next_candidate'})
    def candidate(self,request):return self.call({'action':'candidate','request':request})
    def claim(self,envelope,claim):
        return self.call({'action':'claim','operation_id':envelope['operation_id'],'digest':digest(envelope),'claim_id':claim})
    def validate(self,envelope,claim):
        return self.call({'action':'validate','operation_id':envelope['operation_id'],'digest':digest(envelope),'claim_id':claim})
    def retire(self,envelope,claim):
        return self.call({'action':'retire','operation_id':envelope['operation_id'],'digest':digest(envelope),'claim_id':claim})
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
    if action=='next_candidate' and set(request)=={'action'}:
        from .correction import integration_request
        return integration_request(queue,project)
    if action=='candidate' and set(request)=={'action','request'}:
        from .store import controller_lock
        from .correction import accept_candidate
        with controller_lock(config.state):return accept_candidate(queue,config,project,request['request'])
    if action in ('next_publication','next_abandoned','observe','changes') and set(request)=={'action'}:
        from . import autonomy,autopilot
        from .validation_queue import project_plan
        if action=='next_abandoned':return autonomy.abandoned(queue,project)
        if action=='observe':return autopilot.observe(queue,config,project)
        if action=='changes':return {'text':autonomy.markdown(queue)}
        row=queue.db.execute("""SELECT p.author_task,p.approval,t.status,c.approval AS checks FROM correction_publications p JOIN tasks t ON t.id=p.author_task
            JOIN correction_continuations c ON c.author_task=p.author_task
            WHERE p.status='ready' AND json_extract(p.approval,'$.project')=? ORDER BY p.updated,p.author_task LIMIT 1""",(project.name,)).fetchone()
        if row is None:return None
        # Rotate on selection, so one PR that cannot be sent never starves the others.
        queue.db.execute('UPDATE correction_publications SET updated=? WHERE author_task=?',(time.time(),row['author_task']))
        # Evidence from checks that have changed since authorizes nothing new. The host only settles what it already sent.
        outdated=digest(project_plan(config,project))!=json.loads(row['checks'])['validation_plan_digest']
        return {'author_task':row['author_task'],'approval_digest':digest(json.loads(row['approval'])),'withdrawn':outdated or row['status']!='waiting_owner'}
    if action=='publication_unsent' and set(request)=={'action','author_task','approval_digest'}:
        from .correction import block_unsent
        block_unsent(queue,project,integer(request['author_task'],1,2**63-1,'author_task'),request['approval_digest'])
        return {'author_task':request['author_task'],'status':'blocked'}
    if action=='publication_taken' and set(request)=={'action','author_task','approval_digest','pr'}:
        from .correction import block_taken
        block_taken(queue,project,integer(request['author_task'],1,2**63-1,'author_task'),request['approval_digest'],request['pr'])
        return {'author_task':request['author_task'],'status':'blocked'}
    if action=='editing' and set(request)=={'action','paths'}:
        from .autonomy import set_editing
        return {'paths':set_editing(queue,project,request['paths'])}
    if action=='abandoned_ack' and set(request)=={'action','author_task','pr','closed'} and type(request['closed']) is bool:
        from .autonomy import acknowledge_abandoned
        acknowledge_abandoned(queue,project,request['author_task'],request['pr'],request['closed']);return {'pr':request['pr']}
    if action=='decide' and set(request)=={'action','finding','approve'} and type(request['approve']) is bool:
        from .autonomy import decide
        decide(queue,project,integer(request['finding'],1,2**63-1,'finding'),request['approve']);return {'finding':request['finding']}
    if action=='next' and set(request)=={'action'}:
        row=queue.db.execute("""SELECT o.envelope FROM merge_operations o JOIN merge_train t ON t.id=o.ticket_id
            WHERE o.status='ready' AND t.status='reserved' AND t.revision=o.revision AND t.repository=? AND t.target=?
            ORDER BY o.rowid LIMIT 1""",(project.repository.lower(),project.base)).fetchone()
        return json.loads(row['envelope']) if row else None
    if action=='claim' and set(request)=={'action','operation_id','digest','claim_id'}:
        return integration.claim_operation(queue,project,request['operation_id'],request['digest'],request['claim_id'],config=config)
    if action=='retire' and set(request)=={'action','operation_id','digest','claim_id'}:
        return integration.retire_operation(queue,project,request['operation_id'],request['digest'],request['claim_id'])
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


def host_settings(path):
    """Read one private host broker configuration; returns it with its state folder."""
    from .config import read_private
    outside_source(path)
    raw=json.loads(read_private(path,32_000))
    keys={'schema','state','limactl','vm','source','config','project','enrollment'}
    if not isinstance(raw,dict) or set(raw)-{'ready_events'}!=keys or type(raw['schema']) is not int or raw['schema']!=1:
        raise ValueError('Invalid private host broker configuration')
    state=outside_source(raw['state']);source=Path(__file__).resolve().parent.parent
    if state==source or source in state.parents or state==path.resolve().parent:
        raise ValueError('Host broker state must remain outside source and private configuration')
    if raw['enrollment']['project']!=raw['project']:raise ValueError('VM project and enrollment differ')
    return raw,state


def run_host(path,*,cancel=None,mark_ready=None):
    from .correction import MAX_COMMIT_BYTES
    from .revisions import fetch_commits
    from .store import Queue
    raw,state=host_settings(path)
    bridge=LimaBridge(raw);queue=Queue(state)
    try:
        broker=Broker(queue,raw['enrollment'],bridge,GhMergeTransport())
        if cancel is not None:return broker.cancel(cancel)
        if mark_ready is not None:return broker.mark_ready(mark_ready,raw.get('ready_events'))
        pending=queue.db.execute("SELECT 1 FROM broker_operations WHERE status!='acknowledged'").fetchone()
        if pending:return broker.step()
        envelope=bridge.next()
        if envelope:return broker.step(envelope)
        request=bridge.next_candidate()
        if not request:return {'status':'idle'}
        return broker.candidate(request,lambda repository,revisions:fetch_commits(state,repository,revisions,limit=MAX_COMMIT_BYTES))
    finally:queue.close()
