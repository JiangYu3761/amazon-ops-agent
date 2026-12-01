"""End-to-end tests for the native SP reporting entry point, independent of Amazon access."""
import copy
import gzip
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from decimal import Decimal

import ads_science as science
import sp_report

ROOT=Path(__file__).resolve().parent
RAW=(ROOT/"example_sp_report.json").read_bytes()
ROWS=json.loads(RAW)
MANIFEST=json.loads((ROOT/"example_sp_manifest.json").read_text())
SHA=hashlib.sha256(RAW).hexdigest()


def prepare(manifest=None,rows=None):
    rows=copy.deepcopy(ROWS if rows is None else rows)
    manifest=copy.deepcopy(MANIFEST if manifest is None else manifest)
    content=(json.dumps(rows,ensure_ascii=False,indent=2)+'\n').encode()
    digest=hashlib.sha256(content).hexdigest()
    manifest["sha256"]=digest
    return sp_report.prepare(manifest,rows,digest)


class NativeAdapter(unittest.TestCase):
    def test_report_limits_checked_before_acceptance(self):
        with tempfile.TemporaryDirectory() as directory:
            raw_path, manifest_path = Path(directory)/"report.gz", Path(directory)/"manifest.json"
            raw_path.write_bytes(gzip.compress(RAW, mtime=0))
            manifest_path.write_text(json.dumps(dict(MANIFEST, sha256=hashlib.sha256(raw_path.read_bytes()).hexdigest())))
            with patch.object(sp_report,"MAX_COMPRESSED",5), self.assertRaisesRegex(science.EvidenceError,"stored byte"):
                sp_report.load_native(manifest_path,raw_path)
            with patch.object(sp_report,"MAX_UNCOMPRESSED",5), self.assertRaisesRegex(science.EvidenceError,"decoded byte"):
                sp_report.load_native(manifest_path,raw_path)
            with patch.object(sp_report,"MAX_ROWS",1), self.assertRaisesRegex(science.EvidenceError,"bounded"):
                sp_report.load_native(manifest_path,raw_path)

    def test_native_gzip_matches_json_and_authenticates_original_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            raw_path, manifest_path = Path(directory)/"payload.bin", Path(directory)/"manifest.json"
            raw_path.write_bytes(gzip.compress(RAW, mtime=0))
            digest = hashlib.sha256(raw_path.read_bytes()).hexdigest()
            manifest_path.write_text(json.dumps(dict(MANIFEST, sha256=digest)))
            data = sp_report.load_native(manifest_path, raw_path)
            plain = sp_report.load_native(ROOT/"example_sp_manifest.json", ROOT/"example_sp_report.json")
            self.assertEqual(data["report_sha256"], digest)
            self.assertEqual(plain["current"], data["current"])
            self.assertEqual(plain["evaluation"]["results"][0]["values"], data["evaluation"]["results"][0]["values"])
            self.assertNotEqual(digest, SHA)
            raw_path.write_bytes(RAW)
            with self.assertRaisesRegex(science.EvidenceError,"SHA-256"):
                sp_report.load_native(manifest_path, raw_path)

    def test_normal_entry_point(self):
        r=subprocess.run([sys.executable,str(ROOT/"sp_report.py"),str(ROOT/"example_sp_manifest.json"),str(ROOT/"example_sp_report.json")],
                         text=True,capture_output=True,check=True)
        out=json.loads(r.stdout)
        self.assertEqual(out["report_sha256"],SHA)
        self.assertEqual(out["reference"]["totals"]["purchases7d"],70)
        self.assertEqual(out["current"]["totals"]["purchases7d"],35)
        result=out["evaluation"]["results"][0]
        self.assertEqual(result["scope"]["event_unit"],"orders_per_click")
        self.assertEqual(result["values"]["delta_acos_pp"],20)
        self.assertEqual(result["interpretation"],"arithmetic_explanation")

    def test_cross_sku_spend_excluded(self):
        self.assertEqual(prepare()["current"]["totals"]["cost"],560)
        self.assertEqual(prepare()["current"]["source_row_count"],7)

    def test_digest_mismatch(self):
        with self.assertRaisesRegex(science.EvidenceError,"SHA-256"):
            sp_report.prepare(MANIFEST,ROWS,"wrong")

    def test_duplicate_source_identity_blocks_even_when_measures_match(self):
        with self.assertRaisesRegex(science.EvidenceError,"duplicate daily identity at source row 16"):
            prepare(rows=ROWS+[ROWS[0]])

    def test_duplicate_identity_conflict_fails(self):
        with self.assertRaisesRegex(science.EvidenceError,"conflicting"):
            prepare(rows=ROWS+[dict(ROWS[0],cost=1)])

    def test_no_row_does_not_create_a_zero(self):
        r=prepare(rows=ROWS[1:])
        self.assertFalse(r["reference"]["covered"])
        self.assertEqual(r["reference"]["missing_row_days"],["2026-11-02"])
        self.assertIsNone(r["reference"]["totals"]["cost"])
        self.assertEqual(r["reference"]["reported_subtotals"]["cost"]["sum_from_present_rows"],480)
        self.assertEqual(r["evaluation"]["results"][0]["status"],"observe")

    def test_explicit_zero_day(self):
        mf=dict(MANIFEST,certified_zero_dates_for_selection=["2026-11-02"],zero_attestation_ref="fixture:coverage-register")
        r=prepare(mf,ROWS[1:])
        self.assertTrue(r["reference"]["covered"])
        self.assertEqual(r["reference"]["totals"]["cost"],480)
        with self.assertRaisesRegex(science.EvidenceError,"conflicts with certified zero"):
            prepare(mf)

    def test_zero_declaration_optional_and_scoped(self):
        mf=copy.deepcopy(MANIFEST)
        del mf["certified_zero_dates_for_selection"]
        self.assertTrue(prepare(mf)["reference"]["covered"])
        mf["certified_zero_dates_for_selection"]=["2026-11-02"]
        with self.assertRaisesRegex(science.EvidenceError,"zero_attestation_ref"):
            prepare(mf,ROWS[1:])

    def test_pending_attribution_retains_delivery(self):
        r=prepare(dict(MANIFEST,maturity_confirmed=False))
        self.assertEqual(r["current"]["totals"]["cost"],560)
        self.assertEqual(r["evaluation"]["results"][0]["status"],"observe")
        self.assertEqual(prepare(dict(MANIFEST,report_final_refresh_date="2026-11-18"))["evaluation"]["results"][0]["status"],"observe")

    def test_full_day_coverage_required(self):
        mf=dict(MANIFEST,complete_dates=MANIFEST["complete_dates"][:-1])
        r=prepare(mf)
        self.assertEqual(r["current"]["unverified_days"],["2026-11-15"])
        self.assertIsNone(r["current"]["totals"]["clicks"])

    def test_missing_attribution_not_zero(self):
        rows=copy.deepcopy(ROWS)
        rows[0]["sales7d"]=None
        r=prepare(rows=rows)
        self.assertIsNone(r["reference"]["totals"]["sales7d"])
        self.assertEqual(r["reference"]["totals"]["cost"],560)
        self.assertEqual(r["evaluation"]["results"][0]["status"],"missing_input")

    def test_unknown_bindings_block(self):
        for key in ("profile_binding_verified","currency_and_timezone_verified","source_covers_selection"):
            with self.assertRaises(science.EvidenceError):
                prepare(dict(MANIFEST,**{key:False}))
        with self.assertRaises(science.EvidenceError):
            prepare(dict(MANIFEST,report_type="spCampaigns"))

    def test_explicit_raw_identity_conflicts(self):
        for extra in ({"currencyCode":"EUR"},{"profileId":"other"}):
            with self.assertRaisesRegex(science.EvidenceError,"conflicts with manifest"):
                prepare(rows=[dict(ROWS[0],**extra),*ROWS[1:]])

    def test_numbers_without_locale_guess(self):
        self.assertEqual(sp_report.measure({"cost":Decimal("1e-7")},"cost"),Decimal("0.0000001"))
        for value in ("1,200","-1","NaN",True):
            with self.assertRaises(science.EvidenceError):
                sp_report.measure({"cost":value},"cost")
        with self.assertRaisesRegex(science.EvidenceError,"fractional"):
            sp_report.measure({"clicks":"1.5"},"clicks")

    def test_overlapping_and_mismatched_windows(self):
        for window in ({"start":"2026-11-08","end":"2026-11-14"},{"start":"2026-11-10","end":"2026-11-15"}):
            with self.assertRaises(science.EvidenceError):
                prepare(dict(MANIFEST,current=window))

    def test_target_source_quality(self):
        with self.assertRaisesRegex(science.EvidenceError,"exceeding impressions"):
            prepare(rows=[dict(ROWS[0],clicks=2000),*ROWS[1:]])
        # Native attributed orders can exceed the distinct-click universe.
        # This is an orders-per-click identity, not a binomial trial count.
        r=prepare(rows=[dict(ROWS[0],purchases7d=150),*ROWS[1:]])
        self.assertEqual(r["evaluation"]["results"][0]["status"],"calculated")


if __name__=="__main__":
    unittest.main()
