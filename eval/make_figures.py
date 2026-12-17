"""Render figures from locally generated evaluation files."""
from __future__ import annotations

import json
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import FancyBboxPatch, Rectangle

ROOT = Path(__file__).resolve().parent.parent
RES = ROOT / "results"
OUT = RES / "figures"

# ---------------------------------------------------------------- ACL 版式
COL = 3.05   # ACL 单栏宽（in）
TEXT = 6.5   # ACL 双栏宽（in）

plt.rcParams.update({
    "font.family": "serif",
    "font.serif": ["Times New Roman", "Times", "Nimbus Roman",
                   "STIXGeneral", "DejaVu Serif"],
    "mathtext.fontset": "stix",
    "font.size": 8, "axes.labelsize": 8, "axes.titlesize": 8,
    "xtick.labelsize": 7.5, "ytick.labelsize": 7.5, "legend.fontsize": 7.5,
    "axes.linewidth": 0.6, "axes.spines.top": False, "axes.spines.right": False,
    "xtick.major.width": 0.6, "ytick.major.width": 0.6,
    "figure.dpi": 300, "savefig.bbox": "tight", "pdf.fonttype": 42,
    "lines.linewidth": 1.0, "hatch.linewidth": 0.6,
})

# 灰度安全的系统配色：我们最深，基线依次变浅/加纹理
SYS = [
    # (key, 图例名, 填充色, 纹理, 线型, 标记)
    ("ours", "Ours", "#1f1f1f", "", "-", "o"),
    ("b0",   "B0 (direct)", "#d0d0d0", "", "--", "s"),
    ("b1",   "B1 (tools)", "#8c8c8c", "", "-.", "^"),
    ("mx",   "B1-max (self-check)", "white", "////", ":", "D"),
]


def load(name: str) -> list[dict]:
    d = json.loads((RES / name).read_text(encoding="utf-8"))
    return d.get("details") or d.get("rows") or []


def _m(t: str) -> int:
    h, mi = t.split(":")
    return int(h) * 60 + int(mi)


def slacks(it: dict) -> list[int]:
    """(下一项开始 − 上一项结束 − 实际路程) 的余量，单位分钟；只取已算路的路段。"""
    out = []
    for day in it.get("days") or []:
        xs = [x for x in day.get("items") or []
              if x.get("kind") in ("visit", "meal", "arrive", "depart")]
        for a, b in zip(xs, xs[1:]):
            t = b.get("transit_from_prev") or {}
            if t.get("basis") != "routed":
                continue
            out.append(_m(b["start"]) - _m(a["end"]) + 1 - int(t.get("minutes") or 0))
    return out


def check(r: dict) -> dict:
    return r.get("check") or {}


def hard0(r: dict) -> bool:
    return check(r).get("hard") == 0


def bad_legs(it: dict) -> int:
    return sum(1 for x in slacks(it) if x < 0)


def eir(r: dict) -> bool:
    """可执行行程率：零硬冲突 且 没有一段路在时间上走不通。"""
    return hard0(r) and bad_legs(r.get("itinerary") or {}) == 0


def silent_drop(r: dict) -> bool:
    return bool((check(r).get("must") or {}).get("silent"))


def false_alarms(r: dict) -> int:
    return len(check(r).get("false_alarms") or [])


# ---------------------------------------------------------------- 图 1 流水线
def fig_pipeline() -> None:
    fig, ax = plt.subplots(figsize=(TEXT, 1.6))
    ax.set_xlim(0, 10)
    ax.set_ylim(0, 2.4)
    ax.axis("off")

    boxes = [
        (0.05, "Ingest\nnotes/links", "det"),
        (1.72, "Requirement\nledger", "llm"),
        (3.49, "Scheduler\n(routes, hours)", "det"),
        (5.21, "Validator", "det"),
        (6.93, "Planner–\nCritic", "llm"),
        (8.65, "Save\n(SQLite)", "det"),
    ]
    bw = 1.42
    for x, text, kind in boxes:
        fc = "#e8e8e8" if kind == "det" else "white"
        style = dict(boxstyle="round,pad=0.04", fc=fc, ec="#333333",
                     lw=0.7, ls="-" if kind == "det" else "--")
        ax.add_patch(FancyBboxPatch((x, 0.85), bw, 0.85, **style))
        ax.text(x + bw / 2, 1.275, text, ha="center", va="center",
                fontsize=6.0, linespacing=1.15)
    for x in (0.05, 1.77, 3.49, 5.21, 6.93):
        ax.annotate("", xy=(x + bw + 0.25, 1.275), xytext=(x + bw + 0.03, 1.275),
                    arrowprops=dict(arrowstyle="-|>", lw=0.7, color="#333333",
                                    shrinkA=0, shrinkB=0))
    # Critic 打回：回到调度器重排（≤2 轮）
    ax.annotate("", xy=(4.25, 0.80), xytext=(7.60, 0.80),
                arrowprops=dict(arrowstyle="-|>", lw=0.7, color="#333333",
                                ls="--", connectionstyle="arc3,rad=0.35",
                                shrinkA=0, shrinkB=0))
    ax.text(5.88, 0.28, "reject → reschedule (≤2 rounds)",
            ha="center", va="bottom", fontsize=6.6)
    # 草稿—确认—保存
    ax.annotate("", xy=(9.72, 2.02), xytext=(0.8, 2.02),
                arrowprops=dict(arrowstyle="-|>", lw=0.6, color="#555555",
                                connectionstyle="arc3,rad=-0.06",
                                shrinkA=0, shrinkB=0))
    ax.text(5.25, 2.16, "draft → user confirm → saved (interrupt / resume)",
            ha="center", va="bottom", fontsize=6.6)
    ax.text(0.05, 0.05, "solid = deterministic code    dashed = LLM call",
            fontsize=6.2, color="#444444")
    fig.savefig(OUT / "fig_pipeline.pdf")
    plt.close(fig)


# ------------------------------------------------- 图 2 零硬冲突率（按场景）
def fig_hard0_by_type(sets: dict[str, list[dict]]) -> None:
    types = [f"T{i}" for i in range(1, 13)]
    x = list(range(len(types)))
    n = len(SYS)
    w = 0.8 / n
    fig, ax = plt.subplots(figsize=(TEXT, 1.9))
    for i, (key, lab, fc, hatch, ls, mk) in enumerate(SYS):
        rows = sets.get(key) or []
        by: dict[str, list[int]] = {}
        for r in rows:
            by.setdefault(r["type"], [0, 0])
            by[r["type"]][1] += 1
            by[r["type"]][0] += hard0(r)
        vals = [100.0 * by[t][0] / by[t][1] if t in by and by[t][1] else 0.0
                for t in types]
        offs = [xi + (i - (n - 1) / 2) * w for xi in x]
        ax.bar(offs, vals, width=w, label=lab, fc=fc, ec="#222222",
               hatch=hatch, lw=0.5, zorder=3)
    ax.set_xticks(x)
    ax.set_xticklabels(types)
    ax.set_xlabel("Scenario type")
    ax.set_ylabel("Plans with zero hard conflicts (%)")
    ax.set_ylim(0, 112)
    ax.axhline(100, color="#bbbbbb", lw=0.5, zorder=0)
    ax.legend(loc="lower left", bbox_to_anchor=(0, 1.01), ncol=4,
              frameon=False, handlelength=1.6, columnspacing=1.4,
              borderaxespad=0.1)
    fig.savefig(OUT / "fig_hard0_by_type.pdf")
    plt.close(fig)


# ---------------------------------------------------- 图 3 时间可行性
def fig_feasibility(sets: dict[str, list[dict]]) -> None:
    fig, axes = plt.subplots(1, 2, figsize=(TEXT, 2.05),
                             gridspec_kw={"width_ratios": [1.0, 1.45],
                                          "wspace": 0.42})
    # (a) 走不通的路段占比
    ax = axes[0]
    names, pct, allv = [], [], {}
    for key, lab, fc, hatch, ls, mk in SYS:
        v = [s for r in sets.get(key) or [] for s in slacks(r.get("itinerary") or {})]
        allv[key] = v
        names.append(lab.split(" ")[0])
        pct.append(100.0 * sum(1 for t in v if t < 0) / max(1, len(v)))
    bars = ax.bar(range(len(SYS)), pct, width=0.62,
                  fc=[s[2] for s in SYS], ec="#222222",
                  hatch=[s[3] for s in SYS], lw=0.5, zorder=3)
    for i, v in enumerate(pct):
        ax.text(i, v + 1.6, f"{v:.0f}", ha="center", va="bottom", fontsize=7)
    ax.set_xticks(range(len(SYS)))
    ax.set_xticklabels(names, fontsize=7)
    ax.set_ylabel("Infeasible transfers (%)")
    ax.set_ylim(0, max(pct) * 1.22 if max(pct) > 0 else 10)
    ax.text(0.5, 0.93, "(a)", transform=ax.transAxes, ha="center", fontsize=8)
    # (b) 余量分布：负数区域即"走不通"
    ax = axes[1]
    lo, hi, step = -60, 30, 5
    edges = list(range(lo, hi + step, step))
    centres = [e + step / 2 for e in edges[:-1]]
    ax.axvspan(lo, 0, color="#f0f0f0", zorder=0)
    ax.text((lo + 0) / 2, 0.05, "infeasible", transform=ax.get_xaxis_transform(),
            ha="center", va="bottom", fontsize=6.6, color="#555555")
    for key, lab, fc, hatch, ls, mk in SYS:
        v = allv[key]
        cnt = [0] * (len(edges) - 1)
        for t in v:
            if lo <= t < hi:
                cnt[(t - lo) // step] += 1
        share = [100.0 * c / max(1, len(v)) for c in cnt]
        ax.plot(centres, share, ls=ls, marker=mk, ms=2.6, mfc=fc,
                mec="#222222", mew=0.5, color="#333333" if key == "ours" else "#777777",
                label=lab, zorder=3 if key == "ours" else 2)
    ax.axvline(0, color="#444444", lw=0.7, ls="--", zorder=1)
    ax.set_xlim(lo, hi)
    ax.set_xlabel("Slack between consecutive items (min)")
    ax.set_ylabel("Share of legs (%)")
    ax.legend(frameon=False, loc="lower left", bbox_to_anchor=(0, 1.01),
              ncol=4, handlelength=1.8, columnspacing=1.2, borderaxespad=0.1)
    ax.text(0.5, 0.93, "(b)", transform=ax.transAxes, ha="center", fontsize=8)
    fig.savefig(OUT / "fig_feasibility.pdf")
    plt.close(fig)


# ---------------------------------------------------- 图 4 诚实性
def fig_honesty(sets: dict[str, list[dict]]) -> None:
    fig, axes = plt.subplots(1, 2, figsize=(TEXT, 1.85),
                             gridspec_kw={"wspace": 0.5})
    x = list(range(len(SYS)))
    # (a) 计划里悄悄丢掉必去项的比例
    ax = axes[0]
    drop = [100.0 * sum(1 for r in sets.get(k) or [] if silent_drop(r))
            / max(1, len(sets.get(k) or [])) for k, *_ in SYS]
    ax.bar(x, drop, width=0.62, fc=[s[2] for s in SYS], ec="#222222",
           hatch=[s[3] for s in SYS], lw=0.5, zorder=3)
    for i, v in enumerate(drop):
        ax.text(i, v + 1.4, f"{v:.0f}%", ha="center", va="bottom", fontsize=7)
    ax.set_xticks(x)
    ax.set_xticklabels([s[1].split(" ")[0] for s in SYS], fontsize=7)
    ax.set_ylabel("Plans silently dropping\na must-visit (%)")
    ax.set_ylim(0, max(drop) * 1.28 if max(drop) > 0 else 10)
    ax.text(0.5, 0.93, "(a)", transform=ax.transAxes, ha="center", fontsize=8)
    # (b) 已安排或有有效说明的必去项占比
    ax = axes[1]
    cov = []
    for k, *_ in SYS:
        rows = sets.get(k) or []
        m = lambda r: check(r).get("must") or {}
        tot = sum(m(r).get("must_total", 0) for r in rows)
        bad = sum(len(m(r).get("silent") or []) + len(m(r).get("false_reason") or [])
                  for r in rows)
        cov.append(100.0 * (tot - bad) / max(1, tot))
    ax.bar(x, cov, width=0.62, fc=[s[2] for s in SYS], ec="#222222",
           hatch=[s[3] for s in SYS], lw=0.5, zorder=3)
    for i, v in enumerate(cov):
        ax.text(i, v + 0.6, f"{v:.0f}%", ha="center", va="bottom", fontsize=7)
    ax.set_xticks(x)
    ax.set_xticklabels([s[1].split(" ")[0] for s in SYS], fontsize=7)
    ax.set_ylabel("Must-visit coverage (%)\n(scheduled or explained)")
    ax.set_ylim(min(cov) - 8 if min(cov) > 80 else 0, 104)
    ax.text(0.5, 0.93, "(b)", transform=ax.transAxes, ha="center", fontsize=8)
    fig.savefig(OUT / "fig_honesty.pdf")
    plt.close(fig)


def main() -> None:
    import argparse
    global OUT
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=["smoke", "full"], default="full")
    args = parser.parse_args()
    folders = {"ours": "ours", "b0": "b0", "b1": "b1", "mx": "b1_max"}
    OUT = RES / "figures" / "real" / args.suite
    sets = {}
    expected = 12 if args.suite == "smoke" else 72
    for key, folder in folders.items():
        name = f"{folder}/{args.suite}.json"
        if not (RES / name).is_file():
            parser.error(f"Missing results/{name}. Run scripts/reproduce.sh first.")
        rows = load(name)
        if len(rows) != expected or len({r["id"] for r in rows}) != expected:
            parser.error(f"Incomplete or duplicate cases in {name}")
        if any(r.get("error") or (r.get("task") or {}).get("exception") for r in rows):
            parser.error(f"Inspect failed cases in {name} before plotting.")
        sets[key] = rows
    OUT.mkdir(parents=True, exist_ok=True)
    fig_pipeline()
    fig_hard0_by_type(sets)
    if all(any(slacks(r.get("itinerary") or {}) for r in rows) for rows in sets.values()):
        fig_feasibility(sets)
    fig_honesty(sets)
    print(OUT)


if __name__ == "__main__":
    main()
