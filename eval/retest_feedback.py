"""Verify the review handoff offline or run 72 live cases against a local trace.

.venv/bin/python eval/retest_feedback.py
.venv/bin/python eval/retest_feedback.py --live
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
RESULTS = ROOT / "results"
BASE = RESULTS / "ours" / "full.jsonl"
OUTPUT = RESULTS / "critic_feedback"
MODEL = os.environ.get("LLM_MODEL") or "deepseek-chat"


def read_rows(path):
    with path.open() as stream:
        return [json.loads(line) for line in stream if line.strip()]


def stats(rows):
    counts = Counter(dict.fromkeys((
        "retry_calls", "with_feedback", "retry_batches", "repeated", "retry_edited",
        "retry_finish", "initial_unchanged", "repeat_unchanged", "different_unchanged",
        "proposals", "executed", "batches", "unchanged", "tool_errors_or_rejected",
    ), 0))
    for row in rows:
        agent = row.get("agent") or {}
        counts["cases"] += 1
        counts["real_cases"] += agent.get("mode") == "real"
        counts["exceptions"] += "exception" in row["task"]
        counts["route_fallbacks"] += row.get("route_fallbacks", 0)
        counts["hard_zero"] += row["check"]["hard"] == 0
        counts["tokens"] += row["calls"]["tokens_in"] + row["calls"]["tokens_out"]
        prev = None
        for e in agent.get("trace", []):
            if e["stage"] not in ("planner", "tools"):
                continue
            if e["round"] > 0:
                counts["retry_calls"] += 1
                counts["with_feedback"] += e.get("feedback_from_round") == e["round"] - 1
            if e["stage"] == "planner":
                counts["retry_finish"] += e["round"] > 0
                continue
            if e.get("error") or not e["accepted"]:
                counts["tool_errors_or_rejected"] += 1
                continue
            executed = sum(r.startswith("已") for r in e["results"])
            signature = [(a["action"], a["target_ids"], a["scope"]) for a in e["actions"]]
            counts["proposals"] += len(signature)
            counts["executed"] += executed
            counts["batches"] += 1
            counts["unchanged"] += executed == 0
            if executed == 0:
                if prev is None:
                    counts["initial_unchanged"] += 1
                else:
                    counts["repeat_unchanged" if signature == prev else "different_unchanged"] += 1
            if prev is not None:
                counts["retry_batches"] += 1
                counts["repeated"] += signature == prev
                counts["retry_edited"] += executed > 0
            prev = signature
    for key, numerator, denominator in [
        ("repeat_pct", "repeated", "retry_batches"),
        ("retry_edited_pct", "retry_edited", "retry_calls"),
        ("execution_pct", "executed", "proposals"),
        ("unchanged_pct", "unchanged", "batches"),
    ]:
        counts[key] = round(100 * counts[numerator] / counts[denominator], 2) if counts[denominator] else None
    return dict(counts)


def replay(rows):
    """Replay archived replies and tool results. Test prompt delivery, not behavior."""
    from travel_agent.planning import dual
    from travel_agent.models import Itinerary
    from travel_agent.llm import client
    counts = Counter()
    marker = "上轮评审与执行记录（JSON）：\n"
    for row in rows:
        events = row["agent"]["trace"]
        it = Itinerary.model_validate(row["itinerary"])
        ctx = dual.PlanContext(trip_id=it.trip_id, city=it.city, dates=[d.date for d in it.days],
                               people=2, reqs=[], stops=[], hotels=[], hub=None)
        prompts = []
        agent_replies = iter(events)
        tool_replies = [r for e in events if e["stage"] == "tools" for r in e["results"]]

        def recorded_model(task, system, user, replay_id=""):
            event = next(agent_replies)
            if task == "planner.actions":
                prompts.append(user)
                reply = {"actions": event["actions"], "note": event.get("note", "")}
            else:
                reply = dual.Critique.model_validate(event).model_dump()
            return json.dumps(reply, ensure_ascii=False), client.Usage()

        # The original drafts are not archived. Hold the saved snapshot constant
        # and inject past outcomes so no new itinerary or model score is inferred.
        with patch.object(client, "get_llm") as model, patch("travel_agent.storage.db.get_store"), \
                patch.object(dual, "apply_action", side_effect=tool_replies), \
                patch.object(dual, "_finalize", return_value=(it.days, [])), \
                patch.object(dual, "run_validate", return_value=it.violations):
            model.return_value.is_real = False
            model.return_value.complete.side_effect = recorded_model
            _, info = dual.run_dual(None, "test", it.trip_id, ctx, it, None, None, [],
                                    critic=dual.default_critic)
        expected = [e for e in events if e["stage"] in ("tools", "planner")]
        if info["mode"] != "test-double" or len(prompts) != len(expected) or marker in prompts[0]:
            raise ValueError(f"{row['id']}: unexpected planner calls or first-round leakage")
        counts["clean_first_prompts"] += 1
        for n, prompt in enumerate(prompts[1:], 1):
            previous = next(e for e in events if e["stage"] == "critic" and e["round"] == n-1)
            data = json.loads(prompt.split(marker, 1)[1])
            history = [{"round": e["round"], "action": a["action"], "target_ids": a["target_ids"],
                        "scope": a["scope"], "result": r}
                       for e in expected[:n] for a, r in zip(e["actions"], e["results"], strict=True)]
            review = {k: previous[k] for k in ("verdict", "issues", "evidence", "requested_fix")}
            if data["critic"] != review or data["attempts"] != history or review["verdict"] != "revise":
                raise ValueError(f"{row['id']} round {n}: feedback mismatch")
            counts["verified_retries"] += 1
            counts["with_requested_fix"] += bool(review["requested_fix"])
    return dict(counts)


def live(rows):
    # Preflight before launching the paid run. Never accept a rule-only run as a model comparison.
    from evalkit.env import use_mode
    os.environ["LLM_MODEL"] = MODEL
    use_mode("real")
    from travel_agent.llm.client import get_llm
    from travel_agent.config import get_settings
    llm = get_llm()
    s = get_settings()
    if not llm.is_real or llm.name != f"openai_compat:{MODEL}" or not s.amap_key or s.map_provider != "amap":
        raise SystemExit("缺少 OpenAI 兼容模型或高德配置，未开始评测。")
    try:
        reply, _ = llm.complete("preflight", '只返回 JSON 对象 {"ok": true}。', "连通性测试")
        if json.loads(reply).get("ok") is not True:
            raise ValueError("preflight")
    except Exception as exc:
        raise SystemExit(f"{llm.name} 连通性检查失败 ({type(exc).__name__})，未生成真实重测成绩。") from None
    output = OUTPUT / datetime.now().strftime("live_%Y%m%d_%H%M%S")
    output.mkdir()
    base = output / "full"
    cmd = [sys.executable, "eval/run_eval.py", "--mode", "real", "--suite", "full",
           "--model", MODEL, "--out", str(base)]
    subprocess.run(cmd, cwd=ROOT, check=True)
    new = read_rows(base.with_suffix(".jsonl"))
    result = stats(new)
    metadata = json.loads(base.with_suffix(".json").read_text())
    if (metadata["model"] != llm.name or result["route_fallbacks"] or
            Counter(r["id"] for r in new) != Counter(r["id"] for r in rows) or
            result["real_cases"] != len(rows) or result["exceptions"] or
            any(r["quota_exhausted"] or r["mode"] != "real" for r in new) or
            result.get("with_feedback", 0) != result.get("retry_calls", 0)):
        raise SystemExit(f"运行不完整、发生降级或反馈缺失，请核查 {base}.jsonl")
    return output / "comparison.json", {"model": MODEL, "baseline": stats(rows), "live": result}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="用原模型和原 72 例联网重测，消耗 API 额度")
    parser.add_argument("--input", type=Path, default=BASE, help="Local full run with recorded model traces")
    args = parser.parse_args()
    if not args.input.is_file():
        parser.error("Supply an existing full run via --input. See docs/evaluation.md.")
    OUTPUT.mkdir(parents=True, exist_ok=True)
    rows = read_rows(args.input)
    if len({r["id"] for r in rows}) != 72 or len(rows) != 72:
        raise SystemExit("基线样本不完整")
    if any((row.get("agent") or {}).get("mode") != "real" for row in rows):
        parser.error("Replay requires real traces, not fixture output.")
    if args.live:
        path, report = live(rows)
    else:
        path = OUTPUT / "handoff.json"
        report = {"mode": "offline_prompt_verification_only", "baseline": stats(rows), "handoff": replay(rows)}
    text = json.dumps(report, indent=2, ensure_ascii=False)
    path.write_text(text + "\n")
    print(text, path, sep="\n")
