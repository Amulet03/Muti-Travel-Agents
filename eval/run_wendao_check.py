"""携程问道真实调用：查酒店与最低价 → 导入候选与报价 → 排一次行程。需要 WENDAO_API_KEY 与 AMAP_KEY。

    python eval/run_wendao_check.py
结果写入 results/wendao_check.json（只保存结构化条目，不保存密钥）。
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("TRAVEL_DATA_DIR", str(ROOT / "eval" / "real_samples" / "wendao_data"))

from travel_agent.models import TripParams  # noqa: E402
from travel_agent.service import TripService  # noqa: E402

CITY, IN, OUT = "大同", "2026-12-20", "2026-12-21"


def main() -> None:
    svc = TripService()
    trip = svc.create_trip("wendao_check", TripParams(origin="北京", start_date=IN, end_date=OUT, people=2))
    svc.store.update_trip(trip, city=CITY)
    t0 = time.time()
    print("== 向携程问道查询酒店（古城附近，每晚 600 以内）")
    res = svc.wendao_hotels(trip, area="古城附近", budget=600)
    if not res.get("ok"):
        print("失败：", res.get("error")); return
    for h in res["hotels"]:
        print(f"  {h['name']}｜{h['price']} 元/晚｜{h['distance']}")
    print("原始回答前 300 字：", res["markdown"][:300].replace("\n", " "))
    imported, unmatched = svc.wendao_import_hotels(trip, res["hotels"])
    print("\n== 导入候选：", [(x["name"], x["price"]) for x in imported], "未匹配：", unmatched)
    for h in svc.hotel_candidates(trip):
        print(f"  {h.name}｜评分 {h.rating}｜{h.nightly_price}｜{h.price_status}｜{h.quote_note}")
    # 用两个真实景点排一次，看酒店是否进入行程与预算
    for name, prio in (("云冈石窟", "must"), ("华严寺", "optional")):
        p = svc.add_place(trip, name, CITY, "attraction", prio)
        print("  地点：", name, p.match_status, p.poi.name if p.poi else None)
    out = svc.plan_city(trip, CITY, today="2026-12-11")
    print("\n== 规划：", out["outcome"]["status"])
    if out["pending"]:
        d = svc.store.get_draft(out["outcome"]["draft_id"])["itinerary"]
        print("酒店：", d.hotel.name if d.hotel else None, "|", d.hotel.reason if d.hotel else "")
        print("住宿费用：", d.cost.hotel, "| 总花费：", d.cost.total, "|", "；".join(d.cost.notes))
        for dp in d.days:
            print(f"  {dp.date} 交通 {dp.travel_min} 分钟（{dp.travel_share:.0%}）")
            for x in dp.items:
                print(f"    {x.start}-{x.end} {x.name} {x.cost:.0f}")
    (ROOT / "results").mkdir(exist_ok=True)
    (ROOT / "results" / "wendao_check.json").write_text(json.dumps(
        {"run_at": time.strftime("%Y-%m-%d %H:%M:%S"), "query": res["query"], "hotels": res["hotels"], "imported": imported,
         "unmatched": unmatched, "markdown": res["markdown"], "elapsed_s": round(time.time() - t0, 1)},
        ensure_ascii=False, indent=1), encoding="utf-8")
    print("\n耗时", round(time.time() - t0, 1), "秒")


if __name__ == "__main__":
    main()
