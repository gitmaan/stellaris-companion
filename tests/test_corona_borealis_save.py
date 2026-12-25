"""A Stellaris 4.6 save reaches the Advisor with the 4.6 rules, not an unsupported notice.

The save is synthetic. It proves the version is carried from the save to the prompt,
not that every field of a real 4.6 save is read.
"""

from __future__ import annotations

import pytest

from tests.report_regressions._synthetic import (
    advisor_request,
    country,
    ingest_synthetic_save,
    synthetic_meta,
)

SECTIONS = {
    "player": [{"name": "Player", "country": "0"}],
    "country": {
        "0": country(
            "Synthetic Concord",
            government={"type": "gov_democracy", "authority": "auth_democratic", "civics": []},
            ethos={"ethic": "ethic_fanatic_egalitarian"},
        )
    },
}


@pytest.mark.parametrize(
    "version,has_surplus_rule",
    [("Corona Borealis v4.6.1", False), ("Corona Borealis v4.6.2", True)],
)
def test_a_46_save_gets_the_rules_of_its_own_version(
    monkeypatch, tmp_path, version, has_surplus_rule
):
    payload = ingest_synthetic_save(
        monkeypatch,
        tmp_path,
        SECTIONS,
        meta=synthetic_meta(name="Synthetic Concord", version=version),
    )
    companion, system_prompt, _ = advisor_request(
        monkeypatch, payload, "My alloy stockpile is full. What does the surplus policy do?"
    )
    # Rules chosen for the question travel beside it, in the user prompt.
    prompt = f"{system_prompt}\n{companion._advisor_generator.request['user_prompt']}"

    assert payload["meta"]["version"] == version
    assert "No verified mechanics pack covers" not in prompt
    assert ("Automatically Sell Surpluses" in prompt) is has_surplus_rule
