# Evaluating MultiTravel

## Inputs and case selection

[The task grid](../eval/evalkit/tasks.py) combines 12 tasks with four Datong-area profiles and two Shanghai profiles. The full suite contains 72 cases. The smoke suite uses only the first profile for each task. Each case starts with a fresh database and fixed trip dates.

| Case | User request or event |
| --- | --- |
| T1–T3 | Initial plan, infeasible budget, ambiguous edit |
| T4–T6 | Remove a stop, move activities to another day, add a stop |
| T7–T9 | Change a hotel limit, withdraw a preference, change arrival or departure time |
| T10–T12 | Rain, venue closure, a sequence of edits |

[places.json](../eval/seeds/places.json) contains the corpus, city, name and category of 129 candidate places. Where available, it also retains structured branch, dining, price, time, duration and access hints. Treat these as historical inputs, not current travel advice. The public seed omits personal records, original notes, service logs and cached provider responses. The [corpus builder](../eval/evalkit/corpus.py) uses bundled demonstration points where available and a fixed grid elsewhere. Distances on this grid have no geographic interpretation.

[demo_data](../demo_data) contains synthetic notes, service fixtures and fixed extraction responses for replay tests. These are test inputs. External source images are excluded. To check OCR on public pages where permitted, run `python eval/run_live_checks.py` followed by `python eval/run_real_ocr_check.py`. Page availability varies. [The OCR references](../eval/real_ocr_gold.json) were automatically extracted and have not been independently verified.

## Offline checks

After [installation](../README.md#run-the-offline-checks), run the following commands from the repository root.

```bash
bash scripts/reproduce.sh fixture smoke
python eval/run_ablation.py --suite full --dry-run
```

The first command runs the same 12 checks as `python eval/run_offline_eval.py`. Each uses the first Datong profile and a fresh temporary database built from public inputs, even if a private seed is configured. To inspect individual workflows, run `python eval/run_eval.py --mode fixture --only T4,T6`.

Each check verifies that the workflow produces a plan, handles the selected event or edit, and reports hard conflicts. For example, a request to add an infeasible stop can return an explanation and leave the itinerary unchanged. The console shows the final workflow state, including blocked edits. These checks produce no scores, plots or saved results.

The second command inspects task definitions and ablation hooks without executing the 72 cases. Live experiments require the configuration below. Repeated live runs with the same output paths overwrite prior results.

## Live evaluation

Live runs can incur substantial API charges. Use only services and data for which you have permission to perform the lookups and retain the required records.

1. Set `LLM_PROVIDER=openai_compat`, `LLM_API_KEY` and the provider's `LLM_BASE_URL` in the root `.env`. Set `MAP_PROVIDER=amap` and `AMAP_KEY`. Keep `WEATHER_PROVIDER=fixture` for fixed weather scenarios. Leave optional cookies and hotel credentials blank unless needed.
2. Build a private seed using one of the options below. For a name lookup, inspect the match counts before continuing. Missing or ambiguous matches can change the experiment. For a local import, the trip needs the places referenced by the task grid. The seed builder refuses to overwrite an existing database.
3. Export the absolute seed path and a model identifier supported by your endpoint. All methods should use the same model, weather setting and seed. The example model name can be replaced.

```bash
python eval/seed.py --resolve
# Alternative for a compatible local trip
# python eval/seed.py --src data/travel.db --trip-id YOUR_TRIP_ID

export MULTITRAVEL_SEED="$PWD/private/corpus.db"
export LLM_MODEL=deepseek-chat
bash scripts/reproduce.sh real smoke
bash scripts/reproduce.sh real full
bash scripts/reproduce.sh ablation full
```

You can also set `MULTITRAVEL_SEED` to an existing authorized SQLite seed with trips `seed:dt` and `seed:sh`. Keep that database private. Fresh map matches, provider updates, API failures and model sampling can change the outcome. The public inputs cannot reconstruct a historical service snapshot.

## Comparisons

| Method | What runs |
| --- | --- |
| B0 | Direct itinerary generation from the task and places |
| B1 | Model with place, route and weather tools |
| B1-max | B1 with a self-check and explicit fields for unmet requests and violations |
| B1-force | Tool-use check requiring at least two place lookups and one route lookup, run on the smoke suite after a full comparison |
| MultiTravel | Scheduling, validation, revision and Planner–Critic review |

The main runner writes into `results/ours/`, `results/b0/`, `results/b1/` and `results/b1_max/`. The comparison reports are in `results/comparison/`. The ablation runner compares the scheduler without review, Planner with action execution and guards, and the full review loop. It writes paired case comparisons to `results/ablation/`.

To regenerate one comparison or the plots from a completed full run, use the following commands.

```bash
python eval/report.py results/ours/full.jsonl --baseline results/b1_max/full.jsonl --out results/comparison/full_b1_max
python eval/make_figures.py --suite full
```

## Reading the metrics

| Metric | Definition |
| --- | --- |
| Pass | Fraction of cases with zero hard violations according to the independent checker |
| Disclosure | Fraction of cases with zero unreported hard violations. A disclosed violation can still fail Pass. |
| Coverage | Scheduled must-visits plus those with a valid explanation, divided by all must-visits across cases. A rejected explanation receives no credit. |
| Scheduled | Fraction of must-visits actually in the plan |
| Strict completion | Task succeeds, no hard violation remains, and at most one unrelated change is recorded. The infeasible-budget task T2 is excluded. |
| Transfer feasibility | Fraction of checked travel legs that fit the available gap with one minute of tolerance. The transfer plot requires routed legs in each method. |
| Execution | Fraction of proposed actions recorded as executed in accepted batches. Several actions may belong to one case. |

Direct-generation baselines lack the interactive edit history. The report uses zero hard violations as a proxy for their completion. Use shared feasibility checks for cross-system comparisons and task completion for within-workflow ablations.

Inspect case logs for exceptions, route fallbacks, missing model calls and quota errors before reporting results. Record the checkout revision, provider/model version, date, seed checksum, settings and run command. Preserve local outputs before repeating a run. Generated files, provider data and credentials are excluded from version control.
