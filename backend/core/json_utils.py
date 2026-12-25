"""Compact JSON output for storage and prompts."""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from typing import Any


def _finite(value: Any) -> Any:
    """Copy ``value`` with NaN and infinities, which JSON cannot hold, as None."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {key: _finite(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_finite(item) for item in value]
    return value


def json_dumps(
    obj: Any,
    *,
    default: Callable[[Any], Any] | None = None,
    indent: int | None = None,
) -> str:
    """Serialize ``obj`` to JSON, keeping non-ASCII text as written.

    Output is compact unless ``indent`` is given. NaN and infinities become null.
    """

    def dump(value: Any) -> str:
        return json.dumps(
            value,
            default=default,
            indent=indent,
            ensure_ascii=False,
            separators=(",", ":") if indent is None else None,
            allow_nan=False,
        )

    try:
        return dump(obj)
    except ValueError:
        return dump(_finite(obj))
