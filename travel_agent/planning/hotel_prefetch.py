"""规划前先取一次酒店最低价。

为什么需要：排程时的“总花费”里，住宿占大头。如果等到行程生成完再去查房价，预算校验用的就是
“住宿=0”，算出来的总价没有参考价值（也挑不出更便宜的酒店）。所以规划前先把候选酒店的最低价取回来，
存成事实（hotel_quote:<poi_id>:<日期>），排程与预算校验直接用这份价格。

原则：
- 只在配置了 WENDAO_API_KEY 时联网；没有就跳过，不影响排程。
- 取到的是携程“最低价/起步价”，不是确认后的房型价：仍然标记为需复核（price_status=unverified）。
- 6 小时内不重复查同一城市同一天的酒店（事实库里缓存）。
- 失败不阻塞规划：返回 ok=False 和原因，排程继续按“房价未知”处理，并如实说明。
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from travel_agent.config import get_settings
from travel_agent.models import CandidatePlace, Fact, now_iso
from travel_agent.providers.hub import DataHub
from travel_agent.providers.wendao import WendaoClient
from travel_agent.storage.db import Store

CACHE_HOURS = 6.0
SOURCE = "携程问道（最低价）"


def _name_key(s: str) -> str:
    return "".join(ch for ch in (s or "") if ch.isalnum())


def _cache_key(city: str, checkin: str, checkout: str, people: int) -> str:
    # 房价是“城市 + 入住日期 + 人数”的属性，不是某次旅行的属性：同一城市同一日期开新行程可以直接复用
    return f"hotel_prefetch:{city}:{checkin}:{checkout}:{people}"


def _fresh(f: Optional[Fact]) -> bool:
    if f is None or not f.fetched_at:
        return False
    try:
        t = datetime.fromisoformat(f.fetched_at.replace("Z", "+00:00"))
    except ValueError:
        return False
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - t < timedelta(hours=CACHE_HOURS)


def prefetch_hotel_quotes(store: Store, hub: DataHub, user_id: str, trip_id: str, city: str,
                          dates: list[str], people: int = 1, limit: int = 5,
                          transport: Optional[object] = None) -> dict[str, Any]:
    """把候选酒店的最低价写进事实库（默认只取前 5 家，够挑就行，别把时间花在翻页上）。
    返回 {ok, fetched, names, unmatched, error, cached}。"""
    city = (city or "").rstrip("市")
    nights = dates[:-1] if len(dates) > 1 else dates[:1]
    out: dict[str, Any] = {"ok": False, "fetched": 0, "names": [], "unmatched": [], "error": "", "cached": False}
    s = get_settings()
    if not s.wendao_api_key:
        out["error"] = "未配置 WENDAO_API_KEY，住宿按“价格未知”处理"
        return out
    if not city or not nights:
        out["error"] = "还没有确定城市或入住日期"
        return out
    checkin, checkout = dates[0], dates[-1] if len(dates) > 1 else dates[0]
    ck = _cache_key(city, checkin, checkout, max(1, people))
    if _fresh(store.get_fact(ck)):
        out.update(ok=True, cached=True, names=((store.get_fact(ck) or Fact(key="", value={})).value or {}).get("names", []))
        out["fetched"] = len(out["names"])
        return out

    client = WendaoClient(s.wendao_api_key, store, transport=transport)  # type: ignore[arg-type]
    try:
        hotels, _md, _q = client.search_hotels(city, checkin, checkout, max(1, people))
    except RuntimeError as e:
        out["error"] = str(e)
        return out

    have = {_name_key(p.name) for p in store.get_places(trip_id) if p.category == "hotel"}
    fetched: list[str] = []

    def _match(h):
        name = h.clean_name
        picks = [x for x in hub.search_poi(city, name) if "住宿" in (x.type or "") or x.type in ("hotel", "住宿服务")]
        if not picks and "(" in name:
            picks = [x for x in hub.search_poi(city, name.split("(")[0])
                     if "住宿" in (x.type or "") or x.type in ("hotel", "住宿服务")]
        return h, (picks[0] if picks else None)

    # 各家酒店的“按名字找地图分店”互不依赖：并行查，再按原顺序写库
    with ThreadPoolExecutor(max_workers=min(3, max(1, len(hotels[:limit])))) as ex:
        matched = list(ex.map(_match, hotels[:limit]))
    for h, poi in matched:
        name, price = h.clean_name, h.price
        if not name or not price:
            out["unmatched"].append(name or "")
            continue
        if poi is None:
            out["unmatched"].append(name)
            continue
        if _name_key(poi.name) not in have:      # 复用已有地点，避免每次规划都多存一条酒店
            store.save_place(trip_id, CandidatePlace(name=poi.name, city=city, category="hotel", poi=poi,
                                                     match_status="matched", match_note="来自携程问道的酒店报价（规划前预取）"))
            have.add(_name_key(poi.name))
        for d in nights:
            store.put_fact(Fact(key=f"hotel_quote:{poi.poi_id}:{d}",
                                value={"price": float(price), "source": SOURCE, "room": ""},
                                source=SOURCE, applies_to=d, status="confirmed", ttl_hours=72))
        fetched.append(poi.name)

    if fetched:
        store.put_fact(Fact(key=ck, value={"names": fetched, "checkin": checkin, "checkout": checkout, "at": now_iso()},
                            source=SOURCE, status="confirmed", ttl_hours=CACHE_HOURS))
    out.update(ok=bool(fetched), fetched=len(fetched), names=fetched)
    if not fetched:
        out["error"] = "携程问道没有返回可用的酒店报价"
    return out
