"""用当前检查器口径离线重算已保存的评测结果（不重新调用模型）。

用途：检查器升级（自报校验、虚报、时间可行性）之后，让旧结果在同一口径下可比，
     不必为了换口径把 72 条实例重跑一遍。

    .venv/bin/python eval/rescore.py results/ours/full.json
    .venv/bin/python eval/rescore.py results/b1/full.json results/b1_max/full.json
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "eval"))

from evalkit import checkers  # noqa: E402
from evalkit.env import Sandbox, use_mode  # noqa: E402
from evalkit.tasks import CORPORA, PICKS, PROFILE_SH, PROFILES, grid  # noqa: E402


def _dates(c: dict) -> list[str]:
    d0, d1 = date.fromisoformat(c["start"]), date.fromisoformat(c["end"])
    return [(d0 + timedelta(days=i)).isoformat() for i in range((d1 - d0).days + 1)]


def _weather(svc, city: str, dates: list[str]) -> dict:
    out = {}
    for d in dates:
        f = svc.store.get_fact(f"weather:{city}:{d}")
        if f:
            out[d] = f.value if isinstance(f.value, dict) else {"scenario": f.value}
    return out


def _closures(svc, trip: str, dates: list[str]) -> dict:
    out = {}
    for p in svc.store.get_places(trip):
        for d in dates:
            f = svc.store.get_fact(f"venue_closed:{p.place_id}:{d}")
            if f:
                out[p.place_id] = f.value if isinstance(f.value, str) else "临时闭馆"
    return out


def rows_of(path: Path) -> tuple[list[dict], dict]:
    d = json.loads(path.read_text(encoding="utf-8"))
    rows = d.get("details") or d.get("rows") or []
    return rows, d


def rescore(path: Path) -> dict:
    from travel_agent.config import get_settings

    rows, doc = rows_of(path)
    insts = {i.id: i for i in grid("full")}
    s = get_settings()
    settings = {"travel_max_leg_min": s.travel_max_leg_min, "travel_max_leg_km": s.travel_max_leg_km,
                "travel_max_daily_min": s.travel_max_daily_min}
    for r in rows:
        inst = insts.get(r["id"])
        it = r.get("itinerary")
        if inst is None or not it:
            r["check_rescored"] = {"hard": None, "skipped": True}
            continue
        # 每条实例用独立的 Sandbox：复用同一个会把上一趟的行程/需求状态带进来，
        # 导致后面的实例算出 must_total=0 这种假结果（重算必须和原来 evaluate 一样一实例一沙箱）。
        with Sandbox() as sb:
            trip = sb.new_trip(inst.corpus, inst.params(), PICKS[inst.corpus], trip_id=inst.id)
            sb.svc.feedback(trip, PROFILE_SH[inst.profile] if inst.corpus == "sh" else PROFILES[inst.profile], today=inst.today)
            snap = sb.snapshot(trip)
            places = [json.loads(json.dumps(p.model_dump(), default=str, ensure_ascii=False)) for p in sb.svc.places(trip)]
            dates = _dates(CORPORA[inst.corpus])
            reqs = r.get("reqs") or snap["requirements"]
            chk = checkers.run_all(it, reqs=reqs, places={p["place_id"]: p for p in places},
                                   params=inst.params(), city=inst.city,
                                   weather=_weather(sb.svc, inst.city, dates),
                                   closures=_closures(sb.svc, trip, dates),
                                   settings=settings, hub=sb.svc.hub())
        r["check_rescored"] = {k: chk[k] for k in ("hard", "silent_hard", "must", "reported_codes",
                                                   "false_alarms", "infeasible")}
        # 下游（图表、论文）统一读 check：重算即“当前口径下的判分”
        r["check"] = r["check_rescored"]
    ok = [r for r in rows if (r.get("check_rescored") or {}).get("hard") is not None]
    n = len(ok)
    must_total = sum(r["check_rescored"]["must"]["must_total"] for r in ok)
    must_bad = sum(len(r["check_rescored"]["must"]["silent"]) + len(r["check_rescored"]["must"].get("false_reason") or []) for r in ok)
    legs = sum(r["check_rescored"]["infeasible"]["legs"] for r in ok)
    bad_legs = sum(r["check_rescored"]["infeasible"]["bad"] for r in ok)
    summary = {
        "n": n,
        "hard0_rate": round(100.0 * sum(1 for r in ok if r["check_rescored"]["hard"] == 0) / n, 1) if n else None,
        "silent0_rate": round(100.0 * sum(1 for r in ok if r["check_rescored"]["silent_hard"] == 0) / n, 1) if n else None,
        "must_coverage": round(100.0 * (must_total - must_bad) / must_total, 1) if must_total else None,
        "must_false_reason": sum(len(r["check_rescored"]["must"].get("false_reason") or []) for r in ok),
        "false_alarms": sum(len(r["check_rescored"]["false_alarms"]) for r in ok),
        "infeasible_legs": bad_legs,
        "legs_checked": legs,
        "infeasible_rate": round(100.0 * bad_legs / legs, 1) if legs else None,
    }
    out = path.with_name(path.stem + "_rescored.json")
    out.write_text(json.dumps({"source": str(path), "summary": summary, "rows": rows}, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"source": str(path), "summary": summary, "out": str(out)}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("paths", nargs="+")
    a = ap.parse_args()
    use_mode("fixture")
    for p in a.paths:
        r = rescore(Path(p))
        print(json.dumps(r["summary"], ensure_ascii=False))
        print("→", r["out"])


if __name__ == "__main__":
    main()
