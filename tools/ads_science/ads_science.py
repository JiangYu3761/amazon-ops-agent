"""Auditable, read-only Amazon Ads diagnostics. CLI input/output are JSON; no network I/O."""
from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import date, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from pathlib import Path
from statistics import median, NormalDist
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from scipy.special import betaln, betaincinv, logsumexp
from scipy.stats import binomtest, fisher_exact

VERSION = "R2.0.0"
CONFIDENCE = 0.95


class EvidenceError(ValueError):
    def __init__(self, state, reason):
        super().__init__(reason)
        self.state = state


def require(condition, state, reason):
    if not condition:
        raise EvidenceError(state, reason)


def obj(value, label):
    require(isinstance(value, dict), "invalid_input", f"{label} must be a JSON object")
    return value


def field(mapping, key):
    obj(mapping, "container")
    require(key in mapping and mapping[key] is not None, "missing_input", f"missing {key}")
    return mapping[key]


def label(mapping, key):
    value = field(mapping, key)
    require(isinstance(value, str) and value.strip(), "invalid_input", f"invalid {key}")
    return value.strip()


def numeric(mapping, key, *, minimum=None, maximum=None, integer=False):
    value = field(mapping, key)
    valid_type = type(value) is int if integer else type(value) in (int, float)
    require(valid_type, "invalid_input", f"{key} must be a finite {'integer' if integer else 'number'}")
    # JSON numbers are processed as IEEE doubles in the reporting interfaces.
    require(abs(value) <= 2**53 - 1 and math.isfinite(value), "invalid_input", f"{key} outside supported range")
    require(minimum is None or value >= minimum, "invalid_input", f"{key} below minimum")
    require(maximum is None or value <= maximum, "invalid_input", f"{key} above maximum")
    return value


def members(mapping, key):
    value = field(mapping, key)
    require(isinstance(value, list), "invalid_input", f"{key} must be an array")
    require(len(value) > 0, "missing_input", f"{key} is empty")
    return value


def flag(mapping, key):
    value = field(mapping, key)
    require(type(value) is bool, "invalid_input", f"{key} must be true or false")
    return value


def verified(mapping, key):
    require(flag(mapping, key), "observe", f"unverified assumption: {key}")


def day(mapping, key):
    value = label(mapping, key)
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise EvidenceError("invalid_input", f"invalid date: {key}") from exc
    require(parsed.isoformat() == value, "invalid_input", f"{key} must use YYYY-MM-DD")
    return parsed


def count_pair(mapping):
    total = numeric(mapping, "eligible", minimum=0, integer=True)
    events = numeric(mapping, "converted", minimum=0, maximum=total, integer=True)
    return total, events


def positive_count_pair(mapping):
    total, events = count_pair(mapping)
    require(total > 0, "observe", "no eligible units in this cohort")
    return total, events


def scope_check(scope):
    for key in ("site", "profile", "currency", "entity", "grain", "purpose", "ad_product", "source_ref", "source_version"):
        label(scope, key)
    currency = label(scope,"currency")
    require(len(currency) == 3 and currency.isascii() and currency.isalpha() and currency.isupper(),
            "invalid_input","use one ISO-style three-letter currency code per scope")
    if scope.get("basis") == "observed":
        require(not str(scope["source_ref"]).lower().startswith("fixture:") and
                not str(scope["profile"]).upper().startswith("SYNTHETIC"),
                "invalid_input","fixture identities cannot be promoted to observed evidence")
    try:
        ZoneInfo(label(scope, "business_timezone"))
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise EvidenceError("invalid_input", "unrecognised business_timezone") from exc
    require(label(scope, "basis") in {"synthetic", "observed", "scenario"}, "invalid_input", "unknown evidence basis")
    start, end, as_of = (day(scope, k) for k in ("start_date", "end_date", "as_of_date"))
    require(start <= end <= as_of, "invalid_input", "period must end on or before the evaluation date")
    require(label(scope, "ad_product") in {"SP", "SB", "Display", "DSP", "portfolio"}, "invalid_input", "unknown ad product")


def delivery_gate(scope):
    verified(scope, "complete")
    require(day(scope, "end_date") < day(scope, "as_of_date"), "observe", "current business day is provisional")


def conversion_gate(scope):
    delivery_gate(scope)
    interaction = label(scope, "interaction")
    require(interaction in {"click", "view", "assigned"}, "observe", "mixed or unknown conversion attribution")
    label(scope, "purchase_scope")
    window = numeric(scope, "window_days", minimum=0, maximum=366, integer=True)
    end, today = day(scope, "end_date"), day(scope, "as_of_date")
    refreshed = day(scope, "final_refresh_date")
    require(refreshed <= today, "invalid_input", "refresh date is in the future")
    require((today-end).days > window and (refreshed-end).days > window, "observe",
            "attribution window or verified final refresh is still outstanding")
    verified(scope, "mature")


def binary_click_gate(scope):
    conversion_gate(scope)
    require(label(scope, "interaction") == "click" and label(scope, "event_unit") == "unique_converted_click",
            "observe", "requires verified distinct clicks with at most one binary conversion per click")


def reference_gate(scope, data, *, prospective=False):
    verified(data, "comparable_reference")
    end = day(data, "reference_end")
    available = day(data, "reference_available")
    require(end < day(scope,"start_date") and end <= available <= day(scope,"as_of_date"), "observe",
            "reference must be disjoint and available by the evaluation date")
    if prospective:
        require(available < day(scope,"start_date"), "observe", "predictive baseline was not available before evaluation")
    require((available-end).days > numeric(scope, "window_days", minimum=0, integer=True),
            "observe", "reference snapshot must postdate its full attribution window")
    label(data, "reference_source")


def wilson_bounds(k, n):
    z = NormalDist().inv_cdf((1 + CONFIDENCE) / 2)
    p = k / n
    denom = 1 + z*z/n
    centre = (p + z*z/(2*n)) / denom
    radius = z * math.sqrt(p*(1-p)/n + z*z/(4*n*n)) / denom
    return (0.0 if k == 0 else max(0.0, centre-radius),
            1.0 if k == n else min(1.0, centre+radius))


def exact_binomial_bounds(k, n):
    """Two-sided equal-tailed Clopper–Pearson interval, including both boundaries."""
    tail = (1 - CONFIDENCE) / 2
    lower = 0.0 if k == 0 else float(betaincinv(k, n-k+1, tail))
    upper = 1.0 if k == n else float(betaincinv(k+1, n-k, 1-tail))
    return lower, upper


def cvr_interval(scope, data):
    binary_click_gate(scope)
    verified(data, "independent_units")
    verified(data, "fixed_window")
    n, k = positive_count_pair(data)
    lower, upper = wilson_bounds(k, n)
    exact_lower, exact_upper = exact_binomial_bounds(k, n)
    return {"eligible": n, "converted": k, "rate": k/n, "lower_95": lower, "upper_95": upper,
            "interval_method": "Wilson score", "exact_binomial_lower_95": exact_lower,
            "exact_binomial_upper_95": exact_upper,
            "jeffreys_posterior_mean": (k+0.5)/(n+1)}, "estimate_only"


def zero_signal(scope, data):
    binary_click_gate(scope)
    reference_gate(scope, data, prospective=True)
    verified(data, "exchangeable_clicks")
    verified(data, "fixed_window")
    n, k = positive_count_pair(field(data, "current"))
    h, y = positive_count_pair(field(data, "reference"))
    require(k == 0, "not_applicable", "zero signal only applies to a mature cohort with zero conversions")
    spend = numeric(data, "spend", minimum=0)
    limit = numeric(data, "target_cpa", minimum=0)
    require(limit > 0, "observe", "a positive approved target CPA is required")
    # Jeffreys prior Beta(1/2, 1/2), updated from a separate historical cohort.
    a, b = y + 0.5, h - y + 0.5
    # Compute the log beta ratio as a telescoping sum for typical-sized batches.
    # This also avoids cancellation for a very large historical reference.
    if n <= 100_000:
        def log_factor(i):
            offset = b + i
            return math.log1p(-a/(a+offset)) if a <= offset else math.log(offset)-math.log(a+offset)
        log_p0 = math.fsum(log_factor(i) for i in range(n))
    else:
        log_p0 = float(betaln(a, b+n)-betaln(a, b))
    p0 = math.exp(min(0.0, log_p0))
    lower_p, upper_p = (float(betaincinv(a, b, q)) for q in (0.025, 0.975))
    def fixed_probability(p):
        return math.exp(n*math.log1p(-p)) if p < 1 else 0.0
    envelope = [fixed_probability(upper_p), fixed_probability(lower_p)]
    tail = numeric(data, "tail_screen", minimum=0, maximum=1)
    pressure_line = numeric(data, "pressure_screen", minimum=0)
    require(0 < tail < 1 and pressure_line > 0, "invalid_input", "invalid screening thresholds")
    pressure = spend/limit
    if pressure < pressure_line or p0 > tail:
        decision = "observe"
    elif envelope[1] > tail:
        decision = "baseline_sensitive"
    else:
        decision = "query_review_candidate"
    return {"reference_eligible": h, "reference_converted": y, "current_eligible": n,
            "predictive_zero_probability": p0, "log_predictive_zero_probability": log_p0,
            "reference_posterior_mean": a/(a+b), "fixed_p_sensitivity_range": envelope,
            "spend_over_target_cpa": pressure, "tail_screen": tail, "pressure_screen": pressure_line}, decision


def holm_adjust(p_values):
    order = sorted(range(len(p_values)), key=p_values.__getitem__)
    adjusted = [0.0] * len(order)
    previous = 0.0
    for rank, idx in enumerate(order):
        previous = max(previous, min(1.0, (len(order)-rank)*p_values[idx]))
        adjusted[idx] = previous
    return adjusted


def sequential_cvr_watch(scope, data):
    """A fixed mixture of lower-rate Bernoulli likelihood ratios, checked on mature calendar cohorts."""
    binary_click_gate(scope)
    for key in ("fixed_watch_and_floor", "conditional_floor_null_applicable", "nonrepeating_units",
                "all_calendar_cohorts_included", "prespecified_watch_family"):
        verified(data, key)
    watch = label(data, "watch_id")
    family = label(data, "family_id")
    prereg = label(data, "registration_ref")
    start = day(data, "watch_start")
    require(day(data,"registered_on") < start == day(scope,"start_date"), "observe",
            "watch must be registered before its original start and replayed from that start")
    floor = numeric(data,"fixed_rate_floor",minimum=0,maximum=1)
    alpha = numeric(data,"family_alpha",minimum=0,maximum=1)
    m = numeric(data,"registered_watch_count",minimum=1,integer=True)
    require(0 < floor < 1 and 0 < alpha < 1, "invalid_input", "rate floor and error budget must lie in (0,1)")
    # At every p >= floor each ratio factor has conditional expectation <= 1.
    # A fixed equal-weight mixture remains an e-process. Bonferroni allocates alpha across watches.
    alternatives = [floor*f for f in (0.25,0.5,0.75)]
    per_event = [math.log(q)-math.log(floor) for q in alternatives]
    per_none = [math.log1p(-q)-math.log1p(-floor) for q in alternatives]
    threshold_log = math.log(m)-math.log(alpha)
    next_date, last = start, day(scope,"end_date")
    total = converted = 0
    first = None
    log_e = peak = 0.0
    for row in members(data,"cohorts"):
        observed = day(row,"date")
        require(observed == next_date and observed <= last,"observe","watch has a gap, repeat or unsorted day")
        verified(row,"verified_complete")
        label(row,"source_ref")
        n,k = count_pair(row)
        total += n
        converted += k
        log_e = float(logsumexp([converted*s+(total-converted)*f for s,f in zip(per_event,per_none)]))-math.log(len(alternatives))
        peak = max(peak,log_e)
        if first is None and log_e >= threshold_log:
            first = observed.isoformat()
        next_date += timedelta(days=1)
    require(next_date == last+timedelta(days=1), "observe", "watch is missing mature days at the end")
    def representable(log_value):
        return math.exp(log_value) if log_value < math.log(sys.float_info.max) else None
    decision = "review_first_crossing" if first else ("no_eligible_clicks" if not total else "continue_watch")
    return {"watch_id":watch, "family_id":family, "registration_ref":prereg,
            "watch_start":start.isoformat(),"registered_on":day(data,"registered_on").isoformat(),"fixed_rate_floor":floor,
            "family_alpha":alpha, "registered_watch_count":m, "per_watch_alpha":alpha/m,
            "e_threshold":representable(threshold_log), "log_e_threshold":threshold_log,
            "eligible":total, "converted":converted, "latest_log_e":log_e, "latest_e":representable(log_e),
            "peak_log_e":peak, "first_crossing_reconstructed":first, "alternative_rates":alternatives}, decision


def search_family(scope, data):
    binary_click_gate(scope)
    reference_gate(scope, data)
    for key in ("complete_prespecified_family", "independent_units_and_disjoint_cohorts", "fixed_window"):
        verified(data, key)
    alpha = numeric(data, "family_alpha", minimum=0, maximum=1)
    require(0 < alpha < 1, "invalid_input", "family_alpha must lie inside (0,1)")
    rows = members(data, "targets")
    require(numeric(data, "family_size", minimum=1, integer=True) == len(rows), "invalid_input", "incomplete declared family")
    output = []
    identifiers = set()
    for row in rows:
        key = label(row, "id")
        require(key not in identifiers, "invalid_input", "duplicate target in family")
        identifiers.add(key)
        n, k = count_pair(field(row, "current"))
        h, y = count_pair(field(row, "reference"))
        testable = n > 0 and h > 0
        raw = float(fisher_exact([[k,n-k],[y,h-y]], alternative="less").pvalue) if testable else 1.0
        output.append({"id":key,"eligible_current":n,"eligible_reference":h,"raw_p":raw,"testable":testable,
                       "rate_change_pp":100*(k/n-y/h) if testable else None})
    for row, p in zip(output, holm_adjust([r["raw_p"] for r in output])):
        row.update(adjusted_p=p, screen=bool(row["testable"] and p <= alpha))
    return {"family_size":len(rows),"alpha":alpha,"targets":output,
            "flagged":sum(row["screen"] for row in output)}, "fixed_look_screen_only"


def weekday_anomaly(scope, data):
    delivery_gate(scope)
    verified(data, "comparable_reference")
    measure = label(data, "measure")
    require(measure in {"spend", "clicks", "impressions"}, "invalid_input", "unsupported delivery measure")
    end = day(scope,"end_date")
    require(day(scope,"start_date") == end,"invalid_input","daily signal requires exactly one business day")
    current = numeric(data,"value",minimum=0)
    lookback = numeric(data,"lookback_weeks",minimum=8,maximum=52,integer=True)
    floor = numeric(data,"material_change_floor",minimum=0)
    history, seen = [], set()
    for row in members(data,"history"):
        when = day(row,"date")
        require(when < end and when not in seen,"invalid_input","duplicate or future reference date")
        seen.add(when)
        if (end-when).days <= 7*lookback and when.weekday() == end.weekday() and flag(row,"comparable") and flag(row,"complete"):
            history.append(numeric(row,"value",minimum=0))
    require(len(history) >= 8,"observe","fewer than 8 complete comparable same-weekday observations")
    centre = median(history)
    mad = median(abs(x-centre) for x in history)
    score = 0.6744897501960817*(current-centre)/mad if mad else None
    signal = ("flat_reference_changed" if current != centre else "within_reference") if not mad else (
              "review_delivery" if abs(score) > 3.5 else "within_reference")
    if abs(current-centre) < floor:
        signal = "below_material_change"
    return {"measure":measure,"value":current,"lookback_weeks":lookback,"material_change_floor":floor,"reference_count":len(history),"median":centre,
            "mad":mad,"modified_z":score,"screen_abs_z":3.5}, signal


def acos_drivers(scope, data):
    conversion_gate(scope)
    require(label(scope,"interaction") == "click","observe","click-only attribution is required for this identity")
    reference_gate(scope, data)
    periods = []
    for period in ("reference","current"):
        row = obj(field(data,period),period)
        cost = numeric(row,"spend",minimum=0)
        sales = numeric(row,"attributed_sales",minimum=0)
        orders = numeric(row,"orders",minimum=0,integer=True)
        clicks = numeric(row,"clicks",minimum=0,integer=True)
        require(all(x > 0 for x in (cost,sales,orders,clicks)),"observe",
                "zero component: report raw levels; multiplicative attribution is undefined")
        periods.append({"acos":cost/sales,"cpc":cost/clicks,"orders_per_click":orders/clicks,"aov":sales/orders})
    old, new = periods
    total,changes,residual = multiplicative_change(old,new,"acos",
        {"cpc":1,"orders_per_click":-1,"aov":-1},scale=100)
    return {"reference":old,"current":new,"delta_acos_pp":total,"contributions_pp":changes,
            "closure_error_pp":residual}, "arithmetic_explanation"


def multiplicative_change(old, new, quantity, powers, *, scale):
    """Allocate an identity change in its original units using logarithmic-mean weights."""
    def log_ratio(current, previous):
        if 0.5*previous <= current <= 1.5*previous:
            return math.log1p((current-previous)/previous)
        return math.log(current)-math.log(previous)
    delta = new[quantity]-old[quantity]
    factor = delta/log_ratio(new[quantity],old[quantity]) if delta else old[quantity]
    changes = {key:sign*scale*factor*log_ratio(new[key],old[key]) for key,sign in powers.items()}
    return scale*delta, changes, math.fsum(changes.values())-scale*delta


def ntb_cost_drivers(scope, data):
    conversion_gate(scope)
    require(scope["ad_product"] in {"SB","Display","DSP"},"not_applicable","requires a native new-to-brand order report")
    require(scope["interaction"] in {"click","view"},"observe","requires one consistent reported attribution cohort")
    reference_gate(scope,data)
    verified(data,"consistent_brand_eligibility_definition")
    definition = label(data,"brand_eligibility_source")
    periods = []
    for period in ("reference","current"):
        row = obj(field(data,period),period)
        spend = numeric(row,"spend",minimum=0)
        total = numeric(row,"attributed_orders",minimum=0,integer=True)
        eligible = numeric(row,"eligible_orders",minimum=0,maximum=total,integer=True)
        ntb = numeric(row,"new_to_brand_orders",minimum=0,maximum=eligible,integer=True)
        periods.append({"ntb_cost":spend/ntb if ntb else None,
                        "cost_per_attributed_order":spend/total if total else None,
                        "eligibility_share":eligible/total if total else None,
                        "ntb_share_among_eligible":ntb/eligible if eligible else None,
                        "new_to_brand_orders":ntb,"eligible_orders":eligible,"attributed_orders":total,"spend":spend})
    old,new = periods
    levels = {"reference":old,"current":new,"brand_eligibility_source":definition,"currency":scope["currency"]}
    if not old["ntb_cost"] or not new["ntb_cost"]:
        return {**levels,"delta_cost":None,"contributions":None},"positive_decomposition_unavailable"
    delta,changes,residual = multiplicative_change(old,new,"ntb_cost",
        {"cost_per_attributed_order":1,"eligibility_share":-1,"ntb_share_among_eligible":-1},scale=1)
    return {**levels,"delta_cost":delta,"contributions":changes,"closure_error":residual},"attributed_ntb_cost_explanation"


def traffic_mix(scope, data):
    binary_click_gate(scope)
    reference_gate(scope,data)
    verified(data,"mutually_exclusive_groups")
    rows, seen = [], set()
    for row in members(data,"groups"):
        name = label(row,"id")
        require(name not in seen,"invalid_input","duplicate stratum")
        seen.add(name)
        n0,k0 = count_pair(field(row,"reference"))
        n1,k1 = count_pair(field(row,"current"))
        rows.append((name,n0,k0,n1,k1))
    n0_total,k0_total = positive_count_pair(field(data,"reference_total"))
    n1_total,k1_total = positive_count_pair(field(data,"current_total"))
    require(tuple(map(sum,zip(*(r[1:] for r in rows)))) == (n0_total,k0_total,n1_total,k1_total),
            "invalid_input","group totals do not reconcile to independent complete totals")
    result = []
    for name,n0,k0,n1,k1 in rows:
        w0,w1 = n0/n0_total,n1/n1_total
        within = mix = new_or_lost = 0.0
        if n0 and n1:
            p0,p1 = k0/n0,k1/n1
            within = (w0+w1)/2*(p1-p0)
            mix = (p0+p1)/2*(w1-w0)
        else:
            new_or_lost = k1/n1_total-k0/n0_total
        result.append({"id":name,"within_pp":100*within,"mix_pp":100*mix,"entry_exit_pp":100*new_or_lost})
    parts = {key:math.fsum(r[key] for r in result) for key in ("within_pp","mix_pp","entry_exit_pp")}
    total = 100*(k1_total/n1_total-k0_total/n0_total)
    return {"delta_cvr_pp":total,**parts,"closure_error_pp":math.fsum(parts.values())-total,
            "groups":result}, "composition_explanation"


def money(mapping, key, minimum=None):
    return Decimal(str(numeric(mapping,key,minimum=minimum)))


def budget_economics(scope, data):
    # A scenario can be computed before sales exist. Its result stays explicitly conditional.
    require(label(data,"objective") == "contribution","not_applicable","requires a contribution/profit objective")
    basis = label(data,"orders_evidence")
    require(basis in {"scenario","randomized_estimate","quasi_experimental_estimate","attributed_orders_only"},
            "invalid_input","unknown incremental-order evidence")
    require(basis != "attributed_orders_only","observe","attributed orders alone cannot supply incremental orders")
    if basis != "scenario":
        label(data,"effect_evidence_ref")
    label(data,"margin_source")
    extra = money(data,"extra_spend",0)
    require(extra > 0,"not_applicable","no positive spending change to evaluate")
    margin = money(data,"contribution_per_incremental_order")
    room = money(data,"approved_spend_room",0)
    free = numeric(data,"stock_units_after_baseline_and_reserve",minimum=0,integer=True)
    units_per_order = money(data,"units_per_incremental_order",0)
    require(units_per_order > 0,"invalid_input","units per incremental order must be positive")
    low, high = (money(data,k) for k in ("incremental_orders_low","incremental_orders_high"))
    require(low <= high,"invalid_input","reversed incremental order range")
    break_even = int((extra/margin).to_integral_value(rounding=ROUND_CEILING)) if margin > 0 else None
    # Carry decimal precision through the business comparisons; round only for presentation.
    profits = sorted([low*margin-extra,high*margin-extra])
    upper_units = int((max(Decimal(0),high)*units_per_order).to_integral_value(rounding=ROUND_CEILING))
    constraints = []
    if margin <= 0:
        constraints.append("nonpositive_unit_contribution")
    if extra > room:
        constraints.append("approved_budget_exceeded")
    if upper_units > free:
        constraints.append("stock_cannot_cover_upper_scenario")
    if constraints:
        result = "guardrail_blocked"
    elif profits[1] < 0:
        result = "below_break_even_throughout"
    elif profits[0] < 0:
        result = "range_crosses_break_even"
    else:
        result = "nonnegative_on_supplied_range"
    return {"orders_evidence":basis,"break_even_incremental_orders":break_even,
            "net_contribution_low":float(profits[0]),"net_contribution_high":float(profits[1]),
            "stock_required_upper_scenario":upper_units,"constraints":constraints,
            "currency":scope["currency"]},result


def randomized_lift(scope, data):
    conversion_gate(scope)
    require(label(scope,"interaction") == "assigned" and label(scope,"event_unit") == "assigned_unit_converted",
            "observe","requires one outcome per independently assigned unit, including unexposed units")
    for key in ("random_assignment","independent_units","intention_to_treat","common_outcome_window",
                "no_material_spillover","fixed_window","primary_outcome_prespecified"):
        verified(data,key)
    n1,k1 = positive_count_pair(field(data,"treatment"))
    n0,k0 = positive_count_pair(field(data,"control"))
    design = label(data,"allocation_design")
    if design == "bernoulli":
        target = numeric(data,"planned_treatment_share",minimum=0,maximum=1)
        alpha = numeric(data,"srm_alpha",minimum=0,maximum=1)
        require(0 < target < 1 and 0 < alpha < 1,"invalid_input","SRM parameters must lie inside (0,1)")
        srm = float(binomtest(n1,n1+n0,target).pvalue)
        require(srm >= alpha,"observe","sample ratio mismatch against prespecified Bernoulli allocation")
        allocation = {"design":design,"planned_share":target,"srm_p":srm,"srm_alpha":alpha}
    elif design == "fixed_counts":
        assigned = [numeric(data,k,minimum=1,integer=True) for k in ("assigned_treatment","assigned_control")]
        require(assigned == [n1,n0],"observe","analysis counts differ from the fixed assignment registry")
        allocation = {"design":design,"counts_match_assignment":True}
    else:
        raise EvidenceError("not_applicable","supported designs are independent Bernoulli or fixed individual randomization")
    p1,p0 = k1/n1,k0/n0
    d = p1-p0
    l1,u1 = wilson_bounds(k1,n1)
    l0,u0 = wilson_bounds(k0,n0)
    lo = max(-1.0,d-math.hypot(p1-l1,u0-p0))
    hi = min(1.0,d+math.hypot(u1-p1,p0-l0))
    min_gain = numeric(data,"minimum_useful_lift_pp",minimum=0,maximum=100)
    if 100*lo > min_gain:
        interpretation = "interval_above_practical_floor"
    elif hi < 0:
        interpretation = "interval_indicates_harm"
    elif 100*hi < min_gain:
        interpretation = "interval_below_practical_floor"
    else:
        interpretation = "practical_effect_unresolved"
    return {"allocation_check":allocation,"treatment_rate":p1,"control_rate":p0,"lift_pp":100*d,"lower_95_pp":100*lo,
            "upper_95_pp":100*hi,"minimum_useful_lift_pp":min_gain,
            "estimated_extra_converted_units_in_treatment":n1*d},interpretation


def audience_overlap(scope, data):
    delivery_gate(scope)
    require(scope["ad_product"] in {"Display","DSP","SB"},"not_applicable","requires platform reach reporting")
    for key in ("platform_deduplicated","same_population_and_period","same_identity_definition"):
        verified(data,key)
    a,b,union = (numeric(data,k,minimum=0,integer=True) for k in ("reach_a","reach_b","union_reach"))
    require(max(a,b) <= union <= a+b,"invalid_input","impossible deduplicated union")
    spend_b = numeric(data,"additional_media_cost_b",minimum=0)
    overlap,new = a+b-union,union-a
    return {"overlap":overlap,"additional_distinct_reach_vs_a":new,
            "share_of_b_already_reached":overlap/b if b else None,
            "additional_media_cost_per_1000_newly_reached":1000*spend_b/new if new else None,
            "currency":scope["currency"]},"audience_overlap_only"


def forecast_backtest(scope, data):
    # Prequential comparison of stored probability predictions on identical holdout cohorts.
    require(label(scope,"event_unit") in {"unique_converted_click","assigned_unit_converted"},
            "observe","Brier score requires binary outcomes")
    require((scope["event_unit"],label(scope,"interaction")) in {
        ("unique_converted_click","click"),("assigned_unit_converted","assigned")},
        "observe","prediction unit and interaction do not align")
    for key in ("same_units_and_outcome","all_eligible_cohorts_included","disjoint_outcome_units"):
        verified(data,key)
    base_version, challenger_version = (label(data,k) for k in ("baseline_version","candidate_version"))
    require(base_version != challenger_version,"invalid_input","model versions must differ")
    lo,hi,today = (day(scope,k) for k in ("start_date","end_date","as_of_date"))
    windows = {}
    seen = set()
    horizon = numeric(scope,"window_days",minimum=0,maximum=366,integer=True)
    baseline_sum = candidate_sum = 0.0
    units = matured = pending = empty = 0
    for row in members(data,"cohorts"):
        key = label(row,"id")
        require(key not in seen,"invalid_input","duplicate cohort")
        seen.add(key)
        cut,start,end = (day(row,k) for k in ("predictions_locked","start","end"))
        require(lo <= start <= end <= hi,"invalid_input","cohort outside its declared evaluation scope")
        require(cut < start,"observe","predictions were not locked before the holdout period")
        series = label(row,"series_id")
        windows.setdefault(series,[]).append((start,end))
        label(row,"prediction_snapshot")
        for key_date in ("baseline_training_available","candidate_training_available"):
            require(day(row,key_date) <= cut,"observe","forecast used training evidence unavailable at lock time")
        old,new = (numeric(row,k,minimum=0,maximum=1) for k in ("baseline_probability","candidate_probability"))
        available = row.get("labels_available")
        if available is None or day(row,"labels_available") > today:
            pending += 1
            continue
        require((day(row,"labels_available")-end).days > horizon,"observe","report predates complete outcome horizon")
        verified(row,"labels_final")
        n,k = count_pair(row)
        if not n:
            empty += 1
            continue
        baseline_sum += k*(1-old)**2+(n-k)*old**2
        candidate_sum += k*(1-new)**2+(n-k)*new**2
        units += n
        matured += 1
    for intervals in windows.values():
        intervals.sort()
        require(all(prev[1] < nxt[0] for prev,nxt in zip(intervals,intervals[1:])),
                "invalid_input","overlapping outcome cohorts inside the same series")
    summary = {"baseline_version":base_version,"candidate_version":challenger_version,
               "n_units":units,"mature_cohorts":matured,"pending_cohorts":pending,"empty_cohorts":empty}
    if not units:
        return {**summary,"baseline_brier":None,"candidate_brier":None,"candidate_minus_baseline":None},"no_mature_holdout"
    diff = (candidate_sum-baseline_sum)/units
    return {**summary,"baseline_brier":baseline_sum/units,"candidate_brier":candidate_sum/units,
            "candidate_minus_baseline":diff},"holdout_score_only"



def portfolio_allocation(scope, data):
    """Multiple-choice binary allocation over explicitly priced, mutually compatible offers."""
    import numpy as np
    from scipy.optimize import Bounds, LinearConstraint, milp
    from scipy.sparse import coo_matrix

    require(scope["ad_product"] == "portfolio", "not_applicable", "requires a common portfolio scope")
    basis = label(data, "orders_evidence")
    require(basis in {"scenario", "randomized_estimate", "quasi_experimental_estimate"}, "observe",
            "allocation needs incremental order scenarios or credible effect estimates")
    for key in ("common_horizon_and_baseline", "compatible_effects_after_exclusions"):
        verified(data, key)
    digits = numeric(data, "currency_decimals", minimum=0, maximum=3, integer=True)
    scale = 10**digits

    def cash_units(row, key):
        amount = money(row, key, 0)*scale
        require(amount == amount.to_integral_value(), "invalid_input", f"{key} exceeds currency precision")
        return int(amount)

    budget = cash_units(data, "approved_spend_room")
    products = {}
    for row in members(data, "products"):
        sku = label(row, "sku")
        require(sku not in products, "invalid_input", "duplicate SKU")
        label(row, "margin_and_stock_source")
        margin = money(row, "contribution_per_incremental_order")
        free = numeric(row, "stock_units_after_baseline_and_reserve", minimum=0, integer=True)
        product_units = money(row, "units_per_incremental_order", 0)
        require(product_units > 0, "invalid_input", "units per incremental order must be positive")
        products[sku] = (margin, free, product_units)

    options, ids = [], set()
    for row in members(data, "offers"):
        key = label(row, "id")
        require(key not in ids, "invalid_input", "duplicate offer")
        ids.add(key)
        sku, campaign = label(row, "sku"), label(row, "campaign")
        require(sku in products, "invalid_input", "unknown SKU in offer")
        label(row, "effect_source")
        conflicts = field(row, "exclusion_groups")
        require(isinstance(conflicts,list) and all(isinstance(s,str) and s.strip()==s and s for s in conflicts)
                and len(conflicts)==len(set(conflicts)), "invalid_input", "invalid exclusion group list")
        cost = cash_units(row, "extra_spend")
        require(cost > 0, "invalid_input", "zero increment is already available by choosing no offer")
        low, high = money(row, "incremental_orders_low"), money(row, "incremental_orders_high")
        require(low <= high, "invalid_input", "reversed incremental order range")
        margin, _, per_order = products[sku]
        conservative = min(low*margin,high*margin)*scale-cost
        gain = int(conservative.to_integral_value(rounding=ROUND_FLOOR))
        units = int((max(Decimal(0),high)*per_order).to_integral_value(rounding=ROUND_CEILING))
        options.append({"id":key,"sku":sku,"campaign":campaign,"groups":conflicts,"cost":cost,"gain":gain,
                        "stock":units,"eligible":margin>0 and gain>0})
    options.sort(key=lambda r:r["id"])
    # Integer input recheck after the floating-point MILP. Very large scales require a different solver.
    require(max(budget, sum(abs(r["gain"])+r["cost"]+r["stock"] for r in options)) <= 10**12,
            "not_applicable", "rescale large portfolio before solving")
    n = len(options)
    limits = {("cash",""):budget}
    for sku, (_,free,_) in products.items():
        limits[("sku",sku)] = free
    columns = []
    for row in options:
        weights = {("cash",""):row["cost"], ("sku",row["sku"]):row["stock"],
                   ("campaign",row["campaign"]):1}
        limits[("campaign",row["campaign"])] = 1
        for group in row["groups"]:
            limits[("exclusion",group)] = 1
            weights[("exclusion",group)] = 1
        columns.append(weights)
    keys = sorted(limits)
    index = {key:i for i,key in enumerate(keys)}
    coordinates = [(index[key],j,val) for j,c in enumerate(columns) for key,val in c.items()]
    ri,ci,vals = zip(*coordinates)
    matrix = coo_matrix((vals,(ri,ci)),shape=(len(keys),n)).tocsc()
    upper = np.array([limits[k] for k in keys], dtype=float)
    constraint = LinearConstraint(matrix, np.full(len(keys),-np.inf), upper)
    bounds = Bounds(np.zeros(n), np.array([int(r["eligible"]) for r in options]))
    gains = np.array([r["gain"] for r in options],dtype=float)
    costs = np.array([r["cost"] for r in options],dtype=float)

    def solve(objective, constraints):
        result = milp(c=objective, integrality=np.ones(n), bounds=bounds, constraints=constraints,
                      options={"time_limit":15.0,"mip_rel_gap":0.0})
        require(result.success and result.x is not None, "observe", "optimizer did not certify an optimum within its time limit")
        flags = [int(round(x)) for x in result.x]
        require(all(k in (0,1) and abs(x-k) < 1e-6 for k,x in zip(flags,result.x)),
                "observe", "integrality check failed")
        chosen = [i for i,k in enumerate(flags) if k]
        require(all(options[i]["eligible"] for i in chosen)
                and all(sum(columns[i].get(key,0) for i in chosen) <= cap for key,cap in limits.items()),
                "observe", "exact resource feasibility check failed")
        return chosen

    first = solve(-gains, constraint)
    optimum = sum(options[i]["gain"] for i in first)
    # Among equal conservative contributions, minimize additional spend.
    chosen = solve(costs, (constraint,LinearConstraint(gains[None,:],float(optimum),float(optimum))))
    require(sum(options[i]["gain"] for i in chosen)==optimum,"observe","objective verification failed")
    selected = [options[i] for i in chosen]
    spent = sum(r["cost"] for r in selected)
    return {"orders_evidence":basis, "currency":scope["currency"], "chosen_offers":[r["id"] for r in selected],
            "additional_spend":spent/scale,"unallocated_room":(budget-spent)/scale,
            "conservative_scenario_net_contribution":optimum/scale,
            "free_units_after_selection":{sku:free-sum(r["stock"] for r in selected if r["sku"]==sku)
                                          for sku,(_,free,_) in products.items()},
            "options_considered":n}, "conditional_allocation_only"


METHODS = {
    "cvr_interval":cvr_interval, "zero_signal":zero_signal, "search_family":search_family,
    "weekday_anomaly":weekday_anomaly, "acos_drivers":acos_drivers, "traffic_mix":traffic_mix,
    "budget_economics":budget_economics, "randomized_lift":randomized_lift,
    "audience_overlap":audience_overlap, "forecast_backtest":forecast_backtest,
    "portfolio_allocation":portfolio_allocation, "ntb_cost_drivers":ntb_cost_drivers,
    "sequential_cvr_watch":sequential_cvr_watch,
}


def evaluate_job(job, defaults):
    result = {"version":VERSION,"mode":"shadow","job_id":None,"method":None}
    try:
        obj(job,"job")
        result["job_id"] = label(job,"id")
        method = label(job,"method")
        result["method"] = method
        require(method in METHODS,"invalid_input","unknown method")
        scope = {**defaults,**obj(job.get("scope",{}),"scope")}
        scope_check(scope)
        result["scope"] = scope
        values, interpretation = METHODS[method](scope,obj(field(job,"data"),"data"))
        json.dumps(values,allow_nan=False)
        result.update(status="calculated",interpretation=interpretation,values=values)
    except EvidenceError as exc:
        result.update(status=exc.state,reason=str(exc))
    except (ArithmeticError, ValueError):
        result.update(status="invalid_input",reason="calculation outside supported numerical domain; check units and scale")
    return result


def evaluate(document):
    obj(document,"input")
    require(label(document,"version") == VERSION,"invalid_input","input version mismatch")
    defaults = obj(document.get("scope",{}),"shared scope")
    jobs = members(document,"jobs")
    keys = [label(obj(job,"job"),"id") for job in jobs]
    require(len(keys)==len(set(keys)),"invalid_input","duplicate job ids in batch")
    return {"version":VERSION,"mode":"shadow","results":[evaluate_job(j,defaults) for j in jobs]}


def reject_constant(value):
    raise ValueError(f"invalid JSON number: {value}")
def unique_keys(pairs):
    result = {}
    for key,value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", help="JSON input file, or - for stdin")
    args = parser.parse_args()
    try:
        raw = sys.stdin.read() if args.input=="-" else Path(args.input).read_text(encoding="utf-8")
        document = json.loads(raw,parse_constant=reject_constant,object_pairs_hook=unique_keys)
        print(json.dumps(evaluate(document),ensure_ascii=False,indent=2,allow_nan=False))
    except (OSError, ValueError, OverflowError) as exc:
        print(json.dumps({"version":VERSION,"status":"invalid_batch","reason":str(exc)},ensure_ascii=False),file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
