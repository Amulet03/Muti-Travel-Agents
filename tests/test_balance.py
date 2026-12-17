"""跨日负载均衡：不删安排、不拉长停留，只做有界的跨日移动与交换。"""
from tests.conftest import PRE


def _setup(svc, trip):
    from travel_agent.planning.common import Stop, build_context
    from travel_agent.planning.scheduler import day_frame
    user = svc.store.get_trip(trip)["user_id"]
    ctx = build_context(svc.store, svc.hub(), user, trip, "大同", today=PRE)
    frames = {d: day_frame(ctx, i, None) for i, d in enumerate(ctx.dates)}
    return ctx, frames


def _stops(ctx, n=4):
    from travel_agent.planning.common import Stop
    lat, lng = (ctx.station.lat, ctx.station.lng) if ctx.station else ctx.anchor   # 车站附近，接驳≈0
    return [Stop(place_id=f"pt{i}", name=f"测试点{i}", category="attraction", lat=lat, lng=lng,
                 duration_min=90, priority="optional") for i in range(n)]


def test_overloaded_day_is_rebalanced_without_dropping_stops(svc, planned):
    from travel_agent.planning.balance import itinerary_metrics, rebalance
    ctx, frames = _setup(svc, planned)
    dates = ctx.dates
    visits = _stops(ctx)
    seqs = {d: [] for d in dates}
    seqs[dates[0]] = list(visits)      # 第一天塞满，其余天全空
    before = itinerary_metrics(ctx, frames, seqs, dates)
    assert before is not None
    n_before = sum(1 for d in dates for s in seqs[d])

    notes, info = rebalance(ctx, frames, seqs, dates)
    after = itinerary_metrics(ctx, frames, seqs, dates)
    n_after = sum(1 for d in dates for s in seqs[d])

    assert n_after == n_before                                    # 不靠删安排改善指标
    assert after["variance"] < before["variance"]                 # 负载更均衡
    assert after["gap"] <= before["gap"]
    assert any("跨日" in n for n in notes)
    assert info["evals"] > 0
    # 每个测试点都还在，且没有被拉长
    assert sorted(s.place_id for d in dates for s in seqs[d]) == sorted(s.place_id for s in visits)
    assert all(s.duration_min == 90 for d in dates for s in seqs[d])


def test_balance_reports_why_nothing_changed_instead_of_claiming_optimal(svc, planned):
    """没有可移动项时，如实说明是有界搜索没找到，而不是声称已经最优。"""
    from travel_agent.planning.balance import rebalance
    ctx, frames = _setup(svc, planned)
    dates = ctx.dates
    seqs = {d: [] for d in dates}
    notes, _ = rebalance(ctx, frames, seqs, dates)
    assert notes and "有界搜索" in notes[0]


def test_daily_load_and_gap_are_reported_in_itinerary_metrics(svc, planned):
    from travel_agent.planning.common import build_context
    from travel_agent.planning.scheduler import plan
    ctx = build_context(svc.store, svc.hub(), svc.store.get_trip(planned)["user_id"], planned, "大同", today=PRE)
    itin = plan(ctx, base_version=0, reason="测试")
    m = itin.metrics
    assert "day_loads" in m and "max_idle_gap_min" in m
    assert len(m["day_loads"]) == len(itin.days)
    assert all(0 <= v <= 1 for v in m["day_loads"].values())
