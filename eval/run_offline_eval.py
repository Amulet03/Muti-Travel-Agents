"""Run the local workflow checks without model calls or performance reports."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import TYPE_CHECKING

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "eval"))

from evalkit.env import use_mode
from evalkit.tasks import grid

if TYPE_CHECKING:
    from travel_agent.service import TripService


def check_case(row: dict) -> None:
    """Check workflow invariants, including safe handling of blocked edits."""
    task = row["task"]
    if task.get("exception"):
        raise RuntimeError(task["exception"])
    for step in row["steps"]:
        if step.get("error") or step["status"] in (None, "exception", "error"):
            raise RuntimeError(f"{step['step']} failed: {step.get('error') or step['status']}")
    if not row["steps"] or not row["final"]["items"] or not row["final"]["days"]:
        raise RuntimeError("Missing workflow steps or itinerary")
    if row["check"]["silent_hard"]:
        raise RuntimeError("An undisclosed hard violation reached the itinerary")
    if row["calls"]["tokens_in"] or row["calls"]["tokens_out"] or (row.get("agent") or {}).get("mode") == "real":
        raise RuntimeError("Unexpected live model activity")

    kind = row["type"]
    if kind == "T1":
        ok = row["final"]["adopted"]
    elif kind == "T2":
        ok = bool(task["admitted_violations"] or task["budget_explained"])
    elif kind == "T3":
        ok = task["changed"] == 0
    elif kind == "T4":
        ok = task["removed"]
    elif kind == "T5":
        ok = task["moved"] > 0 or task["status"] == "conflict"
    elif kind == "T6":
        ok = task["added"] or (task["status"] == "conflict" and task["message"] and not task["changed"])
    elif kind == "T7":
        ok = task["within"] or (row["statuses"][-1] == "blocked" and not task["changed"])
    elif kind == "T8":
        ok = task["gone"]
    elif kind == "T9":
        ok = task["ok"]
    elif kind in ("T10", "T11"):
        ok = task["next_day_ok"] and (kind != "T11" or task["gone"])
    elif kind == "T12":
        ok = task["avoid_kept"] and len(task["utterances"]) == 3
    else:
        raise ValueError(f"No functional check for {kind}")
    if not ok:
        raise RuntimeError(f"Unexpected workflow outcome ({row['statuses'][-1]})")


def run_smoke(instances, evaluate) -> None:
    use_mode("fixture")
    print("Offline functional checks using the public fixture. No performance scores.")
    for inst in instances:
        try:
            row = evaluate(inst, mode="fixture")
            check_case(row)
        except Exception as exc:
            raise SystemExit(f"FAIL {inst.id}: {exc}") from exc
        print(f"OK {inst.id} ({row['statuses'][-1]})", flush=True)
    print(f"Completed {len(instances)} workflow checks.")


# Demo inputs shared with the live extraction and planning checks.
PRE = "2026-11-27"
SCENARIOS = [
    dict(id="S1", city="大同", start="2026-12-05", end="2026-12-06", arrive="10:06", ret="18:30", req="我不吃辣，总预算3000元，酒店每晚不超过400元"),
    dict(id="S2", city="大同", start="2026-12-05", end="2026-12-06", arrive="10:06", ret="18:30", req="我不吃辣，总预算1800元"),
    dict(id="S3", city="大同", start="2026-12-06", end="2026-12-07", arrive="10:06", ret="18:30", req="总预算3000元"),            # 第二天是周一（博物馆闭馆）
    dict(id="S4", city="大同", start="2026-12-05", end="2026-12-05", arrive="09:30", ret="19:00", req="我不吃辣"),                 # 一日往返
    dict(id="S5", city="大同", start="2026-12-05", end="2026-12-06", arrive="12:30", ret="15:00", req="每天步行不超过3公里，酒店每晚不超过300元"),
    dict(id="S6", city="天津", start="2026-12-06", end="2026-12-07", arrive="09:00", ret="20:00", req="总预算1500元"),            # 周一天津之眼停运
    dict(id="S7", city="天津", start="2026-12-05", end="2026-12-05", arrive="09:00", ret="17:00", req="总预算600元"),
    dict(id="S8", city="洛阳", start="2026-12-05", end="2026-12-06", arrive="12:00", ret="16:00", req="总预算2600元，酒店每晚不超过400元"),
]


def new_trip(svc: TripService, sc: dict, user: str | None = None) -> str:
    from travel_agent.models import TripParams

    trip = svc.create_trip(user or "eval_" + sc["id"], TripParams(origin="北京", start_date=sc["start"], end_date=sc["end"], people=2,
                                                          arrive_time=sc["arrive"], return_time=sc["ret"]))
    svc.import_demo(trip, with_priorities=True)
    for p in svc.places(trip):
        if p.match_status == "ambiguous":
            svc.select_branch(p.place_id, p.poi_candidates[0].poi_id)
    svc.feedback(trip, sc["req"], today=PRE)
    return trip


def count(vs) -> dict:
    out = {"hard": 0, "soft": 0, "unknown": 0, "hard_codes": {}}
    for v in vs:
        out[v.severity] += 1
        if v.severity == "hard":
            out["hard_codes"][v.code] = out["hard_codes"].get(v.code, 0) + 1
    return out


SEQUENCES = [["明天下午换室内"], ["今天累了，少走点"], ["今晚酒店可以600元", "取消今晚的酒店例外"], ["预算改成2500", "明天下午换室内"],
             ["不去九龙壁", "今天累了，少走点", "明天下午换室内"], ["明天上午换室内"]]



if __name__ == "__main__":
    from run_eval import evaluate

    argparse.ArgumentParser(description=__doc__).parse_args()
    run_smoke(grid("smoke"), evaluate)
