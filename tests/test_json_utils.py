"""JSON written to storage and prompts stays compact, readable and valid."""

import json
from datetime import date

from backend.core.json_utils import json_dumps


def test_output_is_compact_and_keeps_non_ascii_text():
    assert json_dumps({"name": "Königreich 帝国", "ids": (1, 2)}) == (
        '{"name":"Königreich 帝国","ids":[1,2]}'
    )


def test_values_json_cannot_hold_become_null():
    data = {"rate": float("nan"), "nested": [float("inf"), {"low": -float("inf")}, 1.5]}

    assert json_dumps(data) == '{"rate":null,"nested":[null,{"low":null},1.5]}'


def test_default_and_indent_are_supported():
    text = json_dumps({"day": date(2230, 1, 2)}, default=str, indent=2)

    assert text == '{\n  "day": "2230-01-02"\n}'
    assert json.loads(text) == {"day": "2230-01-02"}
