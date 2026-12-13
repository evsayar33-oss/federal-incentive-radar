import unittest
from radar.universe_observations import record,at,health

class Observations(unittest.TestCase):
    def test_exact_observed_dates_no_carry(self):
        s={}
        self.assertEqual(record(s,"2026-12-10",["A","B"],retain=True),"OBSERVED_ONLY")
        record(s,"2026-12-12",["B","C"],retain=True)
        self.assertEqual(at(s,"2026-12-10"),["A","B"])
        self.assertEqual(at(s,"2026-12-12"),["B","C"])
        self.assertIsNone(at(s,"2026-12-11"))
        self.assertFalse(health(s)["exact_index_membership_verified"])
        self.assertEqual(record(s,"2026-12-12",["B","C"],retain=True),"ALREADY_OBSERVED")
        self.assertEqual(record(s,"2026-12-12",["D"],retain=True),"OBSERVATION_ORDER_OR_REVISION_UNVERIFIED")
        self.assertEqual(len(s["observations"]),2)

    def test_digest_only(self):
        s={}
        record(s,"2026-12-10",["A"])
        self.assertIsNone(at(s,"2026-12-10"))
        self.assertNotIn("last_values",s)
        self.assertFalse(health(s)["retained_symbol_deltas"])

if __name__=="__main__":
    unittest.main()
