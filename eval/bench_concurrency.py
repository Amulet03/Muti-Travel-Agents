"""并行化效果微基准（离线）。

用固定延迟的 HTTP 替身模拟高德接口，只为比较“串行 vs 受限并发”的调度开销；
延迟是人为设定的，不代表真实高德响应时间。真实调用效果受网络与配额影响。
"""
from __future__ import annotations

import sys
from pathlib import Path
import json

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import os
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor

import httpx

os.environ.setdefault("MAP_PROVIDER", "fixture")
os.environ.setdefault("LLM_PROVIDER", "replay")

from travel_agent.providers.hub import AMapMaps  # noqa: E402

LATENCY = 0.2          # 每次请求的人为延迟（秒）
N_ROUTES = 40


def handler(req: httpx.Request) -> httpx.Response:
    time.sleep(LATENCY)
    return httpx.Response(200, json={"status": "1", "route": {"paths": [{"distance": "900", "duration": "720"}]}})


def pairs(n: int) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    return [((40.0 + i * 0.01, 113.0), (40.0 + i * 0.01, 113.05)) for i in range(n)]


def run(label: str, inflight: int, qps: float, ps) -> dict:
    m = AMapMaps("bench", transport=httpx.MockTransport(handler))
    m.MAX_INFLIGHT = inflight
    m.QPS = qps
    calls = {"n": 0}
    orig = handler

    def counting(req):
        calls["n"] += 1
        return orig(req)

    m._c = httpx.Client(transport=httpx.MockTransport(counting))
    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=inflight) as ex:
        list(ex.map(lambda p: m.route(p[0], p[1]), ps))
    dt = time.perf_counter() - t0
    print(f"{label:<28} 请求 {calls['n']:>3} 次  用时 {dt:6.2f}s")
    return {"label": label, "requests": calls["n"], "seconds": round(dt, 2), "inflight": inflight, "qps": qps}


def main() -> None:
    ps = pairs(N_ROUTES)
    print(f"人为延迟 {LATENCY * 1000:.0f} ms/请求，{N_ROUTES} 段路\n")
    out = [
        run("串行（旧：1.8 次/秒）", 1, 1.8, ps),
        run("受限并发 6 路 / 3 次/秒", 6, 3.0, ps),
    ]
    # 去重：同样的 40 段里只有 8 段不同，其余是重复段
    dup = [ps[i % 8] for i in range(N_ROUTES)]
    out.append(run("受限并发 + 去重（8 段不同）", 6, 3.0, dup))
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as f:
        json.dump({"latency_ms": LATENCY * 1000, "routes": N_ROUTES, "runs": out}, f, ensure_ascii=False, indent=2)
        print("\n结果已写入", f.name)


if __name__ == "__main__":
    main()
