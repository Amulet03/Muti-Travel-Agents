"""跨日负载均衡：把过载日的地点搬到空闲日，或两两交换、日内换序。

目标（越小越好）：

    J = w1·总路上时间 + w2·大空档惩罚 + w3·负载方差 + w4·改动成本 − w5·偏好满足

- 负载率 L_d =（活动时长 + 必要通勤）/ 当天可用时长（第一项开始到最后一项结束）。
- 大空档 = 空档超过 GRACE_GAP_MIN 的部分：半天以内的等待不算问题。
- 只做有界搜索（次数上限 + 评估次数上限），并明确区分“受硬条件限制没有可行改动”与
  “搜索预算内没找到更好方案”。
- 不允许通过删除安排、拉长停留时间来“改善”指标：片子里的活动数量只会不变或增加。
"""
from __future__ import annotations

import statistics
from typing import Optional

from travel_agent.planning.common import PlanContext, Stop, fmt
from travel_agent.planning.scheduler import DayFrame, simulate

GRACE_GAP_MIN = 45          # 半天以内的空档不算“大空档”
W_TRAVEL = 1.0
W_GAP = 0.9
W_VAR = 120.0               # 负载标准差（0~0.5）× 120 ≈ 0~60
W_CHANGE = 15.0             # 每搬动一个地点的代价
W_PREF = 20.0               # 离开/回到用户偏好日期的加减分
MAX_MOVES = 6
MAX_EVALS = 500


def day_metrics(sim, available: int = 0) -> dict:
    """可用时长优先用当天的窗口（起床/到达 → 回酒店/返程），没有窗口时退回首尾跨度。"""
    if not sim.ok:
        return {"span": 0, "active": 0, "commute": 0, "idle": 0, "load": 0.0, "travel": 0, "stops": 0}
    active = sum(max(0, leg.end - leg.start) for leg in sim.legs)
    commute = sum(leg.transit.minutes for leg in sim.legs)
    span = max(available, (sim.legs[-1].end - sim.legs[0].start) if sim.legs else 0, 1)
    idle = max(0, span - active - commute)
    stops = sum(1 for leg in sim.legs if not leg.stop.placeholder and leg.stop.category != "hotel")
    return {"span": span, "active": active, "commute": commute, "idle": idle,
            "load": round(min(1.0, (active + commute) / span), 4), "travel": sim.travel_min, "stops": stops}


def itinerary_metrics(ctx: PlanContext, frames: dict[str, DayFrame], seqs: dict[str, list[Stop]],
                      dates: list[str]) -> Optional[dict]:
    """整份行程的负载指标与目标函数值；任何一天不可行返回 None。"""
    days, travel, gap, stops = {}, 0, 0, 0
    for d in dates:
        sim = simulate(ctx, frames[d], seqs[d])
        if not sim.ok:
            return None
        m = day_metrics(sim, max(60, frames[d].deadline - frames[d].t0))
        days[d] = m
        travel += m["travel"]
        gap += max(0, m["idle"] - GRACE_GAP_MIN)
        stops += m["stops"]
    loads = [days[d]["load"] for d in dates]
    var = statistics.pstdev(loads) if len(loads) > 1 else 0.0
    j = W_TRAVEL * travel + W_GAP * gap + W_VAR * var
    return {"J": j, "travel": travel, "gap": gap, "variance": round(var, 4),
            "loads": {d: days[d]["load"] for d in dates}, "stops": stops, "days": days}


def _movable(ctx: PlanContext, s: Stop, to_day: str) -> bool:
    """只有“可选、未固定、非餐段”的具体地点可以跨日移动。"""
    if s.fixed_start is not None or s.placeholder or s.category in ("hotel", "restaurant"):
        return False
    if s.priority == "must" or s.source_item is not None:      # 必去与既有保留项不动
        return False
    # 日期归属是用户/重排定死的：整天平移腾空的那天、点名换到的某天、重排时要留在原天的项，
    # 负载均衡都不能为了指标好看把它们搬回去——那等于悄悄撤销用户的要求。
    if to_day in ctx.vacated_dates:
        return False
    if s.place_id in ctx.place_only_ids or s.name in ctx.place_only or s.place_id in ctx.stay_on:
        return False
    if s.name in ctx.avoid_on and to_day in ctx.avoid_on[s.name]:
        return False
    if s.name in ctx.must_on and ctx.must_on[s.name] != to_day:
        return False
    return True


def _pref_penalty(ctx: PlanContext, s: Stop, to_day: str) -> float:
    want = (ctx.prefer.get(s.place_id) or (None,))[0]
    if not want or want == to_day:
        return 0.0
    return W_PREF


def _evaluate(ctx: PlanContext, frames: dict[str, DayFrame], seqs: dict[str, list[Stop]], dates: list[str],
              trial: dict[str, list[Stop]]) -> Optional[dict]:
    merged = dict(seqs)
    merged.update(trial)
    for d in trial:
        sim = simulate(ctx, frames[d], trial[d])
        if not sim.ok:
            return None
    return itinerary_metrics(ctx, frames, merged, dates)


def _insert_positions(ctx: PlanContext, frames: dict[str, DayFrame], seq: list[Stop], s: Stop) -> list[list[Stop]]:
    """把 s 插到 seq 的各个位置（含末尾），最多返回全部位置（每天最多十来个点，代价可控）。"""
    return [seq[:i] + [s] + seq[i:] for i in range(len(seq) + 1)]


def rebalance(ctx: PlanContext, frames: dict[str, DayFrame], seqs: dict[str, list[Stop]],
              dates: list[str]) -> tuple[list[str], dict]:
    """在已排好的序列上做有界的跨日移动 / 两两交换。就地修改 seqs，返回（说明, 指标）。"""
    dates = [d for d in dates if d in seqs]
    notes: list[str] = []
    cur = itinerary_metrics(ctx, frames, seqs, dates)
    if cur is None or len(dates) < 2:
        return notes, cur or {}
    start = cur
    evals = 0
    for _ in range(MAX_MOVES):
        best = None
        # 1) 单点跨日移动：只从负载更高的一天往更低的一天搬
        for a in dates:
            for b in dates:
                if a == b or cur["loads"][a] <= cur["loads"][b]:
                    continue
                for s in list(seqs[a]):
                    if not _movable(ctx, s, b):
                        continue
                    src = [x for x in seqs[a] if x is not s]
                    for trial_b in _insert_positions(ctx, frames, seqs[b], s):
                        evals += 1
                        if evals > MAX_EVALS:
                            break
                        ev = _evaluate(ctx, frames, seqs, dates, {a: src, b: trial_b})
                        if ev is None:
                            continue
                        gain = cur["J"] - (ev["J"] + W_CHANGE + _pref_penalty(ctx, s, b))
                        if gain > 0.5 and (best is None or gain > best[0]):
                            best = (gain, "move", a, b, s, None, {a: src, b: trial_b}, ev)
        # 2) 两两交换：两个日期各出一个可动的地点互换位置
        for i, a in enumerate(dates):
            for b in dates[i + 1:]:
                for s in list(seqs[a]):
                    if not _movable(ctx, s, b):
                        continue
                    for t in list(seqs[b]):
                        if not _movable(ctx, t, a):
                            continue
                        ia, ib = seqs[a].index(s), seqs[b].index(t)
                        ta = seqs[a][:ia] + [t] + seqs[a][ia + 1:]
                        tb = seqs[b][:ib] + [s] + seqs[b][ib + 1:]
                        evals += 1
                        if evals > MAX_EVALS:
                            break
                        ev = _evaluate(ctx, frames, seqs, dates, {a: ta, b: tb})
                        if ev is None:
                            continue
                        gain = cur["J"] - (ev["J"] + 2 * W_CHANGE + _pref_penalty(ctx, s, b) + _pref_penalty(ctx, t, a))
                        if gain > 0.5 and (best is None or gain > best[0]):
                            best = (gain, "swap", a, b, s, t, {a: ta, b: tb}, ev)
        if best is None:
            break
        gain, kind, a, b, s, t, trial, ev = best
        for d, seq in trial.items():
            seqs[d] = seq
        before_loads = cur["loads"]
        cur = ev
        if kind == "move":
            notes.append(f"把「{s.name}」从 {a} 移到 {b}：负载 {before_loads[a]:.0%} → {cur['loads'][a]:.0%}"
                         f"（{b} {before_loads[b]:.0%} → {cur['loads'][b]:.0%}），"
                         f"大空档合计 {start['gap']} → {cur['gap']} 分钟")
        else:
            notes.append(f"把「{s.name}」（{a}）与「{t.name}」（{b}）互换：两天负载 "
                         f"{before_loads[a]:.0%}/{before_loads[b]:.0%} → {cur['loads'][a]:.0%}/{cur['loads'][b]:.0%}")
    if notes:
        notes.insert(0, f"跨日均衡：共调整 {len(notes)} 次（评估 {evals} 个候选），"
                        f"J {start['J']:.0f} → {cur['J']:.0f}，负载标准差 {start['variance']:.2f} → {cur['variance']:.2f}")
    elif len(dates) > 1:
        loads = "/".join(f"{cur['loads'][d]:.0%}" for d in dates)
        notes.append(f"跨日均衡：试了 {evals} 个跨日移动与交换，没有找到能降低目标的方案"
                     f"（当前负载 {loads}，受营业时间、单段路程上限、用餐时段或既有安排限制；"
                     f"这是有界搜索，不代表无解）")
    return notes, {"before": start, "after": cur, "evals": evals}
