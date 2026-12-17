"""Python 启发式排程器（时间、路程、费用都由程序计算，不交给大模型）。

做法（可解释的贪心插入）：
1. 先放固定项：已完成的活动、仍有效的预约/锁定项（时间不动）。
2. 每天预留午餐/晚餐占位，保证有吃饭时间。
3. 按 必去 → 可选 的顺序，把每个地点试插到每一天的每个位置，模拟整天时间线
   （交通耗时、营业窗口、停留时长、用餐时段、返程/回酒店期限、室内要求），
   选“增加的路程+等待”最小的可行位置；餐厅替换对应餐段的占位。
4. 放不进去的地点记录原因，不硬塞。
5. 对少量候选酒店各排一遍，综合 房价是否合规、必去是否排上、接驳耗时 选择。
6. 超出总预算时，按费用从高到低移除可选项并说明原因。

这是启发式：排不出来只代表“没有找到满足条件的安排”，不代表数学上无解。
"""
from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass, field
from typing import Optional

from travel_agent.memory.requirements import diet_items, effective
from travel_agent.models import (Booking, CostSummary, DayPlan, HotelChoice, Itinerary, PlanItem, Transit, Unscheduled)
from travel_agent.planning.common import (DEFAULT_DAY_END, DEFAULT_DAY_START, MEAL_CN, MEAL_WINDOWS, PART_CN, PARTS,
                                          PLACEHOLDER_MEAL_COST, RELAXED_DAY_END, RELAXED_MAX_VISITS, RELAXED_WALK_M,
                                          STATION_BUFFER_MIN, STATION_EXIT_MIN, UNKNOWN_MEAL_COST, PlanContext, Stop, fmt, hm, overlaps)
from travel_agent.providers.hub import DETOUR

WD_CN = "一二三四五六日"
SOFT_PIN_SLACK = 20      # 钉住的原有安排最多顺延多少分钟（路况误差），超过才算冲突
INTENSIVE_MAX_DAILY_TRAVEL = 300   # 用户明确要求“这天更充实”时，当天车上时间的放宽上限
MIN_MEAL_MIN = 45                  # 就近换店后，一餐最短保留 45 分钟；再短就不算一顿饭了
FILL_W_LOAD = 60.0                 # 插入时按“当天负载率”加惩罚：已经排满的日子不再优先吸收新地点
FILL_W_STOP = 5.0                  # 再加上每个已排地点的固定惩罚，避免两天的负载都低时全堆在第一天


@dataclass
class Leg:
    stop: Stop
    start: int
    end: int
    transit: Transit


@dataclass
class Sim:
    ok: bool
    reason: str = ""
    legs: list[Leg] = field(default_factory=list)
    end_transit: Transit = field(default_factory=Transit)
    end_arrive: int = 0
    score: float = 0.0
    walk_m: int = 0
    travel_min: int = 0
    notes: list[tuple[str, str]] = field(default_factory=list)   # (place_id, 说明)


@dataclass
class DayFrame:
    date: str
    index: int
    start_loc: Optional[tuple[float, float]]
    t0: int
    end_loc: Optional[tuple[float, float]]
    deadline: int
    end_kind: str      # hotel | depart | none
    relaxed: bool
    start_kind: str    # arrive | hotel


def day_frame(ctx: PlanContext, di: int, hotel: Optional[HotelChoice]) -> DayFrame:
    d = ctx.dates[di]
    hotel_loc = (hotel.lat, hotel.lng) if hotel else None
    station_loc = (ctx.station.lat, ctx.station.lng) if ctx.station else None
    relaxed = effective(ctx.reqs, "pace_relaxed", d) is not None
    start_loc, t0, start_kind = hotel_loc, DEFAULT_DAY_START, "hotel"
    if di == 0 and ctx.arrive_time:
        start_loc, t0, start_kind = station_loc or hotel_loc, hm(ctx.arrive_time) + STATION_EXIT_MIN, "arrive"
    r = effective(ctx.reqs, "day_start_after", d)
    if r and r.params.get("time"):
        t0 = max(t0, hm(r.params["time"]))
    end_loc, deadline, end_kind = hotel_loc, (RELAXED_DAY_END if relaxed else DEFAULT_DAY_END), "hotel" if hotel else "none"
    r = effective(ctx.reqs, "day_end_before", d)
    if r and r.params.get("time"):
        deadline = min(deadline, hm(r.params["time"]))
    if di == len(ctx.dates) - 1 and ctx.return_time:
        end_loc, deadline, end_kind = station_loc or hotel_loc, hm(ctx.return_time) - STATION_BUFFER_MIN, "depart"
    return DayFrame(d, di, start_loc, t0, end_loc, deadline, end_kind, relaxed, start_kind)


def _route(ctx: PlanContext, a, b, relaxed: bool, force_taxi: bool = False) -> Transit:
    if a is None or b is None:
        return Transit()
    tr = ctx.hub.route(a, b)
    if tr.mode == "walk" and (force_taxi or (relaxed and tr.distance_m * (DETOUR if tr.basis != "routed" else 1) > RELAXED_WALK_M)):
        tr = ctx.hub.route(a, b, "taxi")
    return tr


def _leg_km(tr: Transit) -> float:
    from travel_agent.providers.hub import DETOUR
    return tr.distance_m * (DETOUR if tr.basis != "routed" else 1) / 1000


def _travel_cap(ctx: PlanContext, fr: DayFrame) -> int:
    """当天车上时间的上限。用户明确说“这天想更充实”时可以放宽**默认**上限；
    但用户自己设过硬性上限（如“每天路上不超过2小时”）时不能悄悄放宽，否则排出来的东西必然被校验器判冲突。"""
    if fr.date in getattr(ctx, "full_days", ()) and not getattr(ctx, "travel_limit_user", False):
        return INTENSIVE_MAX_DAILY_TRAVEL
    return ctx.limits.max_daily_travel_min


def simulate(ctx: PlanContext, fr: DayFrame, seq: list[Stop], taxi_legs: frozenset[int] = frozenset(),
             new_stop: Optional[Stop] = None) -> Sim:
    """模拟一天的时间线。任何一处不满足都返回不可行及原因。"""
    sim = Sim(ok=True)
    loc, t = fr.start_loc, fr.t0
    wd = ctx.weekday(fr.date)
    used_slots: set[str] = set()
    visits = 0
    prev_stop: Optional[Stop] = None
    lim = ctx.limits
    for i, s in enumerate(seq):
        fixed = s.fixed_start is not None
        if not fixed and wd in s.closed_weekdays:
            return Sim(False, f"{s.name} 周{WD_CN[wd]}闭馆")
        here = (s.lat, s.lng) if s.lat is not None else loc
        tr = Transit() if s.placeholder else _route(ctx, loc, here, fr.relaxed, i in taxi_legs)
        arr = t + tr.minutes
        dur = s.duration_min
        is_meal = s.placeholder or s.category == "restaurant"
        # 从原行程“钉住”的地点（source_item）只是保持原有顺序，不是硬性时刻：
        # 路况估算差几分钟不该变成“行程冲突”，让它在用餐时段内自己浮动即可。
        soft_pin = s.source_item is not None
        if fixed and soft_pin and is_meal:
            fixed = False
        if fixed:
            if arr > s.fixed_start:
                late = arr - s.fixed_start
                if soft_pin and late <= SOFT_PIN_SLACK:
                    start = arr
                else:
                    return Sim(False, f"会赶不上已固定的安排「{s.name}」({fmt(s.fixed_start)})")
            else:
                start = s.fixed_start
        else:
            lo, hi = arr, 24 * 60
            if is_meal:
                slot = s.meal_slot or ("lunch" if arr <= MEAL_WINDOWS["lunch"][1] else "dinner")
                lo, hi = max(lo, MEAL_WINDOWS[slot][0]), min(hi, MEAL_WINDOWS[slot][1])
            if s.open:
                lo = max(lo, hm(s.open))
            if s.close:
                hi = min(hi, hm(s.close) - dur)
            if lo > hi:
                return Sim(False, f"{s.name} 在{'用餐时段/' if is_meal else ''}营业时间内放不下")
            start = lo
        end = start + dur
        if is_meal:
            slot = "lunch" if start < 15 * 60 else "dinner"
            if slot in used_slots:
                return Sim(False, f"当天{MEAL_CN[slot]}已有安排")
            used_slots.add(slot)
        else:
            visits += 1
        if not fixed and not s.placeholder and s.indoor is not True:
            for part, why in ctx.blocks.get(fr.date, {}).items():
                if overlaps(start, end, *PARTS[part]):
                    kind = "室外活动" if s.indoor is False else "不确定是否室内"
                    return Sim(False, f"{fr.date[5:]}{PART_CN[part]}需安排室内（{why}），{s.name} 是{kind}")
        # 路程上限：单段太远的可选地点不排；必去地点照排，但明确标注并加代价
        if not fixed and not s.placeholder and tr.minutes:
            km = _leg_km(tr)
            if tr.minutes > lim.max_leg_min or km > lim.max_leg_km:
                if s.priority != "must":
                    return Sim(False, f"「{s.name}」单程约 {km:.0f} 公里、{tr.minutes} 分钟，超过单段路程上限（{lim.max_leg_min} 分钟/约 {lim.max_leg_km:.0f} 公里）")
                sim.score += 35
                sim.notes.append((s.place_id, f"单程约 {km:.0f} 公里、{tr.minutes} 分钟，超过默认路程上限；按你的必去要求仍安排了"))
        sim.travel_min += tr.minutes
        if new_stop is not None and not fixed and not s.placeholder and sim.travel_min > _travel_cap(ctx, fr):
            return Sim(False, f"当天在路上的时间会超过 {_travel_cap(ctx, fr)} 分钟")
        if prev_stop is not None and (prev_stop.far or s.far):
            if prev_stop.far != s.far:
                sim.score += 50          # 市区与远郊之间来回折返
            elif prev_stop.area and prev_stop.area == s.area:
                sim.score -= 8           # 同一片区连排
        wait = max(0, start - arr)
        sim.score += tr.minutes + (0 if s.placeholder else 0.3 * wait)
        if s.pref_part == "evening" and start < 16 * 60:
            sim.score += 45
        if s.pref_part == "morning" and start >= 12 * 60:
            sim.score += 45
        if tr.mode == "walk":
            sim.walk_m += tr.distance_m
        sim.legs.append(Leg(s, start, end, tr))
        t, loc, prev_stop = end, here, s
    if fr.relaxed and visits > RELAXED_MAX_VISITS:
        return Sim(False, "当天要求少走/轻松，已限制景点数量")
    tr = _route(ctx, loc, fr.end_loc, fr.relaxed, len(seq) in taxi_legs)
    sim.end_transit, sim.end_arrive = tr, t + tr.minutes
    sim.travel_min += tr.minutes
    if new_stop is not None and sim.travel_min > _travel_cap(ctx, fr):
        return Sim(False, f"当天在路上的时间会超过 {_travel_cap(ctx, fr)} 分钟")
    if tr.mode == "walk":
        sim.walk_m += tr.distance_m
    if sim.end_arrive > fr.deadline:
        what = "赶到车站" if fr.end_kind == "depart" else "回到酒店"
        return Sim(False, f"来不及在 {fmt(fr.deadline)} 前{what}")
    sim.score += tr.minutes
    return sim


def _placeholder(d: str, slot: str) -> Stop:
    return Stop(place_id=f"meal_{d}_{slot}", name=f"{MEAL_CN[slot]}（就近自行安排）", category="restaurant", duration_min=60,
                duration_known=True, placeholder=True, meal_slot=slot, indoor=True, priority="optional")


def _initial_seq(ctx: PlanContext, fr: DayFrame, pinned: list[Stop]) -> list[Stop]:
    seq = sorted(pinned, key=lambda s: s.fixed_start if s.fixed_start is not None else (s.order_hint or 0))
    taken = set()
    for s in seq:
        if s.category == "restaurant" or (s.source_item and s.source_item.kind == "meal"):
            at = s.fixed_start if s.fixed_start is not None else (s.order_hint or 0)
            taken.add("lunch" if at < 15 * 60 else "dinner")
    want = []
    if "lunch" not in taken and fr.t0 <= 13 * 60 and fr.deadline >= 12 * 60 + 60:
        want.append("lunch")
    if "dinner" not in taken and fr.t0 <= 19 * 60 + 30 and fr.deadline >= 19 * 60 + 30:   # 傍晚就要返程的日子不强留晚餐时段
        want.append("dinner")
    for slot in want:
        ph = _placeholder(fr.date, slot)
        best = None
        for pos in range(len(seq) + 1):
            trial = seq[:pos] + [ph] + seq[pos:]
            sm = simulate(ctx, fr, trial)
            if sm.ok and (best is None or sm.score < best[0]):
                best = (sm.score, trial)
        if best:
            seq = best[1]
    return seq


def _try_insert(ctx: PlanContext, fr: DayFrame, seq: list[Stop], s: Stop, base_score: float) -> tuple[Optional[list[Stop]], float, list[str]]:
    """把 s 插到当天的某个位置；返回 (最可行的顺序, 相对代价, 不可行原因列表)。"""
    best, best_delta, reasons = None, math.inf, []
    variants: list[tuple[list[Stop], Stop]] = []
    if s.category == "restaurant":
        for i, x in enumerate(seq):
            if x.placeholder:
                variants.append((seq[:i] + seq[i + 1:], s.model_copy(update={"meal_slot": x.meal_slot})))
        if not variants:
            return None, math.inf, ["当天两餐都已有安排"]
    else:
        variants.append((seq, s))
    for rest, cand in variants:
        for pos in range(len(rest) + 1):
            trial = rest[:pos] + [cand] + rest[pos:]
            sm = simulate(ctx, fr, trial, new_stop=cand)
            if sm.ok:
                if sm.score - base_score < best_delta:
                    best, best_delta = trial, sm.score - base_score
            else:
                reasons.append(sm.reason)
    return best, best_delta, reasons


def _insert_must_over_meals(ctx: PlanContext, frames, seqs, open_dates, s: Stop):
    """必去地点优先于“预留的吃饭时间”：先去掉当天的占位餐把必去排进去，再把放得回去的占位餐放回去；
    放不回去的那一餐在该地点上注明“需路上简餐”。只动占位餐，不动具体餐厅和固定项。"""
    best = None
    for d in open_dates:
        phs = [x for x in seqs[d] if x.placeholder]
        if not phs:
            continue
        slim = [x for x in seqs[d] if not x.placeholder]
        trial, delta, _ = _try_insert(ctx, frames[d], slim, s, 0.0)
        if trial is None:
            continue
        lost = []
        for ph in phs:
            opt = None
            for pos in range(len(trial) + 1):
                t2 = trial[:pos] + [ph] + trial[pos:]
                sm = simulate(ctx, frames[d], t2)
                if sm.ok and (opt is None or sm.score < opt[0]):
                    opt = (sm.score, t2)
            if opt:
                trial = opt[1]
            else:
                lost.append(MEAL_CN[ph.meal_slot or "lunch"])
        if lost:
            i = trial.index(s)
            trial[i] = s.model_copy(update={"notes": s.notes + [f"为了排进这个必去地点，当天没有预留{'、'.join(lost)}时间，请在路上简餐"]})
        if best is None or len(lost) < best[3]:
            best = (d, delta, trial, len(lost))
    return best[:3] if best else None


def _stop_cost(ctx: PlanContext, s: Stop) -> tuple[float, str]:
    if s.source_item is not None:
        return s.source_item.cost, s.source_item.cost_status
    if s.placeholder:
        return PLACEHOLDER_MEAL_COST * ctx.people, "estimated"
    if s.category == "restaurant":
        return ((s.avg_meal_cost, s.info_status) if s.avg_meal_cost is not None else (UNKNOWN_MEAL_COST, "estimated"))[0] * ctx.people, \
               (s.info_status if s.avg_meal_cost is not None else "estimated")
    if s.ticket is None:
        return 0.0, "unverified"
    return s.ticket * ctx.people, s.info_status


BUS_FARE = 2.0        # 公交/地铁起步价（元/人次），短途按一次计
BUS_FARE_FAR = 4.0    # 超过 12 公里按一次换乘/较长线路计


def _taxi_cost(tr: Transit, people: int) -> float:
    """一段行程的市内交通费（所有乘客合计）。打车按起步价+里程；公交/地铁按票价起步价估算；步行不计。"""
    if tr.mode == "walk" or tr.mode == "none":
        return 0.0
    km = tr.distance_m * (DETOUR if tr.basis != "routed" else 1) / 1000
    if tr.mode == "transit":
        return round((BUS_FARE if km <= 12 else BUS_FARE_FAR) * people, 1)
    return round((8 + 2.2 * km) * math.ceil(people / 4), 1)


def _to_item(ctx: PlanContext, d: str, leg: Leg) -> PlanItem:
    s = leg.stop
    if s.source_item is not None:  # 固定项：原样保留，只更新到达它的交通与模拟出的时刻（路况差几分钟时顺延）
        return s.source_item.model_copy(update={"transit_from_prev": leg.transit,
                                                "start": fmt(leg.start), "end": fmt(leg.end)})
    cost, cstat = _stop_cost(ctx, s)
    bk = s.booking or {}
    notes = list(s.notes)
    if s.placeholder:
        notes.append("未指定餐厅，费用为估算")
    return PlanItem(
        item_id=s.place_id if s.placeholder else f"it_{s.place_id}", kind="meal" if (s.placeholder or s.category == "restaurant") else "visit",
        place_id=None if s.placeholder else s.place_id, name=s.name, category=None if s.placeholder else s.category,  # type: ignore[arg-type]
        start=fmt(leg.start), end=fmt(leg.end), lat=s.lat, lng=s.lng, indoor=s.indoor, cost=cost, cost_status=cstat,  # type: ignore[arg-type]
        transit_from_prev=leg.transit, open_time=s.open, close_time=s.close,
        hours_status="confirmed" if s.placeholder else (s.info_status if (s.open and s.close) else "unverified"),  # type: ignore[arg-type]
        booking=Booking(required=bk.get("required") if bk else (False if s.placeholder else None), entry_url="", rule=(bk.get("rule") or "") + (
            f"｜入口：{bk['entry']}" if bk.get("entry") and bk.get("required") else ""), rule_status=s.info_status if bk else "unverified"),  # type: ignore[arg-type]
        notes=notes)


def _fill_penalty(sim: Sim, fr: DayFrame) -> float:
    """当天已经排了多少东西（按负载率算）：抵消“越挤越便宜”的贪心效应，让地点在各天之间摊开。
    用负载率而不是绝对分钟数，出发/返程日窗口短，同样的安排本来就更满，不该再往里塞。"""
    if not sim.ok:
        return 0.0
    active = sum(max(0, leg.end - leg.start) for leg in sim.legs)
    span = max(60, fr.deadline - fr.t0)
    load = min(1.0, (active + sim.travel_min) / span)
    stops = sum(1 for leg in sim.legs if not leg.stop.placeholder and leg.stop.category != "hotel")
    return FILL_W_LOAD * load + FILL_W_STOP * stops


def _build_days(ctx: PlanContext, hotel: Optional[HotelChoice], pinned: dict[str, list[Stop]], frozen: dict[str, DayPlan]):
    frames = {d: day_frame(ctx, i, hotel) for i, d in enumerate(ctx.dates)}
    open_dates = [d for d in ctx.dates if d not in frozen]
    seqs = {d: _initial_seq(ctx, frames[d], pinned.get(d, [])) for d in open_dates}
    used = {it.place_id for dp in frozen.values() for it in dp.items if it.place_id} | \
           {s.place_id for ss in pinned.values() for s in ss}
    added: dict[str, int] = {}       # 这一天这一轮新加了几项（用于“再加一个”的配额）
    diet = diet_items(ctx.reqs)
    unscheduled: list[Unscheduled] = [Unscheduled(place_id=p, name=n, reason=why) for p, n, why in ctx.excluded]
    pool = [s for s in ctx.stops if s.place_id not in used]
    order = sorted(pool, key=lambda s: (0 if s.priority == "must" else 1, 0 if s.place_id in ctx.prefer else 1,
                                        0 if s.category != "restaurant" else 1, s.area,
                                        ctx.prefer.get(s.place_id, ("", 0))))
    for s in order:
        if s.category == "restaurant" and s.spicy is True and ("辣" in diet):
            unscheduled.append(Unscheduled(place_id=s.place_id, name=s.name, priority=s.priority, reason="以辣味为主，与“不吃辣”的要求冲突"))  # type: ignore[arg-type]
            continue
        best, reasons = None, []
        # “把 X 换到第二天”：这一天是硬性归属，别的时间不再考虑
        forced = ctx.place_only_ids.get(s.place_id) or ctx.place_only.get(s.name)
        if forced:
            days_here = [d for d in open_dates if d == forced]
            if not days_here:
                unscheduled.append(Unscheduled(place_id=s.place_id, name=s.name, priority=s.priority,
                                               reason=f"你要求把它安排在 {forced}，那天不在这次调整的日期里"))
                continue
        else:
            # “某天不去这里”只挡那一天；“第二天去吃凤临阁”则优先排到那天
            if s.name in ctx.avoid_on:
                days_here = [d for d in open_dates if d not in ctx.avoid_on[s.name]] or open_dates
            else:
                days_here = list(open_dates)
            # 重建某一天时，原有安排不要漂到别的日期（只在那一天内重排时刻）
            if s.place_id in ctx.stay_on:
                days_here = [d for d in days_here if d == ctx.stay_on[s.place_id]]
            # “第二天再多安排”：新加的候选只进指定的那天，不能塞到别的天
            if ctx.full_days and s.place_id not in ctx.prefer and s.priority != "must":
                days_here = [d for d in days_here if d in ctx.full_days]
            # 整天平移腾空的那天：不再自动补收藏地点。平移已经把这些活动挪走，
            # 再塞别的地点进去既违背意图，又会被校验器判成“平移没完成”（自己跟自己打架）。
            # 用户明确点名那天的（place_on / must_on）不受影响，下面会单独指定日期。
            if ctx.vacated_dates and s.place_id not in ctx.place_only_ids and s.name not in ctx.place_only:
                days_here = [d for d in days_here if d not in ctx.vacated_dates]
            if ctx.fill_quota and s.place_id not in ctx.prefer:
                days_here = [d for d in days_here if added.get(d, 0) < ctx.fill_quota.get(d, 10 ** 6)]
                if not days_here:
                    continue        # 已达到用户要求的数量，其余候选不再报告
        if s.name in ctx.must_on and ctx.must_on[s.name] in days_here:
            days_here = [ctx.must_on[s.name]]
        for d in days_here:
            base = simulate(ctx, frames[d], seqs[d])
            trial, delta, rs = _try_insert(ctx, frames[d], seqs[d], s, base.score if base.ok else 0.0)
            reasons += rs
            if trial is not None:
                delta += _fill_penalty(base, frames[d])   # 已经排满的日子不再无脑吸收新地点
            if trial is not None and ctx.prefer.get(s.place_id, ("",))[0] == d:
                delta -= 45  # 尽量留在原来的日期
            if trial is not None and effective(ctx.reqs, "pace_full", d) is not None:
                delta -= 60  # 用户想让这天更充实：优先把地点排进这一天
            if trial is not None and (best is None or delta < best[1]):
                best = (d, delta, trial)
        if best is None and s.priority == "must" and s.category != "restaurant":
            # “把第一天的活动换到第二天”这类要求是硬性归属：目标日挤不下时可以挤掉那天的预留餐，
            # 但绝不能塞回原来那天——否则整天平移会被默默撤销，还会把原那天的必去餐厅顶掉。
            # 同理，原本就在某天的安排（stay_on）和平移腾空的日子也不在这个兜底的范围里。
            forced_day = ctx.place_only_ids.get(s.place_id) or ctx.place_only.get(s.name) or ctx.stay_on.get(s.place_id)
            allowed = [forced_day] if forced_day else [d for d in open_dates if d not in ctx.vacated_dates]
            best = _insert_must_over_meals(ctx, frames, seqs, allowed, s)
        if best:
            seqs[best[0]] = best[2]
            if s.place_id not in ctx.prefer:
                added[best[0]] = added.get(best[0], 0) + 1
        else:
            why = Counter(reasons).most_common(1)[0][0] if reasons else "没有可安排的日期"
            # 所有候选日都“最长空档比它需要的时长还短”时，直接说没空档——
            # 否则会挑出“孙记包子在营业时间内放不下”这类由插入失败级联产生的误导性原因。
            room = []
            for d in days_here:
                sm = simulate(ctx, frames[d], seqs[d])
                if not sm.ok or not sm.legs:
                    continue
                gap = max((b.start - a.end for a, b in zip(sm.legs, sm.legs[1:])), default=0)
                room.append((d, max(0, gap)))
            if room and len(room) == len(days_here) and all(g < s.duration_min for _, g in room):
                why = "；".join(f"{d[5:]}最长只有 {g} 分钟空档，排不进 {s.duration_min} 分钟的「{s.name}」" for d, g in room[:2])
            if not str(s.place_id).startswith("alt_"):   # 系统补充的备选没排上不算“未安排”，不打扰用户
                unscheduled.append(Unscheduled(place_id=s.place_id, name=s.name, priority=s.priority,  # type: ignore[arg-type]
                                               reason=f"未找到可行的时间：{why}"))
    return frames, seqs, unscheduled


def _day_travel(items: list[PlanItem]) -> int:
    return sum(it.transit_from_prev.minutes for it in items)


def _day_load_metrics(days: list[DayPlan]) -> tuple[dict[str, float], int]:
    """L_d =（活动 + 必要通勤）/ 当天时间跨度；同时返回最大空档（分钟）。"""
    loads: dict[str, float] = {}
    max_gap = 0
    for dp in days:
        items = list(dp.items)
        if not items:
            loads[dp.date] = 0.0
            continue
        first, last = items[0].start, items[-1].end
        span = max(1, (hm(last) - hm(first)) if isinstance(last, str) else 1)
        active = sum(hm(it.end) - hm(it.start) for it in items if isinstance(it.start, str))
        commute = sum(it.transit_from_prev.minutes for it in items)
        loads[dp.date] = round(min(1.0, (active + commute) / span), 3)
        max_gap = max(max_gap, max(0, span - active - commute))
    return loads, max_gap


def _base_name(name: str) -> str:
    return (name or "").split("(")[0].split("（")[0].strip()


def _recommend_meals(ctx: PlanContext, items: list[PlanItem], used: set[str],
                     hotel: Optional[HotelChoice] = None) -> list[PlanItem]:
    """把“就近自行安排”换成上一站附近的高分餐厅。
    只做就近替换：离上一站不超过 20 分钟车程、离下一站（1 小时内要走）不超过 15 分钟，避免为吃一顿饭多跑一趟。
    店家明确标注“高德就近推荐”，不是用户收藏，用户可以按名字换掉。"""
    if not getattr(getattr(ctx.hub, "maps", None), "is_real", False):
        return items
    out: list[PlanItem] = []
    for i, it in enumerate(items):
        if not (it.kind == "meal" and it.place_id is None):
            out.append(it)
            continue
        prev = next((x for x in reversed(out) if x.lat is not None and x.lng is not None), None)
        if prev is None and hotel is not None and hotel.lat is not None:   # 当天还没出门：按酒店附近找
            prev = PlanItem(item_id="hotel_anchor", kind="hotel", name=hotel.name, start=it.start, end=it.start,
                            lat=hotel.lat, lng=hotel.lng, indoor=True)
        nxt = next((x for x in items[i + 1:] if x.lat is not None and x.lng is not None), None)
        if prev is None:
            out.append(it)
            continue
        try:
            rows = ctx.hub.nearby_meals((prev.lat, prev.lng))
        except Exception:
            rows = []
        pick = None
        dur = max(MIN_MEAL_MIN, hm(it.end) - hm(it.start))
        for r in sorted(rows, key=lambda r: (-(r.get("rating") or 0), (r.get("lat") - prev.lat) ** 2 + (r.get("lng") - prev.lng) ** 2)):
            if (r.get("rating") or 0) < 4.0 or r["name"] in used or _base_name(r["name"]) in used:
                continue
            tr1 = ctx.hub.route((prev.lat, prev.lng), (r["lat"], r["lng"]))
            if tr1.minutes > 20:
                continue
            tr2 = ctx.hub.route((r["lat"], r["lng"]), (nxt.lat, nxt.lng)) if nxt else None
            # 只有“下一站本来就在附近、且 1 小时内要走”时，才要求这家店不能把路绕远；
            # 像午饭后直接去几十公里外的车站，绕不绕取决于原行程，不在这里卡
            local_next = (nxt is not None and tr2 is not None and nxt.transit_from_prev.minutes <= 15
                          and hm(nxt.start) - hm(it.end) <= 60)
            if local_next and tr2.minutes > 15:
                continue
            # 换店后坐标变了，往返路程也跟着变：必须把这一餐顺延到“到得了”的时刻，
            # 并保证吃完还来得及走到下一站，否则校验器会报“只留了 0 分钟”的硬冲突。
            start = max(hm(it.start), hm(prev.end) + tr1.minutes)
            limit = hm(nxt.start) - tr2.minutes if (nxt is not None and tr2 is not None) else None
            if limit is not None and start + MIN_MEAL_MIN > limit:
                continue
            end = start + dur if limit is None else min(start + dur, limit)
            pick = (r, tr1, tr2, start, end)
            break
        if pick is None:
            # 高德周边确实没有合适的店（山里、景区外）就照实说，别留一句含糊的“自行安排”
            out.append(it.model_copy(update={"notes": (it.notes or []) + [
                "高德地图在上一站 20 分钟车程内没有评分 4.0 以上的餐厅，这一餐按就近自行安排" if rows
                else "高德地图周边没有查到可推荐的餐厅，这一餐按就近自行安排"]}))
            continue
        r, tr1, tr2, start, end = pick
        used.add(r["name"])
        cost = (r.get("cost") or 0) * ctx.people
        note = f"高德就近推荐（评分 {r['rating']:.1f}" + (f"，人均约 {r['cost']:.0f} 元" if r.get("cost") else "") + \
               "），不是你收藏的店，想换可以直接说店名"
        new_it = it.model_copy(update={
            "name": f"就近推荐：{r['name']}", "lat": r["lat"], "lng": r["lng"], "indoor": True,
            "start": fmt(start), "end": fmt(end),
            "cost": cost or it.cost, "cost_status": "estimated" if cost else it.cost_status,
            "hours_status": "unverified", "transit_from_prev": tr1,
            "notes": (it.notes or []) + [note] + ([] if end - start >= 60 else [f"为赶下一站，这一餐压缩到 {end - start} 分钟"])})
        if nxt is not None and tr2 is not None:      # 下一站从这家店出发，路程按真实餐厅重算
            for j in range(i + 1, len(items)):
                if items[j] is nxt:
                    items[j] = items[j].model_copy(update={"transit_from_prev": tr2})
                    break
        out.append(new_it)
    return out


def _finalize(ctx: PlanContext, hotel: Optional[HotelChoice], frames, seqs, frozen: dict[str, DayPlan]) -> tuple[list[DayPlan], list[str]]:
    days, notes = [], []
    rec_used: set[str] = {_base_name(s.name) for s in ctx.stops if s.category == "restaurant"}   # 不推荐已经收藏的店
    for d in ctx.dates:
        if d in frozen:
            dp = frozen[d].model_copy(deep=True)
            if any(it.kind == "meal" and it.place_id is None for it in dp.items):   # 老行程里的“自行安排”也补上高德推荐
                dp.items = _recommend_meals(ctx, dp.items, rec_used, hotel)
            dp.travel_min = _day_travel(dp.items)
            span = max(1, (max((hm(it.end) for it in dp.items), default=0) - min((hm(it.start) for it in dp.items), default=0)))
            dp.travel_share = round(min(1.0, dp.travel_min / span), 2)
            days.append(dp)
            continue
        fr, seq = frames[d], seqs[d]
        sm = simulate(ctx, fr, seq)
        taxi: set[int] = set()
        lim = effective(ctx.reqs, "walking_limit_km", d)
        if sm.ok and lim and lim.params.get("km") is not None:
            for _ in range(len(seq) + 1):  # 超过步行上限：把最长的步行段改为打车
                if sm.walk_m / 1000 <= float(lim.params["km"]):
                    break
                walks = [(lg.transit.distance_m, i) for i, lg in enumerate(sm.legs) if lg.transit.mode == "walk"]
                if sm.end_transit.mode == "walk":
                    walks.append((sm.end_transit.distance_m, len(seq)))
                if not walks:
                    break
                taxi.add(max(walks)[1])
                sm2 = simulate(ctx, fr, seq, frozenset(taxi))
                if not sm2.ok:
                    break
                sm = sm2
        items: list[PlanItem] = []
        if fr.start_kind == "arrive" and ctx.station:
            items.append(PlanItem(item_id=f"arrive_{d}", kind="arrive", name=f"到达 {ctx.station.name}", start=ctx.arrive_time or fmt(fr.t0),
                                  end=fmt(fr.t0), lat=ctx.station.lat, lng=ctx.station.lng, indoor=True, cost_status="confirmed",
                                  hours_status="confirmed", booking=Booking(required=False), locked=True, notes=["到达时间由你提供"]))
        if not sm.ok:
            notes.append(f"{d}：固定安排之间存在冲突（{sm.reason}），需要你来取舍")
            for s in seq:  # 仍然输出固定项，交给校验器报告冲突
                if s.source_item is not None:
                    items.append(s.source_item)
        else:
            items += [_to_item(ctx, d, lg) for lg in sm.legs]
            if fr.end_kind == "hotel" and hotel:
                items.append(PlanItem(item_id=f"hotel_{d}", kind="hotel", place_id=hotel.place_id, name=f"回酒店：{hotel.name}", category="hotel",
                                      start=fmt(sm.end_arrive), end=fmt(sm.end_arrive), lat=hotel.lat, lng=hotel.lng, indoor=True,
                                      transit_from_prev=sm.end_transit, cost_status="confirmed", hours_status="confirmed",
                                      booking=Booking(required=False)))
            elif fr.end_kind == "depart" and ctx.station:
                items.append(PlanItem(item_id=f"depart_{d}", kind="depart", name=f"返程：{ctx.station.name} 出发", start=fmt(sm.end_arrive),
                                      end=ctx.return_time or fmt(sm.end_arrive), lat=ctx.station.lat, lng=ctx.station.lng, indoor=True,
                                      transit_from_prev=sm.end_transit, locked=True, cost_status="confirmed", hours_status="confirmed",
                                      booking=Booking(required=False), notes=["返程时间由你提供"]))
        if sm.ok:
            items = _recommend_meals(ctx, items, rec_used, hotel)      # “就近自行安排”换成附近的高分餐厅
        if sm.ok:   # 把排程时的说明（如“超出默认路程上限”）挂到对应安排上
            by_place = {it.place_id: it for it in items if it.place_id}
            for pid, text in sm.notes:
                if pid in by_place and text not in by_place[pid].notes:
                    by_place[pid].notes.append(text)
        travel = _day_travel(items)
        span = max(1, fr.deadline - fr.t0)
        tips: list[str] = []

        def pending_text() -> str:
            parts = []
            if ctx.pending.get("unset"):
                parts.append(f"{ctx.pending['unset']} 个地点还没标注意愿")
            if ctx.pending.get("ambiguous"):
                parts.append(f"{ctx.pending['ambiguous']} 个地点待选分店")
            if ctx.pending.get("unmatched"):
                parts.append(f"{ctx.pending['unmatched']} 个地点在地图上没找到")
            return "、".join(parts)

        if not any(it.kind == "visit" for it in items):      # 一整天没有景点可排：说明还差什么才能填满
            extra = pending_text()
            tips.append(("这天还没有可排的地点：还有 " + extra + "，补上就能填满空档。") if extra
                        else "这天还没有可排的地点：可以手动添加想去的地方，或者把要求放宽一点。")
        else:
            dep = next((it for it in items if it.kind == "depart"), None)
            if dep and hm(dep.end) - hm(dep.start) >= 90:     # 提前到车站空等
                wait = hm(dep.end) - hm(dep.start)
                extra = pending_text()
                tips.append(f"按现在的安排会提前约 {wait // 60} 小时 {wait % 60} 分到车站；"
                            + (f"可以再排一个地点（还有 {extra}），" if extra else "可以再安排一个附近的地点，")
                            + "或者把返程前的活动排得晚一些。")
            else:
                acts = [it for it in items if it.place_id and it.kind in ("visit", "meal")]
                hotel_it = next((it for it in items if it.kind == "hotel"), None)
                if acts and hotel_it and hm(hotel_it.start) - hm(acts[-1].end) >= 120:
                    gap = hm(hotel_it.start) - hm(acts[-1].end)
                    extra = pending_text()
                    tips.append(f"回酒店前还有约 {gap // 60} 小时空档"
                                + (f"（还有 {extra} 可以补）" if extra else "") + "，可以再安排一个地点或留作休息。")
        w = ctx.weather.get(d)
        days.append(DayPlan(date=d, items=items, weather=({**(w.value or {}), "status": w.status, "source": w.source, "note": w.note}
                                                           if w is not None else None),
                            travel_min=travel, travel_share=round(min(1.0, travel / span), 2), tips=tips))
    return days, notes


def compute_cost(ctx: PlanContext, days: list[DayPlan], hotel: Optional[HotelChoice]) -> CostSummary:
    c = CostSummary(people=ctx.people)
    for dp in days:
        for it in dp.items:
            if it.kind == "visit":
                c.tickets += it.cost
            elif it.kind == "meal":
                c.meals += it.cost
            c.local_transport += _taxi_cost(it.transit_from_prev, ctx.people)
    nights = ctx.dates[:-1]
    if hotel and nights:
        rooms = math.ceil(ctx.people / 2)
        if hotel.nightly_price is None:
            c.notes.append("酒店价格未知，未计入总费用")
        else:
            c.hotel = sum(hotel.price_by_date.get(d, hotel.nightly_price) for d in nights) * rooms
            if hotel.price_status == "unverified":
                c.notes.append("住宿按携程最低价计入")
            elif hotel.price_status == "demo":
                c.notes.append("酒店价格是演示数据，不是真实房价")
            elif hotel.price_status != "confirmed":
                c.notes.append("酒店价格不是指定日期的实时房价，预订前需复核")
    ic = ctx.intercity
    if ic is not None and ic.value:
        c.intercity = ic.value["cost_one_way"] * 2 * ctx.people
        if ic.status != "confirmed":
            c.notes.append("城际交通费用为演示/估算值，以实际购票为准")
    elif ic is not None:
        c.notes.append("城际交通费用未知，未计入总费用")
    modes = {it.transit_from_prev.mode for dp in days for it in dp.items}
    rough = any(it.transit_from_prev.basis == "straight_line_estimate" for dp in days for it in dp.items)
    how = "按直线距离估算" if rough else "按算路结果估算"
    what = "打车（起步价+里程）" if modes == {"taxi"} else (
        "公交/地铁票价（每次约 2 元/人）" if modes <= {"transit"} else "打车与公交/地铁票价")
    c.notes.append(f"市内交通（{what}）{how}")
    c.tickets, c.meals, c.local_transport = round(c.tickets, 1), round(c.meals, 1), round(c.local_transport, 1)
    c.total = round(c.intercity + c.hotel + c.tickets + c.meals + c.local_transport, 1)
    return c


def _hotel_ok(ctx: PlanContext, h: HotelChoice) -> tuple[bool, str]:
    for d in ctx.dates[:-1]:
        lim = effective(ctx.reqs, "hotel_price_max", d)
        price = h.price_by_date.get(d, h.nightly_price)
        if lim and price is not None and price > float(lim.params["amount"]):
            return False, f"{d} 晚 {price:.0f} 元，超过当晚上限 {float(lim.params['amount']):.0f} 元"
    return True, ""


def _rank_hotels(hotels: list[HotelChoice]) -> list[HotelChoice]:
    """有报价的优先，其次便宜的，再其次评分高的。只用于挑选要完整试排的少数候选。"""
    def key(h: HotelChoice):
        return (0 if h.price_by_date else 1, h.nightly_price if h.nightly_price is not None else 10 ** 6, -(h.rating or 0))
    return sorted(hotels, key=key)


def plan(ctx: PlanContext, pinned: Optional[dict[str, list[Stop]]] = None, frozen: Optional[dict[str, DayPlan]] = None,
         base_version: Optional[int] = None, reason: str = "", max_hotels: int = 5) -> Itinerary:
    """每个候选酒店都要完整试排一遍（每多一家就多一轮算路），所以只对排名靠前的少数做完整比较。"""
    pinned, frozen = pinned or {}, frozen or {}
    hotels: list[Optional[HotelChoice]] = list(ctx.hotels) if len(ctx.dates) > 1 else [None]
    if ctx.preferred_hotel_id:
        hotels = [h for h in hotels if h and h.place_id == ctx.preferred_hotel_id] or hotels
    if len(hotels) > max_hotels:
        hotels = _rank_hotels([h for h in hotels if h is not None])[:max_hotels]
    if not hotels:
        hotels = [None]
    results = []
    for h in hotels:
        frames, seqs, unscheduled = _build_days(ctx, h, pinned, frozen)
        from travel_agent.planning.balance import rebalance
        bal_notes, bal = rebalance(ctx, frames, seqs, list(seqs))
        days, notes = _finalize(ctx, h, frames, seqs, frozen)
        notes = bal_notes + notes
        cost = compute_cost(ctx, days, h)
        # 超预算：从费用最高的可选项开始移除（“必去”地点不能为了省钱被悄悄砍掉：
        # 重排时它们以“保留项”形式出现，priority 可能已被重置为 optional，这里按地点 ID 再兜一次底）
        must_ids = {s.place_id for s in ctx.stops if s.priority == "must"}
        for _ in range(12):
            if ctx.budget is None or cost.total <= ctx.budget:
                break
            cands = []
            for d, seq in seqs.items():
                for s in seq:
                    if (s.fixed_start is None and not s.placeholder and s.priority != "must"
                            and s.place_id not in must_ids):
                        extra = _stop_cost(ctx, s)[0] - (PLACEHOLDER_MEAL_COST * ctx.people if s.category == "restaurant" else 0)
                        if extra > 0:
                            cands.append((extra, d, s))
            if not cands:
                break
            extra, d, s = max(cands, key=lambda x: x[0])
            i = seqs[d].index(s)
            seqs[d] = seqs[d][:i] + ([_placeholder(d, s.meal_slot or "lunch")] if s.category == "restaurant" else []) + seqs[d][i + 1:]
            unscheduled.append(Unscheduled(place_id=s.place_id, name=s.name, priority=s.priority,  # type: ignore[arg-type]
                                           reason=f"为满足总预算 {ctx.budget:.0f} 元而移除（可省约 {extra:.0f} 元）"))
            days, notes = _finalize(ctx, h, frames, seqs, frozen)
            cost = compute_cost(ctx, days, h)
        ok, why = _hotel_ok(ctx, h) if h else (True, "")
        must_missing = sum(1 for u in unscheduled if u.priority == "must")
        n_sched = sum(1 for dp in days for it in dp.items if it.place_id and it.kind in ("visit", "meal"))
        travel = sum(it.transit_from_prev.minutes for dp in days for it in dp.items)
        over = 1 if (ctx.budget is not None and cost.total > ctx.budget) else 0
        # 房价合规、必去排上、不超预算优先；其次安排数量；再其次交通时长与酒店评分
        # 房价未知不能当成 0 元：惩罚要足够大，否则“没报价、只是通勤少几分钟”的酒店会挤掉真实低价的酒店
        unknown_price = 90 if (h is not None and h.nightly_price is None) else 0
        key = (0 if ok else 1, must_missing, over, -n_sched,
               travel + (cost.hotel / 10) - 3 * ((h.rating if h else 0) or 0) + unknown_price)
        results.append((key, h, days, unscheduled, cost, notes, why, travel))
    results.sort(key=lambda r: r[0])
    best = results[0]
    # 用户查过/登记过房价时，同样可行的候选里优先推荐“价格已知”的那家，避免显示“房价未知”
    if best[1] is not None and best[1].nightly_price is None:
        known = [r for r in results if r[1] is not None and r[1].nightly_price is not None and r[0][:3] == best[0][:3]]
        if known:
            best = known[0]
    key, h, days, unscheduled, cost, notes, why, travel = best
    results.remove(best)
    results.insert(0, best)
    if h is not None:
        h = h.model_copy(deep=True)
        parts = [f"每天往返与景点间接驳共约 {travel} 分钟"]
        if h.nightly_price is not None:
            label = {"demo": "演示价", "confirmed": "已登记报价", "unverified": "部分日期有报价"}.get(h.price_status, "参考价")
            parts.append(f"房价 {h.nightly_price:.0f} 元/晚（{label}）")
        if len(results) > 1:
            others = "；".join(f"{r[1].name}：{'房价超限（' + r[6] + '）' if r[6] else '接驳约 ' + str(r[7]) + ' 分钟、房价 ' + (format(r[1].nightly_price, '.0f') if r[1].nightly_price is not None else '未知')}"
                               for r in results[1:] if r[1])
            parts.append(f"对比了 {len(results)} 家候选（{others}）")
        if why:
            parts.append(f"注意：{why}")
        h.reason = "；".join(parts)
    total_travel = sum(dp.travel_min for dp in days)
    day_span = sum(max(1, (ctx.dates[i] and 0) or 0) for i in []) or 0
    shares = [dp.travel_share for dp in days]
    loads, max_gap = _day_load_metrics(days)
    itin = Itinerary(trip_id=ctx.trip_id, city=ctx.city, start_date=ctx.dates[0], end_date=ctx.dates[-1], days=days, hotel=h,
                     cost=cost, unscheduled=unscheduled, base_version=base_version, change_reason=reason, planner_notes=notes,
                     metrics={"travel_min": total_travel, "days": len(days),
                              "travel_share": round(sum(shares) / len(shares), 2) if shares else 0.0,
                              "legs": sum(len(dp.items) for dp in days),
                              "day_loads": loads, "max_idle_gap_min": max_gap,
                              "max_day_travel_min": max((dp.travel_min for dp in days), default=0)})
    return itin
