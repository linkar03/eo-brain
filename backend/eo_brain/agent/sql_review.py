"""
eo_brain/agent/sql_review.py - Review of SQL the gate has already accepted.

This is NOT a security layer: SQLGate and the database role decide what may
run. The review catches queries that would run fine and still give a wrong or
unreadable answer (rows multiplied by a join, a place filter that matches
nothing, a period that loses its last day, a figure without the unit, the
threshold or the zone size that qualifies it).
Each finding is worded for the model that wrote the query.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Iterator, List, Optional, Set

import sqlglot
from sqlglot import exp

logger = logging.getLogger(__name__)

# Views with many rows per analysis: joining two of them multiplies the rows.
MANY_ROWS = frozenset({
    "alert_areas", "analysis_severity_summary", "index_value_distribution", "severity_areas",
})
_SCHEMA = "agent"
# Aggregates whose result changes when rows are repeated (min and max do not).
_ADDITIVE = (exp.Count, exp.Sum, exp.Avg, exp.Stddev)
_COMPARISONS = (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Between, exp.In)
_ZONE_SIZE_COLUMNS = ("min_zone_area_m2", "small_patches_left_out")
_TIMESTAMPS = frozenset({"created_at", "completed_at", "window_start", "window_end"})
_DATE_ONLY = re.compile(r"\s*\d{4}-\d{2}-\d{2}\s*")
_AREA_UNITS = ("ha", "km2", "m2")
_PERCENT_UNITS = ("pct", "percent")


@dataclass(frozen=True)
class Finding:
    code: str
    message: str
    blocking: bool


_FAN_OUT = Finding("fan_out", (
    "Joining two views with many rows per analysis multiplies the rows, so sums and counts come out too "
    "high: compute each measure in its own scalar subquery on analysis_id."
), True)
_EXACT_PLACE = Finding("exact_place", (
    "Stored place names are longer than what users write: use location_name ILIKE '%name%'."
), True)
_THRESHOLD = Finding("threshold_missing", (
    "The query filters on an index value but does not return the threshold: add it as a column, e.g. "
    "0.65 AS threshold (for a range, threshold_from and threshold_to)."
), False)
_ZONE_SIZE = Finding("zone_size_missing", (
    "A zone count needs its minimum zone size: also return columns named min_zone_area_m2 and "
    "small_patches_left_out from agent.analyses."
), False)
_ZONE_AREA = Finding("zone_area", (
    "This is only the area of the mapped zones; hectares of a severity, of anomalies or of water are in "
    "agent.severity_areas. Send the same query again only if the question is about the zones or polygons "
    "themselves (their area, or a comparison of them), naming the column mapped_zones_area_ha."
), False)
_DAY_CUT_OFF = Finding("day_cut_off", (
    "created_at, completed_at, window_start and window_end are timestamps, and the last day of a window ends "
    "at 23:59:59, so <= or BETWEEN with a date loses that day: use < the next day."
), True)
_UNIT_MISSING = Finding("unit_missing", (
    "Keep the unit in the name of every figure: a percentage ends in _pct, an area in _ha, _km2 or _m2."
), False)


def review(sql: str) -> List[Finding]:
    """The findings on one gate-accepted query. Never raises: on an unexpected error it finds nothing."""
    try:
        return _Review(sqlglot.parse_one(sql, read="postgres")).findings()
    except Exception as e:
        logger.warning(f"SQL review failed, skipped: {type(e).__name__}: {e}")
        return []


def _name(identifier: Optional[exp.Expression]) -> str:
    return str(identifier.name).lower() if identifier is not None else ""


def _scope(node: exp.Expression) -> Optional[exp.Select]:
    """The SELECT a node belongs to."""
    parent = node.parent
    while parent is not None and not isinstance(parent, exp.Select):
        parent = parent.parent
    return parent


def _sources(select: exp.Select) -> List[exp.Expression]:
    from_ = select.args.get("from_") or select.args.get("from")
    head = [from_.this] if from_ is not None else []
    return head + [join.this for join in select.args.get("joins") or []]


def _in_projection(node: exp.Expression) -> bool:
    """Whether the node is part of what its SELECT returns (not of a filter or an ordering)."""
    child = node
    while child.parent is not None:
        if isinstance(child.parent, exp.Select):
            return child.arg_key == "expressions"
        child = child.parent
    return False


def _cte(table: exp.Table) -> Optional[exp.Expression]:
    """The query of the CTE an unqualified table name refers to."""
    name = _name(table.this)
    node: Optional[exp.Expression] = table
    while node is not None:
        with_ = node.args.get("with_") or node.args.get("with")
        if isinstance(with_, exp.With):
            for cte in with_.expressions:
                if cte.alias.lower() == name and not _is_inside(table, cte):
                    return cte.this
        node = node.parent
    return None


def _is_inside(node: exp.Expression, ancestor: exp.Expression) -> bool:
    parent: Optional[exp.Expression] = node
    while parent is not None:
        if parent is ancestor:
            return True
        parent = parent.parent
    return False


def _collapses(select: exp.Select) -> bool:
    """Whether a SELECT returns one row per group instead of one per source row."""
    if select.args.get("group"):
        return True
    return any(
        _scope(agg) is select and _in_projection(agg) and not isinstance(agg.parent, exp.Window)
        for agg in select.find_all(exp.AggFunc)
    )


def _many(source: exp.Expression) -> List[str]:
    """The many-rows views whose rows a FROM item passes on, one entry per occurrence."""
    if isinstance(source, exp.Table):
        if source.args.get("db") is not None:
            name = _name(source.this)
            return [name] if _name(source.args.get("db")) == _SCHEMA and name in MANY_ROWS else []
        query = _cte(source)
        return _many_query(query) if query is not None else []
    if isinstance(source, exp.Subquery):
        return _many_query(source.this)
    return []


def _many_query(query: exp.Expression) -> List[str]:
    if isinstance(query, exp.Subquery):
        return _many_query(query.this)
    if isinstance(query, (exp.Union, exp.Except, exp.Intersect)):
        # Rows of both sides are stacked, not multiplied.
        return max(_many_query(query.this), _many_query(query.expression), key=len)
    if not isinstance(query, exp.Select) or _collapses(query):
        return []
    return [name for source in _sources(query) for name in _many(source)]


def _column_views(column: exp.Column) -> Set[str]:
    """The many-rows views a column can come from, looking outwards for correlated names."""
    qualifier = column.table.lower()
    select = _scope(column)
    while select is not None:
        sources = _sources(select)
        if qualifier:
            sources = [s for s in sources if s.alias_or_name.lower() == qualifier]
        if sources:
            return {name for source in sources for name in _many(source)}
        select = _scope(select)
    return set()


def _is_number(node: Optional[exp.Expression]) -> bool:
    while isinstance(node, (exp.Neg, exp.Paren, exp.Cast)):
        node = node.this
    return isinstance(node, exp.Literal) and not node.is_string


def _unwrap(node: exp.Expression) -> exp.Expression:
    while isinstance(node, exp.Paren):
        node = node.this
    return node


def _is_timestamp_column(node: exp.Expression) -> bool:
    node = _unwrap(node)
    return isinstance(node, exp.Column) and node.name.lower() in _TIMESTAMPS


def _is_date_only(node: exp.Expression) -> bool:
    """'2025-12-31', also cast or written as DATE '...' / TIMESTAMP '...'."""
    while isinstance(node, (exp.Paren, exp.Cast)):
        node = node.this
    return isinstance(node, exp.Literal) and node.is_string and _DATE_ONLY.fullmatch(node.this) is not None


def _value_columns(node: exp.Expression) -> Iterator[exp.Column]:
    """The columns an output takes its value from: not those of conditions, filters or orderings."""
    if isinstance(node, exp.Column):
        yield node
        return
    if isinstance(node, (exp.Count, exp.Predicate, exp.Connector, exp.Not)):
        return  # a count or a truth value has no unit of its source
    if isinstance(node, exp.Case):
        parts = [branch.args.get("true") for branch in node.args.get("ifs") or []] + [node.args.get("default")]
    elif isinstance(node, exp.If):
        parts = [node.args.get("true"), node.args.get("false")]
    elif isinstance(node, (exp.Filter, exp.Window, exp.Order)):
        parts = [node.this]
    elif isinstance(node, exp.Select):
        parts = list(node.expressions)
    else:
        parts = list(node.iter_expressions())
    for part in parts:
        if part is not None:
            yield from _value_columns(part)


def _loses_unit(output: exp.Expression, name: str) -> bool:
    tokens = set(name.split("_"))
    if tokens & set(_PERCENT_UNITS):
        return False  # a share computed from areas is a percentage
    # Dividing or multiplying can turn one area unit into another, which the name then states.
    converted = bool(tokens & set(_AREA_UNITS)) and output.find(exp.Div, exp.Mul) is not None
    for column in _value_columns(output):
        source = column.name.lower().split("_")
        if set(source) & set(_PERCENT_UNITS):
            return True
        if source[-1] in _AREA_UNITS and source[-1] not in tokens and not converted:
            return True
    return False


def _output_names(root: exp.Expression) -> Optional[List[str]]:
    """The column names of the outermost query; None when a * makes them unknown."""
    while isinstance(root, (exp.Union, exp.Except, exp.Intersect, exp.Subquery)):
        root = root.this
    if any(isinstance(e, exp.Star) or isinstance(e.this, exp.Star) for e in root.expressions):
        return None
    return [e.alias_or_name.lower() for e in root.expressions]


class _Review:
    def __init__(self, root: exp.Expression):
        self.root = root
        self.outputs = _output_names(root)

    def findings(self) -> List[Finding]:
        checks = (
            (_FAN_OUT, self._fan_out),
            (_EXACT_PLACE, self._exact_place),
            (_DAY_CUT_OFF, self._day_cut_off),
            (_THRESHOLD, self._threshold_missing),
            (_ZONE_SIZE, self._zone_size_missing),
            (_ZONE_AREA, self._zone_area),
            (_UNIT_MISSING, self._unit_missing),
        )
        return [finding for finding, found in checks if found()]

    def _fan_out(self) -> bool:
        for agg in self.root.find_all(*_ADDITIVE):
            if isinstance(agg.this, exp.Distinct):
                continue
            select = _scope(agg)
            if select is not None and sum(len(_many(s)) for s in _sources(select)) >= 2:
                return True
        return False

    def _exact_place(self) -> bool:
        for node in self.root.find_all(exp.EQ, exp.In, exp.Like, exp.ILike):
            if isinstance(node, exp.In):
                column, values = node.this, node.expressions
            else:
                column, value = node.this, node.expression
                if not isinstance(column, exp.Column):
                    column, value = value, column
                values = [value]
            if not isinstance(column, exp.Column) or column.name.lower() != "location_name":
                continue
            for value in values:
                if isinstance(value, exp.Literal) and value.is_string:
                    if not (value.this.startswith("%") and value.this.endswith("%")):
                        return True
        return False

    def _day_cut_off(self) -> bool:
        for node in self.root.find_all(exp.LTE, exp.GTE, exp.Between):
            if isinstance(node, exp.Between):
                column, bound = node.this, node.args["high"]
            elif isinstance(node, exp.LTE):
                column, bound = node.this, node.expression
            else:  # '2025-12-31' >= window_end says the same
                column, bound = node.expression, node.this
            if _is_timestamp_column(column) and _is_date_only(bound):
                return True
        return False

    def _unit_missing(self) -> bool:
        branches = [self.root]
        names: Optional[List[str]] = None
        while branches:
            query = branches.pop(0)
            if isinstance(query, (exp.Union, exp.Except, exp.Intersect)):
                branches[:0] = [query.this, query.expression]
            elif isinstance(query, exp.Subquery):
                branches.insert(0, query.this)
            elif isinstance(query, exp.Select):
                # The first branch of a set operation names the columns of all.
                names = names or [e.alias_or_name.lower() for e in query.expressions]
                if any(_loses_unit(e, n) for e, n in zip(query.expressions, names)):
                    return True
        return False

    def _threshold_missing(self) -> bool:
        if self.outputs is None or any(n.startswith("threshold") for n in self.outputs):
            return False
        for node in self.root.find_all(*_COMPARISONS):
            sides = [node.this, node.args.get("expression"), node.args.get("low"), node.args.get("high"),
                     *node.expressions]
            sides = [s for s in sides if s is not None]
            on_value = any(
                c.name.lower() in ("value_from", "value_to")
                for s in sides if not isinstance(s, exp.Query) for c in s.find_all(exp.Column)
            )
            if on_value and any(_is_number(s) for s in sides):
                return True
        return False

    def _zone_size_missing(self) -> bool:
        if self.outputs is None or all(c in self.outputs for c in _ZONE_SIZE_COLUMNS):
            return False
        for count in self.root.find_all(exp.Count):
            argument = count.this
            if isinstance(argument, exp.Distinct):
                if [e.name.lower() for e in argument.expressions] == ["analysis_id"]:
                    continue
            select = _scope(count)
            if select is not None and any("alert_areas" in _many(s) for s in _sources(select)):
                return True
        outer = self.root
        while isinstance(outer, (exp.Union, exp.Except, exp.Intersect, exp.Subquery)):
            outer = outer.this
        return any(
            column.name.lower() == "feature_count"
            and ((_scope(column) is outer and _in_projection(column)) or column.find_ancestor(exp.AggFunc))
            for column in self.root.find_all(exp.Column)
        )

    def _zone_area(self) -> bool:
        for column in self.root.find_all(exp.Column):
            name = column.name.lower()
            if name in ("area_ha", "area_km2"):
                total = column.find_ancestor(exp.Sum)
                if total is not None and _in_projection(total) and "alert_areas" in _column_views(column):
                    return True
            elif name in ("total_area_ha", "total_area_km2"):
                if _in_projection(column) and "analysis_severity_summary" in _column_views(column):
                    return True
        return False
