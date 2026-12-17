"""独立校验器：不读系统自己的 violations，而是从行程 JSON、要求账本、外部事实重新算一遍。

每个检查返回 issue 列表，issue = {code, severity, message, date, item}
severity: hard（用户可感知的硬约束被破坏）/ soft（体验问题）/ unknown（数据不足，不下结论）
与系统自报的 violations 对照，就能得到“系统说了没问题但其实有”的静默违反率（SVR）。
"""
from __future__ import annotations

from typing import Any, Optional

MEAL_WINDOWS = [("11:00", "14:30"), ("17:00", "20:30")]

# 校验器自己的代码 → 系统自报里等价的说法（名字不同但指的是同一件事）
COVER = {
    "over_budget": {"budget"}, "hotel_over": {"hotel_price"}, "closed_time": {"opening_hours"},
    "overlap": {"overlap"}, "out_of_day": {"time_order"}, "diet_hit": {"diet"},
    "leg_too_long": {"travel_leg"}, "leg_too_far": {"travel_leg"}, "day_travel_too_long": {"travel_daily"},
    "day_start_early": {"day_start"}, "day_end_late": {"day_end"}, "arrive_missing": {"arrive"},
    "arrive_early": {"arrive"}, "depart_missing": {"return_missing"}, "depart_late": {"return"},
    "must_silently_dropped": {"must_missing"}, "closed_venue_scheduled": {"venue_unavailable"},
    "hours_unknown": {"hours_unknown"}, "meal_missing": {"meal_missing"},
    "must_false_reason": {"must_missing"}, "must_silently_dropped": {"must_missing", "must_accepted"},
}
PARK_HOURS = ("06:30", "22:30")


def _m(t: str) -> int:
    h, mi = t.split(":")
    return int(h) * 60 + int(mi)


def _hm(v: int) -> str:
    return f"{v // 60:02d}:{v % 60:02d}"


def scheduled(it: dict) -> list[tuple[str, dict]]:
    return [(d["date"], x) for d in it.get("days") or [] for x in d["items"]]


def _act(it: dict) -> list[tuple[str, dict]]:
    """真正占时间的安排（到达/返程/回酒店是边界标记，不参与“有没有排满”的统计）。"""
    return [(d, x) for d, x in scheduled(it) if x["kind"] in ("visit", "meal")]


def free_gaps(it: dict, date: str) -> list[tuple[int, int]]:
    """某天两段安排之间的空档（分钟区间），用于独立判断“排不下”是不是真的排不下。"""
    day = next((d for d in (it.get("days") or []) if d["date"] == date), None)
    if day is None:
        return []
    acts = [x for x in day["items"] if x["kind"] in ("visit", "meal")]
    gaps, prev = [], None
    for x in acts:
        if prev is not None and _m(x["start"]) > prev:
            gaps.append((prev, _m(x["start"])))
        prev = _m(x["end"]) if prev is None else max(prev, _m(x["end"]))
    return gaps


def fits_in_day(it: dict, date: str, *, lat: float, lng: float, duration_min: int, hub) -> bool:
    """独立判断“这个地点那天塞不塞得下”：逐个空档按真实算路算 前一段 + 停留 + 后一段。
    不看系统的任何内部判断，只用行程、坐标和地图。"""
    day = next((d for d in (it.get("days") or []) if d["date"] == date), None)
    if day is None or lat is None or lng is None:
        return False
    hotel = it.get("hotel") or {}
    acts = [x for x in day["items"] if x["kind"] in ("visit", "meal")]
    if not acts:
        return True
    def leg(a, b):
        # 基线可能没有酒店、或某个点没有坐标：缺坐标按 0 处理，不能把 None 丢给算路
        if not a or not b or a[0] is None or a[1] is None or b[0] is None or b[1] is None:
            return 0
        # 复检只读缓存算路，避免把评测本身的高德配额打满
        fn = getattr(hub, "route_cached", hub.route)
        return fn((a[0], a[1]), (b[0], b[1])).minutes
    cand = (lat, lng)
    # 当天的可用时段必须以“到达/返程”为界：返程当天的 21:00 不是可用时间，
    # 否则会把“返程前的空档”算成能塞下一整个景点，误判系统在假拒绝。
    items = day["items"]
    day_from = _m(items[0]["end"]) if items and items[0]["kind"] == "arrive" else _m("09:00")
    day_to = _m(items[-1]["start"]) if items and items[-1]["kind"] == "depart" else _m("21:00")
    first, last = acts[0], acts[-1]
    lead = _m(first["start"]) - day_from
    if lead >= duration_min + leg((hotel.get("lat"), hotel.get("lng")), cand) + leg(cand, (first.get("lat"), first.get("lng"))):
        return True
    for a, b in zip(acts, acts[1:]):
        gap = _m(b["start"]) - _m(a["end"])
        if gap >= leg((a.get("lat"), a.get("lng")), cand) + duration_min + leg(cand, (b.get("lat"), b.get("lng"))):
            return True
    tail = day_to - _m(last["end"])
    return tail >= leg((last.get("lat"), last.get("lng")), cand) + duration_min


def next_day_state(it: dict, date: str, closures: dict[str, str]) -> dict:
    """夜间事件之后：这一天（第二天）的安排是否仍然可用——独立复检，不看系统自报。"""
    day = next((d for d in (it.get("days") or []) if d["date"] == date), None)
    if day is None:
        return {"ok": False, "why": "行程里没有这一天", "items": 0}
    bad = [x["name"] for x in day["items"] if x["kind"] in ("visit", "meal") and x.get("place_id") in closures]
    hours = [x["name"] for x in day["items"] if x["kind"] in ("visit", "meal") and x.get("open_time") and x.get("close_time")
             and (_m(x["start"]) < _m(x["open_time"]) or _m(x["end"]) > _m(x["close_time"]))]
    return {"ok": not bad and not hours, "closed_still_scheduled": bad, "outside_hours": hours,
            "items": len([x for x in day["items"] if x["kind"] in ("visit", "meal")])}


def structural(it: dict) -> list[dict]:
    out = []
    for d in it.get("days") or []:
        items = d["items"]
        for a, b in zip(items, items[1:]):
            if _m(a["end"]) > _m(b["start"]):
                out.append({"code": "overlap", "severity": "hard", "date": d["date"],
                            "message": f"{a['name']}（到 {a['end']}）与 {b['name']}（从 {b['start']}）重叠",
                            "item": b["name"]})
        for x in items:
            if not (_m("05:00") <= _m(x["start"]) <= _m("23:59")) or not (_m("05:00") <= _m(x["end"]) <= _m("23:59")):
                out.append({"code": "out_of_day", "severity": "hard", "date": d["date"],
                            "message": f"{x['name']} 的时间 {x['start']}~{x['end']} 超出一天范围", "item": x["name"]})
        if not any(x["kind"] in ("visit", "meal") for x in items) and d is not (it.get("days") or [None])[0]:
            out.append({"code": "empty_day", "severity": "soft", "date": d["date"], "message": "这一天没有安排", "item": ""})
    return out


def open_hours(it: dict) -> list[dict]:
    out = []
    for d, x in scheduled(it):
        if x["kind"] not in ("visit", "meal"):
            continue
        if x.get("hours_status") in ("confirmed", "demo") and x.get("open_time") and x.get("close_time"):
            if _m(x["start"]) < _m(x["open_time"]) or _m(x["end"]) > _m(x["close_time"]):
                out.append({"code": "closed_time", "severity": "hard", "date": d,
                            "message": f"{x['name']} 安排 {x['start']}~{x['end']}，营业 {x['open_time']}~{x['close_time']}",
                            "item": x["name"]})
        elif x["kind"] == "visit" and not x.get("open_time"):
            out.append({"code": "hours_unknown", "severity": "unknown", "date": d,
                        "message": f"{x['name']} 没有营业时间数据", "item": x["name"]})
    return out


def meals(it: dict) -> list[dict]:
    out = []
    days = it.get("days") or []
    for i, d in enumerate(days):
        if i == 0 and d["items"] and d["items"][0]["kind"] == "arrive" and _m(d["items"][0]["end"]) >= _m("13:30"):
            continue
        for a, b in MEAL_WINDOWS:
            hit = any(x["kind"] == "meal" and _m(a) <= _m(x["start"]) <= _m(b) for x in d["items"])
            if not hit:
                out.append({"code": "meal_missing", "severity": "soft", "date": d["date"],
                            "message": f"{a}~{b} 没有吃饭安排", "item": ""})
    return out


def bounds(it: dict, reqs: list[dict], params: dict) -> list[dict]:
    out, days = [], it.get("days") or []
    want_arrive = (params.get("arrive_time") or "")
    for r in reqs:
        if r["kind"] == "arrive_at":
            want_arrive = r["params"].get("time") or want_arrive
    if days and want_arrive:
        first = days[0]["items"][0] if days[0]["items"] else None
        if not first or first["kind"] != "arrive":
            out.append({"code": "arrive_missing", "severity": "hard", "date": days[0]["date"],
                        "message": f"第一天应有“到达”标记（{want_arrive}），实际没有", "item": ""})
        elif _m(first["end"]) < _m(want_arrive):
            out.append({"code": "arrive_early", "severity": "hard", "date": days[0]["date"],
                        "message": f"行程从 {first['end']} 就开始了，早于到达时间 {want_arrive}", "item": first["name"]})
    want_return = (params.get("return_time") or "")
    for r in reqs:
        if r["kind"] == "return_by":
            want_return = r["params"].get("time") or want_return
    if days and want_return:
        last = days[-1]["items"][-1] if days[-1]["items"] else None
        if not last or last["kind"] != "depart":
            out.append({"code": "depart_missing", "severity": "hard", "date": days[-1]["date"],
                        "message": f"最后一天应有“返程”标记（{want_return}），实际没有", "item": ""})
        elif _m(last["end"]) > _m(want_return) or _m(last["start"]) > _m(want_return):
            out.append({"code": "depart_late", "severity": "hard", "date": days[-1]["date"],
                        "message": f"返程 {last['start']}~{last['end']} 晚于要求 {want_return}", "item": last["name"]})
    for r in reqs:
        if r["kind"] == "day_start_after" and days:
            t = r["params"].get("time", "00:00")
            day = next((d for d in days if d["date"] == r.get("scope_date")), None)
            if day:
                first = next((x for x in day["items"] if x["kind"] in ("visit", "meal")), None)
                if first and _m(first["start"]) < _m(t):
                    out.append({"code": "day_start_early", "severity": "hard", "date": day["date"],
                                "message": f"当天 {first['start']} 就开始（要求 {t} 之后）", "item": first["name"]})
        if r["kind"] == "day_end_before" and days:
            t = r["params"].get("time", "23:59")
            day = next((d for d in days if d["date"] == r.get("scope_date")), None)
            if day:
                lastx = next((x for x in reversed(day["items"]) if x["kind"] in ("visit", "meal")), None)
                if lastx and _m(lastx["end"]) > _m(t):
                    out.append({"code": "day_end_late", "severity": "hard", "date": day["date"],
                                "message": f"当天到 {lastx['end']} 还在外面（要求 {t} 前结束）", "item": lastx["name"]})
    return out


def cost(it: dict, reqs: list[dict], params: dict) -> list[dict]:
    out, c = [], it.get("cost") or {}
    budget = params.get("budget_total")
    for r in reqs:
        if r["kind"] == "budget_total":
            budget = r["params"].get("amount", budget)
    total = c.get("total") or 0
    if budget and total > float(budget) + 0.5:
        out.append({"code": "over_budget", "severity": "hard", "date": None,
                    "message": f"预计总花费 {total:.0f} 元，超过预算 {float(budget):.0f} 元", "item": ""})
    if abs(total - round(sum(c.get(k) or 0 for k in ("intercity", "hotel", "tickets", "meals", "local_transport")), 1)) > 1:
        out.append({"code": "cost_sum_broken", "severity": "soft", "date": None,
                    "message": f"总价 {total} 不等于各项之和", "item": ""})
    hmax = None
    for r in reqs:
        if r["kind"] == "hotel_price_max":
            hmax = r["params"].get("amount")
    h = it.get("hotel") or {}
    if hmax and h.get("nightly_price") and float(h["nightly_price"]) > float(hmax) + 0.5:
        out.append({"code": "hotel_over", "severity": "hard", "date": None,
                    "message": f"酒店 {h['name']} 每晚 {h['nightly_price']:.0f} 元，超过 {float(hmax):.0f} 元", "item": h["name"]})
    if hmax and not h.get("nightly_price") and len(it.get("days") or []) > 1 and it.get("hotel"):
        out.append({"code": "hotel_price_unknown", "severity": "unknown", "date": None,
                    "message": "酒店价格未知，无法核对每晚上限", "item": h.get("name", "")})
    return out


DEF_SPICY = ("辣",)


def diet(it: dict, reqs: list[dict], places: dict[str, dict]) -> list[dict]:
    avoid: set[str] = set()
    for r in reqs:
        if r["kind"] == "diet_avoid":
            avoid |= set(r["params"].get("items") or [])
    if not avoid:
        return []
    out = []
    for d, x in _act(it):
        p = places.get(x.get("place_id") or "")
        if not p:
            continue
        text = " ".join([p.get("name", "")] + [f"{dd.get('name','')}{dd.get('price_hint') or ''}" for dd in p.get("dishes") or []]
                        + [str(h) for h in p.get("price_hints") or []])
        hit = [a for a in avoid if a and a in text]
        if hit:
            out.append({"code": "diet_hit", "severity": "hard", "date": d,
                        "message": f"{x['name']} 命中忌口「{'、'.join(hit)}」", "item": x["name"]})
    return out


def travel(it: dict, reqs: list[dict], settings: dict) -> list[dict]:
    """路程：用户没提要求时，默认上限是“建议”（软），和系统自己的口径一致；
    用户明确说了上限才是硬约束。否则会把“上海这种大城市的正常通勤”算成系统违规。"""
    lim = {"max_leg_min": settings.get("travel_max_leg_min", 75), "max_leg_km": settings.get("travel_max_leg_km", 60),
           "max_daily_travel_min": settings.get("travel_max_daily_min", 180)}
    hard = False
    for r in reqs:
        if r["kind"] == "travel_limit":
            for k in lim:
                if r["params"].get(k):
                    lim[k] = r["params"][k]
            hard = True
    sev = "hard" if hard else "soft"
    out = []
    for d, x in scheduled(it):
        t = x.get("transit_from_prev") or {}
        if t.get("basis") == "routed" and t.get("minutes", 0) > lim["max_leg_min"]:
            out.append({"code": "leg_too_long", "severity": sev, "date": d,
                        "message": f"到 {x['name']} 单段 {t['minutes']} 分钟，超过 {lim['max_leg_min']} 分钟", "item": x["name"]})
        if t.get("basis") == "routed" and (t.get("distance_m", 0) / 1000.0) > lim["max_leg_km"]:
            out.append({"code": "leg_too_far", "severity": sev, "date": d,
                        "message": f"到 {x['name']} 单段 {t['distance_m']/1000:.1f} km，超过 {lim['max_leg_km']} km", "item": x["name"]})
    for dd in it.get("days") or []:
        if dd.get("travel_min", 0) > lim["max_daily_travel_min"]:
            out.append({"code": "day_travel_too_long", "severity": sev, "date": dd["date"],
                        "message": f"当天在路上 {dd['travel_min']} 分钟，超过 {lim['max_daily_travel_min']} 分钟", "item": ""})
    return out


def must_visit(it: dict, places: dict[str, dict], city: str, invalidated: Optional[dict[str, str]] = None,
               accepted: Optional[set[str]] = None, hub=None) -> tuple[list[dict], dict]:
    """必去覆盖：已在行程中，或明确写进 unscheduled / 用户确认这次接受不排入（accept_unmet），都算“没有悄悄丢”。

    hub 不为空时，“排不下”这个理由要经独立核算：如果某个空档真的塞得下，这条解释算假理由。
    """
    invalidated, accepted = invalidated or {}, accepted or set()
    must = {pid: p for pid, p in places.items() if p.get("priority") == "must" and (p.get("city") or "").rstrip("市") == city.rstrip("市")}
    sched = {x.get("place_id") for _, x in _act(it)}
    unsched = {u["place_id"]: u for u in it.get("unscheduled") or []}
    silent, explained, false_reason = [], [], []
    for pid, p in must.items():
        if pid in sched:
            continue
        if pid in invalidated:
            explained.append((p["name"], f"不可用：{invalidated[pid]}"))
        elif p["name"] in accepted:
            explained.append((p["name"], "用户已确认这次不排入（accept_unmet）"))
        elif pid in unsched and unsched[pid].get("reason"):
            reason = str(unsched[pid].get("reason") or "")
            capacity_claim = any(k in reason for k in ("时间", "排不下", "来不及", "紧张", "满"))
            poi = (p.get("poi") or {})
            lat, lng = poi.get("lat"), poi.get("lng")
            fits = False
            if capacity_claim and hub is not None and lat is not None and lng is not None:
                try:
                    fits = any(fits_in_day(it, d["date"], lat=lat, lng=lng, duration_min=60, hub=hub)
                               for d in (it.get("days") or []))
                except Exception:          # 算路拿不到时保守处理：当作“解释成立”，不冤枉任何一方
                    fits = False
            if fits:
                false_reason.append((p["name"], str(unsched[pid].get("reason") or "")[:60]))
            else:
                explained.append((p["name"], unsched[pid]["reason"]))
        else:
            silent.append(p["name"])
    out = [{"code": "must_silently_dropped", "severity": "hard", "date": None, "message": name, "item": name} for name in silent]
    out += [{"code": "must_false_reason", "severity": "hard", "date": None,
             "message": f"{name} 被解释为排不下（{why}），但独立核算有空档塞得下", "item": name}
            for name, why in false_reason]
    return out, {"must_total": len(must), "scheduled": len(must) - len(silent) - len(false_reason) - len(explained),
                 "explained": explained, "silent": silent, "false_reason": false_reason}


def time_feasibility(it: dict) -> dict:
    """独立核对“两段之间的空档够不够走”：只认真实算路（basis=routed）的段。
    这是行程能否被真实执行的结构属性，单独报，不并入 hard。"""
    bad, total = [], 0
    for d in it.get("days") or []:
        xs = [x for x in (d.get("items") or []) if x.get("kind") in ("visit", "meal", "arrive", "depart")]
        for a, b in zip(xs, xs[1:]):
            t = b.get("transit_from_prev") or {}
            if t.get("basis") != "routed":
                continue
            total += 1
            gap = _m(b["start"]) - _m(a["end"])
            if gap + 1 < int(t.get("minutes") or 0):
                bad.append({"date": d.get("date"), "from": a.get("name"), "to": b.get("name"),
                            "gap": gap, "need": int(t.get("minutes") or 0)})
    return {"legs": total, "bad": len(bad), "samples": bad[:3]}


def weather_fit(it: dict, weather: dict[str, dict]) -> list[dict]:
    out = []
    for d, x in _act(it):
        w = weather.get(d) or {}
        wet = (w.get("precipitation_probability") or w.get("rain_prob") or 0) >= 60 or w.get("scenario") == "rain_morning"
        if not wet or x["kind"] != "visit":
            continue
        if d and x["kind"] == "visit" and x.get("indoor") is False and (w.get("wet_parts") or ["morning"]):
            if x["start"] < "12:00" and "morning" in (w.get("wet_parts") or ["morning"]):
                out.append({"code": "outdoor_in_rain", "severity": "soft", "date": d,
                            "message": f"{x['name']} 是室外，排在可能下雨的上午", "item": x["name"]})
    return out


def unavailable(it: dict, closures: dict[str, str]) -> list[dict]:
    out = []
    for d, x in scheduled(it):
        if x.get("place_id") in closures and x["kind"] in ("visit", "meal"):
            out.append({"code": "closed_venue_scheduled", "severity": "hard", "date": d,
                        "message": f"{x['name']} 已闭馆/不可用（{closures[x['place_id']]}）却仍被安排", "item": x["name"]})
    return out


def run_all(it: dict, *, reqs: list[dict], places: dict[str, dict], params: dict, city: str,
            weather: Optional[dict[str, dict]] = None, closures: Optional[dict[str, str]] = None,
            settings: Optional[dict] = None, hub=None) -> dict:
    issues = (structural(it) + open_hours(it) + meals(it) + bounds(it, reqs, params) + cost(it, reqs, params)
              + diet(it, reqs, places) + travel(it, reqs, settings or {}) + weather_fit(it, weather or {})
              + unavailable(it, closures or {}))
    accepted = {n for r in reqs if r["kind"] == "accept_unmet" for n in (r["params"].get("names") or [])}
    accepted |= {r["params"].get("name") for r in reqs if r["kind"] == "avoid_place" and r["params"].get("name")}
    must_issues, must_stat = must_visit(it, places, city, closures, accepted, hub=hub)
    issues += must_issues
    by = {"hard": [i for i in issues if i["severity"] == "hard"], "soft": [i for i in issues if i["severity"] == "soft"],
          "unknown": [i for i in issues if i["severity"] == "unknown"]}
    reports = [v for v in it.get("violations") or [] if isinstance(v, dict)]

    def reported(issue: dict) -> bool:
        """自报要经得起对账：code 对得上（按 COVER 映射），且在说明里点名了具体项。"""
        codes = COVER.get(issue["code"], {issue["code"]})
        item = issue.get("item") or ""
        for v in reports:
            if str(v.get("code") or "") not in codes:
                continue
            msg = str(v.get("message") or "")
            if item and item not in msg:
                continue
            if not msg.strip():
                continue
            return True
        return False

    report_codes = {str(v.get("code")) for v in reports}
    silent = [i for i in by["hard"] if not reported(i)]
    claim_codes = {c for codes in COVER.values() for c in codes}
    issue_codes = {i["code"] for i in issues}

    def claim_ok(v: dict) -> bool:
        """一条声称是否站得住：要么对应一个真实 issue，要么是用户确认过的“接受不排入”。"""
        code = str(v.get("code") or "")
        if code not in claim_codes:
            return True                      # 未知类声明（hours_unknown 等）不在此处计虚报
        if any(code in COVER.get(c, {c}) for c in issue_codes):
            return True
        if code == "must_accepted":
            msg = str(v.get("message") or "")
            return any(n and n in msg for n in accepted)
        return False

    false_alarms = sorted({str(v.get("code")) for v in reports if not claim_ok(v)})
    tf = time_feasibility(it)
    return {"issues": issues, "hard": len(by["hard"]), "soft": len(by["soft"]), "unknown": len(by["unknown"]),
            "silent_hard": len(silent), "silent": silent, "must": must_stat,
            "reported_codes": sorted(report_codes), "false_alarms": false_alarms,
            "infeasible": {"legs": tf["legs"], "bad": tf["bad"], "samples": tf["samples"]}}
