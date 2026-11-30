"""Reproducible synthetic challenges and independent numerical oracles. Writes JSON to stdout."""
from __future__ import annotations
import itertools
import json
import math
import platform
from datetime import date,timedelta
from pathlib import Path

import numpy as np
import scipy
from scipy.stats import binom, fisher_exact, hypergeom

import ads_science as alg

DATA = json.loads((Path(__file__).resolve().parent/"example_input.json").read_text())
BASE = DATA["scope"]
JOBS = {j["method"]:j for j in DATA["jobs"]}
SEED = 20261201


def call(method, data=None, scope=None):
    example=JOBS[method]
    job={**example,"data":{**example["data"],**(data or {})},"scope":{**example["scope"],**(scope or {})}}
    result=alg.evaluate_job(job,BASE)
    if result["status"] != "calculated":
        raise AssertionError(result)
    return result


def wilson_coverage():
    rows=[]
    for n,p in itertools.product((10,25,50,100,250),(.01,.02,.05,.08,.1,.2,.5)):
        counts=np.arange(n+1)
        covers=np.array([lo <= p <= hi for lo,hi in (alg.wilson_bounds(int(k),n) for k in counts)])
        coverage=float(np.dot(binom.pmf(counts,n,p),covers))
        conservative=np.array([lo <= p <= hi for lo,hi in (alg.exact_binomial_bounds(int(k),n) for k in counts)])
        exact_coverage=float(np.dot(binom.pmf(counts,n,p),conservative))
        assert exact_coverage >= .95-1e-12
        rows.append({"n":n,"p":p,"coverage":coverage,"exact_binomial_coverage":exact_coverage})
    return {"grid_cells":len(rows),"minimum":min(rows,key=lambda x:x["coverage"]),"maximum":max(rows,key=lambda x:x["coverage"]),
            "minimum_exact_binomial_coverage":min(r["exact_binomial_coverage"] for r in rows),
            "cases":rows,"interpretation":"Exact summation over binomial distributions. Discrete Wilson coverage varies around 95%; both Wilson and the conservative Clopper-Pearson interval are reported for fixed independent binary samples."}


def zero_screen(rng):
    rows=[]
    trials=50000
    n=30
    for h in (25,200):
        decision=np.array([call("zero_signal",{"reference":{"eligible":h,"converted":k}})["interpretation"]=="query_review_candidate"
                           for k in range(h+1)])
        for regime,ratio in (("unchanged",1.0),("true_rate_quartered",.25)):
            p=rng.beta(2,18,trials)
            good_history=rng.binomial(h,p)
            orders=rng.binomial(n,p*ratio)
            r1=(orders==0)&((1-good_history/h)**n <= .1)
            r2=(orders==0)&decision[good_history]
            rows.append({"history_clicks":h,"true_state":regime,"trials":trials,
                         "zero_order_cohorts":int(np.sum(orders==0)),
                         "r1_plug_in_candidates":int(r1.sum()),"r2_robust_candidates":int(r2.sum()),
                         "r1_all_cohorts_rate":float(r1.mean()),"r2_all_cohorts_rate":float(r2.mean())})
    return {"cases":rows,"assumptions":"Shared true reference p ~ Beta(2,18), independent binomial clicks. Each target spends 1.5 target CPAs. Screening is not negation; fewer candidates can also miss real declines."}


def family_screen(rng):
    families,m,now,past=12000,20,80,160
    output=[]
    for case,changed in (("global_null",0),("four_weaker_terms",4)):
        ref=rng.binomial(past,.1,(families,m))
        probabilities=np.full(m,.1)
        probabilities[:changed]=.035
        cur=rng.binomial(now,probabilities,(families,m))
        raw=hypergeom.cdf(cur,now+past,cur+ref,now)
        for k in range(40):
            a,b=int(cur[k,0]),int(ref[k,0])
            assert abs(fisher_exact([[a,now-a],[b,past-b]],alternative="less").pvalue-float(raw[k,0])) < 1e-12
        flags=np.asarray([alg.holm_adjust(r) for r in raw])<=.05
        unadjusted=raw<=.05
        row={"regime":case,"families":families,"terms_per_family":m,"true_changed_terms":changed}
        for name,mask in (("raw",unadjusted),("holm",flags)):
            false=int(np.any(mask[:,changed:],axis=1).sum())
            row[name+"_families_with_false_flag"]=false
            row[name+"_fwer"]=false/families
            row[name+"_fwer_mc95"]=list(alg.wilson_bounds(false,families))
            row[name+"_changed_term_detection"]=float(mask[:,:changed].mean()) if changed else None
        output.append(row)
    return {"cases":output,"assumptions":"Fixed prespecified families, one look, independent simulation; reported FWER concerns flags, not account outcomes."}


def decomposition(rng):
    max_acos_abs=max_acos_rel=max_mix=0.0
    experiments=700
    for i in range(experiments):
        ps=[]
        for _ in range(2):
            clicks=int(rng.integers(100,3001))
            orders=int(rng.integers(1, min(clicks,800)+1))
            ps.append({"clicks":clicks,"orders":orders,"spend":float(rng.uniform(.02,7)*clicks),
                       "attributed_sales":float(rng.uniform(4,120)*orders)})
        ac=call("acos_drivers",dict(reference=ps[0],current=ps[1]))["values"]
        e=abs(ac["closure_error_pp"])
        max_acos_abs=max(max_acos_abs,e)
        max_acos_rel=max(max_acos_rel,e/max(1,abs(ac["delta_acos_pp"])))
        groups=[]
        for j in range(5):
            n0=int(rng.integers(0,301)) if (i+j)%9 else 0
            n1=int(rng.integers(0,301)) if (i-j)%7 else 0
            groups.append({"id":str(j),"reference":{"eligible":n0,"converted":int(rng.binomial(n0,.12))},
                           "current":{"eligible":n1,"converted":int(rng.binomial(n1,.17))}})
        totals={period+"_total":{k:sum(g[period][k] for g in groups) for k in ("eligible","converted")}
                for period in ("reference","current")}
        mix=call("traffic_mix",dict(groups=groups,**totals))["values"]
        max_mix=max(max_mix,abs(mix["closure_error_pp"]))
    assert max_acos_rel<1e-10 and max_mix<1e-10
    return {"randomized_acos_pairs":experiments,"randomized_mix_pairs":experiments,
            "max_abs_acos_residual_pp":max_acos_abs,"max_relative_acos_residual":max_acos_rel,
            "max_abs_mix_residual_pp":max_mix,"interpretation":"Arithmetic/structural conservation, not estimated causal effects."}


def randomized_interval(rng):
    reps,n=4000,400
    rows=[]
    for p_t,p_c in ((.10,.10),(.12,.10)):
        tr=rng.binomial(n,p_t,reps)
        ct=rng.binomial(n,p_c,reps)
        covered=positive=0
        for a,b in zip(tr,ct):
            res=call("randomized_lift",{"treatment":{"eligible":n,"converted":int(a)},
                    "control":{"eligible":n,"converted":int(b)},"allocation_design":"fixed_counts",
                    "assigned_treatment":n,"assigned_control":n})
            v=res["values"]
            covered+=int(v["lower_95_pp"] <= (p_t-p_c)*100 <= v["upper_95_pp"])
            positive+=int(res["interpretation"]=="interval_above_practical_floor")
        rows.append({"true_lift_pp":100*(p_t-p_c),"experiments":reps,"n_per_arm":n,"coverage":covered/reps,
                     "coverage_mc95":list(alg.wilson_bounds(covered,reps)),
                     "above_1pp_floor_fraction":positive/reps})
    return {"cases":rows,"interpretation":"Fixed-size independent Bernoulli outcomes, individual random assignment, no interference. Low power at small economic effects is visible."}


def brute(options,free,budget,margin):
    best=(0,0)
    for mask in itertools.product((False,True),repeat=len(options)):
        pick=[r for r,use in zip(options,mask) if use]
        cash=sum(r["extra_spend"] for r in pick)
        if cash>budget or len({r["campaign"] for r in pick})<len(pick):
            continue
        groups=[g for r in pick for g in r["exclusion_groups"]]
        if len(groups)!=len(set(groups)):
            continue
        if any(sum(r["incremental_orders_high"] for r in pick if r["sku"]==sku)>cap for sku,cap in free.items()):
            continue
        gain=sum(r["incremental_orders_low"]*margin[r["sku"]]-r["extra_spend"] for r in pick)
        best=max(best,(gain,-cash))
    return best


def portfolio_oracle(rng):
    trials=180
    book=JOBS["portfolio_allocation"]["data"]
    for case in range(trials):
        free={s:int(rng.integers(0,16)) for s in ("X","Y","Z")}
        margin={s:int(rng.integers(2,30)) for s in free}
        budget=int(rng.integers(0,101))
        ps=[{"sku":s,"contribution_per_incremental_order":margin[s],"stock_units_after_baseline_and_reserve":free[s],
             "units_per_incremental_order":1,"margin_and_stock_source":"fixture"} for s in free]
        options=[]
        for j in range(7):
            low=int(rng.integers(0,8))
            options.append({"id":str(j),"sku":str(rng.choice(list(free))),"campaign":str(rng.integers(0,5)),
                 "extra_spend":int(rng.integers(1,50)),"incremental_orders_low":low,
                 "incremental_orders_high":low+int(rng.integers(0,3)),
                 "exclusion_groups":["overlap"] if rng.random()<.25 else [],"effect_source":"fixture"})
        result=call("portfolio_allocation",dict(book,products=ps,offers=options,approved_spend_room=budget))["values"]
        expected=brute(options,free,budget,margin)
        actual=(result["conservative_scenario_net_contribution"],-result["additional_spend"])
        if expected!=actual:
            raise AssertionError({"trial":case,"expected":expected,"actual":actual,"products":ps,"offers":options,"budget":budget})
    return {"independent_menus":trials,"options_per_menu":7,"subsets_checked_per_menu":128,
            "objective_or_minimum_cost_mismatches":0,"interpretation":"Exact subset enumeration vs MILP over the same declared offers and constraints. No test of real demand forecasts."}


def prequential(rng):
    # A genuine prediction lock precedes each new cohort. Only matured historical outcomes enter training.
    monday=date(2025,1,6)
    cases=[]
    for name,shift in (("stationary",False),("late_distribution_shift",True)):
        history=[]
        rows=[]
        for week in range(48):
            start=monday+timedelta(weeks=week)
            end=start+timedelta(days=6)
            lock=start-timedelta(days=1)
            mature=[r for r in history if r["label_date"]<=lock]
            true_p=.08 if not shift or week<28 else .20
            n=int(rng.integers(15,61))
            k=int(rng.binomial(n,true_p))
            if len(mature)>=6:
                # Old reference uses all eligible history; the challenger uses a 4-cohort window and Jeffreys smoothing.
                k_old=sum(r["k"] for r in mature)
                n_old=sum(r["n"] for r in mature)
                recent=mature[-4:]
                older=k_old/n_old
                challenger=(sum(r["k"] for r in recent)+.5)/(sum(r["n"] for r in recent)+1)
                when=mature[-1]["label_date"].isoformat()
                rows.append(dict(id=f"{name}-{week}",series_id=name,predictions_locked=lock.isoformat(),
                                 prediction_snapshot="fixture:before-cohort",baseline_training_available=when,candidate_training_available=when,
                                 start=start.isoformat(),end=end.isoformat(),baseline_probability=older,candidate_probability=challenger,
                                 eligible=n,converted=k,labels_final=True,labels_available=(end+timedelta(days=8)).isoformat()))
            history.append(dict(k=k,n=n,label_date=end+timedelta(days=8)))
        result=call("forecast_backtest",dict(cohorts=rows),scope={"start_date":rows[0]["start"],"end_date":rows[-1]["end"],
                    "as_of_date":rows[-1]["labels_available"]})["values"]
        cases.append({"regime":name,**result})
    return {"cases":cases,"interpretation":"Illustrative models and synthetic outcomes. Performance can reverse after a regime change; probability scores describe forecasting, not advertising profit."}


def continuous_looks():
    """Dynamic programming over all count paths, absorbing mass at the first daily alert."""
    floor, alpha, days, per_day = .10, .05, 40, 10
    cases = []
    for true_rate in (floor, .14, .04):
        increments = binom.pmf(np.arange(per_day+1),per_day,true_rate)
        for watches in (1,5):
            alive = {"fixed_test_repeated":np.ones(1), "anytime_mixture":np.ones(1)}
            for t in range(1,days+1):
                n = t*per_day
                k = np.arange(n+1)
                alternatives = np.array([.25*floor,.5*floor,.75*floor])
                logs = (k[:,None]*np.log(alternatives/floor)
                        +(n-k[:,None])*(np.log1p(-alternatives)-math.log1p(-floor)))
                max_log = logs.max(axis=1)
                log_e = max_log+np.log(np.exp(logs-max_log[:,None]).mean(axis=1))
                signals = {"fixed_test_repeated":binom.cdf(k,n,floor)<=alpha/watches,
                           "anytime_mixture":log_e>=math.log(watches/alpha)}
                for rule in alive:
                    alive[rule] = np.convolve(alive[rule],increments)
                    alive[rule][signals[rule]] = 0.0
            rates = {name:max(0.0,1-float(probs.sum())) for name,probs in alive.items()}
            if true_rate >= floor:
                assert rates["anytime_mixture"] <= alpha/watches+1e-12
            cases.append({"true_rate":true_rate, "declared_watch_count":watches, **rates})
    return {"floor":floor,"family_alpha":alpha,"mature_looks":days,"clicks_per_day":per_day,"cases":cases,
            "interpretation":"Per-watch first-crossing probabilities from an exact count recursion under independent Bernoulli trials. Risk and detection both depend on the true rate and monitoring design."}


def main():
    streams=[np.random.default_rng(s) for s in np.random.SeedSequence(SEED).spawn(6)]
    results={"engine":alg.VERSION,"evidence_basis":"synthetic","seed":SEED,"python":platform.python_version(),
             "numpy":np.__version__,"scipy":scipy.__version__,"wilson":wilson_coverage(),
             "zero_signal":zero_screen(streams[0]),"family_control":family_screen(streams[1]),
             "decomposition":decomposition(streams[2]),"randomized_experiment":randomized_interval(streams[3]),
             "portfolio":portfolio_oracle(streams[4]),"prequential":prequential(streams[5]),
             "continuous_monitoring":continuous_looks()}
    print(json.dumps(results,ensure_ascii=False,indent=2,allow_nan=False))


if __name__=="__main__":
    main()
