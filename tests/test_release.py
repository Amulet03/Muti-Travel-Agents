"""Contracts for the public corpus and prompt resources."""
import json
from pathlib import Path

from travel_agent.prompts import read_prompt

ROOT = Path(__file__).resolve().parents[1]


def test_public_inputs_have_no_user_or_provider_fields():
    rows = json.loads((ROOT / "eval/seeds/places.json").read_text(encoding="utf-8"))
    assert len(rows) == 129
    assert {r["corpus"] for r in rows} == {"dt", "sh"}
    required = {"corpus", "name", "city", "category"}
    hints = {"city_candidates", "branch", "address_hint", "dishes", "price_hints",
             "time_hints", "duration_hints", "not_recommended", "conditions"}
    assert all(required <= set(r) <= required | hints for r in rows)
    assert any(r.get("duration_hints") for r in rows)


def test_system_instructions_load_independently_of_working_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    read_prompt.cache_clear()
    assert "Planner" in read_prompt("planner")
    assert "Critic" in read_prompt("critic")
    assert "ops" in read_prompt("feedback_parser")


def test_false_explanation_does_not_increase_coverage():
    from eval import report, run_baselines, run_eval

    must = {"must_total": 4, "scheduled": 1, "explained": ["a"], "silent": ["b"], "false_reason": ["c"]}
    row = {"id": "sample", "type": "T1", "title": "plan", "elapsed_s": 1, "error": None,
           "check": {"hard": 2, "silent_hard": 1, "must": must}, "meta": {},
           "calls": {"calls": 0, "tokens_in": 0, "tokens_out": 0},
           "task": {}, "final": {"adopted": False}}
    for module in (run_eval, run_baselines, report):
        assert module.summarize([row])["must_coverage"] == 50
    assert report.summarize([row])["must_scheduled_rate"] == 25


def test_offline_smoke_does_not_write_scores(tmp_path, monkeypatch, capsys):
    import socket
    import sys
    from eval import run_eval
    from evalkit import env

    def no_network(*args, **kwargs):
        raise AssertionError("Network access during offline checks")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    monkeypatch.setattr(env, "SEED", tmp_path / "missing-private.db")
    monkeypatch.setattr(run_eval, "ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["run_eval.py", "--mode", "fixture", "--suite", "smoke"])
    run_eval.main()
    output = capsys.readouterr().out
    assert output.count("OK T") == 12
    assert "Completed 12 workflow checks." in output
    assert not (tmp_path / "results").exists()


def test_offline_commands_reject_benchmark_and_ablation(monkeypatch):
    import sys
    import pytest
    from eval import run_eval, run_ablation

    for runner, args in [
        (run_eval, ["--suite", "full", "--mode", "fixture"]),
        (run_eval, ["--mode", "fixture", "--out", "discard"]),
        (run_ablation, ["--mode", "fixture", "--suite", "smoke"]),
        (run_ablation, []),
    ]:
        monkeypatch.setattr(sys, "argv", ["runner", *args])
        with pytest.raises(SystemExit) as error:
            runner.main()
        assert error.value.code == 2


def test_offline_check_catches_step_errors_and_unreported_conflicts():
    import pytest
    from eval.run_offline_eval import check_case

    row = {"task": {}, "steps": [{"status": "exception", "step": "plan", "error": "unexpected"}],
           "final": {"days": 3, "items": 4}, "check": {"silent_hard": 1}}
    with pytest.raises(RuntimeError, match="unexpected"):
        check_case(row)
    row["steps"] = [{"step": "plan", "status": "saved"}]
    with pytest.raises(RuntimeError, match="undisclosed"):
        check_case(row)
