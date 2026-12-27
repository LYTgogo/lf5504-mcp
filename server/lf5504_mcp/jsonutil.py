"""Small JSON helpers shared by the MCP server and the tools."""

from __future__ import annotations

import math
from typing import Any


def json_safe(value: Any) -> Any:
    """Return a copy of *value* that is guaranteed to be strict JSON.

    Bridge snapshots may contain ``NaN``/``Infinity`` from sensors or computed
    values.  Those are not valid JSON, so they are replaced with ``None``
    (JSON ``null``) before the object is written to stdout.  ``dict`` keys are
    converted to strings; tuples become lists.
    """
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(key): json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]
    if isinstance(value, (str, int, bool)) or value is None:
        return value
    # Fall back to a string representation for unknown bridge/tool objects.
    return str(value)
