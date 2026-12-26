"""
eo_brain/agent/result_rows.py - The rows of a query result as a model reads them.

A bare array leaves the model to pair each value with a column, and it gets
that wrong: a coverage percentage next to a NULL area was read out as hectares.
So every row is an object, the units that the column names carry are spelled
out, and NULL is explained.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Sequence

NULL_NOTE = (
    "null = not recorded: there is no figure. Say so; never give the value of another column in its place."
)
_PERCENT = "percent, already out of 100: 0.19 means 0.19%"
# First match wins: a name with both a percentage and an area token is a percentage.
_UNITS = (
    ("pct", _PERCENT), ("percent", _PERCENT),
    ("ha", "hectares"), ("km2", "square kilometres"), ("m2", "square metres"),
)


def _unique(columns: Sequence[str]) -> List[str]:
    """Column names with _2, _3 on repeats, so that no value hides another."""
    names: List[str] = []
    for column in columns:
        name, n = str(column), 1
        while name in names:
            n += 1
            name = f"{column}_{n}"
        names.append(name)
    return names


def rows_for_model(columns: Sequence[str], rows: Sequence[Sequence[Any]]) -> Dict[str, Any]:
    """The "rows" of a tool response, with "units" and "null_note" when they apply."""
    names = _unique(columns)
    out: Dict[str, Any] = {"rows": [dict(zip(names, row)) for row in rows]}
    units = {}
    for name in names:
        tokens = set(re.split(r"[^a-z0-9]+", name.lower()))
        unit = next((unit for token, unit in _UNITS if token in tokens), None)
        if unit:
            units[name] = unit
    if units:
        out["units"] = units
    if any(value is None for row in rows for value in row):
        out["null_note"] = NULL_NOTE
    return out
