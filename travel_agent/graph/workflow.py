"""LangGraph 工作流（真实 StateGraph + SQLite 检查点 + interrupt/resume）。

角色与节点（借鉴参考项目的 Main / Planner / Executor / Summarizer / Feedback 分工，但节点按本项目流程划分；
多数节点是普通 Python 函数，只有理解和解释类工作调用大模型）：

    main_router（Main）→ load_requirements
      ├─ 分支一 选城：parse_notes → evaluate_cities → select_city〔interrupt〕→ prepare_planning
      ├─ 分支二 规划：prepare_planning（Planner/Executor：复用有效数据、补查缺失）→ schedule（Python 排程）
      │            → validate（独立校验）⇄ revise（有限修订）→ present_draft（Summarizer）
      │            → confirm_draft〔interrupt〕→ save_itinerary
      └─ 分支三 调整：apply_feedback（Feedback）/ refresh_facts（定时事件）→ locate_affected → local_replan
                   → global_check ⇄ widen（扩大范围，有上限）→ present_changes → confirm_draft〔interrupt〕→ save_itinerary

状态里只放轻量的控制信息和 ID；笔记、地点、要求、行程等业务数据在 SQLite 业务库里（按 user_id / trip_id）。
"""
from __future__ import annotations

import logging
import operator
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Annotated, Any, Optional, TypedDict
from zoneinfo import ZoneInfo

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph

log = logging.getLogger(__name__)
from langgraph.types import interrupt

from travel_agent.config import get_settings
from travel_agent.graph import summarizer
from travel_agent.ingest.links import extract_links
from travel_agent.ingest.pipeline import import_text, process_note
from travel_agent.ingest.places import match_place
from travel_agent.memory.feedback import parse_feedback
from travel_agent.memory.requirements import Ledger, describe
from travel_agent.models import ChangeOp, Itinerary, ItineraryDiff, Requirement, new_id
from travel_agent.planning import clothing
from travel_agent.planning.city_eval import evaluate_cities
from travel_agent.planning.common import build_context
from travel_agent.planning.dual import run_dual
from travel_agent.planning.hotel_prefetch import prefetch_hotel_quotes
from travel_agent.planning.replan import (MAX_LEVEL, Located, conclude, diff as make_diff, fixable_hard, locate, replan_level,
                                          run_validate, unchanged)
from travel_agent.planning.scheduler import plan
from travel_agent.providers.hub import DataHub
from travel_agent.scheduler.nightly import refresh_for_date
from travel_agent.storage.db import Store, get_store

MAX_REVISIONS = 2


class TravelState(TypedDict, total=False):
    user_id: str
    trip_id: str
    trace_id: str
    event: dict[str, Any]
    intent: str
    today: str
    req_snapshot: list[str]
    import_summary: list[dict[str, Any]]
    city_options: list[dict[str, Any]]
    chosen_city: Optional[str]
    draft_id: Optional[str]
    base_draft_id: Optional[str]   # 还没有正式版本时，用哪份草案做最小改动的基准
    pending_ops: list[dict[str, Any]]   # 本次草案的候选要求变更：采用时才落库
    req_base: list[dict[str, Any]]      # 草案生成时已确认要求的快照（并发校验用）
    req_view: list[dict[str, Any]]      # 草案的临时有效要求视图（已确认要求 + 候选变更）
    revision: int
    dropped: list[str]
    located: dict[str, Any]
    level: int
    best: dict[str, Any]
    extra_blocks: dict[str, dict[str, str]]
    invalidated: dict[str, str]
    touch_dates: list[str]
    checks: list[dict[str, Any]]
    decision: dict[str, Any]
    change_reason: str
    origin: str
    agent: dict[str, Any]
    outcome: dict[str, Any]
    log: Annotated[list[str], operator.add]


def _env(state: TravelState) -> tuple[Store, DataHub, str, str]:
    store = get_store()
    return store, DataHub(store, trace_id=state.get("trace_id", "")), state["user_id"], state["trip_id"]


def _today(store: Store, state: TravelState) -> str:
    ev = state.get("event") or {}
    if ev.get("today"):
        return ev["today"]
    trip = store.get_trip(state["trip_id"]) or {}
    return datetime.now(ZoneInfo(trip.get("timezone") or "Asia/Shanghai")).date().isoformat()


def _req_view(state: TravelState) -> Optional[list[Requirement]]:
    """草案的临时有效要求视图（已确认要求 + 候选变更）；没有候选变更时返回 None（直接读正式账本）。"""
    view = state.get("req_view")
    return [Requirement.model_validate(r) for r in view] if view else None


def _req_base(reqs: list[Requirement]) -> list[dict[str, Any]]:
    """已确认要求快照，用于采用时判断“草案生成后要求是否被别人改过”。"""
    base = [r.model_dump() for r in reqs if r.status == "active" and r.confirm_status == "confirmed"]
    return sorted(base, key=lambda r: r["req_id"])


# =========================================================================== 入口
def main_router(state: TravelState) -> dict:
    """Main：识别本次事件属于哪条分支。界面按钮直接给出类型；自由文本按内容判断。"""
    store, _, _, trip_id = _env(state)
    ev = state.get("event") or {}
    t = ev.get("type", "message")
    if t == "message":
        text = ev.get("text", "")
        if extract_links(text):
            t = "recommend"
        elif store.current_version(trip_id) > 0:
            t = "feedback"
        elif any(k in text for k in ("去哪", "哪个城市", "推荐城市", "推荐目的地")):
            t = "recommend"
        else:
            t = "feedback"
    reset = {"draft_id": None, "base_draft_id": None, "revision": 0, "dropped": [], "located": {}, "level": 0, "best": {}, "extra_blocks": {},
             "invalidated": {}, "touch_dates": [], "checks": [], "decision": {}, "outcome": {}, "change_reason": "", "origin": t}
    if t == "adopt":        # 进程重启或上次中断已结束：直接采用库里仍在等待确认的草案
        reset["draft_id"] = ev.get("draft_id")
        if ev.get("ack"):
            reset["decision"] = {"action": "confirm", "ack": True}
    return {**reset, "intent": t, "today": _today(store, state), "log": [f"入口识别：{t}"]}


def load_requirements(state: TravelState) -> dict:
    store, _, user_id, trip_id = _env(state)
    led = Ledger(store, user_id, trip_id)
    snap = [describe(r) for r in led.active()]
    profile = store.get_profile(user_id)
    return {"req_snapshot": snap, "log": [f"读取到 {len(snap)} 条有效要求" + (f"，用户资料 {len(profile)} 项" if profile else "")]}


def route_intent(state: TravelState) -> str:
    return {"recommend": "parse_notes", "plan": "prepare_planning", "feedback": "apply_feedback",
            "scheduled_check": "refresh_facts", "adopt": "adopt_draft"}.get(state.get("intent", ""), END)


# =========================================================================== 分支一：从笔记推荐城市
def parse_notes(state: TravelState) -> dict:
    """解析笔记：导入事件里新带来的链接；已导入并提取过的笔记直接复用（不重复获取、不重复调用模型）。"""
    store, hub, user_id, trip_id = _env(state)
    ev = state.get("event") or {}
    summary = []
    if ev.get("text") and extract_links(ev["text"]):
        summary += [r.model_dump() for r in import_text(store, hub, user_id, trip_id, ev["text"], state.get("trace_id", ""))]
    for note in store.trip_notes(user_id, trip_id):
        if note.has_content and not store.get_extraction(user_id, note.note_key):
            summary.append(process_note(store, hub, user_id, trip_id, note, state.get("trace_id", "")).model_dump())
    places = store.get_places(trip_id)
    return {"import_summary": summary, "log": [f"笔记解析完成：候选地点 {len(places)} 个（本次新处理 {len(summary)} 篇）"]}


def evaluate_cities_node(state: TravelState) -> dict:
    """形成候选城市 → 查询关键条件 → 粗排 → 比较可兑现的重点收藏 → 给出理由。"""
    store, hub, user_id, trip_id = _env(state)
    opts = evaluate_cities(store, hub, user_id, trip_id)
    if not opts:
        return {"city_options": [], "outcome": {"status": "no_candidates", "message": "还没有可用于比较的城市：请先导入笔记，并确认识别到的地点。"},
                "log": ["没有候选城市"]}
    text = summarizer.explain_cities(opts, state.get("trace_id", ""))
    return {"city_options": [o.model_dump() for o in opts], "outcome": {"status": "awaiting_city", "message": text},
            "log": [f"候选城市评估完成：{'、'.join(f'{o.city}({o.score})' for o in opts)}"]}


def route_after_cities(state: TravelState) -> str:
    return "select_city" if state.get("city_options") else END


def select_city(state: TravelState) -> dict:
    """等待用户选择目的地（interrupt）。恢复后从这里继续，不会重新导入笔记。"""
    choice = interrupt({"kind": "select_city", "options": state.get("city_options", []),
                        "message": (state.get("outcome") or {}).get("message", "")})
    city = (choice or {}).get("city") if isinstance(choice, dict) else choice
    valid = {o["city"] for o in state.get("city_options", [])}
    if not city or city not in valid:
        return {"chosen_city": None, "outcome": {"status": "cancelled", "message": "没有选择目的地，本次推荐结束。"}, "log": ["用户未选择城市"]}
    return {"chosen_city": city, "log": [f"用户选择目的地：{city}"]}


def route_after_select(state: TravelState) -> str:
    return "prepare_planning" if state.get("chosen_city") else END


# =========================================================================== 分支二：详细规划
def prepare_planning(state: TravelState) -> dict:
    """确定城市与日期；复用仍有效的数据，只补查缺失或过期的信息。"""
    store, hub, user_id, trip_id = _env(state)
    ev = state.get("event") or {}
    trip = store.get_trip(trip_id)
    city = state.get("chosen_city") or ev.get("city") or trip.get("city")
    params = trip["params"]
    problems = []
    if not city:
        problems.append("还没有确定目的地城市")
    if not params.dates():
        problems.append("还没有填写出行日期")
    if problems:
        return {"outcome": {"status": "need_input", "message": "；".join(problems) + "。"}, "log": ["规划前信息不足"]}
    city = city.rstrip("市")
    store.update_trip(trip_id, city=city, timezone=hub.city_timezone(city))
    rematched = 0
    for p in store.get_places(trip_id):
        if (p.city or "").rstrip("市") == city and p.match_status in ("not_tried",):
            store.save_place(trip_id, match_place(p, hub))
            rematched += 1
    reused, fetched, todo = 0, 0, []
    for d in params.dates():
        f = store.get_fact(f"weather:{city}:{d}")
        if f and f.ttl_hours not in (0, None) and f.is_fresh():
            reused += 1
        else:
            fetched += 1
            todo.append(d)
    if todo:   # 各天的天气预报互不依赖：并行取，省掉逐天串行等待
        with ThreadPoolExecutor(max_workers=min(4, len(todo))) as ex:
            list(ex.map(lambda d: hub.weather(city, d), todo))
    return {"chosen_city": city, "revision": 0, "dropped": [], "pending_ops": [], "req_base": [], "req_view": [],
            "log": [f"规划准备：城市 {city}，日期 {params.start_date}~{params.end_date}；天气复用 {reused} 天、新查 {fetched} 天；补匹配地点 {rematched} 个"]}


def route_after_prepare(state: TravelState) -> str:
    return END if (state.get("outcome") or {}).get("status") == "need_input" else "schedule"


def _save_draft(store: Store, state: TravelState, itin: Itinerary, d: Optional[ItineraryDiff], reason: str) -> str:
    draft_id = state.get("draft_id") or new_id("dr")
    # 候选要求随草案一起保存：采用前不写正式账本，放弃时随草案作废
    store.save_draft(draft_id, itin, d.model_dump_json() if d else None, reason, state.get("origin", ""),
                     req_ops=state.get("pending_ops") or None, req_base=state.get("req_base") or None)
    return draft_id


def schedule(state: TravelState) -> dict:
    """Python 排程：读取完整的有效要求和候选地点，生成草案。
    酒店最低价走携程问道，单次要 5~15 秒；它和排程的大头（算路）互不依赖，放到后台线程并行取，
    排程先用已有/缓存价格做一版，取到新价格后再排一遍（算路已缓存，第二遍几乎只花 CPU）。"""
    store, hub, user_id, trip_id = _env(state)
    ev = state.get("event") or {}
    log_notes: list[str] = []
    trip = store.get_trip(trip_id)
    pool = ThreadPoolExecutor(max_workers=1)
    fut = None
    if trip is not None:
        fut = pool.submit(prefetch_hotel_quotes, store, hub, user_id, trip_id, state["chosen_city"],
                          trip["params"].dates(), max(1, trip["params"].people))
    try:
        ctx = build_context(store, hub, user_id, trip_id, state["chosen_city"], today=state.get("today"),
                            preferred_hotel_id=ev.get("preferred_hotel_id"), reqs=_req_view(state))
        dropped = set(state.get("dropped") or [])
        for s in [s for s in ctx.stops if s.place_id in dropped]:
            ctx.excluded.append((s.place_id, s.name, "修订时为消除冲突而移除"))
        ctx.stops = [s for s in ctx.stops if s.place_id not in dropped]
        itin = plan(ctx, base_version=store.current_version(trip_id), reason=state.get("change_reason") or "首次规划")
        # 收尾：等酒店报价。取到新价格就带着报价再排一遍（路线都已缓存，基本只剩本地计算）
        try:
            pf = fut.result() if fut is not None else None
        except Exception as e:      # 取价失败不能拖垮排程
            pf = None
            log_notes.append(f"酒店价格预取异常：{type(e).__name__}: {e}"[:200])
        if pf is not None:
            if pf.get("fetched"):
                log_notes.append(f"规划前取到 {pf['fetched']} 家酒店的携程最低价" + ("（本次用缓存）" if pf.get("cached") else ""))
            elif pf.get("error"):
                log_notes.append(f"酒店价格预取未成功：{pf['error']}")
            if pf.get("fetched") and not pf.get("cached"):
                ctx = build_context(store, hub, user_id, trip_id, state["chosen_city"], today=state.get("today"),
                                    preferred_hotel_id=ev.get("preferred_hotel_id"), reqs=_req_view(state))
                for s in [s for s in ctx.stops if s.place_id in dropped]:
                    ctx.excluded.append((s.place_id, s.name, "修订时为消除冲突而移除"))
                ctx.stops = [s for s in ctx.stops if s.place_id not in dropped]
                itin = plan(ctx, base_version=store.current_version(trip_id), reason=state.get("change_reason") or "首次规划")
    finally:
        pool.shutdown(wait=False)
    draft_id = _save_draft(store, state, itin, None, itin.change_reason)
    n = sum(1 for _, it in itin.all_items() if it.place_id and it.kind in ("visit", "meal"))
    return {"draft_id": draft_id, "log": log_notes + [
        f"排程完成（第 {state.get('revision', 0) + 1} 次）：安排 {n} 个地点，未排入 {len(itin.unscheduled)} 个"]}


def validate_node(state: TravelState) -> dict:
    """独立可行性校验：用全部有效要求检查草案。"""
    store, hub, user_id, trip_id = _env(state)
    d = store.get_draft(state["draft_id"])
    itin: Itinerary = d["itinerary"]
    itin.violations = run_validate(store, hub, user_id, trip_id, itin, today=state.get("today"), reqs=_req_view(state))
    store.save_draft(state["draft_id"], itin, d["diff_json"], d["reason"], d["origin"])
    hard = itin.hard_violations
    return {"log": [f"校验：硬冲突 {len(hard)} 项，待确认 {sum(v.severity == 'unknown' for v in itin.violations)} 项"]}


def route_after_validate(state: TravelState) -> str:
    itin: Itinerary = get_store().get_draft(state["draft_id"])["itinerary"]
    if itin.hard_violations and state.get("revision", 0) < MAX_REVISIONS:
        return "revise"
    return "agent_review"


def agent_review(state: TravelState) -> dict:
    """Planner–Critic 双智能体复检（有界）。没有真实模型时走规则模式并如实标注。"""
    store, hub, user_id, trip_id = _env(state)
    d = store.get_draft(state["draft_id"])
    itin: Itinerary = d["itinerary"]
    base = store.get_itinerary(trip_id)
    reqs = _req_view(state) or Ledger(store, user_id, trip_id).active()
    ctx = build_context(store, hub, user_id, trip_id, itin.city, today=state.get("today"),
                        dates=[dp.date for dp in itin.days], reqs=reqs)
    try:
        new, info = run_dual(store, user_id, trip_id, ctx, itin, base, state.get("today"), reqs, state.get("trace_id", ""))
    except Exception as e:      # 评审是增强项：它自己出错，不能让整次规划失败
        log.warning("双智能体评审出错，保留确定性结果：%s", e)
        return {"agent": {"mode": "rule", "degraded": f"{type(e).__name__}: {e}",
                          "notes": ["评审环节出错，已保留确定性排程结果"]},
                "log": ["双智能体评审出错，保留确定性结果"]}
    if new is not itin:
        store.save_draft(state["draft_id"], new, d["diff_json"], d["reason"], d["origin"])
    msg = {"real": "真实双智能体评审", "test-double": "双智能体（测试替身）", "rule": "规则模式"}.get(
        info.get("mode", "rule"), "规则模式")
    return {"agent": info, "log": [f"{msg}：{info.get('verdict', '')}，{info.get('rounds', 0)} 条记录"]}


def revise(state: TravelState) -> dict:
    """有限修订：把卷入硬冲突的非必去地点移出候选后重排；次数有上限，避免无限循环。"""
    store, _, _, trip_id = _env(state)
    itin: Itinerary = store.get_draft(state["draft_id"])["itinerary"]
    by_id = {it.item_id: it for _, it in itin.all_items()}
    must = {p.place_id for p in store.get_places(trip_id) if p.priority == "must"}
    drop = set(state.get("dropped") or [])
    before = len(drop)
    for v in itin.hard_violations:
        for iid in v.item_ids:
            it = by_id.get(iid)
            if it and it.place_id and it.place_id not in must and not it.locked:
                drop.add(it.place_id)
    if len(drop) == before:  # 没有可移除的具体项（如超预算/必去排不上）：移除全部可选景点后再试一次
        drop |= {it.place_id for it in by_id.values() if it.place_id and it.place_id not in must and it.kind == "visit"}
    return {"dropped": sorted(drop), "revision": state.get("revision", 0) + 1,
            "log": [f"修订第 {state.get('revision', 0) + 1} 次：移出 {len(drop) - before} 个卷入冲突的可选地点后重排"]}


def present_draft(state: TravelState) -> dict:
    """Summarizer：补充衣物建议，组织草案说明（解释的是程序算出的结构化结果）。"""
    store, hub, user_id, trip_id = _env(state)
    d = store.get_draft(state["draft_id"])
    itin: Itinerary = d["itinerary"]
    base = store.get_itinerary(trip_id)
    trip = store.get_trip(trip_id)
    itin = clothing.advise(itin, _req_view(state) or Ledger(store, user_id, trip_id).active(), today=state.get("today"),
                           packed=(store.get_profile(user_id).get("packed") or {}).get(trip_id))
    df = make_diff(base, itin) if base else make_diff(None, itin)
    store.save_draft(state["draft_id"], itin, df.model_dump_json(), d["reason"], d["origin"])
    msg = summarizer.explain_plan(itin, df, state.get("req_snapshot", []), state.get("trace_id", ""))
    if itin.hard_violations:
        msg += ("\n\n⚠️ 经过有限次修订仍有冲突未解决（启发式未找到满足全部条件的安排，不代表无解）。"
                "这份草案不能直接采用，请先调整要求（或放宽冲突项）再重新生成。")
    return {"outcome": {"status": "awaiting_confirm", "message": msg, "draft_id": state["draft_id"]}, "log": ["已生成草案，等待用户确认"]}


def confirm_draft(state: TravelState) -> dict:
    """等待用户确认草案（interrupt）。可确认、放弃，或直接提出修改意见。"""
    decision = interrupt({"kind": "confirm_plan", "draft_id": state.get("draft_id"),
                          "message": (state.get("outcome") or {}).get("message", "")})
    if not isinstance(decision, dict):
        decision = {"action": str(decision)}
    return {"decision": decision, "log": [f"用户决定：{decision.get('action')}"]}


def route_after_confirm(state: TravelState) -> str:
    a = (state.get("decision") or {}).get("action")
    if a == "confirm":
        return "save_itinerary"
    if a == "modify" and (state.get("decision") or {}).get("text"):
        return "apply_feedback"
    return "discard_draft"


def discard_draft(state: TravelState) -> dict:
    store = get_store()
    if state.get("draft_id"):
        store.set_draft_status(state["draft_id"], "rejected")
    return {"draft_id": None, "pending_ops": [], "req_base": [], "req_view": [],
            "outcome": {"status": "rejected", "message": "已放弃这份草案，正式行程没有变化。"}, "log": ["草案被放弃"]}


ACKABLE_HARD = {"must_missing", "place_on_missing"}   # “要求这次满足不了”的冲突，可以由用户明确取舍


class _AckBlocked(Exception):
    """采用时仍有“不是取舍能解决”的硬冲突：回滚事务，把原因带回界面。"""


def save_itinerary(state: TravelState) -> dict:
    """采用草案：要求变更 + 行程版本 + 草案状态在同一个 SQLite 事务里落库。

    - 草案仍标记“未解决的硬冲突”时默认拒绝采用；如果用户明确选择「仍要采用」（decision.ack），
      把“这次接受这些地点不排入”记进要求账本，之后的重排和校验不再反复报同一冲突；
      结构性冲突（时间重叠、营业时间、预算等）仍然不允许带病采用。
    - 版本号不一致、草案已被处理过、或草案生成后要求被别人改过，都作废而不覆盖。
    - 重复提交（同一草案已采用）返回已采用的版本，不会生成第二个版本。
    """
    store, hub, user_id, trip_id = _env(state)
    draft_id = state["draft_id"]
    d = store.get_draft(draft_id)
    if d is None:
        return {"draft_id": None, "outcome": {"status": "stale", "message": "这份草案不存在或已被清理。"}, "log": ["采用失败：草案不存在"]}
    itin: Itinerary = d["itinerary"]
    # 采用前按当前要求与最新的换乘估计再校验一次：草案里保存的校验结果是生成时算的，
    # 可能已经过时（例如后来调整了换乘容差、路线耗时更新），不能拿它拦住采用。
    itin.violations = run_validate(store, hub, user_id, trip_id, itin, today=state.get("today"), reqs=_req_view(state),
                                   invalidated=set((state.get("invalidated") or {}).keys()))
    store.save_draft(draft_id, itin, d["diff_json"], d["reason"], d["origin"])
    ack = bool((state.get("decision") or {}).get("ack"))
    ack_ops: list[ChangeOp] = []
    if itin.hard_violations:
        unackable = [v for v in itin.hard_violations if v.code not in ACKABLE_HARD]
        if not ack:
            msgs = "；".join(v.message for v in itin.hard_violations[:3])
            return {"draft_id": draft_id, "outcome": {"status": "blocked", "message": "这份草案还有未解决的硬冲突，不能直接采用：" + msgs +
                                                      "\n请先调整要求（或放宽冲突项）再重新生成草案；如果这些地点/要求这次确实排不进去，"
                                                      "可以在草案卡片上点「仍要采用」，系统会把你的取舍记下来。"},
                    "log": [f"采用被拒绝：仍有 {len(itin.hard_violations)} 项硬冲突"]}
        if unackable:
            msgs = "；".join(v.message for v in unackable[:3])
            return {"draft_id": draft_id, "outcome": {"status": "blocked", "message": "这些冲突不是“取舍”能解决的，仍然不能采用：" + msgs +
                                                      "\n请先调整要求或放宽冲突项（例如营业时间、时间重叠、预算）。"},
                    "log": [f"采用被拒绝：{len(unackable)} 项结构性硬冲突"]}
        names: list[str] = []
        for v in itin.hard_violations:
            m = re.search(r"「([^」]+)」", v.message)
            if m and m.group(1) not in names:
                names.append(m.group(1))
        if names:
            ack_ops.append(ChangeOp(op="add", kind="accept_unmet",
                                    content="这次行程接受这些地点不排入：" + "、".join(names),
                                    params={"names": names}, scope="trip", strength="hard"))
    ops = [ChangeOp.model_validate(o) for o in d.get("req_ops") or []]
    reason = state.get("change_reason") or d.get("reason") or ""
    try:
        with store.transaction():
            cur = store.get_draft(draft_id) or {}
            if cur.get("status") == "confirmed" and cur.get("adopted_version"):
                return {"draft_id": None, "pending_ops": [], "req_base": [], "req_view": [],
                        "outcome": {"status": "saved", "version": cur["adopted_version"],
                                                      "message": f"这份草案此前已采用，当前正式行程是 v{cur['adopted_version']}（未重复保存）。"},
                        "log": ["重复采用：返回已保存的版本"]}
            if cur.get("status") != "pending":
                return {"draft_id": None, "outcome": {"status": "stale", "message": "草案已被放弃或作废，未保存。"},
                        "log": ["采用失败：草案状态不是待确认"]}
            # 草案生成后，要求若被别处改过，候选视图就不再等于“已确认要求 + 本次变更”，必须重排
            led_now = Ledger(store, user_id, trip_id)
            if cur.get("req_base") and _req_base(led_now.active()) != cur["req_base"]:
                store.set_draft_status(draft_id, "stale")
                return {"draft_id": None, "outcome": {"status": "stale", "message": "草案生成后要求已经变化（可能来自另一份草案或界面修改），这份草案已过期，请重新检查后再采用。"},
                        "log": ["采用失败：要求快照不一致"]}
            # 用户选择「仍要采用」：先把“这次接受这些地点不排入”写进要求账本，再按新要求校验，
            # 这样保存下来的行程不会带着“已确认接受”的硬冲突，之后的重排也不会再被同一冲突卡住。
            applied_ack: list[str] = []
            if ack_ops:
                applied_ack = led_now.apply(ack_ops, origin_text="采用草案时确认接受这些地点不排入")
                itin.violations = run_validate(store, hub, user_id, trip_id, itin, today=state.get("today"),
                                               reqs=led_now.active())
                store.save_draft(draft_id, itin, d["diff_json"], d["reason"], d["origin"])
                if itin.hard_violations:
                    raise _AckBlocked("；".join(v.message for v in itin.hard_violations[:3]))
            # 只改要求、行程没变：不制造内容相同的新版本，只把要求落库
            base_itin = store.get_itinerary(trip_id)
            unchanged = (base_itin is not None and base_itin.version == itin.base_version
                         and not make_diff(base_itin, itin).changes)
            if unchanged:
                version = base_itin.version
            else:
                ok, version, why = store.commit_itinerary(itin, expected_base=itin.base_version, diff_json=d["diff_json"])
                if not ok:
                    store.set_draft_status(draft_id, "stale")
                    return {"draft_id": None, "outcome": {"status": "stale", "message": why}, "log": ["保存失败：草案已过期（版本冲突）"]}
            applied = led_now.apply(ops, origin_text=reason) if ops else []
            store.mark_draft_adopted(draft_id, version)
            store.update_trip(trip_id, city=itin.city, timezone=hub.city_timezone(itin.city), status="active")
            for other in store.pending_drafts(trip_id):   # 其余基于旧版本的待确认草案一并作废
                store.set_draft_status(other["draft_id"], "stale")
    except _AckBlocked as e:
        return {"draft_id": draft_id, "outcome": {"status": "blocked",
                                                  "message": "这些冲突不是“取舍”能解决的，仍然不能采用：" + str(e) +
                                                             "\n请先调整要求或放宽冲突项（例如营业时间、时间重叠、预算）。"},
                "log": ["采用被拒绝：结构性硬冲突"]}
    except Exception as e:      # 任何一步失败都整体回滚，不留下“行程已更新、要求没落库”的中间状态
        return {"draft_id": draft_id, "outcome": {"status": "error", "message": f"采用未完成，已整体回滚：{type(e).__name__}: {e}"},
                "log": ["采用失败：事务回滚"]}
    tail = ("\n同时生效的要求变更：\n" + "\n".join(f"- {r}" for r in applied)) if applied else ""
    if applied_ack:
        tail += "\n已记下你的取舍：\n" + "\n".join(f"- {r}" for r in applied_ack)
    return {"draft_id": None, "pending_ops": [], "req_base": [], "req_view": [],
            "outcome": {"status": "saved", "version": version,
                                          "message": f"已保存为正式行程 v{version}。" + tail},
            "log": [f"保存正式行程 v{version}"] + ([f"要求变更 {len(applied)} 项已落库"] if applied else [])}


def route_after_save(state: TravelState) -> str:
    """采用没成功（还有硬冲突）就回到确认中断点，让草案卡片留在页面上并说明原因，不要直接把界面清空。"""
    if (state.get("outcome") or {}).get("status") == "blocked" and state.get("draft_id"):
        return "confirm_draft"
    return END


# =========================================================================== 分支三：反馈与旅中调整
def _base_itin(store, state: TravelState):
    """改行程的基准：优先已确认版本；还没有正式版本时，用当前待采用的草案（否则会把首版草案整份重排）。"""
    itin = store.get_itinerary(state["trip_id"])
    if itin is not None:
        return itin
    did = state.get("base_draft_id")
    if did:
        d = store.get_draft(did)
        if d and d.get("itinerary") is not None:
            return d["itinerary"]
    return None


def _resolve_feedback_places(store, hub, trip_id: str, city: Optional[str], fp, names: list[str]) -> list[str]:
    """反馈里点到收藏中不存在的地点（“加个法华寺”）：去地图找一次并落成候选地点。

    找不到就保持原样，由后面“必去排不进去”的校验如实报出来，绝不当成没听懂。
    """
    from travel_agent.planning.common import same_place
    from travel_agent.models import CandidatePlace

    added: list[str] = []
    for o in fp.ops:
        name = (o.params or {}).get("name")
        if not name or not city or any(same_place(name, n) for n in names):
            continue
        p = CandidatePlace(name=name, city=city, category="attraction",
                           priority="skip" if o.kind == "avoid_place" else "optional")
        try:
            p = match_place(p, hub)
        except Exception as e:                 # 地图抖动不该让整句话失败
            log.warning("反馈地点回填失败 %s: %s", name, e)
            continue
        store.save_place(trip_id, p)
        names.append(p.name)
        added.append(p.name)
        o.params = {**o.params, "name": p.name}   # 用地图上的准确名称，后面才能对上收藏
    return added


def apply_feedback(state: TravelState) -> dict:
    """Feedback：把用户的话转成明确的要求变更，由程序合并进账本；未提到的要求保持不变。"""
    store, hub, user_id, trip_id = _env(state)
    ev = state.get("event") or {}
    text = (state.get("decision") or {}).get("text") or ev.get("text", "")
    base_draft_id = None
    if state.get("draft_id"):
        # 还没有正式版本时，这份草案就是“当前行程”，留着当改动的基准
        if store.current_version(trip_id) == 0 and store.get_draft(state["draft_id"]):
            base_draft_id = state["draft_id"]
        store.set_draft_status(state["draft_id"], "superseded")
    trip = store.get_trip(trip_id)
    led = Ledger(store, user_id, trip_id)
    base_reqs = led.active()
    names = [p.name for p in store.get_places(trip_id)]
    base_itin = _base_itin(store, state)
    if text.strip():
        fp, path = parse_feedback(text, state["today"], trip["params"].dates(), base_reqs, names, state.get("trace_id", ""),
                                  itinerary=base_itin)
        city = state.get("chosen_city") or trip.get("city")
        added = _resolve_feedback_places(store, hub, trip_id, city, fp, names)
        if added:
            path += f"；新地点已从地图补入收藏：{'、'.join(added)}"
            log.info("反馈新增地点：%s", added)
    else:   # 没有新的话：只按当前有效要求重新检查（例如用户刚在界面上撤销了某条要求）
        from travel_agent.models import FeedbackParse
        fp, path, text = FeedbackParse(), "未解析", "按当前要求重新检查"
    # 单日要求的日期必须落在本次行程内；否则多半是“今天/明天”指代不清，先问清楚，不写入无效日期
    tdates = trip["params"].dates()
    off = [o for o in fp.ops if o.scope_date and tdates and o.scope_date not in tdates and o.op != "revoke"]
    if off:
        fp.ops = [o for o in fp.ops if o not in off]
        fp.clarification = (f"你提到的日期（{'、'.join(sorted({o.scope_date for o in off}))}）不在本次行程（{tdates[0]} ~ {tdates[-1]}）内，"
                            f"“{off[0].content}”是指行程中的哪一天？可以说“第一天/第二天”或具体日期。")
    # 区分两种语义：
    #   “改行程”提出的要求先绑定草案（临时视图，采用时才落库；放弃即丢弃）；
    #   还没有行程时没有草案可绑，沿用明确保存语义，直接进账本。
    has_plan = store.current_version(trip_id) > 0 or bool(base_draft_id)
    if has_plan and fp.ops:
        view = Ledger(store, user_id, trip_id, requirements=base_reqs)
        results = view.apply(fp.ops, origin_text=text)
        changed = sorted(describe(r) for r in view.view()) != sorted(describe(r) for r in base_reqs)
        snap = [describe(r) for r in view.view()]
        pend = view.pending()
        pending_ops = [o.model_dump() for o in fp.ops] if changed else []
        req_base = _req_base(base_reqs) if changed else []
        req_view = [r.model_dump() for r in view.view()] if changed else []
        head = "草案中的要求变更（确认采用后才生效）：" if changed else "要求没有变化："
    else:
        results = led.apply(fp.ops, origin_text=text)
        snap = [describe(r) for r in led.active()]
        pend = led.pending()
        pending_ops, req_base, req_view = [], [], []
        head = "要求更新（" + path + "）："
    touch = sorted({o.scope_date for o in fp.ops if o.scope_date})
    if results:
        msg = head + "\n" + "\n".join(f"- {r}" for r in results)
    elif path == "未解析":
        msg = "按当前有效要求重新检查。"
    elif fp.ops:
        msg = "这条要求之前已经记下了，按它重新排一遍。"     # 同样的要求说第二遍，不当作没听懂
    else:
        msg = ("没看出这句话要改什么。可以直接说清“哪天 + 改什么”，例如“第二天多安排两个景点”"
               "或“把博物馆换成室内的”。")
    if fp.summary and "未能结构化" in fp.summary:
        msg += "\n" + fp.summary
    out: dict[str, Any] = {"touch_dates": touch, "req_snapshot": snap, "change_reason": text, "decision": {}, "draft_id": None,
                           "base_draft_id": base_draft_id, "revision": 0, "dropped": [],
                           "pending_ops": pending_ops, "req_base": req_base, "req_view": req_view,
                           "log": [f"反馈解析（{path}）：{len(fp.ops)} 项变更" +
                                   ("（候选，未写账本）" if pending_ops else "")]}
    extra = {"pending_long_term": [{"req_id": r.req_id, "content": r.content} for r in pend]} if pend else {}
    if fp.clarification:
        out["outcome"] = {"status": "need_clarification", "message": msg + "\n\n需要你补充：" + fp.clarification, **extra}
    elif store.current_version(trip_id) == 0 and not state.get("chosen_city") and not trip.get("city"):
        out["outcome"] = {"status": "requirements_updated", "message": msg + "\n\n还没有行程，这些要求会在规划时生效。", **extra}
    else:
        out["outcome"] = {"status": "replanning", "message": msg, **extra}
    return out


def route_after_feedback(state: TravelState) -> str:
    st = (state.get("outcome") or {}).get("status")
    if st != "replanning":
        return END
    if get_store().current_version(state["trip_id"]) > 0 or state.get("base_draft_id"):
        return "locate_affected"
    return "prepare_planning"   # 完全没有行程（连草案都没有）：带着新要求重新规划


def refresh_facts(state: TravelState) -> dict:
    """定时事件：刷新次日相关的天气、营业、预约、交通信息。"""
    store, hub, user_id, trip_id = _env(state)
    ev = state.get("event") or {}
    base = store.get_itinerary(trip_id)
    if base is None:
        return {"outcome": {"status": "skipped", "message": "没有正式行程，跳过复核。"}, "log": ["定时复核：无正式行程"]}
    if ev.get("base_version") is not None and ev["base_version"] != base.version:
        return {"outcome": {"status": "stale", "message": f"复核任务基于 v{ev['base_version']}，当前已是 v{base.version}，任务作废。"},
                "log": ["定时复核：版本已变化，作废"]}
    target = ev["target_date"]
    blocks, invalid, checks = refresh_for_date(store, hub, base, target)
    return {"extra_blocks": blocks, "invalidated": invalid, "checks": checks, "touch_dates": [],
            "change_reason": f"21:00 复核 {target} 的安排", "log": [f"刷新 {target} 的事实：{len(checks)} 项检查，{sum(c['changed'] for c in checks)} 项有变化"]}


def route_after_refresh(state: TravelState) -> str:
    return END if (state.get("outcome") or {}).get("status") in ("skipped", "stale") else "locate_affected"


def locate_affected(state: TravelState) -> dict:
    """定位受影响的安排（程序判断，不靠模型猜）。"""
    store, hub, user_id, trip_id = _env(state)
    base = _base_itin(store, state)
    loc = locate(store, hub, user_id, trip_id, base, state.get("today"), state.get("extra_blocks"), state.get("invalidated"),
                 state.get("touch_dates"), reqs=_req_view(state))
    return {"located": loc.model_dump(), "level": loc.start_level, "best": {},
            "log": ["受影响的安排：" + ("、".join(loc.affected_names) if loc.affected_names else "无") +
                    (f"；涉及日期 {loc.aff_dates}" if loc.aff_dates else "")]}


def route_after_locate(state: TravelState) -> str:
    return "no_change" if state["located"].get("nothing_to_do") else "local_replan"


def pin_blocked(state: TravelState) -> dict:
    """用户点名“某天加上/挪到某天”，但那天确实排不进去：如实说排不下，行程不改。

    这条要求钉死在那一天，继续扩大范围也放不进去；只为它重排整天，会把用户没提的
    安排也挪走，最后仍然排不上。所以把这份草案作废，保留原行程。"""
    store, _hub, _user_id, _trip_id = _env(state)
    why = ""
    if state.get("draft_id"):
        d = store.get_draft(state["draft_id"])
        draft = (d or {}).get("itinerary")
        if draft is not None and draft.hard_violations:
            why = "；".join(v.message for v in draft.hard_violations[:2])
        store.set_draft_status(state["draft_id"], "rejected")
    why = why or "没能排进你指定的那一天"
    head = (state.get("outcome") or {}).get("message", "") if state.get("intent") == "feedback" else ""
    msg = ((head + "\n\n") if head else "") + (
        f"这次没有改动行程：{why}。\n"
        "这一条要求钉在你指定的那一天，把别的日子重排也放不进去，所以没有动其他安排。"
        "可以换个时间（例如第三天晚上）、先把当天的一个地点去掉或换到别的天，再试一次。\n\n"
        "（这条要求没有保存；行程和已确认的要求都保持不变。）")
    return {"draft_id": None, "outcome": {"status": "conflict", "message": msg, "checks": state.get("checks", [])},
            "log": [f"点名日期排不下，如实报冲突：{why}"]}


def no_change(state: TravelState) -> dict:
    """无需改动行程。若这次提出的是“改要求但行程已满足”，仍生成一份要求草案等待采用。"""
    store, hub, user_id, trip_id = _env(state)
    prev = (state.get("outcome") or {}).get("message", "")
    notes = state["located"].get("notes") or []
    if state.get("pending_ops"):
        base = _base_itin(store, state)
        if base is not None:
            draft = base.model_copy(deep=True)
            draft.base_version = store.current_version(trip_id)
            draft.change_reason = state.get("change_reason") or "要求变更"
            draft_id = _save_draft(store, state, draft, None, draft.change_reason)
            msg = (prev + "\n\n" if prev else "") + "行程本身不需要改动；确认后上面的要求变更才会生效。"
            if notes:
                msg += "\n提示：" + "；".join(notes)
            return {"draft_id": draft_id, "outcome": {"status": "awaiting_confirm", "message": msg, "draft_id": draft_id,
                                                      "checks": state.get("checks", [])},
                    "log": ["行程无需改动，生成仅含要求变更的草案"]}
    msg = (prev + "\n\n" if prev and state.get("intent") == "feedback" else "") + "现有行程仍满足全部有效要求，无需修改。"
    if notes:
        msg += "\n提示：" + "；".join(notes)
    return {"outcome": {"status": "no_change", "message": msg, "checks": state.get("checks", [])}, "log": ["无需修改，保留原行程"]}


def local_replan(state: TravelState) -> dict:
    """按当前范围级别重排（1=只动受影响项，2=重排受影响的日期，3=重排剩余全部），保留已完成与有效预约。"""
    store, hub, user_id, trip_id = _env(state)
    base = _base_itin(store, state)
    loc = Located.model_validate(state["located"])
    draft = replan_level(store, hub, user_id, trip_id, base, loc, state["level"], state.get("today"), state.get("extra_blocks"),
                         state.get("invalidated"), state.get("change_reason", ""), reqs=_req_view(state))
    draft_id = state.get("draft_id") or new_id("dr")
    best = state.get("best") or {}
    hard = len(draft.hard_violations)
    if not best or hard < best["hard"]:
        store.save_draft(draft_id, draft, None, state.get("change_reason", ""), state.get("origin", ""),
                     req_ops=state.get("pending_ops") or None, req_base=state.get("req_base") or None)
        best = {"hard": hard, "level": state["level"], "fixable": fixable_hard(base, draft, state.get("today"))}
    return {"draft_id": draft_id, "best": best, "log": [f"重排（范围级别 {state['level']}）：硬冲突 {hard} 项"]}


def global_check(state: TravelState) -> dict:
    """全局复检结果汇总（复检本身已对整份行程、全部有效要求执行）。"""
    b = state["best"]
    return {"log": [f"全局复检：当前最优方案硬冲突 {b['hard']} 项（级别 {b['level']}）"]}


def route_after_check(state: TravelState) -> str:
    # 只要求“某天加上/挪到某天”，但重排到这一天仍排不进去：如实说排不下，别拿别的安排凑数
    loc = Located.model_validate(state["located"])
    if loc.pin_only and state["level"] >= 2 and state["best"]["hard"] > 0:
        return "pin_blocked"
    # 只有“扩大范围可能解决”的冲突才值得扩大；与已预约/锁定安排的矛盾交给用户取舍
    if state["best"]["fixable"] > 0 and state["level"] < MAX_LEVEL and not _fill_blocked(state):
        return "widen"
    return "present_changes"


def _fill_blocked(state: TravelState) -> bool:
    """“在某天加一个新地点”但那天放不下时，扩大重排范围只会把别的安排也一起打乱，最后仍然加不进去。

    这种情况应当如实说“排不下”，而不是先重排整个行程再承认没排上——用户只要求加一个，
    其他安排不该被挪动。只在“加一个”这种诉求上生效，其它修改照旧逐级扩大。"""
    store, _hub, user_id, trip_id = _env(state)
    reqs = _req_view(state) or Ledger(store, user_id, trip_id).active()
    add_ops = [r for r in reqs if r.kind in ("must_visit", "pace_full") and r.scope in ("day", "segment") and r.scope_date]
    if not add_ops:
        return False
    # 级别 2 已经把目标日整体重排过一遍，还是放不下；级别 3 只会去动别的天，
    # 而这条要求钉死在某一天，动别的天不可能让它成真。
    return state["level"] >= 2


def widen(state: TravelState) -> dict:
    return {"level": state["level"] + 1, "log": [f"局部修复未通过，扩大调整范围到级别 {state['level'] + 1}"]}


def present_changes(state: TravelState) -> dict:
    """展示变化、原因与影响，等待确认。草案不覆盖正式行程。"""
    store, hub, user_id, trip_id = _env(state)
    base = _base_itin(store, state)
    d = store.get_draft(state["draft_id"])
    draft: Itinerary = d["itinerary"]
    loc = Located.model_validate(state["located"])
    draft = clothing.advise(draft, _req_view(state) or Ledger(store, user_id, trip_id).active(), today=state.get("today"),
                            packed=(store.get_profile(user_id).get("packed") or {}).get(trip_id))
    df = conclude(base, draft, state["best"]["level"], loc, state.get("today"))
    head = (state.get("outcome") or {}).get("message", "") if state.get("intent") == "feedback" else ""
    if not df.changes:
        tips = ("\n提示：" + "；".join(loc.notes)) if loc.notes else ""
        if draft.hard_violations:   # 行程没法改，但冲突真实存在：必须告诉用户，不能当作“无需修改”
            store.set_draft_status(state["draft_id"], "rejected")
            msg = ((head + "\n\n") if head else "") + "行程没有改动，但存在需要你取舍的冲突：\n" + \
                "\n".join(f"- {v.message}" for v in draft.hard_violations) + "\n\n" + df.scope_note.split(" ", 1)[-1] + tips + \
                "\n\n（这条要求没有保存；行程和已确认的要求都保持不变。）"
            return {"draft_id": None, "outcome": {"status": "conflict", "message": msg, "checks": state.get("checks", [])},
                    "log": ["重排未能改动行程，存在需用户取舍的冲突"]}
        fills = [o for o in (state.get("pending_ops") or []) if o.get("kind") == "pace_full"]
        if fills and not any(c.change == "added" for c in df.changes):
            # “再加一个”但那天确实塞不下：不能说“行程不需要改动让要求生效”，那等于骗用户
            store.set_draft_status(state["draft_id"], "rejected")
            tag = (fills[0].get("scope_date") or "")[5:] or "这一天"
            msg = ((head + "\n\n") if head else "") + (
                f"{tag} 已经排满，这次没能再加进新的安排。"
                "可以先去掉了当天的一个地点再加，把某个安排换到别的天，或直接说想加的具体地方（例如“加个法华寺”）。"
                + tips + "\n\n（这条要求没有保存；行程和已确认的要求都保持不变。）")
            return {"draft_id": None, "outcome": {"status": "conflict", "message": msg, "checks": state.get("checks", [])},
                    "log": ["用户要求“再加一个”，但目标日已排满，如实报冲突"]}
        if state.get("pending_ops"):   # 只改要求、行程已满足：保留草案，让用户确认后要求才生效
            store.save_draft(state["draft_id"], draft, df.model_dump_json(), state.get("change_reason", ""), state.get("origin", ""),
                             req_ops=state.get("pending_ops"), req_base=state.get("req_base"))
            msg = ((head + "\n\n") if head else "") + "行程不需要改动，但上面的要求变更会在你确认后生效。" + tips
            return {"draft_id": state["draft_id"], "outcome": {"status": "awaiting_confirm", "message": msg, "draft_id": state["draft_id"],
                                                               "checks": state.get("checks", [])},
                    "log": ["行程无需改动，生成仅含要求变更的草案"]}
        store.set_draft_status(state["draft_id"], "rejected")
        un = getattr(draft, "unscheduled", []) or []
        why = ("\n没排进去的：" + "；".join(f"{u.name}（{u.reason}）" for u in un[:3])) if un else ""
        return {"draft_id": None, "outcome": {"status": "no_change", "message": ((head + "\n\n") if head else "") +
                                              "重新检查后行程无需改动。" + tips + why, "checks": state.get("checks", [])},
                "log": ["重排结果与原行程一致"]}
    store.save_draft(state["draft_id"], draft, df.model_dump_json(), state.get("change_reason", ""), state.get("origin", ""))
    msg = (head + "\n\n" if head else "") + summarizer.explain_changes(draft, df, loc.notes, state.get("req_snapshot", []),
                                                                      state.get("change_reason", ""), state.get("trace_id", ""))
    return {"outcome": {"status": "awaiting_confirm", "message": msg, "draft_id": state["draft_id"], "checks": state.get("checks", [])},
            "log": ["已生成修订草案，等待用户确认"]}


def route_after_present_changes(state: TravelState) -> str:
    return "confirm_draft" if state.get("draft_id") else END


# =========================================================================== 组图
def build_graph(checkpointer=None):
    g = StateGraph(TravelState)
    for name, fn in [("main_router", main_router), ("load_requirements", load_requirements), ("parse_notes", parse_notes),
                     ("evaluate_cities", evaluate_cities_node), ("select_city", select_city), ("prepare_planning", prepare_planning),
                     ("schedule", schedule), ("validate", validate_node), ("revise", revise), ("present_draft", present_draft), ("agent_review", agent_review),
                     ("confirm_draft", confirm_draft), ("save_itinerary", save_itinerary), ("adopt_draft", save_itinerary),
                     ("discard_draft", discard_draft),
                     ("apply_feedback", apply_feedback), ("refresh_facts", refresh_facts), ("locate_affected", locate_affected),
                     ("no_change", no_change), ("pin_blocked", pin_blocked), ("local_replan", local_replan), ("global_check", global_check), ("widen", widen),
                     ("present_changes", present_changes)]:
        g.add_node(name, fn)
    g.add_edge(START, "main_router")
    g.add_edge("main_router", "load_requirements")
    g.add_conditional_edges("load_requirements", route_intent, ["parse_notes", "prepare_planning", "apply_feedback", "refresh_facts", "adopt_draft", END])
    g.add_edge("parse_notes", "evaluate_cities")
    g.add_conditional_edges("evaluate_cities", route_after_cities, ["select_city", END])
    g.add_conditional_edges("select_city", route_after_select, ["prepare_planning", END])
    g.add_conditional_edges("prepare_planning", route_after_prepare, ["schedule", END])
    g.add_edge("schedule", "validate")
    g.add_conditional_edges("validate", route_after_validate, ["revise", "agent_review"])
    g.add_edge("agent_review", "present_draft")
    g.add_edge("revise", "schedule")
    g.add_edge("present_draft", "confirm_draft")
    g.add_conditional_edges("confirm_draft", route_after_confirm, ["save_itinerary", "apply_feedback", "discard_draft"])
    g.add_conditional_edges("save_itinerary", route_after_save, ["confirm_draft", END])
    g.add_conditional_edges("adopt_draft", route_after_save, ["confirm_draft", END])
    g.add_edge("discard_draft", END)
    g.add_conditional_edges("apply_feedback", route_after_feedback, ["locate_affected", "prepare_planning", END])
    g.add_conditional_edges("refresh_facts", route_after_refresh, ["locate_affected", END])
    g.add_conditional_edges("locate_affected", route_after_locate, ["no_change", "pin_blocked", "local_replan"])
    g.add_edge("no_change", END)
    g.add_edge("pin_blocked", END)
    g.add_edge("local_replan", "global_check")
    g.add_conditional_edges("global_check", route_after_check, ["widen", "present_changes", "pin_blocked"])
    g.add_edge("widen", "local_replan")
    g.add_conditional_edges("present_changes", route_after_present_changes, ["confirm_draft", END])
    return g.compile(checkpointer=checkpointer)


def open_checkpointer(path=None) -> SqliteSaver:
    """持久化检查点：进程重启后可按 thread_id（= trip_id）恢复到中断处。"""
    path = path or get_settings().checkpoint_path
    conn = sqlite3.connect(str(path), check_same_thread=False)
    saver = SqliteSaver(conn)
    saver.setup()
    return saver
