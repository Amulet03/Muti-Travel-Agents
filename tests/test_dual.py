"""Planner–Critic：动作由 Planner 提出、由 Python 工具执行、由独立校验器与 Critic 复核。"""
from tests.conftest import PRE


def _ctx(svc, trip, itin):
    from travel_agent.planning.common import build_context
    user = svc.store.get_trip(trip)["user_id"]
    return build_context(svc.store, svc.hub(), user, trip, itin.city, today=PRE,
                         dates=[d.date for d in itin.days],
                         reqs=svc.ledger(trip).active())


def test_action_is_executed_by_tools_and_reviewed_by_critic(svc, planned):
    from travel_agent.planning.dual import Critique, PlanAction, PlannerOut, run_dual
    itin = svc.itinerary(planned)
    ctx = _ctx(svc, planned, itin)
    user = svc.store.get_trip(planned)["user_id"]
    calls = {"p": 0, "c": 0}
    from travel_agent.planning.common import Stop
    lat, lng = ctx.anchor
    ctx.stops.append(Stop(place_id="pt_agent", name="智能体候选点", category="attraction", lat=lat, lng=lng,
                          duration_min=60, priority="optional"))
    target = type("U", (), {"place_id": "pt_agent"})()
    day = min(itin.days, key=lambda dp: len(dp.items)).date

    def planner(c, cur, violations, reqs, trace):
        calls["p"] += 1
        if calls["p"] == 1:
            return PlannerOut(actions=[PlanAction(action="add", target_ids=[target.place_id], scope=day,
                                                  reason="把没排进去的地点补上")])
        return PlannerOut(actions=[PlanAction(action="finish")])

    def critic(c, cur, violations, reqs, trace):
        calls["c"] += 1
        return Critique(verdict="pass", evidence=[{"code": v.code} for v in violations[:2]])

    new, info = run_dual(svc.store, user, planned, ctx, itin, itin, PRE, svc.ledger(planned).active(),
                         planner=planner, critic=critic)
    assert info["mode"] == "test-double" and info["verdict"] == "pass"
    tool = [t for t in info["trace"] if t["stage"] == "tools"][0]
    assert tool["accepted"] is True and tool["results"][0].startswith("已把")
    assert calls["c"] == 1
    assert sum(1 for _, it in new.all_items() if it.place_id) >= sum(1 for _, it in itin.all_items() if it.place_id)


def test_planner_cannot_delete_stops_to_improve_metrics(svc, planned):
    from travel_agent.planning.dual import Critique, PlanAction, PlannerOut, run_dual
    itin = svc.itinerary(planned)
    ctx = _ctx(svc, planned, itin)
    user = svc.store.get_trip(planned)["user_id"]
    victim = next(it for _, it in itin.all_items() if it.kind == "visit" and it.place_id)

    def planner(c, cur, violations, reqs, trace):
        return PlannerOut(actions=[PlanAction(action="remove", target_ids=[victim.place_id], scope="")])

    new, info = run_dual(svc.store, user, planned, ctx, itin, itin, PRE, svc.ledger(planned).active(),
                         planner=planner, critic=lambda *a: Critique(verdict="pass"))
    assert any(t.get("stage") == "guard" for t in info["trace"])
    assert sum(1 for _, it in new.all_items() if it.place_id) == sum(1 for _, it in itin.all_items() if it.place_id)


def test_bad_model_output_degrades_to_rule_mode(svc, planned):
    from travel_agent.planning.dual import run_dual
    itin = svc.itinerary(planned)
    ctx = _ctx(svc, planned, itin)
    user = svc.store.get_trip(planned)["user_id"]

    def broken(*a):
        raise ValueError("模型输出不是合法 JSON")

    new, info = run_dual(svc.store, user, planned, ctx, itin, itin, PRE, svc.ledger(planned).active(), planner=broken)
    assert info["mode"] == "rule" and "未验证" in info["notes"][0]
    assert new is itin


def test_without_model_the_result_is_labelled_rule_mode(svc, planned):
    from travel_agent.planning.dual import run_dual
    itin = svc.itinerary(planned)
    ctx = _ctx(svc, planned, itin)
    user = svc.store.get_trip(planned)["user_id"]
    new, info = run_dual(svc.store, user, planned, ctx, itin, itin, PRE, svc.ledger(planned).active())
    assert info["mode"] == "rule" and new is itin


def test_review_rebuilds_sequence_with_meal_items(svc, planned):
    """行程里的“就近自行安排”没有 meal_slot 字段（PlanItem 不记录餐次），
    重建序列时必须按时间推断，而不是直接 AttributeError 把规划请求打挂。"""
    from travel_agent.planning.dual import seqs_from

    from travel_agent.models import PlanItem

    itin = svc.itinerary(planned)
    day0 = itin.days[0]
    # 复现：用户行程里有一条“自行安排”的餐（place_id 为空）
    day0.items.append(PlanItem(item_id="m_test", kind="meal", name="午餐（就近自行安排）",
                               start="12:00", end="13:00", lat=None, lng=None))
    ctx = _ctx(svc, planned, itin)
    seqs = seqs_from(ctx, itin, itin.hotel)
    assert set(seqs) == {d.date for d in itin.days}
    ph = [s for s in seqs[day0.date] if getattr(s, "placeholder", False)]
    assert ph, "自行安排的餐应当被还原成占位 Stop"


def test_recommended_meal_is_shifted_to_a_reachable_time():
    """换成就近餐厅后坐标变了，必须顺延到“到得了”的时刻，不能再留下 0 分钟空档。"""
    from travel_agent.models import PlanItem, Transit
    from travel_agent.planning.scheduler import _recommend_meals

    class Maps:
        is_real = True

    class Hub:
        maps = Maps()

        def nearby_meals(self, loc, radius=1200):
            return [{"poi_id": "b1", "name": "某面馆", "lat": 40.1, "lng": 113.1, "rating": 4.6, "cost": 30}]

        def route(self, a, b, mode=None):
            return Transit(minutes=10, distance_m=800, mode="walk", basis="routed")

    ctx = type("C", (), {"hub": Hub(), "people": 2})()
    items = [
        PlanItem(item_id="a", kind="visit", name="上一站", start="10:00", end="11:00", lat=40.0, lng=113.0),
        PlanItem(item_id="m", kind="meal", name="午餐（就近自行安排）", start="11:00", end="12:00", lat=None, lng=None),
        PlanItem(item_id="n", kind="visit", name="下一站", start="13:00", end="14:00", lat=40.2, lng=113.2),
    ]
    out = _recommend_meals(ctx, items, set(), None)
    meal = out[1]
    assert meal.name.startswith("就近推荐：")
    assert meal.start == "11:10", meal.start          # 11:00 + 10 分钟路程
    assert meal.end == "12:10"
    assert out[2].transit_from_prev.minutes == 10     # 下一站从这家店出发重新算


def test_critic_feedback_reaches_planner_and_changes_action(svc, planned, monkeypatch):
    """真实序列化和执行器；只替换模型传输，第二轮根据建议选择有效日期。"""
    import json
    from travel_agent.llm import client
    from travel_agent.planning.common import Stop
    from travel_agent.planning.dual import run_dual

    itin = svc.itinerary(planned)
    ctx = _ctx(svc, planned, itin)
    user = svc.store.get_trip(planned)["user_id"]
    lat, lng = ctx.anchor
    ctx.stops.append(Stop(place_id="retry_candidate", name="改期测试点", category="attraction",
                          lat=lat, lng=lng, duration_min=60, priority="optional"))
    day = min(itin.days, key=lambda d: len(d.items)).date
    prompts = []
    marker = "上轮评审与执行记录（JSON）：\n"

    class Model:
        is_real = True
        name = "scripted-review"

        def complete(self, task, system, user, replay_id=""):
            if task == "planner.actions":
                prompts.append(user)
                date = "2020-01-01"
                if marker in user:
                    data = json.loads(user.split(marker)[-1])
                    date = data["critic"]["requested_fix"][0].split("改到")[1]
                reply = {"actions": [{"action": "add", "target_ids": ["retry_candidate"], "scope": date}]}
            else:
                assert task == "critic.review"
                reply = ({"verdict": "revise", "issues": [{"code": "missing"}],
                          "evidence": [{"date": day}], "requested_fix": ["改到" + day]}
                         if len(prompts) == 1 else {"verdict": "pass"})
            return json.dumps(reply), client.Usage()

    monkeypatch.setattr(client, "_client", Model())
    new, info = run_dual(svc.store, user, planned, ctx, itin, itin, PRE, svc.ledger(planned).active())
    assert len(prompts) == 2 and marker not in prompts[0]
    data = json.loads(prompts[1].split(marker)[-1])
    assert data["critic"] == {"verdict": "revise", "requested_fix": ["改到" + day],
                              "issues": [{"code": "missing"}], "evidence": [{"date": day}]}
    assert data["attempts"][0]["result"].startswith("未执行")
    assert data["attempts"][0]["target_ids"] == ["retry_candidate"]
    tools = [x for x in info["trace"] if x["stage"] == "tools"]
    assert "feedback_from_round" not in tools[0] and tools[1]["feedback_from_round"] == 0
    assert tools[1]["accepted"] and tools[1]["results"][0].startswith("已把")
    assert any(d == day and it.place_id == "retry_candidate" for d, it in new.all_items())
    assert not any(it.place_id == "retry_candidate" for _, it in itin.all_items())


def test_attempt_history_bounded_and_isolated(svc, planned):
    from travel_agent.planning.dual import Critique, PlanAction, PlannerOut, run_dual

    itin = svc.itinerary(planned)
    ctx = _ctx(svc, planned, itin)
    user = svc.store.get_trip(planned)["user_id"]
    seen = []

    def planner(*args, feedback=None):
        seen.append(feedback)
        if feedback and len(feedback["attempts"]) == 2:
            return PlannerOut(actions=[PlanAction(action="finish")], note="没有其他可行日期")
        return PlannerOut(actions=[PlanAction(action="add", target_ids=["unknown"], scope=str(len(seen)))])

    def critic(*args):
        return Critique(verdict="revise", requested_fix=[str(len(seen))])

    for _ in range(2):
        seen.clear()
        _, info = run_dual(svc.store, user, planned, ctx, itin, itin, PRE, svc.ledger(planned).active(),
                           planner=planner, critic=critic)
        assert len(seen) == 3 and seen[0] is None
        assert [f["critic"]["requested_fix"] for f in seen[1:]] == [["1"], ["2"]]
        assert [a["scope"] for a in seen[-1]["attempts"]] == ["1", "2"]
        assert info["trace"][-1]["stage"] == "planner"
        assert info["trace"][-1]["feedback_from_round"] == 1
