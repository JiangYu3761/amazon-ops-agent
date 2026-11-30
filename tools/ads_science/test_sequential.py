"""Anytime monitoring checks with an independent likelihood and stopping-probability oracle."""
import copy
import math
import unittest
from test_ads_science import JOBS,run


class AnytimeMonitoring(unittest.TestCase):
    def test_terminal_value_matches_direct_likelihood(self):
        d=run("sequential_cvr_watch")
        v=d["values"]
        p=v["fixed_rate_floor"]
        n,k=v["eligible"],v["converted"]
        self.assertAlmostEqual(v["latest_e"],sum((q/p)**k*((1-q)/(1-p))**(n-k) for q in v["alternative_rates"])/3,places=9)
        self.assertEqual(d["interpretation"],"review_first_crossing")

    def test_partial_replay_preserves_recorded_first_crossing(self):
        rows=JOBS["sequential_cvr_watch"]["data"]["cohorts"]
        full=run("sequential_cvr_watch")["values"]["first_crossing_reconstructed"]
        partial=[r for r in rows if r["date"]<=full]
        v=run("sequential_cvr_watch",data={"cohorts":partial},scope={"end_date":full})["values"]
        self.assertEqual(v["first_crossing_reconstructed"],full)

    def test_null_e_mean_never_exceeds_initial_value(self):
        p0=.1; n=8
        d=JOBS["sequential_cvr_watch"]["data"]["cohorts"][0]
        for true_rate in (p0,.15,.28):
            moment=0.0
            for k in range(n+1):
                rows=[dict(d,eligible=n,converted=k)]
                v=run("sequential_cvr_watch",scope={"end_date":d["date"]},data={"cohorts":rows})["values"]
                moment += math.comb(n,k)*true_rate**k*(1-true_rate)**(n-k)*v["latest_e"]
            self.assertLessEqual(moment,1+1e-12)
            if true_rate==p0:self.assertAlmostEqual(moment,1.0,places=12)

    def test_missing_or_repeated_calendar_day_blocks(self):
        rows=JOBS["sequential_cvr_watch"]["data"]["cohorts"]
        for bad in (rows[1:],rows[:-1],rows[:2]+[rows[1]]+rows[2:]):
            self.assertEqual(run("sequential_cvr_watch",data={"cohorts":bad})["status"],"observe")

    def test_late_registration_rolling_restart_and_posthoc_family_block(self):
        d=JOBS["sequential_cvr_watch"]["data"]
        for bad in ({"registered_on":d["watch_start"]},{"watch_start":"2026-11-10"},
                    {"fixed_watch_and_floor":False},{"prespecified_watch_family":False},{"nonrepeating_units":False}):
            self.assertEqual(run("sequential_cvr_watch",data=bad)["status"],"observe")

    def test_alert_persists_even_after_latest_e_recovers(self):
        rows=copy.deepcopy(JOBS["sequential_cvr_watch"]["data"]["cohorts"])
        rows[-1].update(eligible=150,converted=150)
        r=run("sequential_cvr_watch",data={"cohorts":rows})
        self.assertEqual(r["interpretation"],"review_first_crossing")
        self.assertLess(r["values"]["latest_e"],r["values"]["e_threshold"])

    def test_multiple_declared_watches_raise_threshold(self):
        v=run("sequential_cvr_watch",data={"registered_watch_count":8})["values"]
        self.assertAlmostEqual(v["e_threshold"],160.0)
        self.assertEqual(v["first_crossing_reconstructed"],None)

    def test_pure_delivery_report_cannot_supply_binary_clicks(self):
        self.assertEqual(run("sequential_cvr_watch",scope={"event_unit":"orders_per_click"})["status"],"observe")

    def test_zero_eligible_preserves_e_one(self):
        rows=[dict(r,eligible=0,converted=0) for r in JOBS["sequential_cvr_watch"]["data"]["cohorts"]]
        out=run("sequential_cvr_watch",data={"cohorts":rows})
        self.assertEqual(out["interpretation"],"no_eligible_clicks")
        self.assertAlmostEqual(out["values"]["latest_e"],1)


if __name__=="__main__":
    unittest.main()
