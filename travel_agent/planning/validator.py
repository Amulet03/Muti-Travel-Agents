"""独立的可行性校验器。

与排程器分开实现：只读取行程本身 + 当前全部有效要求 + 重新查询的路程，逐项检查。
严重程度：
- hard     明确违反（时间重叠、超预算、赶不上返程、违反用户硬要求等）
- soft     提醒（需预约但尚未预约、软性要求未满足等）
- unknown  关键信息未知，无法判定——未知不等于通过，单独列出请用户确认
"""
from __future__ import annotations

import math
from datetime import date
from typing import Optional

from travel_agent.memory.requirements import collect_any, collect, diet_items, effective
from travel_agent.models import Itinerary, PlanItem, Requirement, Violation
from travel_agent.providers.hub import DataHub

PARTS = {"morning": (360, 720), "afternoon": (780, 1080), "evening": (1080, 1440), "night": (1260, 1440), "all_day": (0, 1440)}
PART_CN = {"morning": "上午", "afternoon": "下午", "evening": "晚上", "night": "夜间", "all_day": "全天"}
STATION_BUFFER_MIN = 20          # 校验用的最低进站余量（排程器自己用更宽的 30 分钟）
TRANSIT_TOL_MIN = 5              # 路程分钟数的容忍误差：路况实时值与缓存差几分钟不算冲突
RELAXED_MAX_VISITS = 3

# 这些原因不是“排程没排下”，而是地点本身还定位不了：补坐标 / 选定分店后才可能排进去。
# 它们不该把整座城市判成不可行，也不该触发全行程重排。
LOCATION_ISSUE = ("地图中未找到", "位置未知", "无法计算路程", "还没选择分店", "尚未选择分店", "有多家同名店", "没找到位置")


def is_location_issue(reason: Optional[str]) -> bool:
    return any(k in (reason or "") for k in LOCATION_ISSUE)


def _m(s: str) -> int:
    """容忍用户手填的各种时间写法（12：30 / 12点30 / 1230），看不懂时返回 0 而不是让整个流程崩掉。"""
    from travel_agent.planning.common import parse_hm
    v = parse_hm(s)
    return 0 if v is None else v


def validate(itin: Itinerary, reqs: list[Requirement], hub: DataHub, budget: Optional[float] = None,
             return_time: Optional[str] = None, arrive_time: Optional[str] = None, base: Optional[Itinerary] = None,
             today: Optional[str] = None, must_names: Optional[dict[str, str]] = None,
             invalidated: Optional[set[str]] = None, limits=None) -> list[Violation]:
    """must_names: {place_id: 名称}，用户标为必去的地点。base: 上一个已确认版本（检查已完成/锁定项是否被保留）。"""
    V: list[Violation] = []

    def add(code: str, sev: str, msg: str, d: Optional[str] = None, items: Optional[list[PlanItem]] = None, req: Optional[Requirement] = None):
        V.append(Violation(code=code, severity=sev, message=msg, date=d, item_ids=[i.item_id for i in items or []],  # type: ignore[arg-type]
                           req_id=req.req_id if req else None))

    diet = diet_items(reqs)
    scheduled_ids = {it.place_id for _, it in itin.all_items() if it.place_id}
    # 用户明确“这次接受这些地点排不进”的决定：仍然如实写在提醒里，但不再算硬冲突反复拦人
    accepted = {str(n) for r in reqs if r.kind == "accept_unmet" for n in (r.params.get("names") or [])}

    # 逐段重新查询路程前先并发预热：这些路段互不依赖，串行查会让 3 天的行程多等十几秒。
    # 真正的校验逻辑不变，仍然逐段读取（命中缓存）并独立判断。
    pairs = []
    for dp in itin.days:
        prev: Optional[PlanItem] = None
        for it in dp.items:
            if prev is not None and prev.lat is not None and it.lat is not None:
                pairs.append(((prev.lat, prev.lng), (it.lat, it.lng)))
            prev = it
    if pairs:
        route_many = getattr(hub, "route_many", None)
        if route_many:
            route_many(pairs)

    for di, dp in enumerate(itin.days):
        d = dp.date
        wd = date.fromisoformat(d).weekday()
        prev: Optional[PlanItem] = None
        walk_m, walk_est, visits = 0, False, 0
        for it in dp.items:
            if it.invalid_reason:
                add("invalid_item", "hard", f"「{it.name}」已失效：{it.invalid_reason}", d, [it])
            s, e = _m(it.start), _m(it.end)
            if e < s:
                add("time_order", "hard", f"「{it.name}」结束时间早于开始时间", d, [it])
            # 1. 时间重叠 + 交通衔接（路程重新查询，不信任草案里写的数字）
            if prev is not None:
                pe = _m(prev.end)
                if s < pe:
                    add("overlap", "hard", f"「{prev.name}」({prev.start}-{prev.end}) 与「{it.name}」({it.start}-{it.end}) 时间重叠", d, [prev, it])
                elif prev.lat is not None and it.lat is not None:
                    mode = it.transit_from_prev.mode if it.transit_from_prev.mode in ("walk", "taxi") else None
                    tr = hub.route((prev.lat, prev.lng), (it.lat, it.lng), mode)
                    if s - pe < tr.minutes - TRANSIT_TOL_MIN:   # 几分钟的路况估算差不算冲突
                        add("transit_gap", "hard", f"从「{prev.name}」到「{it.name}」需约 {tr.minutes} 分钟，行程只留了 {s - pe} 分钟", d, [prev, it])
            tr0 = it.transit_from_prev
            if tr0.mode == "walk":
                walk_m += tr0.distance_m
                walk_est = walk_est or tr0.basis != "routed"

            if it.kind in ("visit", "meal") and it.place_id:
                visits += it.kind == "visit"
                # 2. 营业时间
                if it.open_time and it.close_time:
                    if s < _m(it.open_time) or e > _m(it.close_time):
                        add("opening_hours", "hard", f"「{it.name}」营业 {it.open_time}-{it.close_time}，安排在 {it.start}-{it.end}", d, [it])
                    elif it.hours_status not in ("confirmed",):
                        add("hours_unverified", "unknown", f"「{it.name}」的营业时间来自{_src(it.hours_status)}，出行前需复核", d, [it])
                else:
                    add("hours_unknown", "unknown", f"「{it.name}」营业时间未知，无法确认 {it.start}-{it.end} 是否开放", d, [it])
                # 3. 预约
                bk = it.booking
                if bk.status == "reserved":
                    if bk.slot_start and (s > _m(bk.slot_end or bk.slot_start) or e < _m(bk.slot_start)):
                        add("booking_slot", "hard", f"「{it.name}」已预约 {bk.slot_start}-{bk.slot_end or ''}，但安排在 {it.start}-{it.end}", d, [it])
                elif bk.status == "cancelled":
                    add("booking_cancelled", "hard", f"「{it.name}」的预约已取消，该安排不可执行", d, [it])
                elif bk.required is True:
                    add("booking_todo", "soft", f"「{it.name}」需要预约，尚未预约（{bk.rule or '规则待查'}）", d, [it])
                elif bk.required is None:
                    add("booking_unknown", "unknown", f"「{it.name}」是否需要预约未知", d, [it])
                # 4. 饮食
                if it.kind == "meal" and diet:
                    info = hub.place_info(_poi_of(hub, it))
                    if "辣" in diet and info.get("spicy") is True:
                        add("diet", "hard", f"「{it.name}」以辣味为主，违反“不吃辣”", d, [it], _first(collect(reqs, "diet_avoid", d)))
                    elif info.get("spicy") is None or (diet - {"辣"}):
                        add("diet_unknown", "unknown", f"「{it.name}」是否能满足饮食禁忌（{'、'.join(sorted(diet))}）未核实", d, [it])
                # 5. 室内要求
                for part in ("morning", "afternoon", "evening", "all_day"):
                    for rq in collect(reqs, "indoor_only", d, part):
                        if (rq.scope_part or "all_day") != part:
                            continue
                        lo, hi = PARTS[part]
                        if min(e, hi) - max(s, lo) > 0:
                            if it.indoor is False:
                                add("indoor", "hard", f"{d[5:]}{PART_CN[part]}要求室内，但「{it.name}」是室外活动", d, [it], rq)
                            elif it.indoor is None:
                                add("indoor_unknown", "unknown", f"{d[5:]}{PART_CN[part]}要求室内，「{it.name}」是否室内未知", d, [it], rq)
            prev = it

        # 6. 每日步行
        lim = effective(reqs, "walking_limit_km", d)
        if lim and lim.params.get("km") is not None:
            km = walk_m / 1000
            if km > float(lim.params["km"]):
                add("walking", "hard", f"{d} 步行约 {km:.1f} 公里{'（直线距离估算，实际更长）' if walk_est else ''}，超过上限 {lim.params['km']} 公里", d, req=lim)
            elif walk_est and km > 0.7 * float(lim.params["km"]):
                add("walking_unknown", "unknown", f"{d} 步行按直线距离估算约 {km:.1f} 公里，接近上限 {lim.params['km']} 公里，实际路程可能超出", d, req=lim)
        # 6b. 路程与交通时间：用户设了上限就按硬性检查；没有设时，明显偏高的给出提醒
        from travel_agent.planning.common import TravelLimits
        from travel_agent.providers.hub import DETOUR
        lim_req = effective(reqs, "travel_limit", d)
        lim = (limits or TravelLimits.from_config()).overridden(lim_req)
        travel_min = sum(it.transit_from_prev.minutes for it in dp.items)
        span = max(1, _m(dp.items[-1].end) - _m(dp.items[0].start)) if dp.items else 1
        share = travel_min / span
        if travel_min > lim.max_daily_travel_min:
            add("travel_daily", "hard" if lim_req else "soft",
                f"{d} 在路上的时间约 {travel_min} 分钟，超过{'你设的' if lim_req else '默认的'}每日上限 {lim.max_daily_travel_min} 分钟",
                d, req=lim_req)
        elif share > lim.max_share:
            add("travel_share", "soft", f"{d} 交通时间占当天 {share:.0%}（{travel_min} 分钟），可考虑减少跨区往返", d)
        for it in dp.items:
            tr = it.transit_from_prev
            if not tr.minutes:
                continue
            km = tr.distance_m * (DETOUR if tr.basis != "routed" else 1) / 1000
            if km > lim.max_leg_km or tr.minutes > lim.max_leg_min:
                add("travel_leg", "hard" if lim_req else "soft",
                    f"从上一站到「{it.name}」约 {km:.0f} 公里、{tr.minutes} 分钟，超过单段上限", d, [it], lim_req)
        rq = effective(reqs, "pace_relaxed", d)
        if rq and visits > RELAXED_MAX_VISITS:
            add("pace", "soft", f"{d} 你希望少走，但当天仍有 {visits} 个景点", d, req=rq)
        # 7. 每天出发/结束时间
        acts = [it for it in dp.items if it.kind in ("visit", "meal")]
        rq = effective(reqs, "day_start_after", d)
        if rq and acts and _m(acts[0].start) - acts[0].transit_from_prev.minutes < _m(rq.params["time"]):
            add("day_start", "hard" if rq.strength == "hard" else "soft", f"{d} 要求 {rq.params['time']} 后出发，但需更早出门", d, [acts[0]], rq)
        rq = effective(reqs, "day_end_before", d)
        if rq and dp.items and _m(dp.items[-1].start) > _m(rq.params["time"]):
            add("day_end", "hard" if rq.strength == "hard" else "soft", f"{d} 要求 {rq.params['time']} 前结束，但回到酒店是 {dp.items[-1].start}", d, [dp.items[-1]], rq)
        # 8. 到达与返程
        if di == 0 and arrive_time and acts and _m(acts[0].start) < _m(arrive_time):
            add("arrive", "hard", f"到达时间是 {arrive_time}，但第一项活动 {acts[0].start} 就开始", d, [acts[0]])
        if di == len(itin.days) - 1 and return_time:
            dep = next((it for it in dp.items if it.kind == "depart"), None)
            if dep is None:
                add("return_missing", "hard", f"最后一天没有安排前往车站（返程 {return_time}）", d)
            else:
                last = acts[-1] if acts else None
                reach = _m(dep.start)
                if last is not None and last.lat is not None and dep.lat is not None:
                    reach = max(reach, _m(last.end) + hub.route((last.lat, last.lng), (dep.lat, dep.lng), "taxi").minutes)
                if reach > _m(return_time) - STATION_BUFFER_MIN:
                    add("return", "hard", f"预计 {reach // 60:02d}:{reach % 60:02d} 才到车站，赶不上 {return_time} 的返程（需至少提前 {STATION_BUFFER_MIN} 分钟）", d, [dep])

    # 9. 预算
    if budget is not None:
        if itin.cost.total > budget:
            msg = f"预计总花费 {itin.cost.total:.0f} 元，超过总预算 {budget:.0f} 元"
            fixed = itin.cost.intercity + itin.cost.hotel   # 城际交通 + 住宿：这两项已知部分排程动不了
            if fixed > budget:
                msg += (f"；其中仅城际交通与住宿的已知最低支出就有 {fixed:.0f} 元，已经超过预算 "
                        f"{fixed - budget:.0f} 元——这不是换安排能解决的，需要提高预算或调整交通/住宿方式")
            add("budget", "hard", msg, req=effective(reqs, "budget_total"))
        if any("未计入" in n for n in itin.cost.notes):
            add("budget_unknown", "unknown", "部分费用未知、未计入总花费：" + "；".join(n for n in itin.cost.notes if "未计入" in n))
    if itin.hotel:
        h = itin.hotel
        for d in [dp.date for dp in itin.days][:-1]:
            lim = effective(reqs, "hotel_price_max", d)
            if not lim:
                continue
            price = h.price_by_date.get(d, h.nightly_price)
            cap = float(lim.params["amount"])
            if price is None:
                add("hotel_price_unknown", "unknown", f"{d} 晚「{h.name}」房价未知，无法确认是否不超过 {cap:.0f} 元", d, req=lim)
            elif price > cap:
                add("hotel_price", "hard", f"{d} 晚「{h.name}」{price:.0f} 元，超过当晚上限 {cap:.0f} 元", d, req=lim)
            elif h.price_status != "confirmed":
                add("hotel_price_unverified", "unknown", f"「{h.name}」{price:.0f} 元/晚不是指定日期的实时房价，预订前需复核", d, req=lim)

    # 10. 必去 / 不去
    for pid, name in (must_names or {}).items():
        if pid not in scheduled_ids:
            why = next((u.reason for u in itin.unscheduled if u.place_id == pid), "")
            if is_location_issue(why):
                add("must_unlocated", "soft",
                    f"必去地点「{name}」还没定位：{why}。补上坐标或选定分店后才能排进行程")
            elif name in accepted:
                add("must_accepted", "soft",
                    f"必去地点「{name}」按你的确认这次不排入（想再排它，可以改回必去或增加天数）")
            else:
                add("must_missing", "hard", f"必去地点「{name}」未能安排" + (f"：{why}" if why else ""))
    # 10a. 已关闭/预约取消的场地不能还留在行程里（21:00 复核与后续调整共用同一事实）
    for d, it in itin.all_items():
        if it.place_id and it.place_id in (invalidated or set()) and it.kind in ("visit", "meal"):
            add("venue_unavailable", "hard", f"「{it.name}」{d[5:]} 已临时关闭或预约取消，这项安排不能执行", d, [it])
    # 10b. “某地点（只）排在某天”与“整天平移”：这是日期归属，不是“排上就算”
    from travel_agent.planning.common import same_place
    for rq in collect_any(reqs, "place_on"):
        name, target = rq.params.get("name"), rq.scope_date
        if not name or not target:
            continue
        hits = [(d, it) for d, it in itin.all_items() if it.place_id and same_place(name, it.name)]
        if not hits:
            if name in accepted:
                add("place_on_accepted", "soft", f"你原要求 {target[5:]} 去「{name}」；你已确认这次不排入它", target, req=rq)
            else:
                add("place_on_missing", "hard", f"你要求 {target[5:]} 去「{name}」，但行程里没有它", target, req=rq)
        else:
            wrong = [(d, it) for d, it in hits if d != target]
            if wrong:
                where = "、".join(sorted({d[5:] for d, _ in wrong}))
                add("place_on_wrong_day", "hard", f"你要求「{name}」安排在 {target[5:]}，但它现在在 {where}",
                    target, [it for _, it in wrong], rq)
    for rq in collect_any(reqs, "day_shift"):
        src, dst = rq.params.get("from_date"), rq.scope_date
        if not src or not dst:
            continue
        left = [it for d, it in itin.all_items() if d == src and it.kind in ("visit", "meal") and it.place_id
                and it.booking.status != "reserved" and not it.locked]
        if left:
            left_ids = {x.place_id for x in left}
            moved = [it for d, it in (base.all_items() if base is not None else []) if d == src
                     and it.kind in ("visit", "meal") and it.place_id and it.place_id not in left_ids]
            names = f"「{'、'.join(x.name for x in left[:3])}」{'等' if len(left) > 3 else ''}"
            if moved:   # 能挪的已经挪过去了，剩下的是目标那天真的放不下：说清楚，不拦着采用
                add("day_shift_partial", "soft",
                    f"已把 {len(moved)} 项换到 {dst[5:]}；{names}在 {dst[5:]} 排不下，仍留在 {src[5:]}（其余安排没动）",
                    src, left, rq)
            else:
                add("day_shift_leftover", "hard",
                    f"你要求把 {src[5:]} 的活动换到 {dst[5:]}，但{names}还在 {src[5:]}，一项都没能挪过去",
                    src, left, rq)
    if return_time is None and itin.days:
        add("return_unknown", "soft",
            f"没填返程时间：最后一天（{itin.days[-1].date}）不会安排去车站，也不会检查是否赶得上返程")
    # “某天不去”只在该日校验；“这次不去”则全程校验
    avoid_reqs = collect_any(reqs, "avoid_place")
    for d, it in itin.all_items():
        for rq in avoid_reqs:
            name = rq.params.get("name")
            if not name or not it.place_id or name not in it.name:
                continue
            if rq.scope in ("day", "segment") and rq.scope_date and rq.scope_date != d:
                continue
            add("avoid", "hard", f"你要求不去「{name}」，但行程里仍有它", d, [it], rq)

    # 11. 已完成/锁定的安排是否被保留
    if base is not None:
        new = {it.item_id: (d, it) for d, it in itin.all_items()}
        for d, old in base.all_items():
            done = old.completed or (today is not None and d < today)
            keep = done or ((old.locked or old.booking.status == "reserved") and not old.invalid_reason)
            if not keep or old.kind in ("hotel", "arrive"):
                continue
            if old.place_id and old.place_id in (invalidated or set()):
                continue   # 场馆关闭/预约取消：该安排已不可执行，移除它不算破坏“保留”
            cur = new.get(old.item_id)
            if cur is None:
                if itin.days and any(x.item_id == old.item_id and x.invalid_reason for _, x in base.all_items()):
                    continue
                add("kept_removed", "hard", f"{'已完成' if done else '已预约/锁定'}的「{old.name}」({d} {old.start}) 被移除了", d, [old])
            elif old.kind == "depart":
                if cur[1].end != old.end:   # 返程只看发车时间；到站时间随前面的安排变化是正常的
                    add("kept_moved", "hard", f"返程时间被改动（{old.end}→{cur[1].end}）", d, [old])
            elif (cur[0], cur[1].start, cur[1].end) != (d, old.start, old.end):
                add("kept_moved", "hard", f"{'已完成' if done else '已预约/锁定'}的「{old.name}」时间被改动（{old.start}→{cur[1].start}）", d, [old])

    # 12. 无法结构化的要求：程序不能判定
    for rq in collect(reqs, "other"):
        add("other_unchecked", "unknown", f"要求“{rq.content}”无法由程序检查，请自行确认", req=rq)
    return V


def _src(status: str) -> str:
    return {"demo": "演示数据", "unverified": "未核实的信息", "historical_hint": "笔记里的历史线索", "estimated": "估算"}.get(status, status)


def _first(xs):
    return xs[0] if xs else None


def _poi_of(hub: DataHub, it: PlanItem):
    from travel_agent.models import POI
    place = hub.store.get_place(it.place_id) if it.place_id else None
    if place is not None and place.poi is not None:
        return place.poi
    return POI(poi_id=it.place_id or "", name=it.name, lat=it.lat or 0.0, lng=it.lng or 0.0) if it.place_id else None


def summarize(violations: list[Violation]) -> dict[str, int]:
    out = {"hard": 0, "soft": 0, "unknown": 0}
    for v in violations:
        out[v.severity] += 1
    return out
