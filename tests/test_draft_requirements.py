"""草案阶段提出的要求只属于草案：放弃后不得残留，采用时才落库。"""
from tests.conftest import PRE


def names(it, d=None):
    return [x.name for dd, x in it.all_items() if d is None or dd == d]


def test_discarded_change_does_not_leave_a_requirement(svc, planned):
    trip = planned
    before = svc.itinerary(trip)
    assert "大同古城墙" in names(before)

    res = svc.feedback(trip, "第一天不去大同古城墙", today=PRE)
    assert res["pending"]["kind"] == "confirm_plan"
    svc.reject(trip)

    after = svc.itinerary(trip)
    assert after.version == 1 and "大同古城墙" in names(after)          # 正式行程不变

    # 放弃之后再来一次“按当前要求重新检查”，不得把已放弃的修改再做一遍
    res = svc.feedback(trip, "", today=PRE)
    assert res["pending"] is None, res
    assert res["outcome"]["status"] in ("no_change", "saved")
    assert "大同古城墙" in names(svc.itinerary(trip))


def test_requirement_is_written_only_when_the_draft_is_adopted(svc, planned):
    trip = planned
    res = svc.feedback(trip, "第一天不去大同古城墙", today=PRE)
    draft_id = res["pending"]["draft_id"]
    d = svc.store.get_draft(draft_id)
    # 草案里带着候选变更，但正式账本还没动
    assert any(o["kind"] == "avoid_place" for o in d["req_ops"])
    assert not [r for r in svc.ledger(trip).active() if r.kind == "avoid_place"]

    svc.confirm(trip)
    it = svc.itinerary(trip)
    assert it.version == 2 and "大同古城墙" not in names(it, d=it.start_date)     # 要求与行程同一事务生效
    assert [r for r in svc.ledger(trip).active() if r.kind == "avoid_place"]
    # 同一草案已采用过：重复提交不会生成第二个版本
    assert svc.store.get_draft(draft_id)["adopted_version"] == 2
    assert svc.store.current_version(trip) == 2


def test_draft_is_stale_if_requirements_changed_after_it_was_built(svc, planned):
    trip = planned
    res = svc.feedback(trip, "第一天不去大同古城墙", today=PRE)
    assert res["pending"]["kind"] == "confirm_plan"
    # 草案生成后，另一个入口改了要求（例如在要求面板里直接撤销/新增）
    from travel_agent.models import ChangeOp
    svc.ledger(trip).apply([ChangeOp(op="add", kind="walking_limit_km", content="每天最多走 6 公里",
                                     params={"km": 6}, scope="trip", strength="soft")])
    out = svc.confirm(trip)["outcome"]
    assert out["status"] == "stale" and "要求已经变化" in out["message"]
    assert svc.itinerary(trip).version == 1


def test_draft_with_unresolved_hard_conflict_cannot_be_adopted(svc, planned):
    trip = planned
    before = svc.itinerary(trip)
    fixed = before.cost.intercity + before.cost.hotel
    budget = int(max(1, fixed - 100))              # 已知最低支出都放不下
    res = svc.feedback(trip, f"预算改成{budget}", today=PRE)
    assert res["pending"]["kind"] == "confirm_plan", res
    msg = res["outcome"]["message"]
    assert "已知最低支出" in msg and "已经超过预算" in msg
    out = svc.confirm(trip)["outcome"]
    assert out["status"] == "blocked" and "硬冲突" in out["message"]
    assert svc.itinerary(trip).version == before.version      # 旧版本保留
    assert svc.store.current_version(trip) == before.version



def test_blocked_adoption_keeps_the_draft_pending_for_another_try(svc, planned):
    """采用被硬冲突拦下时，草案要留在页面上并显示原因，不能把中断点一起结束掉。"""
    trip = planned
    before = svc.itinerary(trip)
    fixed = before.cost.intercity + before.cost.hotel
    res = svc.feedback(trip, f"预算改成{int(max(1, fixed - 100))}", today=PRE)
    assert res["pending"]["kind"] == "confirm_plan", res
    out = svc.confirm(trip)
    assert out["outcome"]["status"] == "blocked" and "硬冲突" in out["outcome"]["message"]
    assert out["pending"] and out["pending"]["kind"] == "confirm_plan"   # 还能继续修改或再次尝试
    assert svc.itinerary(trip).version == before.version


def test_confirm_falls_back_to_a_pending_draft_when_the_interrupt_is_gone(svc, planned):
    """进程重启后图里没有中断点、但库里仍有待确认草案：点采用要能重新走一次，而不是报“没有等待确认的事项”。"""
    trip = planned
    res = svc.feedback(trip, "第一天不去大同古城墙", today=PRE)
    d = svc.store.get_draft(res["pending"]["draft_id"])
    svc.reject(trip)
    assert svc.pending(trip) is None
    svc.store.save_draft("dr_recovery", d["itinerary"], d["diff_json"], d["reason"], d["origin"],
                         req_ops=d["req_ops"], req_base=d["req_base"])

    out = svc.confirm(trip)
    assert out["outcome"]["status"] == "saved" and svc.itinerary(trip).version == 2
    assert "大同古城墙" not in names(svc.itinerary(trip), d=svc.itinerary(trip).start_date)
