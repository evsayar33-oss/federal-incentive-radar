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

    def test_reissued_event_is_not_new_research_observation(self):
        from radar import native_grid_forward as fw
        ix=pd.bdate_range("2025-01-01",periods=200)
        prices={"SPY":pd.Series([100+i*.1 for i in range(len(ix))],index=ix),
                "A":pd.Series([100+i*.5 for i in range(len(ix))],index=ix)}
        e={"day":ix[70],"known":ix[70].tz_localize("UTC"),"event_id":"same","ticker":"A",
           "family":"federal_award","source":"first"}
        late={**e,"known":ix[120].tz_localize("UTC"),"day":ix[120],"source":"second"}
        missing={**late,"event_id":""}
        self.assertEqual(list(n.unique_events([late,missing,e])),[e])
        a,b=n.study([e],prices),n.study([late,e],prices)
        self.assertEqual(a["results"],b["results"])
        self.assertEqual(b["unique_explicit_event_issuer_keys"],1)
        self.assertFalse(b["cross_id_independence_proven"])
        self.assertEqual(fw.evaluate([late,e],prices),fw.evaluate([e],prices))
