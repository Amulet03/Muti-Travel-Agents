"""路程上限、行程质量指标、时长线索、酒店报价、高德详情解析。"""
from datetime import date

import pytest

from tests.conftest import D1, D2, PRE, make_trip, resolve_ambiguous
from travel_agent.memory.requirements import effective
from travel_agent.models import (Booking, CandidatePlace, DayPlan, HotelChoice, Itinerary, PlanItem, POI, Requirement, Transit)
from travel_agent.planning.common import PlanContext, Stop, TravelLimits, build_context, duration_from_hints, hm, stop_from_place
from travel_agent.planning.scheduler import day_frame, plan, simulate
from travel_agent.planning.validator import validate
from travel_agent.providers.hub import DataHub


class StubHub:
    """按固定分钟/距离返回“算路结果”，用来单独检验排程器的路程规则。"""
    is_real = True

    def __init__(self, minutes=100, dist_m=120_000):
        self.minutes, self.dist_m, self.calls = minutes, dist_m, 0

    def route(self, a, b, mode=None):
        if a is None or b is None:
            return Transit()
        self.calls += 1
        return Transit(minutes=self.minutes, distance_m=self.dist_m, mode="taxi", basis="routed", source="stub")


def stop(name, priority="optional", pid=None, **kw):
    return Stop(place_id=pid or f"p_{name}", name=name, category="attraction", lat=40.0, lng=113.0, indoor=True,
                duration_min=60, duration_known=True, priority=priority, **kw)


HOTEL = HotelChoice(place_id="h", name="酒店", lat=40.0, lng=113.0)


def ctx_with(hub, **kw):
    return PlanContext(trip_id="t", city="大同", dates=[D1], people=1, reqs=[], stops=[], hotels=[HOTEL], hub=hub,
                       limits=TravelLimits.from_config(), anchor=(40.0, 113.0), **kw)


def test_leg_limit_rejects_optional_but_keeps_must_with_note(env):
    ctx = ctx_with(StubHub(minutes=100, dist_m=120_000))     # 单段 100 分钟 / 120 公里
    ctx.limits = TravelLimits(max_leg_min=75, max_leg_km=60, max_daily_travel_min=600, max_share=0.4, far_km=20)  # 只检验单段规则
    fr = day_frame(ctx, 0, HOTEL)
    assert not simulate(ctx, fr, [stop("远郊可选", "optional")], new_stop=stop("远郊可选")).ok
    sim = simulate(ctx, fr, [stop("远郊必去", "must")], new_stop=stop("远郊必去"))
    assert sim.ok and any("超过默认路程上限" in t for _, t in sim.notes)      # 必去照排，但明确说明
    close = ctx_with(StubHub(minutes=30, dist_m=15_000))
    close.limits = ctx.limits
    assert simulate(close, day_frame(close, 0, HOTEL), [stop("附近", "optional")], new_stop=stop("附近")).ok


def test_daily_travel_limit_blocks_further_stops(env):
    ctx = ctx_with(StubHub(minutes=80, dist_m=60_000))
    ctx.limits = TravelLimits(max_leg_min=200, max_leg_km=500, max_daily_travel_min=200, max_share=0.9, far_km=20)
    fr = day_frame(ctx, 0, HOTEL)
    a, b = stop("A"), stop("B")
    assert simulate(ctx, fr, [a], new_stop=a).ok                      # 去 80 + 回 80 = 160，未超 200
    sim = simulate(ctx, fr, [a, b], new_stop=b)
    assert not sim.ok and "超过 200 分钟" in sim.reason               # 再加一站就是 240


def test_travel_limit_from_user_requirement(env):
    from travel_agent.memory.feedback import parse_with_rules
    from travel_agent.memory.requirements import Ledger
    from travel_agent.storage.db import get_store
    st = get_store()
    st.create_trip("t", "u")
    led = Ledger(st, "u", "t")
    fp = parse_with_rules("每天路上不超过90分钟", D1, [D1], [])
    led.apply(fp.ops, "每天路上不超过90分钟")
    req = effective(led.active(), "travel_limit")
    assert req.params == {"max_daily_travel_min": 90}
    lim = TravelLimits.from_config().overridden(req)
    assert lim.max_daily_travel_min == 90 and lim.max_leg_min == TravelLimits.from_config().max_leg_min


def test_validator_reports_leg_and_daily_limits(env):
    hub = StubHub(minutes=100, dist_m=90_000)
    tr = Transit(minutes=100, distance_m=90_000, mode="taxi", basis="routed")
    items = [PlanItem(kind="visit", place_id="a", name="A", start="09:00", end="10:00", lat=40.0, lng=113.0, indoor=True),
             PlanItem(kind="visit", place_id="b", name="B", start="11:40", end="12:40", lat=40.5, lng=113.5, indoor=True,
                      transit_from_prev=tr),
             PlanItem(kind="visit", place_id="c", name="C", start="14:20", end="15:20", lat=41.0, lng=114.0, indoor=True,
                      transit_from_prev=tr)]
    it = Itinerary(trip_id="t", city="大同", start_date=D1, end_date=D1, days=[DayPlan(date=D1, items=items)])
    req = Requirement(user_id="u", trip_id="t", kind="travel_limit", content="单程不超过60分钟", scope="trip",
                      params={"max_leg_min": 60, "max_daily_travel_min": 120})
    codes = {v.code for v in validate(it, [req], hub)}
    assert {"travel_leg", "travel_daily"} <= codes
    soft = {v.code for v in validate(it, [], hub) if v.severity == "soft"}
    assert "travel_share" in soft or "travel_leg" in soft              # 没有用户要求时只提醒


def test_duration_from_note_hints(env):
    assert duration_from_hints(["建议留3小时"]) == 180
    assert duration_from_hints(["建议半天"]) == 180
    assert duration_from_hints(["20分钟够了"]) == 20
    assert duration_from_hints(["2-3小时"]) == 150
    assert duration_from_hints(["晚上去"]) is None
    p = CandidatePlace(name="云冈石窟", category="attraction", city="大同", duration_hints=["建议留3小时"],
                       poi=POI(poi_id="nope", name="云冈石窟", lat=40.1, lng=113.1))
    s = stop_from_place(p, DataHub())
    assert s.duration_min == 180 and s.duration_known and s.duration_source == "note_hint"


def test_unset_places_are_not_scheduled_once_anything_is_marked(svc):
    trip = make_trip(svc)
    svc.import_demo(trip)
    for p in svc.places(trip):
        if p.match_status == "ambiguous":
            svc.select_branch(p.place_id, p.poi_candidates[0].poi_id)
    ctx = build_context(svc.store, svc.hub(), "u1", trip, "大同")
    assert ctx.stops and not any("还没标注" in w for _, _, w in ctx.excluded)      # 全都没标：按可选处理
    first = next(p for p in svc.places(trip) if p.city == "大同" and p.poi)
    svc.set_priority(first.place_id, "must")
    ctx = build_context(svc.store, svc.hub(), "u1", trip, "大同")
    assert any("还没标注" in w for _, _, w in ctx.excluded)                        # 标了一个：其余未标注的不再自动排


def test_quoted_hotel_beats_unknown_price(env):
    """用户已经查/登记过房价时，同样可行的候选里应推荐有报价的那家，而不是显示“房价未知”。"""
    quoted = HotelChoice(place_id="hq", name="有报价酒店", lat=40.0, lng=113.0, nightly_price=135, price_by_date={D1: 135.0},
                         price_status="confirmed")
    unknown = HotelChoice(place_id="hu", name="没报价酒店", lat=40.0, lng=113.0)
    ctx = PlanContext(trip_id="t", city="大同", dates=[D1, D2], people=1, reqs=[], stops=[stop("必去", "must")],
                      hotels=[unknown, quoted], hub=StubHub(minutes=20, dist_m=10_000),
                      limits=TravelLimits.from_config(), anchor=(40.0, 113.0))
    it = plan(ctx)
    assert it.hotel.place_id == "hq" and it.hotel.nightly_price == 135


def test_hotel_quote_flows_into_cost_and_status(svc):
    trip = make_trip(svc)
    svc.import_demo(trip, with_priorities=True)
    resolve_ambiguous(svc, trip)
    svc.store.update_trip(trip, city="大同")
    cands = svc.hotel_candidates(trip)
    h = cands[0]
    assert h.price_status == "demo"                                          # 演示价，未登记真实报价
    svc.set_hotel_quote(trip, h.place_id, D1, 300)
    h2 = next(x for x in svc.hotel_candidates(trip) if x.place_id == h.place_id)
    assert h2.price_by_date == {D1: 300.0} and h2.nightly_price == 300 and h2.price_status == "confirmed"
    assert "用户查询后填写" in h2.quote_note
    ctx = build_context(svc.store, svc.hub(), "u1", trip, "大同", preferred_hotel_id=h.place_id)
    it = plan(ctx)
    assert it.hotel.place_id == h.place_id and it.cost.hotel == 300          # 2 人按 1 间房计
    assert not any("酒店价格未知" in n for n in it.cost.notes)


def test_parse_quote_text(svc):
    trip = make_trip(svc)
    svc.import_demo(trip, with_priorities=True)
    svc.store.update_trip(trip, city="大同")
    done, bad = svc.parse_quote_text(trip, "演示酒店·古城东街店 12-05 328元\n看不懂的一行")
    assert len(done) == 1 and "演示酒店·古城东街店" in done[0] and "328" in done[0]
    assert bad == ["看不懂的一行"]
    h = next(x for x in svc.hotel_candidates(trip) if x.name == "演示酒店·古城东街店")
    assert h.price_by_date == {D1: 328.0}


class DetailMaps:
    is_real = True

    def __init__(self, business, poi_type="餐饮服务;中餐厅;综合酒楼"):
        self.business, self.poi_type, self.calls = business, poi_type, 0

    def poi_detail(self, poi_id):
        self.calls += 1
        return {"business": self.business, "type": self.poi_type}


def test_place_info_parses_amap_detail_and_caches(env):
    m = DetailMaps({"opentime_week": "周一至周日 07:00-09:30,11:00-14:00,17:00-21:00", "cost": "71.00", "rating": "4.4"})
    hub = DataHub(maps=m)
    poi = POI(poi_id="B0x", name="凤临阁", type="餐饮服务;中餐厅;综合酒楼", lat=40.09, lng=113.3)
    info = hub.place_info(poi)
    assert (info["open"], info["close"]) == ("07:00", "21:00")               # 多个时段取最早开门/最晚关门
    assert info["avg_meal_cost"] == 71.0 and info["rating"] == 4.4 and info["indoor"] is True
    assert "高德 POI 详情" in info["source"] and info["status"] == "unverified"   # 明确标为未核实的参考
    hub.place_info(poi)
    assert m.calls == 1                                                       # 详情落库缓存，不重复请求
    m2 = DetailMaps({"opentime_week": "周一至周日 08:30-17:30"}, poi_type="风景名胜;风景名胜;世界遗产")
    info2 = DataHub(maps=m2).place_info(POI(poi_id="B0y", name="云冈石窟", type="风景名胜;风景名胜;世界遗产", lat=40.1, lng=113.1))
    assert (info2["open"], info2["close"]) == ("08:30", "17:30") and info2["avg_meal_cost"] is None


def test_closed_weekday_is_parsed_from_detail(env):
    from travel_agent.providers.hub import parse_opentime
    open_s, close_s, closed, raw = parse_opentime({"opentime_week": "周二至周日 09:00-17:00；每周一闭馆"})
    assert (open_s, close_s) == ("09:00", "17:00") and closed == [0]


def test_empty_day_gets_a_hint_about_pending_places(svc):
    trip = make_trip(svc)
    svc.import_demo(trip)
    for p in svc.places(trip):
        if p.match_status == "ambiguous":
            svc.select_branch(p.place_id, p.poi_candidates[0].poi_id)
    first = next(p for p in svc.places(trip) if p.city == "大同" and p.poi)
    svc.set_priority(first.place_id, "must")          # 标了一个之后，其余“未标注”的地点不再自动排
    ctx = build_context(svc.store, svc.hub(), "u1", trip, "大同")
    assert ctx.pending["unset"] > 0
    it = plan(ctx)
    empty = [dp for dp in it.days if not any(x.kind == "visit" for x in dp.items)]
    assert empty and all(dp.tips for dp in empty)
    assert "标注意愿" in empty[0].tips[0] and "填满空档" in empty[0].tips[0]
    full = [dp for dp in it.days if any(x.kind == "visit" for x in dp.items)]
    assert all(not any("还没有可排" in t for t in dp.tips) for dp in full)   # 有安排的日期不加“没有可排”的提示


def test_early_station_wait_gets_a_hint(svc):
    trip = make_trip(svc)                      # 第 2 天 18:30 返程
    svc.import_demo(trip, with_priorities=True)
    resolve_ambiguous(svc, trip)
    svc.feedback(trip, "总预算3000元", today=PRE)
    ctx = build_context(svc.store, svc.hub(), "u1", trip, "大同")
    it = plan(ctx)
    last = it.days[-1]
    dep = next((x for x in last.items if x.kind == "depart"), None)
    assert dep and (hm(dep.end) - hm(dep.start)) >= 90          # 提前到车站
    assert any("到车站" in t and "返程前" in t for t in last.tips)


def test_time_input_is_tolerant():
    """用户手填的时间写法五花八门，不能因为少一个冒号就让整个规划崩掉。"""
    from travel_agent.planning.common import norm_time, parse_hm
    assert parse_hm("10") == 600
    assert parse_hm("930") == 570
    assert parse_hm("9:30") == 570
    assert parse_hm("9点30") == 570
    assert parse_hm("9点半") == 540
    assert parse_hm("下午6:30") == 1110
    assert parse_hm("12：30") == 750                      # 全角冒号（真实用户输入）
    assert parse_hm("abc") is None and parse_hm("25:00") is None and parse_hm("") is None
    assert norm_time("12：30") == "12:30" and norm_time("930") == "09:30"


def test_save_params_normalizes_and_rejects_garbage(svc):
    trip = make_trip(svc, arrive_time="10", return_time="下午6:30")
    assert svc.store.get_trip(trip)["params"].arrive_time == "10:00"
    assert svc.store.get_trip(trip)["params"].return_time == "18:30"
    from travel_agent.models import TripParams
    with pytest.raises(ValueError, match="看不懂"):
        svc.set_params(trip, TripParams(origin="北京", start_date=D1, end_date=D2, arrive_time="二十五点"))


def test_trip_with_bare_hour_arrival_plans_without_crash(svc):
    """回归：arrive_time 只写“10”时，排程与校验都不能抛 ValueError。"""
    trip = make_trip(svc, arrive_time="10")
    svc.import_demo(trip, with_priorities=True)
    resolve_ambiguous(svc, trip)
    ctx = build_context(svc.store, svc.hub(), "u1", trip, "大同")
    it = plan(ctx)
    assert it.days
    vs = validate(it, [], svc.hub(), return_time=ctx.return_time, arrive_time=ctx.arrive_time, limits=ctx.limits)
    assert all(v.code != "invalid_time" for v in vs)


def test_day_scoped_must_visit_is_not_dropped(svc):
    """"第二天要去吃凤临阁"带日期，不能被当成“本次旅行没有必去”而整条漏掉。"""
    trip = make_trip(svc)
    svc.import_demo(trip)
    names = {p.name for p in svc.places(trip) if p.city == "大同" and p.poi and p.category == "attraction"}
    target = sorted(names)[0]
    led = svc.ledger(trip)
    from travel_agent.models import ChangeOp
    led.apply([ChangeOp(op="add", kind="must_visit", content=f"第二天要去{target}", params={"name": target},
                        scope="day", scope_date=D2, strength="hard")], f"第二天要去{target}")
    ctx = build_context(svc.store, svc.hub(), "u1", trip, "大同")
    stop = next(s for s in ctx.stops if s.name == target)
    assert stop.priority == "must"            # 不再因为带日期而漏掉
    assert ctx.must_on.get(target) == D2      # 并且优先排到要求的那一天


def test_user_asking_for_a_fuller_day_relaxes_the_daily_travel_cap(env):
    """“这天多排点”是用户明确的要求：日均车程上限不能把新地点全挡掉，否则说了等于没改。"""
    ctx = ctx_with(StubHub(minutes=50, dist_m=30_000))
    ctx.limits = TravelLimits(max_leg_min=75, max_leg_km=60, max_daily_travel_min=180, max_share=0.9, far_km=20)
    fr = day_frame(ctx, 0, HOTEL)
    a, b, c = stop("A"), stop("B"), stop("C")
    assert simulate(ctx, fr, [a, b], new_stop=b).ok                    # 去 50+50+回 50 = 150，未超 180
    assert not simulate(ctx, fr, [a, b, c], new_stop=c).ok             # 再加一站 200 > 180：默认拒绝
    ctx.full_days = {D1}
    assert simulate(ctx, fr, [a, b, c], new_stop=c).ok                 # 用户要求更充实：放宽到 300


def test_pinned_item_a_few_minutes_late_is_not_a_conflict(env):
    """原行程里已有的安排只保持顺序，路况估算差几分钟不该被判成“赶不上”。"""
    ctx = ctx_with(StubHub(minutes=5, dist_m=2_000))
    fr = day_frame(ctx, 0, HOTEL)
    a = Stop(place_id="p_A", name="A", category="attraction", lat=40.0, lng=113.0, indoor=True,
             duration_min=115, duration_known=True)            # 09:05 到 A，待到 11:00
    keep = PlanItem(item_id="it_b", kind="visit", place_id="b", name="B", start="11:00", end="12:00", lat=40.1, lng=113.1)
    pinned = Stop(place_id="b", name="B", category="attraction", lat=40.1, lng=113.1, duration_min=60, duration_known=True,
                  fixed_start=11 * 60, source_item=keep)
    sim = simulate(ctx, fr, [a, pinned])
    assert sim.ok and sim.legs[1].start == 11 * 60 + 5                # 11:05 开始，2 分钟误差不算冲突
    hard = Stop(place_id="c", name="C", category="attraction", lat=40.1, lng=113.1, duration_min=60, duration_known=True,
                fixed_start=11 * 60)
    assert not simulate(ctx, fr, [a, hard]).ok                        # 用户自己定的时刻仍然是硬约束
