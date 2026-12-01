import unittest

from test_ads_science import JOBS, run


class NewToBrand(unittest.TestCase):
    def test_cost_doubles_with_half_the_ntb_share(self):
        values=run("ntb_cost_drivers")["values"]
        self.assertEqual(values["reference"]["ntb_cost"],25)
        self.assertEqual(values["current"]["ntb_cost"],50)
        for key, expected in (("cost_per_attributed_order",0),("eligibility_share",0),("ntb_share_among_eligible",25)):
            self.assertAlmostEqual(values["contributions"][key],expected,places=12)

    def test_changed_eligible_denominator_separated(self):
        old=JOBS["ntb_cost_drivers"]["data"]["reference"]
        v=run("ntb_cost_drivers",data={"current":dict(old,eligible_orders=50,new_to_brand_orders=20)})["values"]
        self.assertAlmostEqual(v["contributions"]["eligibility_share"],25)
        self.assertAlmostEqual(v["contributions"]["ntb_share_among_eligible"],0)

    def test_native_zero_new_orders_preserved(self):
        cur=dict(JOBS["ntb_cost_drivers"]["data"]["current"],new_to_brand_orders=0)
        r=run("ntb_cost_drivers",data={"current":cur})
        self.assertEqual(r["values"]["current"]["new_to_brand_orders"],0)
        self.assertIsNone(r["values"]["current"]["ntb_cost"])
        self.assertIsNone(r["values"]["contributions"])

    def test_impossible_counts_and_missing_eligibility(self):
        cur=dict(JOBS["ntb_cost_drivers"]["data"]["current"],eligible_orders=10,new_to_brand_orders=12)
        self.assertEqual(run("ntb_cost_drivers",data={"current":cur})["status"],"invalid_input")
        self.assertEqual(run("ntb_cost_drivers",data={"consistent_brand_eligibility_definition":False})["status"],"observe")

    def test_native_report_scope(self):
        self.assertEqual(run("ntb_cost_drivers",scope={"ad_product":"SP"})["status"],"not_applicable")
        self.assertEqual(run("ntb_cost_drivers",scope={"interaction":"assigned"})["status"],"observe")
        self.assertEqual(run("ntb_cost_drivers",scope={"interaction":"view"})["status"],"calculated")
