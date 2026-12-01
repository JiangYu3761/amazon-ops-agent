"""Prepare append-only Google Sheets rows from recomputed, documented observations."""
import argparse
import hashlib
import json
import re
import sys
from decimal import InvalidOperation
from pathlib import Path

import ads_science as science
import sp_report

HEADERS = ["记录键", "业务键", "核查业务日", "站点 / Profile", "广告 / 目的", "粒度 / 对象",
           "业务期间", "方法 / 版本", "原始证据 / 版本", "R1 判断 / 当时凭据", "R2 状态 / 判断",
           "可复算结果或原因", "行动 ID / 下次复查", "口径与成熟度", "本次输入摘要 SHA-256"]
CASE_FIELDS = ("site", "profile", "currency", "business_timezone", "ad_product", "purpose", "grain",
               "entity", "start_date", "end_date", "interaction", "window_days", "purchase_scope", "event_unit")


def canonical(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=science.unique_keys,
                      parse_constant=science.reject_constant)


def batch_inputs(document):
    results = science.evaluate(document)["results"]
    return [(result, digest(job["data"]) if "data" in job else digest(None), (job.get("data") or {}).get("orders_evidence")
             if isinstance(job.get("data"), dict) else None, None)
            for result, job in zip(results, document["jobs"])]


def native_inputs(manifest_path, report_path):
    prepared = sp_report.load_native(manifest_path, report_path)
    report_hash = prepared["report_sha256"]
    payload = [report_hash, prepared["selection"], prepared["reference"], prepared["current"]]
    return [(prepared["evaluation"]["results"][0], digest(payload), None, report_hash)]


def reference_for(job_id, references, as_of):
    entry = references.get(job_id)
    if entry is None:
        return {}
    science.obj(entry, "R1 evidence")
    value = {k: science.label(entry, k) for k in ("decision", "snapshot", "decision_date")}
    science.require(science.day(entry, "decision_date") <= as_of, "invalid_input", "R1 reference is in the future")
    for k in ("action_id", "next_check"):
        if k in entry:
            value[k] = science.label(entry, k)
    if "next_check" in value:
        science.day(value, "next_check")
    return value


def prepare_rows(inputs, prior_ids=(), references=None, watch_plans=None):
    references = {} if references is None else science.obj(references, "R1 references")
    watch_plans = {} if watch_plans is None else science.obj(watch_plans, "prior monitoring plans")
    science.require(isinstance(prior_ids, (tuple,list)) and
                    all(isinstance(s,str) and re.fullmatch("[a-f0-9]{64}",s) for s in prior_ids),
                    "invalid_input", "previous IDs must be the record-key column as a JSON list")
    known = set(prior_ids)
    records, gaps, duplicate, plan_updates = [], [], [], {}
    for result, source_digest, orders_basis, raw_hash in inputs:
        scope = result.get("scope", {})
        job = result["job_id"]
        if scope.get("basis") != "observed" or orders_basis == "scenario":
            gaps.append({"job_id": job, "status": "excluded", "reason": result.get("reason") or "requires observed evidence"})
            continue
        if result["status"] in {"invalid_input", "not_applicable"}:
            gaps.append({"job_id": job, "status": result["status"], "reason": result.get("reason")})
            continue
        as_of = science.day(scope, "as_of_date")
        base = reference_for(job, references, as_of)
        sequence = result["method"] == "sequential_cvr_watch"
        identity_fields = [k for k in CASE_FIELDS if not (sequence and k in {"start_date","end_date"})]
        case_key = digest([job, result["method"], [scope.get(k) for k in identity_fields]])
        # A new page-view date alone must not create a revision. Changed data, provenance, R1 evidence
        # or recalculated numerical status does. The first dated entry is retained for identical runs.
        evidence_scope = {k:v for k,v in scope.items() if k != "as_of_date"}
        body = result.get("values", result.get("reason"))
        if sequence and result["status"] == "calculated":
            fields = ("watch_id","family_id","registration_ref","watch_start","registered_on","fixed_rate_floor","family_alpha",
                      "registered_watch_count","alternative_rates")
            plan = digest([result["version"], [body[k] for k in fields]])
            if case_key in watch_plans and watch_plans[case_key] != plan:
                gaps.append({"job_id":job,"status":"changed_watch_plan","reason":"frozen monitoring parameters differ from prior registration"})
                continue
            plan_updates[case_key] = plan
            body = {**body,"registered_plan_sha256":plan}
        frozen_r1 = {k:v for k,v in base.items() if k not in {"action_id","next_check"}}
        key = digest([case_key, result["version"], evidence_scope, source_digest, result["status"],
                      result.get("interpretation"), body, frozen_r1])
        if key in known:
            duplicate.append(key)
            continue
        known.add(key)
        decision = result.get("interpretation", result["status"])
        details = canonical(body) if isinstance(body, dict) else str(body or "")
        # Preserve a checksum and rerun source for families larger than one Sheets cell.
        if len(details) > 18000:
            details = f"详见原始证据并复跑。完整输出 SHA-256 = {digest(body)}。"
        attribution = [f"{k}={scope[k]}" for k in ("currency","business_timezone","interaction","window_days",
                       "purchase_scope","event_unit","complete","mature","final_refresh_date") if k in scope]
        values = [key, case_key, as_of.isoformat(), f'{scope["site"]} / {scope["profile"]}',
                  f'{scope["ad_product"]} / {scope["purpose"]}', f'{scope["grain"]} / {scope["entity"]}',
                  f'{scope["start_date"]} ~ {scope["end_date"]}', f'{result["method"]} / {result["version"]}',
                  " | ".join(x for x in (scope["source_ref"], scope["source_version"], raw_hash) if x),
                  " / ".join(base[k] for k in ("decision","decision_date","snapshot") if k in base) or "未登记",
                  f'{result["status"]} / {decision}', details,
                  " / ".join(base[k] for k in ("action_id","next_check") if k in base),
                  " | ".join(attribution), source_digest]
        records.append({"record_key": key, "case_key": case_key, "sheet_values": values})
    return {"version": science.VERSION, "headers": HEADERS, "to_append": records,"watch_plans":plan_updates,
            "already_recorded": duplicate, "excluded_or_invalid": gaps}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--batch")
    source.add_argument("--sp-manifest")
    parser.add_argument("--sp-report")
    parser.add_argument("--seen", help="JSON array with previous values from column A, excluding the header")
    parser.add_argument("--r1", help="Map from stable job ID to contemporaneous decision, date and evidence")
    parser.add_argument("--watch-plans", help="Map from existing continuous-watch case keys to their original plan hashes")
    args = parser.parse_args()
    if bool(args.sp_report) != bool(args.sp_manifest):
        parser.error("--sp-report and --sp-manifest must both be supplied")
    try:
        inputs = batch_inputs(read_json(args.batch)) if args.batch else native_inputs(args.sp_manifest, args.sp_report)
        out = prepare_rows(inputs, read_json(args.seen) if args.seen else [], read_json(args.r1) if args.r1 else {},
                           read_json(args.watch_plans) if args.watch_plans else {})
        print(json.dumps(out, ensure_ascii=False, indent=2, allow_nan=False))
    except (OSError, EOFError, InvalidOperation, ValueError, OverflowError) as exc:
        print(json.dumps({"status": getattr(exc,"state","invalid_input"), "reason": str(exc)}), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
