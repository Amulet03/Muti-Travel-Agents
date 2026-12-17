"""局部重排、全局复检与新旧差异。

流程：定位受影响的安排 → 局部重排（其余安排固定不动）→ 用全部有效要求全局复检
      → 不通过则逐级扩大范围（有上限）→ 输出差异与原因。
保留规则：已完成的活动、仍有效的预约/锁定项不动；预约已取消、场馆关闭的安排即使“锁定”也标记失效并移除。
"""
from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field

from travel_agent.memory.requirements import collect_any, Ledger, collect, effective
from travel_agent.models import ItemChange, Itinerary, ItineraryDiff, PlanItem, Requirement, Violation
from travel_agent.planning.common import PART_CN, PARTS, RELAXED_MAX_VISITS, PlanContext, Stop, build_context, hm, overlaps, same_place
from travel_agent.planning.scheduler import plan
from travel_agent.planning.validator import validate
from travel_agent.providers.hub import DataHub
from travel_agent.scheduler.nightly import closure_invalidations
from travel_agent.storage.db import Store

MAX_LEVEL = 3
LEVEL_NOTE = {
    1: "局部调整：只改动受影响的安排，其余安排的时间保持不变。",
    2: "局部调整无法满足全部要求，已扩大为重排受影响的那一天（已完成和已预约的安排仍保留）。",
    3: "已扩大为重排剩余全部行程（已完成和已预约的安排仍保留）。",
}


def run_validate(store: Store, hub: DataHub, user_id: str, trip_id: str, itin: Itinerary, base: Optional[Itinerary] = None,
                 today: Optional[str] = None, invalidated: Optional[set[str]] = None,
                 reqs: Optional[list[Requirement]] = None) -> list[Violation]:
    """汇集【全部】有效要求后调用独立校验器。reqs 为草案的临时有效视图（含候选变更）。"""
    if reqs is None:
        reqs = Ledger(store, user_id, trip_id).active()
    params = store.get_trip(trip_id)["params"]
    inv = set(invalidated or set()) | set(closure_invalidations(store, itin))
    b, r, a = effective(reqs, "budget_total"), effective(reqs, "return_by"), effective(reqs, "arrive_at")
    must_req = {x.params.get("name") for x in collect_any(reqs, "must_visit")}
    # “不去/去掉”不区分范围：说去掉就是别排它。不排除的话，之前标过“必去”的地点
    # 会因为“必去没排上”和“你要求不去”两边打架，删除永远无法干净生效。
    avoid = {x.params.get("name") for x in collect_any(reqs, "avoid_place")}
    must = {p.place_id: p.name for p in store.get_places(trip_id)
            if (p.city or "").rstrip("市") == itin.city.rstrip("市") and p.category != "hotel"
            and (p.priority == "must" or p.name in must_req) and p.name not in avoid}
    return validate(itin, reqs, hub, budget=(b.params.get("amount") if b else None) or params.budget_total,
                    return_time=(r.params.get("time") if r else None) or params.return_time,
                    arrive_time=(a.params.get("time") if a else None) or params.arrive_time, base=base, today=today,
                    must_names={k: v for k, v in must.items() if k not in inv}, invalidated=inv)


def is_keep(it: PlanItem, d: str, today: Optional[str]) -> bool:
    if it.invalid_reason or it.booking.status == "cancelled":
        return False
    return it.completed or (today is not None and d < today) or it.locked or it.booking.status == "reserved"


def find_affected(base: Itinerary, reqs: list[Requirement], violations: list[Violation], blocks: dict[str, dict[str, str]],
                  invalidated: dict[str, str], today: Optional[str]) -> tuple[dict[str, str], list[str]]:
    """返回 ({item_id: 受影响原因}, [提示])。只考虑今天及以后的安排。"""
    affected: dict[str, str] = {}
    notes: list[str] = []
    by_id = {it.item_id: (d, it) for d, it in base.all_items()}
    for d, it in base.all_items():
        if today and d < today or it.kind not in ("visit", "meal"):
            continue
        if it.place_id and it.place_id in invalidated:
            affected[it.item_id] = invalidated[it.place_id]          # 关闭/取消：锁定也不保留
            continue
        if it.booking.status == "cancelled" or it.invalid_reason:
            affected[it.item_id] = it.invalid_reason or "预约已取消"
            continue
        if it.indoor is not True and it.place_id:
            for part, why in blocks.get(d, {}).items():
                if overlaps(hm(it.start), hm(it.end), *PARTS[part]):
                    if is_keep(it, d, today) and why.startswith("你的要求"):
                        notes.append(f"「{it.name}」已预约/锁定，与“{d[5:]}{PART_CN[part]}只排室内”的要求冲突，系统没有擅自取消")
                    elif is_keep(it, d, today):
                        notes.append(f"「{it.name}」已预约/锁定，{d[5:]}{PART_CN[part]}{why}，仍保留，请注意雨具或自行决定是否改期")
                    elif not is_keep(it, d, today):
                        affected[it.item_id] = f"{d[5:]}{PART_CN[part]}需改为室内（{why}）"
    # “这次不去 / 某天不去”：必须把对应项标成受影响，否则它会被原样钉回去，
    # 校验器再报“你要求不去，但行程里仍有它”——用户看到的就是“说了不去却没去掉”。
    for r in collect_any(reqs, "avoid_place"):
        name = r.params.get("name")
        if not name:
            continue
        for d, it in base.all_items():
            if (today and d < today) or it.kind not in ("visit", "meal") or not same_place(name, it.name):
                continue
            if r.scope in ("trip", "long_term") or r.scope_date in (None, d):
                if is_keep(it, d, today):
                    notes.append(f"「{it.name}」已预约/锁定，你说这次不去，但系统没有擅自取消，需要的话请自行退订")
                else:
                    affected.setdefault(it.item_id, r.content or f"你要求不去「{name}」")
    for v in violations:
        if v.severity != "hard" or v.code in ("kept_removed", "kept_moved", "must_missing", "budget", "hotel_price"):
            continue
        for iid in v.item_ids:
            d, it = by_id.get(iid, (None, None))
            if it is None or (today and d < today) or it.kind not in ("visit", "meal") or is_keep(it, d, today):
                continue
            if v.code in ("overlap", "transit_gap") and iid != v.item_ids[-1]:
                continue
            affected.setdefault(iid, v.message)
    # “到达/返程时间改了”：首尾那天要重新锚定。否则定位阶段认为“没人受影响”，
    # 用户看到“行程不需要改动”，实际第一天的开始时间还停在旧时间（校验器才报得出来）。
    for kind, idx, want_kind, label in (("arrive_at", 0, "arrive", "到达"), ("return_by", -1, "depart", "返程")):
        r = effective(reqs, kind)
        if r is None or not r.params.get("time") or not base.days:
            continue
        t, dp = r.params["time"], base.days[idx]
        mark = next((it for it in dp.items if it.kind == want_kind), None)
        if mark is not None and mark.end == t:
            continue
        for it in dp.items:
            if it.kind in ("visit", "meal") and not is_keep(it, dp.date, today):
                affected.setdefault(it.item_id, f"{label}时间改为 {t}")
    # 当天要求少走：只保留前几个景点，移除靠后的可选景点
    for dp in base.days:
        if today and dp.date < today:
            continue
        if effective(reqs, "pace_relaxed", dp.date):
            visits = [it for it in dp.items if it.kind == "visit" and it.item_id not in affected]
            for it in [x for x in reversed(visits) if not is_keep(x, dp.date, today)][:max(0, len(visits) - RELAXED_MAX_VISITS)]:
                affected[it.item_id] = "当天希望少走，减少景点数量"
    return affected, notes


def _pin(it: PlanItem, exact: bool = True) -> Stop:
    """把原行程里的一项变成重排时的“保留项”。
    exact=True 时刻不动（已预约/锁定/局部调整）；exact=False 只保留先后顺序，时刻允许顺延，
    这样同一天里加一个地点、或把别的天挪过来时才有腾挪空间。"""
    start = hm(it.start)
    return Stop(place_id=it.place_id or it.item_id, name=it.name, category=it.category or ("restaurant" if it.kind == "meal" else "attraction"),
                lat=it.lat, lng=it.lng, indoor=it.indoor, duration_min=hm(it.end) - start, duration_known=True,
                fixed_start=start if exact else None, order_hint=start, flexible=not exact,
                meal_slot=("lunch" if start < 15 * 60 else "dinner") if it.kind == "meal" else None,
                source_item=it, placeholder=False)


def _add_indoor_alternatives(ctx, store: Store, hub: DataHub, trip_id: str) -> None:
    """候选里室内地点不够时，由系统补充室内备选（标注为系统建议，不算用户收藏）。"""
    have = {p.poi.poi_id for p in store.get_places(trip_id) if p.poi}
    known = {s.place_id for s in ctx.stops}
    for poi, info in hub.indoor_alternatives(ctx.city, have):
        pid = f"alt_{poi.poi_id}"
        if pid in known:
            continue
        ctx.stops.append(Stop(place_id=pid, name=poi.name, category="attraction", lat=poi.lat, lng=poi.lng, indoor=True,
                              duration_min=info.get("duration_min") or 90, duration_known=bool(info.get("duration_min")),
                              ticket=info.get("ticket"), open=info.get("open"), close=info.get("close"),
                              closed_weekdays=info.get("closed_weekdays") or [], booking=info.get("booking"), priority="optional",
                              info_status=info.get("status", "unverified"), info_source=info.get("source", ""),
                              notes=["系统补充的室内备选，不在你的收藏里"]))


def diff(old: Optional[Itinerary], new: Itinerary, reasons: Optional[dict[str, str]] = None, scope_note: str = "") -> ItineraryDiff:
    reasons = reasons or {}
    out = ItineraryDiff(scope_note=scope_note, cost_after=new.cost.total, cost_before=old.cost.total if old else 0.0)
    if old is None:
        out.summary = "首次生成的行程"
        return out
    o = {it.item_id: (d, it) for d, it in old.all_items()}
    n = {it.item_id: (d, it) for d, it in new.all_items()}
    unsched = {f"it_{u.place_id}": u.reason for u in new.unscheduled}
    for iid, (d, it) in o.items():
        if iid not in n:
            if it.kind == "hotel" or (it.kind == "meal" and not it.place_id):
                continue  # 回酒店、占位餐不单列
            out.changes.append(ItemChange(change="removed", name=it.name, date=d, before=f"{d[5:]} {it.start}-{it.end}",
                                          reason=reasons.get(iid) or unsched.get(iid) or "重排后未能保留"))
        else:
            nd, nit = n[iid]
            if (nd, nit.start, nit.end) != (d, it.start, it.end):
                if it.kind in ("hotel", "depart", "arrive"):
                    if nit.start != it.start:
                        out.changes.append(ItemChange(change="modified", name=it.name, date=nd, before=it.start, after=nit.start,
                                                      reason="前面的安排变化，到达时间随之变化"))
                else:
                    why = reasons.get(iid) or ""
                    if "但行程里仍有它" in why:      # 原来那天要求不去，现在换到了别的日期：冲突已解除，别照搬原话
                        why = "按你“这天不去”的要求换到了别的日期"
                    out.changes.append(ItemChange(change="moved", name=it.name, date=nd, before=f"{d[5:]} {it.start}-{it.end}",
                                                  after=f"{nd[5:]} {nit.start}-{nit.end}", reason=why or "为衔接其他变化而调整时间"))
            else:
                out.kept_count += 1
    for iid, (d, it) in n.items():
        if iid not in o:
            if it.kind == "meal" and not it.place_id:
                continue
            out.changes.append(ItemChange(change="added", name=it.name, date=d, after=f"{d[5:]} {it.start}-{it.end}",
                                          reason=reasons.get("+" + iid) or "填补调整后空出的时间"))
    if old.hotel and new.hotel and old.hotel.place_id != new.hotel.place_id:
        out.changes.append(ItemChange(change="modified", name="酒店", before=old.hotel.name, after=new.hotel.name,
                                      reason=reasons.get("hotel") or new.hotel.reason))
    c = {k: sum(1 for x in out.changes if x.change == k) for k in ("added", "removed", "moved", "modified")}
    out.summary = (f"新增 {c['added']} 项、移除 {c['removed']} 项、调整时间 {c['moved']} 项、其他变化 {c['modified']} 项；"
                   f"{out.kept_count} 项安排保持不变。预计花费 {out.cost_before:.0f} → {out.cost_after:.0f} 元。") if out.changes \
        else "行程没有变化。"
    return out


class Located(BaseModel):
    """“定位受影响安排”这一步的结果（可序列化，保存在工作流状态里）。"""
    affected: dict[str, str] = Field(default_factory=dict)      # item_id -> 原因
    affected_names: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    aff_dates: list[str] = Field(default_factory=list)
    start_level: int = 1
    hotel_issue: bool = False
    started: bool = False
    nothing_to_do: bool = False
    base_hard: list[str] = Field(default_factory=list)
    forced_days: dict[str, str] = Field(default_factory=dict)    # place_id -> 必须排到的日期（换到某天/整天平移）
    # 整天平移涉及的日期（原日 + 目标日）：这两天里没被点名的安排一律保持原时刻，
    # 用户说的是“把第一天换到第二天”，不是“整体重排两天”。
    shift_days: set[str] = Field(default_factory=set)
    # 这次要改的只有“把某个地点加上/挪到某天”：除了它自己，其他安排都不该动。
    # 若重排后它仍然排不进目标日，就该如实说排不下（不改行程），而不是拿别的安排的变化来充数。
    pin_only: bool = False


def locate(store: Store, hub: DataHub, user_id: str, trip_id: str, base: Itinerary, today: Optional[str] = None,
           extra_blocks: Optional[dict[str, dict[str, str]]] = None, invalidated: Optional[dict[str, str]] = None,
           touch_dates: Optional[list[str]] = None, reqs: Optional[list[Requirement]] = None) -> Located:
    # 场馆关闭/预约取消是“已发生的事实”，任何一次调整都要沿用，不能只在 21:00 复核那一刻生效
    invalidated = {**closure_invalidations(store, base), **(invalidated or {})}
    ctx0 = build_context(store, hub, user_id, trip_id, base.city, extra_blocks, today, dates=[d.date for d in base.days],
                         preferred_hotel_id=base.hotel.place_id if base.hotel else None, reqs=reqs)
    v0 = run_validate(store, hub, user_id, trip_id, base, today=today, reqs=reqs)
    affected, notes = find_affected(base, ctx0.reqs, v0, ctx0.blocks, invalidated, today)
    codes = {v.code for v in v0 if v.severity == "hard"}
    started = today is not None and today >= base.start_date
    hotel_issue = "hotel_price" in codes
    need_global = bool(codes & {"budget", "must_missing"}) or (hotel_issue and not started)
    future = [d.date for d in base.days if not today or d.date >= today]
    # 放置类编辑（“把 X 换到第二天”“把第一天的活动换到第二天”“第二天再多安排”）
    # 本身不一定产生冲突，但必须把旧位置标成受影响；否则局部重排会把旧项钉在原处，等于没改。
    extra_dates: set[str] = set()
    forced_days: dict[str, str] = {}
    place_on: dict[str, str] = {name: d for name, d in ctx0.place_only.items() if name and d}
    pin_ids: set[str] = set()
    for r in collect_any(ctx0.reqs, "place_on"):
        if r.params.get("name") and r.scope_date:
            place_on[r.params["name"]] = r.scope_date
    for name, target in place_on.items():
        matched = False
        for d, it in base.all_items():
            if it.kind not in ("visit", "meal") or not it.place_id or not same_place(name, it.name):
                continue
            matched = True
            pin_ids.add(it.item_id)
            forced_days[it.place_id] = target
            extra_dates.add(target)
            if d != target:
                affected.setdefault(it.item_id, f"按你的要求改到 {target[5:]}")
                extra_dates.add(d)
        if not matched:                   # 还没在行程里：到目标那天去排（候选里应该有它）
            extra_dates.add(target)
    shift_days: set[str] = set()
    for r in collect_any(ctx0.reqs, "day_shift"):
        src, dst = r.params.get("from_date"), r.scope_date
        if not src or not dst:
            continue
        extra_dates |= {src, dst}
        shift_days |= {src, dst}
        for d, it in base.all_items():
            if d == src and it.kind in ("visit", "meal") and it.place_id and not is_keep(it, d, today):
                affected.setdefault(it.item_id, f"{src[5:]} 的安排整体换到 {dst[5:]}")
                forced_days[it.place_id] = dst
    fill_dates = {r.scope_date for r in collect_any(ctx0.reqs, "pace_full")
                  if r.scope in ("day", "segment") and r.scope_date}
    extra_dates |= fill_dates
    aff_dates = sorted(({d for d, it in base.all_items() if it.item_id in affected} | set(touch_dates or []) | extra_dates) & set(future))
    names = {it.item_id: it.name for _, it in base.all_items()}
    # “这天想更充实”（pace_full）不是挪动某一项能解决的：必须放开那一天重新排，才能加进新安排
    want_more = bool(fill_dates & set(future)) or any(effective(ctx0.reqs, "pace_full", d) for d in aff_dates)
    if want_more:   # 说清为什么可能加不进去，别只回一句“无需改动”
        scheduled_ids = {it.place_id for _, it in base.all_items() if it.place_id}
        left = [st for st in ctx0.stops if st.place_id not in scheduled_ids]
        if not left:
            notes.append("这次的收藏都已经排在行程里了，没有还没排的地点可以直接加；"
                         "想加新的地方，直接说地名或店名（例如“加个善化寺”），或者先把别的天的安排挪过来")
    # 用户只说了“某天加/挪这一个”，而那天真的排不进：如实报冲突，行程一项都不改。
    # 扩大到重排整天只会把用户没提的安排也挪走，最后还是排不上——那不是“一句话改行程”，是搅乱行程。
    pin_only = bool(place_on) and not fill_dates and not shift_days and set(affected) <= pin_ids
    # “某天加/挪这个地点”本身会报一条 must_missing（它还没排进那天），那不是“整趟行程都错了”，
    # 不该因为它就把范围放到全部剩余日期。这条冲突已经用 place_on 处理了，交给目标日重排和下面的判定。
    pin_names = set(place_on)
    if pin_only and need_global:
        rest = [v for v in v0 if v.severity == "hard" and not any(n in v.message for n in pin_names)]
        other_hard = {v.code for v in rest}
        if not (other_hard & {"budget", "must_missing"}) and not ("hotel_price" in other_hard and not started):
            need_global = False
        else:
            pin_only = False
    pin_only = pin_only and not need_global
    return Located(affected=affected, affected_names=[names[i] for i in affected], notes=notes, aff_dates=aff_dates,
                   start_level=3 if need_global else (2 if (want_more or forced_days or place_on) else 1),
                   hotel_issue=hotel_issue, started=started,
                   nothing_to_do=not affected and not need_global and not aff_dates,
                   base_hard=[v.message for v in v0 if v.severity == "hard"], forced_days=forced_days,
                   shift_days=shift_days, pin_only=pin_only)


def _add_fill_alternatives(ctx, store: Store, hub: DataHub, trip_id: str, days: set[str], base: Itinerary) -> None:
    """用户要求“这天再加一个/多安排几个”，但收藏里已经没有可加的景点时，由系统从地图补几个备选。

    只在这种明确要求下补充，平时绝不往行程里塞用户没收藏的地方；补进来的会标注“不在收藏里”。
    """
    from travel_agent.providers.hub import POI, load_fixture, haversine_m

    used = {it.place_id for _, it in base.all_items() if it.place_id}
    spare = [s for s in ctx.stops if s.category == "attraction" and s.place_id not in used]
    need = max(1, sum(ctx.fill_quota.get(d, 2) for d in days) - len(spare))
    have = {p.poi.poi_id for p in store.get_places(trip_id) if p.poi}
    known = {s.place_id for s in ctx.stops}
    if not hub.maps.is_real:
        rows = load_fixture()["cities"].get(ctx.city.rstrip("市"), {}).get("pois", [])
        pois = [POI(poi_id=p["poi_id"], name=p["name"], city=ctx.city, address=p.get("address", ""), lat=p["lat"],
                    lng=p["lng"], type=p.get("category", ""), provider=hub.maps.name)
                for p in rows if p.get("category") == "attraction"]
    else:
        pois = hub.search_poi(ctx.city, "景点")[:6] + hub.search_poi(ctx.city, "公园")[:3]
    anchor = ctx.anchor or (0.0, 0.0)
    pois.sort(key=lambda q: haversine_m(anchor[0], anchor[1], q.lat, q.lng))
    added = 0
    for poi in pois:
        pid = f"alt_{poi.poi_id}"
        if pid in known or poi.poi_id in have:
            continue
        info = hub.place_info(poi)
        ctx.stops.append(Stop(place_id=pid, name=poi.name, category="attraction", lat=poi.lat, lng=poi.lng,
                              indoor=info.get("indoor"), duration_min=info.get("duration_min") or 90,
                              duration_known=bool(info.get("duration_min")), ticket=info.get("ticket"),
                              open=info.get("open"), close=info.get("close"),
                              closed_weekdays=info.get("closed_weekdays") or [], booking=info.get("booking"),
                              priority="optional", info_status=info.get("status", "unverified"),
                              info_source=info.get("source", ""),
                              notes=["系统按你“再加几个/多安排”的要求补充的备选，不在你的收藏里"]))
        known.add(pid)
        added += 1
        if added >= need + 2:      # 多备几个候选：时长短的（如 30 分钟的小寺）往往才是真能塞进空档的
            break


def replan_level(store: Store, hub: DataHub, user_id: str, trip_id: str, base: Itinerary, loc: Located, level: int,
                 today: Optional[str] = None, extra_blocks: Optional[dict[str, dict[str, str]]] = None,
                 invalidated: Optional[dict[str, str]] = None, reason: str = "",
                 reqs: Optional[list[Requirement]] = None) -> Itinerary:
    """按给定范围级别重排一次，并用全部有效要求做全局复检（结果写在 draft.violations）。"""
    invalidated = {**closure_invalidations(store, base), **(invalidated or {})}
    affected = loc.affected
    future = [d.date for d in base.days if not today or d.date >= today]
    open_dates = future if (level == 3 or not loc.aff_dates) else loc.aff_dates
    frozen = {d.date: d for d in base.days if d.date not in open_dates}
    pinned: dict[str, list[Stop]] = {}
    # “这天想更充实”只要求加内容，不要求重排：原有安排原地不动，新地点插进空档
    reqs_now = reqs if reqs is not None else Ledger(store, user_id, trip_id).active()
    add_only = {d for d in open_dates if effective(reqs_now, "pace_full", d) is not None}
    # 目标日要腾地方：换进来的地点 / 整天平移 / 用户要求“再加一个”的那天，
    # 原有安排仍留在这一天（stay_on），但时刻交回排程器整体重排；否则钉死后新地点永远插不进去。
    reflow_dates = {d for d in loc.forced_days.values() if d in open_dates} | add_only
    stay_on: dict[str, str] = {}
    for dp in base.days:
        if dp.date not in open_dates:
            continue
        for it in dp.items:
            if it.kind not in ("visit", "meal") or it.item_id in affected:
                continue
            if level == 1 and it.place_id is None:
                continue  # 占位餐不固定，给替代安排留出餐段
            if dp.date in reflow_dates and not is_keep(it, dp.date, today) and it.place_id:
                stay_on[it.place_id] = dp.date
                continue  # 这一天整体重排，原有安排只在同一天内换时刻
            # 已预约/锁定/已完成的项保持原时刻；同一天里其余项只是“保序”，允许前后顺延腾位置。
            exact = is_keep(it, dp.date, today) or level == 1
            pinned.setdefault(dp.date, []).append(_pin(it, exact=exact))
    free_hotel = loc.hotel_issue and not loc.started and level == 3
    ctx = build_context(store, hub, user_id, trip_id, base.city, extra_blocks, today, dates=[d.date for d in base.days],
                        preferred_hotel_id=None if free_hotel else (base.hotel.place_id if base.hotel else None),
                        reqs=reqs_now)
    ctx.place_only_ids.update(loc.forced_days)      # 换到某天 / 整天平移：目标日从定位结果带过来
    ctx.stay_on.update(stay_on)
    for s in ctx.stops:
        if s.place_id in loc.forced_days:
            s.priority = "must"
    if not add_only:
        # 修改已有行程时只做“最小修复”：不会顺手把用户没点名、也没排进去的收藏地点加进来。
        # 以前去掉一个景点后，腾出的时间会被自动填满别的收藏（鼓楼、代王府…），
        # 用户说的只是“去掉这一个”，其他安排不该变。要加新地点得明说（“加一个/再安排几个”）。
        keep_ids = {it.place_id for _, it in base.all_items() if it.place_id}
        named = set(ctx.place_only_ids) | {s.place_id for s in ctx.stops if s.name in ctx.place_only}
        ctx.stops = [s for s in ctx.stops
                     if s.place_id in keep_ids or s.place_id in named or s.priority == "must"
                     or str(s.place_id).startswith("alt_")]
        # “不去/去掉”就是把这项从这份行程里拿掉：不能从第二天删掉又排到第一天去。
        # （想去别的天，用户会说“换到第三天”，那是 place_on。）
        avoid_names = {r.params.get("name") for r in collect_any(reqs_now, "avoid_place") if r.params.get("name")}
        if avoid_names:
            ctx.stops = [s for s in ctx.stops if s.name not in avoid_names]
    if add_only:
        _add_fill_alternatives(ctx, store, hub, trip_id, add_only, base)
    ctx.prefer = {it.place_id: (d, hm(it.start)) for d, it in base.all_items() if it.place_id and it.item_id not in affected}
    ctx.full_days |= add_only   # 用户明确要求“更充实”的日期：允许那天多跑一点路
    if ctx.blocks and affected:
        _add_indoor_alternatives(ctx, store, hub, trip_id)
    ctx.stops = [s for s in ctx.stops if s.place_id not in invalidated]   # 失效地点不再进入候选
    for pid, why in invalidated.items():
        pl = store.get_place(pid)
        ctx.excluded.append((pid, pl.name if pl else pid, why))
    draft = plan(ctx, pinned=pinned, frozen=frozen, base_version=base.version, reason=reason)
    if loc.shift_days:      # 整天平移：先算清楚“哪些真能挪过去”，其余原样留在原日，再交给排程原样还原
        pinned = _shift_pins(ctx, base, reqs_now, frozen, today)
    draft = plan(ctx, pinned=pinned, frozen=frozen, base_version=base.version, reason=reason)
    draft.violations = run_validate(store, hub, user_id, trip_id, draft, base=base, today=today, invalidated=set(invalidated),
                                    reqs=reqs_now)
    return draft


def _shift_pins(ctx: PlanContext, base: Itinerary, reqs_now, frozen: dict[str, DayPlan],
                today: Optional[str]) -> dict[str, list[Stop]]:
    """整天平移的“先试后钉”：在目标日的空档里真的试一遍，挪得过去的项换成固定时刻，
    挪不过去的项保持原日原时刻。之后 plan() 只是原样还原，不会为了塞进去而重排别的安排。

    这样“把第一天的活动换到第二天”的语义是：能挪的都挪过去，挪不动的留在原地并说明原因；
    而不是把第二天整体重排、或把放不下的必去餐厅删掉。
    """
    from travel_agent.planning.scheduler import _try_insert, day_frame, simulate

    pins: dict[str, list[Stop]] = {}
    for r in collect_any(reqs_now, "day_shift"):
        src, dst = r.params.get("from_date"), r.scope_date
        src_dp = next((x for x in base.days if x.date == src), None)
        dst_dp = next((x for x in base.days if x.date == dst), None)
        if src_dp is None or dst_dp is None or dst not in ctx.dates:
            continue
        frame = day_frame(ctx, ctx.dates.index(dst), base.hotel)
        seq = [_pin(it, exact=True) for it in dst_dp.items if it.kind in ("visit", "meal") and it.place_id]
        sm = simulate(ctx, frame, seq)
        known = {s.place_id: s for s in ctx.stops}      # 带上营业时间/预约信息，挪过去时才算得出“放不放得下”
        moved: dict[str, Stop] = {}
        for it in src_dp.items:
            if it.kind not in ("visit", "meal") or not it.place_id or is_keep(it, src, today) \
                    or it.booking.status == "reserved" or it.item_id in frozen_values(frozen):
                continue
            orig = known.get(it.place_id)
            stop = (orig.model_copy(update={"duration_min": hm(it.end) - hm(it.start), "duration_known": True,
                                            "meal_slot": ("lunch" if hm(it.start) < 15 * 60 else "dinner")
                                            if it.kind == "meal" else None})
                    if orig is not None else _pin(it, exact=False))
            trial, _, _ = _try_insert(ctx, frame, seq, stop, sm.score if sm.ok else 0.0)
            if trial is None:
                continue
            seq, sm = trial, simulate(ctx, frame, trial)
            moved[it.place_id] = stop
        starts = {lg.stop.place_id: lg.start for lg in sm.legs} if sm.ok else {}
        pins[dst] = [st.model_copy(update={"fixed_start": starts.get(st.place_id, st.fixed_start)}) for st in seq]
        pins[src] = [_pin(it, exact=True) for it in src_dp.items
                     if it.kind in ("visit", "meal") and it.place_id and it.place_id not in moved]
    return pins


def frozen_values(frozen: dict[str, DayPlan]) -> set[str]:
    return {it.item_id for dp in frozen.values() for it in dp.items}


def kept_conflicts(base: Itinerary, draft: Itinerary, today: Optional[str]) -> list[Violation]:
    """硬冲突中，只涉及“已完成/已预约/锁定”安排的那部分：重排解决不了，需要用户取舍。"""
    keep_ids = {it.item_id for d, it in base.all_items() if is_keep(it, d, today)}
    return [v for v in draft.hard_violations if v.item_ids and all(i in keep_ids for i in v.item_ids)]


def fixable_hard(base: Itinerary, draft: Itinerary, today: Optional[str]) -> int:
    return len(draft.hard_violations) - len(kept_conflicts(base, draft, today))


def conclude(base: Itinerary, draft: Itinerary, level: int, loc: Located, today: Optional[str] = None) -> ItineraryDiff:
    note = LEVEL_NOTE[level]
    kc = kept_conflicts(base, draft, today)
    rest = len(draft.hard_violations) - len(kc)
    if kc:
        note += (" 有 " + str(len(kc)) + " 项冲突来自你已预约/锁定的安排与当前要求之间的矛盾（" + "；".join(v.message for v in kc[:2]) +
                 "）。系统保留了这些安排，需要你决定：维持预约，或自行取消后再让我调整。")
    if rest:
        note += (f" 另有 {rest} 项冲突未能解决：这是启发式排程没有找到满足全部条件的安排，不代表一定无解。"
                 "可调整的方向：放宽预算或时间要求、把某些地点改为可选、修改返程时间。")
    reasons = dict(loc.affected)
    for _, it in draft.all_items():
        if it.item_id.startswith("it_alt_"):
            if any("再加几个" in n or "多安排" in n for n in (it.notes or [])):
                reasons["+" + it.item_id] = "按你“再安排一个/多安排”的要求补充的备选（不在你的收藏里），营业与预约信息需核验"
            else:
                reasons["+" + it.item_id] = "替代受影响的安排：系统补充的室内备选（不在你的收藏里），营业与预约信息需核验"
    if base.hotel and draft.hotel and base.hotel.place_id != draft.hotel.place_id:
        reasons["hotel"] = next((m for m in loc.base_hard if "上限" in m), draft.hotel.reason)
    return diff(base, draft, reasons, note)


def unchanged(base: Itinerary, reason: str = "") -> tuple[Itinerary, ItineraryDiff]:
    same = base.model_copy(deep=True, update={"status": "draft", "base_version": base.version, "change_reason": reason})
    return same, diff(base, same, scope_note="现有行程仍满足全部有效要求，无需修改。")


def replan(store: Store, hub: DataHub, user_id: str, trip_id: str, base: Itinerary, today: Optional[str] = None,
           extra_blocks: Optional[dict[str, dict[str, str]]] = None, invalidated: Optional[dict[str, str]] = None,
           touch_dates: Optional[list[str]] = None, reason: str = "") -> tuple[Itinerary, ItineraryDiff, list[str]]:
    """一步到位的封装（工作流里是分节点执行的同一套逻辑）。返回 (草案, 差异, 提示)。"""
    loc = locate(store, hub, user_id, trip_id, base, today, extra_blocks, invalidated, touch_dates)
    if loc.nothing_to_do:
        same, d = unchanged(base, reason)
        return same, d, loc.notes
    best: Optional[tuple[int, Itinerary, int]] = None
    for level in range(loc.start_level, MAX_LEVEL + 1):
        draft = replan_level(store, hub, user_id, trip_id, base, loc, level, today, extra_blocks, invalidated, reason)
        hard = len(draft.hard_violations)
        if best is None or hard < best[0]:
            best = (hard, draft, level)
        if fixable_hard(base, draft, today) == 0:
            break   # 没有冲突，或剩下的冲突扩大范围也解决不了
    _, draft, level = best  # type: ignore[misc]
    return draft, conclude(base, draft, level, loc, today), loc.notes
