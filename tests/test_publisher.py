import base64
import json
import tempfile
import unittest
from pathlib import Path
from kikiops.publisher import publish, verify_bundle, canonical, sha_blob, materialize_replacements, prepare_bundle, save_bundle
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
        self.calls=[];self.private=private;self.stale=stale;self.extra=extra;self.fail_pr=fail_pr
    def request(self,method,path,data=None):
        self.calls.append((method,path,data))
        prefix="repos/"+REPO
        if not path.startswith(prefix):raise AssertionError("Wrong destination")
        p=path[len(prefix):]
        if (method,p)==("GET",""):
            return {"id":42,"private":self.private,"full_name":REPO,"archived":False}
        if method=="GET" and p=="/git/ref/heads/main":return {"object":{"sha":"e"*40 if self.stale else BASE}}
        if method=="GET" and p=="/git/commits/"+BASE:return {"sha":BASE,"tree":{"sha":TREE}}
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
            return {"ref":data["ref"],"object":{"sha":HEAD}}
        if (method,p)==("POST","/pulls"):
            assert data["draft"] is True and data["base"]=="main"
            if self.fail_pr:raise RuntimeError("uncertain fixture")
            return {"draft":True,"head":{"sha":HEAD},"base":{"ref":"main"},"number":12}
        raise AssertionError("Unexpected request "+method+" "+p)

class PublisherTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.state=Path(self.tmp.name)/"state"
        self.b=bundle()
    def tearDown(self):self.tmp.cleanup()
    def go(self,api,**kwargs):
        return publish(self.b,self.b["plan_sha256"],repo_id=42,state=self.state,transport=api,allow_ci=kwargs.get("allow_ci",True),now=1000)
    def test_exact_private_draft_only(self):
        api=Fake()
        receipt=self.go(api)
        self.assertEqual(receipt["state"],"draft_created")
        self.assertEqual([p.split("/")[-1] for m,p,d in api.calls if m=="POST"],["trees","commits","refs","pulls"])
        self.assertEqual(len(list(self.state.glob("*.json"))),2)
        api2=Fake()
        with self.assertRaises(ValueError):self.go(api2)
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
        api2=Fake()
        with self.assertRaises(ValueError):self.go(api2)
        self.assertFalse(api2.calls)
    def test_expired_review_gate(self):
        with self.assertRaises(ValueError):verify_bundle(self.b,self.b["plan_sha256"],now=1000+86400)
    def test_local_materialization_no_source_mutation(self):
        self.assertEqual(materialize_replacements({PATH:OLD},self.b["plan"]["patch"].encode()),self.b["plan"]["files"])

if __name__=="__main__":unittest.main()
