"""Build a private evaluation seed from a local trip or by matching public names."""
from __future__ import annotations

import argparse
import shutil
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

DT_CITIES = ("大同", "朔州")       # 同一次山西行程（应县木塔等属朔州，仍服务大同语料）
SEED_TRIPS = {"dt": "seed:dt", "sh": "seed:sh"}
DROP = ["trips", "itineraries", "drafts", "requirements", "requirement_events",
        "scheduled_events", "import_log", "extractions", "ocr_results", "call_log"]


def build(src: Path, out: Path, trip_id: str) -> dict:
    out.parent.mkdir(parents=True, exist_ok=True)
    from contextlib import closing
    with closing(sqlite3.connect(src.resolve().as_uri()+"?mode=ro", uri=True)) as origin, closing(sqlite3.connect(out)) as dest:
        origin.backup(dest)
    c = sqlite3.connect(out)
    c.row_factory = sqlite3.Row
    try:
        if not c.execute("SELECT 1 FROM places WHERE trip_id=?", (trip_id,)).fetchone():
            raise ValueError("No places for the selected trip")
        for t in DROP:
            c.execute(f"DELETE FROM {t}")
        # 外部事实：只保留真实来源（高德算路/POI、天气、问道报价）；剔掉演示时注入的模拟事件，
        # 否则“华严寺已闭馆”这种历史演示会污染每一条评测实例。
        c.execute("DELETE FROM facts WHERE key LIKE 'venue_closed:%' OR key LIKE 'weather_override:%' "
                  "OR key LIKE 'booking_cancelled:%' OR json_extract(json,'$.source') LIKE '%模拟注入%'")
        # 只留这次旅行导入的地点，按城市拆成两个语料
        keep = c.execute("SELECT place_id, json_extract(json,'$.city') AS city FROM places WHERE trip_id=?", (trip_id,)).fetchall()
        c.execute("DELETE FROM places WHERE trip_id<>?", (trip_id,))
        for r in keep:
            seed = SEED_TRIPS["dt"] if (r["city"] or "") in DT_CITIES else SEED_TRIPS["sh"]
            c.execute("UPDATE places SET trip_id=? WHERE place_id=?", (seed, r["place_id"]))
        for table in ("users", "notes", "trip_notes"):
            c.execute(f"DELETE FROM {table}")
        c.execute("DELETE FROM facts WHERE key LIKE 'wendao:%'")
        # 老缓存键是 "route:lat,lng,lat,lng,None"（早期没有把出行方式解析进键）。
        # 现在的 DataHub 先用 estimate_route 把方式解析出来再查缓存，老键永远不命中，
        # 每条实例都要重新打一百多次真实算路——既慢又不可复现。这里把键升级成解析后的方式。
        n_fixed = 0
        for r in c.execute("SELECT key FROM facts WHERE key LIKE 'route:%'").fetchall():
            parts = r["key"][6:].split(",")
            if len(parts) != 5 or parts[4] not in ("None", ""):
                continue
            try:
                a, b = (float(parts[0]), float(parts[1])), (float(parts[2]), float(parts[3]))
            except ValueError:
                continue
            from travel_agent.providers.hub import estimate_route
            mode = estimate_route(a, b, None).mode
            new_key = "route:" + ",".join([parts[0], parts[1], parts[2], parts[3], mode])
            c.execute("UPDATE OR IGNORE facts SET key=? WHERE key=?", (new_key, r["key"]))
            n_fixed += 1
        c.commit()
        c.execute("VACUUM")
        stat = {"places": {seed: c.execute("SELECT COUNT(*) FROM places WHERE trip_id=?", (s,)).fetchone()[0]
                           for seed, s in SEED_TRIPS.items()},
                "facts": c.execute("SELECT COUNT(*) FROM facts").fetchone()[0],
                "route_keys_fixed": n_fixed}
    finally:
        c.close()
    return stat


def main() -> None:
    import tempfile
    from evalkit.corpus import materialize
    ap = argparse.ArgumentParser(description=__doc__)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--resolve", action="store_true", help="Look up the public place list using your map account")
    mode.add_argument("--src", type=Path, help="Local application database")
    ap.add_argument("--trip-id")
    ap.add_argument("--out", type=Path, default=ROOT / "private" / "corpus.db")
    args = ap.parse_args()
    if args.src and (not args.trip_id or not args.src.is_file()):
        ap.error("Provide --src and --trip-id for a local import")
    if args.out.exists():
        ap.error("Choose a new path. The output already exists.")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.out.parent) as tmp:
        path = Path(tmp) / "seed.db"
        if args.resolve:
            stats = materialize(path, resolve=True)
            if not stats.get("matched"):
                raise SystemExit("No place matched. Check the map configuration.")
        else:
            stats = build(args.src, path, args.trip_id)
        path.chmod(0o600)
        path.replace(args.out)
        print(args.out, stats)


if __name__ == "__main__":
    main()
