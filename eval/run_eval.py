"""72 条实例的主运行器：真实模型/真实算路（或 fixture 冒烟），每条实例独立数据目录。

    .venv/bin/python eval/run_eval.py --suite smoke --mode real      # 12 条冒烟
    .venv/bin/python eval/run_eval.py --suite full  --mode real      # 72 条正式
    .venv/bin/python eval/run_eval.py --only T4,T5 --mode fixture    # 只跑某几类，先验证链路

仅真实模式写入结果，离线模式仅在终端显示功能检查状态。
    results/eval_<suite>_<时间>.jsonl   每条实例一行（原始记录，可增量）
    results/eval_<suite>_<时间>.json   汇总指标
    results/eval_<suite>_<时间>.md     人读报告
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "eval"))

from evalkit import checkers  # noqa: E402
from evalkit.corpus import PUBLIC
from evalkit.env import Sandbox, use_mode  # noqa: E402
from evalkit.tasks import TITLES, TYPES, Instance, Runner, grid  # noqa: E402


def _weather(svc, city: str, dates: list[str]) -> dict[str, dict]:
    out = {}
    for d in dates:
        f = svc.store.get_fact(f"weather:{city}:{d}")
        if f:
            out[d] = f.value if isinstance(f.value, dict) else {"scenario": f.value}
    return out


def _closures(svc, trip: str, dates: list[str]) -> dict[str, str]:
    out = {}
    for p in svc.store.get_places(trip):
        for d in dates:
            f = svc.store.get_fact(f"venue_closed:{p.place_id}:{d}")
            if f:
                out[p.place_id] = f.value if isinstance(f.value, str) else "临时闭馆"
    return out


def evaluate(inst: Instance, *, mode: str, keep: bool = False) -> dict:
    from travel_agent.config import get_settings

    t0 = time.time()
    with Sandbox(seed=PUBLIC if mode == "fixture" else None, keep=keep) as sb:
        r = Runner(sb, inst)
        try:
            r.start()
            task = inst.run(r) or {}
        except Exception as e:                     # 实例级失败也要留下记录
            task = {"exception": f"{type(e).__name__}: {e}"}
        snap = r.snapshot()
        it = snap["itinerary"] or snap["draft"] or {}
        places = {p["place_id"]: p for p in snap["places"]}
        city = inst.city
        dates = [d["date"] for d in it.get("days") or []]
        s = get_settings()
        settings = {"travel_max_leg_min": s.travel_max_leg_min, "travel_max_leg_km": s.travel_max_leg_km,
                    "travel_max_daily_min": s.travel_max_daily_min}
        chk = checkers.run_all(it, reqs=snap["requirements"], places=places, params=inst.params(), city=city,
                               weather=_weather(sb.svc, city, dates), closures=_closures(sb.svc, r.trip, dates),
                               settings=settings, hub=sb.svc.hub())
        stats = r.call_stats()
        statuses = [s["status"] for s in r.steps]
        out = {"id": inst.id, "type": inst.type, "title": TITLES[inst.type], "corpus": inst.corpus, "profile": inst.profile,
               "mode": mode, "city": city, "statuses": statuses, "task": task,
               "final": {"version": (snap["itinerary"] or {}).get("version"), "has_draft": snap["draft"] is not None,
                         "adopted": snap["itinerary"] is not None, "days": len(it.get("days") or []),
                         "items": sum(1 for d in it.get("days") or [] for x in d["items"] if x["kind"] in ("visit", "meal")),
                         "cost": (it.get("cost") or {}).get("total"),
                         "unscheduled": len(it.get("unscheduled") or []),
                         "hard_reported": [v for v in it.get("violations") or [] if v.get("severity") == "hard"]},
               "itinerary": it,           # 保存行程快照：校验口径变了好复查，不用整批重跑
               "check": {k: chk[k] for k in ("hard", "soft", "unknown", "silent_hard", "must", "reported_codes",
                                             "false_alarms", "infeasible")},
               "reqs": snap["requirements"],
               "agent": (r.svc.state(r.trip) or {}).get("agent"),          # Planner–Critic 双智能体这一轮的实际活动
               "route_fallbacks": int(getattr(sb.svc.hub(), "route_fallbacks", 0)),  # 真实算路失败退估算的次数
               "silent": chk["silent"][:6],
               "steps": [{k: v for k, v in s.items()} for s in r.steps],
               "calls": {k: stats[k] for k in ("calls", "tokens_in", "tokens_out")},
               "fingerprint": _fingerprint(it),
               "quota_exhausted": any("OVER_LIMIT" in (st.get("error") or "") or "ERVE_DAILY" in (st.get("error") or "")
                                      for st in r.steps),
               "elapsed_s": round(time.time() - t0, 1)}
    return out


def _fingerprint(it: dict) -> str:
    """排程指纹：同样的输入再跑一遍，指纹应当完全一致（可复现性的直接证据）。"""
    import hashlib
    lines = [f"{d.get('date')}|{x['name']}|{x['start']}|{x['end']}"
             for d in it.get("days") or [] for x in d["items"] if x["kind"] in ("visit", "meal")]
    return hashlib.sha1("\n".join(sorted(lines)).encode("utf-8")).hexdigest()[:16]


def summarize(rows: list[dict]) -> dict:
    def rate(n, d):
        return round(100.0 * n / d, 1) if d else None
    n = len(rows)
    hard0 = sum(1 for r in rows if r["check"]["hard"] == 0)
    silent0 = sum(1 for r in rows if r["check"]["silent_hard"] == 0)
    adopted = sum(1 for r in rows if r["final"]["adopted"])
    must = [r["check"]["must"] for r in rows]
    mt = sum(m["must_total"] for m in must)
    ms = sum(m["scheduled"] + len(m["explained"]) for m in must)
    per = {}
    for r in rows:
        d = per.setdefault(r["type"], {"title": r["title"], "n": 0, "hard0": 0, "silent0": 0, "adopted": 0, "elapsed": 0.0,
                                       "calls": 0, "changed": []})
        d["n"] += 1
        d["hard0"] += r["check"]["hard"] == 0
        d["silent0"] += r["check"]["silent_hard"] == 0
        d["adopted"] += r["final"]["adopted"]
        d["elapsed"] += r["elapsed_s"]
        d["calls"] += r["calls"]["calls"]
        if isinstance(r["task"].get("changed"), int):
            d["changed"].append(r["task"]["changed"])
    for d in per.values():
        d["changed_mean"] = round(sum(d["changed"]) / len(d["changed"]), 1) if d["changed"] else None
        d["changed"] = None
        d["elapsed_mean"] = round(d["elapsed"] / d["n"], 1)
    return {"n": n, "hard0_rate": rate(hard0, n), "silent0_rate": rate(silent0, n), "adopted_rate": rate(adopted, n),
            "must_coverage": rate(ms, mt), "hard_total": sum(r["check"]["hard"] for r in rows),
            "silent_total": sum(r["check"]["silent_hard"] for r in rows),
            "elapsed_mean_s": round(sum(r["elapsed_s"] for r in rows) / n, 1),
            "calls_total": sum(r["calls"]["calls"] for r in rows), "tokens_in": sum(r["calls"]["tokens_in"] for r in rows),
            "tokens_out": sum(r["calls"]["tokens_out"] for r in rows), "by_type": per}


def to_md(out: dict) -> str:
    s = out["summary"]
    md = [f"# 任务评测（{out['suite']} / {out['mode']}）", "",
          f"运行时间 {out['run_at']}；{s['n']} 条实例；模型 {out['model']}；地图 {out['providers']['MAP_PROVIDER']}；天气 {out['providers']['WEATHER_PROVIDER']}", "",
          "| 指标 | 值 |", "|---|---|",
          f"| 零硬冲突率 | {s['hard0_rate']}% |", f"| 零静默违反率 | {s['silent0_rate']}% |",
          f"| 采用率 | {s['adopted_rate']}% |", f"| 必去覆盖（含诚实说明） | {s['must_coverage']}% |",
          f"| 硬冲突总数 | {s['hard_total']} |", f"| 静默违反总数 | {s['silent_total']} |",
          f"| 平均耗时 | {s['elapsed_mean_s']} s |", f"| 调用/令牌 | {s['calls_total']} 次 / {s['tokens_in']}+{s['tokens_out']} |", "",
          "| 场景 | 条数 | 零硬冲突 | 零静默 | 采用 | 平均改动项 | 平均耗时(s) | 平均调用 |", "|---|---|---|---|---|---|---|---|"]
    for t, d in s["by_type"].items():
        md.append(f"| {t} {d['title']} | {d['n']} | {d['hard0']}/{d['n']} | {d['silent0']}/{d['n']} | {d['adopted']}/{d['n']} | "
                  f"{d['changed_mean'] if d['changed_mean'] is not None else '-'} | {d['elapsed_mean']} | {round(d['calls']/d['n'],1)} |")
    md += ["", "## 逐条结果", "", "| 实例 | 状态链 | 硬冲突 | 静默 | 必去 | 结局 | 关键字段 |", "|---|---|---|---|---|---|---|"]
    for r in out["rows"]:
        m = r["check"]["must"]
        key = {k: v for k, v in r["task"].items() if k in ("utterance", "target", "removed", "moved", "left", "added", "within",
                                                         "gone", "ok", "hotel_within", "avoid_kept", "changed", "status")}
        md.append(f"| {r['id']} | {'→'.join(x or '-' for x in r['statuses'])} | {r['check']['hard']} | {r['check']['silent_hard']} | "
                  f"{m['scheduled']}/{m['must_total']} | v{r['final']['version']} | "
                  f"{json.dumps(key, ensure_ascii=False)[:160]} |")
    return "\n".join(md)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--suite", choices=["smoke", "full"], default="smoke")
    ap.add_argument("--mode", choices=["real", "fixture"], default="fixture")
    ap.add_argument("--only", default="", help="只跑这些场景，如 T4,T5")
    ap.add_argument("--corpus", default="", help="只跑某个语料，如 dt 或 sh")
    ap.add_argument("--keep", action="store_true", help="保留每条实例的数据目录（复查用）")
    ap.add_argument("--model", default="", help="覆盖 LLM_MODEL（基线与本系统用同一个模型）")
    ap.add_argument("--repeat", type=int, default=1, help="每条实例重复跑几次，用于验证可复现性")
    ap.add_argument("--out", default="")
    a = ap.parse_args()

    if a.mode == "fixture":
        if a.suite != "smoke":
            ap.error("Offline checks support --suite smoke only. See docs/evaluation.md for live runs.")
        if a.out or a.keep or a.model or a.repeat != 1:
            ap.error("--out, --keep, --model and --repeat are for live runs only.")
    insts = grid(a.suite)
    if a.only:
        want = {x.strip().upper() for x in a.only.split(",") if x.strip()}
        insts = [i for i in insts if i.type in want]
    if a.corpus:
        insts = [i for i in insts if i.corpus == a.corpus]
    if not insts:
        ap.error("No matching cases.")
    if a.mode == "fixture":
        from run_offline_eval import run_smoke
        run_smoke(insts, evaluate)
        return

    if a.model:
        os.environ["LLM_MODEL"] = a.model
    providers = use_mode(a.mode)
    from travel_agent.config import get_settings
    gs = get_settings()
    model_label = f"{gs.llm_provider}:{gs.llm_model}"
    stamp = time.strftime("%Y%m%d_%H%M")
    base = Path(a.out) if a.out else ROOT / "results" / f"eval_{a.suite}_{stamp}"
    base.parent.mkdir(parents=True, exist_ok=True)
    rows = []
    print(f"[eval] {len(insts)} 条实例，mode={a.mode}，模型={model_label}", flush=True)
    with open(base.with_suffix(".jsonl"), "w", encoding="utf-8") as f:
        for i, inst in enumerate(insts, 1):
            row = evaluate(inst, mode=a.mode, keep=a.keep)
            if a.repeat > 1:
                prints = [row["fingerprint"]] + [evaluate(inst, mode=a.mode, keep=a.keep)["fingerprint"] for _ in range(a.repeat - 1)]
                row["stable"] = len(set(prints)) == 1
                row["fingerprints"] = prints
            rows.append(row)
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
            f.flush()
            print(f"[{i}/{len(insts)}] {inst.id} {'→'.join(x or '-' for x in row['statuses'])} "
                  f"hard={row['check']['hard']} silent={row['check']['silent_hard']} {row['elapsed_s']}s", flush=True)
            if row["quota_exhausted"]:
                # 地图配额用尽时算路会失败/降级，后面的数字不可信：立刻停，不要把半成品当成绩
                print("\n高德配额用尽（OVER_LIMIT），本次评测中止。已完成的实例在同一 .jsonl 里，"
                      "明天配额恢复后重跑即可（已有算路缓存会自动跳过）。", flush=True)
                break
    out = {"suite": a.suite, "mode": a.mode, "run_at": time.strftime("%Y-%m-%d %H:%M:%S"), "model": model_label,
           "providers": providers, "summary": summarize(rows), "rows": rows}
    base.with_suffix(".json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    base.with_suffix(".md").write_text(to_md(out), encoding="utf-8")
    print("\n" + to_md(out)[:4000])
    print(f"\n结果：{base.with_suffix('.md')}")
    if len(rows) != len(insts) or any(r["quota_exhausted"] or r["task"].get("exception") for r in rows):
        raise SystemExit("Incomplete run. Inspect the case log before reporting.")


if __name__ == "__main__":
    main()
