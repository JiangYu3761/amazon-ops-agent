"""Revision, restart, provenance and evidence-basis checks; anonymized test-only identities."""
import copy
import json
import unittest

from test_ads_science import FIXTURE
import ads_science as science
import shadow_register as reg


def documented():
    doc=copy.deepcopy(FIXTURE)
    doc["scope"].update(basis="observed",profile="QA-REGISTER",source_ref="QA:test-only",
                        source_version="QA-revision-1")
    doc["jobs"]=[next(j for j in doc["jobs"] if j["method"]=="cvr_interval")]
    return doc


def go(doc, **kwargs):
    return reg.prepare_rows(reg.batch_inputs(doc),**kwargs)


class Register(unittest.TestCase):
    def test_continuous_watch_has_one_case_and_frozen_plan_across_days(self):
        d=documented()
        d["jobs"]=[copy.deepcopy(next(j for j in FIXTURE["jobs"] if j["method"]=="sequential_cvr_watch"))]
        original=copy.deepcopy(d)
        d["jobs"][0]["data"]["cohorts"].pop()
        d["jobs"][0]["scope"]["end_date"]=d["jobs"][0]["data"]["cohorts"][-1]["date"]
        first=go(d)
        full=go(original,watch_plans=first["watch_plans"])
        self.assertEqual(first["to_append"][0]["case_key"],full["to_append"][0]["case_key"])
        self.assertNotEqual(first["to_append"][0]["record_key"],full["to_append"][0]["record_key"])
        original["jobs"][0]["data"]["fixed_rate_floor"]=.12
        changed=go(original,watch_plans=first["watch_plans"])
        self.assertEqual(changed["to_append"],[])
        self.assertEqual(changed["excluded_or_invalid"][0]["status"],"changed_watch_plan")
        original["jobs"][0]["data"]["fixed_rate_floor"]=.1
        original["jobs"][0]["data"]["cohorts"].pop(0)
        later=original["jobs"][0]["data"]["cohorts"][0]["date"]
        original["jobs"][0]["data"]["watch_start"]=later
        original["jobs"][0]["scope"]["start_date"]=later
        restarted=go(original,watch_plans=first["watch_plans"])
        self.assertEqual(restarted["excluded_or_invalid"][0]["status"],"changed_watch_plan")

    def test_release_fixtures_do_not_reach_actual_register(self):
        self.assertEqual(go(FIXTURE)["to_append"],[])
        self.assertEqual(len(go(FIXTURE)["excluded_or_invalid"]),len(FIXTURE["jobs"]))

    def test_format_and_stable_keys(self):
        out=go(documented())
        self.assertEqual(len(out["headers"]),len(out["to_append"][0]["sheet_values"]))
        self.assertEqual(out["to_append"][0]["sheet_values"][9],"未登记")
        self.assertEqual(out["to_append"],go(documented())["to_append"])

    def test_repeat_view_new_date_skips_previous_version(self):
        d=documented()
        initial=go(d)["to_append"][0]
        d["scope"]["as_of_date"]="2026-12-01"
        out=go(d,prior_ids=[initial["record_key"]])
        self.assertEqual(out["to_append"],[])
        self.assertEqual(out["already_recorded"],[initial["record_key"]])

    def test_source_and_value_revisions_preserve_case(self):
        d=documented()
        base=go(d)["to_append"][0]
        for variant in ("data","source"):
            changed=copy.deepcopy(d)
            if variant=="data":
                changed["jobs"][0]["data"]["converted"]+=1
            else:
                changed["scope"]["source_version"]="QA-revision-2"
            next_row=go(changed,prior_ids=[base["record_key"]])["to_append"][0]
            self.assertEqual(next_row["case_key"],base["case_key"])
            self.assertNotEqual(next_row["record_key"],base["record_key"])

    def test_scope_changes_do_not_merge(self):
        d=documented()
        base=go(d)["to_append"][0]
        for change in ({"currency":"CAD"},{"profile":"QA-2"},{"business_timezone":"UTC"},{"purpose":"discovery"}):
            alt=copy.deepcopy(d)
            alt["scope"].update(change)
            with self.subTest(change=change):
                self.assertNotEqual(go(alt)["to_append"][0]["case_key"],base["case_key"])

    def test_r1_record_cannot_be_inferred_from_the_new_result(self):
        d=documented()
        j=d["jobs"][0]["id"]
        first=go(d)["to_append"][0]
        ref={j:{"decision":"待查","decision_date":"2026-11-24","snapshot":"QA:R1-at-time","action_id":"Q-1","next_check":"2026-12-03"}}
        r=go(d,references=ref)["to_append"][0]
        self.assertNotEqual(first["record_key"],r["record_key"])
        self.assertIn("QA:R1-at-time",r["sheet_values"][9])
        ref[j]["next_check"]="2026-12-05"
        self.assertEqual(go(d,prior_ids=[r["record_key"]],references=ref)["to_append"],[])
        ref[j]["decision_date"]="2027-03-01"
        with self.assertRaises(science.EvidenceError):go(d,references=ref)

    def test_invalid_and_unconfirmed_inputs_have_distinct_paths(self):
        d=documented()
        d["scope"]["mature"]=False
        self.assertIn("observe",go(d)["to_append"][0]["sheet_values"][10])
        d["scope"]["mature"]=True
        d["jobs"][0]["data"]["eligible"]=-1
        self.assertEqual(go(d)["to_append"],[])
        self.assertEqual(go(d)["excluded_or_invalid"][0]["status"],"invalid_input")

    def test_what_if_scenario_under_an_observed_scope_is_still_scenario_only(self):
        d=documented()
        d["jobs"]=[copy.deepcopy(next(j for j in FIXTURE["jobs"] if j["method"]=="budget_economics"))]
        self.assertEqual(go(d)["to_append"],[])

    def test_malformed_seen_column_aborts_before_suggesting_writes(self):
        with self.assertRaises(science.EvidenceError):go(documented(),prior_ids=["bad"])

    def test_json_key_order_preserves_identifier(self):
        d=documented()
        self.assertEqual(go(d)["to_append"],go(json.loads(json.dumps(d,sort_keys=True)))["to_append"])


if __name__=="__main__":
    unittest.main()
