"""Create an isolated evaluation corpus from the public list of places."""
from __future__ import annotations

import json
from pathlib import Path

PUBLIC = Path(__file__).resolve().parents[1] / "seeds" / "places.json"
CENTERS = {"大同": (40.09, 113.30), "朔州": (39.55, 112.43), "上海": (31.23, 121.47)}


def materialize(path: Path, *, resolve: bool = False) -> dict[str, int]:
    """Use synthetic locations offline. Live lookup never falls back to synthetic points."""
    from travel_agent.ingest.places import match_place
    from travel_agent.models import CandidatePlace, POI
    from travel_agent.providers.hub import DataHub, load_fixture
    from travel_agent.storage.db import Store

    store = Store(path)
    hub = DataHub(store) if resolve else None
    if hub and not hub.maps.is_real:
        raise SystemExit("Set MAP_PROVIDER=amap and AMAP_KEY for --resolve.")
    demo = {(city, p["name"]): p for city, info in load_fixture()["cities"].items()
            for p in info["pois"]}
    counts = {}
    for i, entry in enumerate(json.loads(PUBLIC.read_text(encoding="utf-8"))):
        group = entry.pop("corpus")
        p = CandidatePlace(place_id=f"sample_{i:03}", **entry)
        if resolve:
            p = match_place(p, hub)
        else:
            # Reuse bundled demonstration points. Lay out other names on a fixed grid.
            ref = demo.get((p.city, p.name), {})
            lat, lng = CENTERS[p.city]
            p.poi = POI(poi_id=ref.get("poi_id", f"fixture_{i:03}"), name=p.name,
                        lat=ref.get("lat", round(lat + (i % 11 - 5) * .007, 6)),
                        lng=ref.get("lng", round(lng + (i // 11 - 5) * .008, 6)),
                        city=p.city, provider="fixture", type=p.category)
            p.match_status = "matched"
        store.save_place("seed:" + group, p)
        counts[p.match_status] = counts.get(p.match_status, 0) + 1
    return counts
