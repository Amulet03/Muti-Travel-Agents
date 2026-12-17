"""Feedback：把用户的自然语言反馈转成对要求账本的明确变更（ChangeOp 列表）。

两条路径，输出结构相同：
- 大模型解析（配置了真实模型时）：提示词给出当前有效要求和日期上下文，输出经 Pydantic 校验。
- 规则解析（无模型时的后备，也用于离线测试）：覆盖常见说法，解析不了的句子不猜，
  记为“其他要求（软）”并提示用户。界面会标明当前用的是哪条路径。

合并由 Ledger 的程序逻辑完成；这里只负责“理解”。
"""
from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Optional

from travel_agent.prompts import read_prompt
from travel_agent.llm.client import LLMOutputError, LLMUnavailable, get_llm, structured_call
from travel_agent.memory.requirements import describe
from travel_agent.models import ChangeOp, FeedbackParse, Requirement

LONG_TERM_WORDS = ("以后", "今后", "一直", "从来", "每次", "长期", "永远", "向来", "平时都", "任何时候")
CN_NUM = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}

SYSTEM_PROMPT = read_prompt("feedback_parser")
ITINERARY_DIGEST_HINT = """下面是当前行程（只用于理解“第一天的活动”“把九龙壁换到第二天”里指的是什么，不要照抄成要求）："""


def itinerary_digest(itinerary) -> str:
    """把当前行程压成“日期: 时刻 名称；…”的几行，给解析器理解“第一天的活动”指什么。"""
    if itinerary is None:
        return ""
    lines = []
    for day in itinerary.days:
        items = [f"{it.start} {it.name}" for it in day.items if it.kind in ("visit", "meal") and it.place_id]
        lines.append(f"- {day.date}: " + ("；".join(items) if items else "（没有活动）"))
    return "\n".join(lines)


def parse_with_llm(text: str, today: str, trip_dates: list[str], active: list[Requirement], trace_id: str = "",
                   itinerary=None) -> FeedbackParse:
    ctx = "\n".join(f"- {r.req_id}: {describe(r)} params={r.params}" for r in active) or "（无）"
    dig = itinerary_digest(itinerary)
    user = (f"今天（目的地当地日期）：{today}\n本次旅行日期：{', '.join(trip_dates) or '未定'}\n当前有效要求：\n{ctx}\n\n"
            + (f"{ITINERARY_DIGEST_HINT}\n{dig}\n\n" if dig else "")
            + f"<user_message>\n{text}\n</user_message>")
    return structured_call("parse_feedback", SYSTEM_PROMPT, user, FeedbackParse, trace_id=trace_id)


# --------------------------------------------------------------------------- 规则解析
def _resolve_date(clause: str, today: str, trip_dates: list[str]) -> Optional[str]:
    d0 = date.fromisoformat(today)
    for words, delta in ((("大后天",), 3), (("后天",), 2), (("明天", "明晚", "明早", "明日"), 1), (("今天", "今晚", "今早", "今日", "现在"), 0)):
        if any(w in clause for w in words):
            return (d0 + timedelta(days=delta)).isoformat()
    m = re.search(r"第\s*([一二两三四五六七八九十\d]+)\s*[天晚]|[Dd]ay\s*(\d+)", clause)
    if m and trip_dates:
        raw = m.group(1) or m.group(2)
        n = int(raw) if raw.isdigit() else CN_NUM.get(raw, 0)
        if 1 <= n <= len(trip_dates):
            return trip_dates[n - 1]
    m = re.search(r"(\d{1,2})月(\d{1,2})[日号]", clause)
    if m:
        cand = date(d0.year, int(m.group(1)), int(m.group(2)))
        return (cand if cand >= d0 - timedelta(days=30) else cand.replace(year=d0.year + 1)).isoformat()
    return None


def _resolve_part(clause: str) -> Optional[str]:
    for words, part in ((("上午", "早上", "今早", "明早"), "morning"), (("下午", "午后"), "afternoon"), (("晚上", "今晚", "明晚", "傍晚"), "evening")):
        if any(w in clause for w in words):
            return part
    return None


def _time(clause: str) -> Optional[str]:
    m = re.search(r"(\d{1,2})\s*[:：点时]\s*(\d{1,2}|半)?", clause)
    if not m:
        return None
    h = int(m.group(1))
    mm = 30 if m.group(2) == "半" else int(m.group(2) or 0)
    if ("下午" in clause or "晚上" in clause or "傍晚" in clause) and h < 12:
        h += 12
    return f"{h:02d}:{mm:02d}" if 0 <= h < 24 and 0 <= mm < 60 else None


def _num(clause: str) -> Optional[float]:
    m = re.search(r"(\d+(?:\.\d+)?)\s*(千|k|K|万)?", clause)
    if not m:
        return None
    return float(m.group(1)) * {"千": 1000, "k": 1000, "K": 1000, "万": 10000, None: 1}[m.group(2)]


def _fill_count(clause: str) -> Optional[int]:
    """“再加一个/多安排两个”→ 数量；没说就返回 None（能排几个排几个）。"""
    m = re.search(r"(\d+)\s*个", clause)
    if m and 0 < int(m.group(1)) <= 6:
        return int(m.group(1))
    for words, n in ((("三个", "仨"), 3), (("两个", "俩"), 2), (("一个",), 1)):
        if any(w in clause for w in words):
            return n
    return None


def parse_with_rules(text: str, today: str, trip_dates: list[str], active: list[Requirement],
                     place_names: Optional[list[str]] = None) -> FeedbackParse:
    place_names = sorted(place_names or [], key=len, reverse=True)
    ops: list[ChangeOp] = []
    unparsed: list[str] = []
    clarify: Optional[str] = None
    topic: Optional[str] = None
    long_term_sentence = any(w in text for w in LONG_TERM_WORDS)
    DAY = r"([一二两三四五六七八九十\d]+)"
    GENERIC = ("景点", "地点", "地方", "活动", "安排", "内容", "项目", "餐厅", "饭店", "酒店", "住宿", "行程", "时间", "玩", "逛")

    def day_of(raw: str) -> Optional[str]:
        n = int(raw) if raw.isdigit() else CN_NUM.get(raw, 0)
        return trip_dates[n - 1] if 1 <= n <= len(trip_dates) else None

    def add(op: str, kind: str, content: str, params: dict | None = None, scope: str = "trip", d: Optional[str] = None,
            part: Optional[str] = None, strength: str = "hard", cand: bool = False) -> None:
        new = ChangeOp(op=op, kind=kind, content=content, params=params or {}, scope=scope, scope_date=d, scope_part=part,  # type: ignore[arg-type]
                       strength=strength, long_term_candidate=cand)  # type: ignore[arg-type]
        if not any(o.op == new.op and o.kind == new.kind and o.scope == new.scope and o.scope_date == new.scope_date
                   and o.scope_part == new.scope_part and o.params == new.params for o in ops):
            ops.append(new)

    def find_place(c: str) -> Optional[str]:
        return next((n for n in place_names if n and n in c), None)

    clauses = [c.strip() for c in re.split(r"[，,。；;！!？?\n]|但是|不过|然后|另外", text) if c.strip()]
    for c in clauses:
        d, part = _resolve_date(c, today, trip_dates), _resolve_part(c)
        lt = any(w in c for w in LONG_TERM_WORDS)

        # ---- 撤销
        if re.search(r"取消|撤销|作废|不用了|算了|恢复|不需要.*(例外|放宽)|还是按原来", c):
            if re.search(r"酒店|住宿|房价|房费|例外|放宽", c) and not re.search(r"室内|少走|预算", c):
                kinds = ["hotel_price_max"] if re.search(r"酒店|住宿|房价|房费", c) or topic == "hotel" else []
                if not kinds:  # “取消今晚的例外”：撤销那一天的全部单日例外
                    day_reqs = [r for r in active if r.scope in ("day", "segment") and (d is None or r.scope_date == d)]
                    for r in day_reqs:
                        ops.append(ChangeOp(op="revoke", kind=r.kind, content=f"撤销单日例外：{r.content}", scope="day",
                                            scope_date=r.scope_date, target_req_id=r.req_id))
                    if not day_reqs:
                        unparsed.append(c)
                else:
                    add("revoke", "hotel_price_max", f"撤销酒店价格的单日例外：{c}", scope="day", d=d)
                continue
            if "室内" in c:
                add("revoke", "indoor_only", f"撤销室内要求：{c}", scope="day", d=d); continue
            if re.search(r"少走|累|轻松", c):
                add("revoke", "pace_relaxed", f"撤销少走要求：{c}", scope="day", d=d); continue
            if re.search(r"步行|公里", c):
                add("revoke", "walking_limit_km", f"撤销步行上限：{c}", params={"any_scope": True}); continue
            if "预算" in c:
                add("revoke", "budget_total", f"撤销总预算：{c}", params={"any_scope": True}); continue

        # ---- 路程/交通上限
        if re.search(r"取消|撤销|不用|删掉", c) and re.search(r"路上|路程|交通时间|车程", c):
            add("revoke", "travel_limit", f"撤销路程上限：{c}", params={"any_scope": True}); continue
        m = re.search(r"(单程|每段|路上|车程|交通|通勤|在路上)[^\d]{0,10}(\d+(?:\.\d+)?)\s*(小时|钟头|分钟|分|h|min)", c)
        if m:
            n = float(m.group(2))
            mins = int(round(n * 60)) if m.group(3) in ("小时", "钟头", "h") else int(round(n))
            if not (5 <= mins <= 24 * 60):
                unparsed.append(c); continue
            if re.search(r"每天|每日|一天|全天", c):
                add("add", "travel_limit", c, {"max_daily_travel_min": mins})
            else:
                add("add", "travel_limit", c, {"max_leg_min": mins})
            topic = "travel"; continue

        # ---- 饮食
        m = re.search(r"(?:不吃|不能吃|吃不了|忌口?|别给我[安排推荐]*)([^\s的了，。]{1,6})|([^\s，。]{1,6})过敏", c)
        if m:
            item = (m.group(1) or m.group(2)).strip("的了啊呀")
            item = {"辣的": "辣", "辣椒": "辣"}.get(item, item)
            topic = "diet"
            if lt:
                add("add", "diet_avoid", c, {"items": [item]}, scope="long_term")
            else:
                add("add", "diet_avoid", c, {"items": [item]}, scope="trip", cand=True)
            continue
        m = re.search(r"(?:可以|能)吃([^\s的了，。]{1,4})了", c)
        if m:
            add("revoke", "diet_avoid", c, {"items": [m.group(1)], "any_scope": True}); continue

        # ---- 酒店价格
        n = _num(c)
        if re.search(r"酒店|住宿|房价|房费|每晚", c) and n is not None:
            topic = "hotel"
            if d and not re.search(r"每晚|每天", c):
                add("override_day", "hotel_price_max", c, {"amount": n}, scope="day", d=d)
            else:
                add("add", "hotel_price_max", c, {"amount": n}, scope="long_term" if lt else "trip")
            continue
        if topic == "hotel" and n is not None and d and re.search(r"可以|放宽|最多|不超过|以内|到", c):
            add("override_day", "hotel_price_max", c, {"amount": n}, scope="day", d=d); continue

        # ---- 总预算
        if re.search(r"预算|总共|一共|总花费", c) and n is not None:
            topic = "budget"
            add("add", "budget_total", c, {"amount": n}, scope="trip"); continue

        # ---- 步行上限（用户给了数字才记数字）
        m = re.search(r"(?:走|步行)[^\d]{0,8}(\d+(?:\.\d+)?)\s*(?:公里|km|千米)", c)
        if m:
            km = float(m.group(1))
            if d and not re.search(r"每天", c):
                add("override_day", "walking_limit_km", c, {"km": km}, scope="day", d=d)
            else:
                add("add", "walking_limit_km", c, {"km": km}, scope="long_term" if lt else "trip")
            topic = "walk"; continue

        # ---- 少走 / 累了（不凭空设定公里数）
        if re.search(r"累|少走|走不动|轻松[一点些]|歇一?歇|慢[一点些]|腿疼|脚疼", c):
            topic = "pace"
            if lt or (long_term_sentence and not d):
                add("add", "pace_relaxed", c, scope="long_term")
            else:
                add("override_day", "pace_relaxed", c, scope="day", d=d or today)
            continue

        # ---- 整天平移：“把第一天的活动/安排都换到第二天”
        m = re.search(r"把\s*第?\s*" + DAY + r"\s*[天日]\s*的?\s*(?:活动|安排|行程|内容|景点|计划|项目)(?:都|全部|整体|一起)?\s*"
                      r"(?:换|移|挪|改|调)\s*(?:到|去|至)?\s*第?\s*" + DAY, c)
        if m:
            src, dst = day_of(m.group(1)), day_of(m.group(2))
            if src and dst and src != dst:
                add("add", "day_shift", c, {"from_date": src}, scope="day", d=dst)
                continue

        # ---- 指定地点放到某天：“把九龙壁换到第二天”“九龙壁挪到第二天”
        m = re.search(r"(?:换|移|挪|放|改|调|安排|加)\s*(?:到|去|至|进)\s*第?\s*" + DAY, c)
        if m:
            dst = day_of(m.group(1))
            name = find_place(c)
            if dst and name:
                add("add", "place_on", c, {"name": name}, scope="day", d=dst)
                continue

        # ---- “第二天去善化寺”：某天要去某个具体地点 → 只放那天
        m = re.search(r"第?\s*" + DAY + r"\s*[天日]?\s*(?:去|逛|玩|转转|安排)\s*(.+)$", c)
        if m:
            dst = day_of(m.group(1))
            rest = m.group(2).strip(" 了呀吧啊哦。.!！")
            name = find_place(rest) or (rest if 2 <= len(rest) <= 12 and rest not in GENERIC else None)
            if dst and name:
                add("add", "place_on", c, {"name": name}, scope="day", d=dst)
                continue

        # ---- 加一个具体地点（可能还不在收藏里）：“加个法华寺”“加上善化寺”
        m = re.search(r"(?:再|多)?(?:添加|增加|加|添)(上|个|一个|进)?\s*([^\s，,。.；;！!？?]{2,12})", c)
        if m:
            marker, name = m.group(1), m.group(2).strip(" 了呀吧啊哦。.!！")
            # 没有“个/上/一个”这类宾语标记时（“再加点好吃的”），只认收藏里已有的地名，避免把“点好吃的”当地点
            known = name in place_names or bool(find_place(name))
            if name and name not in GENERIC and (marker or known):
                if d:
                    add("add", "place_on", c, {"name": name}, scope="day", d=d)
                else:
                    add("add", "must_visit", c, {"name": name}, scope="trip")
                continue

        # ---- 太空 / 想多安排（把当天尽量排满）
        if re.search(r"太闲|太空|空档|加点|加些|再增加|再安排|再加|加一个|加个|多安排|多排|多逛|充实|紧凑|安排满|排满|多去几个|加几个|多来个", c):
            topic = "fill"
            cnt = _fill_count(c)
            params = {"count": cnt} if cnt else None
            if d:
                add("override_day", "pace_full", c, params, scope="day", d=d)
            elif not any(o.kind == "pace_full" for o in ops):     # 同一句话里已经按单日记了，就不要再多记一条全程的
                add("add", "pace_full", c, params, scope="long_term" if lt else "trip")
            continue

        # ---- 室内
        if "室内" in c:
            if not d:
                clarify = "想把哪一天（上午/下午/全天）换成室内活动？"
                continue
            add("override_day", "indoor_only", c, scope="segment" if part else "day", d=d, part=part); continue

        # ---- 返程 / 到达 / 出发与结束时间
        t = _time(c)
        if t and re.search(r"返程|回程|回去|回北京|回上海|返回.*的?[车票机]|车票|高铁|火车|航班|飞机", c) and not re.search(r"到达|抵达|到.*站", c):
            add("add", "return_by", c, {"time": t}, scope="trip"); continue
        if t and re.search(r"到达|抵达|才能到|才到|才(能)?到站|来得晚", c):
            add("add", "arrive_at", c, {"time": t}, scope="trip"); continue
        if t and re.search(r"出发|起床|出门", c):
            add("override_day" if d else "add", "day_start_after", c, {"time": t}, scope="day" if d else "trip", d=d); continue
        if re.search(r"晚点出发|晚些出发|睡个?懒觉|晚起", c):
            add("override_day" if d else "add", "day_start_after", c, {"time": "10:00"}, scope="day" if d else "trip", d=d, strength="soft"); continue
        if t and re.search(r"回酒店|结束|收工", c):
            add("override_day" if d else "add", "day_end_before", c, {"time": t}, scope="day" if d else "trip", d=d); continue

        # ---- 复穿意愿
        if "复穿" in c or "重复穿" in c:
            add("add", "rewear_ok", c, {"ok": not re.search(r"不(想|愿意|能|要|接受)", c)}, scope="trip"); continue

        # ---- 不去 / 必去
        name = find_place(c)
        if name and re.search(r"不去|不想去|去掉|删掉|别去|取消|不要", c):
            add("add", "avoid_place", c, {"name": name}, scope="trip"); continue
        if name and re.search(r"一定要|必去|必须去|想去|加上|安排上|要去", c):
            add("add", "must_visit", c, {"name": name}, scope="trip"); continue

        unparsed.append(c)

    for c in unparsed:
        ops.append(ChangeOp(op="add", kind="other", content=c, params={"text": c}, scope="trip", strength="soft", explicit=True))
    summary = "规则解析"
    if unparsed:
        summary += f"；有 {len(unparsed)} 句未能结构化，已原样记为“其他要求”（不参与程序校验）：{'；'.join(unparsed)}"
    return FeedbackParse(ops=ops, clarification=clarify, summary=summary)


def parse_feedback(text: str, today: str, trip_dates: list[str], active: list[Requirement],
                   place_names: Optional[list[str]] = None, trace_id: str = "",
                   itinerary=None) -> tuple[FeedbackParse, str]:
    """返回 (解析结果, 使用的路径说明)。itinerary 用来理解“第一天的活动”这类指代。"""
    if get_llm().is_real:
        try:
            fp = parse_with_llm(text, today, trip_dates, active, trace_id, itinerary=itinerary)
            if not fp.ops and not fp.clarification:      # 模型没解析出可执行的变化时，用规则兜一次
                rp = parse_with_rules(text, today, trip_dates, active, place_names)
                if rp.ops:
                    return rp, "规则解析（大模型没有给出可执行的变化，规则补上）"
            return fp, f"大模型解析（{get_llm().name}）"
        except (LLMUnavailable, LLMOutputError) as e:
            fp = parse_with_rules(text, today, trip_dates, active, place_names)
            return fp, f"规则解析（大模型解析失败后的后备：{type(e).__name__}）"
    return parse_with_rules(text, today, trip_dates, active, place_names), "规则解析（未配置真实大模型）"
