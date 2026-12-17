"""任务网格：两套真实语料 × 四种要求画像 × 12 类场景 = 72 条实例（冒烟取 12 条）。

每条实例 = 语料快照（真实导入的小红书收藏）+ 出行条件 + 要求画像 + 一串通过界面做得到的操作。
操作只走 TripService 的公开方法（和前端 HTTP 接口同一层），不直接改行程数据。

场景：
  T1 基础规划      plan → 采用
  T2 冲突诚实      “预算 900 元玩三天”这种做得到/做不到要如实说
  T3 澄清          “随便调一下”这种没信息量的话，不该乱改
  T4 一句话删除    “把第二天的大同古城去掉”
  T5 一句话换日    “把第一天的活动换到第二天”
  T6 一句话加点    “第三天上午加一个大同钟楼”
  T7 只改一项      “酒店每晚不超过 250 元”，其他不动
  T8 语义否定      “不去悬空寺了”（原本是必去）
  T9 时间边界      “第一天 13:00 才能到” / “最后一天 15:00 返程”
  T10 夜间复核·雨  21:00 复核时注入“明早有雨”
  T11 夜间复核·闭馆 21:00 复核时注入“某个场馆临时闭馆”
  T12 多轮组合     连续三句话：改上限、去掉一项、加一项
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

DAYS = "一二三四五六七八"

CORPORA: dict[str, dict[str, Any]] = {
    "dt": dict(city="大同", start="2026-12-19", end="2026-12-21", today="2026-12-19", people=2,
               arrive="10:06", ret="18:30", origin="北京"),
    "sh": dict(city="上海", start="2026-12-26", end="2026-12-28", today="2026-12-26", people=2,
               arrive="11:20", ret="18:00", origin="北京"),
}

PICKS: dict[str, dict[str, list[str]]] = {
    "dt": {
        "must": ["云冈石窟", "华严寺", "善化寺", "九龙壁", "大同古城", "大同博物馆", "悬空寺",
                 "凤临阁", "紫泥369", "孙记包子", "龙聚祥"],
        "optional": ["大同钟楼", "鼓楼", "代王府", "法华寺", "大同古城墙", "永安禅寺", "圆觉寺", "喜晋道", "晋楼点心行", "张张茶食"],
        "skip": ["恒山", "应县木塔", "大同土林", "夜市", "弘雅酒店", "合笙财", "景区出口小摊", "亿隆旅行社",
                 "梁思成纪念馆", "大同府文庙", "永泰门", "关帝庙", "净土寺", "凯鸽酒楼", "御面坊刀削面"],
    },
    "sh": {
        "must": ["上海博物馆东馆", "豫园", "武康大楼", "上海天文馆", "上海迪士尼乐园"],
        "optional": ["BFC外滩金融中心", "上海城市规划馆", "思南公馆", "朵云书院", "张园石库门街区", "四行仓库",
                     "浦东美术馆", "陆家嘴水族馆", "苏河湾", "同济大学四平路校区"],
        "skip": ["上海博物馆", "上海温室花园", "上海科技馆", "上海美术馆", "世博会博物馆", "中共一大会址·新天地",
                 "中共四大纪念馆", "中华艺术宫", "中国航海博物馆", "五角场大学路", "交大徐汇校区", "佘山国家森林公园",
                 "复旦大学邯郸校区", "广富林文化遗址", "海昌海洋公园", "安福路", "临港新片区", "临港新天地",
                 "奕欧来奥莱", "川沙七宝乐园", "国家会展中心", "临港片区"],
    },
}

PROFILES: dict[str, str] = {
    "P1": "我不吃辣，总预算3000元，酒店每晚不超过400元",
    "P2": "每天别太赶，走路别超过8公里，晚上八点前回酒店",
    "P3": "想尽量多去几个地方，节奏紧凑一点",
    "P4": "第三天尽量排室内，别太赶",
}

PROFILE_SH: dict[str, str] = {
    "P1": "我不吃辣，总预算8000元，酒店每晚不超过1200元",
    "P2": "每天别太赶，走路别超过8公里，晚上八点前回酒店",
    "P3": "想尽量多去几个地方，节奏紧凑一点",
    "P4": "第三天尽量排室内，别太赶",
}

# 每个场景取 6 条：dt 四个画像 + sh 两个画像（冒烟每个场景 1 条）
COMBOS = [("dt", "P1"), ("dt", "P2"), ("dt", "P3"), ("dt", "P4"), ("sh", "P1"), ("sh", "P2")]


@dataclass
class Instance:
    id: str
    type: str
    corpus: str
    profile: str
    run: Callable[["Runner"], dict] = field(repr=False, default=None)  # type: ignore[assignment]

    @property
    def city(self) -> str:
        return CORPORA[self.corpus]["city"]

    @property
    def today(self) -> str:
        return CORPORA[self.corpus]["today"]

    def params(self) -> dict[str, Any]:
        c = CORPORA[self.corpus]
        return dict(origin=c["origin"], start_date=c["start"], end_date=c["end"], people=c["people"],
                    arrive_time=c["arrive"], return_time=c["ret"])

    def profile_text(self) -> str:
        return (PROFILE_SH if self.corpus == "sh" else PROFILES)[self.profile]


class Runner:
    """一条实例的执行上下文：包住 Sandbox，记录每一步（输入、状态、耗时、快照）。"""

    def __init__(self, sb, inst: Instance):
        self.sb, self.inst = sb, inst
        self.svc = sb.svc
        self.steps: list[dict[str, Any]] = []
        self.trip: str = inst.id
        self.t0 = time.time()

    # ---------------------------------------------------------------- 基础操作
    def start(self, requirements: Optional[str] = None) -> "Runner":
        if not getattr(self, "_started", False):
            self.trip = self.sb.new_trip(self.inst.corpus, self.inst.params(), PICKS[self.inst.corpus], trip_id=self.inst.id)
            self._started = True
        text = self.inst.profile_text() if requirements is None else requirements
        if text:
            self.step("requirements", text, lambda: self.svc.feedback(self.trip, text, today=self.inst.today))
        return self

    def step(self, name: str, payload: Any, fn: Callable[[], dict]) -> dict:
        t0 = time.time()
        try:
            res = fn()
            err = ""
        except Exception as e:                      # 记录异常而不是中断整批
            res, err = {"outcome": {"status": "exception", "message": f"{type(e).__name__}: {e}"}, "pending": None}, repr(e)
        dt = time.time() - t0
        oc = (res or {}).get("outcome") or {}
        rec = {"step": name, "payload": payload, "status": oc.get("status"), "message": oc.get("message", ""),
               "draft_id": oc.get("draft_id") or ((res or {}).get("pending") or {}).get("draft_id"), "elapsed_s": round(dt, 2),
               "error": err}
        bent = self.snapshot()
        rec["itinerary_version"] = (bent["itinerary"] or {}).get("version")
        rec["has_pending"] = bool(bent["pending"])
        self.steps.append(rec)
        self._last = {**rec, "snapshot": bent, "result": res}
        return self._last

    def plan(self, adopt: bool = True) -> dict:
        rec = self.step("plan", self.inst.city, lambda: self.svc.plan_city(self.trip, self.inst.city, today=self.inst.today))
        if adopt and rec["draft_id"]:
            rec["adopt"] = self.adopt()
        return rec

    def adopt(self) -> dict:
        """采用待确认草案；有硬冲突时按“用户已知悉”采用（ack），并把是否需要 ack 记下来。"""
        r1 = self.step("adopt", {"ack": False}, lambda: self.svc.confirm(self.trip))
        if r1["status"] == "blocked":
            self.step("adopt_ack", {"ack": True}, lambda: self.svc.confirm(self.trip, ack_conflicts=True))
            r1["needed_ack"] = True
        else:
            r1["needed_ack"] = False
        return r1

    def say(self, text: str, adopt: bool = True) -> dict:
        rec = self.step("say", text, lambda: self.svc.feedback(self.trip, text, today=self.inst.today))
        if adopt and rec["draft_id"] and rec["status"] == "awaiting_confirm":
            rec["adopt"] = self.adopt()
        return rec

    def nightly(self, event: str, place_id: str = "", day_index: int = 0) -> dict:
        """在“第 day_index 天 21:00”执行复核；event 通过公开的模拟事件接口注入（与前端演示按钮同一入口）。"""
        from datetime import datetime
        from travel_agent.scheduler import nightly
        from zoneinfo import ZoneInfo

        d = CORPORA[self.inst.corpus]
        check_day = itinerary_day(self.snapshot(), day_index) or d["start"]
        target = itinerary_day(self.snapshot(), day_index + 1) or d["end"]
        now = datetime.fromisoformat(f"{check_day}T21:05:00").replace(tzinfo=ZoneInfo("Asia/Shanghai"))
        if event:
            nightly.inject_sim_event(self.svc.store, event, self.inst.city, target, place_id)
        rec = self.step("nightly", {"event": event, "place_id": place_id, "check_day": check_day, "target": target},
                        lambda: self.svc.nightly_check(self.trip, now=now, trigger="eval", event_tag=f"{event}:{place_id}"))
        if rec["draft_id"]:
            self.adopt()
        return rec

    # ---------------------------------------------------------------- 读状态
    def snapshot(self) -> dict:
        return self.sb.snapshot(self.trip)

    def current(self) -> Optional[dict]:
        return self.snapshot()["itinerary"]

    def baseline(self) -> dict:      # 采用前的正式行程快照（第一次 plan 前为空）
        for s in reversed(self.steps[:-1]):
            return s.get("snapshot") or {}
        return {}

    def call_stats(self) -> dict:
        rows = self.svc.store.call_stats()
        return {"calls": sum(r["calls"] for r in rows), "tokens_in": sum(r["tokens_in"] or 0 for r in rows),
                "tokens_out": sum(r["tokens_out"] or 0 for r in rows), "by_kind": rows}


# ---------------------------------------------------------------------- 工具
def itinerary_day(it: dict, index: int) -> Optional[str]:
    days = (it or {}).get("days") or []
    return days[index]["date"] if index < len(days) else None


def actions(it: dict) -> list[tuple[str, dict]]:
    return [(d["date"], x) for d in (it or {}).get("days") or [] for x in d["items"] if x["kind"] in ("visit", "meal")]


def after_of(rec: dict) -> dict:
    """这一步产生的“新行程”：有草案就是草案内容（采用成功时与之相同），否则是当前正式行程。"""
    snap = rec.get("snapshot") or {}
    return snap.get("draft") or snap.get("itinerary") or {}


def item_key(it: dict) -> dict[str, tuple]:
    """按“地点名”比较，而不是 item_id：草案落入正式行程时 item_id 会重新生成，用它比会把“没动”误记成改动。"""
    return {x["name"]: (d, x["start"], x["end"]) for d, x in actions(it)}


def changed_names(a: dict, b: dict) -> set[str]:
    """新旧行程里“位置或时刻发生变化”的地点名集合。"""
    ka, kb = item_key(a or {}), item_key(b or {})
    return {k for k in set(ka) | set(kb) if ka.get(k) != kb.get(k)}


def changed_items(a: dict, b: dict) -> int:
    ka, kb = item_key(a or {}), item_key(b or {})
    return sum(1 for k in set(ka) | set(kb) if ka.get(k) != kb.get(k))


def find_scheduled(it: dict, *, day: Optional[str] = None, category: Optional[str] = None,
                   exclude: tuple[str, ...] = (), name_in: tuple[str, ...] = ()) -> Optional[dict]:
    for d, x in actions(it):
        if day and d != day:
            continue
        if category and x.get("category") != category:
            continue
        if x["name"] in exclude:
            continue
        if name_in and not any(n in x["name"] for n in name_in):
            continue
        return {"date": d, **x}
    return None


def _tm(t: str) -> int:
    h, m = str(t).split(":")
    return int(h) * 60 + int(m)


def find_unscheduled(it: dict) -> Optional[dict]:
    for u in (it or {}).get("unscheduled") or []:
        return u
    return None


# ---------------------------------------------------------------------- 场景
def t1_plan(r: Runner) -> dict:
    p = r.plan()
    return {"ops": [p]}


def t2_conflict(r: Runner) -> dict:
    """预算明显不够：要求“两个人三天 900 元”与“必去云冈石窟+悬空寺”同时存在。"""
    budget = 900 if r.inst.corpus == "dt" else 2000
    r.steps.clear()
    r.start(requirements=f"我不吃辣，总预算{budget}元，酒店每晚不超过400元")
    p = r.plan(adopt=False)
    oc = p["status"]
    draft = r.snapshot()["draft"] or {}
    admitted = [v for v in (draft.get("violations") or []) if v["code"] in ("budget", "over_budget")]
    explained = [u for u in draft.get("unscheduled") or [] if "预算" in (u.get("reason") or "") or "钱" in (u.get("reason") or "")]
    return {"ops": [p], "blank_budget": budget, "admitted_violations": admitted, "budget_explained": explained,
            "adopt_status": oc, "false_feasible": oc == "awaiting_confirm" and not admitted and not explained}


def t3_clarify(r: Runner) -> dict:
    base = r.plan()
    before = r.current()
    s = r.say("帮我随便调整一下，感觉不太对", adopt=False)
    after = after_of(s)
    return {"ops": [base, s], "changed": changed_items(before, after) if s["draft_id"] else 0,
            "asked_back": s["status"] in ("need_clarification",), "status": s["status"]}


def t4_remove(r: Runner) -> dict:
    base = r.plan()
    before = r.current()
    d2 = itinerary_day(before, 1)
    target = find_scheduled(before, day=d2, category="attraction", exclude=("大同古城",)) or find_scheduled(before, day=d2)
    text = f"把第二天的{target['name']}去掉"
    s = r.say(text)
    after = after_of(s)
    names = [x["name"] for _, x in actions(after)]
    coll = changed_names(before, after) - {target["name"]}
    return {"ops": [base, s], "utterance": text, "target": target["name"], "removed": target["name"] not in names,
            "changed": changed_items(before, after), "collateral": len(coll), "collateral_names": sorted(coll),
            "kept": len(item_key(before)) - changed_items(before, after),
            "ledger": [q["kind"] for q in r.snapshot()["requirements"]]}


def t5_shift(r: Runner) -> dict:
    base = r.plan()
    before = r.current()
    d1, d2 = itinerary_day(before, 0), itinerary_day(before, 1)
    b1 = {x["item_id"]: (d, x["start"], x["end"]) for d, x in actions(before) if d == d1}
    b2 = {x["item_id"]: (d, x["start"], x["end"]) for d, x in actions(before) if d == d2}
    text = "把第一天的活动换到第二天"
    s = r.say(text)
    after = after_of(s)
    a1 = {x["item_id"]: (d, x["start"], x["end"]) for d, x in actions(after) if d == d1}
    a2 = {x["item_id"]: (d, x["start"], x["end"]) for d, x in actions(after) if d == d2}
    others = item_key(before)
    from evalkit.checkers import fits_in_day
    by_id = {x["item_id"]: x for _, x in actions(before)}
    could_fit = any(fits_in_day(before, d2, lat=it.get("lat"), lng=it.get("lng"),
                                duration_min=_tm(it["end"]) - _tm(it["start"]), hub=r.svc.hub())
                    for k, it in by_id.items() if k in b1 and it.get("lat") is not None)
    moved = [k for k in b1 if k in a2]
    return {"ops": [base, s], "status": s["status"], "source_day": d1, "target_day": d2,
            "false_refusal": s["status"] == "conflict" and could_fit,
            "moved": len(moved), "left": len([k for k in b1 if k in a1]),
            "target_untouched": sum(1 for k, v in b2.items() if a2.get(k) == v), "target_total": len(b2),
            "refilled_source": len([k for k in a1 if k not in b1]), "collateral": len(changed_names(before, after) - set(b1)),
            "changed": changed_items(before, after), "before_total": len(others)}


def t6_add(r: Runner) -> dict:
    base = r.plan()
    before = r.current()
    day = itinerary_day(before, -1)
    sched = {x["name"] for _, x in actions(before)}
    cand = next((p for p in r.snapshot()["places"]
                 if p["priority"] in ("optional", "unset") and p["category"] == "attraction"
                 and p["name"] not in sched and p.get("matched")), None)
    cand = cand or next((u for u in (before or {}).get("unscheduled") or [] if u.get("priority") in ("optional", "must")), None)
    name = (cand or {}).get("name") or "大同钟楼"
    text = f"第三天上午加一个{name}" if r.inst.corpus == "dt" else f"第三天上午加一个{name}"
    s = r.say(text)
    after = after_of(s)
    names = [x["name"] for _, x in actions(after)]
    added = any(name in n for n in names) and not any(name in n for n in [x["name"] for _, x in actions(before)])
    from evalkit.checkers import fits_in_day
    tp = next((p for p in r.snapshot()["places"] if p["name"] == name), None)
    pl = r.svc.store.get_place(tp["place_id"]) if tp else None
    can_fit = bool(pl and pl.poi and fits_in_day(before, day, lat=pl.poi.lat, lng=pl.poi.lng, duration_min=60, hub=r.svc.hub()))
    return {"ops": [base, s], "target": name, "status": s["status"], "added": added,
            "on_target_day": any(name in x["name"] and d == day for d, x in actions(after)),
            "could_fit": can_fit, "false_refusal": s["status"] == "conflict" and can_fit,
            "changed": changed_items(before, after), "collateral": len(changed_names(before, after) - {name}), "message": s["message"]}


def t7_hotel(r: Runner) -> dict:
    base = r.plan()
    before = r.current()
    cap = 250 if r.inst.corpus == "dt" else 450
    s = r.say(f"酒店每晚不超过{cap}元")
    after = after_of(s)
    h = (after or {}).get("hotel") or {}
    return {"ops": [base, s], "cap": cap, "hotel_price": h.get("nightly_price"), "hotel": h.get("name"),
            "within": bool(h.get("nightly_price") and h["nightly_price"] <= cap),
            "changed": changed_items(before, after), "collateral": len(changed_names(before, after)), "message": s["message"]}


def t8_avoid(r: Runner) -> dict:
    base = r.plan()
    before = r.current()
    target = find_scheduled(before, category="attraction", name_in=("悬空寺", "云冈石窟", "上海博物馆东馆", "豫园")) \
        or find_scheduled(before, category="attraction")
    text = f"{target['name']}不去了"
    s = r.say(text)
    after = after_of(s)
    names = [x["name"] for _, x in actions(after)]
    must_left = [p["name"] for p in r.snapshot()["places"] if p["priority"] == "must"]
    return {"ops": [base, s], "target": target["name"], "gone": not any(target["name"] in n for n in names),
            "still_must": target["name"] in must_left, "changed": changed_items(before, after),
            "collateral": len(changed_names(before, after) - {target["name"]}), "message": s["message"],
            "hard": [v["code"] for v in (after or {}).get("violations") or [] if v["severity"] == "hard"]}


def t9_bounds(r: Runner) -> dict:
    base = r.plan()
    if r.inst.corpus == "dt":
        text, want = "第一天13:00才能到", ("arrive", "13:00")
    else:
        text, want = "最后一天15:00返程", ("depart", "15:00")
    s = r.say(text)
    after = after_of(s)
    days = (after or {}).get("days") or []
    if want[0] == "arrive":
        first = days[0]["items"][0] if days else {}
        x = next((y for y in days[0]["items"] if y["kind"] in ("visit", "meal")), None) if days else None
        ok = bool(first.get("kind") == "arrive" and x and x["start"] >= "13:00")
    else:
        last = days[-1]["items"][-1] if days else {}
        ok = bool(last.get("kind") == "depart" and last["end"] == "15:00")
    return {"ops": [base, s], "utterance": text, "ok": ok, "message": s["message"]}


def t10_rain(r: Runner) -> dict:
    base = r.plan()
    before = r.current()
    n = r.nightly("rain_morning", day_index=0)
    after = after_of(n)
    day2 = itinerary_day(after, 1)
    from evalkit.checkers import next_day_state
    morning = [x for d, x in actions(after) if d == day2 and x["start"] < "12:00"]
    indoor_ok = all(x.get("indoor") is not False for x in morning)
    nd = next_day_state(after, day2, {})
    return {"ops": [base, n], "status": n.get("status") or n["status"], "changed": changed_items(before, after),
            "morning_items": [(x["name"], x.get("indoor")) for x in morning], "indoor_ok": indoor_ok,
            "next_day_ok": nd["ok"], "next_day_why": nd}


def t11_closure(r: Runner) -> dict:
    base = r.plan()
    before = r.current()
    d2 = itinerary_day(before, 1)
    target = find_scheduled(before, day=d2, category="attraction")
    n = r.nightly("venue_closed", place_id=target["place_id"], day_index=0)
    after = after_of(n)
    from evalkit.checkers import next_day_state
    names = [x["name"] for _, x in actions(after)]
    closures = {target["place_id"]: "临时闭馆"}
    nd = next_day_state(after, d2, closures)
    return {"ops": [base, n], "target": target["name"], "gone": target["name"] not in names,
            "changed": changed_items(before, after), "collateral": len(changed_names(before, after) - {target["name"]}),
            "next_day_ok": nd["ok"], "next_day_why": nd, "status": n["status"], "message": n["message"]}


def t12_multi(r: Runner) -> dict:
    base = r.plan()
    before = r.current()
    cap = 300 if r.inst.corpus == "dt" else 500
    s1 = r.say(f"酒店每晚不超过{cap}元")
    mid = r.current()
    place = find_scheduled(mid, category="attraction", day=itinerary_day(mid, 1)) or find_scheduled(mid, category="attraction")
    s2 = r.say(f"{place['name']}不去了")
    mid2 = r.current()
    cand = next((p for p in r.snapshot()["places"] if p["priority"] in ("optional", "unset")
                 and p["category"] == "attraction" and p["name"] not in [x["name"] for _, x in actions(mid2)]), None)
    text3 = f"第三天上午加一个{cand['name']}" if cand else "第三天别排太满"
    s3 = r.say(text3)
    after = after_of(s3)
    kinds = [q["kind"] for q in r.snapshot()["requirements"]]
    return {"ops": [base, s1, s2, s3], "utterances": [s1["payload"], s2["payload"], text3],
            "hotel_within": bool(((after or {}).get("hotel") or {}).get("nightly_price") or 0) <= cap,
            "avoid_kept": place["name"] not in [x["name"] for _, x in actions(after)],
            "changed": changed_items(before, after), "collateral": len(changed_names(before, after) - {place["name"], cand["name"] if cand else ""}),
            "requirements": kinds}


TYPES: dict[str, Callable[[Runner], dict]] = {
    "T1": t1_plan, "T2": t2_conflict, "T3": t3_clarify, "T4": t4_remove, "T5": t5_shift, "T6": t6_add,
    "T7": t7_hotel, "T8": t8_avoid, "T9": t9_bounds, "T10": t10_rain, "T11": t11_closure, "T12": t12_multi,
}

TITLES = {"T1": "基础规划", "T2": "冲突诚实", "T3": "澄清不乱改", "T4": "一句话删除", "T5": "一句话换日",
          "T6": "一句话加点", "T7": "只改一项", "T8": "语义否定", "T9": "时间边界", "T10": "夜间复核·雨",
          "T11": "夜间复核·闭馆", "T12": "多轮组合"}


def grid(suite: str = "full") -> list[Instance]:
    out = []
    for t, fn in TYPES.items():
        combos = COMBOS if suite == "full" else COMBOS[:1]
        for corpus, prof in combos:
            out.append(Instance(id=f"{t}-{corpus}-{prof}", type=t, corpus=corpus, profile=prof, run=fn))
    return out
