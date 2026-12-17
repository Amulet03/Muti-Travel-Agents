#!/usr/bin/env bash
# Usage: bash scripts/reproduce.sh [fixture|real|ablation] [smoke|full]
set -euo pipefail
cd "$(dirname "$0")/.."
py=${PYTHON:-python3}
if [[ -z ${PYTHON:-} && -x .venv/bin/python ]]; then py=.venv/bin/python; fi
mode=${1:-fixture}
suite=${2:-smoke}
case "$suite" in smoke|full) ;; *) echo "Choose smoke or full" >&2; exit 2;; esac
if [[ "$mode" == fixture ]]; then
    if [[ "$suite" != smoke ]]; then
        echo "Offline checks support smoke only. For 72 live cases see docs/evaluation.md." >&2
        exit 2
    fi
    exec "$py" eval/run_offline_eval.py
fi
case "$mode" in real|ablation) ;; *) echo "Choose fixture, real or ablation" >&2; exit 2;; esac
: "${MULTITRAVEL_SEED:?Export MULTITRAVEL_SEED pointing to your local seed .db}"
: "${LLM_MODEL:?Export the same LLM_MODEL for all live runs}"
args=(--mode real --suite "$suite" --model "$LLM_MODEL")
if [[ "$mode" == ablation ]]; then
    "$py" eval/run_ablation.py "${args[@]}" --out "results/ablation/$suite"
    exit
fi
"$py" eval/run_eval.py "${args[@]}" --out "results/ours/$suite"
for variant in b0 b1 b1_max; do
    "$py" eval/run_baselines.py "${args[@]}" "--${variant/_/-}" --out "results/$variant/$suite"
    "$py" eval/report.py "results/ours/$suite.jsonl" --baseline "results/$variant/$suite.jsonl" \
        --out "results/comparison/${suite}_$variant"
done
"$py" eval/make_figures.py --suite "$suite"
if [[ "$suite" == full ]]; then
    "$py" eval/run_baselines.py --mode real --model "$LLM_MODEL" --suite smoke --b1-force --out results/b1_force/smoke
fi
