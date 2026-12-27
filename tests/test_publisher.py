import base64
import json
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from kikiops.publisher import publish, publish_from_files, verify_bundle, canonical, sha_blob, materialize_replacements, prepare_bundle, save_bundle
from kikiops.proposal import build_patch, digest

REPO="example/private-fixture"
BASE="a"*40; TREE="b"*40; NEW="c"*40; HEAD="d"*40
OLD="def value():\n    return 1\n"
REPLACEMENT=OLD+"# Fixture comment\n"
PATH="helper.py"

def bundle():
    files=[{"path":PATH,"original_sha256":digest(OLD.encode()),"replacement":REPLACEMENT}]
    patch=build_patch({PATH:OLD},{"summary":"fixture","changes":files,"evidence":[]}).decode()
    sha=digest(patch.encode())
    plan={"format":1,"repository":REPO,"base_branch":"main","base_sha":BASE,"scope":[PATH],"proposal_digest":sha,"patch":patch,
          "author_task":1,"review_task":2,"review_digest":"f"*64,"risk":"LOW","branch":"kikiops/proposal-1-"+sha[:16],"files":files,"expires_at":1000+86400}
    return {"plan":plan,"plan_sha256":digest(canonical(plan))}

class Fake:
    def __init__(self,*,private=True,stale=False,extra=False,fail_pr=False):
        self.calls=[];self.private=private;self.stale=stale;self.extra=extra;self.fail_pr=fail_pr;self.branch=None;self.pr_created=False
    def pr(self):
        return {"number":12,"state":"open","draft":True,
                "head":{"sha":HEAD,"ref":self.branch,"repo":{"id":42}},
                "base":{"sha":BASE,"ref":"main","repo":{"id":42}}}
    def request(self,method,path,data=None):
        self.calls.append((method,path,data))
        prefix="repos/"+REPO
        if not path.startswith(prefix):raise AssertionError("Wrong destination")
        p=path[len(prefix):]
        if (method,p)==("GET",""):
            return {"id":42,"private":self.private,"full_name":REPO,"archived":False}
        if method=="GET" and p=="/git/ref/heads/main":return {"object":{"sha":"e"*40 if self.stale else BASE}}
        if method=="GET" and p=="/git/commits/"+BASE:return {"sha":BASE,"tree":{"sha":TREE}}
        if method=="GET" and p=="/git/commits/"+HEAD:return {"sha":HEAD,"tree":{"sha":NEW},"parents":[{"sha":BASE}]}
        if method=="GET" and p.startswith("/git/ref/heads/kikiops/"):
            return {"ref":"refs/heads/"+self.branch,"object":{"sha":HEAD}}
        if method=="GET" and p.startswith("/pulls?"):return [self.pr()] if self.pr_created else []
        if method=="GET" and p=="/pulls/12":return self.pr()
        if method=="GET" and p.startswith("/git/trees/"):
            text=REPLACEMENT if NEW in p else OLD
            items=[{"path":PATH,"type":"blob","mode":"100644","sha":sha_blob(text)}]
            if self.extra and NEW in p:items.append({"path":"other.py","type":"blob","mode":"100644","sha":sha_blob(text)})
            return {"truncated":False,"tree":items}
        if method=="GET" and p=="/git/blobs/"+sha_blob(OLD):
            return {"sha":sha_blob(OLD),"encoding":"base64","content":base64.b64encode(OLD.encode()).decode()}
        if method=="GET" and p.startswith("/git/matching-refs/"):return []
        if (method,p)==("POST","/git/trees"):
            assert data["base_tree"]==TREE and data["tree"]==[{"path":PATH,"mode":"100644","type":"blob","content":REPLACEMENT}]
            return {"sha":NEW}
        if (method,p)==("POST","/git/commits"):return {"sha":HEAD,"tree":{"sha":NEW},"parents":[{"sha":BASE}]}
        if (method,p)==("POST","/git/refs"):
            assert data["ref"].startswith("refs/heads/kikiops/proposal-")
            self.branch=data["ref"].removeprefix("refs/heads/")
            return {"ref":data["ref"],"object":{"sha":HEAD}}
        if (method,p)==("POST","/pulls"):
            assert data["draft"] is True and data["base"]=="main"
            if self.fail_pr:raise RuntimeError("uncertain fixture")
            self.pr_created=True
            return self.pr()
        raise AssertionError("Unexpected request "+method+" "+p)

class PublisherFixture(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.state=Path(self.tmp.name)/"state"
        self.b=bundle()
    def tearDown(self):self.tmp.cleanup()
    def go(self,api,**kwargs):
        return publish(self.b,self.b["plan_sha256"],repo_id=42,state=self.state,transport=api,allow_ci=kwargs.get("allow_ci",True),now=1000)

class PublisherTests(PublisherFixture):
    def test_exact_private_draft_only(self):
        api=Fake()
        receipt=self.go(api)
        self.assertEqual(receipt["state"],"draft_created")
        self.assertEqual([p.split("/")[-1] for m,p,d in api.calls if m=="POST"],["trees","commits","refs","pulls"])
        self.assertEqual(len(list(self.state.glob("*.json"))),2)
        api2=Fake()
        self.assertEqual(self.go(api2),receipt)
        self.assertFalse(api2.calls)
    def test_public_and_stale_block_before_writes(self):
        for api in (Fake(private=False),Fake(stale=True)):
            with self.assertRaises(ValueError):self.go(api)
            self.assertFalse(any(m=="POST" for m,p,d in api.calls))
    def test_ci_and_digest_gate_no_calls(self):
        api=Fake()
        with self.assertRaises(ValueError):self.go(api,allow_ci=False)
        self.b["plan"]["files"][0]["replacement"]="changed\n"
        with self.assertRaises(ValueError):self.go(api)
        self.assertFalse(api.calls)
    def test_secret_block_before_network(self):
        self.b["plan"]["files"][0]["replacement"]="ghp_"+"A"*36+"\n"
        self.b["plan_sha256"]=digest(canonical(self.b["plan"]))
        api=Fake()
        with self.assertRaises(ValueError):self.go(api)
        self.assertFalse(api.calls)
    def test_tree_difference_blocks_branch(self):
        api=Fake(extra=True)
        with self.assertRaises(ValueError):self.go(api)
        self.assertEqual(len([m for m,p,d in api.calls if m=="POST"]),1)
    def test_uncertain_pr_write_not_replayed(self):
        api=Fake(fail_pr=True)
        with self.assertRaises(RuntimeError):self.go(api)
        self.assertEqual(len(list(self.state.glob("*.json"))),1)
        api2=api;api2.calls=[]
        with self.assertRaises(ValueError):self.go(api2)
        self.assertFalse(any(m=="POST" for m,p,d in api2.calls))
    def test_expired_review_gate(self):
        with self.assertRaises(ValueError):verify_bundle(self.b,self.b["plan_sha256"],now=1000+86400)
    def test_local_materialization_no_source_mutation(self):
        self.assertEqual(materialize_replacements({PATH:OLD},self.b["plan"]["patch"].encode()),self.b["plan"]["files"])

class PublicationCrash(BaseException):
    pass


class RecoverableFake(Fake):
    """Stateful remote fixture: writes may commit before their response is lost."""
    def __init__(self, *, lose=None, crash_after=None):
        super().__init__()
        self.lose=lose;self.crash_after=crash_after;self.created=set();self.branch=None
        self.before_post=None;self.foreign_ref=False;self.pr_records=None

    def pr(self):
        return {"number":12,"state":"open","draft":True,
                "head":{"sha":HEAD,"ref":self.branch,"repo":{"id":42}},
                "base":{"sha":BASE,"ref":"main","repo":{"id":42}}}

    def request(self,method,path,data=None):
        suffix=path.removeprefix("repos/"+REPO)
        if method=="POST":
            step={"/git/trees":"tree","/git/commits":"commit","/git/refs":"ref","/pulls":"pr"}[suffix]
            if self.before_post:self.before_post(step)
            if step in self.created:raise AssertionError("Duplicate mutation: "+step)
            self.created.add(step)
            if step=="ref":self.branch=data["ref"].removeprefix("refs/heads/")
            if step=="pr":
                self.calls.append((method,path,data));response=self.pr()
            else:response=super().request(method,path,data)
            if self.lose==step:
                self.lose=None
                raise RuntimeError("Synthetic response lost after commit")
            return response
        self.calls.append((method,path,data))
        if suffix=="/git/commits/"+HEAD:
            if "commit" not in self.created:raise RuntimeError("Absent commit")
            response={"sha":HEAD,"tree":{"sha":NEW},"parents":[{"sha":BASE}]}
        elif suffix.startswith("/git/ref/heads/kikiops/"):
            if "ref" not in self.created:raise RuntimeError("Absent ref")
            response={"ref":"refs/heads/"+self.branch,"object":{"sha":"e"*40 if self.foreign_ref else HEAD}}
        elif suffix.startswith("/pulls?"):
            response=self.pr_records if self.pr_records is not None else ([self.pr()] if "pr" in self.created else [])
        elif suffix=="/pulls/12":
            if "pr" not in self.created:raise RuntimeError("Absent PR")
            response=self.pr()
        elif suffix.startswith("/git/matching-refs/"):
            response=[] if "ref" not in self.created else [{"ref":"refs/heads/"+self.branch,"object":{"sha":HEAD}}]
        else:
            self.calls.pop()
            response=super().request(method,path,data)
        step=("tree" if suffix.startswith("/git/trees/"+NEW) else
              "commit" if suffix=="/git/commits/"+HEAD else
              "ref" if suffix.startswith("/git/ref/heads/kikiops/") else
              "pr" if suffix=="/pulls/12" else None)
        if step is not None and self.crash_after==step:
            self.crash_after=None
            raise PublicationCrash("Synthetic exit after response was journaled")
        return response


class PublicationRecoveryTests(PublisherFixture):
    def posts(self,api):return [p for m,p,d in api.calls if m=="POST"]

    def journal(self):return json.loads((self.state/(self.b["plan_sha256"]+".json")).read_bytes())

    def test_send_intent_and_prior_identity_are_durable_before_each_write(self):
        api=RecoverableFake();seen=[]
        def inspect(step):
            record=self.journal()
            self.assertEqual(record["plan_sha256"],self.b["plan_sha256"])
            self.assertEqual(record["repository_id"],42)
            self.assertEqual(record["steps"][step]["state"],"intent")
            self.assertTrue(record["claim_id"])
            for previous in seen:
                self.assertEqual(record["steps"][previous]["state"],"verified")
                self.assertTrue(record["steps"][previous]["identity"])
            seen.append(step)
        api.before_post=inspect
        self.assertEqual(self.go(api)["number"],12)
        self.assertEqual(seen,["tree","commit","ref","pr"])

    def test_lost_unaddressable_object_response_stays_blocked(self):
        for step in ("tree","commit"):
            with self.subTest(step=step),tempfile.TemporaryDirectory() as tmp:
                self.state=Path(tmp)/"state";api=RecoverableFake(lose=step)
                with self.assertRaises(RuntimeError):self.go(api)
                writes=self.posts(api)
                with self.assertRaises(ValueError):self.go(api)
                self.assertEqual(self.posts(api),writes)
                self.assertEqual(self.journal()["steps"][step]["state"],"intent")

    def test_lost_ref_and_pr_responses_are_reconciled_without_repeat(self):
        for step in ("ref","pr"):
            with self.subTest(step=step),tempfile.TemporaryDirectory() as tmp:
                self.state=Path(tmp)/"state";api=RecoverableFake(lose=step)
                with self.assertRaises(RuntimeError):self.go(api)
                receipt=self.go(api)
                self.assertEqual(receipt["number"],12)
                self.assertEqual(len(self.posts(api)),4)
                before=len(api.calls)
                self.assertEqual(self.go(api),receipt)
                self.assertEqual(len(api.calls),before)

    def test_restart_after_recorded_response_only_sends_unattempted_steps(self):
        for step in ("tree","commit","ref","pr"):
            with self.subTest(step=step),tempfile.TemporaryDirectory() as tmp:
                self.state=Path(tmp)/"state";api=RecoverableFake(crash_after=step)
                with self.assertRaises(PublicationCrash):self.go(api)
                record=self.journal()
                self.assertEqual(record["steps"][step]["state"],"observed")
                self.assertTrue(record["steps"][step]["identity"])
                claim=record["claim_id"]
                self.assertEqual(self.go(api)["number"],12)
                self.assertEqual(self.journal()["claim_id"],claim)
                self.assertEqual(len(self.posts(api)),4)

    def test_foreign_or_missing_ref_retains_operation(self):
        for missing in (False,True):
            with self.subTest(missing=missing),tempfile.TemporaryDirectory() as tmp:
                self.state=Path(tmp)/"state";api=RecoverableFake(lose="ref")
                with self.assertRaises(RuntimeError):self.go(api)
                if missing:api.created.remove("ref")
                else:api.foreign_ref=True
                writes=self.posts(api)
                with self.assertRaises((ValueError,RuntimeError)):self.go(api)
                self.assertEqual(self.posts(api),writes)
                self.assertEqual(self.journal()["steps"]["ref"]["state"],"intent")

    def test_absent_ambiguous_or_foreign_pr_never_reposts(self):
        for variant in ("absent","multiple","foreign"):
            with self.subTest(variant=variant),tempfile.TemporaryDirectory() as tmp:
                self.state=Path(tmp)/"state";api=RecoverableFake(lose="pr")
                with self.assertRaises(RuntimeError):self.go(api)
                other=api.pr();other["head"]={**other["head"],"sha":"e"*40}
                api.pr_records={"absent":[],"multiple":[api.pr(),api.pr()],"foreign":[other]}[variant]
                with self.assertRaises(ValueError):self.go(api)
                self.assertEqual(len(self.posts(api)),4)
                self.assertEqual(self.journal()["steps"]["pr"]["state"],"intent")

    def test_same_operation_cannot_be_claimed_concurrently(self):
        api=RecoverableFake();competing=RecoverableFake()
        def overlap(step):
            with self.assertRaises(RuntimeError):self.go(competing)
            self.assertFalse(competing.calls)
        api.before_post=overlap
        self.assertEqual(self.go(api)["number"],12)
        self.assertEqual(len(self.posts(api)),4)

    def test_resuming_call_holds_claim_before_any_remote_read(self):
        api=RecoverableFake(crash_after="tree")
        with self.assertRaises(PublicationCrash):self.go(api)
        original=api.request;interleaved=[]
        def overlap(method,path,data=None):
            if not interleaved:
                interleaved.append(True);before=len(api.calls)
                with self.assertRaises(RuntimeError):self.go(api)
                self.assertEqual(len(api.calls),before)
            return original(method,path,data)
        api.request=overlap
        self.assertEqual(self.go(api)["number"],12)
        self.assertEqual(len(self.posts(api)),4)

    def test_exit_after_send_intent_before_transport_stays_blocked(self):
        api=RecoverableFake()
        def crash(step):raise PublicationCrash("Intent persisted; transport entry interrupted")
        api.before_post=crash
        with self.assertRaises(PublicationCrash):self.go(api)
        api.before_post=None
        with self.assertRaises(ValueError):self.go(api)
        self.assertFalse(self.posts(api))
        self.assertEqual(self.journal()["steps"]["tree"]["state"],"intent")

    def test_completed_journal_recovers_missing_receipt_without_remote_access(self):
        api=RecoverableFake()
        with patch("kikiops.publisher._save_receipt",side_effect=PublicationCrash("Exit before receipt file")):
            with self.assertRaises(PublicationCrash):self.go(api)
        receipt=self.journal()["receipt"]
        before=len(api.calls)
        self.assertEqual(self.go(api),receipt)
        self.assertEqual(len(api.calls),before)
        self.assertEqual(json.loads((self.state/(self.b["plan_sha256"]+".receipt.json")).read_bytes()),receipt)

    def test_existing_lost_pr_response_reconciles_at_and_after_expiry(self):
        for now in (87400,87401):
            with self.subTest(now=now),tempfile.TemporaryDirectory() as tmp:
                self.state=Path(tmp)/"state";api=RecoverableFake(lose="pr")
                with self.assertRaises(RuntimeError):self.go(api)
                before=len(api.calls)
                receipt=publish(self.b,self.b["plan_sha256"],repo_id=42,state=self.state,
                                transport=api,allow_ci=True,now=now)
                self.assertEqual(receipt["number"],12)
                self.assertTrue(api.calls[before:])
                self.assertTrue(all(method=="GET" for method,path,data in api.calls[before:]))
                self.assertEqual(len(self.posts(api)),4)

    def test_completed_receipt_replays_at_and_after_expiry_without_network(self):
        api=RecoverableFake();receipt=self.go(api);before=len(api.calls)
        for now in (87400,87401):
            with self.subTest(now=now):
                self.assertEqual(publish(self.b,self.b["plan_sha256"],repo_id=42,state=self.state,
                                         transport=api,allow_ci=True,now=now),receipt)
                self.assertEqual(len(api.calls),before)

    def test_operator_file_entry_allows_only_existing_expired_recovery(self):
        api=RecoverableFake(lose="pr")
        with self.assertRaises(RuntimeError):self.go(api)
        config=Path(self.tmp.name)/"publisher.json";drafts=Path(self.tmp.name)/"drafts"
        drafts.mkdir(mode=0o700);bundle_path=drafts/"bundle.json"
        config.write_bytes(canonical({"enabled":True,"state":str(self.state),
                                      "allowed_repositories":{REPO:42}}));config.chmod(0o600)
        bundle_path.write_bytes(canonical(self.b));bundle_path.chmod(0o600)
        before=len(api.calls)
        with patch("kikiops.publisher.time.time",return_value=87400):
            receipt=publish_from_files(config,bundle_path,self.b["plan_sha256"],True,api)
            self.assertEqual(receipt["number"],12)
            self.assertTrue(all(method=="GET" for method,path,data in api.calls[before:]))
            before=len(api.calls)
            self.assertEqual(publish_from_files(config,bundle_path,self.b["plan_sha256"],True,api),receipt)
            self.assertEqual(len(api.calls),before)
            config.write_bytes(canonical({"enabled":True,"state":str(Path(self.tmp.name)/"new-state"),
                                          "allowed_repositories":{REPO:42}}))
            with self.assertRaises(ValueError):
                publish_from_files(config,bundle_path,self.b["plan_sha256"],True,api)
            self.assertEqual(len(api.calls),before)

    def test_expiry_during_each_intent_fsync_prevents_that_send(self):
        from kikiops import publisher
        save=publisher._save_journal
        for index,step in enumerate(("tree","commit","ref","pr")):
            with self.subTest(step=step),tempfile.TemporaryDirectory() as tmp:
                self.state=Path(tmp)/"state";api=RecoverableFake();clock=[1000]
                def expire(path,record):
                    save(path,record)
                    if record["steps"].get(step,{}).get("state")=="intent":clock[0]=87400
                with patch("kikiops.publisher._save_journal",side_effect=expire), \
                        patch("kikiops.publisher.time.time",side_effect=lambda:clock[0]):
                    with self.assertRaises(ValueError):
                        publish(self.b,self.b["plan_sha256"],repo_id=42,state=self.state,
                                transport=api,allow_ci=True)
                self.assertEqual(len(self.posts(api)),index)
                self.assertEqual(self.journal()["steps"][step]["state"],"intent")
                before=len(api.calls)
                with self.assertRaises((ValueError,RuntimeError)):
                    publish(self.b,self.b["plan_sha256"],repo_id=42,state=self.state,
                            transport=api,allow_ci=True,now=87401)
                self.assertTrue(all(method=="GET" for method,path,data in api.calls[before:]))
                self.assertEqual(len(self.posts(api)),index)

    def test_crash_during_receipt_write_does_not_poison_completed_replay(self):
        from kikiops import publisher
        save=publisher._save_receipt;fdopen=publisher.os.fdopen;active=[False];written=[]
        class InterruptedWrite:
            def __init__(self,handle):self.handle=handle
            def __enter__(self):self.handle.__enter__();return self
            def __exit__(self,*args):return self.handle.__exit__(*args)
            def write(self,data):
                self.handle.write(data[:8]);self.handle.flush()
                publisher.os.fsync(self.handle.fileno());written.append(data[:8])
                raise PublicationCrash("Exit after partial receipt bytes")
        def interrupt_open(*args,**kwargs):
            handle=fdopen(*args,**kwargs)
            return InterruptedWrite(handle) if active[0] else handle
        def arm(*args):
            active[0]=True
            return save(*args)
        api=RecoverableFake()
        with patch("kikiops.publisher._save_receipt",side_effect=arm), \
                patch("kikiops.publisher.os.fdopen",side_effect=interrupt_open):
            with self.assertRaises(PublicationCrash):self.go(api)
        self.assertEqual([len(data) for data in written],[8])
        path=self.state/(self.b["plan_sha256"]+".receipt.json")
        self.assertFalse(path.exists())
        receipt=self.journal()["receipt"];before=len(api.calls)
        self.assertEqual(self.go(api),receipt)
        self.assertEqual(json.loads(path.read_bytes()),receipt)
        self.assertEqual(len(api.calls),before)

    def test_changed_approval_or_expiry_cannot_resume_unsent_work(self):
        api=RecoverableFake(crash_after="tree")
        with self.assertRaises(PublicationCrash):self.go(api)
        writes=self.posts(api)
        with self.assertRaises(ValueError):
            publish(self.b,self.b["plan_sha256"],repo_id=43,state=self.state,transport=api,allow_ci=True,now=1000)
        with self.assertRaises(ValueError):
            publish(self.b,self.b["plan_sha256"],repo_id=42,state=self.state,transport=api,allow_ci=True,now=87400)
        api.stale=True
        with self.assertRaises(ValueError):self.go(api)
        self.assertEqual(self.posts(api),writes)

    def test_refreshed_approval_cannot_bypass_existing_branch_claim(self):
        api=RecoverableFake(crash_after="tree")
        with self.assertRaises(PublicationCrash):self.go(api)
        changed=json.loads(json.dumps(self.b))
        changed["plan"]["expires_at"]-=1
        changed["plan_sha256"]=digest(canonical(changed["plan"]))
        with self.assertRaises(ValueError):
            publish(changed,changed["plan_sha256"],repo_id=42,state=self.state,transport=api,allow_ci=True,now=1000)
        self.assertEqual(len(self.posts(api)),1)

    def test_expiry_during_preflight_prevents_first_send(self):
        clock=[1000];api=RecoverableFake()
        original=api.request
        def expire(method,path,data=None):
            result=original(method,path,data)
            if "/git/matching-refs/" in path:clock[0]=87400
            return result
        api.request=expire
        with patch("kikiops.publisher.time.time",side_effect=lambda:clock[0]),self.assertRaises(ValueError):
            publish(self.b,self.b["plan_sha256"],repo_id=42,state=self.state,transport=api,allow_ci=True)
        self.assertFalse(self.posts(api))

    def test_legacy_or_corrupt_journal_does_not_authorize_replay(self):
        self.state.mkdir(mode=0o700)
        path=self.state/(self.b["plan_sha256"]+".json")
        for record in ({"state":"started","plan_sha256":self.b["plan_sha256"]},{"schema":2}):
            path.write_text(json.dumps(record));path.chmod(0o600)
            api=RecoverableFake()
            with self.assertRaises(ValueError):self.go(api)
            self.assertFalse(self.posts(api))


if __name__=="__main__":unittest.main()


class NoHostedCIFake(RecoverableFake):
    workflow_oid = "6"*40

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.commit_message = None
        self.bad_message = False
        self.default_branch = "main"

    def request(self, method, path, data=None):
        if method == "POST" and path.endswith("/git/commits"):
            self.commit_message = data["message"]
        result = super().request(method, path, data)
        if method == "GET" and path == "repos/"+REPO:
            result["default_branch"] = self.default_branch
        if method == "GET" and "/git/trees/" in path:
            result["tree"].append({"path":".github/workflows/check.yml", "mode":"100644",
                                   "type":"blob", "sha":self.workflow_oid})
        if method == "GET" and path.endswith("/git/commits/"+HEAD):
            result["message"] = "changed message" if self.bad_message else self.commit_message
        return result


class NoHostedCIPublicationTests(PublisherFixture):
    def setUp(self):
        super().setUp()
        from kikiops.integration import workflow_digest
        self.workflow_digest = workflow_digest({".github/workflows/check.yml":["100644","blob","6"*40]})
        self.b["plan"].update(format=2, workflow_tree_digest=self.workflow_digest)
        self.b["plan_sha256"] = digest(canonical(self.b["plan"]))

    def go(self, api, **kwargs):
        return publish(self.b, self.b["plan_sha256"], repo_id=42, state=self.state,
                       transport=api, allow_ci=kwargs.get("allow_ci",False), now=1000,
                       no_hosted_ci_digest=kwargs.get("no_hosted_ci_digest",self.workflow_digest))

    def test_reviewed_exact_workflows_publish_skip_commit_and_durable_receipt(self):
        api=NoHostedCIFake()
        result=self.go(api)
        self.assertEqual(result["state"],"draft_created")
        self.assertEqual(api.commit_message,"KikiOps scoped proposal #1 [skip ci]")
        before=list(api.calls)
        self.assertEqual(self.go(api),result)
        self.assertEqual(api.calls,before)
        self.assertFalse(any("actions" in path or method in ("PUT","PATCH","DELETE") for method,path,_ in api.calls))

    def test_policy_missing_changed_or_ci_acknowledgment_blocks_without_network(self):
        for options in ({"no_hosted_ci_digest":None},{"no_hosted_ci_digest":"7"*64},{"allow_ci":True}):
            with self.subTest(options=options):
                api=NoHostedCIFake()
                with self.assertRaises(ValueError):self.go(api,**options)
                self.assertFalse(api.calls)

    def test_changed_workflow_or_different_default_branch_blocks_before_writes(self):
        for field,value in (("workflow_oid","8"*40),("default_branch","other")):
            with self.subTest(field=field):
                api=NoHostedCIFake();setattr(api,field,value)
                with self.assertRaises(ValueError):self.go(api)
                self.assertFalse(any(m=="POST" for m,_,_ in api.calls))

    def test_commit_message_is_verified_before_creating_branch(self):
        api=NoHostedCIFake();api.bad_message=True
        with self.assertRaises(ValueError):self.go(api)
        self.assertEqual([p.rsplit("/",1)[-1] for m,p,_ in api.calls if m=="POST"],["trees","commits"])

    def test_lost_pr_response_reconciles_without_republishing(self):
        api=NoHostedCIFake(lose="pr")
        with self.assertRaises(RuntimeError):self.go(api)
        before=[p for m,p,_ in api.calls if m=="POST"]
        self.assertEqual(self.go(api)["number"],12)
        self.assertEqual([p for m,p,_ in api.calls if m=="POST"],before)

    def test_newer_base_never_strands_a_requested_pr(self):
        api=NoHostedCIFake(lose="pr")
        with self.assertRaises(RuntimeError):self.go(api)
        api.stale=True;real=api.pr
        # GitHub may already report the newer base on the PR itself.
        api.pr=lambda:{**real(),"base":{**real()["base"],"sha":"e"*40}}
        before=len(api.calls);self.assertEqual((self.go(api)["number"],self.go(api)["base"]),(12,BASE))
        self.assertTrue(all(method=="GET" for method,_,_ in api.calls[before:]))

    def test_requested_pr_a_person_changed_is_theirs_but_ready_is_fine(self):
        from kikiops.publisher import TakenOver
        api=NoHostedCIFake(lose="pr")
        with self.assertRaises(RuntimeError):self.go(api)
        real=api.pr
        for change in ({"head":{**real()["head"],"sha":"e"*40}},{"state":"closed"},{"base":{**real()["base"],"ref":"other"}}):
            api.pr=lambda:{**real(),**change}
            with self.subTest(change),self.assertRaises(TakenOver) as caught:self.go(api)
            self.assertEqual(caught.exception.number,12)
        api.pr=lambda:{**real(),"head":{**real()["head"],"repo":{"id":7}}}
        with self.assertRaises(ValueError) as caught:self.go(api)
        self.assertNotIsInstance(caught.exception,TakenOver)
        api.pr=lambda:{**real(),"draft":False};self.assertEqual(self.go(api)["number"],12)

    def test_recovery_cannot_change_workflow_policy(self):
        api=NoHostedCIFake(lose="ref")
        with self.assertRaises(RuntimeError):self.go(api)
        before=[p for m,p,_ in api.calls if m=="POST"]
        api.workflow_oid="8"*40
        with self.assertRaises(ValueError):self.go(api)
        self.assertEqual([p for m,p,_ in api.calls if m=="POST"],before)

    def test_default_branch_change_between_writes_stops_publication(self):
        api=NoHostedCIFake()
        def change(step):
            if step=="tree":api.default_branch="other"
        api.before_post=change
        with self.assertRaises(ValueError):self.go(api)
        self.assertEqual([p.rsplit("/",1)[-1] for m,p,_ in api.calls if m=="POST"],["trees"])

    def test_private_config_requires_matching_event_policy_and_explicit_mode(self):
        config=Path(self.tmp.name)/"publisher.json";source=Path(self.tmp.name)/"bundle.json"
        source.write_bytes(canonical(self.b));source.chmod(0o600)
        raw={"enabled":True,"state":str(self.state),"allowed_repositories":{REPO:42},
             "no_hosted_ci_workflows":{REPO:{"workflow_tree_digest":self.workflow_digest,
                                            "publication_events":"push_pull_request_only"}}}
        def write():
            config.write_text(json.dumps(raw));config.chmod(0o600)
        write()
        for options in ({"allow_ci":False},{"allow_ci":True,"no_hosted_ci":True}):
            api=NoHostedCIFake()
            with self.assertRaises(ValueError):
                publish_from_files(config,source,self.b["plan_sha256"],transport=api,**options)
            self.assertFalse(api.calls)
        for policy in ({},{"workflow_tree_digest":self.workflow_digest,"publication_events":"pull_request_target"},
                       {"workflow_tree_digest":"8"*64,"publication_events":"push_pull_request_only"}):
            raw["no_hosted_ci_workflows"][REPO]=policy;write();api=NoHostedCIFake()
            with self.assertRaises(ValueError):
                publish_from_files(config,source,self.b["plan_sha256"],False,api,no_hosted_ci=True)
            self.assertFalse(api.calls)
        raw["no_hosted_ci_workflows"][REPO]={"workflow_tree_digest":self.workflow_digest,
                                           "publication_events":"push_pull_request_only"};write()
        api=NoHostedCIFake()
        with patch("kikiops.publisher.time.time",return_value=1000):
            result=publish_from_files(config,source,self.b["plan_sha256"],False,api,no_hosted_ci=True)
        self.assertEqual(result["state"],"draft_created")
        self.assertIn("[skip ci]",api.commit_message)

    def test_legacy_bundle_cannot_use_no_ci_authority(self):
        self.b=bundle();api=NoHostedCIFake()
        with self.assertRaises(ValueError):self.go(api)
        self.assertFalse(api.calls)


class EnrolledCorrectionPublicationTests(PublisherFixture):
    def setUp(self):
        super().setUp()
        from kikiops.integration import workflow_digest
        self.workflow_digest=workflow_digest({".github/workflows/check.yml":["100644","blob","6"*40]})
        self.b['plan']['workflow_tree_digest']=self.workflow_digest
        self.b['plan'].update(format=3,correction={
            'schema':1,'preparation_digest':'1'*64,'regression_candidate':'1'*40,
            'correction_candidate':'2'*40,'correction_tree':NEW,'regression_check':'regression',
            'regression_receipt_digest':'2'*64,'validation_digest':'3'*64,
            'author_execution':'11111111-1111-4111-8111-111111111111',
            'review_execution':'22222222-2222-4222-8222-222222222222','expires_at':87400})
        self.b['plan_sha256']=digest(canonical(self.b['plan']))
        self.enrollment={'schema':1,'controller_id':'33333333-3333-4333-8333-333333333333',
                         'project':'fixture','author_task':1,'approval_digest':'4'*64,
                         'repository':REPO,'repository_id':42,'account_id':51,
                         'workflow_tree_digest':self.workflow_digest,'publication_events':'push_pull_request_only'}
        self.envelope={k:self.enrollment[k] for k in ('schema','controller_id','project','author_task','approval_digest')}
        self.envelope['bundle']=self.b
        self.vm_calls=[]
        outer=self
        class VM:
            def publication(self,author):
                outer.vm_calls.append(author)
                return outer.current_export()
        self.vm=VM();self.current_export=lambda:self.envelope
    def go(self,api,**kwargs):
        from kikiops.publisher import publish_enrolled
        outer=api
        class Authenticated:
            def request(self,method,path,data=None):
                if (method,path)==('GET','user'):return {'id':51}
                return outer.request(method,path,data)
        return publish_enrolled(self.envelope,self.enrollment,vm=self.vm,state=self.state,
                                transport=Authenticated(),now=1000,**kwargs)
    def test_current_vm_enrollment_rechecked_before_every_write(self):
        api=NoHostedCIFake()
        result=self.go(api)
        self.assertEqual(result['state'],'draft_created')
        self.assertEqual(self.vm_calls,[1]*4)
        before=list(api.calls)
        self.assertEqual(self.go(api),result)
        self.assertEqual(api.calls,before)
        self.assertEqual(self.vm_calls,[1]*4)
    def worded(self,title,summary='Counts a shared square once.',suffix='-1798273829'):
        self.b['plan'].update(title=title,summary=summary,branch=self.b['plan']['branch']+suffix);self.b['plan_sha256']=digest(canonical(self.b['plan']))

    def described(self,**changes):
        self.b['plan'].update({'title':'Show the value as two','wrong':['People saw one.'],'changed':'It is two now.','branch':self.b['plan']['branch']+'-1798273829',**changes})
        self.b['plan_sha256']=digest(canonical(self.b['plan']))

    def sent(self):
        api=NoHostedCIFake();self.go(api);return next(data for method,path,data in api.calls if method=='POST' and path.endswith('/pulls'))

    def test_pull_request_is_short_and_says_what_was_wrong_what_changed_and_what_is_still_to_come(self):
        self.described();sent=self.sent();self.assertEqual((sent['title'],sent['draft']),('Show the value as two',True))
        self.assertEqual(sent['body'],'**What was wrong:** People saw one.\n\n**What changed:** It is two now.\n\n**How it was tested:** The new test failed without this change and passes with it.\n\n'
            '**State when opened:** All configured checks passed, and a separate review accepted the change. The same checks on the exact merge result and a final review are still to come. KikiOps merges this only after both.')

    def test_pull_request_for_a_group_has_one_line_per_problem(self):
        self.described(wrong=['First.','Second.','Third.'],quick_checks=['unit']);body=self.sent()['body']
        self.assertTrue(body.startswith('**What was wrong:**\n- First.\n- Second.\n- Third.\n\n**What changed:**'));self.assertIn('A check with the new tests failed',body)

    def test_host_refuses_any_text_that_could_change_the_layout_or_reach_someone(self):
        bad=('Closes #12','Hi @someone','https://evil.example','<b>x</b>','a\n\n**How it was tested:** by hand','[x](y)','`x`','',7,None,['x'])
        cases=[{k:v} for k in ('title','changed') for v in bad]+[{'wrong':[v]} for v in bad]+[{'wrong':v} for v in ([],['x']*5,'x',None)]
        cases+=[{'title':'x'*73},{'changed':'x'*301},{'wrong':['x'*241]},{'summary':'Both forms.'},{'extra':'x'}]
        for changes in cases:
            with self.subTest(changes=changes):
                case=EnrolledCorrectionPublicationTests();case.setUp()
                try:
                    case.described(**changes);api=NoHostedCIFake()
                    with self.assertRaises(ValueError):case.go(api)
                    self.assertFalse(any(method=='POST' for method,_,_ in api.calls))
                finally:case.tearDown()

    def test_a_shortened_title_is_always_a_whole_phrase(self):
        import random
        from kikiops.publisher import DANGLING,TITLE,phrase,plain
        for text,wanted in (('Show One away when one number completes two crossing rows.','Show One away when one number completes two crossing rows'),
            ('In some games, a card that needs just one number to win is not shown as "One away" when that number finishes two rows','A card that needs just one number to win is not shown as "One away"'),
            ('The settings screen keeps an outdated value after a restart and never says so in the log or anywhere else','The settings screen keeps an outdated value'),
            ('Coins shown in the summary row of the weekly season pass are the same as in the shop','Coins shown in the summary row of the weekly season pass'),('x'*200,''),
            ('Show the right total for `archived rooms`, including rooms that have no players in them at all today','Show the right total for archived rooms'),
            ('Keep the saved value of [daily limit], when the phone restarts in the middle of a purchase','Keep the saved value of daily limit')):
            with self.subTest(text=text):self.assertEqual(phrase(text,TITLE),wanted)
        pick=random.Random(2);words=['the','card','is','not','"One','away"','(when','full)','@x','#1','when','coins,','rows:','https://a.b','a','shown','…','two;','`rows`,','[limit],']
        for _ in range(5_000):
            text=' '.join(pick.choice(words) for _ in range(pick.randint(1,40)));got=phrase(text,TITLE)
            self.assertLessEqual(len(got),TITLE);self.assertFalse(got.endswith('…'));self.assertEqual(plain(got,TITLE),got,text)
            if len(plain(text.replace('…',' '),1000).rstrip(' .'))>TITLE and got:self.assertEqual((got.count('"')%2,got.count('(')-got.count(')')),(0,0),text)

    def test_pull_request_worded_by_the_previous_version_still_says_what_is_fixed(self):
        self.worded('The value is one instead of two');api=NoHostedCIFake();self.go(api)
        sent=next(data for method,path,data in api.calls if method=='POST' and path.endswith('/pulls'))
        self.assertEqual(sent['title'],'Fix: The value is one instead of two')
        self.assertEqual(sent['body'].split('\n')[0],'What changed: Counts a shared square once.');self.assertIn('It stays a draft until',sent['body'])
        # The commit says the same, and also carries the skip instruction.
        self.assertEqual(api.commit_message,'Fix: The value is one instead of two [skip ci]')

    def test_a_commit_requested_by_an_older_version_keeps_its_text(self):
        from kikiops import publisher
        self.worded('The value is one instead of two');api=NoHostedCIFake();old='KikiOps scoped proposal #1'
        real=publisher._pr_text
        # The older version stopped after its commit was sent and before the branch.
        def stop(step):
            if step=='commit':raise RuntimeError('Connection lost')
        api.before_post=lambda step:stop('commit') if step=='ref' else None
        with patch.object(publisher,'_pr_text',lambda plan:(old,real(plan)[1])),self.assertRaises(RuntimeError):self.go(api)
        self.assertEqual(api.commit_message,old+' [skip ci]')
        path=next(self.state.glob('*.json'));record=json.loads(path.read_text());self.assertIn('commit',record['steps'])
        record['steps'].pop('ref',None);path.write_text(json.dumps(record,sort_keys=True,separators=(',',':')))
        api.before_post=lambda step:None
        self.go(api);self.assertEqual(sum(m=='POST' and p.endswith('/commits') for m,p,_ in api.calls),1)

    def test_pull_request_names_the_quick_checks_and_says_the_rest_is_still_to_come(self):
        def listed(case,names,key='quick_checks'):case.described(**{key:names})
        listed(self,['unit','format']);api=NoHostedCIFake();self.go(api)
        body=next(data for method,path,data in api.calls if method=='POST' and path.endswith('/pulls'))['body']
        self.assertIn('The quick checks passed (unit, format), and a separate review accepted the change. The full checks on the exact merge result and a final review are still to come.',body)
        case=EnrolledCorrectionPublicationTests();case.setUp();case.described(repairs=['style','analyze'])
        self.assertIn('**How it was tested:** Without this change the base branch fails these checks, and with it they pass: style, analyze.',case.sent()['body']);case.tearDown()
        for names in ([],['@team'],['a b'],[1],'unit',['x']*21):
            with self.subTest(names=names):
                case=EnrolledCorrectionPublicationTests();case.setUp()
                try:
                    listed(case,names);api=NoHostedCIFake()
                    with self.assertRaisesRegex(ValueError,'quick check names'):case.go(api)
                    self.assertFalse(any(method=='POST' for method,_,_ in api.calls))
                finally:case.tearDown()

    def test_host_refuses_wording_or_branches_that_are_not_plain(self):
        for title,summary,suffix in (('Closes #12','Fine.','-1798273829'),('Hello @someone','Fine.','-1798273829'),('Fine','See https://evil.example','-1798273829'),
                                     ('Fine','<b>bold</b>','-1798273829'),('Fine','a\n# b','-1798273829'),('x'*121,'Fine.','-1798273829'),('','Fine.','-1798273829'),
                                     (7,'Fine.','-1798273829'),('Fine','Fine.',''),('Fine','Fine.','-other'),('Fine','Fine.','-1798273829\n')):
            with self.subTest(title=title,summary=summary,suffix=suffix):
                case=EnrolledCorrectionPublicationTests();case.setUp()
                try:
                    case.worded(title,summary,suffix);api=NoHostedCIFake()
                    with self.assertRaises(ValueError):case.go(api)
                    self.assertFalse(any(method=='POST' for method,_,_ in api.calls))
                finally:case.tearDown()

    def test_model_text_loses_everything_github_would_act_on(self):
        from kikiops.publisher import plain
        text=plain('Fixes #12 and GH-34, closes octo/repo#5 for @team: see [x](https://evil.example) _www.evil.example_ <img src=x> `run` :tada: [skip ci] '
                   +'\u202e|a|b| $x$ ~~no~~ **bold**\n- item',300)
        for sign in '#@[]<>`*_|~$\n\u202e':self.assertNotIn(sign,text)
        for sign in ('://','www.','GH-3',':tada'):self.assertNotIn(sign,text)
        self.assertEqual(plain(text,300),text);self.assertEqual(plain('One away isn’t shown, 2 of 3 times.',90),'One away isn’t shown, 2 of 3 times.')
        self.assertIn('withheld',plain('uses ghp_'+'a'*36,90));self.assertLessEqual(len(plain('word '*100,90)),90)

    def test_cleaning_wording_again_changes_nothing(self):
        import random
        from kikiops.publisher import plain
        cut='x'*88+': the user sees an old number';self.assertTrue(plain(cut,90).endswith(':…'));self.assertEqual(plain(plain(cut,90),120),plain(cut,90))
        signs=['#','@','[',']','<','>','`','*','_','|','~','$','\n','\u202e','\u200b','＠','www.','GH-12','gh-',':',':tada:','://','/','…','é','²','٣','🙂']
        pick=random.Random(1);texts=['ab '*n+sign+rest for sign in signs for n in range(5) for rest in ('word','1',' x',':y','…')]
        texts+=[''.join(pick.choice(signs+list('ab 1.-')) for _ in range(pick.randint(1,14))) for _ in range(20_000)]
        for text in texts:
            for limit in (3,5,8,13):
                once=plain(text,limit);self.assertEqual(plain(once,limit),once,(text,limit))

    def test_base_advanced_during_authorization_stops_the_next_write(self):
        for changed_at in (1,2,3,4):
            with self.subTest(changed_at=changed_at):
                case=EnrolledCorrectionPublicationTests();case.setUp()
                try:
                    api=NoHostedCIFake();calls=[0]
                    def current():
                        calls[0]+=1
                        if calls[0]==changed_at:api.stale=True
                        return case.envelope
                    case.current_export=current
                    with self.assertRaises(ValueError):case.go(api)
                    self.assertEqual([p.rsplit('/',1)[-1] for m,p,_ in api.calls if m=='POST'],
                                     ['trees','commits','refs','pulls'][:changed_at-1])
                finally:case.tearDown()

    def test_withdrawal_and_changed_enrollment_prevent_new_writes(self):
        api=NoHostedCIFake()
        self.current_export=lambda:dict(self.envelope,approval_digest='9'*64)
        with self.assertRaises(ValueError):self.go(api)
        self.assertFalse(any(m=='POST' for m,_,_ in api.calls))
    def test_withdrawal_between_steps_never_replays_the_first_write(self):
        api=NoHostedCIFake()
        def current():
            if any(m=='POST' for m,_,_ in api.calls):raise ValueError('Withdrawn')
            return self.envelope
        self.current_export=current
        with self.assertRaises(ValueError):self.go(api)
        self.assertEqual([p.rsplit('/',1)[-1] for m,p,_ in api.calls if m=='POST'],['trees'])
        with self.assertRaises(ValueError):self.go(api)
        self.assertEqual([p.rsplit('/',1)[-1] for m,p,_ in api.calls if m=='POST'],['trees'])
    def test_exact_correction_tree_required_before_remote_commit(self):
        api=NoHostedCIFake()
        self.b['plan']['correction']['correction_tree']='7'*40
        self.b['plan_sha256']=digest(canonical(self.b['plan']))
        with self.assertRaisesRegex(ValueError,'validated correction'):self.go(api)
        self.assertEqual([p.rsplit('/',1)[-1] for m,p,_ in api.calls if m=='POST'],['trees'])
