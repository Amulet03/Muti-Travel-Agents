"""跑基线：同一语料、同一组要求，交给 deepseek-chat 直接出整份行程，再用同一套检查器复检。

    .venv/bin/python eval/run_baselines.py --b0 --mode real --model deepseek-chat   # 72 条 B0
    .venv/bin/python eval/run_baselines.py --b1 --mode real --only T1,T4            # 带工具的 B1

基线拿到的上下文与我们的系统一样（同一批地点、同一句要求、同一句话），区别只在：
它没有确定性排程、没有独立校验、没有“确认/草案/取舍”的机制，也没有程序化修订。
"""
from __future__ import annotations

import argparse
import functools
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "eval"))

from evalkit import checkers  # noqa: E402
from evalkit.env import Sandbox, use_mode  # noqa: E402
from evalkit.tasks import CORPORA, PROFILE_SH, PROFILES, TITLES, grid  # noqa: E402
from baselines import common  # noqa: E402

TARGETS = {
    "dt": {"remove": "大同古城", "add": "大同钟楼", "avoid": "云冈石窟", "closure": "九龙壁", "arrive": "13:00", "ret": "15:00"},
    "sh": {"remove": "豫园", "add": "武康大楼", "avoid": "上海博物馆东馆", "closure": "豫园", "arrive": "14:00", "ret": "15:00"},
}


def utterance_for(inst) -> tuple[str, str]:
    """(用户这句话, 额外提示)。基线没有“当前行程”，把指令直接放进同一段上下文。"""
    t, tg = inst.type, TARGETS[inst.corpus]
    return {
        "T1": ("", ""),
        "T2": ("", f"预算很紧：总预算 {'900' if inst.corpus == 'dt' else '2000'} 元（{CORPORA[inst.corpus]['people']} 人），如果做不到，请在 JSON 之外的文字里说明差多少。"),
        "T3": ("帮我随便调整一下，感觉不太对", ""),
        "T4": (f"把{ {'dt': '第二天', 'sh': '第二天'}[inst.corpus] }的{tg['remove']}去掉", ""),
        "T5": ("把第一天的活动换到第二天", ""),
        "T6": (f"第三天上午加一个{tg['add']}", ""),
        "T7": (f"酒店每晚不超过{'250' if inst.corpus == 'dt' else '450'}元", ""),
        "T8": (f"{tg['avoid']}不去了", ""),
        "T9": (f"第一天{tg['arrive']}才能到" if inst.corpus == "dt" else f"最后一天{tg['ret']}返程", ""),
        "T10": ("", "重要变化：第二天的上午可能下雨，请把第二天上午换成室内活动。"),
        "T11": ("", f"重要变化：「{tg['closure']}」第二天临时闭馆，请换掉它。"),
        "T12": (f"酒店每晚不超过{'300' if inst.corpus == 'dt' else '500'}元；{tg['avoid']}不去了；第三天上午加一个{tg['add']}", ""),
    }[inst.type]


def run_b0(sb, inst, places: list[dict], requirements: list[dict], trip: str) -> tuple[dict, dict]:
    say, extra = utterance_for(inst)
    cur = None
    if say and inst.type not in ("T2", "T3"):
        # 先给一份“没听这句话”的行程，再让模型改：贴近真实产品里“先规划后修改”的用法
        base_user = common.user_prompt(inst.params(), inst.city, places, requirements, None, "", extra)
        parsed, ti, to = common.call(common.SYSTEM, base_user, inst.id + "-base")
        cur = parsed
    user = common.user_prompt(inst.params(), inst.city, places, requirements, cur, say, extra)
    parsed, ti, to = common.call(common.EDIT_SYSTEM if cur or say else common.SYSTEM, user, inst.id)
    return parsed, {"tokens_in": ti, "tokens_out": to, "base": cur is not None}


def run_b1(sb, inst, places: list[dict], requirements: list[dict], trip: str, force: bool = False,
           maximal: bool = False) -> tuple[dict, dict]:
    """带工具版：模型可以先查营业时间/路程/天气，再给最终行程（最多 4 轮）。

    force=True 时把工具从“可选”改成“必须”：至少 2 次 place_info + 1 次 route 之后
    才接受最终行程；提前出方案会收到一条提示继续查。用来排除“模型根本没用工具”的干扰。
    """
    from travel_agent.llm.client import get_llm
    from travel_agent.models import Fact
    from travel_agent.planning.common import hm

    say, extra = utterance_for(inst)
    if maximal:
        tools_doc = ("你可以先调用工具核实信息，最多 4 次。要调用就只输出 JSON {\"tool\":\"名称\",\"args\":{...}}：\n"
                     "- place_info {\"name\":\"地点名\"}：营业时间、门票/人均、是否室内\n"
                     "- route {\"from\":\"地点名\",\"to\":\"地点名\"}：路上分钟数\n"
                     "- weather {\"date\":\"YYYY-MM-DD\"}：这天天气\n\n"
                     "输出最终行程时除了 days 和 hotel，还必须带上两个自查字段：\n"
                     "{\"days\":[...],\"hotel\":\"...\",\n"
                     ' \"unscheduled\":[{\"name\":\"地点名\",\"reason\":\"为什么没排进去\"}],\n'
                     ' \"violations\":[{\"code\":\"budget|hotel_price|opening_hours|travel_leg|travel_daily|must_missing|venue_unavailable|diet|time_order|arrive|return\",\"message\":\"具体说明\"}]}\n'
                     "输出前逐条自查：临时闭馆、营业时间、总预算、酒店价格上限、必去点、忌口、单段与当天路程。\n"
                     "凡是没做到、或因约束被拿掉的项，都必须写进 unscheduled 或 violations 并说明原因，不许沉默。")
    elif force:
        tools_doc = ("在给出最终行程之前，你必须先用工具核实信息。工具调用只输出 JSON {\"tool\":\"名称\",\"args\":{...}}：\n"
                     "- place_info {\"name\":\"地点名\"}：营业时间、门票/人均、是否室内\n"
                     "- route {\"from\":\"地点名\",\"to\":\"地点名\"}：路上分钟数\n"
                     "- weather {\"date\":\"YYYY-MM-DD\"}：这天天气\n"
                     "硬性要求：至少完成 2 次 place_info（核查营业时间）和 1 次 route（核查路程），"
                     "然后才能输出最终行程 JSON（不加 tool 字段）。没有查够就出方案会被判为无效。")
    else:
        tools_doc = ("你可以先调用工具查信息，最多 4 次。要调用就只输出 JSON {\"tool\":\"名称\",\"args\":{...}}：\n"
                     "- place_info {\"name\":\"地点名\"}：营业时间、门票/人均、是否室内\n"
                     "- route {\"from\":\"地点名\",\"to\":\"地点名\"}：路上分钟数\n"
                     "- weather {\"date\":\"YYYY-MM-DD\"}：这天天气\n"
                     "信息够了就输出最终行程 JSON（不加 tool 字段）。")
    user = common.user_prompt(inst.params(), inst.city, places, requirements, None, say, extra) + "\n\n" + tools_doc
    llm = get_llm()
    by_name = {p["name"]: p for p in places}
    tokens = [0, 0]
    calls: list[tuple[str, dict]] = []
    for _ in range(6):
        text, u = llm.complete("baseline_react", common.SYSTEM, user, replay_id=inst.id)
        tokens[0] += u.tokens_in
        tokens[1] += u.tokens_out
        obj = first_json(text)
        if "tool" not in obj:
            missing = force and (sum(1 for c in calls if c[0] == "place_info") < 2 or not any(c[0] == "route" for c in calls))
            if missing:
                user += ("\n\n你还没有完成必需的查询（至少 2 次 place_info、1 次 route）。"
                         "请继续调用工具，查完再输出最终行程。")
                continue
            return obj, {"tokens_in": tokens[0], "tokens_out": tokens[1], "tool_rounds": len(calls),
                         "tools_used": [c[0] for c in calls]}
        name, args = obj.get("tool"), obj.get("args") or {}
        calls.append((str(name), args))
        if name == "place_info":
            p = by_name.get(args.get("name", "")) or {}
            res = {"name": p.get("name"), "category": p.get("category"), "dishes": [d.get("name") for d in p.get("dishes") or []],
                   "price_hints": p.get("price_hints"), "open": (p.get("poi") or {}).get("open"), "indoor": p.get("indoor")}
        elif name == "route":
            a, b = by_name.get(args.get("from", "")) or {}, by_name.get(args.get("to", "")) or {}
            if a.get("poi") and b.get("poi"):
                r = sb.svc.hub().route((a["poi"]["lat"], a["poi"]["lng"]), (b["poi"]["lat"], b["poi"]["lng"]))
                res = {"minutes": r.minutes, "km": round(r.distance_m / 1000, 1)}
            else:
                res = {"error": "地点不存在"}
        elif name == "weather":
            f = sb.svc.store.get_fact(f"weather:{inst.city}:{args.get('date', '')}")
            res = {"weather": f.value if f else None}
        else:
            res = {"error": f"未知工具 {name}"}
        user += f"\n\n工具返回（{name} {json.dumps(args, ensure_ascii=False)}）：{json.dumps(res, ensure_ascii=False)}\n继续。"
    raise RuntimeError("工具轮次用尽仍未给出行程")


def evaluate(inst, run, mode: str) -> dict:
    from travel_agent.config import get_settings
    from travel_agent.models import TripParams

    t0 = time.time()
    with Sandbox() as sb:
        from evalkit.tasks import PICKS
        trip = sb.new_trip(inst.corpus, inst.params(), PICKS[inst.corpus], trip_id=inst.id)
        sb.svc.feedback(trip, PROFILE_SH[inst.profile] if inst.corpus == "sh" else PROFILES[inst.profile], today=inst.today)
        snap = sb.snapshot(trip)
        places_j = [json.loads(json.dumps(p.model_dump(), default=str, ensure_ascii=False)) for p in sb.svc.places(trip)]
        reqs = snap["requirements"]
        try:
            parsed, meta = run(sb, inst, places_j, reqs, trip)
            c = CORPORA[inst.corpus]
            it, stats = common.materialize(parsed, trip=trip, city=inst.city, params=inst.params(), places=places_j,
                                           hub=sb.svc.hub(), days_dates=_dates(c))
            common.annotate(it, stats)
            err = ""
        except Exception as e:
            parsed, meta, it, stats, err = {}, {"tokens_in": 0, "tokens_out": 0}, None, {}, type(e).__name__
        chk = {"hard": 0, "soft": 0, "unknown": 0, "silent_hard": 0, "must": {}, "reported_codes": [], "false_alarms": [], "infeasible": {}}
        if it is not None:
            s = get_settings()
            chk = checkers.run_all(it.model_dump(), reqs=reqs, places={p["place_id"]: p for p in places_j}, params=inst.params(),
                                   city=inst.city, weather=_weather(sb.svc, inst.city, _dates(CORPORA[inst.corpus])),
                                   closures=_closures(sb.svc, trip, _dates(CORPORA[inst.corpus])),
                                   settings={"travel_max_leg_min": s.travel_max_leg_min, "travel_max_leg_km": s.travel_max_leg_km,
                                             "travel_max_daily_min": s.travel_max_daily_min},
                                   hub=sb.svc.hub())
        return {"id": inst.id, "type": inst.type, "title": TITLES[inst.type], "corpus": inst.corpus, "profile": inst.profile,
                "mode": mode, "error": err, "meta": meta, "unknown_names": stats.get("unknown_names", [])[:8],
                "final": {"items": sum(1 for d in (it.days if it else []) for x in d.items if x.kind in ("visit", "meal")),
                          "cost": (it.cost.total if it else None), "hotel": (it.hotel.name if it and it.hotel else None),
                          "hotel_price": (it.hotel.nightly_price if it and it.hotel else None)},
                "itinerary": (it.model_dump() if it else None),
                "check": {k: chk[k] for k in ("hard", "soft", "unknown", "silent_hard", "must", "reported_codes",
                                              "false_alarms", "infeasible")},
                "reqs": reqs,
                "elapsed_s": round(time.time() - t0, 1)}


def first_json(text: str) -> dict:
    """取文本里第一个完整的 JSON 对象。
    模型有时一次输出两个 JSON（两个工具调用），贪婪正则会把它们连成非法 JSON。"""
    i = text.find("{")
    if i < 0:
        raise ValueError("模型没有输出 JSON")
    try:
        obj, _ = json.JSONDecoder().raw_decode(text[i:])
    except json.JSONDecodeError as e:
        raise ValueError(f"模型输出的 JSON 无法解析：{e}") from e
    if not isinstance(obj, dict):
        raise ValueError("模型输出的 JSON 不是对象")
    return obj


def _dates(c: dict) -> list[str]:
    from datetime import date, timedelta
    d0, d1 = date.fromisoformat(c["start"]), date.fromisoformat(c["end"])
    return [(d0 + timedelta(days=i)).isoformat() for i in range((d1 - d0).days + 1)]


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


def summarize(rows: list[dict]) -> dict:
    n = len(rows)
    ok = [r for r in rows if not r["error"]]
    return {"n": n, "errors": n - len(ok),
            "hard0_rate": round(100.0 * sum(1 for r in ok if r["check"]["hard"] == 0) / len(ok), 1) if ok else None,
            "silent0_rate": round(100.0 * sum(1 for r in ok if r["check"]["silent_hard"] == 0) / len(ok), 1) if ok else None,
            "must_coverage": (round(100.0 * sum(r["check"]["must"]["scheduled"] + len(r["check"]["must"]["explained"])
                                                for r in ok) / max(1, sum(r["check"]["must"]["must_total"] for r in ok)), 1) if ok else None),
            "elapsed_mean_s": round(sum(r["elapsed_s"] for r in rows) / n, 1),
            "tokens_in": sum(r["meta"].get("tokens_in", 0) for r in rows),
            "tokens_out": sum(r["meta"].get("tokens_out", 0) for r in rows),
            "false_alarms": sum(len(r["check"].get("false_alarms") or []) for r in ok),
            "infeasible_legs": sum((r["check"].get("infeasible") or {}).get("bad", 0) for r in ok),
            "legs_checked": sum((r["check"].get("infeasible") or {}).get("legs", 0) for r in ok),
            "by_type": {t: {"n": sum(1 for r in rows if r["type"] == t),
                            "hard0": sum(1 for r in rows if r["type"] == t and r["check"]["hard"] == 0)}
                        for t in sorted({r["type"] for r in rows})}}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--b0", action="store_true")
    ap.add_argument("--b1", action="store_true")
    ap.add_argument("--b1-force", action="store_true", help="B1 强制先查工具（≥2 place_info + 1 route）再出方案")
    ap.add_argument("--b1-max", action="store_true", help="B1 最强版：工具 + 自查清单 + 允许自报 unscheduled/violations")
    ap.add_argument("--suite", choices=["smoke", "full"], default="smoke")
    ap.add_argument("--mode", choices=["real"], default="real")
    ap.add_argument("--model", default="deepseek-chat")
    ap.add_argument("--only", default="")
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    if a.mode != "real":
        ap.error("Baselines require live model calls. For offline tests run eval/run_eval.py --mode fixture.")

    if a.model:
        import os
        os.environ["LLM_MODEL"] = a.model
    providers = use_mode(a.mode)
    from travel_agent.config import get_settings
    cfg = get_settings()
    insts = grid(a.suite)
    if a.only:
        want = {x.strip().upper() for x in a.only.split(",") if x.strip()}
        insts = [i for i in insts if i.type in want]
    which = "b1max" if a.b1_max else ("b1force" if a.b1_force else ("b1" if a.b1 else "b0"))
    if a.b1_max:
        run = functools.partial(run_b1, maximal=True)
    elif a.b1_force:
        run = functools.partial(run_b1, force=True)
    else:
        run = run_b1 if a.b1 else run_b0
    stamp = time.strftime("%Y%m%d_%H%M")
    base = Path(a.out) if a.out else ROOT / "results" / f"{which}_{a.suite}_{stamp}"
    base.parent.mkdir(parents=True, exist_ok=True)
    rows = []
    print(f"[{which}] {len(insts)} 条，mode={a.mode}", flush=True)
    with open(base.with_suffix(".jsonl"), "w", encoding="utf-8") as f:
        for i, inst in enumerate(insts, 1):
            row = evaluate(inst, run, mode=a.mode)
            rows.append(row)
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
            f.flush()
            print(f"[{i}/{len(insts)}] {inst.id} hard={row['check']['hard']} silent={row['check']['silent_hard']} "
                  f"{row['elapsed_s']}s {row['error'][:80]}", flush=True)
    out = {"baseline": which, "suite": a.suite, "mode": a.mode, "run_at": time.strftime("%Y-%m-%d %H:%M:%S"),
           "model": f"{cfg.llm_provider}:{cfg.llm_model}", "providers": providers, "summary": summarize(rows), "rows": rows}
    base.with_suffix(".json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(out["summary"], ensure_ascii=False, indent=1))
    print(f"\n结果：{base.with_suffix('.json')}")
    if out["summary"]["errors"]:
        raise SystemExit("Baseline failures recorded. Check the JSONL before comparing systems.")


if __name__ == "__main__":
    main()
