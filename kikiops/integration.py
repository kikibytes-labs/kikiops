"""Controller-owned routine review evidence. Models never supply authority or identities."""
from __future__ import annotations

from copy import deepcopy
import json
import re
import time
import uuid
from .config import integer, REPO, NAME
from .github import SHA
from .local_validation import digest
from .store import task_input_digest

DECISIONS=['merge','changes_requested','checks_needed','escalate']
HEX=re.compile(r'^[0-9a-f]{64}$')
BINDING={'repository','pr','head','base','candidate','tree','diff_digest','policy_digest',
         'validation_plan_digest','validation_receipt_digest'}


def routine_policy(raw,project):
    keys={'schema','mode','enabled','repository','repository_id','base','account_id',
          'validation_plan_digest','workflow_tree_digest','review_hours'}
    if (not isinstance(raw,dict) or set(raw)!=keys or type(raw['schema']) is not int or raw['schema']!=2
            or raw['mode']!='distinct_task_executions' or raw['enabled'] is not True
            or raw['repository']!=project.repository or raw['base']!=project.base
            or 'reviewer' not in project.roles):
        raise ValueError('Explicit matching solo-owner integration policy required')
    if not isinstance(raw['repository'],str) or not REPO.fullmatch(raw['repository']):raise ValueError('Invalid policy repository')
    if not isinstance(raw['base'],str) or not NAME.fullmatch(raw['base']):raise ValueError('Simple allowlisted target branch required')
    for key in ('repository_id','account_id'):integer(raw[key],1,2**63-1,key)
    integer(raw['review_hours'],1,24,'review_hours')
    for key in ('validation_plan_digest','workflow_tree_digest'):
        if not isinstance(raw[key],str) or not HEX.fullmatch(raw[key]):raise ValueError('Exact policy digests required')
    return raw


def review_schema():
    from .runner import SCHEMA
    schema=deepcopy(SCHEMA)
    schema['properties'].update({'decision':{'type':'string','enum':DECISIONS},
                                 'product_change':{'type':'boolean'},'blocking_findings':{'type':'boolean'}})
    schema['required']+=['decision','product_change','blocking_findings']
    return schema


def validate_review(report):
    from .runner import validate
    extra={'decision','product_change','blocking_findings'}
    if not isinstance(report,dict) or set(report)!=set(review_schema()['required']):
        raise ValueError('Explicit structured integration decision required; legacy reports are advisory')
    validate({k:v for k,v in report.items() if k not in extra})
    if (report['decision'] not in DECISIONS
            or type(report['product_change']) is not bool or type(report['blocking_findings']) is not bool):
        raise ValueError('Invalid integration review decision')
    return report


def merge_recommended(report):
    validate_review(report)
    return (report['decision']=='merge' and report['status']=='complete' and report['risk'] in ('LOW','MEDIUM')
            and report['product_change'] is False and report['blocking_findings'] is False)


def validate_binding(binding,project,policy):
    if not isinstance(binding,dict) or set(binding)!=BINDING or binding['repository']!=project.repository:
        raise ValueError('Exact integration coordinates required')
    integer(binding['pr'],1,2**31-1,'pr')
    for key in ('head','base','candidate','tree'):
        if not isinstance(binding[key],str) or not SHA.fullmatch(binding[key]):raise ValueError('Exact Git identities required')
    for key in BINDING-{'repository','pr','head','base','candidate','tree'}:
        if not isinstance(binding[key],str) or not HEX.fullmatch(binding[key]):raise ValueError('Exact evidence digest required')
    if binding['policy_digest']!=digest(policy) or binding['validation_plan_digest']!=policy['validation_plan_digest']:
        raise ValueError('Integration policy or validation plan changed')
    return binding


def execution(queue,task_id,*,execution_id=None):
    integer(task_id,1,2**63-1,'task')
    task=queue.db.execute('SELECT * FROM tasks WHERE id=?',(task_id,)).fetchone()
    if not task or not task['result']:raise ValueError('Task has no controller-recorded result')
    rows=queue.db.execute('SELECT * FROM executions WHERE task_id=? ORDER BY started DESC,rowid DESC LIMIT 1',(task_id,)).fetchall()
    if not rows:raise ValueError('Live controller execution provenance missing')
    run=dict(rows[0]);task=dict(task)
    if (execution_id is not None and run['id']!=execution_id or run['status']!=task['status']
            or run['status'] not in ('complete','waiting_owner') or run['provider'] not in ('codex','claude')
            or run['input_digest']!=task_input_digest(task) or run['result_digest']!=digest(json.loads(task['result']))
            or type(run['finished']) not in (int,float) or run['finished']<run['started']):
        raise ValueError('Execution provenance changed or is incomplete')
    return task,run


def attest(queue,project,policy,review_task,binding,*,now=None):
    """Produce evidence from live records; caller must also prove the exact candidate and tests."""
    now=time.time() if now is None else now
    routine_policy(policy,project);validate_binding(binding,project,policy)
    with queue.transaction():
        review,review_run=execution(queue,review_task)
        payload=json.loads(review['payload']);report=validate_review(json.loads(review['result']))
        if (review['project']!=project.name or review['role']!='reviewer' or review['status']!='complete'
                or set(payload)!={'kind','binding','author_task','author_execution'}
                or payload['kind']!='integration_review' or payload['binding']!=binding
                or payload['author_task']==review_task or not merge_recommended(report)):
            raise ValueError('Independent current candidate review did not authorize routine integration')
        author,author_run=execution(queue,payload['author_task'],execution_id=payload['author_execution'])
        if (author['project']!=project.name or author['role']=='reviewer'
                or json.loads(author['payload']).get('kind') not in ('proposal','defect_proposal')
                or author_run['id']==review_run['id'] or author_run['finished']>review_run['started']):
            raise ValueError('Separate completed author execution required before review')
        expires=review_run['finished']+policy['review_hours']*3600
        if not review_run['finished']<=now<expires:raise ValueError('Review evidence expired or future-dated')
        controller=queue.control('controller_id')
        if str(uuid.UUID(controller))!=controller:raise ValueError('Controller enrollment identity invalid')
        return {'schema':1,'controller_id':controller,**binding,'author_task':author['id'],
                'author_execution':author_run['id'],'author_result_digest':author_run['result_digest'],
                'review_task':review_task,'review_execution':review_run['id'],'review_result_digest':review_run['result_digest'],
                'decision':report['decision'],'risk':report['risk'],'product_change':False,'blocking_findings':False,
                'reviewed_at':review_run['finished'],'expires_at':expires}


def tree_entries(project,revision):
    from .runner import git
    raw=git(project.path,'ls-tree','-r','-z',revision)
    if len(raw)>8_000_000:raise ValueError('Tree inventory exceeds integration bound')
    rows={}
    for row in raw.split(b'\0'):
        if not row:continue
        metadata,path=row.split(b'\t',1)
        mode,kind,oid=metadata.decode('ascii').split(' ')
        name=path.decode('utf-8')
        if name in rows or not SHA.fullmatch(oid):raise ValueError('Invalid exact Git tree')
        rows[name]=[mode,kind,oid]
    return rows


def workflow_digest(entries):
    return digest([[name,*entry] for name,entry in sorted(entries.items()) if name.startswith('.github/workflows/')])


def candidate_evidence(queue,config,project,policy,plan,author_task,*,pr,head,base,candidate,evidence_reader=None):
    """Prove the entire candidate is exactly one completed author's scoped patch."""
    from . import proposal
    from .correction import base_allowed
    from .runner import git, current_base
    from .publisher import materialize_replacements, sha_blob
    from .local_validation import run_local, validate_plan
    from .validation_queue import compact
    routine_policy(policy,project);plan=validate_plan(plan,project)
    for oid in (head,base,candidate):
        if not isinstance(oid,str) or not SHA.fullmatch(oid):raise ValueError('Exact candidate commits required')
    if digest(plan)!=policy['validation_plan_digest'] or current_base(project)!=base:
        raise ValueError('Current local target and exact validation plan required')
    author,run=execution(queue,author_task)
    payload=json.loads(author['payload']);manifest=json.loads(author['result']).get('proposal')
    if (author['project']!=project.name or author['role']=='reviewer' or author['status']!='waiting_owner'
            or payload.get('kind') not in ('proposal','defect_proposal') or not isinstance(manifest,dict)
            or manifest.get('author_task')!=author_task or manifest.get('head')!=payload.get('head')
            or not base_allowed(queue,project,author_task,manifest,base) or sorted(payload.get('paths',[]))!=manifest.get('paths')):
        raise ValueError('Completed exact-base author proposal required')
    if payload['kind']=='defect_proposal':
        if project.defect_policy!='evidence_backed_proposals' or manifest.get('defect')!=payload.get('defect'):
            raise ValueError('Defect policy or original evidence changed')
    elif 'defect' in manifest:raise ValueError('Proposal kind changed')
    patch=proposal.load_verified(config.state,manifest,project.name)
    originals=proposal.read_scoped(project,base,sorted(manifest['originals']),git)
    if {p:proposal.digest(v.encode()) for p,v in originals.items()}!=manifest['originals']:
        raise ValueError('Proposal originals changed')
    replacements=materialize_replacements(originals,patch)
    base_entries=tree_entries(project,base);expected=dict(base_entries)
    for replacement in replacements:
        expected[replacement['path']]=['100644','blob',sha_blob(replacement['replacement'])]
    if (tree_entries(project,head)!=expected or tree_entries(project,candidate)!=expected
            or git(project.path,'show','-s','--format=%P',head).decode().strip().split()!=[base]
            or git(project.path,'show','-s','--format=%P',candidate).decode().strip().split()!=[base,head]):
        raise ValueError('Candidate tree or ordered parents differ from the actual author patch')
    if workflow_digest(base_entries)!=policy['workflow_tree_digest'] or workflow_digest(expected)!=policy['workflow_tree_digest']:
        raise ValueError('Workflow configuration changed; renewed spending review required')
    full_diff=git(project.path,'diff','--text','--no-ext-diff','--no-textconv','--no-color',base,candidate,'--')
    if not full_diff or len(full_diff)>200_000:raise ValueError('Full candidate diff exceeds review bounds')
    from .validation_queue import correction_checks
    checks=correction_checks(plan,payload.get('defect'),full=True)
    report=compact((evidence_reader or run_local)(project,config.state,plan,candidate,base,
                   evidence_only=True,execute=False,targeted=False,**({'checks':checks} if checks else {})),plan,project,candidate,base,evidence_only=True)
    if report['status']!='full_passed' or report['includes_supplied_base'] is not True:
        raise ValueError('Full current candidate validation required')
    binding={'repository':project.repository,'pr':pr,'head':head,'base':base,'candidate':candidate,
             'tree':git(project.path,'rev-parse',candidate+'^{tree}').decode().strip(),
             'diff_digest':proposal.digest(full_diff),'policy_digest':digest(policy),
             'validation_plan_digest':digest(plan),'validation_receipt_digest':digest(report)}
    validate_binding(binding,project,policy)
    return {'binding':binding,'author_task':author_task,'author_execution':run['id'],'validation':report}


def project_policy(project):
    from .config import read_private
    if project.integration_policy is None:raise ValueError('Solo-owner integration policy is not configured')
    return routine_policy(json.loads(read_private(project.integration_policy,32_000)),project)


def review_context(queue,config,project,payload):
    from .validation_queue import project_plan
    if (not isinstance(payload,dict) or set(payload)!={'kind','binding','author_task','author_execution'}
            or payload['kind']!='integration_review'):
        raise ValueError('Invalid exact-candidate review task')
    policy=project_policy(project);binding=validate_binding(payload['binding'],project,policy)
    verified=candidate_evidence(queue,config,project,policy,project_plan(config,project),payload['author_task'],
                               **{k:binding[k] for k in ('pr','head','base','candidate')})
    if verified['binding']!=binding or verified['author_execution']!=payload['author_execution']:
        raise ValueError('Candidate evidence changed since review scheduling')
    return verified


def enqueue_review(queue,config,project,author_task,*,pr,head,base,candidate,priority='P2'):
    from .validation_queue import project_plan
    proof=candidate_evidence(queue,config,project,project_policy(project),project_plan(config,project),author_task,
                             pr=pr,head=head,base=base,candidate=candidate)
    payload={'kind':'integration_review',**{k:proof[k] for k in ('binding','author_task','author_execution')}}
    return queue.enqueue(project.name,'reviewer','integration-review:'+digest(payload),priority,
                         'Independent exact-candidate integration review',payload)


def initialize(queue):
    from .merge_train import SCHEMA
    queue.db.executescript(SCHEMA+'''
    CREATE TABLE IF NOT EXISTS merge_operations (
        id TEXT PRIMARY KEY, ticket_id INTEGER NOT NULL, revision INTEGER NOT NULL,
        envelope TEXT NOT NULL, digest TEXT NOT NULL, status TEXT NOT NULL,
        claim_id TEXT, outcome TEXT,
        UNIQUE(ticket_id,revision)
    );
    ''')


def unclaimed(queue,ticket_id):
    exists=queue.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='merge_operations'").fetchone()
    if exists and queue.db.execute("SELECT 1 FROM merge_operations WHERE ticket_id=? AND status='claimed'",(ticket_id,)).fetchone():
        raise ValueError('Host broker owns an unresolved operation; reconcile it before changing this ticket')


def operation(queue,project,operation_id):
    from .merge_train import ticket
    if not isinstance(operation_id,str) or str(uuid.UUID(operation_id))!=operation_id:raise ValueError('Invalid operation identity')
    row=queue.db.execute('SELECT * FROM merge_operations WHERE id=?',(operation_id,)).fetchone()
    if not row:raise ValueError('Unknown immutable merge operation')
    ticket(queue,project,row['ticket_id'])
    return dict(row)


def prepare_operation(queue,config,project,ticket_id,revision,review_task):
    from .merge_train import ticket,same_revision
    initialize(queue)
    before=ticket(queue,project,ticket_id);same_revision(before,revision,('reserved',))
    review,_=execution(queue,review_task);payload=json.loads(review['payload'])
    proof=review_context(queue,config,project,payload)
    policy=project_policy(project)
    evidence=attest(queue,project,policy,review_task,proof['binding'])
    from .validation_queue import project_plan
    cache_seconds=project_plan(config,project)['cache_hours']*3600
    evidence['expires_at']=min(evidence['expires_at'],*(c['finished_at']+cache_seconds for c in proof['validation']['checks']))
    if time.time()>=evidence['expires_at']:raise ValueError('Validation expired before operation export')
    if any(evidence[k]!=before[k] for k in ('pr','head','base')):raise ValueError('Review does not match reservation')
    envelope={'schema':1,'operation_id':str(uuid.uuid4()),'project':project.name,
              'target':project.base,'ticket':ticket_id,'revision':revision,'evidence':evidence}
    encoded=json.dumps(envelope,sort_keys=True,allow_nan=False)
    if len(encoded.encode())>16_000:raise ValueError('Merge export exceeds bound')
    with queue.transaction():
        if ticket(queue,project,ticket_id)!=before:raise ValueError('Reservation changed during preparation')
        previous=queue.db.execute('SELECT * FROM merge_operations WHERE ticket_id=? AND revision=?',(ticket_id,revision)).fetchone()
        if previous:
            old=json.loads(previous['envelope'])
            if old['evidence']!=evidence:raise ValueError('Immutable operation already prepared with different evidence')
            if previous['status']=='retired':raise ValueError('Operation was retired; release and queue the ticket again')
            return old
        queue.db.execute("INSERT INTO merge_operations(id,ticket_id,revision,envelope,digest,status) VALUES(?,?,?,?,?,'ready')",
                         (envelope['operation_id'],ticket_id,revision,encoded,digest(envelope)))
        queue.event('integration_exported',f'Ticket {ticket_id} revision {revision} prepared')
    return envelope


def refresh_operation(queue,config,project,envelope):
    if config is None:raise ValueError('Current controller configuration is required for a new claim')
    policy=project_policy(project)
    evidence=envelope['evidence']
    if evidence['policy_digest']!=digest(policy):raise ValueError('Integration policy changed or revoked')
    review,_=execution(queue,evidence['review_task'])
    proof=review_context(queue,config,project,json.loads(review['payload']))
    current=attest(queue,project,policy,evidence['review_task'],proof['binding'])
    if any(current[k]!=v for k,v in evidence.items() if k!='expires_at'):
        raise ValueError('Exported review or exact candidate evidence changed')


def claim_operation(queue,project,operation_id,envelope_digest,claim_id,*,config=None):
    from .merge_train import ticket,same_revision
    if not isinstance(claim_id,str) or str(uuid.UUID(claim_id))!=claim_id:raise ValueError('Invalid broker claim')
    before=operation(queue,project,operation_id)
    if before['status']=='ready':refresh_operation(queue,config,project,json.loads(before['envelope']))
    with queue.transaction():
        row=operation(queue,project,operation_id)
        if row!=before:raise ValueError('Operation changed during claim validation; inspect again')
        if row['digest']!=envelope_digest:raise ValueError('Immutable export digest mismatch')
        if row['status'] in ('claimed','acknowledged'):
            if row['claim_id']!=claim_id:raise ValueError('Operation belongs to another host claim')
            return {'operation_id':operation_id,'claim_id':claim_id,'digest':row['digest'],'status':row['status']}
        if row['status']!='ready':raise ValueError('Operation is not claimable')
        current=ticket(queue,project,row['ticket_id']);same_revision(current,row['revision'],('reserved',))
        envelope=json.loads(row['envelope']);evidence=envelope.get('evidence',envelope)
        if evidence['controller_id']!=queue.control('controller_id') or time.time()>=evidence['expires_at']:
            raise ValueError('Export expired or controller enrollment changed')
        if any(evidence[k]!=current[k] for k in ('head','base')):raise ValueError('Reservation changed')
        queue.db.execute("UPDATE merge_operations SET status='claimed',claim_id=? WHERE id=?",(claim_id,operation_id))
        queue.event('integration_claimed',f'Ticket {current["id"]} claimed by host broker')
        return {'operation_id':operation_id,'claim_id':claim_id,'digest':row['digest'],'status':'claimed'}


def retire_operation(queue,project,operation_id,envelope_digest,claim_id):
    """Settle one unsent host claim: report it if it landed, otherwise forbid it forever."""
    if not isinstance(claim_id,str) or str(uuid.UUID(claim_id))!=claim_id:raise ValueError('Invalid broker claim')
    with queue.transaction():
        row=operation(queue,project,operation_id)
        if row['digest']!=envelope_digest:raise ValueError('Immutable export digest mismatch')
        if (row['status']=='claimed' or row['claim_id']) and row['claim_id']!=claim_id:raise ValueError('Operation belongs to another host claim')
        if row['status'] not in ('ready','claimed','retired'):raise ValueError('Terminal operation cannot be retired')
        if row['status']=='ready' or not row['claim_id']:
            queue.db.execute("UPDATE merge_operations SET status='retired',claim_id=? WHERE id=?",(claim_id,operation_id))
            queue.event('integration_retired',f"Ticket {row['ticket_id']}: unsent export can no longer be claimed")
        return {'operation_id':operation_id,'digest':row['digest'],'claim_id':claim_id,
                'status':'claimed' if row['status']=='claimed' else 'retired'}


def validate_operation(queue,config,project,operation_id,envelope_digest,claim_id):
    from .merge_train import ticket,same_revision
    before=operation(queue,project,operation_id)
    if before['status']!='claimed' or before['claim_id']!=claim_id or before['digest']!=envelope_digest:
        raise ValueError('Existing exact host claim required')
    envelope=json.loads(before['envelope'])
    refresh_operation(queue,config,project,envelope)
    with queue.transaction():
        if operation(queue,project,operation_id)!=before:raise ValueError('Claim changed during authority validation')
        current=ticket(queue,project,before['ticket_id']);same_revision(current,before['revision'],('reserved',))
        if time.time()>=envelope['evidence']['expires_at']:raise ValueError('Exact review/test evidence expired before send')
    return {'operation_id':operation_id,'digest':envelope_digest,'claim_id':claim_id,'status':'claimed'}


def ack_operation(queue,project,operation_id,claim_id,outcome):
    from .merge_train import ticket,same_revision
    if not isinstance(outcome,dict) or outcome.get('status') not in ('merged','refused'):
        raise ValueError('Only a confirmed terminal broker outcome can release a reservation')
    if outcome['status']=='merged':
        if set(outcome)!={'status','commit','tree'} or any(not isinstance(outcome[k],str) or not SHA.fullmatch(outcome[k]) for k in ('commit','tree')):
            raise ValueError('Verified merge identity required')
    elif set(outcome)!={'status','reason'} or outcome['reason'] not in ('server_refused','cancelled_before_send','closed_unmerged','merged_differently','taken_over'):
        raise ValueError('Explicit definitive refusal required')
    encoded=json.dumps(outcome,sort_keys=True)
    with queue.transaction():
        row=operation(queue,project,operation_id)
        if row['claim_id']!=claim_id:raise ValueError('Broker acknowledgment claim mismatch')
        if row['status']=='acknowledged':
            if row['outcome']!=encoded:raise ValueError('Terminal acknowledgment changed')
            return outcome
        if row['status']!='claimed':raise ValueError('Operation was never claimed')
        current=ticket(queue,project,row['ticket_id']);same_revision(current,row['revision'],('reserved',))
        queue.db.execute("UPDATE merge_operations SET status='acknowledged',outcome=? WHERE id=?",(encoded,operation_id))
        queue.db.execute("UPDATE merge_train SET status='released',outcome=?,revision=revision+1,updated=? WHERE id=?",
                         (outcome['status'],time.time(),current['id']))
        queue.event('integration_acknowledged',f'Ticket {current["id"]}: {outcome["status"]}')
    return outcome
