"""Read one immutable SP advertised-product DAILY JSON snapshot; do not contact Amazon."""
import argparse
import gzip
import hashlib
import io
import json
import re
import sys
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

import ads_science as science

MEASURES = ("impressions", "clicks", "cost", "purchases7d", "sales7d")
COUNTS = {"impressions", "clicks", "purchases7d"}
IDENTITY = ("campaignId", "adGroupId", "adId", "advertisedAsin", "advertisedSku")
SELECT = ("campaignId", "advertisedAsin", "advertisedSku")
MAX_COMPRESSED = 32 * 1024 * 1024
MAX_UNCOMPRESSED = 128 * 1024 * 1024
MAX_ROWS = 50000
NUMERIC_TEXT = re.compile(r"(?:0|[1-9][0-9]*)(?:[.][0-9]+)?(?:[eE][+-]?[0-9]+)?\Z")


def identifier(row, key):
    value = science.field(row, key)
    if type(value) is int:
        science.require(value >= 0, "invalid_input", f"invalid ID: {key}")
        return str(value)
    return science.label(row, key)


def measure(row, key):
    value = row.get(key)
    if value is None and key in {"purchases7d", "sales7d"}:
        return None
    science.require(type(value) in (str, int, float, Decimal) and NUMERIC_TEXT.fullmatch(str(value)) is not None,
                    "invalid_input", f"invalid native SP number: {key}")
    amount = Decimal(str(value))
    science.require(amount.is_finite() and 0 <= amount <= 2**53 - 1, "invalid_input", f"out of range: {key}")
    if key in COUNTS:
        science.require(amount == amount.to_integral_value(), "invalid_input", f"fractional count: {key}")
        return int(amount)
    return amount


def dates_between(start, end):
    science.require(0 <= (end-start).days <= 366, "invalid_input", "unsupported or reversed date range")
    return [start+timedelta(days=i) for i in range((end-start).days+1)]


def date_set(manifest, name):
    entries = science.field(manifest, name)
    science.require(isinstance(entries, list), "invalid_input", f"{name} must be a list")
    days = {science.day({"d": v}, "d") for v in entries}
    science.require(len(days) == len(entries), "invalid_input", f"duplicate date in {name}")
    return days


def as_number(value):
    if value is None:
        return None
    return int(value) if isinstance(value, int) else float(value)


def summarize(days, records, coverage, certified_zero):
    absent = [d.isoformat() for d in days if d not in records and d not in certified_zero]
    unverified = [d.isoformat() for d in days if d not in coverage]
    values = [v for d in days for v in records.get(d, [])]
    sums = {}
    reported = {}
    for name in MEASURES:
        numbers = [row[name] for row in values]
        present = [x for x in numbers if x is not None]
        reported[name] = {"present_rows":len(present),"sum_from_present_rows":as_number(sum(present)) if present else None}
        sums[name] = None if absent or unverified or len(present) != len(numbers) else as_number(sum(present))
    return {"start": days[0].isoformat(), "end": days[-1].isoformat(), "covered": not(absent or unverified),
            "missing_row_days": absent, "unverified_days": unverified, "source_row_count": len(values),
            "source_rows": [v["row_number"] for v in values], "totals": sums, "reported_subtotals":reported}


def prepare(manifest, rows, digest):
    science.obj(manifest, "manifest")
    science.require(science.label(manifest, "version") == science.VERSION, "invalid_input", "manifest version mismatch")
    for key, expected in (("report_type", "spAdvertisedProduct"), ("time_unit", "DAILY"), ("ad_product", "SP")):
        science.require(science.label(manifest, key) == expected, "not_applicable", f"requires {key} = {expected}")
    for key in ("profile_binding_verified", "currency_and_timezone_verified", "source_covers_selection"):
        science.verified(manifest, key)
    science.require(science.label(manifest, "sha256") == digest, "invalid_input", "report SHA-256 mismatch")
    selection = {k: identifier(science.field(manifest, "selection"), k) for k in SELECT}
    common = dict(science.obj(science.field(manifest, "scope"), "scope"))
    # The normal SP export reports attributed orders. It does not report unique converting clicks.
    common.update(ad_product="SP", entity=" / ".join(selection[k] for k in SELECT),
                  grain="campaign_and_advertised_product", window_days=7,
                  interaction="click", event_unit="orders_per_click")
    current = science.obj(science.field(manifest, "current"), "current")
    reference = science.obj(science.field(manifest, "reference"), "reference")
    reference_days = dates_between(science.day(reference, "start"), science.day(reference, "end"))
    current_days = dates_between(science.day(current, "start"), science.day(current, "end"))
    science.require(reference_days[-1] < current_days[0] and len(reference_days) == len(current_days),
                    "invalid_input", "comparison requires disjoint equally long periods")
    common.update(start_date=current_days[0].isoformat(), end_date=current_days[-1].isoformat())
    science.scope_check(common)
    as_of = science.day(common, "as_of_date")
    generated = science.day(manifest, "report_final_refresh_date")
    science.require(generated <= as_of, "invalid_input", "future source snapshot")
    start, end = (science.day(manifest, k) for k in ("report_start", "report_end"))
    science.require(start <= reference_days[0] and current_days[-1] <= end <= generated,
                    "invalid_input", "report envelope does not cover both periods")
    covered = date_set(manifest, "complete_dates")
    zero = date_set(manifest, "certified_zero_dates_for_selection") if "certified_zero_dates_for_selection" in manifest else set()
    science.require(all(start <= d <= end for d in covered) and zero <= covered,
                    "invalid_input", "invalid coverage or certified-zero dates")
    if zero:
        science.label(manifest, "zero_attestation_ref")
    science.require(isinstance(rows, list) and len(rows) <= MAX_ROWS, "invalid_input", "expected a bounded native JSON array")
    records = defaultdict(list)
    seen = {}
    for row_number, row in enumerate(rows, 1):
        science.obj(row, "report row")
        if any(identifier(row, k) != selection[k] for k in SELECT):
            continue
        for optional_key, expected in (("profileId", common["profile"]), ("currencyCode", common["currency"])):
            if optional_key in row:
                science.require(identifier(row, optional_key) == expected, "invalid_input", f"raw {optional_key} conflicts with manifest")
        d = science.day(row, "date")
        science.require(start <= d <= end, "invalid_input", "selected row date outside source envelope")
        key = (d, *(identifier(row, k) for k in IDENTITY))
        values = {k: measure(row, k) for k in MEASURES}
        science.require(values["clicks"] <= values["impressions"], "observe", "reconcile a source row with clicks exceeding impressions")
        if key in seen:
            science.require(seen[key] == values, "invalid_input", "conflicting rows for the same daily identity")
            raise science.EvidenceError("invalid_input", f"duplicate daily identity at source row {row_number}; reconcile the native report before use")
        if d in zero:
            science.require(all(v == 0 for v in values.values()), "invalid_input", "row conflicts with certified zero")
        seen[key] = values
        records[d].append(dict(values, row_number=row_number))
    before = summarize(reference_days, records, covered, zero)
    after = summarize(current_days, records, covered, zero)
    def metrics(period):
        values = period["totals"]
        return {"clicks": values["clicks"], "spend": values["cost"], "orders": values["purchases7d"],
                "attributed_sales": values["sales7d"]}
    common.update(complete=before["covered"] and after["covered"],
                  mature=science.flag(manifest, "maturity_confirmed"), final_refresh_date=generated.isoformat())
    job = {"id": "sp-acos-drivers", "method": "acos_drivers",
           "data": {"current": metrics(after), "reference": metrics(before),
                    "reference_end": before["end"], "reference_available": generated.isoformat(),
                    "reference_source": f'{common["source_ref"]} SHA256 {digest}',
                    "comparable_reference": science.flag(manifest, "comparable_reference")}}
    batch = {"version": science.VERSION, "scope": common, "jobs": [job]}
    return {"version": science.VERSION, "basis": common["basis"], "report_sha256": digest, "selection": selection,
            "reference": before, "current": after,
            "weekday_alignment": reference_days[0].weekday() == current_days[0].weekday(),
            "coverage_note": "Single native SP product snapshot. Search terms, placements, unique converters, reach and causal lift need independent compatible reports.",
            "evaluation": science.evaluate(batch)}


def load_native(manifest_path, report_path):
    """Authenticate stored bytes before decoding Amazon's JSON or GZIP_JSON payload."""
    with Path(report_path).open("rb") as handle:
        prefix = handle.read(2)
        compressed = prefix == bytes.fromhex("1f8b")
        limit = MAX_COMPRESSED if compressed else MAX_UNCOMPRESSED
        handle.seek(0)
        content = handle.read(limit + 1)
    science.require(len(content) <= limit, "invalid_input", "native report exceeds stored byte limit")
    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"),
                          parse_constant=science.reject_constant, object_pairs_hook=science.unique_keys)
    digest = hashlib.sha256(content).hexdigest()
    science.require(science.label(manifest, "sha256") == digest, "invalid_input", "report SHA-256 mismatch")
    if compressed:
        with gzip.GzipFile(fileobj=io.BytesIO(content)) as archive:
            payload = archive.read(MAX_UNCOMPRESSED + 1)
        science.require(len(payload) <= MAX_UNCOMPRESSED, "invalid_input", "native report exceeds decoded byte limit")
    else:
        payload = content
    rows = json.loads(payload, parse_float=Decimal, parse_constant=science.reject_constant,
                      object_pairs_hook=science.unique_keys)
    return prepare(manifest, rows, digest)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest")
    parser.add_argument("report")
    args = parser.parse_args()
    try:
        result = load_native(args.manifest, args.report)
        print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    except (OSError, EOFError, ValueError, InvalidOperation, OverflowError) as exc:
        print(json.dumps({"version": science.VERSION, "status": getattr(exc, "state", "invalid_input"), "reason": str(exc)}), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
