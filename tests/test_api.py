"""接口层测试：走真实 TripService（离线演示数据 + 回放模型），确认网页能拿到它需要的一切。"""
from __future__ import annotations

import importlib

import pytest
from fastapi.testclient import TestClient

from tests.conftest import D1, D2


@pytest.fixture
def api():
    from travel_agent.api import app as mod
    importlib.reload(mod)                 # 每个测试用干净的临时数据目录
    return TestClient(mod.app)


def _new_trip(api, **params) -> str:
    body = {"origin": "北京", "start_date": D1, "end_date": D2, "people": 2, **params}
    r = api.post("/api/trips", params={"user_id": "demo_user"}, json=body)
    assert r.status_code == 200, r.text
    return r.json()["trip_id"]


def test_status_lists_six_engines(api):
    d = api.get("/api/status").json()
    assert d["total"] == 6 and {e["label"] for e in d["engines"]} == {"大模型", "地图/算路", "天气", "小红书获取", "酒店报价", "OCR"}
    assert all(isinstance(e["real"], bool) and e["value"] for e in d["engines"])   # 每项都写明真实/演示，不留空
    assert any("演示" in e["value"] for e in d["engines"])                        # 离线测试里必须如实标注演示数据


def test_full_flow_over_http(api):
    trip = _new_trip(api)
    assert api.get("/api/trips", params={"user_id": "demo_user"}).json()["trips"][0]["trip_id"] == trip

    demo = api.post(f"/api/trips/{trip}/demo").json()
    assert len(demo["items"]) == 6 and demo["items"][0]["status_text"]
    st = demo["state"]
    assert st["counts"]["places"] >= 7 and st["notes"]

    # 批量标意愿 + 选分店
    assert api.post(f"/api/trips/{trip}/priority", json={"priority": "optional", "only_unset": True}).status_code == 200
    places = api.get(f"/api/trips/{trip}").json()["places"]
    amb = next(p for p in places if p["match_status"] == "ambiguous")
    r = api.post(f"/api/trips/{trip}/places/{amb['place_id']}/branch", json={"poi_id": amb["poi_candidates"][0]["poi_id"]})
    assert r.status_code == 200 and not any(p["match_status"] == "ambiguous" for p in r.json()["state"]["places"])

    # 条件：时间写法不规范也要能存（统一成 HH:MM），看不懂的要 400
    r = api.put(f"/api/trips/{trip}/params", json={"arrive_time": "10", "return_time": "下午6:30"})
    assert r.status_code == 200 and r.json()["state"]["params"]["arrive_time"] == "10:00"
    assert api.put(f"/api/trips/{trip}/params", json={"arrive_time": "二十五点"}).status_code == 400

    # 选城 → 草案 → 确认
    rec = api.post(f"/api/trips/{trip}/recommend", json={"today": "2026-11-27"}).json()
    assert rec["state"]["pending"]["kind"] == "select_city" and rec["city_options"]
    city = max(rec["city_options"], key=lambda o: o["must_scheduled"])["city"]
    plan = api.post(f"/api/trips/{trip}/choose", json={"city": city}).json()
    assert plan["state"]["pending"]["kind"] == "confirm_plan" and plan["state"]["draft"]["itinerary"]["days"]
    draft = plan["state"]["draft"]["itinerary"]
    assert all("path" in it["transit_from_prev"] for d in draft["days"] for it in d["items"])   # 地图能拿到折线字段
    ok = api.post(f"/api/trips/{trip}/confirm").json()
    assert ok["state"]["itinerary"]["version"] == 1 and ok["state"]["pending"] is None

    # 登记房价 → 总花费与状态更新
    h = ok["state"]["itinerary"]["hotel"]
    q = api.post(f"/api/trips/{trip}/hotels/quote", json={"poi_id": h["place_id"], "date": D1, "price": 320})
    assert q.status_code == 200
    cands = api.get(f"/api/trips/{trip}/hotels").json()["hotels"]
    assert any(c["place_id"] == h["place_id"] and c["price_by_date"].get(D1) == 320 for c in cands)

    # 一句话修改：空文本 = 按当前要求重新检查
    fb = api.post(f"/api/trips/{trip}/feedback", json={"text": "", "today": D1})
    assert fb.status_code == 200 and fb.json()["outcome"]

    # 模拟 21:00 复核
    n = api.post(f"/api/trips/{trip}/nightly", json={"today": D1, "event": "rain_morning"})
    assert n.status_code == 200 and n.json()["simulated"] and n.json()["checks"] is not None
    assert n.json()["target_date"] == D2


def test_delete_only_blank_trips(api):
    trip = _new_trip(api)
    assert api.delete(f"/api/trips/{trip}").status_code == 200
    assert api.get(f"/api/trips/{trip}").status_code == 404

    trip2 = _new_trip(api)
    api.post(f"/api/trips/{trip2}/demo")
    assert api.delete(f"/api/trips/{trip2}").status_code == 409
    # 有内容的旅行要显式 force 才删，删完连内容一起清掉
    assert api.delete(f"/api/trips/{trip2}", params={"force": "true"}).status_code == 200
    assert api.get(f"/api/trips/{trip2}").status_code == 404


def test_rename_trip_changes_label_and_can_reset(api):
    trip = _new_trip(api)
    r = api.patch(f"/api/trips/{trip}", json={"title": "  周末大同  "})
    assert r.status_code == 200 and r.json()["label"] == "周末大同"
    listed = api.get("/api/trips", params={"user_id": "demo_user"}).json()["trips"]
    row = next(t for t in listed if t["trip_id"] == trip)
    assert row["title"] == "周末大同" and row["label"] == "周末大同"
    # 留空恢复“城市 · 日期”的默认标签
    r2 = api.patch(f"/api/trips/{trip}", json={"title": ""})
    assert r2.status_code == 200 and "·" in r2.json()["label"]


def test_geo_conversion_shifts_points(api):
    from travel_agent.api.geo import gcj02_to_wgs84
    lat, lng = gcj02_to_wgs84(40.090, 113.300)      # 大同古城附近
    assert abs(lat - 40.090) < 0.01 and abs(lng - 113.300) < 0.01
    assert (lat, lng) != (40.090, 113.300)          # 国内点位一定要偏移，说明转换确实发生了
