import unittest
from radar.exit_policy_research import compare, add, report, POLICIES

class ExitPolicy(unittest.TestCase):
    def test_matched_next_mark_and_cost(self):
        r=compare([.02,-.01,0.],[0.,.005,-.03,.01],.001)
        self.assertEqual(set(r),set(POLICIES))
        self.assertAlmostEqual(r["target_1"]["net"],.004)
        self.assertAlmostEqual(r["fixed"]["net"],.009)
        self.assertAlmostEqual(r["target_1"]["net_2x"],.003)
        self.assertEqual(r["target_1"]["hold"],1)
        self.assertAlmostEqual(r["target_1"]["delta"],-.005)
        g={};add(g,"a",r);add(g,"a",r)
        self.assertEqual(report(g)["a"]["fixed"]["n"],2)

    def test_missing_and_recovery(self):
        self.assertEqual(compare([0,float("nan")],[0,0,0],.001),{})
        self.assertEqual(compare([0],[0,0],.001),{})
        r=compare([-.03,.001,.02],[0,-.02,-.005,.03],0)
        self.assertEqual(r["recover_2"]["hold"],2)
        self.assertEqual(r["recover_2"]["net"],-.005)

    def test_adaptive_variants_causal_and_legacy_counts(self):
        from radar.exit_policy_research import adaptive_scales, ADAPTIVE
        marks=[.001,.002,.003,.03,-.01]
        self.assertEqual(list(adaptive_scales(marks))[:3],list(adaptive_scales(marks[:3]+[.9,-.9]))[:3])
        r=compare(marks,[0,.001,.002,.003,.025,-.015],.001)
        self.assertEqual(len(ADAPTIVE),6)
        self.assertTrue(all(k in r for k in ADAPTIVE))
        book={"a":{"fixed":[10,0.,0.,0.,20.,0]}}
        add(book,"a",r);out=report(book)["a"]
        self.assertEqual(out["fixed"]["n"],11)
        self.assertEqual(out["adaptive_bracket_2_1_v1"]["n"],1)
        self.assertEqual(out["adaptive_bracket_2_1_v1"]["parent_policy"],"bracket_2_1")
        self.assertTrue(out["adaptive_bracket_2_1_v1"]["matched_subset_only"])
        self.assertFalse(out["adaptive_bracket_2_1_v1"]["independent_validation"])

    def test_peer_descriptive_source_generates_local_variants_not_outcomes(self):
        from radar.exit_policy_research import peer_hints,peer_designs,compare_peer
        parent="adaptive_bracket_2_1_v1"
        def group(delta):
            return {"fixed":{"n":5},parent:{"n":5,"parent_policy":"bracket_2_1",
                "selection":"preregistered_causal_volatility_variant","matched_subset_only":True,
                "independent_validation":False,"mean_delta_vs_fixed":delta,"mean_net_2x":.01}}
        doc={"status":"RESEARCH_ONLY","exit_replay":{"current_vintage_replay_only":True,
             "groups":{"positive":group(.01),"negative":group(-.01)}}}
        hints=peer_hints("tier1_quant_terminal",doc,{"source_blob":"a"*40})
        self.assertEqual({x["source_class"] for x in hints},{"POSITIVE_DESCRIPTIVE","NEGATIVE_DESCRIPTIVE"})
        plan=peer_designs(hints);self.assertEqual(len(plan),2)
        r=compare_peer([.02,-.01,0.],[0.,.005,-.03,.01],.001,plan=plan)
        self.assertEqual(r["fixed"],compare([.02,-.01,0.],[0.,.005,-.03,.01],.001)["fixed"])
        self.assertTrue(all(k in r for k in plan))
        self.assertTrue(all(not r[k]["peer_design"]["trade_authorized"] for k in plan))
        book={};add(book,"test",r);add(book,"test",r);out=report(book)["test"]
        self.assertEqual(out["fixed"]["n"],2)
        for k in plan:
            self.assertEqual(out[k]["n"],2)
            self.assertFalse(out[k]["independent_validation"])
            self.assertEqual(out[k]["peer_design"]["hints"][0]["source_blob"],"a"*40)
        doc["exit_replay"]["current_vintage_replay_only"]=False
        with self.assertRaises(ValueError):peer_hints("tier1_quant_terminal",doc,{})

    def test_peer_fetch_verifies_exact_blob_and_clock(self):
        import hashlib,json
        from datetime import datetime,timezone
        from radar.exit_policy_research import peer_fetch
        now=datetime(2026,12,14,12,tzinfo=timezone.utc)
        path="challenger_report.json";pin="a"*40
        raw=json.dumps({"status":"RESEARCH_ONLY","as_of":now.isoformat(),"exit_replay":{
            "current_vintage_replay_only":True,"groups":{}}}).encode()
        digest=hashlib.sha1(f"blob {len(raw)}\0".encode()+raw).hexdigest()
        def read(url,limit):
            if "/commits/" in url:return json.dumps({"sha":pin,"commit":{"committer":{"date":now.isoformat()}}}).encode()
            if "/contents/" in url:return json.dumps({"path":path,"size":len(raw),"sha":digest}).encode()
            return raw
        self.assertEqual(peer_fetch("tier1_quant_terminal","state",path,now,read),[])
        def tampered(url,limit):
            return raw+b" " if "raw.githubusercontent" in url else read(url,limit)
        with self.assertRaises(ValueError):peer_fetch("tier1_quant_terminal","state",path,now,tampered)


    def test_peer_result_cannot_be_reexported(self):
        from radar.exit_policy_research import peer_hints,peer_designs
        parent="adaptive_bracket_2_1_v1"
        name="peer_"+parent+"_075"
        row={"fixed":{"n":5},name:{"n":5,"selection":"peer_inspired_local_retrospective",
            "matched_subset_only":True,"independent_validation":False,
            "mean_delta_vs_fixed":.002,"mean_net_2x":.01,
            "peer_design":{"parent":parent,"scale":.75,"local_retrospective_only":True,
                "independent_validation":False,"trade_authorized":False}}}
        doc={"status":"RESEARCH_ONLY","exit_replay":{"current_vintage_replay_only":True,"groups":{"A":row}}}
        hints=peer_hints("tier1_quant_terminal",doc,{"source_blob":"a"*40})
        self.assertEqual(hints,[])
        self.assertEqual(peer_designs([{"parent":parent,"source_scale":.75,"source_policy":name}]),{})
        row[name]["peer_design"]["trade_authorized"]=True
        self.assertEqual(peer_hints("tier1_quant_terminal",doc,{}),[])


class PeerTransportAndTemplateTests(unittest.TestCase):
    def test_pinned_alternative_transport_and_stable_template(self):
        import base64,hashlib,json
        from datetime import datetime,timezone
        from radar.exit_policy_research import peer_fetch,peer_designs
        now=datetime(2026,12,14,12,tzinfo=timezone.utc)
        path="challenger_report.json";pin="a"*40
        parent="adaptive_bracket_2_1_v1"
        group={"fixed":{"n":5},parent:{"n":5,"parent_policy":"bracket_2_1",
            "selection":"preregistered_causal_volatility_variant","matched_subset_only":True,
            "independent_validation":False,"mean_delta_vs_fixed":.01,"mean_net_2x":.02}}
        raw=json.dumps({"status":"RESEARCH_ONLY","as_of":now.isoformat(),
            "exit_replay":{"current_vintage_replay_only":True,"groups":{"A":group}}}).encode()
        digest=hashlib.sha1(f"blob {len(raw)}\0".encode()+raw).hexdigest()
        meta={"path":path,"size":len(raw),"sha":digest}
        envelope={**meta,"encoding":"base64","content":base64.b64encode(raw).decode()}
        def read(url,limit,mode="raw"):
            if "/commits/" in url:return json.dumps({"sha":pin,"commit":{"committer":{"date":now.isoformat()}}}).encode()
            if "/contents/" in url:return json.dumps(envelope if mode=="contents" else meta).encode()
            if "/git/blobs/" in url:
                if mode=="tampered":return json.dumps({**envelope,"content":base64.b64encode(raw+b" ").decode()}).encode()
                return json.dumps(envelope).encode()
            if mode!="raw":raise OSError("raw transport unavailable")
            return raw
        def fetch(mode):
            return peer_fetch("tier1_quant_terminal","state",path,now,lambda u,l:read(u,l,mode))
        direct,inline,blob=fetch("raw"),fetch("contents"),fetch("blob")
        self.assertEqual(len(direct),1)
        self.assertEqual({direct[0]["source_receipt_id"],inline[0]["source_receipt_id"],blob[0]["source_receipt_id"]}, {direct[0]["source_receipt_id"]})
        self.assertEqual(blob[0]["source_transport"],"PINNED_GIT_BLOB_BASE64")
        self.assertEqual(inline[0]["source_transport"],"PINNED_CONTENTS_BASE64")
        self.assertEqual({k:v["template_id"] for k,v in peer_designs(direct).items()},
                         {k:v["template_id"] for k,v in peer_designs(blob).items()})
        with self.assertRaises(ValueError):fetch("tampered")

