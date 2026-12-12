"""Only synthetic campaigns and local test doubles enter the briefing benchmark."""

import json
import sys
from types import SimpleNamespace

import pytest

from backend.core.model_briefing import build_model_briefing
from scripts import benchmark_first_briefing as benchmark


def test_benchmark_controls_cross_the_parser_without_spoilers():
    cases = {}
    for case in benchmark.CASES:
        briefing = benchmark.synthetic_briefing(case)
        assert "Unseen Cobalt Empire" not in json.dumps(briefing)
        assert briefing["meta"]["date"] == case.date
        model = build_model_briefing(briefing)["model_context"]
        assert ("nomad_economy" in model) == case.nomadic
        estimates = model.get("economy", {}).get("resource_estimates", [])
        cases[case.name] = [row["months_at_current_rate"] for row in estimates]
    assert cases == {
        "baseline": [5],
        "updated": [10],
        "switched": [2],
        "unknown reserves": [],
        "surplus": [],
        "operational reserves": [],
    }


def test_benchmark_preserves_blinded_results_when_a_later_server_times_out(monkeypatch, tmp_path):
    output = tmp_path / "benchmark"
    calls = []
    closed = []

    def client(advisor_model, **kwargs):
        return SimpleNamespace(model=advisor_model, close=lambda: closed.append(advisor_model))

    def answer(companion, case, question):
        calls.append((companion.model, case.name))
        if len(calls) == 4:
            raise TimeoutError
        return SimpleNamespace(
            answer="Check ship upkeep.",
            elapsed=1,
            stats={"model": companion.model, "completion": {"attempts": 1}},
        )

    monkeypatch.setattr(benchmark, "Companion", client)
    monkeypatch.setattr(benchmark, "synthetic_briefing", lambda case: case)
    monkeypatch.setattr(benchmark, "ask", answer)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "benchmark",
            "--out",
            str(output),
            "--server-seed",
            "19",
            "--local-model",
            "8080/model-a",
            "--local-model",
            "8081/model-b",
        ],
    )
    with pytest.raises(TimeoutError):
        benchmark.main()
    assert calls == [
        ("model-a", "baseline"),
        ("model-b", "baseline"),
        ("model-b", "updated"),
        ("model-a", "updated"),
    ]
    assert set(closed) == {"model-a", "model-b"}
    answers = json.loads((output / "answers.json").read_text())
    key = json.loads((output / "key.json").read_text())
    assert len(answers) == 3 and answers.keys() == key.keys()
    assert "model-" not in json.dumps(answers)
    assert all(row["temperature"] == 1 and row["server_seed"] == 19 for row in key.values())
