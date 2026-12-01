import unittest
import pandas as pd
from radar.h083_expansion import select_rotation
class Continuity(unittest.TestCase):
    def test_budget_rotates(self):
        ready=pd.DataFrame({"ticker":["A","B","C"]})
        state={"A":{"last_attempt":"2026-01-01"}}
        self.assertEqual(select_rotation(ready,1,state).ticker.tolist(),["B"])
        state["B"]={"last_attempt":"2026-01-02"}
        self.assertEqual(select_rotation(ready,1,state).ticker.tolist(),["C"])
