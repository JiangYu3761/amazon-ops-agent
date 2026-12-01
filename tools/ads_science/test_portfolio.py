"""Check constrained allocation against independent enumeration on small problems."""
import copy
import itertools
import unittest

from test_ads_science import run, JOBS


class Portfolio(unittest.TestCase):
    def test_known_optimum(self):
        v=run("portfolio_allocation")["values"]
        self.assertEqual(v["chosen_offers"],["A","B"])
        self.assertEqual((v["additional_spend"],v["unallocated_room"],v["conservative_scenario_net_contribution"]),(110,10,50))

    def test_same_horizon_and_dependency_required(self):
        for key in ("common_horizon_and_baseline","compatible_effects_after_exclusions"):
            self.assertEqual(run("portfolio_allocation",data={key:False})["status"],"observe")
        self.assertEqual(run("portfolio_allocation",data={"orders_evidence":"attributed_orders_only"})["status"],"observe")

    def test_no_spend_allows_empty_set(self):
        v=run("portfolio_allocation",data={"approved_spend_room":0})["values"]
        self.assertEqual(v["chosen_offers"],[])
        self.assertEqual(v["conservative_scenario_net_contribution"],0)

    def test_empty_set_for_unprofitable_offers(self):
        opts=[dict(r,incremental_orders_low=0) for r in JOBS["portfolio_allocation"]["data"]["offers"]]
        v=run("portfolio_allocation",data={"offers":opts})["values"]
        self.assertEqual(v["additional_spend"],0)
        self.assertEqual(v["unallocated_room"],120)

    def test_zero_inventory_blocks_positive_option(self):
        prods=[dict(r,stock_units_after_baseline_and_reserve=0) for r in JOBS["portfolio_allocation"]["data"]["products"]]
        self.assertEqual(run("portfolio_allocation",data={"products":prods})["values"]["chosen_offers"],[])

    def test_cheaper_of_equal_lower_profit(self):
        o=copy.deepcopy(JOBS["portfolio_allocation"]["data"]["offers"][0])
        cheap=dict(o,id="cheap",extra_spend=40,incremental_orders_low=3,incremental_orders_high=4)
        o["id"]="costly"
        v=run("portfolio_allocation",data={"offers":[o,cheap]})["values"]
        self.assertEqual(v["chosen_offers"],["cheap"])

    def test_overlap_and_campaign_exclusion(self):
        a=copy.deepcopy(JOBS["portfolio_allocation"]["data"]["offers"][0])
        a.update(extra_spend=20,incremental_orders_low=2,incremental_orders_high=2,exclusion_groups=["shared"])
        b=dict(a,id="same-audience",sku="Y",campaign="other")
        self.assertEqual(len(run("portfolio_allocation",data={"offers":[a,b]})["values"]["chosen_offers"]),1)
        b.update(campaign=a["campaign"],exclusion_groups=[])
        self.assertEqual(len(run("portfolio_allocation",data={"offers":[a,b]})["values"]["chosen_offers"]),1)

    def test_malformed_options(self):
        options=JOBS["portfolio_allocation"]["data"]["offers"]
        for extra in ({"sku":"missing"},{"extra_spend":1.001},{"exclusion_groups":["a","a"]}):
            with self.subTest(extra=extra):
                self.assertEqual(run("portfolio_allocation",data={"offers":[dict(options[0],**extra)]})["status"],"invalid_input")

    def test_negative_margin_cannot_be_funded(self):
        d=JOBS["portfolio_allocation"]["data"]
        prods=[dict(row,contribution_per_incremental_order=-8) for row in d["products"]]
        v=run("portfolio_allocation",data={"products":prods})["values"]
        self.assertEqual(v["chosen_offers"],[])


if __name__=="__main__":
    unittest.main()
