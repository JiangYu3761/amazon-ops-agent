"""Check the R2 SP data path against the pinned amazon-ops-agent source without a network client."""
import argparse
import copy
import hashlib
import importlib.util
import json
import sys
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import httpx
import ads_science as science
import sp_report

HERE = Path(__file__).resolve().parent
COMMIT = "c9f8e6022cabb9406f411e9b7c9ff45123aa3fb1"
CONNECTOR_BLOB = "d5ab3af9535ab4464b61bb6b39fb34a0db77e8b8"


def verify(repo):
    path = Path(repo)/"backend"/"app"/"amazon_connectors.py"
    contents = path.read_bytes()
    blob_sha = hashlib.sha1(b"blob "+str(len(contents)).encode()+bytes([0])+contents).hexdigest()
    if blob_sha != CONNECTOR_BLOB:
        raise ValueError("upstream connector changed; review its source contract before certifying this release")
    spec = importlib.util.spec_from_file_location("_pinned_homa_connector", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    manifest = json.loads((HERE/"example_sp_manifest.json").read_text())
    raw_bytes = (HERE/"example_sp_report.json").read_bytes()
    raw = json.loads(raw_bytes)
    digest = hashlib.sha256(raw_bytes).hexdigest()
    cfg = {"provider":"ads_sp","region":"NA","account_key":"QA","marketplace_id":"fixture-market",
           "currency":"USD","time_zone":"America/Los_Angeles","ads_profile_id":"SYNTHETIC-PROFILE"}
    selected = manifest["selection"]
    mapping = [{"sku":selected["advertisedSku"], "asin":selected["advertisedAsin"],"product_id":"fixture-product"}]
    def offline(_request):
        raise AssertionError("unexpected network request in a pure normalization check")
    with httpx.Client(transport=httpx.MockTransport(offline)) as client:
        collector = module._Collector(cfg,mapping,manifest["report_start"],manifest["report_end"],{},client,
                                      datetime(2026,11,30,18,tzinfo=timezone.utc))
        native = collector._ads_rows(raw)
        adapter = sp_report.prepare(manifest,raw,digest)
        fields = {"impressions":"impressions","clicks":"clicks","cost":"spend",
                  "purchases7d":"attributed_orders","sales7d":"attributed_sales"}
        checked = 0
        for period in ("reference","current"):
            before, after = manifest[period]["start"],manifest[period]["end"]
            rows = [r["payload"] for r in native if before <= r["day"] <= after
                    and r["payload"]["campaign_id"]==selected["campaignId"]]
            for raw_name, normal_name in fields.items():
                subtotal=sum(Decimal(str(r[normal_name])) for r in rows)
                if subtotal!=Decimal(str(adapter[period]["totals"][raw_name])):
                    raise AssertionError((period,raw_name,subtotal,adapter[period]["totals"]))
                checked+=1
        missing=copy.deepcopy(raw)
        missing[0].pop("sales7d")
        unknown=collector._ads_rows(missing)[0]["payload"]
        new_digest=hashlib.sha256(json.dumps(missing).encode()).hexdigest()
        other=sp_report.prepare(dict(manifest,sha256=new_digest),missing,new_digest)
        assert unknown["attributed_sales"] is None and unknown["_incomplete"]
        assert other["reference"]["totals"]["sales7d"] is None
        assert other["evaluation"]["results"][0]["status"]=="missing_input"
        twice=raw+[raw[0]]
        try:
            collector._ads_rows(twice)
        except module.ConnectorError as exc:
            assert exc.code=="duplicate_report_row"
        else:
            raise AssertionError("upstream accepted duplicate")
        new_digest=hashlib.sha256(json.dumps(twice).encode()).hexdigest()
        try:
            sp_report.prepare(dict(manifest,sha256=new_digest),twice,new_digest)
        except science.EvidenceError as exc:
            assert exc.state=="invalid_input"
        else:
            raise AssertionError("R2 accepted duplicate")
        assert all(r["payload"]["attribution_days"]==7 and r["payload"]["mature"] for r in native)
        assert adapter["evaluation"]["results"][0]["scope"]["event_unit"]=="orders_per_click"
    return {"project_commit":COMMIT,"connector_git_blob":CONNECTOR_BLOB,"basis":"synthetic",
            "source_rows":len(raw),"selected_native_rows":len(native),"agreed_period_measure_totals":checked,
            "missing_sales_preserved":True,"duplicate_snapshot_identity_blocked":True,"live_network_requests":0}


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo",help="Path to an amazon-ops-agent checkout containing backend/app/amazon_connectors.py")
    print(json.dumps(verify(parser.parse_args().repo),indent=2))
