"""携程问道：Markdown 解析、请求与缓存、导入候选并登记报价。"""
import json

import httpx
import pytest

from tests.conftest import D1, D2, make_trip
from travel_agent.providers.wendao import WendaoClient, parse_hotels
from travel_agent.storage.db import get_store

SAMPLE = """大同古城附近400元以内、12月5日入住6日离店的两人酒店，以下4家均在预算范围内。

## 一、舒适型优选

### <清竹汀酒店(大同古城墙华严寺店)>（强烈推荐）
- **最低价**：135元/晚
- **距古城**：步行约11分钟（690米）
- **亮点**：2024年新开业

- [预定链接](<https://m.ctrip.com/webapp/hotels/detail?hotelid=121804092&atime=20261205&days=1>)

## 二、设计感民宿

### 云中超然阁•红木设计师度假民宿(大同古城华严寺店)
- **最低价**：236元/晚
- **距古城**：步行约1分钟（100米内）

### 无价格的一家
- **亮点**：暂无报价
"""


def test_parse_hotels_markdown():
    hs = parse_hotels(SAMPLE)
    assert [h.price for h in hs] == [135.0, 236.0, None]
    assert hs[0].clean_name == "清竹汀酒店(大同古城墙华严寺店)"       # 去掉“（强烈推荐）”，保留分店
    assert hs[0].distance.startswith("11 分钟") and hs[0].hotel_id == "121804092"
    assert "atime=20261205" in hs[0].url
    single = parse_hotels("约 548 元/晚，具体以预订页面为准")
    assert single and single[0].price == 548.0


def test_client_payload_and_cache(env):
    calls = []

    def handler(req):
        calls.append(json.loads(req.content))
        return httpx.Response(200, json={"result": SAMPLE, "error": None})

    c = WendaoClient("KEY123", get_store(), transport=httpx.MockTransport(handler))
    md = c.query("大同 酒店")
    assert md.startswith("大同古城附近") and calls[0]["inputs"] == {"token": "KEY123", "query": "大同 酒店"}
    c.query("大同 酒店")
    assert len(calls) == 1                                   # 相同问题命中缓存
    with pytest.raises(RuntimeError):
        WendaoClient("", get_store()).query("x")


def test_import_hotels_matches_map_and_registers_quotes(svc, monkeypatch):
    trip = make_trip(svc)
    svc.store.update_trip(trip, city="大同")
    hotels = [{"name": "演示酒店·古城东街店", "price": 328.0, "price_note": "最低价：328元/晚", "distance": "", "url": ""},
              {"name": "地图上没有的酒店", "price": 200.0, "price_note": "", "distance": "", "url": ""}]
    imported, unmatched = svc.wendao_import_hotels(trip, hotels)
    assert len(imported) == 1 and unmatched == ["地图上没有的酒店"]
    h = next(x for x in svc.hotel_candidates(trip) if x.name == "演示酒店·古城东街店")
    # 携程“最低价”是按日期查到的参考价，不是确认后的房型价：可用于预算，但不能标成“已核实”
    assert h.price_by_date == {D1: 328.0} and h.price_status == "unverified" and "携程问道" in h.quote_note
    assert "最低价" in h.quote_note


def test_service_query_requires_key(svc):
    trip = make_trip(svc)
    svc.store.update_trip(trip, city="大同")
    r = svc.wendao_hotels(trip)
    assert r["ok"] is False and "WENDAO_API_KEY" in r["error"]
    assert svc.wendao_hotels("trip_x")["error"] == "没有这个旅行"


def test_prefetch_is_skipped_without_key(env):
    from travel_agent.planning.hotel_prefetch import prefetch_hotel_quotes
    from travel_agent.providers.hub import DataHub
    r = prefetch_hotel_quotes(get_store(), DataHub(), "u1", "trip_x", "大同", [D1, D2])
    assert r["ok"] is False and r["fetched"] == 0 and "WENDAO_API_KEY" in r["error"]


def test_prefetch_registers_quotes_before_planning(svc, monkeypatch):
    """规划前先取价：写完事实库后，候选酒店就能带着价格参与预算。"""
    from travel_agent.planning.hotel_prefetch import prefetch_hotel_quotes
    from travel_agent.providers.hub import DataHub
    monkeypatch.setenv("WENDAO_API_KEY", "KEY123")
    from travel_agent import config
    config.reset_settings_cache()
    trip = make_trip(svc)
    hits = []

    md = ("### 演示酒店·古城东街店\n- **最低价**：328元/晚\n\n"
          "### 演示酒店·南站店\n- **最低价**：260元/晚\n")

    def handler(req):
        hits.append(1)
        return httpx.Response(200, json={"result": md, "error": None})

    r = prefetch_hotel_quotes(svc.store, DataHub(), "u1", trip, "大同", [D1, D2], transport=httpx.MockTransport(handler))
    assert r["ok"] and r["fetched"] >= 1
    quotes = {k: v for k, v in svc.hub().hotel_quotes().items()}
    assert quotes and all(any("最低价" in (q.get("source") or "") for q in v.values()) for v in quotes.values())
    from travel_agent.planning.common import collect_hotels
    hs = collect_hotels(svc.store, DataHub(), "u1", trip, "大同", [D1, D2])
    quoted = next(h for h in hs if h.name == "演示酒店·古城东街店")
    assert quoted.price_by_date[D1] == 328.0 and quoted.price_status == "unverified"   # 最低价不等于已核实
    assert "最低价" in quoted.quote_note
    r2 = prefetch_hotel_quotes(svc.store, DataHub(), "u1", trip, "大同", [D1, D2], transport=httpx.MockTransport(handler))
    assert r2["cached"] and len(hits) == 1                                     # 6 小时内用缓存，不重复联网
