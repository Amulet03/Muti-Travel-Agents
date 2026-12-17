"""一句话调整的根因回归：把某个地点换到另一天、把整天的活动平移、在某天加活动。

这组测试对应三条语义（不是 UI 文案）：
- “把 X 换到第二天” = 一条“X 必须在第二天”的要求（place_on），校验器要按天检查；
- “把第一天的活动换到第二天” = 整天平移（day_shift），只重排相关两天，其他天不动；
- “第二天再多安排/加一个” = 只往第二天加，不把候选地点塞到别的天；用户设的每日车程硬上限不被悄悄放宽。
"""
import pytest

from tests.conftest import D0, D1, D2, PRE, make_trip, resolve_ambiguous
from travel_agent.memory.feedback import parse_with_rules
from travel_agent.models import Booking, DayPlan, Itinerary, PlanItem, Requirement
from travel_agent.planning.common import build_context
from travel_agent.planning.replan import locate, replan_level
from travel_agent.planning.scheduler import plan
from travel_agent.planning.validator import validate


def _req(kind, params, **kw):
    return Requirement(user_id="u", trip_id="t", kind=kind, content=kind, params=params,
                       scope=kw.pop("scope", "trip"), **kw)


def _item(name, start, end, **kw):
    kw.setdefault("booking", Booking(required=False))
    kw.setdefault("hours_status", "confirmed")
    kw.setdefault("open_time", "08:00")
    kw.setdefault("close_time", "22:00")
    return PlanItem(kind=kw.pop("kind", "visit"), place_id=kw.pop("place_id", "p_" + name), name=name,
                    start=start, end=end, lat=kw.pop("lat", 40.09), lng=kw.pop("lng", 113.30),
                    indoor=kw.pop("indoor", True), **kw)


# --------------------------------------------------------------------------- 解析
def test_rules_parse_place_move_to_day():
    fp = parse_with_rules("把九龙壁换到第二天", D0, [D1, D2], [], ["九龙壁", "云冈石窟", "华严寺"])
    assert len(fp.ops) == 1
    o = fp.ops[0]
    assert (o.op, o.kind, o.scope, o.scope_date, o.params.get("name")) == ("add", "place_on", "day", D2, "九龙壁")


def test_rules_parse_whole_day_shift():
    fp = parse_with_rules("把第一天的活动换到第二天", D0, [D1, D2], [], ["九龙壁"])
    assert len(fp.ops) == 1
    o = fp.ops[0]
    assert (o.kind, o.scope, o.scope_date, o.params.get("from_date")) == ("day_shift", "day", D2, D1)


def test_rules_parse_named_place_into_day():
    fp = parse_with_rules("第二天去善化寺", D0, [D1, D2], [], ["善化寺", "九龙壁"])
    assert [(o.kind, o.scope, o.scope_date, o.params.get("name")) for o in fp.ops] == [("place_on", "day", D2, "善化寺")]


def test_rules_parse_add_unknown_place_keeps_the_name_for_resolution():
    fp = parse_with_rules("加个法华寺", D0, [D1, D2], [], ["九龙壁"])
    assert [(o.kind, o.params.get("name")) for o in fp.ops] == [("must_visit", "法华寺")]


# --------------------------------------------------------------------------- 校验
def test_validator_flags_place_on_wrong_day(svc):
    it = Itinerary(trip_id="t", city="大同", start_date=D1, end_date=D1,
                   days=[DayPlan(date=D1, items=[_item("九龙壁", "10:00", "11:00")])])
    reqs = [_req("place_on", {"name": "九龙壁"}, scope="day", scope_date=D2)]
    vs = validate(it, reqs, svc.hub(), today=D0)
    hard = {v.code for v in vs if v.severity == "hard"}
    assert "place_on_wrong_day" in hard


def test_validator_flags_place_on_missing(svc):
    it = Itinerary(trip_id="t", city="大同", start_date=D1, end_date=D1,
                   days=[DayPlan(date=D1, items=[_item("华严寺", "10:00", "11:00")])])
    reqs = [_req("place_on", {"name": "九龙壁"}, scope="day", scope_date=D2)]
    vs = validate(it, reqs, svc.hub(), today=D0)
    assert "place_on_missing" in {v.code for v in vs if v.severity == "hard"}


def test_validator_flags_day_shift_leftover(svc):
    it = Itinerary(trip_id="t", city="大同", start_date=D1, end_date=D2,
                   days=[DayPlan(date=D1, items=[_item("九龙壁", "10:00", "11:00", place_id="pl_1")]),
                         DayPlan(date=D2, items=[])])
    reqs = [_req("day_shift", {"from_date": D1}, scope="day", scope_date=D2)]
    vs = validate(it, reqs, svc.hub(), today=D0)
    assert "day_shift_leftover" in {v.code for v in vs if v.severity == "hard"}


# --------------------------------------------------------------------------- 局部重排的范围
def _planned(svc, **kw):
    trip = make_trip(svc, **kw)
    svc.import_demo(trip, with_priorities=True)
    resolve_ambiguous(svc, trip)
    svc.feedback(trip, "我不吃辣，总预算3000元，酒店每晚不超过400元", today=PRE)
    res = svc.plan_city(trip, "大同", today=PRE)
    assert res["pending"]["kind"] == "confirm_plan"
    assert svc.confirm(trip)["outcome"]["status"] == "saved"
    return trip


def test_place_move_replans_only_the_two_days(svc):
    trip = _planned(svc)
    v1 = svc.itinerary(trip)
    keep = [(x.name, x.start, x.end) for x in v1.days[1].items]          # 第二天原本的安排
    day1 = [(x.name, x.start, x.end) for x in v1.days[0].items]
    target = next(x for x in v1.days[0].items if x.kind == "visit")
    # 把第一天的一个景点换到第二天
    res = svc.feedback(trip, f"把{target.name}换到第二天", today=D1)
    assert res["pending"]["kind"] == "confirm_plan", res["outcome"]
    draft = svc.store.get_draft(res["outcome"]["draft_id"])["itinerary"]
    d2 = [x.name for x in draft.days[1].items]
    d1 = [x.name for x in draft.days[0].items]
    assert any(target.name in n for n in d2) and not any(target.name in n for n in d1)
    # 第二天原本的安排要么还在第二天，要么被明确记为“排不下”（不能悄悄漂到别的天）
    dropped = {u.name for u in draft.unscheduled}
    originals = {n for n, _, _ in keep if not n.startswith(("回酒店", "返程"))}
    assert originals <= set(d2) | dropped, (originals - set(d2) - dropped)
    assert not originals & set(d1)
    assert draft.hard_violations == []
    assert svc.confirm(trip)["outcome"]["status"] == "saved"
    v2 = svc.itinerary(trip)
    names_d2 = [x.name for x in v2.days[1].items]
    assert any(target.name in n for n in names_d2)
    assert not any(target.name in x.name for x in v2.days[0].items)


def test_day_shift_moves_what_fits_and_explains_the_rest(svc):
    """整天平移的语义：能挪过去的都挪过去，第二天放不下的留在原日并说明原因；
    其余安排（两天的其他项）一律保持原时刻，不能为了塞进去而重排。"""
    trip = _planned(svc)
    v1 = svc.itinerary(trip)
    movable = [x.name for x in v1.days[0].items if x.kind in ("visit", "meal") and x.place_id]
    assert movable
    res = svc.feedback(trip, "把第一天的活动换到第二天", today=D1)
    if not res.get("pending"):
        # 第二天完全没有空档：如实说明，行程和已确认要求都不动
        assert res["outcome"]["status"] == "conflict", res["outcome"]
        assert "没" in res["outcome"]["message"]
        assert svc.itinerary(trip).version == v1.version
        return
    assert res["pending"]["kind"] == "confirm_plan", res["outcome"]
    draft = svc.store.get_draft(res["outcome"]["draft_id"])["itinerary"]
    left = [x.name for x in draft.days[0].items if x.kind in ("visit", "meal") and x.place_id]
    moved = [n for n in movable if not any(n in x for x in left)]
    if left:
        # 能挪的挪了、挪不动的留在原日：软提示（不拦采用），而不是硬冲突
        assert moved, "一项都没挪动时应该直接报冲突、不出草案"
        assert any(v.code == "day_shift_partial" for v in draft.violations), \
            [v.message for v in draft.violations]
    else:
        d2 = [x.name for x in draft.days[1].items]
        for n in movable:
            assert any(n in x for x in d2), n
    # 两天的“没被点名的安排”必须原时刻保留
    for i, day in enumerate(v1.days):
        base_times = {x.name: (x.start, x.end) for x in day.items if x.kind in ("visit", "meal") and x.place_id
                      and x.name not in movable}
        for x in draft.days[i].items:
            if x.name in base_times:
                assert (x.start, x.end) == base_times[x.name], (x.name, x.start, x.end, base_times[x.name])


def test_day_shift_never_refills_the_source_day(svc):
    """平移腾空的第一天必须保持腾空：排程兜底和负载均衡都不能再往那天补收藏地点。

    曾经的现象：第二天挤不下时，排程器走“必去挤占预留餐”的兜底把所有开放日期都试一遍，
    把地点塞回第一天、顶掉第一天的必去餐厅；负载均衡又会把别的天的景点搬进第一天。
    校验器随后报 day_shift_leftover——用户看到的就是“让它换到第二天，结果没换成”。
    """
    trip = _planned(svc)
    v1 = svc.itinerary(trip)
    src_ids = {x.place_id for x in v1.days[0].items if x.kind in ("visit", "meal") and x.place_id}
    assert src_ids
    res = svc.feedback(trip, "把第一天的活动换到第二天", today=D1)
    if not res.get("pending"):
        assert "没" in res["outcome"]["message"] and svc.itinerary(trip).version == v1.version
        return
    draft = svc.store.get_draft(res["outcome"]["draft_id"])["itinerary"]
    assert not any(v.code == "day_shift_leftover" for v in draft.hard_violations), \
        [v.message for v in draft.hard_violations]
    # 留在第一天的只能是“第二天放不下”的那些；被挪走或新补进来的收藏地点都不该出现在第一天
    day1_ids = {x.place_id for x in draft.days[0].items if x.place_id}
    assert day1_ids <= src_ids, "第一天冒出了原本不在那天的收藏地点：%s" % (day1_ids - src_ids)


def test_fill_day_adds_only_to_the_named_day(svc):
    trip = _planned(svc)
    v1 = svc.itinerary(trip)
    scheduled = {x.place_id for _, x in v1.all_items() if x.place_id}
    pool = [p for p in svc.places(trip) if p.category in ("attraction", "restaurant") and p.poi
            and p.place_id not in scheduled and p.priority != "skip"]
    if not pool:
        pytest.skip("演示数据里没有未安排的地点，无法测试“再加一个”")
    d1 = [x.name for x in v1.days[0].items]
    res = svc.feedback(trip, "第二天再安排一个地点", today=D1)
    assert res["pending"]["kind"] == "confirm_plan", res["outcome"]
    draft = svc.store.get_draft(res["outcome"]["draft_id"])["itinerary"]
    # 新加的只出现在第二天；第一天没有冒出新地点
    day2_new = [x for x in draft.days[1].items if x.place_id and x.place_id not in {y.place_id for y in v1.days[1].items}]
    day1_new = [x for x in draft.days[0].items if x.place_id and x.place_id not in {y.place_id for y in v1.days[0].items}]
    assert day2_new and not day1_new, (day2_new, day1_new)
    assert draft.hard_violations == []


def test_fill_does_not_relax_the_users_hard_daily_travel_cap(svc):
    trip = _planned(svc)
    svc.feedback(trip, "每天路上不超过120分钟", today=D1)
    res = svc.feedback(trip, "第二天再多安排一个地点", today=D1)
    assert res["pending"]["kind"] == "confirm_plan", res["outcome"]
    draft = svc.store.get_draft(res["outcome"]["draft_id"])["itinerary"]
    assert not [v for v in draft.hard_violations if v.code == "travel_daily"], \
        [v.message for v in draft.hard_violations]
    if res["outcome"].get("status") == "awaiting_confirm":
        assert draft.hard_violations == []


def test_add_place_not_in_collection_is_resolved_from_map(svc):
    trip = _planned(svc)
    res = svc.feedback(trip, "加个法华寺", today=D1)
    places = {p.name: p for p in svc.places(trip)}
    assert "法华寺" in places and places["法华寺"].poi is not None
    assert res["pending"]["kind"] == "confirm_plan", res["outcome"]
    draft = svc.store.get_draft(res["outcome"]["draft_id"])["itinerary"]
    assert any("法华寺" in x.name for _, x in draft.all_items())


def test_fill_stops_after_the_requested_count(svc):
    trip = _planned(svc)
    v1 = svc.itinerary(trip)
    scheduled = {x.place_id for _, x in v1.all_items() if x.place_id}
    pool = [p for p in svc.places(trip) if p.category == "attraction" and p.poi
            and p.place_id not in scheduled and p.priority != "skip"]
    if len(pool) < 2:
        pytest.skip("演示数据里没有足够未安排的地点")
    res = svc.feedback(trip, "第二天再加一个景点", today=D1)
    assert res["pending"]["kind"] == "confirm_plan", res["outcome"]
    draft = svc.store.get_draft(res["outcome"]["draft_id"])["itinerary"]
    old = {x.place_id for x in v1.days[1].items if x.place_id}
    new = [x for x in draft.days[1].items if x.place_id and x.place_id not in old and x.kind == "visit"]
    assert len(new) <= 1
