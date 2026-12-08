import unittest
import numpy as np
import pandas as pd
from radar import event_placebo as p


class EventPlacebo(unittest.TestCase):
    def setUp(self):
        self.days = pd.bdate_range("2024-01-02", periods=400)
        self.spy = pd.Series(100*1.0003**np.arange(400), index=self.days)
        self.stock = pd.Series(100*1.0005**np.arange(400), index=self.days)
        self.event = {"ticker":"A","event_id":"e1","family":"federal_award",
                      "day":self.days[300],"known":self.days[300].tz_localize("UTC")}

    def study(self, events=None, stock=None):
        return p.study(events or [self.event], {"SPY":self.spy,"A":self.stock if stock is None else stock})

    def test_matched_controls_prior_and_nonoverlapping(self):
        r=self.study()
        self.assertEqual(len(r["pairs"]),3)
        for row in r["pairs"]:
            self.assertGreaterEqual(len(row["controls"]),2)
            self.assertLess(abs(row["paired_delta"]),1e-10)
            self.assertAlmostEqual(row["paired_path"]["delta"]["adverse"],0)
            self.assertAlmostEqual(row["paired_path"]["delta"]["favourable"],0)
            if row["horizon"]==5:self.assertIsNone(row["paired_path"]["event"]["late_excess"])
            else:self.assertAlmostEqual(row["paired_path"]["delta"]["late_excess"],0)
            ordered=sorted(row["controls"],key=lambda x:x["entry_day"])
            for c in ordered:
                self.assertLess(c["exit_day"],row["feature_day"])
            for a,b in zip(ordered,ordered[1:]):
                self.assertLess(a["exit_day"],b["entry_day"])
        self.assertFalse(r["paper_approved"])
        self.assertFalse(r["live_allowed"])

    def test_future_changes_outcome_not_selection(self):
        before=self.study()["pairs"]
        shock=self.stock.copy();shock.iloc[310:]*=1.5
        after=self.study(stock=shock)["pairs"]
        for a,b in zip(before,after):
            self.assertEqual(a["controls"],b["controls"])
        self.assertAlmostEqual(after[1]["paired_delta"],before[1]["paired_delta"]+.5*(self.stock.iloc[321]/self.stock.iloc[301]))

    def test_missing_prices_and_recorded_events(self):
        other=dict(self.event,event_id="other",day=self.days[220],known=self.days[220].tz_localize("UTC"))
        r=self.study(events=[other,self.event])
        for row in r["pairs"]:
            if row["event_id"]=="e1":
                for c in row["controls"]:
                    self.assertFalse(c["feature_day"]<=str(self.days[220].date())<=c["exit_day"])
        missing=self.stock.copy();missing.iloc[302]=np.nan
        r=self.study(stock=missing)
        self.assertEqual(r["pairs"],[])
        self.assertTrue(all(x["coverage"].get("missing_outcome")==1 for x in r["summary"]))


if __name__=="__main__":unittest.main()
