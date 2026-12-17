"""Offline comparison of saved plans. No API, changing state or rewriting legacy scores."""
from __future__ import annotations

import csv
import json
import sqlite3
import re
import sys
from collections import defaultdict, Counter
from pathlib import Path
from statistics import median, mean

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE.parent))
sys.path.insert(0, str(BASE))
from evalkit.tasks import PICKS, CORPORA, grid
from run_baselines import TARGETS, utterance_for
from baselines.common import user_prompt

from evalkit.env import SEED

FILES = {"B0": "b0/full", "B1": "b1/full", "B1max": "b1_max/full",
         "Ours": "ours/full", "B1force": "b1_force/smoke"}


def minutes(s):
    h, m = map(int, s.split(":"))
    return 60*h + m


def activities(day):
    return [x for x in day["items"] if x["kind"] in ("visit", "meal")]


def route_id(a, b):
    t = b.get("transit_from_prev") or {}
    if t.get("basis") != "routed" or t.get("minutes") is None:
        return None
    if any(x.get(k) is None for x in (a,b) for k in ("lat","lng")):
        return None
    # Preserve direction and mode. Never match a leg that skips an unlocated stop.
    return tuple((x["lat"],x["lng"]) for x in (a,b)) + (t.get("mode"),)


def retime(slacks):
    """Exact min end overrun inside original daily span; None when insufficient data."""
    return None if None in slacks else max(0, -sum(slacks))


def replay_day(xs, date, delay=0, fixed=False):
    """Isolate the real scheduler's time logic. Replay edge times, not live maps.
    Synthetic locations identify positions, so repeated visits may have different costs.
    Strip meals, opening hours and preferences, retaining dwell, order and outer bounds.
    """
    from travel_agent.planning.scheduler import DayFrame, simulate
    from travel_agent.planning.common import PlanContext, Stop, TravelLimits
    from travel_agent.models import Transit

    class Replay:
        def route(self, a, b):
            j = int(b[0])
            assert int(a[0]) == j-1
            t = xs[j]["transit_from_prev"]["minutes"]
            return Transit(minutes=t+delay, mode="taxi", basis="routed")

    seq = [Stop(place_id=str(j), name=str(j), lat=float(j), lng=1.0,
                duration_min=minutes(x["end"])-minutes(x["start"]),
                fixed_start=minutes(x["start"]) if fixed else None)
           for j,x in enumerate(xs)]
    frame = DayFrame(date,0,None,minutes(xs[0]["start"]),None,
                     minutes(xs[-1]["end"]),"none",False,"arrive")
    ctx = PlanContext("audit","audit",[date],1,[],seq,[],Replay(),
                      limits=TravelLimits(1440,10000,1440,1,10000))
    return simulate(ctx,frame,seq).ok


def load():
    data = {}
    for system, stem in FILES.items():
        path = BASE.parent / "results" / (stem + ".json")
        if not path.exists():
            raise SystemExit(f"Missing {path}. Run scripts/reproduce.sh real full first.")
        rows = json.loads(path.read_text(encoding="utf-8"))["rows"]
        expected = {i.id for i in grid("smoke" if system=="B1force" else "full")}
        if len(rows)!=len(expected) or {r["id"] for r in rows}!=expected:
            raise ValueError(f"{system} has missing or duplicate cases")
        if any(r.get("error") or len(r["itinerary"]["days"])!=3 for r in rows):
            raise ValueError("Handle generation failures explicitly before extending this audit")
        data[system] = rows
    return data


def must_ids():
    db = SEED
    if db.suffix != ".db":
        raise SystemExit("Set MULTITRAVEL_SEED to the same local database used for these runs.")
    with sqlite3.connect(db.as_uri()+"?mode=ro&immutable=1", uri=True) as con:
        ids = {city:{pid for pid,doc in con.execute("select place_id,json from places where trip_id=?",("seed:"+city,))
                     if json.loads(doc)["name"] in picks["must"] and json.loads(doc)["city"]==CORPORA[city]["city"]} for city,picks in PICKS.items()}
    assert all(len(ids[k])==len(PICKS[k]["must"]) for k in ids)
    return ids


def pooled_times(data):
    times = defaultdict(list)
    for system, rows in data.items():
        if system=="B1force":
            continue
        for r in rows:
            for day in r["itinerary"]["days"]:
                xs = activities(day)
                for a,b in zip(xs,xs[1:]):
                    key = route_id(a,b)
                    if key:
                        times[key].append(b["transit_from_prev"]["minutes"])
    return {k:median(v) for k,v in times.items()}


def intent(system, r):
    t, it = r["type"],r["itinerary"]
    days = it["days"]
    names = {x["name"] for d in days for x in activities(d)}
    task = r.get("task",{})
    targets = TARGETS[r["corpus"]]
    if t=="T8":
        target = task["target"] if system=="Ours" else targets["avoid"]
        return int(target not in names)
    if t=="T9":
        if r["corpus"]=="dt":
            first = days[0]["items"][0]
            return int(first["kind"]=="arrive" and first["start"]=="13:00" and
                       bool(activities(days[0])) and min(x["start"] for x in activities(days[0]))>="13:00")
        last = days[-1]["items"][-1]
        return int(last["kind"]=="depart" and last["end"]=="15:00" and
                   all(x["end"]<=last["start"] for x in activities(days[-1])))
    if t in ("T6","T12"):
        if system=="Ours":
            target = task["target"] if t=="T6" else task["utterances"][-1].removeprefix("第三天上午加一个")
        else:
            target = targets["add"]
        return int(any(x["name"]==target and x["start"]<"12:00" for x in activities(days[2])))
    if t=="T11":
        target = task["target"] if system=="Ours" else targets["closure"]
        return int(all(x["name"]!=target for x in activities(days[1])))
    return None


def score(system, r, ids, pooled):
    chk, it = r["check"],r["itinerary"]
    must, scheduled, reachable, possible = ids[r["corpus"]],set(),set(),set()
    raw, slacks, shared, overruns = [],[],[],[]
    stress = {5:[],10:[]}
    initially_bad = 0
    warnings = [v["message"] for v in it["violations"] if v["code"] in chk.get("false_alarms",[])]
    for day in it["days"]:
        xs = activities(day)
        if not xs:
            raise ValueError("Empty day requires separate scoring")
        path = []
        for j,b in enumerate(xs):
            if j:
                a = xs[j-1]
                key = route_id(a,b)
                t = b.get("transit_from_prev") or {}
                gap = minutes(b["start"])-minutes(a["end"])
                if t.get("basis")=="routed":
                    raw.append(gap-t["minutes"])
                path.append(gap-t["minutes"] if key else None)
                shared.append(gap-pooled[key] if key in pooled else None)
            # Count once per place. Each day starts at the first activity, not at a station.
            pid = b.get("place_id")
            if pid in must:
                scheduled.add(pid)
                if all(v is None or v>=-1 for v in path):
                    possible.add(pid)
                    if None not in path:
                        reachable.add(pid)
        slacks.extend(path)
        overruns.append(retime(path))
        if None not in path:
            # Analytic oracle and real scheduler must agree in this deliberately relaxed subproblem.
            if replay_day(xs,day["date"],fixed=True) != all(v>=0 for v in path):
                raise ValueError(f"Fixed-time disagreement in {system} {r['id']}")
            for delay in (0,5,10):
                if replay_day(xs,day["date"],delay) != (sum(path)>=delay*len(path)):
                    raise ValueError(f"Retiming disagreement in {system} {r['id']}")
            initially_bad += any(v<0 for v in path)
            for delay in stress:
                stress[delay].append(retime([v-delay for v in path]))
    assert len(scheduled)==chk["must"]["scheduled"], r["id"]
    valid = [v for v in slacks if v is not None]
    common = [v for v in shared if v is not None]
    tools = r.get("meta",{}).get("tools_used",[])
    night = [s["payload"] for s in r.get("steps",[]) if s["step"]=="nightly"]
    return dict(system=system,id=r["id"],task=r["type"],hard0=int(chk["hard"]==0),
                missing_hard=len(chk["must"]["silent"])+len(chk["must"].get("false_reason",[])),
                hard=chk["hard"],must=len(must),scheduled=len(scheduled),all_in=int(scheduled==must),
                on_path=len(reachable),on_path_upper=len(possible),explained=len(chk["must"]["explained"]),
                unsupported_codes=len(chk.get("false_alarms",[])),items=sum(len(activities(d)) for d in it["days"]),
                flagged_messages=len(warnings),
                uncertainty_words=sum(bool(re.search("未知|未核|无法|未提供|不确定|可能|不详",w)) for w in warnings),
                tool_used=int(bool(tools)) if system!="Ours" else None,
                route_calls=tools.count("route") if system!="Ours" else None,intent_hit=intent(system,r),
                wrong_event_day=int(night[0]["target"]!=it["days"][1]["date"]) if night else None,
                raw_legs=len(raw),raw_bad=sum(v < -1 for v in raw),pairs=len(slacks),
                valid=len(valid),bad=sum(v < -1 for v in valid),exact_bad=sum(v < 0 for v in valid),
                shortage=sum(max(0,-v) for v in valid),buffer5=sum(v>=5 for v in valid),
                shared_valid=len(common),shared_bad=sum(v < -1 for v in common),
                days_initially_bad=initially_bad,
                days_complete=sum(v is not None for v in overruns),
                days_over=sum(v is not None and v>0 for v in overruns),
                over_minutes=sum(v for v in overruns if v is not None),
                over5=sum(v>0 for v in stress[5]),over10=sum(v>0 for v in stress[10]),
                **{f"over_day{j}":v for j,v in enumerate(overruns,1)})


def summary(rows):
    s = {k:sum(r[k] for r in rows if r[k] is not None) for k in rows[0]
         if k not in ("system","task","id","intent_hit","over_day1","over_day2","over_day3")}
    if rows[0]["system"]=="Ours":
        s["tool_used"]=s["route_calls"]=None
    else:
        s["wrong_event_day"]=None
    s.update(n=len(rows),hard0_but_over=sum(r["hard0"] and r["days_over"]>0 for r in rows),
             plans_bad=sum(r["bad"]>0 for r in rows),
             plans_over=sum(r["days_over"]>0 for r in rows),
             hard0_but_missing=sum(r["hard0"] and not r["all_in"] for r in rows),
             hard0_but_bad=sum(r["hard0"] and r["bad"]>0 for r in rows),
             shortage_mean=round(mean(r["shortage"] for r in rows),2),
             hits={t:sum(r["intent_hit"] for r in rows if r["task"]==t)
                   for t in sorted({r["task"] for r in rows if r["intent_hit"] is not None})})
    return s


def prompt_probe():
    # Reproduce the current rendering path with dummy candidates. No historical prompt logs assumed.
    missed = Counter()
    for inst in grid():
        say, extra = utterance_for(inst)
        if not say:
            continue
        for system in ("B0","B1","B1max"):
            base = {"days":[]} if system=="B0" and inst.type!="T3" else None
            prompt = user_prompt(inst.params(),inst.city,[],[],base,say,extra)
            if say not in prompt:
                missed[system]+=1
    return dict(missed)


def same_route(data, pooled):
    """One vote per directed coordinate pair and mode per method, on common support only."""
    gaps = {}
    for system,rows in data.items():
        if system=="B1force":
            continue
        gaps[system] = defaultdict(list)
        for r in rows:
            for d in r["itinerary"]["days"]:
                xs=activities(d)
                for a,b in zip(xs,xs[1:]):
                    key = route_id(a,b)
                    if key:
                        gaps[system][key].append(minutes(b["start"])-minutes(a["end"]))
    common = set.intersection(*(set(g) for g in gaps.values()))
    result = {}
    for system,g in gaps.items():
        margins = [median(g[key])-pooled[key] for key in common]
        result[system] = {"unique_routes":len(common),"short":sum(m < -1 for m in margins),
                          "median_margin":median(margins) if margins else None}
    return result


def main():
    out = Path(sys.argv[1]) if len(sys.argv)>1 else BASE.parent/"results"/"audit"
    out.mkdir(parents=True,exist_ok=True)
    data, ids = load(),must_ids()
    pooled = pooled_times(data)
    scored = {k:[score(k,r,ids,pooled) for r in rows] for k,rows in data.items()}
    smoke = {r["id"] for r in scored["B1force"]}
    specs = {"full":lambda r:True, "T1":lambda r:r["task"]=="T1",
             "dt_P1":lambda r:r["id"] in smoke, "without_edits":lambda r:r["task"] in ("T1","T2","T10","T11")}
    report = {name:{k:summary([r for r in rows if select(r)]) for k,rows in scored.items()
                    if k!="B1force" or name=="dt_P1"} for name,select in specs.items()}
    report["shared_routes"] = same_route(data,pooled)
    report["current_prompt_omissions"] = prompt_probe()
    with (out/"cases.csv").open("w",newline="",encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f,fieldnames=list(scored["B0"][0]))
        writer.writeheader()
        for rows in scored.values():
            writer.writerows(rows)
    (out/"summary.json").write_text(json.dumps(report,ensure_ascii=False,indent=2)+"\n")
    print(json.dumps(report["full"],ensure_ascii=False,indent=1))


if __name__=="__main__":
    main()
