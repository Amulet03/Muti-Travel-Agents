"""给网页前端用的薄接口层（8000 端口）。

原则：
- 这里只做“参数搬运 + 序列化”，所有判断、排程、校验、重排都调用 TripService（也就是 Streamlit 用的同一套）。
- 每个会改数据的状态变更接口，都返回改完之后的完整状态，前端直接整体替换，不用自己拼。
- 演示用的“今天”由前端传参，不写死在服务端；21:00 复核接口会明确标注是模拟触发。
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from travel_agent.api.geo import gcj02_to_wgs84, path_to_wgs84
from travel_agent.config import get_settings
from travel_agent.ingest.pipeline import STATUS_TEXT
from travel_agent.memory.requirements import KIND_LABEL, PART_LABEL, SCOPE_LABEL
from travel_agent.models import ChangeOp, TripParams
from travel_agent.scheduler.nightly import inject_sim_event
from travel_agent.service import TripService

log = logging.getLogger(__name__)
S = get_settings()
svc = TripService()

app = FastAPI(title="收藏变行程 API", version="1.0", description="MultiTravel itinerary and preference API")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000", "http://127.0.0.1:3000", "http://localhost:8501"],
    allow_origin_regex=r"^http://(127\.0\.0\.1|localhost|\d+\.\d+\.\d+\.\d+|[a-z0-9-]+\.local):\d+$",
    allow_methods=["*"],
    allow_headers=["*"],
)
for _name in ("uploads", "images"):
    _d = S.data_dir / _name
    _d.mkdir(parents=True, exist_ok=True)
    app.mount(f"/media/{_name}", StaticFiles(directory=str(_d)), name=_name)


# --------------------------------------------------------------------------- 小工具
def _media_url(p: str) -> str:
    """把本地图片路径变成浏览器可访问的地址；不在数据目录里的返回空串（不暴露其它路径）。"""
    if not p:
        return ""
    try:
        rel = Path(p).resolve().relative_to(S.data_dir.resolve())
    except (ValueError, OSError):
        return ""
    if len(rel.parts) >= 2 and rel.parts[0] in ("uploads", "images"):
        return "/media/" + "/".join(rel.parts)
    return ""


def _trip_or_404(trip_id: str) -> dict[str, Any]:
    t = svc.store.get_trip(trip_id)
    if t is None:
        raise HTTPException(404, f"没有这个旅行：{trip_id}")
    return t


def _wgs(itinerary: Any) -> None:
    """把行程里所有坐标（高德 GCJ-02）就地转换成本地图用的 WGS-84，并给每条交通补真实折线。"""
    def conv(lat: Optional[float], lng: Optional[float]):
        if lat is None or lng is None:
            return lat, lng
        return gcj02_to_wgs84(lat, lng)

    for day in itinerary.days:
        for it in day.items:
            it.lat, it.lng = conv(it.lat, it.lng)
            it.transit_from_prev.path = path_to_wgs84(it.transit_from_prev.path)
    if itinerary.hotel is not None:
        itinerary.hotel.lat, itinerary.hotel.lng = conv(itinerary.hotel.lat, itinerary.hotel.lng)


def _itinerary_json(itin: Any, with_geometry: bool = True) -> Optional[dict[str, Any]]:
    if itin is None:
        return None
    it = itin.model_copy(deep=True)
    if with_geometry:
        _wgs(it)
    return it.model_dump(mode="json")


def _req_change(op: dict[str, Any]) -> dict[str, Any]:
    """把草案里的候选要求变更转成界面可读的一行（采用后才写入正式账本）。"""
    scope = op.get("scope") or "trip"
    where = (SCOPE_LABEL.get(scope, scope) if scope in ("long_term", "trip")
             else f"{op.get('scope_date') or ''}{PART_LABEL.get(op.get('scope_part'), '')}")
    verb = {"add": "新增", "replace": "替换", "revoke": "撤销", "override_day": "单日例外"}.get(op.get("op"), op.get("op"))
    return {"op": op.get("op"), "verb": verb, "kind": op.get("kind"),
            "kind_label": KIND_LABEL.get(op.get("kind"), op.get("kind")), "scope_label": where,
            "strength": "硬" if op.get("strength") == "hard" else "软", "content": op.get("content", "")}


def _notes_payload(trip_id: str, user_id: str) -> list[dict[str, Any]]:
    out = []
    for n in svc.store.trip_notes(user_id, trip_id):
        ocr_rows = svc.store.get_ocr(user_id, n.note_key)
        ocr_text, ok = "", 0
        for r in ocr_rows:
            d = r.get("result") or {}
            text = r.get("edited_text") if r.get("edited_text") is not None else (d.get("text") or "")
            if d.get("status") == "ok" or text:
                ok += 1
                ocr_text += (text or "") + "\n"
        out.append({
            "note_key": n.note_key, "title": n.title, "source_url": n.source_url, "status": n.status,
            "status_text": STATUS_TEXT.get(n.status, n.status), "reason": n.reason,
            "body": (n.body or "")[:1500], "body_chars": len(n.body or ""),
            "published_at": n.published_at, "origin": n.origin,
            # 演示笔记是项目自编的合成样本：前端必须能一眼认出，绝不能被当成导入的真实笔记
            "is_demo": bool(n.note_key.startswith("demo_") or "演示样本" in (n.reason or "")),
            "images": [{"index": i.index, "url": _media_url(i.local_path), "status": i.status} for i in n.images],
            "images_total": len(n.images), "ocr_ok": ok,
            "ocr_text": ocr_text.strip()[:1200],
        })
    return out


def _state(trip_id: str) -> dict[str, Any]:
    trip = _trip_or_404(trip_id)
    params: TripParams = trip["params"]
    user_id = trip["user_id"]
    places = svc.places(trip_id)
    ledger = svc.ledger(trip_id)
    itin = svc.itinerary(trip_id)
    pending = svc.pending(trip_id)
    draft = None
    if pending and pending.get("draft_id"):
        d = svc.store.get_draft(pending["draft_id"])
        if d:
            draft = {"draft_id": d["draft_id"], "base_version": d["base_version"], "reason": d["reason"],
                     "origin": d["origin"], "itinerary": _itinerary_json(d["itinerary"]),
                     "changes": json.loads(d["diff_json"]) if d.get("diff_json") else None,
                     "req_changes": [_req_change(x) for x in d.get("req_ops") or []]}
    if draft is None:
        # 中断点已经结束（进程重启、采用被拦下）但库里还有待确认草案：继续把这张卡片给出来，
        # 而不是让界面以为“什么都没有”。点采用时服务层会重新走一次采用。
        pend = svc.store.pending_drafts(trip_id)
        if pend:
            d = pend[-1]
            draft = {"draft_id": d["draft_id"], "base_version": d["base_version"], "reason": d["reason"],
                     "origin": d["origin"], "itinerary": _itinerary_json(d["itinerary"]),
                     "changes": json.loads(d["diff_json"]) if d.get("diff_json") else None,
                     "req_changes": [_req_change(x) for x in d.get("req_ops") or []]}
            if not pending:
                pending = {"kind": "confirm_plan", "draft_id": d["draft_id"], "message": ""}
    reqs = ledger.active()
    return {
        "trip": {"trip_id": trip_id, "user_id": user_id, "city": trip.get("city"), "created_at": trip.get("created_at")},
        "params": {**params.model_dump(), "dates": params.dates()},
        "places": [p.model_dump(mode="json") for p in places],
        "notes": _notes_payload(trip_id, user_id),
        "pending": pending,
        "city_options": svc.state(trip_id).get("city_options", []),
        "draft": draft,
        "itinerary": _itinerary_json(itin),
        "version": (itin.version if itin else 0),
        "versions": [{k: v for k, v in x.items() if k in ("version", "created_at", "change_reason")}
                     for x in svc.store.list_versions(trip_id)],
        "requirements": [{**r.model_dump(mode="json"), "kind_label": KIND_LABEL.get(r.kind, r.kind),
                          "scope_label": (SCOPE_LABEL[r.scope] if r.scope in ("long_term", "trip")
                                          else f"{r.scope_date or ''}{PART_LABEL.get(r.scope_part, '')}")}
                         for r in reqs],
        "pending_requirements": [{**r.model_dump(mode="json"), "kind_label": KIND_LABEL.get(r.kind, r.kind)}
                                 for r in ledger.pending()],
        "agent": svc.state(trip_id).get("agent"),
        "scheduled_events": svc.store.scheduled_events(trip_id),
        "counts": {
            "places": len(places), "notes": len(svc.store.trip_notes(user_id, trip_id)),
            "must": sum(p.priority == "must" for p in places), "unset": sum(p.priority == "unset" for p in places),
            "ambiguous": sum(p.match_status == "ambiguous" for p in places),
        },
    }


def _run(fn):
    """统一的错误翻译：参数问题 400、找不到 404、状态不对 409。"""
    try:
        return fn()
    except HTTPException:
        raise
    except KeyError as e:
        raise HTTPException(404, str(e).strip("'\""))
    except ValueError as e:
        raise HTTPException(400, str(e))
    except RuntimeError as e:
        raise HTTPException(409, str(e))


def _imports(items) -> list[dict[str, Any]]:
    return [{**r.model_dump(), "status_text": r.status_text} for r in items]


# --------------------------------------------------------------------------- 状态与演示工具
@app.get("/api/status")
def status() -> dict[str, Any]:
    engines = [{"key": k, "label": k, "value": v,
                "real": v.startswith("真实") or v.startswith("本地")} for k, v in S.mode_report().items()]
    return {"engines": engines, "real_count": sum(e["real"] for e in engines), "total": len(engines),
            "wendao": bool(S.wendao_api_key), "today": date.today().isoformat(),
            "date_hint": "服务端日期仅供参照；演示的“今天”由页面上的模拟日期决定。"}


class NightlyIn(BaseModel):
    today: str                       # 模拟“今天”（当地日期），复核次日
    event: str = "none"              # none | rain_morning | venue_closed | booking_cancelled
    place_id: Optional[str] = None


@app.post("/api/trips/{trip_id}/nightly")
def nightly(trip_id: str, body: NightlyIn) -> dict[str, Any]:
    def go():
        itin = svc.itinerary(trip_id)
        if itin is None:
            raise ValueError("确认行程后才能复核")
        eve = date.fromisoformat(body.today)
        target = (eve + timedelta(days=1)).isoformat()
        if body.event == "rain_morning":
            inject_sim_event(svc.store, "rain_morning", itin.city, target)
        elif body.event in ("venue_closed", "booking_cancelled") and body.place_id:
            inject_sim_event(svc.store, body.event, itin.city, target, place_id=body.place_id)
        res = svc.nightly_check(trip_id, now=datetime.combine(eve, time(21, 0)), trigger="simulated",
                                event_tag=f"{body.event}:{body.place_id or ''}")
        checks = (res.get("outcome") or {}).get("checks") or []
        return {"result": res, "checks": checks, "target_date": target,
                "simulated": True, "note": "这是页面上的模拟触发；真实运行时由独立调度进程按目的地时间 21:00 执行。"}
    return _run(go)


# --------------------------------------------------------------------------- 旅行
@app.get("/api/trips")
def list_trips(user_id: str = "demo_user") -> dict[str, Any]:
    out = []
    for t in svc.store.list_trips(user_id=user_id):
        p: TripParams = t["params"]
        auto_label = f"{t.get('city') or '未安排城市'} · {p.start_date or '未定日期'}"
        out.append({"trip_id": t["trip_id"], "city": t.get("city"), "start_date": p.start_date, "end_date": p.end_date,
                    "people": p.people, "budget": p.budget_total, "updated_at": t.get("updated_at"),
                    "title": t.get("title") or "",
                    "label": t.get("title") or auto_label,
                    "has_itinerary": svc.itinerary(t["trip_id"]) is not None,
                    "has_content": not svc.store.trip_is_blank(t["trip_id"])})
    return {"trips": out}


class TripRenameIn(BaseModel):
    title: str = ""


@app.patch("/api/trips/{trip_id}")
def rename_trip(trip_id: str, body: TripRenameIn) -> dict[str, Any]:
    trip = _trip_or_404(trip_id)
    title = body.title.strip()[:40]
    svc.store.update_trip(trip_id, title=title or None)
    p: TripParams = trip["params"]
    return {"trip_id": trip_id, "title": title,
            "label": title or f"{trip.get('city') or '未安排城市'} · {p.start_date or '未定日期'}"}


@app.delete("/api/trips/{trip_id}")
def delete_trip(trip_id: str, force: bool = False) -> dict[str, Any]:
    if not svc.store.delete_trip(trip_id, force=force):
        raise HTTPException(409, "这条旅行已经有内容了；确认要删请带 force=true。")
    return {"deleted": True}


@app.post("/api/trips")
def create_trip(body: Optional[TripParams] = None, user_id: str = "demo_user") -> dict[str, Any]:
    trip_id = svc.create_trip(user_id, body or TripParams())
    return {"trip_id": trip_id, "state": _state(trip_id)}


@app.delete("/api/trips/{trip_id}")
def delete_trip(trip_id: str) -> dict[str, Any]:
    if not svc.store.delete_trip(trip_id):
        raise HTTPException(409, "这条旅行已经有内容了，不能删除。")
    return {"deleted": True}


@app.get("/api/trips/{trip_id}")
def get_state(trip_id: str) -> dict[str, Any]:
    return _state(trip_id)


# --------------------------------------------------------------------------- 笔记导入
class ImportIn(BaseModel):
    text: str = ""


@app.post("/api/trips/{trip_id}/import")
def import_notes(trip_id: str, body: ImportIn) -> dict[str, Any]:
    items = _run(lambda: svc.import_links(trip_id, body.text))
    return {"items": _imports(items), "state": _state(trip_id)}


@app.post("/api/trips/{trip_id}/demo")
def import_demo(trip_id: str) -> dict[str, Any]:
    items = _run(lambda: svc.import_demo(trip_id))
    return {"items": _imports(items), "state": _state(trip_id)}


def _save_uploads(trip_id: str, files: Optional[list[UploadFile]]) -> list[str]:
    import hashlib

    d = S.data_dir / "uploads" / trip_id
    d.mkdir(parents=True, exist_ok=True)
    out = []
    for f in files or []:
        data = f.file.read()
        if not data:
            continue
        p = d / f"{hashlib.sha256(data).hexdigest()[:16]}{Path(f.filename or 'x.png').suffix or '.png'}"
        p.write_bytes(data)
        out.append(str(p))
    return out


@app.post("/api/trips/{trip_id}/manual")
def import_manual(trip_id: str, text: str = Form(""), title: str = Form(""),
                  files: list[UploadFile] = File(default=[])) -> dict[str, Any]:
    paths = _save_uploads(trip_id, files)
    if not text.strip() and not paths:
        raise HTTPException(400, "正文和图片至少填一样")
    item = _run(lambda: svc.import_manual(trip_id, text, title, paths))
    return {"items": _imports([item]), "state": _state(trip_id)}


@app.post("/api/trips/{trip_id}/notes/{note_key}/supplement")
def supplement(trip_id: str, note_key: str, text: str = Form(""), files: list[UploadFile] = File(default=[])) -> dict[str, Any]:
    paths = _save_uploads(trip_id, files)
    if not text.strip() and not paths:
        raise HTTPException(400, "正文和图片至少填一样")
    item = _run(lambda: svc.supplement(trip_id, note_key, text, paths))
    return {"items": _imports([item]), "state": _state(trip_id)}


# --------------------------------------------------------------------------- 地点
class PriorityIn(BaseModel):
    priority: str                                   # unset | must | optional | skip
    place_ids: Optional[list[str]] = None           # 不给就按下面的筛选批量
    city: Optional[str] = None
    category: Optional[str] = None
    only_unset: bool = False


@app.post("/api/trips/{trip_id}/priority")
def set_priority(trip_id: str, body: PriorityIn) -> dict[str, Any]:
    def go():
        targets = svc.places(trip_id)
        if body.place_ids:
            want = set(body.place_ids)
            targets = [p for p in targets if p.place_id in want]
        else:
            if body.city:
                targets = [p for p in targets if (p.city or "").rstrip("市") == body.city.rstrip("市")]
            if body.category:
                targets = [p for p in targets if p.category == body.category]
            if body.only_unset:
                targets = [p for p in targets if p.priority == "unset"]
        for p in targets:
            svc.set_priority(p.place_id, body.priority)
        return {"changed": len(targets)}
    return {**_run(go), "state": _state(trip_id)}


class BranchIn(BaseModel):
    poi_id: str


@app.post("/api/trips/{trip_id}/places/{place_id}/branch")
def choose_branch(trip_id: str, place_id: str, body: BranchIn) -> dict[str, Any]:
    _run(lambda: svc.select_branch(place_id, body.poi_id))
    return {"state": _state(trip_id)}


class AddPlaceIn(BaseModel):
    name: str
    city: str
    category: str = "attraction"
    priority: str = "optional"


@app.post("/api/trips/{trip_id}/places")
def add_place(trip_id: str, body: AddPlaceIn) -> dict[str, Any]:
    p = _run(lambda: svc.add_place(trip_id, body.name, body.city, body.category, body.priority))
    return {"place": p.model_dump(mode="json"), "state": _state(trip_id)}


# --------------------------------------------------------------------------- 条件与要求
class ParamsIn(BaseModel):
    origin: Optional[str] = None
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    people: Optional[int] = None
    budget_total: Optional[float] = None
    arrive_time: Optional[str] = None
    return_time: Optional[str] = None


@app.put("/api/trips/{trip_id}/params")
def put_params(trip_id: str, body: ParamsIn) -> dict[str, Any]:
    def go():
        cur: TripParams = _trip_or_404(trip_id)["params"]
        merged = cur.model_copy(update={k: v for k, v in body.model_dump(exclude_none=True).items()})
        if merged.end_date and merged.start_date and merged.end_date < merged.start_date:
            raise ValueError("返程日期不能早于出发日期")
        svc.set_params(trip_id, merged)
        return {"saved": True}
    return {**_run(go), "state": _state(trip_id)}


class ReqIn(BaseModel):
    text: str = ""
    today: Optional[str] = None


@app.post("/api/trips/{trip_id}/requirements")
def add_requirement(trip_id: str, body: ReqIn) -> dict[str, Any]:
    res = _run(lambda: svc.feedback(trip_id, body.text, today=body.today))
    return {"outcome": res.get("outcome"), "state": _state(trip_id)}


@app.delete("/api/trips/{trip_id}/requirements/{req_id}")
def revoke_requirement(trip_id: str, req_id: str) -> dict[str, Any]:
    def go():
        led = svc.ledger(trip_id)
        req = next((r for r in led.active() if r.req_id == req_id), None)
        if req is None:
            raise KeyError(f"没有这条要求：{req_id}")
        led.apply([ChangeOp(op="revoke", kind=req.kind, content=f"撤销：{req.content}",
                            target_req_id=req.req_id, scope=req.scope)], "界面撤销")
        return {"revoked": req_id}
    return {**_run(go), "state": _state(trip_id)}


class ConfirmReqIn(BaseModel):
    accept: bool


@app.post("/api/trips/{trip_id}/requirements/{req_id}/confirm")
def confirm_requirement(trip_id: str, req_id: str, body: ConfirmReqIn) -> dict[str, Any]:
    msg = _run(lambda: svc.ledger(trip_id).confirm_pending(req_id, body.accept))
    return {"message": msg, "state": _state(trip_id)}


# --------------------------------------------------------------------------- 选城与行程
@app.post("/api/trips/{trip_id}/recommend")
def recommend(trip_id: str, body: ReqIn) -> dict[str, Any]:
    res = _run(lambda: svc.recommend(trip_id, body.text, body.today))
    return {"outcome": res.get("outcome"), "city_options": res.get("city_options"), "log": res.get("log"),
            "state": _state(trip_id)}


@app.post("/api/trips/{trip_id}/fill_unset")
def fill_unset(trip_id: str, body: ReqIn) -> dict[str, Any]:
    res = _run(lambda: svc.fill_unset(trip_id, body.today))
    return {"outcome": res.get("outcome"), "filled": res.get("filled", 0), "state": _state(trip_id)}


class CityIn(BaseModel):
    city: str
    today: Optional[str] = None


@app.post("/api/trips/{trip_id}/plan")
def plan(trip_id: str, body: CityIn) -> dict[str, Any]:
    res = _run(lambda: svc.plan_city(trip_id, body.city, body.today))
    return {"outcome": res.get("outcome"), "state": _state(trip_id)}


@app.post("/api/trips/{trip_id}/choose")
def choose(trip_id: str, body: CityIn) -> dict[str, Any]:
    res = _run(lambda: svc.choose_city(trip_id, body.city))
    return {"outcome": res.get("outcome"), "state": _state(trip_id)}


class ConfirmIn(BaseModel):
    ack: bool = False     # 用户已知悉“必去/指定日期没排上”的冲突，仍要采用


@app.post("/api/trips/{trip_id}/confirm")
def confirm(trip_id: str, body: Optional[ConfirmIn] = None) -> dict[str, Any]:
    res = _run(lambda: svc.confirm(trip_id, ack_conflicts=bool(body and body.ack)))
    return {"outcome": res.get("outcome"), "state": _state(trip_id)}


@app.post("/api/trips/{trip_id}/reject")
def reject(trip_id: str) -> dict[str, Any]:
    res = _run(lambda: svc.reject(trip_id))
    return {"outcome": res.get("outcome"), "state": _state(trip_id)}


class FeedbackIn(BaseModel):
    text: str = ""
    today: Optional[str] = None


@app.post("/api/trips/{trip_id}/feedback")
def feedback(trip_id: str, body: FeedbackIn) -> dict[str, Any]:
    def go():
        if body.text.strip():
            return svc.feedback(trip_id, body.text, today=body.today)
        return svc.send(trip_id, {"type": "feedback", "text": "", "today": body.today})   # 空文本 = 按当前要求重新检查
    res = _run(go)
    return {"outcome": res.get("outcome"), "log": res.get("log"), "state": _state(trip_id)}


# --------------------------------------------------------------------------- 酒店
@app.get("/api/trips/{trip_id}/hotels")
def hotels(trip_id: str) -> dict[str, Any]:
    cands = _run(lambda: svc.hotel_candidates(trip_id))
    return {"hotels": [h.model_dump(mode="json") for h in cands]}


class QuoteIn(BaseModel):
    poi_id: str
    date: str
    price: float
    room: str = ""


@app.post("/api/trips/{trip_id}/hotels/quote")
def quote(trip_id: str, body: QuoteIn) -> dict[str, Any]:
    _run(lambda: svc.set_hotel_quote(trip_id, body.poi_id, body.date, body.price, room=body.room))
    return {"saved": True, "state": _state(trip_id)}


class HotelAutoIn(BaseModel):
    area: str = ""
    budget: Optional[float] = None


@app.post("/api/trips/{trip_id}/hotels/auto")
def hotels_auto(trip_id: str, body: HotelAutoIn = HotelAutoIn()) -> dict[str, Any]:
    """自动给当前行程的酒店查一次携程最低价（不需要用户点“查询”）。

    先查推荐的那一家；查不到就按城市/日期查一批候选，并把价格登记成“指定日期报价”，
    供页面展示与后续重排使用。是否重排由用户在前端点一下决定，避免悄悄改动已确认的行程。
    """
    def go():
        itin = svc.itinerary(trip_id)
        if itin is None:
            raise ValueError("先生成并确认一份行程，再来查住宿报价")
        out: dict[str, Any] = {"ok": False, "price": None, "source": "", "error": "",
                               "imported": [], "unmatched": [], "hotels": [], "needs_replan": False}
        res = svc.wendao_quote_current(trip_id)
        if res.get("ok") and res.get("price"):
            out.update(ok=True, price=res["price"], nights=res.get("nights"),
                       source="携程问道（最低价·当前推荐酒店）")
            out["needs_replan"] = True
            return out
        out["error"] = res.get("error") or "没有从携程问道拿到这家酒店的价格"
        found = svc.wendao_hotels(trip_id, body.area, body.budget)
        if found.get("ok"):
            imported, unmatched = svc.wendao_import_hotels(trip_id, found.get("hotels") or [])
            out.update(imported=imported, unmatched=unmatched, hotels=(found.get("hotels") or [])[:8],
                       checkin=found.get("checkin"), checkout=found.get("checkout"))
            if imported:
                out.update(ok=True, needs_replan=True, source="携程问道（最低价·候选酒店）",
                           note="当前推荐的那家没查到价格，但查到了这些候选酒店的报价，可以在下面换一家。")
        else:
            out["error"] = found.get("error") or out["error"]
        return out
    return {**_run(go), "state": _state(trip_id)}


class ChooseHotelIn(BaseModel):
    poi_id: str
    today: Optional[str] = None


@app.post("/api/trips/{trip_id}/hotels/choose")
def choose_hotel(trip_id: str, body: ChooseHotelIn) -> dict[str, Any]:
    """指定住哪家酒店后重排，产出新草案（确认后才生效）。"""
    trip = _trip_or_404(trip_id)
    city = (trip.get("city") or "").rstrip("市")
    if not city:
        raise HTTPException(409, "还没有确定城市")
    res = _run(lambda: svc.plan_city(trip_id, city, body.today, preferred_hotel_id=body.poi_id))
    return {"outcome": res.get("outcome"), "state": _state(trip_id)}


class WendaoIn(BaseModel):
    area: str = ""
    budget: Optional[float] = None


@app.post("/api/trips/{trip_id}/hotels/wendao")
def wendao(trip_id: str, body: WendaoIn) -> dict[str, Any]:
    res = _run(lambda: svc.wendao_hotels(trip_id, body.area, body.budget))
    return res


class WendaoImportIn(BaseModel):
    hotels: list[dict[str, Any]]


@app.post("/api/trips/{trip_id}/hotels/import")
def wendao_import(trip_id: str, body: WendaoImportIn) -> dict[str, Any]:
    imported, unmatched = _run(lambda: svc.wendao_import_hotels(trip_id, body.hotels))
    return {"imported": imported, "unmatched": unmatched, "state": _state(trip_id)}


class QuoteTextIn(BaseModel):
    text: str


@app.post("/api/trips/{trip_id}/hotels/quote-text")
def quote_text(trip_id: str, body: QuoteTextIn) -> dict[str, Any]:
    done, bad = _run(lambda: svc.parse_quote_text(trip_id, body.text))
    return {"done": done, "bad": bad, "state": _state(trip_id)}


# --------------------------------------------------------------------------- 衣物
class PackedIn(BaseModel):
    items: list[str]


@app.post("/api/trips/{trip_id}/packed")
def set_packed(trip_id: str, body: PackedIn) -> dict[str, Any]:
    _run(lambda: svc.set_packed(trip_id, body.items))
    return {"saved": True}
