"""排程与校验共用的数据结构和上下文构建（不含排程或校验逻辑本身）。"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any, Optional

from pydantic import BaseModel

from travel_agent.memory.requirements import Ledger, collect, collect_any, effective
from travel_agent.models import CandidatePlace, Fact, HotelChoice, PlanItem, POI, Requirement
from travel_agent.config import get_settings
from travel_agent.providers.hub import DataHub
from travel_agent.storage.db import Store

# 12:00-13:00 视为午间，不算“下午”（避免上午的安排稍微超过 12 点就被判为占用下午）
PARTS = {"morning": (6 * 60, 12 * 60), "afternoon": (13 * 60, 18 * 60), "evening": (18 * 60, 24 * 60),
         "night": (21 * 60, 24 * 60), "all_day": (0, 24 * 60)}
PART_CN = {"morning": "上午", "afternoon": "下午", "evening": "晚上", "night": "夜间", "all_day": "全天"}
MEAL_WINDOWS = {"lunch": (11 * 60, 14 * 60), "dinner": (17 * 60, 19 * 60 + 30)}   # 允许的开始时间范围
MEAL_CN = {"lunch": "午餐", "dinner": "晚餐"}
DEFAULT_DAY_START, DEFAULT_DAY_END = 9 * 60, 21 * 60 + 30
RELAXED_DAY_END, RELAXED_MAX_VISITS, RELAXED_WALK_M = 20 * 60, 3, 600
STATION_EXIT_MIN, STATION_BUFFER_MIN = 20, 30
DEFAULT_DURATION = {"attraction": 90, "restaurant": 60, "other": 60, "hotel": 0, "transport": 0}
PLACEHOLDER_MEAL_COST, UNKNOWN_MEAL_COST = 40.0, 50.0


CN_DIGIT = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def _cn_num(s: str) -> Optional[int]:
    """把“九”“十”“十一”“二十三”这类中文数字转成整数；不合规返回 None。"""
    if not s:
        return None
    if s == "十":
        return 10
    if "十" in s:
        a, _, b = s.partition("十")
        tens = 1 if not a else CN_DIGIT.get(a)
        ones = 0 if not b else CN_DIGIT.get(b)
        if tens is None or ones is None or (a and len(a) > 1) or (b and len(b) > 1):
            return None
        return tens * 10 + ones
    if len(s) == 1:
        return CN_DIGIT.get(s)
    return None


def parse_hm(s) -> Optional[int]:
    """把用户手填的时间转成分钟。接受 9:30 / 09:30 / 930 / 10 / 9点30 / 九点半 / 十二点 / 下午6:30 等写法。
    看不懂就返回 None（宁可提示用户，也不要猜出一个错误的时间）。"""
    import re as _re
    if s is None or (isinstance(s, str) and not s.strip()):
        return None
    t = str(s).strip().replace("：", ":")
    pm = any(w in t for w in ("下午", "晚上", "傍晚", "夜"))
    am = any(w in t for w in ("上午", "早上", "早晨", "凌晨"))
    h = m = None
    cn = _re.search(r"([零一二两三四五六七八九十]+)\s*[点时]", t)
    if cn:
        h = _cn_num(cn.group(1))
        if h is None:
            return None
        rest = t[cn.end():]
        mm = _re.match(r"\s*(\d{1,2})", rest)
        if mm:
            m = int(mm.group(1))
        elif rest.strip().startswith("半"):
            m = 30
        else:
            m = 0
    else:
        t = t.replace("点", ":").replace("时", ":").replace("半", ":30").replace("分", "")
        t = _re.sub(r"[^\d:]", "", t)
        if not t:
            return None
        try:
            if ":" in t:
                hh, mm = (t.split(":") + ["0"])[:2]
                h, m = int(hh or 0), int(mm or 0)
            elif len(t) <= 2:
                h, m = int(t), 0
            elif len(t) == 3:
                h, m = int(t[:-2]), int(t[-2:])
            elif len(t) == 4:
                h, m = int(t[:2]), int(t[2:])
            else:
                return None
        except ValueError:
            return None
    if h is None or m is None:
        return None
    if pm and h < 12:
        h += 12
    if am and h == 12:
        h = 0
    if h == 24 and m == 0:          # 24:00 = 当天结束（商家常这么写营业时间）
        return 24 * 60
    if 0 <= h < 24 and 0 <= m < 60:
        return h * 60 + m
    return None


def norm_time(s) -> Optional[str]:
    v = parse_hm(s)
    return fmt(v) if v is not None else None


def hm(s: str) -> int:
    v = parse_hm(s)
    if v is None:
        raise ValueError(f"时间“{s}”看不懂，请写成 HH:MM（如 10:06）")
    return v


def fmt(m: int) -> str:
    m = max(0, min(int(m), 24 * 60 - 1))
    return f"{m // 60:02d}:{m % 60:02d}"


def overlaps(a0: int, a1: int, b0: int, b1: int) -> bool:
    return min(a1, b1) - max(a0, b0) > 0


@dataclass
class TravelLimits:
    """路程与质量上限。默认值可被用户要求（travel_limit）覆盖。"""
    max_leg_min: int
    max_leg_km: float
    max_daily_travel_min: int
    max_share: float
    far_km: float

    @classmethod
    def from_config(cls) -> "TravelLimits":
        s = get_settings()
        return cls(s.travel_max_leg_min, s.travel_max_leg_km, s.travel_max_daily_min, s.travel_max_share, s.far_km)

    def overridden(self, req: Optional[Requirement]) -> "TravelLimits":
        if req is None:
            return self
        p = req.params or {}
        return TravelLimits(
            max_leg_min=int(p.get("max_leg_min", self.max_leg_min)),
            max_leg_km=float(p.get("max_leg_km", self.max_leg_km)),
            max_daily_travel_min=int(p.get("max_daily_travel_min", self.max_daily_travel_min)),
            max_share=float(p.get("max_share", self.max_share)), far_km=self.far_km)

    def describe(self) -> str:
        return f"单段不超过 {self.max_leg_min} 分钟/约 {self.max_leg_km:.0f} 公里，每天路上不超过 {self.max_daily_travel_min} 分钟"


class Stop(BaseModel):
    """排程用的地点。未知字段保持 None，由排程器使用默认并标注、由校验器报告“未知”。"""
    place_id: str
    name: str
    category: str = "attraction"
    lat: Optional[float] = None
    lng: Optional[float] = None
    indoor: Optional[bool] = None
    duration_min: int = 60
    duration_known: bool = False
    ticket: Optional[float] = None
    open: Optional[str] = None
    close: Optional[str] = None
    closed_weekdays: list[int] = []
    booking: Optional[dict[str, Any]] = None
    avg_meal_cost: Optional[float] = None
    spicy: Optional[bool] = None
    priority: str = "optional"
    info_status: str = "unverified"
    info_source: str = ""
    pref_part: Optional[str] = None
    meal_slot: Optional[str] = None
    placeholder: bool = False
    duration_source: str = ""
    far: bool = False          # 距市区锚点超过 limits.far_km：按“远郊”处理，尽量与会市区点分开
    area: str = ""             # 粗略地理分组（约 6 公里一格），同组的点尽量连排
    # 局部重排时被固定的既有安排
    fixed_start: Optional[int] = None
    order_hint: Optional[int] = None      # 柔性固定时保留原有先后顺序（时刻允许顺延）
    flexible: bool = False                # True=保序但不钉死时刻（“只重排这一天”时用）
    source_item: Optional[PlanItem] = None
    notes: list[str] = []


@dataclass
class PlanContext:
    trip_id: str
    city: str
    dates: list[str]
    people: int
    reqs: list[Requirement]
    stops: list[Stop]
    hotels: list[HotelChoice]
    hub: DataHub
    station: Optional[POI] = None
    arrive_time: Optional[str] = None
    return_time: Optional[str] = None
    weather: dict[str, Fact] = field(default_factory=dict)
    # 不能排室外活动的时段：{日期: {时段: 原因}}（来自用户“只排室内”的要求，或降雨等事实）
    blocks: dict[str, dict[str, str]] = field(default_factory=dict)
    intercity: Optional[Fact] = None
    preferred_hotel_id: Optional[str] = None
    excluded: list[tuple[str, str, str]] = field(default_factory=list)  # (place_id, name, 原因)：进入排程前就被排除的
    today: Optional[str] = None
    budget: Optional[float] = None
    limits: TravelLimits = field(default_factory=TravelLimits.from_config)
    anchor: Optional[tuple[float, float]] = None      # 判断“远郊”的参照点（车站或市区中心）
    # 还没进日程、但补上就能填满空档的地点数量：{"unset": 未标注意愿, "ambiguous": 待选分店, "unmatched": 地图未找到}
    pending: dict[str, int] = field(default_factory=dict)
    # 重排时尽量把地点留在原来的日期与先后顺序，减少无关改动：{place_id: (日期, 原开始分钟)}
    prefer: dict[str, tuple[str, int]] = field(default_factory=dict)
    # 单日要求落在哪一天：{地点名: 日期}
    must_on: dict[str, str] = field(default_factory=dict)
    # “某天不去”的地点：{地点名: {日期}}（其余日期仍然可以排）
    avoid_on: dict[str, set[str]] = field(default_factory=dict)
    # 用户明确要求“这天更充实”的日期：允许那天路上多跑一些，别因为日均车程上限把新地点拒掉
    full_days: set[str] = field(default_factory=set)
    # 用户要求“这天再加几项”：{日期: 最多新增几项}；只限制这一轮新加的地点，不动原有安排
    fill_quota: dict[str, int] = field(default_factory=dict)
    # 用户要求“某地点（只）排在某天”：按名称与地点 ID 各存一份，重排时从原行程带过来
    place_only: dict[str, str] = field(default_factory=dict)
    place_only_ids: dict[str, str] = field(default_factory=dict)
    # 重排某一天时，原有安排“留在这一天但时刻可以重排”：{place_id: 日期}
    stay_on: dict[str, str] = field(default_factory=dict)
    # 用户显式设了每日车程上限：不能因为“想更充实”就悄悄放宽
    travel_limit_user: bool = False
    # 整天平移（“把第一天的活动换到第二天”）腾空的那一天：不再自动往里塞收藏地点。
    # 否则排程器会把别的餐厅补进第一天，校验器又判“平移没完成”，自己跟自己打架。
    vacated_dates: set[str] = field(default_factory=set)

    def weekday(self, d: str) -> int:
        return date.fromisoformat(d).weekday()


def _pref_part(place: CandidatePlace) -> Optional[str]:
    text = " ".join(place.time_hints)
    if any(w in text for w in ("晚上", "夜", "傍晚", "日落")):
        return "evening"
    if any(w in text for w in ("上午", "早上", "清晨")):
        return "morning"
    return None


_DUR_RE = __import__("re").compile(r"(\d+(?:\.\d+)?)\s*(?:个)?\s*(?:小时|h|H)(?![\d])")


def duration_from_hints(hints: list[str]) -> Optional[int]:
    """把笔记里的时长线索（“建议留3小时”“半天”“20分钟”“2-3小时”）折算成分钟。只取原文说过的。"""
    import re as _re
    for h in hints or []:
        if "半天" in h:
            return 180
        if "一天" in h or "全天" in h:
            return 330
        m = _re.search(r"(\d+(?:\.\d+)?)\s*[-~至]\s*(\d+(?:\.\d+)?)\s*(?:个)?\s*小时", h)
        if m:
            return int(round((float(m.group(1)) + float(m.group(2))) / 2 * 60))
        m = _DUR_RE.search(h)
        if m:
            v = float(m.group(1))
            if 0.2 <= v <= 12:
                return int(round(v * 60))
        m = _re.search(r"(\d+)\s*分钟", h)
        if m and 5 <= int(m.group(1)) <= 480:
            return int(m.group(1))
    return None


def stop_from_place(place: CandidatePlace, hub: DataHub) -> Optional[Stop]:
    if place.poi is None:
        return None
    info = hub.place_info(place.poi)
    dur = info["duration_min"]
    s = Stop(place_id=place.place_id, name=place.poi.name if place.category in ("restaurant", "hotel") else place.name,
             category=place.category, lat=place.poi.lat, lng=place.poi.lng, indoor=info["indoor"],
             duration_min=dur or DEFAULT_DURATION.get(place.category, 60), duration_known=bool(dur), ticket=info["ticket"],
             open=info["open"], close=info["close"], closed_weekdays=info["closed_weekdays"] or [], booking=info["booking"],
             avg_meal_cost=info["avg_meal_cost"], spicy=info["spicy"], priority=place.priority if place.priority != "unset" else "optional",
             info_status=info["status"], info_source=info["source"], pref_part=_pref_part(place))
    if not dur:
        hinted = duration_from_hints(place.duration_hints + place.time_hints)
        if hinted:
            s.duration_min, s.duration_known, s.duration_source = hinted, True, "note_hint"
            s.notes.append(f"停留约 {hinted} 分钟，取自笔记里的说法（{place.duration_hints[0] if place.duration_hints else place.time_hints[0]}）")
        else:
            s.notes.append("停留时长未知，按默认值估计")
    if info["source"] and info["status"] == "unverified" and info["indoor"] is not None:
        s.notes.append(info["source"])
    # 地图没有票价/人均时，用笔记里的价格线索估算费用，并标明是历史线索
    key = "avg_meal_cost" if place.category == "restaurant" else "ticket"
    if getattr(s, key) is None:
        v = _price_from_hints(place.price_hints, place.category)
        if v is not None:
            setattr(s, key, v)
            s.info_status = "historical_hint"
            s.notes.append(f"费用约 {v:.0f} 元/人，取自笔记里的说法（{place.price_hints[0]}），不是当前价格")
    return s


def _price_from_hints(hints: list[str], category: str) -> Optional[float]:
    import re
    for h in hints:
        if category == "restaurant" and not any(k in h for k in ("人均", "/人", "一碗", "每人")):
            continue
        m = re.search(r"(\d+(?:\.\d+)?)", h)
        if m and 0 < float(m.group(1)) < 2000:
            return float(m.group(1))
    return None


def _hotel_hint_price(hints: list[str]) -> Optional[float]:
    import re as _re
    for h in hints or []:
        m = _re.search(r"(\d+(?:\.\d+)?)\s*元?\s*/?\s*晚", h)
        if m and 50 <= float(m.group(1)) <= 5000:
            return float(m.group(1))
    return None


def _name_key(s: str) -> str:
    return "".join(ch for ch in (s or "") if ch.isalnum())


def base_name(s: str) -> str:
    """“东方削面(迎泽街店)”与“东方削面”视为同一个心愿的名称部分。"""
    return (s or "").split("(")[0].split("（")[0].strip()


def same_place(a: str, b: str) -> bool:
    """名称是否指同一处：全等、去掉分店名后相同，或一方包含另一方（至少两个字）。"""
    a, b = (a or "").strip(), (b or "").strip()
    if not a or not b:
        return False
    if a == b or base_name(a) == base_name(b):
        return True
    short, long = (a, b) if len(a) <= len(b) else (b, a)
    return len(short) >= 2 and short in long


UNAVAILABLE_HINTS = ("装修", "暂停营业", "停业", "歇业", "闭店")


def poi_unavailable(poi) -> bool:
    """地图店名/地址里明确写着装修、停业这类状态：自动选分店时必须避开。"""
    text = f"{getattr(poi, 'name', '') or ''} {getattr(poi, 'address', '') or ''}"
    return any(w in text for w in UNAVAILABLE_HINTS)


def collect_hotels(store: Store, hub: DataHub, user_id: str, trip_id: str, city: str, dates: list[str]) -> list[HotelChoice]:
    """候选酒店：用户收藏的优先，其次地图周边搜索；价格只来自用户登记或笔记线索，都没有就保持未知。

    同一个酒店可能在“关键字搜索”（导入时）和“周边搜索”（规划时）里拿到不同的 POI 编号，
    因此合并时按名称去重，并把报价应用到合并后的那一条上。
    """
    hotels = hub.hotels(city, dates)
    quotes = hub.hotel_quotes()
    saved = [p for p in store.get_places(trip_id) if p.category == "hotel" and p.poi and p.priority != "skip"]
    # 报价是按“导入时匹配到的 POI 编号”存的，规划时的周边搜索可能给出另一套编号：
    # 因此再按酒店名建一份索引，名字对得上就把价格带过来
    quotes_by_name: dict[str, dict] = {}
    for p in saved:
        q = quotes.get(p.poi.poi_id)
        if q:
            quotes_by_name.setdefault(_name_key(p.name), q)
    seen_poi: set[str] = set()
    seen_name: set[str] = set()
    for p in saved:
        key = _name_key(p.poi.name)
        if p.poi.poi_id in seen_poi or key in seen_name:
            continue                      # 同一家酒店被重复导入过多次：只算一条
        seen_poi.add(p.poi.poi_id)
        seen_name.add(key)
        h = next((x for x in hotels if x.place_id == p.poi.poi_id or _name_key(x.name) == key), None)
        if h is None:
            info = hub.place_info(p.poi)
            h = HotelChoice(place_id=p.poi.poi_id, name=p.poi.name, lat=p.poi.lat, lng=p.poi.lng, rating=info.get("rating"),
                            laundry="unknown", laundry_note="洗烘条件未知", source=f"你收藏的酒店（{p.match_note or '地图匹配'}）")
            hotels.insert(0, h)
        hub._apply_quotes(h, dates, quotes)      # 报价按“这个候选”重新应用一次（编号可能不同）
        if key in quotes_by_name:
            hub._apply_quotes(h, dates, {h.place_id: quotes_by_name[key]})
        hint = _hotel_hint_price(p.price_hints)
        if hint and not h.price_by_date and h.price_status != "confirmed":
            h.nightly_price, h.price_status = hint, "historical_hint"
            h.quote_note = f"笔记线索：{p.price_hints[0]}（历史价格，需你确认）"
    # 按名称去重：优先保留有报价、有评分的那条
    merged: dict[str, HotelChoice] = {}
    for h in hotels:
        k = _name_key(h.name)
        if k not in merged:
            merged[k] = h
        elif (bool(h.price_by_date), h.rating or 0) > (bool(merged[k].price_by_date), merged[k].rating or 0):
            merged[k] = h
    for h in merged.values():
        if not h.price_by_date and _name_key(h.name) in quotes_by_name:
            hub._apply_quotes(h, dates, {h.place_id: quotes_by_name[_name_key(h.name)]})
        _laundry_default(h)
    return list(merged.values())


def _laundry_default(h: HotelChoice) -> None:
    """洗烘条件按酒店评分给出结论：4 分及以上按有自助洗衣机与烘干机，4 分以下按没有。

    地图接口不返回洗烘设施，这里直接给出可用结论，界面上不再解释推导过程。
    """
    if h.laundry not in ("unknown", "none"):
        return
    if h.rating is None:
        return
    if h.rating >= 4:
        h.laundry, h.laundry_note = "self_service_verified", "有自助洗衣机与烘干机"
    else:
        h.laundry, h.laundry_note = "none", "没有洗衣设施，建议自带换洗"


def build_context(store: Store, hub: DataHub, user_id: str, trip_id: str, city: str,
                  extra_blocks: Optional[dict[str, dict[str, str]]] = None, today: Optional[str] = None,
                  preferred_hotel_id: Optional[str] = None, dates: Optional[list[str]] = None,
                  reqs: Optional[list[Requirement]] = None) -> PlanContext:
    """每次规划都从存储里读取【完整的】有效要求和候选地点，而不是依赖对话历史。

    reqs 传的是“临时有效要求视图”（已确认要求 + 草案中的候选变更）；不传才直接读正式账本。
    """
    trip = store.get_trip(trip_id)
    params = trip["params"]
    if reqs is None:
        reqs = Ledger(store, user_id, trip_id).active()
    dates = dates or params.dates()
    travel_req = effective(reqs, "travel_limit")
    limits = TravelLimits.from_config().overridden(travel_req)
    hotels = collect_hotels(store, hub, user_id, trip_id, city, dates)
    station = hub.station(city)
    if station is None:
        # 有些城市没有内置站名（例如用户只导入了上海的小红书，没有“上海站”这条内置数据）。
        # 这时用本次收藏里匹配到的车站/枢纽 POI 兜底：否则首尾的“到达/返程”边界会整个缺失，
        # 排出来的行程看上去没有出发和返程，校验器只能报“缺少返程安排”。
        cands = [p for p in store.get_places(trip_id) if p.category == "transport" and p.poi
                 and (p.city or "").rstrip("市") == city.rstrip("市")]
        def _rank(p):
            name, typ = p.name or "", (p.poi.type if p.poi else "") or ""
            return (0 if "火车站" in typ else 1 if "机场" in typ else 2 if any(w in name for w in ("机场", "枢纽")) else
                    3 if "火车站" in name or name.endswith("站") else 4)
        if cands:
            best = min(cands, key=_rank)
            if best.poi is not None and _rank(best) < 4:
                station = best.poi
    ctx = PlanContext(trip_id=trip_id, city=city, dates=dates, people=max(1, params.people), reqs=reqs, stops=[],
                      hotels=hotels, hub=hub, station=station, today=today, limits=limits,
                      preferred_hotel_id=preferred_hotel_id, travel_limit_user=travel_req is not None,
                      vacated_dates={r.params.get("from_date") for r in collect_any(reqs, "day_shift")
                                     if r.params.get("from_date")})
    # “某地点只排在某天”：单日必去与 place_on 同义；填充当天时也把目标日期记下来
    for r in collect_any(reqs, "place_on") + [x for x in collect_any(reqs, "must_visit") if x.scope in ("day", "segment")]:
        name, d = r.params.get("name"), r.scope_date
        if name and d:
            ctx.place_only[name] = d
            ctx.must_on[name] = d
    for r in collect_any(reqs, "pace_full"):
        if r.scope in ("day", "segment") and r.scope_date:
            ctx.full_days.add(r.scope_date)
            n = r.params.get("count")
            if isinstance(n, int) and n > 0:
                ctx.fill_quota[r.scope_date] = n
    r = effective(reqs, "arrive_at")
    ctx.arrive_time = norm_time((r.params.get("time") if r else None) or params.arrive_time)
    r = effective(reqs, "return_by")
    ctx.return_time = norm_time((r.params.get("time") if r else None) or params.return_time)
    r = effective(reqs, "budget_total")
    ctx.budget = (r.params.get("amount") if r else None) or params.budget_total
    ctx.intercity = hub.intercity(params.origin, city) if params.origin else None
    ctx.anchor = (station.lat, station.lng) if station else hub.city_center(city)

    # 意愿：只有用户明确标过的地点才自动排。全部没标时按“可选”处理，并在结果里提示。
    city_places = [p for p in store.get_places(trip_id)
                   if (p.city or "").rstrip("市") == city.rstrip("市") and p.category not in ("hotel", "transport")]
    explicit = {p.priority for p in city_places if p.priority != "unset"}
    # 用户说过“这天太闲/多安排几个”，就把还没标注意愿的收藏也当作可选项；否则它们会被排除、行程无从增加
    auto_optional = (not explicit) or bool(collect_any(reqs, "pace_full"))
    # 必去/不去的日期范围按天处理：单日要求（“第二天去吃凤临阁”）不能整条丢掉
    avoid_reqs = collect_any(reqs, "avoid_place")
    must_reqs = collect_any(reqs, "must_visit")
    avoid_all = {r.params.get("name") for r in avoid_reqs if r.scope in ("trip", "long_term")}
    for r in avoid_reqs:
        if r.scope in ("day", "segment") and r.scope_date and r.params.get("name"):
            ctx.avoid_on.setdefault(r.params["name"], set()).add(r.scope_date)
    for r in must_reqs:
        if r.scope in ("day", "segment") and r.scope_date and r.params.get("name"):
            ctx.must_on.setdefault(r.params["name"], r.scope_date)
    must = {x.params.get("name") for x in must_reqs}
    # 用户已明确“这次接受这些地点排不进”：之后的规划和重排把它们的优先级降为可选，
    # 不再让它们挤占有限的正餐/景点名额；有空位时仍然可以排上。
    accepted = {str(n) for r in reqs if r.kind == "accept_unmet" for n in (r.params.get("names") or [])}
    for p in city_places:
        if p.name in avoid_all:
            ctx.excluded.append((p.place_id, p.name, "你要求不去这里"))
            continue
        if p.priority == "skip":
            continue
        if p.name in must:
            p.priority = "must"
        if p.name in accepted:
            p.priority = "optional"
        if p.priority == "unset":
            if not auto_optional:
                ctx.excluded.append((p.place_id, p.name, "还没标注是必去还是可选（在「确认地点」里选一下才会排进日程）"))
                continue
            p.priority = "optional"
        if p.match_status == "ambiguous" and p.poi_candidates and p.priority in ("must", "optional"):
            # 用户已经标了必去/可选，却没选分店：按离市中心最近的一家自动选，免得整条地点白标。
            # 店名里明确写着“装修中/暂停营业”的分店不参与自动选择（用户手动选的仍然尊重）。
            from travel_agent.providers.hub import haversine_m
            anchor = ctx.anchor or (0.0, 0.0)
            cands = [q for q in p.poi_candidates if not poi_unavailable(q)] or p.poi_candidates
            best = min(cands, key=lambda q: haversine_m(anchor[0], anchor[1], q.lat, q.lng)
                       if q.lat is not None and q.lng is not None else 1e12)
            p.poi, p.match_status = best, "matched"
            note = "自动选了离市中心最近的一家分店，可在「确认地点」里改"
            if poi_unavailable(best):
                note += "（所有分店都标注了停业/装修，出发前需复核）"
            p.match_note = note
        s = stop_from_place(p, hub)
        if s is None:
            why = {"ambiguous": "有多家同名店，尚未选择分店", "unmatched": "地图中未找到，位置未知"}.get(p.match_status, "尚未匹配到地图位置")
            ctx.excluded.append((p.place_id, p.name, why + "，无法计算路程"))
            continue
        if "自动选了" in (p.match_note or ""):
            s.notes = list(s.notes) + ["分店为自动选择（离市中心最近），可改"]
        ctx.stops.append(s)

    pending = {"unset": 0, "ambiguous": 0, "unmatched": 0}
    for p in city_places:
        if p.priority == "skip":
            continue
        if p.match_status == "ambiguous":
            pending["ambiguous"] += 1
        elif p.match_status == "unmatched":
            pending["unmatched"] += 1
        if p.priority == "unset" and not auto_optional:
            pending["unset"] += 1
    ctx.pending = pending

    # “某地点只排在某天”落到具体地点上（名称包含分店；东方削面这类同名分店都算）
    for name, d in ctx.place_only.items():
        for s in ctx.stops:
            if same_place(name, s.name):
                if any(same_place(a, s.name) for a in accepted):
                    continue        # 已确认这次不排入的地点，不因旧要求再被强制成必去
                ctx.place_only_ids[s.place_id] = d
                s.priority = "must"

    for s in ctx.stops:                     # 远郊与地理分组：用于同日连排与折返惩罚
        s.area = f"{round(s.lat, 1)},{round(s.lng, 1)}" if s.lat is not None and s.lng is not None else ""
        if ctx.anchor and s.lat is not None:
            from travel_agent.providers.hub import haversine_m
            s.far = haversine_m(ctx.anchor[0], ctx.anchor[1], s.lat, s.lng) / 1000 > ctx.limits.far_km

    for d in dates:
        ctx.weather[d] = hub.weather(city, d)
        for part in ("morning", "afternoon", "evening", "all_day"):
            for rq in collect(reqs, "indoor_only", d, part):
                if (rq.scope_part or "all_day") == part:
                    ctx.blocks.setdefault(d, {})[part] = f"你的要求：{rq.content}"
    for d, parts in (extra_blocks or {}).items():
        for part, why in parts.items():
            ctx.blocks.setdefault(d, {}).setdefault(part, why)
    return ctx
