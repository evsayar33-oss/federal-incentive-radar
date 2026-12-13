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
