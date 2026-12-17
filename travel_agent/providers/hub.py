"""外部数据接入（可替换接口）：地图 POI / 算路、天气、场馆规则、酒店、城际交通。

每条返回的信息都带 来源、查询时间、适用日期、确认状态（见 models.Fact / FactStatus）：
- confirmed       真实接口返回、适用于所查日期
- unverified      有线索但未核实（如 POI 存在但不知道指定日期房价）
- estimated       程序估算（如按直线距离估计的路程时间）
- seasonal        季节参考，不是该日期的预报
- demo            固定演示数据
- historical_hint 笔记里的历史线索

实现状态说明：
- FixtureMaps / FixtureWeather：固定演示数据，测试与演示使用。
- OpenMeteoWeather：真实接口（无需密钥），已联网验证。
- AMapMaps：按高德 Web 服务文档实现，本仓库提交时没有 Key，未做真实调用验证（仅有模拟响应的单元测试）。
"""
from __future__ import annotations

import concurrent.futures
import json
import logging
import math
import os
import threading
import time
from datetime import date, datetime, timedelta
from functools import lru_cache
from typing import Any, Optional

import httpx

from travel_agent.config import PROJECT_ROOT, get_settings
from travel_agent.models import Fact, HotelChoice, POI, Transit, now_iso
from travel_agent.storage.db import Store, get_store

log = logging.getLogger(__name__)
FIXTURE_FILE = PROJECT_ROOT / "demo_data" / "fixtures" / "cities.json"

WALK_KMH, TAXI_KMH = 4.5, 25.0
DETOUR = 1.35          # 直线距离 → 路程的经验系数，仅用于估算并明确标注
WALK_MAX_M = 1500      # 估算路程超过该值默认不步行


def haversine_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lng2 - lng1) / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


@lru_cache(maxsize=1)
def load_fixture() -> dict[str, Any]:
    return json.loads(FIXTURE_FILE.read_text(encoding="utf-8"))


def _norm(s: str) -> str:
    return "".join(ch for ch in (s or "").lower() if ch.isalnum())


def _infer_indoor(type_str: str) -> Optional[bool]:
    """按高德 POI 类型推断室内/室外；推不出来返回 None（未知），不硬猜。"""
    t = type_str or ""
    if any(k in t for k in ("餐饮", "博物馆", "美术馆", "展览馆", "科技馆", "图书馆", "购物", "住宿")):
        return True
    if any(k in t for k in ("公园", "广场", "旅游景点", "风景名胜相关")):
        return False
    return None


# --------------------------------------------------------------------------- 地图
class FixtureMaps:
    name = "fixture(演示数据)"
    is_real = False

    def cities(self) -> list[str]:
        return list(load_fixture()["cities"])

    def _rows(self, city: Optional[str]) -> list[tuple[str, dict]]:
        cs = load_fixture()["cities"]
        return [(c, p) for c, v in cs.items() if not city or c == city.rstrip("市") for p in v["pois"]]

    def nearby_meals(self, location: tuple[float, float], radius: int = 1200, limit: int = 10) -> list[dict]:
        """离线演示数据里不编造“附近高分餐厅”，保持占位餐原样。"""
        return []

    def search_poi(self, city: Optional[str], keyword: str, category: Optional[str] = None) -> list[POI]:
        kw = _norm(keyword)
        if not kw:
            return []
        out = []
        for c, p in self._rows(city):
            names = [_norm(p["name"])] + [_norm(a) for a in p.get("aliases", [])]
            base = _norm(p["name"].split("(")[0])
            hit = any(kw == n for n in names) or kw == base or any(kw in n or (len(n) >= 2 and n in kw) for n in names)
            if hit:
                out.append(POI(poi_id=p["poi_id"], name=p["name"], city=c, district=p.get("district", ""), address=p.get("address", ""),
                               lat=p["lat"], lng=p["lng"], type=p["category"], provider=self.name))
        return out

    def poi_detail(self, poi_id: str) -> Optional[dict]:
        for _, p in self._rows(None):
            if p["poi_id"] == poi_id:
                return p
        return None

    def route(self, a: tuple[float, float], b: tuple[float, float], mode: Optional[str] = None) -> Transit:
        return estimate_route(a, b, mode)


def estimate_route(a: tuple[float, float], b: tuple[float, float], mode: Optional[str] = None) -> Transit:
    """没有算路数据时的估算：明确标记为直线距离估算，distance_m 填的是直线距离。"""
    straight = haversine_m(a[0], a[1], b[0], b[1])
    if straight < 30:
        return Transit(minutes=0, distance_m=0, mode="none", basis="none")
    path = straight * DETOUR
    mode = mode or ("walk" if path <= WALK_MAX_M else "taxi")
    minutes = path / 1000 / WALK_KMH * 60 if mode == "walk" else path / 1000 / TAXI_KMH * 60 + 6
    return Transit(minutes=max(1, math.ceil(minutes)), distance_m=round(straight), mode=mode,  # type: ignore[arg-type]
                   basis="straight_line_estimate", source="按直线距离估算（非真实算路）")


def parse_polyline(path: dict, max_points: int = 200) -> list[list[float]]:
    """把高德算路结果里的 steps[].polyline（"lng,lat;lng,lat"）拼成 [[lat,lng],...]，供地图画真实道路。
    点太多时等间隔抽样；解析不了就返回空列表（界面退回直线并注明）。"""
    pts: list[list[float]] = []
    for step in path.get("steps") or []:
        for chunk in str(step.get("polyline") or "").split(";"):
            if not chunk:
                continue
            try:
                lng, lat = (float(v) for v in chunk.split(","))
            except ValueError:
                continue
            p = [round(lat, 6), round(lng, 6)]
            if not pts or pts[-1] != p:
                pts.append(p)
    if len(pts) > max_points:
        step = len(pts) / max_points
        pts = [pts[int(i * step)] for i in range(max_points)] + [pts[-1]]
    return pts


class AMapMaps:
    """高德 Web 服务。坐标均为 GCJ-02。未经真实 Key 验证，见模块说明。"""
    name = "amap"
    is_real = True
    BASE = "https://restapi.amap.com"

    def __init__(self, key: str, transport: Optional[httpx.BaseTransport] = None):
        self.key = key
        self._c = httpx.Client(timeout=get_settings().http_timeout_s, transport=transport)
        self._sema = threading.BoundedSemaphore(self.MAX_INFLIGHT)
        self._gate = threading.Lock()
        self._next_slot = 0.0
        self._flight: dict[str, concurrent.futures.Future] = {}
        self._memo: dict[str, tuple[float, dict]] = {}

    # 受限并发：同时在途 4~6 路，令牌桶把总速率压在 QPS 以内（个人 Key 官方上限约 3 次/秒，
    # 这里默认 3.0 并允许通过 AMAP_QPS 调高）；同一组参数只发一次，其余请求直接复用结果。
    MAX_INFLIGHT = 6
    QPS = 3.0
    MEMO_TTL_S = 600
    QPS_INFOS = ("10020", "10021", "10022", "10019", "10044")

    @staticmethod
    def _key(path: str, params: dict[str, Any]) -> str:
        return path + "?" + "&".join(f"{k}={params[k]}" for k in sorted(params))

    def _wait_slot(self) -> None:
        """令牌桶：按 1/QPS 的间隔发放请求槽位，调用方据此错峰。"""
        with self._gate:
            now = time.monotonic()
            slot = max(now, self._next_slot)
            self._next_slot = slot + 1.0 / self.QPS
        delay = slot - time.monotonic()
        if delay > 0:
            time.sleep(delay)

    def _get(self, path: str, **params: Any) -> dict:
        key = self._key(path, params)
        hit = self._memo.get(key)
        if hit and time.time() - hit[0] < self.MEMO_TTL_S:
            return hit[1]
        with self._gate:                          # 单飞：同一请求在途时，后来的调用等同一个结果
            fut = self._flight.get(key)
            owner = fut is None
            if owner:
                fut = concurrent.futures.Future()
                self._flight[key] = fut
        if not owner:
            return fut.result()
        try:
            d = self._fetch(path, params)
        except BaseException as e:                # noqa: BLE001 - 把失败原样转交给所有等待者
            fut.set_exception(e)
            fut.exception()                       # 标记已取回，避免无人等待时的告警
            raise
        else:
            self._memo[key] = (time.time(), d)
            fut.set_result(d)
            return d
        finally:
            with self._gate:
                self._flight.pop(key, None)

    def _fetch(self, path: str, params: dict[str, Any]) -> dict:
        last, backoff = "", 0.0
        for attempt in range(4):
            with self._sema:
                self._wait_slot()
                try:
                    r = self._c.get(self.BASE + path, params={"key": self.key, **params})
                    d = r.json()
                    if d.get("status") == "1":
                        return d
                    last = f"{d.get('info')}({d.get('infocode')})"
                    qps = "CUQPS" in str(d.get("info")) or d.get("infocode") in self.QPS_INFOS
                    if not qps:
                        break
                    backoff = max(backoff, 1.5)
                except (httpx.HTTPError, ValueError) as e:
                    last = type(e).__name__
            time.sleep(backoff or 0.6 * (attempt + 1))
        raise RuntimeError(f"高德接口失败：{last}")

    def search_poi(self, city: Optional[str], keyword: str, category: Optional[str] = None) -> list[POI]:
        d = self._get("/v3/place/text", keywords=keyword, city=city or "", citylimit="true" if city else "false", offset=10, page=1)
        out = []
        for p in d.get("pois", []):
            try:
                lng, lat = (float(x) for x in p["location"].split(","))
            except Exception:
                continue
            out.append(POI(poi_id=p["id"], name=p["name"], city=p.get("cityname") or city or "", district=p.get("adname") or "",
                           address=p["address"] if isinstance(p.get("address"), str) else "", lat=lat, lng=lng,
                           type=p.get("type") or "", provider=self.name))
        return out

    def search_around(self, location: tuple[float, float], keyword: str, radius: int = 6000, limit: int = 8,
                      sortrule: str = "distance") -> list[POI]:
        d = self._get("/v3/place/around", location=f"{location[1]:.6f},{location[0]:.6f}", keywords=keyword, radius=radius,
                      sortrule=sortrule, offset=min(limit, 25), page=1)
        out = []
        for p in d.get("pois", []):
            try:
                lng, lat = (float(x) for x in p["location"].split(","))
            except Exception:
                continue
            out.append(POI(poi_id=p["id"], name=p["name"], city=p.get("cityname") or "", district=p.get("adname") or "",
                           address=p["address"] if isinstance(p.get("address"), str) else "", lat=lat, lng=lng,
                           type=p.get("type") or "", provider=self.name))
        return out

    def nearby_meals(self, location: tuple[float, float], radius: int = 1200, limit: int = 10) -> list[dict]:
        """周边餐饮：一次请求带回评分与人均（extensions=all），按高德综合排序取前几家。"""
        d = self._get("/v3/place/around", location=f"{location[1]:.6f},{location[0]:.6f}", keywords="美食", types="050000",
                      radius=radius, sortrule="weight", offset=min(limit, 25), page=1, extensions="all")
        out = []
        for p in d.get("pois", []):
            try:
                lng, lat = (float(x) for x in p["location"].split(","))
            except Exception:
                continue
            b = p.get("biz_ext") or {}

            def num(k: str) -> Optional[float]:
                v = b.get(k)
                try:
                    return float(v) if v not in (None, "", []) else None
                except (TypeError, ValueError):
                    return None

            out.append({"poi_id": p["id"], "name": p["name"], "lat": lat, "lng": lng,
                        "address": p["address"] if isinstance(p.get("address"), str) else "",
                        "type": p.get("type") or "", "rating": num("rating"), "cost": num("cost")})
        return out

    def poi_detail(self, poi_id: str) -> Optional[dict]:
        """POI 2.0 详情：营业时间、人均消费、评分、电话。查不到返回 None（未知），不补默认值。"""
        try:
            d = self._get("/v5/place/detail", id=poi_id, show_fields="business,indoor")
        except Exception as e:
            log.warning("POI 详情查询失败 %s：%s", poi_id, e)
            return None
        poi = (d.get("pois") or [{}])[0]
        b = poi.get("business") or {}
        if not b:
            return None
        return {"business": b, "type": poi.get("type") or ""}

    def route(self, a: tuple[float, float], b: tuple[float, float], mode: Optional[str] = None) -> Transit:
        est = estimate_route(a, b, mode)
        if est.mode == "none":
            return est
        o, dst = f"{a[1]:.6f},{a[0]:.6f}", f"{b[1]:.6f},{b[0]:.6f}"
        try:
            if est.mode == "walk":
                p = self._get("/v3/direction/walking", origin=o, destination=dst)["route"]["paths"][0]
            else:
                p = self._get("/v3/direction/driving", origin=o, destination=dst)["route"]["paths"][0]
            return Transit(minutes=math.ceil(int(p["duration"]) / 60) + (5 if est.mode == "taxi" else 0), distance_m=int(p["distance"]),
                           mode=est.mode, basis="routed", source="高德算路", path=parse_polyline(p))
        except Exception as e:
            log.warning("算路失败，退回直线估算：%s", e)
            return est


# --------------------------------------------------------------------------- 天气
WMO = {0: "晴", 1: "晴间多云", 2: "多云", 3: "阴", 45: "雾", 48: "雾凇", 51: "小毛毛雨", 53: "毛毛雨", 55: "毛毛雨", 61: "小雨", 63: "中雨",
       65: "大雨", 66: "冻雨", 67: "冻雨", 71: "小雪", 73: "中雪", 75: "大雪", 77: "雪粒", 80: "阵雨", 81: "阵雨", 82: "强阵雨", 85: "阵雪",
       86: "阵雪", 95: "雷阵雨", 96: "雷阵雨伴冰雹", 99: "雷阵雨伴冰雹"}
PARTS = {"morning": (8, 12), "afternoon": (12, 18), "evening": (18, 22)}
WET_PROB = 60


class FixtureWeather:
    name = "fixture(演示天气)"
    is_real = False

    def __init__(self, store: Store):
        self.store = store

    def daily(self, city: str, lat: float, lng: float, day: str) -> Fact:
        sc = load_fixture()["weather_scenarios"]
        ov = self.store.get_fact(f"weather_override:{city}:{day}")
        name = ov.value if ov and ov.value in sc else "default"
        v = dict(sc[name], scenario=name, wet_parts=sc[name].get("wet_parts", []))
        return Fact(key=f"weather:{city}:{day}", value=v, source="固定演示天气场景（非真实预报）", applies_to=day, status="demo", ttl_hours=0)


class OpenMeteoWeather:
    name = "open-meteo"
    is_real = True
    FORECAST_DAYS = 15

    def __init__(self, transport: Optional[httpx.BaseTransport] = None):
        self._c = httpx.Client(timeout=get_settings().http_timeout_s, transport=transport)

    def _json(self, url: str, params: dict) -> dict:
        last: Exception | None = None
        for attempt in range(3):
            try:
                r = self._c.get(url, params=params)
                r.raise_for_status()
                return r.json()
            except (httpx.HTTPError, ValueError) as e:
                last = e
                time.sleep(0.8 * (attempt + 1))
        raise RuntimeError(f"天气接口失败：{type(last).__name__}")

    def daily(self, city: str, lat: float, lng: float, day: str, today: Optional[date] = None) -> Fact:
        d, today = date.fromisoformat(day), today or date.today()
        key = f"weather:{city}:{day}"
        ahead = (d - today).days
        if 0 <= ahead <= self.FORECAST_DAYS:
            j = self._json("https://api.open-meteo.com/v1/forecast", {
                "latitude": lat, "longitude": lng, "timezone": "auto", "start_date": day, "end_date": day,
                "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
                "hourly": "precipitation_probability"})
            dd, hh = j["daily"], j.get("hourly", {})
            probs = hh.get("precipitation_probability") or []
            wet = [p for p, (a, b) in PARTS.items() if len(probs) >= b and max((x or 0) for x in probs[a:b]) >= WET_PROB]
            v = {"condition": WMO.get(dd["weather_code"][0], f"天气代码{dd['weather_code'][0]}"), "temp_min": dd["temperature_2m_min"][0],
                 "temp_max": dd["temperature_2m_max"][0], "precip_prob": dd["precipitation_probability_max"][0], "wet_parts": wet}
            return Fact(key=key, value=v, source="Open-Meteo 预报", applies_to=day, status="confirmed", ttl_hours=6)
        # 远期：不冒充预报。用去年同期前后一周的实况作为季节参考。
        try:
            ref = d.replace(year=d.year - 1)
        except ValueError:
            ref = d.replace(year=d.year - 1, day=28)
        while ref >= today - timedelta(days=7):
            ref = ref.replace(year=ref.year - 1)
        j = self._json("https://archive-api.open-meteo.com/v1/archive", {
            "latitude": lat, "longitude": lng, "timezone": "auto", "start_date": (ref - timedelta(days=3)).isoformat(),
            "end_date": (ref + timedelta(days=3)).isoformat(), "daily": "temperature_2m_max,temperature_2m_min,precipitation_sum"})
        dd = j["daily"]
        tmax = [x for x in dd["temperature_2m_max"] if x is not None]
        tmin = [x for x in dd["temperature_2m_min"] if x is not None]
        rain_days = sum(1 for x in dd["precipitation_sum"] if (x or 0) >= 1)
        v = {"condition": f"季节参考：往年同期一周内 {rain_days}/7 天有降水", "temp_min": round(sum(tmin) / len(tmin), 1) if tmin else None,
             "temp_max": round(sum(tmax) / len(tmax), 1) if tmax else None, "precip_prob": None, "wet_parts": []}
        return Fact(key=key, value=v, source=f"Open-Meteo 历史实况（{ref.year} 年同期）", applies_to=day, status="seasonal", ttl_hours=72,
                    note="超出预报范围：这是季节参考，不是该日期的天气预报")


OPENTIME_RE = __import__("re").compile(r"(\d{1,2}:\d{2})\s*[-~至]\s*(\d{1,2}:\d{2})")
CLOSED_RE = __import__("re").compile(r"周([一二三四五六日])(?:闭馆|休息|不开放)")
WD_IDX = {c: i for i, c in enumerate("一二三四五六日")}


def parse_opentime(business: dict) -> tuple[Optional[str], Optional[str], list[int], str]:
    """从高德 business 字段解析营业时间。返回 (开门, 关门, 每周固定闭馆日, 原文)。
    多个时段（如餐厅 11:00-14:30,17:30-21:00）取最早开门与最晚关门；原文一并保留，供核对。"""
    raw = (business.get("opentime_week") or business.get("opentime_today") or "").strip()
    pairs = OPENTIME_RE.findall(raw)
    closed = sorted({WD_IDX[m] for m in CLOSED_RE.findall(raw)})
    if not pairs:
        return None, None, closed, raw
    def mins(t: str) -> int:
        h, m = t.split(":")
        return int(h) * 60 + int(m)
    open_s = min(pairs, key=lambda p: mins(p[0]))[0]
    close_s = max(pairs, key=lambda p: mins(p[1]))[1]
    return open_s, close_s, closed, raw


# --------------------------------------------------------------------------- 汇总入口
class DataHub:
    """业务代码只通过它访问外部数据；统一做缓存、调用计量和错误包装。"""

    def __init__(self, store: Optional[Store] = None, maps: Any = None, weather: Any = None, trace_id: str = ""):
        s = get_settings()
        self.store = store or get_store()
        self.maps = maps or (AMapMaps(s.amap_key) if s.map_is_real else FixtureMaps())
        self.weather_p = weather or (OpenMeteoWeather() if s.weather_provider == "open_meteo" else FixtureWeather(self.store))
        self.trace_id = trace_id
        self._fx = FixtureMaps()
        self._route_cache: dict[tuple, Transit] = {}
        self.route_fallbacks = 0          # 真实算路失败、退回直线估算的次数（要报出来，不能静默）

    def _timed(self, name: str, fn, *a, **kw):
        t0 = time.time()
        try:
            out = fn(*a, **kw)
            self.store.log_call(self.trace_id, "tool", name, True, time.time() - t0)
            return out
        except Exception as e:
            self.store.log_call(self.trace_id, "tool", name, False, time.time() - t0, detail=f"{type(e).__name__}: {e}")
            raise

    # 城市基础信息
    def known_cities(self) -> list[str]:
        return self._fx.cities()

    def city_timezone(self, city: str) -> str:
        c = load_fixture()["cities"].get(city)
        return c["timezone"] if c else "Asia/Shanghai"  # 首版只覆盖中国大陆城市

    def city_center(self, city: str) -> Optional[tuple[float, float]]:
        c = load_fixture()["cities"].get(city)
        if c:
            return tuple(c["center"])  # type: ignore[return-value]
        if self.maps.is_real:
            hits = self.search_poi(city, city + "人民政府")
            if hits:
                return (hits[0].lat, hits[0].lng)
        return None

    # POI
    def nearby_meals(self, anchor: tuple[float, float], radius: int = 2000) -> list[dict]:
        """上一站附近的餐厅（高德周边搜索，带评分/人均）；按位置缓存 7 天。
        查询失败或没有结果不写缓存，避免一次网络抖动就让这一带以后都“附近没有餐厅”。"""
        key = f"meals_near:{anchor[0]:.3f},{anchor[1]:.3f}"
        f = self.store.get_fact(key)
        if f and f.is_fresh() and f.value:
            return f.value
        try:
            rows = self._timed("map.meals_near", self.maps.nearby_meals, anchor, radius)
        except Exception as e:
            log.warning("周边餐饮查询失败：%s", e)
            return []
        if rows:
            self.store.put_fact(Fact(key=key, value=rows, source="高德周边餐饮", status="unverified", ttl_hours=24 * 7))
        return rows

    def search_poi(self, city: Optional[str], keyword: str, category: Optional[str] = None) -> list[POI]:
        return self._timed("map.search_poi", self.maps.search_poi, city, keyword, category)

    def _detail(self, poi_id: str) -> Optional[dict]:
        """POI 详情（营业时间/人均/评分），落库缓存 30 天；失败返回 None。"""
        key = f"poi_detail:{poi_id}"
        f = self.store.get_fact(key)
        if f and f.is_fresh():
            return f.value
        try:
            d = self._timed("map.poi_detail", self.maps.poi_detail, poi_id)
        except Exception:
            d = None
        if d:
            self.store.put_fact(Fact(key=key, value=d, source="高德 POI 详情", status="unverified", ttl_hours=24 * 30))
        return d

    def place_info(self, poi: Optional[POI]) -> dict[str, Any]:
        """场馆规则：营业时间、票价、预约、室内外、建议时长。查不到的字段为 None（未知），不补默认值。"""
        blank = {"indoor": None, "duration_min": None, "ticket": None, "open": None, "close": None, "closed_weekdays": [],
                 "booking": None, "avg_meal_cost": None, "spicy": None, "status": "unverified", "source": "", "rating": None}
        if poi is None:
            return blank
        if not self.maps.is_real:
            d = self._fx.poi_detail(poi.poi_id)
            if d:
                return {**blank, **{k: d.get(k) for k in blank if k in d}, "status": "demo", "source": "固定演示数据（未经官方核验）"}
        else:
            det = self._detail(poi.poi_id)
            b = (det or {}).get("business") or {}
            if b:
                open_s, close_s, closed, raw = parse_opentime(b)
                cost = None
                try:
                    cost = float(b.get("cost")) if b.get("cost") not in (None, "", []) else None
                except (TypeError, ValueError):
                    cost = None
                rating = None
                try:
                    rating = float(b.get("rating")) if b.get("rating") not in (None, "", []) else None
                except (TypeError, ValueError):
                    pass
                note = f"高德 POI 详情（{'营业时间已给出' if open_s else '未给出营业时间'}{'、人均参考价' if cost else ''}{'、评分 ' + str(rating) if rating else ''}）"
                if raw:
                    note += f"；原文：{raw[:60]}"
                # 有营业详情不代表没给“室内/室外”：博物馆、美术馆这类按类型就能确定，
                # 只对真的推断不出来的类别留 None（否则“换室内”会把这些场馆也当成未知而误删）。
                indoor = _infer_indoor(poi.type) if "餐饮" not in (poi.type or "") else True
                if indoor is not None:
                    note += "；室内/室外按地图类型推断"
                return {**blank, "open": open_s, "close": close_s, "closed_weekdays": closed, "rating": rating,
                        "avg_meal_cost": cost if poi.type and "餐饮" in poi.type else None,
                        "ticket": cost if poi.type and "餐饮" not in poi.type and cost else None,
                        "indoor": indoor, "status": "unverified", "source": note}
        # 没有详情时的兜底：只按 POI 类型推断是否室内，并标明是推断
        indoor = _infer_indoor(poi.type)
        if indoor is None:
            return blank
        return {**blank, "indoor": indoor, "source": f"室内/室外按地图类型（{(poi.type or '').split(';')[-1]}）推断，未经核实"}

    def route(self, a: tuple[float, float], b: tuple[float, float], mode: Optional[str] = None) -> Transit:
        if os.getenv("TRAVEL_ROUTE_CACHE_ONLY"):   # 评测/复检：只读缓存，缺缓存按直线估算，绝不发网络请求
            return self.route_cached(a, b, mode)
        if (a[0], a[1]) > (b[0], b[1]):      # 往返按同一段路处理，真实算路的请求量减半
            a, b = b, a
        # 先把“未指定方式”解析成真实方式再作为缓存键：否则同一段路会同时存在 None 和 taxi 两份缓存，
        # 排程（不传方式）和校验（按行程里的方式）可能各拿到一套分钟数，凭空制造“少几分钟”的硬冲突。
        resolved = estimate_route(a, b, mode).mode
        k = (round(a[0], 5), round(a[1], 5), round(b[0], 5), round(b[1], 5), resolved)
        if k in self._route_cache:
            return self._route_cache[k]
        if not self.maps.is_real:           # 直线估算是本地计算，不算工具调用
            tr = self.maps.route(a, b, resolved)
        else:                               # 真实算路：结果落库缓存 7 天，避免重复请求
            key = "route:" + ",".join(str(x) for x in k)
            f = self.store.get_fact(key)
            if f and f.is_fresh():
                tr = Transit.model_validate(f.value)
            else:
                try:
                    tr = self._timed("map.route", self.maps.route, a, b, resolved)
                except Exception as e:      # 配额/网络失败：退回直线估算并计数，不让整条评测挂掉
                    tr = estimate_route(a, b, resolved)
                    self.route_fallbacks += 1
                    log.warning("算路失败，改用直线估算：%s", e)
                if tr.basis == "routed":
                    self.store.put_fact(Fact(key=key, value=tr.model_dump(), source="高德算路", status="confirmed", ttl_hours=168))
        self._route_cache[k] = tr
        return tr

    def route_cached(self, a: tuple[float, float], b: tuple[float, float], mode: Optional[str] = None) -> Transit:
        """只读缓存（内存 + 事实库）的算路；缺缓存就按直线估算，绝不发网络请求。
        给离线复检（如校验器判断“这个空档塞不塞得下”）用，避免复检本身把配额打满。"""
        if (a[0], a[1]) > (b[0], b[1]):
            a, b = b, a
        resolved = estimate_route(a, b, mode).mode
        k = (round(a[0], 5), round(a[1], 5), round(b[0], 5), round(b[1], 5), resolved)
        if k in self._route_cache:
            return self._route_cache[k]
        key = "route:" + ",".join(str(x) for x in k)
        f = self.store.get_fact(key) if self.maps.is_real else None
        tr = Transit.model_validate(f.value) if (f and f.is_fresh()) else estimate_route(a, b, resolved)
        self._route_cache[k] = tr
        return tr

    def route_many(self, pairs: list[tuple[tuple[float, float], tuple[float, float]]],
                   mode: Optional[str] = None, workers: int = 6) -> list[Transit]:
        """并发预热一组路线，返回与输入同序的结果。
        受限并发交替发起请求、按端点去重（往返视为同一段），缓存命中时不产生任何请求。"""
        if not pairs:
            return []
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(workers, len(pairs))) as ex:
            return list(ex.map(lambda p: self.route(p[0], p[1], mode), pairs))

    # 天气
    def weather(self, city: str, day: str, refresh: bool = False) -> Fact:
        key = f"weather:{city}:{day}"
        ov = self.store.get_fact(f"weather_override:{city}:{day}")
        sc = load_fixture()["weather_scenarios"]
        if ov and ov.value in sc:   # 模拟注入的天气事件（演示/测试用），在任何模式下都明确标注
            v = dict(sc[ov.value], scenario=ov.value, wet_parts=sc[ov.value].get("wet_parts", []))
            f = Fact(key=key, value=v, source="模拟注入的天气事件（非真实预报）", applies_to=day, status="demo", ttl_hours=0)
            self.store.put_fact(f)
            return f
        cached = self.store.get_fact(key)
        if cached and not refresh and cached.ttl_hours != 0 and cached.is_fresh():
            return cached
        center = self.city_center(city)
        if center is None:
            return Fact(key=key, value=None, source="", applies_to=day, status="unverified", note="不知道该城市的坐标，无法查询天气")
        try:
            f = self._timed("weather.daily", self.weather_p.daily, city, center[0], center[1], day)
        except Exception as e:
            return Fact(key=key, value=None, source=self.weather_p.name, applies_to=day, status="unverified", note=f"天气查询失败：{e}")
        self.store.put_fact(f)
        return f

    # 酒店：POI ≠ 指定日期房价；报价来自用户登记或笔记线索，两者都没有时保持未知
    def hotel_quotes(self) -> dict[str, dict[str, dict]]:
        """{poi_id: {date: {"price":.., "source":..}}}，来自事实库 hotel_quote:<poi_id>:<date>。"""
        out: dict[str, dict[str, dict]] = {}
        for f in self.store.facts_like("hotel_quote:"):
            parts = f.key.split(":")
            if len(parts) != 3 or not isinstance(f.value, dict) or f.value.get("price") is None:
                continue
            out.setdefault(parts[1], {})[parts[2]] = f.value
        return out

    @staticmethod
    def _apply_quotes(h: HotelChoice, dates: list[str], quotes: dict[str, dict[str, dict]]) -> HotelChoice:
        """把用户登记的某一晚报价并入候选酒店；没有登记的夜晚保持原有状态（未知/演示/线索）。"""
        nights = dates[:-1] if dates else []
        q = quotes.get(h.place_id, {})
        if q:
            h.price_by_date = {d: float(q[d]["price"]) for d in nights if d in q}
            if h.price_by_date:
                vals = sorted(h.price_by_date.values())
                h.nightly_price = vals[len(vals) // 2]
                got_all = bool(nights) and len(h.price_by_date) == len(nights)
                sources = " ".join(str(q[d].get("source") or "") for d in h.price_by_date)
                # 携程“最低价/起步价”是按日期查到的参考价，不等于确认后的房型价：算预算可以用，但不能标成“已核实”
                lowest = "最低价" in sources or "起步价" in sources
                h.price_status = "unverified" if (lowest or not got_all) else "confirmed"
                h.quote_note = "；".join(f"{d[5:]} {q[d]['price']:.0f} 元（{q[d].get('source') or '用户登记'}）" for d in nights if d in q)
                if lowest:
                    h.quote_note += "；最低价/起步价，下单前需在携程确认房型"
        return h

    def hotels(self, city: str, dates: Optional[list[str]] = None) -> list[HotelChoice]:
        dates = dates or []
        quotes = self.hotel_quotes()
        out: list[HotelChoice] = []
        if not self.maps.is_real:
            for p in load_fixture()["cities"].get(city, {}).get("pois", []):
                if p["category"] == "hotel":
                    note = {"self_service_verified": "演示数据：有自助洗衣机和烘干机", "service_only": "仅有付费洗衣服务，不等于自助洗烘",
                            "unknown": "洗烘条件未知", "none": "无洗衣设施"}[p.get("laundry") or "unknown"]
                    out.append(HotelChoice(place_id=p["poi_id"], name=p["name"], lat=p["lat"], lng=p["lng"], nightly_price=p.get("nightly_price"),
                                           price_status="demo", laundry=p.get("laundry") or "unknown", laundry_note=note,
                                           source="固定演示数据（虚构酒店与演示价，非真实房价）"))
            return [self._apply_quotes(h, dates, quotes) for h in out]
        center = self.city_center(city)
        if center is None:
            return out
        try:
            pois = self._timed("map.search_around", self.maps.search_around, center, "酒店", 6000, 10, "weight")   # 按热度/评分优先，而不是纯距离
        except Exception:
            pois = [x for x in self.search_poi(city, "酒店", "hotel") if "住宿" in x.type]
        seen = set()
        ranked = []
        for poi in [x for x in pois if "住宿" in (x.type or "")][:8]:
            if poi.poi_id in seen:
                continue
            seen.add(poi.poi_id)
            info = self.place_info(poi)
            ranked.append((info.get("rating") or 0, poi, info))
        ranked.sort(key=lambda x: -x[0])          # 评分高的优先；评分相同保持热度顺序
        for _, poi, info in ranked[:6]:
            h = HotelChoice(place_id=poi.poi_id, name=poi.name, lat=poi.lat, lng=poi.lng, rating=info.get("rating"),
                            laundry="unknown", laundry_note="洗烘条件未知（POI 不提供）",
                            source=f"高德 POI 与详情（评分/电话，不含房价）{'：' + info['source'] if info.get('source') else ''}")
            self._apply_quotes(h, dates, quotes)
            if not h.price_by_date:
                h.quote_note = "未登记报价：在「行程」页登记你查到的价格后才会计入预算"
            out.append(h)
        return out

    def indoor_alternatives(self, city: str, exclude_poi_ids: set[str]) -> list[tuple[POI, dict[str, Any]]]:
        """降雨等情况下由系统补充的室内备选（不是用户的收藏，会明确标注）。"""
        out = []
        if not self.maps.is_real:
            for p in load_fixture()["cities"].get(city, {}).get("pois", []):
                if p["category"] == "attraction" and p.get("indoor") is True and p["poi_id"] not in exclude_poi_ids:
                    poi = POI(poi_id=p["poi_id"], name=p["name"], city=city, address=p.get("address", ""), lat=p["lat"], lng=p["lng"],
                              type="attraction", provider=self._fx.name)
                    out.append((poi, self.place_info(poi)))
            return out
        for kw in ("博物馆", "美术馆"):
            for poi in self.search_poi(city, kw)[:2]:
                if poi.poi_id not in exclude_poi_ids:
                    info = self.place_info(poi)
                    info.update(indoor=True, source="按场馆类型推断为室内；营业时间与预约规则未知")
                    out.append((poi, info))
        return out

    # 城际交通
    def intercity(self, origin: str, city: str) -> Fact:
        key = f"intercity:{origin}->{city}"
        row = load_fixture()["cities"].get(city, {}).get("intercity", {}).get(origin.rstrip("市"))
        if row:
            return Fact(key=key, value=row, source="固定演示数据（非实时班次与票价）", status="demo")
        return Fact(key=key, value=None, source="", status="unverified", note="没有该出发地到此城市的交通数据，往返耗时与费用未知")

    def station(self, city: str) -> Optional[POI]:
        for p in load_fixture()["cities"].get(city, {}).get("pois", []):
            if p["category"] == "transport" and self.maps.is_real:   # 真实模式：用地图上的真实坐标
                try:
                    hit = next((x for x in self.search_poi(city, p["name"]) if "火车站" in x.type or x.name == p["name"]), None)
                    if hit:
                        return hit
                except Exception:
                    pass
            if p["category"] == "transport":
                return POI(poi_id=p["poi_id"], name=p["name"], city=city, lat=p["lat"], lng=p["lng"], type="transport", provider="fixture(演示数据)")
        return None
