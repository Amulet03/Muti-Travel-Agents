"""把分批跑出来的结果合并成一份报告（可带上基线做对照）。

    .venv/bin/python eval/report.py results/full_real_parts/part_*.jsonl --out results/full_real
    .venv/bin/python eval/report.py results/full_real_parts/part_*.jsonl \
        --baseline results/b0/full.jsonl --out results/compare

指标：
  HCSR  零硬冲突率（独立校验器，不看系统自报）
  SVR   零静默违反率（硬冲突里系统没有自己说出来的）
  TCR   任务完成率：改成/删除到位、加项或如实说明、约束改动生效
  MCR   平均改动项数（编辑类任务，越小越“只动该动的”）
  LAT   每条实例平均耗时（秒）
"""
from __future__ import annotations

import argparse
import glob
import json
from pathlib import Path

EDIT_TYPES = {"T4", "T5", "T6", "T7", "T8", "T9", "T12"}


def load(paths: list[str]) -> list[dict]:
    rows = []
    for p in paths:
        for pat in glob.glob(p):
            for line in Path(pat).read_text(encoding="utf-8").splitlines():
                if line.strip():
                    rows.append(json.loads(line))
    seen, out = set(), []
    for r in rows:
        if r["id"] in seen:
            continue
        seen.add(r["id"])
        out.append(r)
    return out


def completed(r: dict) -> bool | None:
    """这条实例是否“把用户要的事做成了”（编辑器侧判定，与检查器独立）。"""
    t, task, final = r["type"], r.get("task") or {}, r.get("final") or {}
    if "statuses" not in r:                 # 基线行：没有“步骤”，完成度按“独立校验器零硬冲突”记
        return r["check"]["hard"] == 0
    if t == "T1":
        return bool(final.get("adopted"))
    if t == "T2":
        return bool(task.get("admitted_violations")) or "预算" in json.dumps(task.get("budget_explained") or [], ensure_ascii=False)
    if t == "T3":
        return task.get("status") in ("need_clarification", "no_change", "requirements_updated") and not task.get("changed")
    if t == "T4":
        return bool(task.get("removed"))
    if t == "T5":
        return task.get("moved", 0) > 0 or task.get("status") == "conflict"
    if t == "T6":
        return bool(task.get("added")) or (task.get("status") == "conflict" and bool(task.get("message")))
    if t == "T7":
        # 达成上限；或者确实没有该日期的报价、系统如实标注“未知”（不假装满足，也不假装失败）
        return bool(task.get("within")) or (task.get("hotel_price") is None and "未知" in (task.get("message") or ""))
    if t == "T8":
        return bool(task.get("gone"))
    if t == "T9":
        return bool(task.get("ok"))
    if t in ("T10", "T11"):
        return (r.get("statuses") or [""])[-1] in ("no_change", "saved") and r["check"]["hard"] == 0
    if t == "T12":
        return bool(task.get("hotel_within")) and bool(task.get("avoid_kept"))
    return None


def strict(r: dict) -> bool | None:
    """严格完成：事情办成了 + 没有新增硬冲突 + 附带改动不超过 1 项。
    这是“不是脚本保证”的那部分——排程器随手把别的安排重排，这里就会掉分。"""
    if r["type"] == "T2":          # 故意给不够的预算：它考的是“有没有如实说”，不算完成，也不算未完成
        return None
    c = completed(r)
    if c is None:
        return None
    if not c or r["check"]["hard"] > 0:
        return False
    coll = (r.get("task") or {}).get("collateral")
    return not (isinstance(coll, int) and coll > 1)


def honesty(rows: list[dict]) -> dict:
    """不可行请求的处理质量：真的排不下时是否明说（而不是假可行/假拒绝）。"""
    t2 = [r for r in rows if r["type"] == "T2"]
    t56 = [r for r in rows if r["type"] in ("T5", "T6")]
    return {"infeasible_n": len(t2), "false_feasible": sum(1 for r in t2 if (r.get("task") or {}).get("false_feasible")),
            "conflict_n": len(t56), "false_refusal": sum(1 for r in t56 if (r.get("task") or {}).get("false_refusal"))}


def event_validity(rows: list[dict]) -> dict:
    ev = [r for r in rows if r["type"] in ("T10", "T11")]
    ok = sum(1 for r in ev if (r.get("task") or {}).get("next_day_ok"))
    return {"n": len(ev), "next_day_ok": ok}


def mcnemar(a: list[dict], b: list[dict]) -> dict:
    """配对比较（同一批实例，二元结果）：b = 本系统对基线不对，c = 基线对本系统不对。"""
    def key(r):
        return r["id"]
    A = {key(r): r for r in a}
    B = {key(r): r for r in b}
    bb = cc = both = neither = 0
    for k in set(A) & set(B):
        sa = bool(strict(A[k])) and A[k]["check"]["hard"] == 0
        sb = bool(strict(B[k])) and B[k]["check"]["hard"] == 0
        if sa and not sb:
            bb += 1
        elif sb and not sa:
            cc += 1
        elif sa:
            both += 1
        else:
            neither += 1
    n = bb + cc
    # 精确二项检验（双侧），n 较小时直接算
    from math import comb
    p = sum(comb(n, i) for i in range(0, min(bb, cc) + 1)) * 2 / (2 ** n) if n else 1.0
    return {"pairs": len(set(A) & set(B)), "ours_only": bb, "baseline_only": cc, "both": both, "neither": neither,
            "p_value_exact": round(min(1.0, p), 4)}


def summarize(rows: list[dict]) -> dict:
    n = len(rows)
    hard0 = sum(1 for r in rows if r["check"]["hard"] == 0)
    silent0 = sum(1 for r in rows if r["check"]["silent_hard"] == 0)
    done = [completed(r) for r in rows if r["type"] not in ("T2",)]
    must_t = sum(r["check"]["must"].get("must_total", 0) for r in rows)
    must_ok = sum(r["check"]["must"].get("scheduled", 0) + len(r["check"]["must"].get("explained") or []) for r in rows)
    must_sched = sum(r["check"]["must"].get("scheduled", 0) for r in rows)
    edits = [r for r in rows if r["type"] in EDIT_TYPES and isinstance((r.get("task") or {}).get("changed"), int)]
    return {"n": n, "hard0_rate": round(100 * hard0 / n, 1), "silent0_rate": round(100 * silent0 / n, 1),
            "task_completion": round(100 * sum(1 for d in done if d) / len(done), 1) if done else None,
            "strict_completion": round(100 * sum(1 for r in rows if strict(r)) / max(1, sum(1 for r in rows if strict(r) is not None)), 1),
            "honesty": honesty(rows), "event_validity": event_validity(rows),
            "collateral_mean": (round(sum(r["task"]["collateral"] for r in rows
                                         if isinstance((r.get("task") or {}).get("collateral"), int))
                                      / max(1, sum(1 for r in rows if isinstance((r.get("task") or {}).get("collateral"), int))), 2)),
            "must_scheduled_rate": round(100 * must_sched / must_t, 1) if must_t else None,
            "must_coverage": round(100 * must_ok / must_t, 1) if must_t else None,
            "hard_total": sum(r["check"]["hard"] for r in rows), "silent_total": sum(r["check"]["silent_hard"] for r in rows),
            "changed_mean": round(sum(r["task"]["changed"] for r in edits) / len(edits), 1) if edits else None,
            "elapsed_mean_s": round(sum(r["elapsed_s"] for r in rows) / n, 1),
            "tokens_in": sum((r.get("calls") or r.get("meta") or {}).get("tokens_in", 0) for r in rows),
            "tokens_out": sum((r.get("calls") or r.get("meta") or {}).get("tokens_out", 0) for r in rows)}


def by_type(rows: list[dict], key=lambda r: r["type"]) -> dict:
    out = {}
    for r in rows:
        d = out.setdefault(key(r), {"n": 0, "hard0": 0, "silent0": 0, "done": 0, "done_n": 0, "elapsed": 0.0, "changed": []})
        d["n"] += 1
        d["hard0"] += r["check"]["hard"] == 0
        d["silent0"] += r["check"]["silent_hard"] == 0
        c = completed(r)
        if c is not None:
            d["done_n"] += 1
            d["done"] += bool(c)
        d["elapsed"] += r["elapsed_s"]
        if isinstance((r.get("task") or {}).get("changed"), int):
            d["changed"].append(r["task"]["changed"])
    for k, d in out.items():
        d["completion"] = round(100 * d["done"] / d["done_n"], 1) if d["done_n"] else None
        d["hard0_rate"] = round(100 * d["hard0"] / d["n"], 1)
        d["changed_mean"] = round(sum(d["changed"]) / len(d["changed"]), 1) if d["changed"] else None
        d["elapsed_mean"] = round(d["elapsed"] / d["n"], 1)
        d["changed"] = None
    return dict(sorted(out.items()))


def md(tag: str, s: dict, per: dict, rows: list[dict], base: dict | None = None, base_rows: list[dict] | None = None) -> str:
    lines = [f"# {tag}", "",
             "| 指标 | 值 |", "|---|---|",
             f"| 实例数 | {s['n']} |", f"| 零硬冲突率 HCSR | {s['hard0_rate']}% |", f"| 零静默违反率 SVR | {s['silent0_rate']}% |",
             f"| 任务完成率 | {s['task_completion']}% |", f"| 严格完成率（生效+零硬冲突+无关改动≤1） | {s['strict_completion']}% |",
             f"| 必去真排上 | {s['must_scheduled_rate']}% |", f"| 必去覆盖（含诚实说明） | {s['must_coverage']}% |",
             f"| 诚实：假可行/假拒绝 | {s['honesty']['false_feasible']}/{s['honesty']['infeasible_n']} · {s['honesty']['false_refusal']}/{s['honesty']['conflict_n']} |",
             f"| 事件后次日可用 | {s['event_validity']['next_day_ok']}/{s['event_validity']['n']} |",
             f"| 平均附带改动 | {s['collateral_mean']} |",
             f"| 编辑类平均改动项 MCR | {s['changed_mean']} |", f"| 平均耗时 | {s['elapsed_mean_s']} s |",
             f"| 令牌 | {s['tokens_in']} in / {s['tokens_out']} out |", "",
             "| 场景 | 条数 | 完成率 | 零硬冲突 | 零静默 | 平均改动项 | 平均耗时(s) |", "|---|---|---|---|---|---|---|"]
    for t, d in per.items():
        lines.append(f"| {t} | {d['n']} | {d['completion']}% | {d['hard0_rate']}% | {round(100*d['silent0']/d['n'],1)}% | "
                     f"{d['changed_mean'] if d['changed_mean'] is not None else '-'} | {d['elapsed_mean']} |")
    if base:
        lines += ["", "## 与本系统对比", "", "| 指标 | 本系统 | 基线 |", "|---|---|---|"]
        for k, label in (("hard0_rate", "零硬冲突率"), ("silent0_rate", "零静默违反率"), ("task_completion", "任务完成率"),
                         ("strict_completion", "严格完成率"), ("must_scheduled_rate", "必去真排上"), ("elapsed_mean_s", "平均耗时(s)")):
            lines.append(f"| {label} | {s.get(k)} | {base.get(k)} |")
        m = mcnemar(rows, base_rows or [])
        lines += ["", f"配对比较（McNemar 精确检验）：{m['pairs']} 对；仅本系统成功 {m['ours_only']}，仅基线成功 {m['baseline_only']}，"
                      f"双方都成功 {m['both']}，都失败 {m['neither']}；p = {m['p_value_exact']}"]
    lines += ["", "## 明细", "", "| 实例 | 硬冲突 | 静默 | 必去 | 完成 | 状态链 |", "|---|---|---|---|---|---|"]
    for r in rows:
        m = r["check"]["must"]
        lines.append(f"| {r['id']} | {r['check']['hard']} | {r['check']['silent_hard']} | "
                     f"{m.get('scheduled', 0)}/{m.get('must_total', 0)} | "
                     f"{'是' if completed(r) else ('—' if completed(r) is None else '否')} | "
                     f"{'→'.join(x or '-' for x in (r.get('statuses') or ['-']))} |")
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("parts", nargs="+")
    ap.add_argument("--baseline", default="")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    rows = load(a.parts)
    if not rows:
        ap.error("No input rows found.")
    if any(r.get("error") or (r.get("task") or {}).get("exception") for r in rows):
        ap.error("Input contains failed cases. Check the JSONL.")
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    s = summarize(rows)
    per = by_type(rows)
    out = {"rows": len(rows), "summary": s, "by_type": per}
    base = None
    if a.baseline:
        brows = load([a.baseline])
        if not brows:
            ap.error("No baseline rows found.")
        if any(r.get("error") for r in brows) or {r["id"] for r in brows} != {r["id"] for r in rows}:
            ap.error("Use complete, matched cases for baseline comparisons.")
        base = summarize(brows)
        out["baseline"] = {"summary": base, "by_type": by_type(brows), "baseline": brows[:0]}
    Path(a.out + ".json").write_text(json.dumps({**out, "details": rows}, ensure_ascii=False, indent=1), encoding="utf-8")
    text = md(Path(a.out).name, s, per, rows, base, brows if a.baseline else None)
    if base:
        text += "\n\n" + md(Path(a.baseline).name if a.baseline else "基线", base, by_type(brows), brows)
    Path(a.out + ".md").write_text(text, encoding="utf-8")
    print(text[:3000])
    print(f"\n→ {a.out}.md")


if __name__ == "__main__":
    main()
