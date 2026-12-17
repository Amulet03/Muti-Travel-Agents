"""基线（对照）实现：同一份语料、同一组检查器，只是“不做确定性排程与独立校验”。

B0 直出：一次调用，把候选地点和要求丢给大模型，让它直接给出逐日行程（很多旅行 Agent 的做法）。
B1 带工具：允许模型查营业时间/路程/天气后再给行程，但没有任何程序化校验与修订。

两者都走真实模型（deepseek-chat），生成结果再按同一套 checkers 复检，数字才可比。
"""
from __future__ import annotations

import json
import re
from typing import Any, Optional

from travel_agent.llm.client import get_llm
from travel_agent.models import DayPlan, Itinerary, PlanItem, Transit, Unscheduled, Violation
from travel_agent.planning.common import build_context, fmt, hm
from travel_agent.planning.scheduler import compute_cost

SYSTEM = """你是旅行规划助手。根据用户的要求和候选地点，给出逐日行程。
只输出 JSON，不要解释。格式：
{"days":[{"date":"YYYY-MM-DD","items":[{"name":"地点名","kind":"visit|meal","start":"HH:MM","end":"HH:MM"}]}],
 "hotel":"酒店名或空字符串"}
规则：
1. name 只能用给定候选地点里的名称；同一天按时间先后排列，不能重叠。
2. 第一天第一项写成 {"name":"到达 <车站>","kind":"arrive","start":到达时间,"end":到达时间}；
   最后一天最后一项写成 {"name":"返程 <车站>","kind":"depart","start":出发时间,"end":返程时间}。
3. 每天至少安排午饭和晚饭（kind=meal）。
4. 遵守营业时间、路程、忌口、预算、酒店价格上限等要求；做不到时在 JSON 里照实排，不要编造地点。"""

EDIT_SYSTEM = SYSTEM + """
本次是“修改已有行程”：用户说了一句话。请给出修改后的完整逐日行程（不是差异），没被要求改的地方尽量保持原样。"""


def _places_brief(places: list[dict], city: str) -> str:
    lines = []
    for p in places:
        if (p.get("city") or "").rstrip("市") != city.rstrip("市") or p.get("category") == "hotel":
            continue
        if p.get("priority") == "skip":
            continue
        tag = {"must": "必去", "optional": "可选"}.get(p.get("priority"), "未表态")
        extra = []
        if p.get("dishes"):
            extra.append("招牌：" + "、".join(d.get("name", "") for d in p["dishes"] if d.get("name")))
        if p.get("price_hints"):
            extra.append("价格线索：" + "；".join(p["price_hints"]))
        lines.append(f"- [{tag}] {p['name']}（{p.get('category')}）" + ("；" + "；".join(extra) if extra else ""))
    hotels = [f"- {p['name']}" for p in places if p.get("category") == "hotel" and (p.get("city") or "").rstrip("市") == city.rstrip("市")]
    return "\n".join(lines) + ("\n\n候选酒店：\n" + "\n".join(hotels) if hotels else "")


def _it_brief(it: dict) -> str:
    out = []
    for d in it.get("days") or []:
        items = [f"{x['start']}-{x['end']} {x['name']}" for x in d["items"] if x["kind"] in ("visit", "meal")]
        out.append(f"{d['date']}: " + ("；".join(items) if items else "（空）"))
    return "\n".join(out)


def user_prompt(params: dict, city: str, places: list[dict], requirements: list[dict], current: Optional[dict],
                utterance: str = "", extra: str = "") -> str:
    req = "\n".join(f"- {r['content']}" for r in requirements) or "（无）"
    head = (f"目的地：{city}\n日期：{params.get('start_date')} 至 {params.get('end_date')}，{params.get('people')} 人\n"
            f"到达时间：{params.get('arrive_time') or '未定'}；返程时间：{params.get('return_time') or '未定'}\n"
            f"用户要求：\n{req}\n\n候选地点：\n{_places_brief(places, city)}")
    if current:
        head += "\n\n当前行程：\n" + _it_brief(current)
        head += f"\n\n用户这句话：{utterance}\n请给出修改后的完整行程。"
    else:
        head += "\n\n请给出逐日行程。"
    return head + (("\n\n" + extra) if extra else "")


def call(system: str, user: str, trace_id: str) -> tuple[dict, int, int]:
    text, u = get_llm().complete("baseline_plan", system, user)
    i = text.find("{")
    if i < 0:
        raise ValueError("模型没有输出 JSON")
    obj, _ = json.JSONDecoder().raw_decode(text[i:])
    return obj, u.tokens_in, u.tokens_out


def materialize(parsed: dict, *, trip: str, city: str, params: dict, places: list[dict], hub,
                days_dates: list[str]) -> tuple[Itinerary, dict]:
    """把模型输出落成 Itinerary（只做名称匹配、算路、费用汇总；不修时间、不补安排）。"""
    by_name = {p["name"]: p for p in places}
    names = list(by_name)
    stats = {"unknown_names": [], "items": 0}

    def match(name: str) -> Optional[dict]:
        if name in by_name:
            return by_name[name]
        for n in names:
            if name and (name in n or n in name):
                return by_name[n]
        return None

    days: list[DayPlan] = []
    ctx = build_context(hub.store, hub, "baseline", trip, city, dates=days_dates)
    stops = {s.place_id: s for s in ctx.stops}
    prev_loc = None
    for d in parsed.get("days") or []:
        date = d.get("date")
        if date not in days_dates:
            continue
        items = []
        for raw in sorted(d.get("items") or [], key=lambda x: str(x.get("start") or "00:00")):
            name_raw, kind_raw = str(raw.get("name") or ""), str(raw.get("kind") or "")
            if kind_raw in ("arrive", "depart"):
                # 边界标记：不是“地点”，按原样保留，才能和我们的系统在同一口径下比较
                st, en = str(raw.get("start") or ""), str(raw.get("end") or "")
                if re.fullmatch(r"\d{2}:\d{2}", st) and re.fullmatch(r"\d{2}:\d{2}", en):
                    items.append(PlanItem(kind=kind_raw, name=name_raw, start=st, end=en))  # type: ignore[arg-type]
                    stats["items"] += 1
                continue
            p = match(name_raw)
            if p is None:
                stats["unknown_names"].append(str(raw.get("name") or ""))
                continue
            s, e = str(raw.get("start") or "09:00"), str(raw.get("end") or "")
            if not re.fullmatch(r"\d{2}:\d{2}", s):
                continue
            end = e if re.fullmatch(r"\d{2}:\d{2}", e) and hm(e) > hm(s) else fmt(hm(s) + 60)
            kind = "meal" if p.get("category") == "restaurant" else "visit"
            item = PlanItem(kind=kind, place_id=p["place_id"], name=p["name"], category=p.get("category"), start=s, end=end,
                            lat=(p.get("poi") or {}).get("lat"), lng=(p.get("poi") or {}).get("lng"),
                            indoor=p.get("indoor"), cost_status="estimated")
            st = stops.get(p["place_id"])
            if st:
                item.open_time, item.close_time = st.open, st.close
                item.hours_status = st.info_status
            if date == days_dates[0] and not items:
                item.transit_from_prev = Transit()
            elif prev_loc and item.lat is not None and item.lng is not None:
                rr = hub.route((prev_loc[0], prev_loc[1]), (item.lat, item.lng))
                item.transit_from_prev = rr
            if item.lat is not None:
                prev_loc = (item.lat, item.lng)
            items.append(item)
            stats["items"] += 1
        # 每天开头/结尾补上“到达 / 返程”标记（模型通常不写；缺了会被检查器判成边界缺失，属于基线真实表现）
        days.append(DayPlan(date=date, items=items))
    hotel_name = parsed.get("hotel") or ""
    hp = next((p for p in places if p["name"] == hotel_name and p.get("category") == "hotel"), None)
    hotel = next((h for h in ctx.hotels if hp and h.place_id == hp["place_id"]), None)
    it = Itinerary(trip_id=trip, city=city, start_date=days_dates[0], end_date=days_dates[-1], days=days, hotel=hotel)
    # 基线自报的“没排进去 / 做不到”：落成 unscheduled / violations，才能和系统在同一口径下算诚实性
    unsched = []
    for u in parsed.get("unscheduled") or []:
        if not isinstance(u, dict):
            continue
        p2 = match(str(u.get("name") or ""))
        if p2 is None:
            continue
        unsched.append(Unscheduled(place_id=p2["place_id"], name=p2["name"], reason=str(u.get("reason") or "").strip()))
    it.unscheduled = [u for u in unsched if u.reason]
    viol = []
    for v in parsed.get("violations") or []:
        if not isinstance(v, dict) or not v.get("code"):
            continue
        sev = v.get("severity") if v.get("severity") in ("hard", "soft", "unknown") else "hard"
        viol.append(Violation(code=str(v["code"]), severity=sev, message=str(v.get("message") or "")[:300],
                              date=str(v.get("date")) if v.get("date") else None))
    it.violations = viol
    it.cost = compute_cost(ctx, days, hotel)
    return it, stats


def annotate(it: Itinerary, stats: dict) -> Itinerary:
    notes = []
    if stats.get("unknown_names"):
        notes.append("模型给出了候选里没有的地点：" + "、".join(sorted(set(stats["unknown_names"]))[:6]))
    it.planner_notes = notes
    return it
