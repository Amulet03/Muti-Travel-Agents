"""72 条实例的 Planner–Critic 消融实验运行器（与 eval/run_eval.py 同口径）。

对比三种评审配置在相同 72 条任务网格（12 类场景 × 6 个城市—画像组合）上的表现：
  1. no_review    : 仅使用确定性排程器与独立校验器，关闭双智能体复检（w/o Review）
  2. planner_only : 启用 Planner 与模拟器护栏，但移除 Critic 质量门控与结构化反馈（Planner-only, w/o Critic）
  3. full         : 完整有界 Planner–Critic 协作，含 pass/revise/reject 门控与 requested_fix 反馈（Full MultiTravel）

用法：
    .venv/bin/python eval/run_ablation.py --suite full --mode real --model deepseek-chat
    .venv/bin/python eval/run_ablation.py --suite full --dry-run
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import inspect
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Iterator
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "eval"))

from evalkit.env import SEED, use_mode  # noqa: E402
from evalkit.tasks import Instance, grid  # noqa: E402
import report as eval_report  # noqa: E402
import retest_feedback  # noqa: E402
import run_eval  # noqa: E402

VARIANTS = ("no_review", "planner_only", "full")
VARIANT_LABELS = {
    "no_review": "w/o Review (Scheduler only)",
    "planner_only": "Planner-only (w/o Critic)",
    "full": "Full (Planner + Critic)",
}


def _run_planner_only(store, user_id: str, trip_id: str, ctx, itin, base,
                      today, reqs: list, trace_id: str = "",
                      planner=None, critic=None) -> tuple[Any, dict]:
    """Planner + 动作模拟器 + 单调安全护栏，但无 Critic 诊断反馈与 reject 回滚门控。"""
    from travel_agent.llm.client import get_llm
    from travel_agent.planning import dual

    mode = "test-double" if planner else ("real" if get_llm().is_real else "rule")
    if mode == "rule":
        return itin, {
            "mode": "rule",
            "ablation": "planner_only",
            "rounds": 0,
            "notes": ["未配置真实模型：按确定性规则完成，Planner-only 未触发模型调用"],
            "trace": [],
        }
    planner_fn = planner or dual.default_planner
    t0 = time.monotonic()
    trace: list[dict[str, Any]] = []
    cur = itin.model_copy(deep=True)
    hotel = cur.hotel
    frames = {d: dual.day_frame(ctx, i, hotel) for i, d in enumerate(ctx.dates)}

    for rnd in range(dual.MAX_ROUNDS + 1):
        if time.monotonic() - t0 > dual.MAX_SECONDS:
            trace.append({"round": rnd, "stage": "timeout", "note": f"超过 {dual.MAX_SECONDS:.0f} 秒，停止重排"})
            break
        try:
            # 无 Critic：重试时不注入 Critic 的 issues / evidence / requested_fix 反馈
            po = planner_fn(ctx, cur, cur.hard_violations, reqs, trace_id)
            acts = [a for a in po.actions if a.action != "finish"][:dual.MAX_ACTIONS]
        except Exception as e:
            return itin, {
                "mode": "rule",
                "ablation": "planner_only",
                "rounds": len(trace),
                "degraded": f"{type(e).__name__}: {e}",
                "notes": ["Planner 输出不可用，已回落到确定性草案"],
                "trace": trace,
            }
        if not acts:
            trace.append({"round": rnd, "stage": "planner", "actions": [], "note": po.note or "Planner 主动结束"})
            break
        seqs = dual.seqs_from(ctx, cur, hotel)
        results = [dual.apply_action(ctx, frames, seqs, a) for a in acts]
        try:
            days, _ = dual._finalize(ctx, hotel, frames, seqs, {})
            new = cur.model_copy(deep=True)
            new.days = days
            new.violations = dual.run_validate(store, ctx.hub, user_id, trip_id, new, base=base, today=today, reqs=reqs)
        except Exception as e:
            trace.append({
                "round": rnd,
                "stage": "tools",
                "actions": [a.model_dump() for a in acts],
                "results": results,
                "error": f"{type(e).__name__}: {e}",
            })
            break
        n_old = sum(1 for _, it in cur.all_items() if it.place_id)
        n_new = sum(1 for _, it in new.all_items() if it.place_id)
        accepted = len(new.hard_violations) <= len(cur.hard_violations) and n_new >= n_old
        trace.append({
            "round": rnd,
            "stage": "tools",
            "actions": [a.model_dump() for a in acts],
            "results": results,
            "accepted": accepted,
        })
        if not accepted:
            trace.append({"round": rnd, "stage": "guard", "note": "未通过数量与硬冲突护栏，停止"})
            break
        cur = new
        # 没有 Critic 审查软约束与语义偏移；仅当硬冲突清零时停止，否则盲重试下一轮
        if not cur.hard_violations:
            break

    verdict = "pass" if not cur.hard_violations else "revise"
    return cur, {
        "mode": mode,
        "ablation": "planner_only",
        "rounds": len(trace),
        "verdict": verdict,
        "trace": trace,
        "real_model": mode in ("real", "test-double"),
    }


def _run_no_review(store, user_id: str, trip_id: str, ctx, itin, base,
                   today, reqs: list, trace_id: str = "",
                   planner=None, critic=None) -> tuple[Any, dict]:
    """跳过 Planner–Critic 阶段，直接返回确定性排程器与校验器生成的草案。"""
    return itin, {
        "mode": "ablation:no_review",
        "ablation": "no_review",
        "rounds": 0,
        "verdict": "skipped",
        "trace": [],
        "real_model": False,
    }


@contextmanager
def ablation_context(variant: str) -> Iterator[None]:
    """按消融变体替换工作流中的双智能体复检入口，不改动线上业务代码。"""
    from travel_agent.graph import workflow
    from travel_agent.planning import dual

    if variant == "full":
        yield
        return
    if variant == "no_review":
        with patch.object(workflow, "run_dual", side_effect=_run_no_review):
            yield
        return
    if variant == "planner_only":
        with patch.object(workflow, "run_dual", side_effect=_run_planner_only), \
                patch.object(dual, "run_dual", side_effect=_run_planner_only):
            yield
        return
    raise ValueError(f"未知消融配置：{variant}")


def summarize_variant(variant: str, rows: list[dict]) -> dict[str, Any]:
    """汇总单个消融变体的约束合规率、严格任务完成率、路程可行率与提案执行统计。"""
    rep = eval_report.summarize(rows)
    trace_stats = retest_feedback.stats(rows)
    legs_checked = sum((r.get("check", {}).get("infeasible") or {}).get("legs", 0) for r in rows)
    legs_bad = sum((r.get("check", {}).get("infeasible") or {}).get("bad", 0) for r in rows)
    legs_ok = legs_checked - legs_bad
    feasible_pct = round(100.0 * legs_ok / legs_checked, 1) if legs_checked else None
    n = max(1, len(rows))
    return {
        "variant": variant,
        "label": VARIANT_LABELS[variant],
        "n": len(rows),
        "hard0_rate": rep["hard0_rate"],
        "silent0_rate": rep["silent0_rate"],
        "must_coverage": rep["must_coverage"],
        "must_scheduled_rate": rep["must_scheduled_rate"],
        "task_completion": rep["task_completion"],
        "strict_completion": rep["strict_completion"],
        "collateral_mean": rep["collateral_mean"],
        "feasible_legs": legs_ok,
        "checked_legs": legs_checked,
        "feasible_rate": feasible_pct,
        "proposals": trace_stats["proposals"],
        "executed": trace_stats["executed"],
        "execution_pct": trace_stats["execution_pct"],
        "batches": trace_stats["batches"],
        "unchanged_batches": trace_stats["unchanged"],
        "retry_batches": trace_stats["retry_batches"],
        "repeated_retries": trace_stats["repeated"],
        "repeat_pct": trace_stats["repeat_pct"],
        "elapsed_mean_s": rep["elapsed_mean_s"],
        "tokens_in_mean": round(rep["tokens_in"] / n),
        "tokens_out_mean": round(rep["tokens_out"] / n),
        "tokens_total_mean": round((rep["tokens_in"] + rep["tokens_out"]) / n),
    }


def render_markdown(meta: dict[str, Any], summaries: dict[str, dict[str, Any]],
                    paired: dict[str, dict[str, Any]]) -> str:
    lines = [
        f"# Planner–Critic 消融实验报告（{meta['suite']} / {meta['mode']}）",
        "",
        f"运行时间：{meta['run_at']}；实例数：{meta['n_instances']}；模型：{meta['model']}",
        "",
        "| 配置 | 零硬冲突率 (%) | 零静默违反 (%) | 必去核算率 (%) | 严格完成率 (%) | 提案执行率 (%) | 重复重试率 (%) | 可行换乘 | 平均耗时 (s) | 平均总 Token |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for v, s in summaries.items():
        exec_str = f"{s['execution_pct']:.1f} ({s['executed']}/{s['proposals']})" if s["execution_pct"] is not None else "—"
        rep_str = f"{s['repeat_pct']:.1f}" if s["repeat_pct"] is not None else "—"
        leg_str = f"{s['feasible_legs']}/{s['checked_legs']}"
        lines.append(
            f"| {s['label']} | {s['hard0_rate']} | {s['silent0_rate']} | {s['must_coverage']} | "
            f"{s['strict_completion']} | {exec_str} | {rep_str} | {leg_str} | "
            f"{s['elapsed_mean_s']} | {s['tokens_total_mean']} |"
        )
    if paired:
        lines += ["", "## 配对显著性检验（McNemar Exact Test，严格完成 + 零硬冲突）", ""]
        for name, m in paired.items():
            lines.append(
                f"- **{name}**：{m['pairs']} 对实例；仅 Full 成功 {m['ours_only']}，仅对照成功 {m['baseline_only']}，"
                f"双方成功 {m['both']}，双方未过 {m['neither']}（p = {m['p_value_exact']}）"
            )
    return "\n".join(lines) + "\n"


def dry_run_check(insts: list[Instance], variants: list[str]) -> dict[str, Any]:
    """静态自检：核对 72 条实例网格、种子库以及各消融钩子签名，不发起任何 LLM 或地图请求。"""
    from travel_agent.graph import workflow
    from travel_agent.planning import dual

    if not SEED.exists():
        raise SystemExit(f"缺少评测种子库：{SEED}（请先运行 python eval/seed.py）")
    sig_orig = list(inspect.signature(dual.run_dual).parameters)
    for fn in (_run_no_review, _run_planner_only):
        if list(inspect.signature(fn).parameters) != sig_orig:
            raise AssertionError(f"{fn.__name__} 参数签名与 dual.run_dual 不一致")
    for v in variants:
        with ablation_context(v):
            assert callable(workflow.run_dual)
    by_corpus = {}
    for inst in insts:
        by_corpus[inst.corpus] = by_corpus.get(inst.corpus, 0) + 1
    return {
        "dry_run": True,
        "seed": SEED.name,
        "instances": len(insts),
        "by_corpus": by_corpus,
        "scenarios": sorted({i.type for i in insts}),
        "variants": [VARIANT_LABELS[v] for v in variants],
        "status": "ready",
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="72 条样例上的 Planner–Critic 消融实验")
    ap.add_argument("--suite", choices=["smoke", "full"], default="full", help="默认跑完整 72 条样例")
    ap.add_argument("--mode", choices=["real"], help="Required for live runs. Omit with --dry-run.")
    ap.add_argument("--variants", default="no_review,planner_only,full",
                    help="逗号分隔的消融配置：no_review,planner_only,full")
    ap.add_argument("--only", default="", help="仅跑指定场景，如 T1,T6,T12")
    ap.add_argument("--corpus", default="", help="仅跑指定城市语料：dt 或 sh")
    ap.add_argument("--model", default="deepseek-chat", help="覆盖 LLM_MODEL")
    ap.add_argument("--keep", action="store_true", help="保留实例沙箱目录")
    ap.add_argument("--dry-run", action="store_true", help="仅验证 72 条样例加载与消融钩子，不实际发起模型调用")
    ap.add_argument("--out", default="", help="输出目录（默认 results/ablation_<suite>_<timestamp>）")
    args = ap.parse_args()

    variants = [v.strip() for v in args.variants.split(",") if v.strip()]
    unknown = [v for v in variants if v not in VARIANTS]
    if unknown:
        raise SystemExit(f"不支持的消融配置：{unknown}；可选：{list(VARIANTS)}")

    insts = grid(args.suite)
    if args.only:
        want = {x.strip().upper() for x in args.only.split(",") if x.strip()}
        insts = [i for i in insts if i.type in want]
    if args.corpus:
        insts = [i for i in insts if i.corpus == args.corpus]

    if args.dry_run:
        info = dry_run_check(insts, variants)
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return

    if args.mode != "real":
        ap.error("Select --mode real for ablations or --dry-run to check the wiring without API calls.")
    if args.model:
        os.environ["LLM_MODEL"] = args.model
    providers = use_mode(args.mode)
    from travel_agent.config import get_settings

    gs = get_settings()
    model_label = f"{gs.llm_provider}:{gs.llm_model}"
    stamp = time.strftime("%Y%m%d_%H%M%S")
    out_dir = Path(args.out) if args.out else ROOT / "results" / f"ablation_{args.suite}_{stamp}"
    out_dir.mkdir(parents=True, exist_ok=True)

    all_rows: dict[str, list[dict]] = {}
    summaries: dict[str, dict[str, Any]] = {}

    for variant in variants:
        label = VARIANT_LABELS[variant]
        print(f"\n[ablation:{variant}] {label} — {len(insts)} 条样例 (mode={args.mode}, model={model_label})",
              flush=True)
        v_rows: list[dict] = []
        jsonl_path = out_dir / f"{variant}.jsonl"
        with ablation_context(variant), jsonl_path.open("w", encoding="utf-8") as stream:
            for idx, inst in enumerate(insts, 1):
                row = run_eval.evaluate(inst, mode=args.mode, keep=args.keep)
                row["ablation_variant"] = variant
                v_rows.append(row)
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")
                stream.flush()
                print(f"  [{idx}/{len(insts)}] {inst.id} hard={row['check']['hard']} "
                      f"silent={row['check']['silent_hard']} {row['elapsed_s']}s", flush=True)
                if row["quota_exhausted"]:
                    print("\n高德配额用尽（OVER_LIMIT），当前变体评测中止。", flush=True)
                    break
        if len(v_rows) != len(insts) or any(r["quota_exhausted"] or r["task"].get("exception") for r in v_rows):
            raise SystemExit("Incomplete variant. Inspect the case log before comparing systems.")
        all_rows[variant] = v_rows
        summaries[variant] = summarize_variant(variant, v_rows)
        (out_dir / f"{variant}.json").write_text(
            json.dumps({"variant": variant, "label": label, "summary": summaries[variant], "rows": v_rows},
                       ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    paired: dict[str, dict[str, Any]] = {}
    if "full" in all_rows:
        for other in ("no_review", "planner_only"):
            if other in all_rows and len(all_rows[other]) == len(all_rows["full"]):
                paired[f"Full vs. {VARIANT_LABELS[other]}"] = eval_report.mcnemar(all_rows["full"], all_rows[other])

    meta = {
        "suite": args.suite,
        "mode": args.mode,
        "run_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "n_instances": len(insts),
        "model": model_label,
        "providers": providers,
        "variants": variants,
    }
    summary_doc = {"meta": meta, "summaries": summaries, "paired_mcnemar": paired}
    (out_dir / "ablation_summary.json").write_text(
        json.dumps(summary_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    md_text = render_markdown(meta, summaries, paired)
    (out_dir / "ablation_summary.md").write_text(md_text, encoding="utf-8")
    print("\n" + md_text)
    print(f"消融结果已写入：{out_dir}")


if __name__ == "__main__":
    main()
