import unittest
import pandas as pd
from radar import native_event_grid as n

class NativeEvents(unittest.TestCase):
    def test_feature_clock_and_missing_sector(self):
        ix=pd.bdate_range("2025-01-01",periods=150)
        prices={"SPY":pd.Series([100+i*.1 for i in range(150)],index=ix),
                "A":pd.Series([100+i*.5 for i in range(150)],index=ix)}
        e={"day":ix[70],"known":ix[70].tz_localize("UTC"),"event_id":"event","ticker":"A","family":"federal_award"}
        f,m=n.signal_features(e,prices)
        prices["A"].loc[ix[71]:]*=2
        f2,m2=n.signal_features(e,prices)
        self.assertEqual(f,f2)
        self.assertIsNone(n.qualifies(f[20],"sector_relative"))
        r=n.study([e],prices)
        self.assertEqual(r["planned"],len(n.RULES))
        self.assertGreater(r["with_exposure"],0)
        self.assertFalse(r["paper_approved"])
        negatives=[x for x in r["results"] if x["strategy_recovery"]["original_nonpositive_diagnostic_by_year"]]
        self.assertTrue(negatives)
        self.assertTrue(all(x["strategy_recovery"]["outcome_conditioned"] for x in negatives))
