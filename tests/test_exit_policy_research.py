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
