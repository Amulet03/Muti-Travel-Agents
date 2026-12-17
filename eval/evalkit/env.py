"""Each task uses a temporary database and independent workflow checkpoints."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
from contextlib import closing
import tempfile
from pathlib import Path
from typing import Any, Optional

from .corpus import PUBLIC, materialize

SEED = Path(os.environ.get("MULTITRAVEL_SEED", PUBLIC)).expanduser().resolve()


def _reset_modules() -> None:
    """清掉按路径缓存的单例（配置、Store），让下一次 get_settings() 重新读环境变量。"""
    from travel_agent import config
    from travel_agent.storage import db

    config.get_settings.cache_clear()
    db._store = None


def use_mode(provider: str) -> dict[str, str]:
    """provider: real | fixture | replay。real 用 .env 里的真实密钥（大模型/高德/天气）。"""
    if provider == "fixture":
        os.environ.update({"MAP_PROVIDER": "fixture", "WEATHER_PROVIDER": "fixture", "LLM_PROVIDER": "replay",
                           "LLM_API_KEY": "", "AMAP_KEY": "", "WENDAO_API_KEY": "", "XHS_COOKIE": "",
                           "LLM_RECORD_REPLAY": "0"})
    elif provider == "replay":
        os.environ.update({"LLM_PROVIDER": "replay", "LLM_API_KEY": ""})
    else:
        from travel_agent.config import get_settings
        get_settings.cache_clear()
        cfg = get_settings()
        if not cfg.llm_is_real or not cfg.map_is_real:
            raise SystemExit("Real mode requires configured LLM and map providers. See docs/evaluation.md.")
        if SEED == PUBLIC or not SEED.is_file():
            raise SystemExit("Set MULTITRAVEL_SEED to a local SQLite seed. See docs/evaluation.md.")
    return {"MAP_PROVIDER": os.environ.get("MAP_PROVIDER", "(未设置，按密钥决定)"),
            "WEATHER_PROVIDER": os.environ.get("WEATHER_PROVIDER", "(未设置，按密钥决定)"),
            "LLM_PROVIDER": os.environ.get("LLM_PROVIDER", "(未设置，按密钥决定)")}


class Sandbox:
    """一条实例的运行环境。用 with 保证结束时清掉临时目录（keep=True 时保留以便复查）。"""

    def __init__(self, seed: Optional[Path] = None, keep: bool = False):
        self.seed = seed or SEED
        self.keep = keep
        self.dir = Path(tempfile.mkdtemp(prefix="ta_eval_"))
        self.user = "eval_user"

    def __enter__(self) -> "Sandbox":
        if not self.seed.exists():
            raise SystemExit(f"没有种子库：{self.seed}；先运行 python eval/seed.py")
        target = self.dir / "travel.db"
        if self.seed == PUBLIC:
            materialize(target)
        else:
            shutil.copyfile(self.seed, target)
            # Historic seed snapshots may contain unrelated service calls.
            with closing(sqlite3.connect(target)) as conn, conn:
                conn.execute("DELETE FROM call_log")
        os.environ["TRAVEL_DATA_DIR"] = str(self.dir)
        _reset_modules()
        from travel_agent.service import TripService

        self.svc = TripService()
        return self

    def __exit__(self, *exc) -> None:
        from travel_agent import config
        from travel_agent.storage import db

        try:
            self.svc.checkpointer.conn.close()  # type: ignore[attr-defined]
        except Exception:
            pass
        config.get_settings.cache_clear()
        db._store = None
        os.environ.pop("TRAVEL_DATA_DIR", None)
        if not self.keep and not exc[0]:
            shutil.rmtree(self.dir, ignore_errors=True)

    # ------------------------------------------------------------ 便捷
    def new_trip(self, corpus: str, params: dict[str, Any], picks: dict[str, Any], trip_id: Optional[str] = None) -> str:
        """新建旅行，把种子库里该语料的地点“挂”过来，并按 picks 设定必去/可选/不去。"""
        from travel_agent.models import TripParams

        svc = self.svc
        trip = svc.create_trip(self.user, TripParams(**params), trip_id=trip_id)
        self.svc.store._x("UPDATE places SET trip_id=? WHERE trip_id=?", (trip, f"seed:{corpus}"))
        self.svc.store._x("INSERT OR IGNORE INTO trip_notes(trip_id, note_key) SELECT ?, note_key FROM trip_notes WHERE trip_id=?",
                          (trip, f"seed:{corpus}"))
        self._apply_picks(trip, picks)
        return trip

    def _apply_picks(self, trip: str, picks: dict[str, Any]) -> None:
        svc = self.svc
        must = set(picks.get("must", []))
        optional = set(picks.get("optional", []))
        skip = set(picks.get("skip", []))
        for p in svc.places(trip):
            if p.name in must:
                pr = "must"
            elif p.name in optional:
                pr = "optional"
            elif p.name in skip:
                pr = "skip"
            elif p.category == "hotel":
                pr = "unset"          # 酒店由排程自动挑，不当作“景点意愿”
            else:
                pr = "unset"
            svc.set_priority(p.place_id, pr)
            if p.match_status == "ambiguous" and p.poi_candidates:
                svc.select_branch(p.place_id, p.poi_candidates[0].poi_id)   # 固定选第一候选，保证可复现

    # ------------------------------------------------------------ 记录
    def snapshot(self, trip: str) -> dict[str, Any]:
        """当前正式行程 + 待确认草案 + 要求账本，供检查器与报告使用。"""
        svc = self.svc
        it = svc.itinerary(trip)
        pend = svc.pending(trip)
        draft = None
        if pend and pend.get("kind") == "confirm_plan" and pend.get("draft_id"):
            d = svc.store.get_draft(pend["draft_id"])
            if d:
                draft = d["itinerary"]
        reqs = [{"kind": r.kind, "content": r.content, "params": r.params, "scope": r.scope, "scope_date": r.scope_date,
                 "strength": r.strength} for r in svc.ledger(trip).active()]
        return {"itinerary": it.model_dump() if it else None, "draft": draft.model_dump() if draft else None, "pending": pend,
                "requirements": reqs, "places": [{"place_id": p.place_id, "name": p.name, "city": p.city, "category": p.category,
                                                  "priority": p.priority, "matched": p.match_status in ("matched", "user_selected")}
                                                 for p in svc.places(trip)]}

    def dump(self, name: str, obj: Any) -> None:
        (self.dir / f"{name}.json").write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
