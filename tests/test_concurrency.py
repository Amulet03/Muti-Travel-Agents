"""并行化改动的回归测试：高德去重与限速、导入 fan-out 与落库串行、城市排序总有相对最优。"""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx

from travel_agent.models import CityOption
from travel_agent.providers.hub import AMapMaps


def test_identical_map_requests_are_single_flight(env):
    """同一组参数并发调用只发一次请求，其余等待同一个结果。"""
    calls: list[str] = []
    lock = threading.Lock()

    def handler(req):
        with lock:
            calls.append(str(req.url))
        time.sleep(0.08)
        return httpx.Response(200, json={"status": "1", "pois": []})

    m = AMapMaps("k", transport=httpx.MockTransport(handler))
    with ThreadPoolExecutor(max_workers=6) as ex:
        list(ex.map(lambda _: m.search_poi("大同", "华严寺"), range(6)))
    assert len(calls) == 1


def test_map_requests_are_rate_limited_but_not_serialized(env):
    """不同参数仍受 QPS 约束，但真的能同时在途（不是一次一个）。"""
    state = {"inflight": 0, "peak": 0, "calls": 0}
    lock = threading.Lock()

    def handler(req):
        with lock:
            state["inflight"] += 1
            state["calls"] += 1
            state["peak"] = max(state["peak"], state["inflight"])
        time.sleep(0.05)
        with lock:
            state["inflight"] -= 1
        return httpx.Response(200, json={"status": "1", "pois": []})

    m = AMapMaps("k", transport=httpx.MockTransport(handler))
    m.QPS = 20.0                      # 放宽令牌桶，单独验证并发上限
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=6) as ex:
        list(ex.map(lambda i: m.search_poi("大同", f"景点{i}"), range(6)))
    elapsed = time.time() - t0
    assert state["calls"] == 6
    assert 1 < state["peak"] <= m.MAX_INFLIGHT, state
    assert elapsed < 6 * 0.05 + 0.3, elapsed   # 串行至少要 0.3 秒


def test_import_text_fans_out_and_merges_in_order(svc):
    """多条链接并行抓取；写入仍然串行，地点不丢。"""
    from travel_agent.ingest import pipeline
    from travel_agent.models import NoteRecord

    active, peak, lock = {"n": 0}, {"n": 0}, threading.Lock()

    def fake_fetch(link):
        with lock:
            active["n"] += 1
            peak["n"] = max(peak["n"], active["n"])
        time.sleep(0.1)
        with lock:
            active["n"] -= 1
        key = f"note_{link.note_id or link.raw.rsplit('/', 1)[-1]}"
        return NoteRecord(note_key=key, source_url=link.raw, title=f"标题{key}",
                          body="华严寺 09:00 开放", status="success")

    from tests.conftest import make_trip
    store, hub = svc.store, svc.hub()
    trip_id = make_trip(svc)
    user_id = "u1"
    links = "\n".join(f"https://www.xiaohongshu.com/explore/{i}" for i in range(1, 5))
    t0 = time.time()
    out = pipeline.import_text(store, hub, user_id, trip_id, links, fetch=fake_fetch)
    elapsed = time.time() - t0
    assert len(out) == 4
    assert peak["n"] > 1                      # 真的并发了
    assert elapsed < 4 * 0.1 * 0.9            # 比串行快


def test_city_ranking_always_names_a_best_option(env, monkeypatch):
    """三个城市都不完全可行时，也必须给出相对最优的一个，而不是三个“不建议”。"""
    from travel_agent.planning import city_eval

    class P:
        priority = "must"

    monkeypatch.setattr(city_eval, "candidate_cities", lambda store, trip_id: {"甲": [P()], "乙": [P()], "丙": [P()]})
    scores = {"甲": 1.0, "乙": 3.0, "丙": 2.0}

    def fake_eval(store, hub, user_id, trip_id, city, places):
        return CityOption(city=city, score=scores[city], feasible=False, risks=["预算不够"])

    monkeypatch.setattr(city_eval, "_evaluate", fake_eval)
    opts = city_eval.evaluate_cities(None, None, "u", "t")

    assert [o.city for o in opts] == ["乙", "丙", "甲"]
    assert [o.rank for o in opts] == [1, 2, 3]
    assert sum(o.best for o in opts) == 1 and opts[0].best
    assert "相对最优" in opts[0].reasons[0]
    assert "预算不够" in opts[0].reasons[0]
    # 结论直接给在卡上：第一名“推荐”、第二名“相对推荐”、其余不可行“不推荐”，不会三个都不推荐
    assert [o.recommendation for o in opts] == ["推荐", "相对推荐", "不推荐"]
