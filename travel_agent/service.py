"""应用服务层：界面、命令行、调度器和测试都通过它驱动同一个 LangGraph 工作流。

- thread_id = trip_id：每个旅行一条独立的工作流线程，进度保存在 SQLite 检查点里。
- 业务数据（笔记、地点、要求、行程版本）在业务库里，按 user_id / trip_id 隔离。
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime
from typing import Any, Optional

from langgraph.types import Command

from travel_agent import demo
from travel_agent.graph.workflow import build_graph, open_checkpointer
from travel_agent.ingest import pipeline
from travel_agent.ingest.places import choose_poi, dedupe_by_poi, match_place
from travel_agent.memory.requirements import Ledger
from travel_agent.models import CandidatePlace, Fact, Itinerary, TripParams, new_id
from travel_agent.planning.common import collect_hotels
from travel_agent.config import get_settings
from travel_agent.providers.hub import DataHub
from travel_agent.providers.wendao import WendaoClient
from travel_agent.scheduler import nightly
from travel_agent.storage.db import Store, get_store

log = logging.getLogger(__name__)


class TripService:
    def __init__(self, store: Optional[Store] = None, checkpointer=None):
        self.store = store or get_store()
        self.checkpointer = checkpointer or open_checkpointer()
        self.graph = build_graph(self.checkpointer)

    # ------------------------------------------------------------ 基础
    def hub(self, trace_id: str = "") -> DataHub:
        return DataHub(self.store, trace_id=trace_id)

    def create_trip(self, user_id: str, params: Optional[TripParams] = None, trip_id: Optional[str] = None) -> str:
        trip_id = trip_id or new_id("trip")
        self.store.create_trip(trip_id, user_id, self._norm_params(params) if params else params)
        return trip_id

    @staticmethod
    def _norm_params(params: TripParams) -> TripParams:
        """到达/返程时间统一成 HH:MM；看不懂的时间直接报错，不写进数据库。"""
        from travel_agent.planning.common import norm_time

        def _fmt(v, label):
            if v is None or not str(v).strip():
                return None
            t = norm_time(v)
            if t is None:
                raise ValueError(f"{label}“{v}”看不懂，请写成 HH:MM（例如 10:06）")
            return t

        return params.model_copy(update={"arrive_time": _fmt(params.arrive_time, "到达时间"),
                                         "return_time": _fmt(params.return_time, "返程时间")})

    def set_params(self, trip_id: str, params: TripParams) -> None:
        """保存出行条件。"""
        self.store.update_trip(trip_id, params=self._norm_params(params))

    def _cfg(self, trip_id: str) -> dict:
        return {"configurable": {"thread_id": trip_id}}

    def _user(self, trip_id: str) -> str:
        trip = self.store.get_trip(trip_id)
        if trip is None:
            raise KeyError(f"没有这个旅行：{trip_id}")
        return trip["user_id"]

    # ------------------------------------------------------------ 工作流
    def pending(self, trip_id: str) -> Optional[dict[str, Any]]:
        """当前是否停在等待用户决定的中断点（选城 / 确认草案）。重启进程后同样可查。"""
        snap = self.graph.get_state(self._cfg(trip_id))
        for task in snap.tasks or ():
            for it in task.interrupts or ():
                return dict(it.value)
        return None

    def state(self, trip_id: str) -> dict[str, Any]:
        return dict(self.graph.get_state(self._cfg(trip_id)).values or {})

    def _result(self, trip_id: str, trace_id: str) -> dict[str, Any]:
        st = self.state(trip_id)
        return {"trip_id": trip_id, "trace_id": trace_id, "pending": self.pending(trip_id), "outcome": st.get("outcome") or {},
                "log": st.get("log", []), "city_options": st.get("city_options", []), "intent": st.get("intent")}

    def send(self, trip_id: str, event: dict[str, Any]) -> dict[str, Any]:
        """提交一个新事件（推荐城市 / 规划 / 反馈 / 定时复核）。若有未处理的中断，它会被新事件取代。"""
        trace_id = uuid.uuid4().hex[:12]
        user_id = self._user(trip_id)
        prev = self.state(trip_id)
        if self.pending(trip_id) and prev.get("draft_id"):
            self.store.set_draft_status(prev["draft_id"], "superseded")
        log.info("event trace=%s trip=%s type=%s", trace_id, trip_id, event.get("type"))
        self.graph.invoke({"user_id": user_id, "trip_id": trip_id, "trace_id": trace_id, "event": event}, self._cfg(trip_id))
        return self._result(trip_id, trace_id)

    def resume(self, trip_id: str, value: dict[str, Any]) -> dict[str, Any]:
        """对中断点作答后继续原任务（不会从头重跑、不会重新导入笔记）。"""
        if not self.pending(trip_id):
            raise RuntimeError("当前没有等待确认的事项")
        self.graph.invoke(Command(resume=value), self._cfg(trip_id))
        return self._result(trip_id, self.state(trip_id).get("trace_id", ""))

    # 便捷封装
    def recommend(self, trip_id: str, text: str = "", today: Optional[str] = None) -> dict[str, Any]:
        return self.send(trip_id, {"type": "recommend", "text": text, "today": today})

    def plan_city(self, trip_id: str, city: str, today: Optional[str] = None, preferred_hotel_id: Optional[str] = None) -> dict[str, Any]:
        return self.send(trip_id, {"type": "plan", "city": city, "today": today, "preferred_hotel_id": preferred_hotel_id})

    def fill_unset(self, trip_id: str, today: Optional[str] = None) -> dict[str, Any]:
        """把还没表态的地点按“可选”排上，再生成新草案（保留现在的住宿）。"""
        trip = self.store.get_trip(trip_id)
        city = (trip.get("city") or "").rstrip("市")
        if not city:
            raise ValueError("还没有选定城市，先规划一次再补排")
        n = 0
        for p in self.store.get_places(trip_id):
            if (p.city or "").rstrip("市") != city:      # 只补这次要去的城市，别把别的城市的收藏也改掉
                continue
            if p.priority == "unset" and p.category in ("attraction", "restaurant", "other"):
                p.priority = "optional"  # type: ignore[assignment]
                self.store.save_place(trip_id, p)
                n += 1
        itin = self.store.get_itinerary(trip_id)
        hotel = itin.hotel.place_id if itin and itin.hotel else None
        res = self.plan_city(trip_id, city, today, preferred_hotel_id=hotel)
        return {**res, "filled": n}

    def feedback(self, trip_id: str, text: str, today: Optional[str] = None) -> dict[str, Any]:
        if (p := self.pending(trip_id)) and p.get("kind") == "confirm_plan":
            return self.resume(trip_id, {"action": "modify", "text": text})
        return self.send(trip_id, {"type": "feedback", "text": text, "today": today})

    def choose_city(self, trip_id: str, city: str) -> dict[str, Any]:
        return self.resume(trip_id, {"city": city})

    def confirm(self, trip_id: str, ack_conflicts: bool = False) -> dict[str, Any]:
        """确认草案。ack_conflicts=True 表示用户已知悉仍有“必去/指定日期没排上”的冲突，仍要采用。"""
        decision = {"action": "confirm", "ack": ack_conflicts}
        if self.pending(trip_id):
            return self.resume(trip_id, decision)
        # 中断点可能已经结束（进程重启、上次采用被拦下）：库里仍有一份待确认草案时，重新走一次采用，
        # 不能因为“没有等待确认的事项”就让界面把草案一起弄丢。
        pend = self.store.pending_drafts(trip_id)
        if pend:
            return self.send(trip_id, {"type": "adopt", "draft_id": pend[-1]["draft_id"], "ack": ack_conflicts})
        raise RuntimeError("当前没有等待确认的事项")

    def reject(self, trip_id: str) -> dict[str, Any]:
        if self.pending(trip_id):
            return self.resume(trip_id, {"action": "reject"})
        pend = self.store.pending_drafts(trip_id)
        if pend:
            for d in pend:
                self.store.set_draft_status(d["draft_id"], "rejected")
            return {**self._result(trip_id, ""),
                    "outcome": {"status": "rejected", "message": "已放弃这份草案，正式行程没有变化。"}}
        raise RuntimeError("当前没有等待确认的事项")

    # ------------------------------------------------------------ 笔记与地点
    def import_links(self, trip_id: str, text: str) -> list[pipeline.ImportResult]:
        trace_id = uuid.uuid4().hex[:12]
        return pipeline.import_text(self.store, self.hub(trace_id), self._user(trip_id), trip_id, text, trace_id)

    def import_manual(self, trip_id: str, text: str = "", title: str = "", image_paths: Optional[list[str]] = None) -> pipeline.ImportResult:
        return pipeline.import_manual(self.store, self.hub(), self._user(trip_id), trip_id, text, title, image_paths)

    def supplement(self, trip_id: str, note_key: str, text: str = "", image_paths: Optional[list[str]] = None) -> pipeline.ImportResult:
        return pipeline.supplement(self.store, self.hub(), self._user(trip_id), trip_id, note_key, text, image_paths)

    def import_demo(self, trip_id: str, with_priorities: bool = False) -> list[pipeline.ImportResult]:
        out = demo.import_demo_notes(self.store, self.hub(), self._user(trip_id), trip_id)
        if with_priorities:
            demo.apply_demo_priorities(self.store, trip_id)
        return out

    def places(self, trip_id: str) -> list[CandidatePlace]:
        """读地点时顺手按 POI 去重：早期版本反复导入同一家酒店会留下多条重复记录。"""
        raw = self.store.get_places(trip_id)
        places, removed = dedupe_by_poi(raw)
        if removed:
            for pid in removed:
                self.store.delete_place(pid)
            for p in places:
                self.store.save_place(trip_id, p)
        return places

    def set_priority(self, place_id: str, priority: str) -> None:
        p = self.store.get_place(place_id)
        p.priority = priority  # type: ignore[assignment]
        self.store.save_place(self._trip_of(place_id), p)

    def _trip_of(self, place_id: str) -> str:
        return self.store._q("SELECT trip_id FROM places WHERE place_id=?", (place_id,))[0]["trip_id"]

    def select_branch(self, place_id: str, poi_id: str) -> None:
        """用户为歧义地点选择分店；若因此与另一条收藏指向同一 POI，则合并并保留全部来源。"""
        trip_id = self._trip_of(place_id)
        p = choose_poi(self.store.get_place(place_id), poi_id)
        self.store.save_place(trip_id, p)
        places, removed = dedupe_by_poi(self.store.get_places(trip_id))
        for pid in removed:
            self.store.delete_place(pid)
        for x in places:
            self.store.save_place(trip_id, x)

    def add_place(self, trip_id: str, name: str, city: str, category: str = "attraction", priority: str = "optional") -> CandidatePlace:
        """手动添加地点（模型不可用或笔记里没有时）。同样要经过地图匹配。"""
        p = match_place(CandidatePlace(name=name, city=city, category=category, priority=priority), self.hub())  # type: ignore[arg-type]
        p.match_note = "用户手动添加；" + p.match_note
        self.store.save_place(trip_id, p)
        return p

    # ------------------------------------------------------------ 行程与要求
    def itinerary(self, trip_id: str, version: Optional[int] = None) -> Optional[Itinerary]:
        return self.store.get_itinerary(trip_id, version)

    def ledger(self, trip_id: str) -> Ledger:
        return Ledger(self.store, self._user(trip_id), trip_id)

    def mark_reserved(self, trip_id: str, item_id: str, slot_start: Optional[str] = None, slot_end: Optional[str] = None) -> bool:
        """用户登记“这项我已预约”（系统不代订）。直接更新正式行程中的该项并锁定。"""
        itin = self.store.get_itinerary(trip_id)
        if itin is None:
            return False
        for _, it in itin.all_items():
            if it.item_id == item_id:
                it.booking.status, it.locked = "reserved", True
                it.booking.slot_start, it.booking.slot_end = slot_start or it.start, slot_end or it.end
                self.store._x("UPDATE itineraries SET json=? WHERE trip_id=? AND version=?", (itin.model_dump_json(), trip_id, itin.version))
                return True
        return False

    # ------------------------------------------------------------ 酒店报价（用户登记 / 笔记线索）
    def hotel_candidates(self, trip_id: str):
        trip = self.store.get_trip(trip_id)
        city = (trip.get("city") or "").rstrip("市")
        if not city:
            return []
        return collect_hotels(self.store, self.hub(), self._user(trip_id), trip_id, city, trip["params"].dates())

    def set_hotel_quote(self, trip_id: str, poi_id: str, date: str, price: float, source: str = "用户查询后填写", room: str = "") -> Fact:
        """登记某一晚的实际报价。来源与查询时间一并保存；这是“指定日期的价格”的唯一可信来源。"""
        f = Fact(key=f"hotel_quote:{poi_id}:{date}", value={"price": float(price), "source": source, "room": room},
                 source=source, applies_to=date, status="confirmed", ttl_hours=72)
        self.store.put_fact(f)
        return f

    # ------------------------------------------------------------ 携程问道：酒店推荐与报价
    def wendao(self, trace_id: str = "") -> Optional[WendaoClient]:
        s = get_settings()
        return WendaoClient(s.wendao_api_key, self.store, trace_id=trace_id) if s.wendao_api_key else None

    def wendao_hotels(self, trip_id: str, area: str = "", budget: Optional[float] = None) -> dict[str, Any]:
        """按本次旅行的城市与入住日期，向携程问道查询酒店与最低价。"""
        client = self.wendao()
        trip = self.store.get_trip(trip_id)
        if trip is None:
            return {"ok": False, "error": "没有这个旅行"}
        city = (trip.get("city") or "").rstrip("市")
        dates = trip["params"].dates()
        if client is None:
            return {"ok": False, "error": "未配置 WENDAO_API_KEY"}
        if not city or not dates:
            return {"ok": False, "error": "请先确定城市和出行日期"}
        checkin, checkout = dates[0], dates[-1] if len(dates) > 1 else dates[0]
        try:
            hotels, md, q = client.search_hotels(city, checkin, checkout, max(1, trip["params"].people), budget, area)
        except RuntimeError as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, "city": city, "checkin": checkin, "checkout": checkout, "query": q, "markdown": md,
                "hotels": [{"name": h.clean_name, "price": h.price, "price_note": h.price_note, "distance": h.distance,
                            "url": h.url, "hotel_id": h.hotel_id} for h in hotels]}

    def wendao_import_hotels(self, trip_id: str, hotels: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
        """把问道返回的酒店匹配到高德 POI，作为候选酒店并登记各晚最低价。返回 (已导入, 未匹配的名称)。"""
        trip = self.store.get_trip(trip_id)
        if trip is None:
            return [], [h.get("name", "") for h in hotels]
        city = (trip.get("city") or "").rstrip("市")
        dates = trip["params"].dates()
        nights = dates[:-1] or dates[:1]
        hub = self.hub()
        imported, unmatched = [], []
        for h in hotels:
            name, price = h.get("name", ""), h.get("price")
            picks = [x for x in hub.search_poi(city, name) if "住宿" in (x.type or "") or x.type in ("hotel", "住宿服务")]
            if not picks and "(" in name:
                picks = [x for x in hub.search_poi(city, name.split("(")[0]) if "住宿" in (x.type or "") or x.type in ("hotel", "住宿服务")]
            if not picks:
                unmatched.append(name)
                continue
            poi = picks[0]
            place = CandidatePlace(name=poi.name, city=city, category="hotel", poi=poi, match_status="matched",
                                   match_note="来自携程问道的酒店推荐")
            self.store.save_place(trip_id, place)
            if price:
                src = "携程问道（最低价）"
                for d in nights:
                    self.set_hotel_quote(trip_id, poi.poi_id, d, float(price), source=src)
            imported.append({"name": poi.name, "price": price, "nights": nights, "url": h.get("url", "")})
        return imported, unmatched

    def wendao_quote_current(self, trip_id: str) -> dict[str, Any]:
        """向携程问道查询当前行程建议酒店的报价，并登记到每晚。"""
        client, itin = self.wendao(), self.itinerary(trip_id)
        if client is None:
            return {"ok": False, "error": "未配置 WENDAO_API_KEY"}
        if itin is None or itin.hotel is None:
            return {"ok": False, "error": "还没有确认的行程或酒店"}
        trip = self.store.get_trip(trip_id)
        dates = [d.date for d in itin.days]
        nights = dates[:-1] or dates[:1]
        try:
            price, md, q = client.quote_hotel(itin.city, itin.hotel.name, dates[0], dates[-1], max(1, trip["params"].people))
        except RuntimeError as e:
            return {"ok": False, "error": str(e)}
        if price:
            for d in nights:
                self.set_hotel_quote(trip_id, itin.hotel.place_id, d, float(price), source="携程问道（最低价）")
        return {"ok": bool(price), "price": price, "markdown": md, "nights": nights,
                "error": "" if price else "没有从携程问道拿到价格（可能该日期未开放预订）"}

    def parse_quote_text(self, trip_id: str, text: str) -> tuple[list[str], list[str]]:
        """从粘贴的文字里提取报价，例如“全季酒店 12-05 328元”。返回 (已登记, 看不懂的行)。"""
        import re
        cands = self.hotel_candidates(trip_id)
        done, bad = [], []
        for raw in re.split(r"[\n；;]+", text or ""):
            line = raw.strip()
            if not line:
                continue
            m_date = re.search(r"(\d{1,2})\s*[-/.月]\s*(\d{1,2})", line)
            m_price = re.search(r"(?:[￥¥]|价格?[:：]?\s*)\s*(\d+(?:\.\d+)?)\s*元?", line)
            if not m_price:
                m_price = re.search(r"(\d+(?:\.\d+)?)\s*元", line)
            if not (m_date and m_price):
                bad.append(line); continue
            month, day = int(m_date.group(1)), int(m_date.group(2))
            year = (self.store.get_trip(trip_id)["params"].start_date or "2026")[:4]
            date = f"{year}-{month:02d}-{day:02d}"
            core = line[:m_date.start()]
            hotel = None
            for h in cands:
                name = h.name.replace(" ", "")
                if name and (name in core.replace(" ", "") or core.replace(" ", "") in name):
                    hotel = h; break
            if hotel is None:
                key = re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]", "", core)
                hotel = next((h for h in cands if key and key in re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]", "", h.name)), None)
            if hotel is None:
                bad.append(line); continue
            self.set_hotel_quote(trip_id, hotel.place_id, date, float(m_price.group(1)), source="粘贴导入（用户提供）")
            done.append(f"{hotel.name} {date} {float(m_price.group(1)):.0f} 元")
        return done, bad

    def set_packed(self, trip_id: str, items: list[str]) -> None:
        user_id = self._user(trip_id)
        prof = self.store.get_profile(user_id)
        prof.setdefault("packed", {})[trip_id] = items
        self.store.save_profile(user_id, prof)

    # ------------------------------------------------------------ 21:00 复核（真实调度与“模拟”按钮共用）
    def nightly_check(self, trip_id: str, now: Optional[datetime] = None, trigger: str = "scheduled",
                      event_tag: str = "") -> dict[str, Any]:
        trip = self.store.get_trip(trip_id)
        itin = self.store.get_itinerary(trip_id)
        due = nightly.due_check(trip, itin, now)
        if due is None:
            return {"trip_id": trip_id, "status": "not_due", "message": "当前不需要复核（不是有效旅行、未到当地 21:00，或次日不在行程内）。"}
        check_day, target = due
        # 真实调度按“哪天复核过”去重；演示里同一天换个事件（雨→闭馆）要允许再跑一次，
        # 否则第二个事件会被当成重复丢掉，看起来像“复核没反应”。
        key = f"{trip_id}|{check_day}" + (f"|{event_tag}" if event_tag else "")
        ok, why = self.store.claim_scheduled_event(key, trip_id, check_day, target, trigger, itin.version)
        if not ok:
            return {"trip_id": trip_id, "status": "duplicate", "event_key": key, "message": f"{check_day} 的复核已执行过（{why}），不重复修改。"}
        if self.pending(trip_id):
            self.store.finish_scheduled_event(key, "deferred", {"reason": "用户有待确认的事项，稍后重试"})
            return {"trip_id": trip_id, "status": "deferred", "event_key": key, "message": "你有尚未确认的草案或选择，复核已顺延（稍后重试）。"}
        try:
            res = self.send(trip_id, {"type": "scheduled_check", "target_date": target, "today": check_day, "base_version": itin.version,
                                      "event_key": key, "trigger": trigger})
        except Exception as e:  # 记录失败，下次唤醒时有限重试
            log.exception("21:00 复核失败 trip=%s", trip_id)
            self.store.finish_scheduled_event(key, "failed", {"error": f"{type(e).__name__}: {e}"})
            return {"trip_id": trip_id, "status": "failed", "event_key": key, "message": f"复核失败，已记录并将重试：{type(e).__name__}"}
        st = res["outcome"].get("status")
        status = {"no_change": "done_no_change", "awaiting_confirm": "done_draft", "stale": "stale", "conflict": "done_conflict"}.get(st, "failed")
        self.store.finish_scheduled_event(key, status, {"outcome": st, "checks": res["outcome"].get("checks", []), "trigger": trigger,
                                                        "draft_id": res["outcome"].get("draft_id"), "base_version": itin.version})
        return {**res, "status": status, "event_key": key, "target_date": target, "trigger": trigger,
                "message": res["outcome"].get("message", "")}
