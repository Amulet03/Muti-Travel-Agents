"""携程问道（workbuddy 合作版）：按入住日期查询酒店与最低价。

接口来自官方文档（腾讯云开发者社区 2660097）与公开技能实现：
POST https://externalcallback.ctrip.com/skills/api/crew/workbuddy/searchInfo
body: {"inputs": {"token": <API Token>, "query": <自然语言问题>}}
返回 JSON 的 result 字段是 Markdown。这里负责调用、缓存与把 Markdown 解析成结构化条目。

注意：返回的是携程的“最低价/起步价”，是查询时的实时结果，不等于某一房型的确定价格；
界面上标为“携程问道（最低价）”，下单前仍需到携程确认。结果里可能带推广链接（allianceid），
只作为“去携程查看”的入口展示。
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import date
from typing import Optional

import httpx

from travel_agent.models import Fact
from travel_agent.storage.db import Store

log = logging.getLogger(__name__)
BASE = "https://externalcallback.ctrip.com/skills/api/crew/workbuddy/searchInfo"

PRICE_PATTERNS = [
    re.compile(r"(?:最低价|参考起步价|起步价|起价|价格)[^\d\n]{0,8}?约?\s*(\d+(?:\.\d+)?)\s*元"),
    re.compile(r"约\s*(\d+(?:\.\d+)?)\s*元\s*[/每]\s*晚"),
    re.compile(r"(\d+(?:\.\d+)?)\s*元\s*[/每]\s*晚"),
    re.compile(r"(\d+(?:\.\d+)?)\s*元\s*起"),
]
DIST_RE = re.compile(r"(?:步行|距离|距)[^\n]{0,8}?(\d+)\s*分钟[^\n]{0,12}?(\d+)?\s*米?")
URL_RE = re.compile(r"https://m\.ctrip\.com/webapp/hotels/detail[^\s)>]+")
HEAD_RE = re.compile(r"^###\s+(.+?)\s*$", re.M)


@dataclass
class WendaoHotel:
    name: str
    price: Optional[float] = None
    price_note: str = ""
    distance: str = ""
    url: str = ""
    hotel_id: str = ""
    raw: str = field(default="", repr=False)

    @property
    def clean_name(self) -> str:
        """去掉“（强烈推荐）”“(首选)”这类推荐标记，保留分店括号。"""
        n = self.name.strip().strip("<>《》").replace("<", "").replace(">", "").strip()
        return re.sub(r"[（(](?:强烈推荐|推荐|首选|精选|必住)[）)]\s*$", "", n).strip()


def _price(text: str) -> tuple[Optional[float], str]:
    for pat in PRICE_PATTERNS:
        m = pat.search(text)
        if m:
            try:
                v = float(m.group(1))
            except ValueError:
                continue
            if 30 <= v <= 20000:
                tail = text[m.start():m.start() + 30].replace("\n", " ")
                return v, tail
    return None, ""


def parse_hotels(md: str) -> list[WendaoHotel]:
    """把问道返回的 Markdown 拆成酒店条目。没有 ### 小标题时（单店问答），整段当成一条。"""
    md = md or ""
    heads = list(HEAD_RE.finditer(md))
    out: list[WendaoHotel] = []
    for i, h in enumerate(heads):
        end = heads[i + 1].start() if i + 1 < len(heads) else len(md)
        block = md[h.start():end]
        name = h.group(1).strip().strip("<>《》")
        price, note = _price(block)
        m = DIST_RE.search(block)
        distance = f"{m.group(1)} 分钟" + (f"（{m.group(2)} 米）" if m.group(1) and m.group(2) else "") if m else ""
        u = URL_RE.search(block)
        hid = ""
        if u:
            hm = re.search(r"hotelid=(\d+)", u.group(0))
            hid = hm.group(1) if hm else ""
        out.append(WendaoHotel(name=name, price=price, price_note=note, distance=distance,
                               url=u.group(0) if u else "", hotel_id=hid, raw=block[:600]))
    if not out and md.strip():
        price, note = _price(md)
        u = URL_RE.search(md)
        first = md.strip().split("\n", 1)[0][:40]
        out.append(WendaoHotel(name=first, price=price, price_note=note, url=u.group(0) if u else "", raw=md[:600]))
    return out


class WendaoClient:
    def __init__(self, api_key: str, store: Store, transport: Optional[httpx.BaseTransport] = None, trace_id: str = "", timeout: float = 60.0):
        self.api_key = (api_key or "").strip()
        self.store = store
        self.trace_id = trace_id
        self._c = httpx.Client(timeout=timeout, transport=transport, trust_env=transport is None and bool(self.api_key))

    def query(self, text: str, ttl_hours: float = 6.0) -> str:
        if not self.api_key:
            raise RuntimeError("未配置 WENDAO_API_KEY")
        key = "wendao:" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:24]
        f = self.store.get_fact(key)
        if f and f.is_fresh() and isinstance(f.value, dict) and f.value.get("result"):
            return f.value["result"]
        t0 = time.time()
        try:
            r = self._c.post(BASE, json={"inputs": {"token": self.api_key, "query": text}})
            r.raise_for_status()
            data = r.json()
        except (httpx.HTTPError, ValueError) as e:
            self.store.log_call(self.trace_id, "tool", "wendao.query", False, time.time() - t0, detail=f"{type(e).__name__}: {e}"[:200])
            raise RuntimeError(f"携程问道请求失败：{type(e).__name__}: {e}") from e
        if data.get("error"):
            self.store.log_call(self.trace_id, "tool", "wendao.query", False, time.time() - t0, detail=str(data["error"])[:200])
            raise RuntimeError(f"携程问道返回错误：{data['error']}")
        res = data.get("result") or ""
        if isinstance(res, dict):
            res = res.get("content") or json.dumps(res, ensure_ascii=False)
        self.store.log_call(self.trace_id, "tool", "wendao.query", True, time.time() - t0, detail=text[:80])
        self.store.put_fact(Fact(key=key, value={"query": text, "result": res, "at": date.today().isoformat()},
                                 source="携程问道", status="confirmed", ttl_hours=ttl_hours))
        return res

    # ---------------------------------------------------------------- 业务封装
    def search_hotels(self, city: str, checkin: str, checkout: str, people: int = 2, budget: Optional[float] = None,
                      area: str = "", limit: int = 8) -> tuple[list[WendaoHotel], str, str]:
        parts = [f"{city}{(' ' + area) if area else ''}的酒店", f"{checkin} 入住、{checkout} 离店", f"{people} 人"]
        if budget:
            parts.append(f"每晚 {budget:.0f} 元以内")
        parts.append("请给出几家可选酒店的名称、最低价和位置，并附预订链接")
        q = "，".join(parts)
        md = self.query(q)
        return parse_hotels(md)[:limit], md, q

    def quote_hotel(self, city: str, hotel: str, checkin: str, checkout: str, people: int = 2) -> tuple[Optional[float], str, str]:
        q = f"{city}{hotel}，{checkin} 入住、{checkout} 离店，{people} 人，一晚最低多少钱？"
        md = self.query(q, ttl_hours=3)
        hs = parse_hotels(md)
        price = next((h.price for h in hs if h.price), None)
        if price is None:
            price, _ = _price(md)
        return price, md, q
