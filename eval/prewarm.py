"""把语料里所有地点两两之间的真实算路预先写进种子库。

目的：评测跑起来时不再现场请求高德——
  - 每条实例的“路上时间”完全一致（可复现，不受网络与配额影响）
  - 不会碰到每日配额上限（一天 72 条实例 × 几十次算路很容易打满）
  - 72 条实例的整体耗时从小时级降到分钟级

用法（换了语料或想刷新缓存时跑一次）：
    .venv/bin/python eval/prewarm.py --corpus dt,sh
    .venv/bin/python eval/prewarm.py --corpus dt --force      # 忽略已有缓存重新算
之后照常 `python eval/run_eval.py --suite full --mode real`。
"""
from __future__ import annotations

import argparse
import itertools
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "eval"))

from evalkit.env import SEED  # noqa: E402

CORPUS_CITIES = {"dt": ("大同", "朔州"), "sh": ("上海",)}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--corpus", default="dt,sh")
    ap.add_argument("--seed", default=str(SEED))
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()

    if not Path(a.seed).is_file() or Path(a.seed).suffix != ".db":
        ap.error("Pass a local .db file using --seed")
    import os
    os.environ["TRAVEL_DATA_DIR"] = str(Path(a.seed).parent)   # 直接写种子库
    from travel_agent.config import get_settings
    get_settings.cache_clear()
    from travel_agent.storage.db import Store
    from travel_agent.providers.hub import DataHub, estimate_route
    from travel_agent.models import Fact

    store = Store(Path(a.seed))
    hub = DataHub(store)
    if not hub.maps.is_real:
        raise SystemExit("没有配置 AMAP_KEY，无法预热真实算路")

    wanted = [c.strip() for c in a.corpus.split(",") if c.strip()]
    coords: list[tuple[float, float]] = []
    for corpus in wanted:
        cities = CORPUS_CITIES.get(corpus, ())
        for p in store.get_places(f"seed:{corpus}"):
            if p.poi and (p.city or "").rstrip("市") in [c.rstrip("市") for c in cities] or (p.poi and corpus == "dt"):
                coords.append((p.poi.lat, p.poi.lng))
    coords = list(dict.fromkeys(coords))
    pairs = list(itertools.combinations(coords, 2))
    print(f"地点 {len(coords)} 个，两两组合 {len(pairs)} 段（每日配额有限，必要时分批跑）", flush=True)

    done = skipped = failed = 0
    t0 = time.time()
    for i, (x, y) in enumerate(pairs, 1):
        a_, b_ = (x, y) if x <= y else (y, x)
        mode = estimate_route(a_, b_, None).mode
        key = "route:" + ",".join(str(v) for v in (round(a_[0], 5), round(a_[1], 5), round(b_[0], 5), round(b_[1], 5), mode))
        f = store.get_fact(key)
        if f and f.is_fresh() and not a.force:
            skipped += 1
            continue
        try:
            tr = hub.route(a_, b_)
            store.put_fact(Fact(key=key, value=tr.model_dump(), source="高德算路（评测预热）", status="confirmed", ttl_hours=168))
            done += 1
        except Exception as e:
            failed += 1
            print(f"  ! {key} 失败：{type(e).__name__}: {e}", flush=True)
            if "OVER_LIMIT" in str(e) or "配额" in str(e):
                print("配额用尽，先停。已算好的部分已落库，明天接着跑（会自动跳过已有缓存）。", flush=True)
                break
        if i % 100 == 0:
            print(f"  {i}/{len(pairs)}  新增 {done} 跳过 {skipped} 失败 {failed}  {time.time()-t0:.0f}s", flush=True)
    print(f"完成：新增 {done}，已有 {skipped}，失败 {failed}，用时 {time.time()-t0:.0f}s")
    print(json.dumps({"seed": str(a.seed), "coords": len(coords), "pairs": len(pairs), "done": done,
                      "skipped": skipped, "failed": failed}, ensure_ascii=False))


if __name__ == "__main__":
    main()
