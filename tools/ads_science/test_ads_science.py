"""Reference values, invariants, and decision guardrails. All inputs are synthetic."""
import copy
import json
import math
from pathlib import Path
import subprocess
import sys
import unittest

from scipy.stats import betabinom, binomtest, hypergeom

import ads_science as science

HERE = Path(__file__).resolve().parent
FIXTURE = json.loads((HERE/"example_input.json").read_text())
SCOPE = FIXTURE["scope"]
JOBS = {j["method"]:j for j in FIXTURE["jobs"]}


def run(method, *, data=None, scope=None):
    job=copy.deepcopy(JOBS[method])
    job["scope"].update(scope or {})
    job["data"].update(data or {})
    return science.evaluate_job(job,SCOPE)


class Contract(unittest.TestCase):
    def test_all_examples_run(self):
        r=science.evaluate(FIXTURE)["results"]
        self.assertEqual(set(science.METHODS),{x["method"] for x in r})
        self.assertTrue(all(x["status"]=="calculated" and x["mode"]=="shadow" and x["scope"]["basis"]=="synthetic" for x in r))

    def test_repeatable_without_mutation(self):
        snap=copy.deepcopy(FIXTURE)
        self.assertEqual(science.evaluate(FIXTURE),science.evaluate(FIXTURE))
        self.assertEqual(snap,FIXTURE)

    def test_missing_field_is_not_zero(self):
        self.assertEqual(run("cvr_interval",data={"eligible":None})["status"],"missing_input")

    def test_invalid_counts(self):
        for bad in (True,-1,1.3,2**53,math.nan,math.inf,"20"):
            with self.subTest(bad=bad):
                self.assertEqual(run("cvr_interval",data={"eligible":bad})["status"],"invalid_input")

    def test_conversions_must_not_exceed_unique_units(self):
        self.assertEqual(run("cvr_interval",data={"eligible":2,"converted":3})["status"],"invalid_input")

    def test_zero_denominator_is_observation(self):
        r=run("cvr_interval",data={"eligible":0,"converted":0})
        self.assertEqual(r["status"],"observe")
        self.assertNotIn("values",r)

    def test_stale_and_pending_maturity(self):
        for scope in ({"complete":False},{"mature":False},{"final_refresh_date":"2026-11-22"},
                      {"as_of_date":"2026-11-22","final_refresh_date":"2026-11-22"}):
            with self.subTest(scope=scope):
                self.assertEqual(run("cvr_interval",scope=scope)["status"],"observe")

    def test_future_refresh_invalid(self):
        self.assertEqual(run("cvr_interval",scope={"final_refresh_date":"2026-12-01"})["status"],"invalid_input")

    def test_bad_metadata(self):
        for scope in ({"start_date":"2026-12-04"},{"business_timezone":"Nowhere/Here"},{"currency":"USD/EUR"},
                      {"end_date":"2026-02-30"},{"basis":"guess"},{"basis":"observed"}):
            with self.subTest(scope=scope):
                self.assertEqual(run("cvr_interval",scope=scope)["status"],"invalid_input")

    def test_non_click_and_order_counts_cannot_supply_binary_trials(self):
        for scope in ({"event_unit":"orders_per_click"},{"interaction":"view"},{"interaction":"combined"}):
            with self.subTest(scope=scope):
                self.assertEqual(run("zero_signal",scope=scope)["status"],"observe")

    def test_invalid_row_does_not_block_other_identifiable_rows(self):
        d=copy.deepcopy(FIXTURE)
        d["jobs"][0]["data"]["eligible"]="bad"
        out=science.evaluate(d)["results"]
        self.assertEqual(out[0]["status"],"invalid_input")
        self.assertEqual(out[1]["status"],"calculated")

    def test_repeated_batch_id_rejected(self):
        d=copy.deepcopy(FIXTURE)
        d["jobs"].append(d["jobs"][0])
        with self.assertRaises(science.EvidenceError):science.evaluate(d)

    def test_wrong_version_rejected(self):
        with self.assertRaises(science.EvidenceError):science.evaluate(dict(FIXTURE,version="R1"))

    def test_cli_rejects_duplicate_json_keys_and_nonfinite_literals(self):
        for line in ('{"version":"R1","version":"R2.0.0"}','{"v":NaN}'):
            with self.subTest(line=line):
                result=subprocess.run([sys.executable,str(HERE/"ads_science.py"),"-"],input=line,text=True,capture_output=True)
                self.assertEqual(result.returncode,2)
                self.assertEqual(json.loads(result.stderr)["status"],"invalid_batch")


class StatisticalEvidence(unittest.TestCase):
    def test_exact_binomial_interval_matches_independent_root_finder(self):
        for k,n in ((0,1),(1,1),(0,10),(1,10),(7,19),(99,100),(100,100)):
            with self.subTest(k=k,n=n):
                got=run("cvr_interval",data={"eligible":n,"converted":k})["values"]
                want=binomtest(k,n).proportion_ci(.95,method="exact")
                self.assertAlmostEqual(got["exact_binomial_lower_95"],want.low,places=10)
                self.assertAlmostEqual(got["exact_binomial_upper_95"],want.high,places=10)

    def test_wilson_matches_score_inversion_in_scipy(self):
        for k,n in ((0,3),(1,4),(2,30),(100,100),(47,101)):
            with self.subTest(k=k,n=n):
                got=science.wilson_bounds(k,n)
                want=binomtest(k,n).proportion_ci(.95,method="wilson")
                self.assertAlmostEqual(got[0],want.low,places=13)
                self.assertAlmostEqual(got[1],want.high,places=13)

    def test_eligible_unit_semantics_and_fixed_look(self):
        for field in ("independent_units","fixed_window"):
            self.assertEqual(run("cvr_interval",data={field:False})["status"],"observe")

    def test_wilson_narrows_for_same_rate(self):
        a=science.wilson_bounds(2,10)
        b=science.wilson_bounds(200,1000)
        self.assertLess(b[1]-b[0],a[1]-a[0])

    def test_predictive_matches_beta_binomial(self):
        for h,y,n in ((25,2,30),(2000,160,30),(50,0,15),(30,30,3),(500,0,110000)):
            with self.subTest(h=h,y=y,n=n):
                got=run("zero_signal",data={"reference":{"eligible":h,"converted":y},"current":{"eligible":n,"converted":0}})
                self.assertEqual(got["status"],"calculated")
                self.assertAlmostEqual(got["values"]["predictive_zero_probability"],betabinom.pmf(0,n,y+.5,h-y+.5),places=9)

    def test_small_reference_reverses_naive_review(self):
        r=run("zero_signal")
        self.assertLess((1-.08)**30,.1)
        self.assertGreater(r["values"]["predictive_zero_probability"],.1)
        self.assertEqual(r["interpretation"],"observe")

    def test_budget_pressure_and_reference_uncertainty(self):
        ref={"eligible":2000,"converted":160}
        imp=run("zero_signal",data={"reference":ref,"current":{"eligible":60,"converted":0}})
        self.assertEqual(imp["interpretation"],"query_review_candidate")
        cheap=run("zero_signal",data={"reference":ref,"current":{"eligible":60,"converted":0},"spend":1})
        self.assertEqual(cheap["interpretation"],"observe")
        uncertain=run("zero_signal",data={"reference":{"eligible":100,"converted":10}})
        self.assertEqual(uncertain["interpretation"],"baseline_sensitive")

    def test_no_false_zero_signal_after_order(self):
        self.assertEqual(run("zero_signal",data={"current":{"eligible":30,"converted":1}})["status"],"not_applicable")

    def test_reference_availability_rules_differ(self):
        # Descriptive prior week may have been finally refreshed after the new week started.
        recent={"reference_end":"2026-11-08","reference_available":"2026-11-17"}
        self.assertEqual(run("acos_drivers",data=recent)["status"],"calculated")
        self.assertEqual(run("zero_signal",data=recent)["status"],"observe")
        self.assertEqual(run("acos_drivers",data={"reference_available":"2026-10-12"})["status"],"observe")

    def test_future_reference_and_overlap_blocked(self):
        for d in ({"reference_available":"2026-12-01"},{"reference_end":"2026-11-09","reference_available":"2026-11-25"},
                  {"comparable_reference":False}):
            self.assertEqual(run("acos_drivers",data=d)["status"],"observe")

    def test_holm_known_p_and_permutation(self):
        a=[.04,.01,.03,.002]
        want=[.06,.03,.06,.008]
        for x,y in zip(science.holm_adjust(a),want):self.assertAlmostEqual(x,y)
        self.assertEqual(science.holm_adjust(a)[::-1],science.holm_adjust(a[::-1]))

    def test_fisher_tail_matches_hypergeometric(self):
        r=run("search_family")["values"]
        self.assertEqual(r["flagged"],1)
        first=r["targets"][0]
        self.assertAlmostEqual(first["raw_p"],hypergeom.cdf(1,200,21,100),places=14)
        self.assertAlmostEqual(first["adjusted_p"],3*first["raw_p"])
        self.assertFalse(r["targets"][2]["testable"])
        self.assertEqual(r["targets"][2]["adjusted_p"],1)

    def test_no_cherry_picked_family(self):
        for change in ({"complete_prespecified_family":False},{"fixed_window":False},{"independent_units_and_disjoint_cohorts":False}):
            self.assertEqual(run("search_family",data=change)["status"],"observe")
        self.assertEqual(run("search_family",data={"family_size":2})["status"],"invalid_input")

    def test_duplicate_target_rejected(self):
        t=copy.deepcopy(JOBS["search_family"]["data"]["targets"])
        t[1]["id"]=t[0]["id"]
        self.assertEqual(run("search_family",data={"targets":t})["status"],"invalid_input")


class Operations(unittest.TestCase):
    def test_matching_weekday_and_approved_comparable_days(self):
        v=run("weekday_anomaly")["values"]
        self.assertEqual((v["reference_count"],v["median"],v["mad"]),(8,100.5,1.5))
        self.assertAlmostEqual(v["modified_z"],.6744897501960817*(180-100.5)/1.5)

    def test_unchanged_flat_history(self):
        hist=[dict(x,value=100) for x in JOBS["weekday_anomaly"]["data"]["history"]]
        r=run("weekday_anomaly",data={"history":hist,"value":100,"material_change_floor":0})
        self.assertEqual(r["interpretation"],"within_reference")
        self.assertIsNone(r["values"]["modified_z"])
        self.assertEqual(run("weekday_anomaly",data={"history":hist,"value":150})["interpretation"],"flat_reference_changed")

    def test_small_material_effect_suppressed(self):
        self.assertEqual(run("weekday_anomaly",data={"value":102})["interpretation"],"below_material_change")

    def test_short_reference_observes(self):
        self.assertEqual(run("weekday_anomaly",data={"history":JOBS["weekday_anomaly"]["data"]["history"][:7]})["status"],"observe")

    def test_anomaly_duplicate_date_or_non_daily_period(self):
        h=JOBS["weekday_anomaly"]["data"]["history"]
        self.assertEqual(run("weekday_anomaly",data={"history":h+[h[0]]})["status"],"invalid_input")
        self.assertEqual(run("weekday_anomaly",scope={"start_date":"2026-11-13"})["status"],"invalid_input")

    def test_acos_falls_apart_into_expected_components(self):
        v=run("acos_drivers")["values"]
        self.assertEqual(v["delta_acos_pp"],20)
        self.assertEqual(v["contributions_pp"],{"cpc":0.0,"orders_per_click":20.0,"aov":0.0})

    def test_acos_unchanged_with_offsetting_drivers(self):
        current={"spend":1600,"attributed_sales":8000,"orders":200,"clicks":1000}
        v=run("acos_drivers",data={"current":current})["values"]
        self.assertEqual(v["delta_acos_pp"],0)
        self.assertGreater(v["contributions_pp"]["cpc"],0)
        self.assertAlmostEqual(sum(v["contributions_pp"].values()),0,places=12)

    def test_zeros_never_imputed_in_log_decomposition(self):
        d=dict(JOBS["acos_drivers"]["data"]["current"],orders=0)
        self.assertEqual(run("acos_drivers",data={"current":d})["status"],"observe")
        self.assertEqual(run("acos_drivers",scope={"interaction":"view"})["status"],"observe")

    def test_simpson_reversal(self):
        v=run("traffic_mix")["values"]
        for key,value in (("delta_cvr_pp",-13),("within_pp",3),("mix_pp",-16),("entry_exit_pp",0)):
            self.assertAlmostEqual(v[key],value,places=12)

    def test_entering_and_leaving_strata(self):
        d={"groups":[{"id":"gone","reference":{"eligible":100,"converted":20},"current":{"eligible":0,"converted":0}},
                     {"id":"new","reference":{"eligible":0,"converted":0},"current":{"eligible":100,"converted":5}}],
           "reference_total":{"eligible":100,"converted":20},"current_total":{"eligible":100,"converted":5}}
        v=run("traffic_mix",data=d)["values"]
        self.assertEqual((v["within_pp"],v["mix_pp"]),(0,0))
        self.assertAlmostEqual(v["entry_exit_pp"],-15)

    def test_mix_requires_reconciliation_and_exclusivity(self):
        self.assertEqual(run("traffic_mix",data={"mutually_exclusive_groups":False})["status"],"observe")
        self.assertEqual(run("traffic_mix",data={"reference_total":{"eligible":1000,"converted":180}})["status"],"invalid_input")

    def test_decimal_budget_break_even(self):
        v=run("budget_economics",data={"extra_spend":.03,"contribution_per_incremental_order":.01})["values"]
        self.assertEqual(v["break_even_incremental_orders"],3)
        v=run("budget_economics",data={"extra_spend":60.01})["values"]
        self.assertEqual(v["break_even_incremental_orders"],4)

    def test_budget_loss_range_and_state(self):
        r=run("budget_economics")
        self.assertEqual(r["interpretation"],"range_crosses_break_even")
        self.assertEqual((r["values"]["net_contribution_low"],r["values"]["net_contribution_high"]),(-20,20))
        self.assertEqual(run("budget_economics",data={"incremental_orders_high":2})["interpretation"],"below_break_even_throughout")

    def test_profit_inventory_and_cash_guardrails(self):
        r=run("budget_economics",data={"contribution_per_incremental_order":-2,"approved_spend_room":5,"stock_units_after_baseline_and_reserve":1})
        self.assertEqual(len(r["values"]["constraints"]),3)
        self.assertIsNone(r["values"]["break_even_incremental_orders"])
        self.assertEqual(r["interpretation"],"guardrail_blocked")

    def test_attribution_is_not_incrementality(self):
        self.assertEqual(run("budget_economics",data={"orders_evidence":"attributed_orders_only"})["status"],"observe")
        self.assertEqual(run("budget_economics",data={"orders_evidence":"randomized_estimate"})["status"],"missing_input")
        self.assertEqual(run("budget_economics",data={"objective":"reach"})["status"],"not_applicable")

    def test_reversed_order_range(self):
        self.assertEqual(run("budget_economics",data={"incremental_orders_low":5})["status"],"invalid_input")


class ExperimentsAndReach(unittest.TestCase):
    def test_positive_point_but_inconclusive_lift(self):
        r=run("randomized_lift")
        self.assertAlmostEqual(r["values"]["lift_pp"],2)
        self.assertLess(r["values"]["lower_95_pp"],0)
        self.assertGreater(r["values"]["upper_95_pp"],2)
        self.assertEqual(r["interpretation"],"practical_effect_unresolved")

    def test_symmetric_reversal(self):
        d=JOBS["randomized_lift"]["data"]
        direct=run("randomized_lift")["values"]
        inverse=run("randomized_lift",data={"treatment":d["control"],"control":d["treatment"]})["values"]
        self.assertAlmostEqual(direct["upper_95_pp"],-inverse["lower_95_pp"],places=12)

    def test_resolved_useful_lift_vs_smaller_practical_target(self):
        d={"treatment":{"eligible":10000,"converted":1500},"control":{"eligible":10000,"converted":1000}}
        r=run("randomized_lift",data=d)
        self.assertEqual(r["interpretation"],"interval_above_practical_floor")
        self.assertEqual(run("randomized_lift",data=dict(d,minimum_useful_lift_pp=10))["interpretation"],"interval_below_practical_floor")
        self.assertEqual(run("randomized_lift",data={"control":d["treatment"],"treatment":d["control"]})["interpretation"],"interval_indicates_harm")

    def test_uncontrolled_before_after_abstains(self):
        for f in ("random_assignment","independent_units","intention_to_treat","common_outcome_window","no_material_spillover","primary_outcome_prespecified","fixed_window"):
            self.assertEqual(run("randomized_lift",data={f:False})["status"],"observe")
        self.assertEqual(run("randomized_lift",scope={"interaction":"click"})["status"],"observe")

    def test_assignment_incompatibilities(self):
        self.assertEqual(run("randomized_lift",data={"treatment":{"eligible":100,"converted":10}})["status"],"observe")
        d={"allocation_design":"fixed_counts","assigned_treatment":1000,"assigned_control":1000}
        self.assertEqual(run("randomized_lift",data=d)["status"],"calculated")
        self.assertEqual(run("randomized_lift",data=dict(d,assigned_control=1005))["status"],"observe")
        self.assertEqual(run("randomized_lift",data={"allocation_design":"cluster"})["status"],"not_applicable")

    def test_overlap_reconciles(self):
        v=run("audience_overlap")["values"]
        self.assertEqual((v["overlap"],v["additional_distinct_reach_vs_a"]),(6000,2000))
        self.assertEqual(v["share_of_b_already_reached"],.75)
        self.assertEqual(v["additional_media_cost_per_1000_newly_reached"],75)

    def test_full_overlap_returns_no_cost_per_new_reach(self):
        v=run("audience_overlap",data={"union_reach":10000})["values"]
        self.assertEqual(v["additional_distinct_reach_vs_a"],0)
        self.assertIsNone(v["additional_media_cost_per_1000_newly_reached"])

    def test_platform_dedup_union_is_required(self):
        self.assertEqual(run("audience_overlap",data={"union_reach":None})["status"],"missing_input")
        for union in (9999,18001):
            self.assertEqual(run("audience_overlap",data={"union_reach":union})["status"],"invalid_input")
        self.assertEqual(run("audience_overlap",data={"same_identity_definition":False})["status"],"observe")

    def test_blanket_maturity_does_not_block_delivery_only_module(self):
        self.assertEqual(run("audience_overlap",scope={"mature":False,"final_refresh_date":None})["status"],"calculated")
        self.assertEqual(run("audience_overlap",scope={"complete":False})["status"],"observe")

    def test_brier_matches_expanded_individual_loss(self):
        v=run("forecast_backtest")["values"]
        labels=[1]*10+[0]*90+[1]*20+[0]*80
        probs=[.1]*100+[.2]*100
        self.assertAlmostEqual(v["candidate_brier"],sum((p-y)**2 for p,y in zip(probs,labels))/len(labels))
        self.assertAlmostEqual(v["candidate_minus_baseline"],-.0025)
        self.assertEqual((v["n_units"],v["mature_cohorts"],v["pending_cohorts"]),(200,2,1))

    def test_brier_never_peeks_at_future_labels(self):
        rows=copy.deepcopy(JOBS["forecast_backtest"]["data"]["cohorts"])
        rows[0].update(labels_available="2026-12-05",eligible=1,converted=99999)
        r=run("forecast_backtest",data={"cohorts":rows})
        self.assertEqual(r["values"]["n_units"],100)
        self.assertEqual(r["values"]["pending_cohorts"],2)

    def test_brier_rejects_leakage_and_duplicate_outcome_windows(self):
        for field,val in [("predictions_locked","2026-11-09"),("candidate_training_available","2026-11-09"),("labels_available","2026-11-11")]:
            rows=copy.deepcopy(JOBS["forecast_backtest"]["data"]["cohorts"])
            rows[0][field]=val
            self.assertEqual(run("forecast_backtest",data={"cohorts":rows})["status"],"observe")
        rows=copy.deepcopy(JOBS["forecast_backtest"]["data"]["cohorts"])
        rows.append(dict(rows[0],id="another-key"))
        self.assertEqual(run("forecast_backtest",data={"cohorts":rows})["status"],"invalid_input")

    def test_brier_all_pending_returns_no_score(self):
        rows=[dict(row,labels_available=None) for row in JOBS["forecast_backtest"]["data"]["cohorts"]]
        r=run("forecast_backtest",data={"cohorts":rows})
        self.assertEqual(r["interpretation"],"no_mature_holdout")
        self.assertIsNone(r["values"]["candidate_brier"])

    def test_brier_rejects_cherry_picking(self):
        self.assertEqual(run("forecast_backtest",data={"all_eligible_cohorts_included":False})["status"],"observe")
        self.assertEqual(run("forecast_backtest",data={"candidate_version":"synthetic-old"})["status"],"invalid_input")


if __name__=="__main__":
    unittest.main()
