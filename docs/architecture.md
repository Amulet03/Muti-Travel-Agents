# How an itinerary changes

The Next.js client in [frontend](../frontend) talks to the [FastAPI service](../travel_agent/api). The Streamlit interface in [app.py](../app.py) uses the same [trip service](../travel_agent/service.py). The service coordinates state transitions in [workflow.py](../travel_agent/graph/workflow.py).

## From notes to a draft

1. [Ingestion](../travel_agent/ingest) extracts links, reads note text and images, and matches candidate places. The user can resolve ambiguous matches and mark places as required, optional or excluded.
2. [Memory](../travel_agent/memory) tracks preferences and changes to trip requirements. The [feedback parser](../prompts/feedback_parser.md) maps a request into structured operations. Ambiguous edits can trigger clarification.
3. The [scheduler](../travel_agent/planning/scheduler.py) assigns visits and meals to day windows. [Providers](../travel_agent/providers) supply place, route, weather and hotel information. The [validator](../travel_agent/planning/validator.py) checks the draft against active requirements.

## Review and revision

The [review loop](../travel_agent/planning/dual.py) starts from a scheduled draft. The [Planner](../prompts/planner.md) can propose up to four actions per round. The executor applies them, rebuilds the schedule and reruns validation. It discards a candidate if it has more hard violations or fewer scheduled place entries than the preceding draft.

The [Critic](../prompts/critic.md) reviews accepted candidates. A pass ends review. A rejection restores the draft from before review. A revision request sends the issues, evidence, requested fix and prior action outcomes to the Planner on the next round.

Review allows an initial round and up to two retries. The loop checks a 60-second budget at round boundaries, so an in-flight request can extend the elapsed time. A model failure can trigger a rule-based fallback. Inspect the trace for degraded runs when comparing variants. Fixture mode bypasses live review.

## State and evaluation

The service separates drafts from confirmed itineraries. [Storage](../travel_agent/storage) keeps versions and requirements in SQLite. LangGraph checkpoints let the workflow resume after user input. [Nightly checks](../travel_agent/scheduler) can trigger review when new information affects an itinerary.

The [evaluation sandbox](../eval/evalkit/env.py) creates a separate database per case. The [evaluation checker](../eval/evalkit/checkers.py) inspects the returned plan independently of the application validator. This allows the same checks to run on direct-generation baselines.
