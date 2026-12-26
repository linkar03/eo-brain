"""
eo_brain/agent/data_agent.py - Text-to-SQL sub-agent over the curated PostGIS views.

Isolation model:
  * its own system prompt, built from the catalog-generated schema doc;
  * its own context: only that prompt and the question (plus an optional
    area hint computed by code) - never the orchestrator's conversation;
  * its own database role and connection (see sql_exec.py, agent_role.sql);
  * every SQL string passes the deterministic SQLGate before execution.

Through the provider seam it must answer with exactly one structured
action per turn: ``run_sql(sql, purpose)`` or ``refuse(reason)``. A query
with purpose "lookup" returns its rows to the model only; the rows of a
"final" one are the answer. Gate rejections, blocking review findings (see
sql_review.py) and database errors are fed back for a fixed, small number of
attempts; after that it fails honestly with the last error. Review advice and
a first empty result are fed back once, without counting as attempts.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from eo_brain.agent.llm import (
    LLMProvider,
    Message,
    ProviderError,
    ToolResult,
    ToolResults,
    ToolSpec,
    UserMessage,
)
from eo_brain.agent.result_rows import rows_for_model
from eo_brain.agent.skills import data_skill_registry
from eo_brain.agent.sql_exec import QueryError, QueryResult, SchemaDoc
from eo_brain.agent.sql_gate import ALLOWED_FUNCTIONS, SQLGate
from eo_brain.agent.sql_review import review

logger = logging.getLogger(__name__)

MAX_SQL_ATTEMPTS = 3          # one try + two corrections, fixed on purpose
MAX_QUESTION_CHARS = 1000
MAX_LOOKUPS = 2
MAX_LOOKUP_ROWS = 20
MAX_TURNS = 8                 # model turns per question, whatever they were spent on
GUIDE_SKILL = "eo-sql-answers"

_LOOKUP_NOTE = "These rows are not the answer. Call run_sql with purpose final."
_LOOKUP_LIMIT = "no more lookups: send the query that answers the question, with purpose final"
_EMPTY_NOTE = (
    "The query ran and returned no rows. If the analysis exists but has no such figure, return the "
    "analysis with NULL by moving the measure into a scalar subquery; check the place, date and status "
    "filters; if nothing matches, send the same query again with purpose final."
)
_NOT_RUN_NOTE = "The query was not run. Send it again with purpose final, fixed or unchanged."

DATA_TOOL_SPECS: List[ToolSpec] = [
    ToolSpec(
        name="run_sql",
        description=(
            "Run ONE read-only PostgreSQL SELECT over the documented views. A final query "
            "answers the question; otherwise the reply says what to fix."
        ),
        parameters={
            "type": "object",
            "properties": {
                "sql": {"type": "string", "description": "A single SELECT statement."},
                "purpose": {
                    "type": "string",
                    "enum": ["final", "lookup"],
                    "description": (
                        "final: its rows are the answer the user gets. lookup: rows come back only to "
                        "you, to find a name, a date or a value you cannot write as a filter."
                    ),
                },
            },
            "required": ["sql", "purpose"],
        },
    ),
    ToolSpec(
        name="refuse",
        description=(
            "Decline: the question cannot be answered from the documented views, "
            "or it asks to change data or to read anything else."
        ),
        parameters={
            "type": "object",
            "properties": {"reason": {"type": "string", "description": "Short reason, in the user's language."}},
            "required": ["reason"],
        },
    ),
]

DATA_SYSTEM_PROMPT = """\
You translate one question about stored satellite analyses into one PostgreSQL query.
Answer ONLY by calling a tool: run_sql(sql, purpose) or refuse(reason). One call per turn.
The rows of the query you send with purpose "final" are the answer as is, so compute all the
question asks in that one statement. A lookup is rarely needed.

RULES
1. Use only the views documented below, always schema-qualified (e.g. agent.analyses).
2. One SELECT statement (WITH is allowed). It must end with LIMIT n, 1 <= n <= {max_limit}.
3. No semicolons, comments, string concatenation, casts to text, or functions outside this list:
   {functions}
4. Geometry columns (footprint, geometry) may only appear inside spatial functions, e.g.
   ST_Intersects(a.footprint, b.footprint) or ST_Area(footprint::geography). They are never returned.
5. Prefer the ready-made unit columns (area_ha, total_area_ha, area_km2...) and labels
   (severity_label: watch / suspect / alert; also none in agent.severity_areas). "Latest" means
   the highest created_at.
   A column documented with "Values: ..." can hold only the listed values, exactly as written
   (quoted text is case-sensitive): filter it with = or IN on those values, never with LIKE or
   ILIKE on the words of its explanation.
6. Return the columns the answer needs plus the ones that identify the row (analysis_id,
   location_name, created_at for single analyses), as the guide below describes, with readable
   aliases (a threshold you filtered on is needed: rule 9; so is the minimum zone size of a zone
   count: rule 10, which also names the flood and lisa columns).
7. If the question cannot be answered from these views, or asks to modify data or to read
   anything else (other schemas, system catalogs, settings, files), call refuse.
8. If run_sql returns an error or a review note, do what it says and call run_sql again.
9. Whenever you filter on an index value (value_from, value_to), return the threshold you
   applied as a column, e.g. SELECT 0.65 AS threshold, ...; for a range, both bounds
   (0.2 AS threshold_from, 0.5 AS threshold_to). If the question names no threshold, use the
   default documented on agent.index_value_distribution. A figure that depends on a threshold
   is meaningless without it.
10. Flood and lisa: hectares and shares come from agent.severity_areas; agent.alert_areas and
   agent.analysis_severity_summary only count and locate mapped zones. Whenever you count zones,
   also return min_zone_area_m2 and small_patches_left_out of agent.analyses for each analysis
   counted: a number of zones is meaningless without the minimum zone size.
   A zone count and a class area are two measures: the area of a class counts every pixel, the
   patches too small to be zones included, so it is more than the zones counted cover. Name the
   columns so the rows keep them apart: mapped_zones for a zone count; a name ending in
   _incl_small_patches for an area or share of agent.severity_areas (area_ha_incl_small_patches);
   mapped_zones_area_ha for an area summed over zones, which only a question about the mapped
   zones themselves asks for.

GUIDE
{guide}

VIEWS
{schema_doc}
"""


@dataclass
class SQLAttempt:
    sql: str
    error: Optional[str] = None
    # "gate" | "database" | "protocol" | "review" | "empty" | "lookup" | "" (accepted)
    stage: str = ""
    blocking: bool = False  # a "review" step that sent the query back for good

    @property
    def failed(self) -> bool:
        """Whether this step used up one of the attempts."""
        return self.stage in ("gate", "database", "protocol") or (self.stage == "review" and self.blocking)


@dataclass
class DataAgentResult:
    status: str                       # "ok" | "refused" | "failed"
    question: str
    sql: Optional[str] = None         # the SQL that was executed (status ok)
    columns: List[str] = field(default_factory=list)
    rows: List[List[Any]] = field(default_factory=list)
    row_count: int = 0
    truncated: bool = False
    omitted_columns: List[str] = field(default_factory=list)
    reason: Optional[str] = None      # refusal reason
    error: Optional[str] = None       # failure reason
    attempts: List[SQLAttempt] = field(default_factory=list)
    model: Optional[str] = None
    # Why status is "failed": "gave_up" (attempts used up on gate / database /
    # protocol errors), "provider" (no model in the chain produced an answer),
    # "database" (schema doc unavailable) or "input" (empty question).
    failure: Optional[str] = None

    @property
    def gate_rejections(self) -> int:
        return sum(1 for a in self.attempts if a.stage == "gate")

    def to_tool_response(self) -> Dict[str, Any]:
        """What the orchestrator model sees."""
        if self.status == "ok":
            out: Dict[str, Any] = {
                "status": "ok", "sql": self.sql, "columns": self.columns,
                **rows_for_model(self.columns, self.rows),
                "row_count": self.row_count, "truncated": self.truncated,
            }
            if self.omitted_columns:
                out["omitted_columns"] = self.omitted_columns
            return out
        if self.status == "refused":
            return {"status": "refused", "reason": self.reason}
        return {"status": "failed", "error": self.error}

    def to_api_payload(self) -> Dict[str, Any]:
        """What the chat API returns to the client (executed SQL + rows)."""
        return {
            "sql": self.sql, "columns": self.columns, "rows": self.rows,
            "row_count": self.row_count, "truncated": self.truncated,
        }


@dataclass
class _Run:
    """The state of one question."""

    question: str
    messages: List[Message]
    attempts: List[SQLAttempt] = field(default_factory=list)
    turns: int = 0
    lookups: int = 0
    advised: Set[str] = field(default_factory=set)  # advice codes already sent back
    # The first empty result, returned if the model offers nothing better.
    held: Optional[DataAgentResult] = None

    @property
    def failures(self) -> int:
        return sum(1 for a in self.attempts if a.failed)

    def fail(self, attempt: SQLAttempt) -> Dict[str, Any]:
        self.attempts.append(attempt)
        return {"error": attempt.error}

    def accept(self, sql: str, result: QueryResult, model: str) -> DataAgentResult:
        # ``attempts`` is shared: a held result also lists the steps taken after it.
        return DataAgentResult(
            status="ok", question=self.question, sql=sql, columns=result.columns, rows=result.rows,
            row_count=result.row_count, truncated=result.truncated,
            omitted_columns=result.omitted_columns, attempts=self.attempts, model=model,
        )


class DataAgent:
    def __init__(
        self,
        provider: LLMProvider,
        *,
        models: Sequence[str],
        executor: Any,
        schema_doc: Optional[SchemaDoc] = None,
        gate: Optional[SQLGate] = None,
        max_attempts: int = MAX_SQL_ATTEMPTS,
    ):
        if not models:
            raise ValueError("At least one model id is required")
        self.provider = provider
        self.models = list(models)
        self.executor = executor
        self._schema_doc = schema_doc
        self._gate = gate
        self.max_attempts = max_attempts

    # Lazily read the catalog once, through the agent's own connection.
    def _ensure_schema(self) -> None:
        if self._schema_doc is None:
            self._schema_doc = self.executor.load_schema_doc()
        if self._gate is None:
            self._gate = SQLGate(
                self._schema_doc.relation_names(),
                schema=self._schema_doc.schema,
                max_limit=getattr(self.executor, "max_rows", 100),
            )

    def system_prompt(self) -> str:
        self._ensure_schema()
        return DATA_SYSTEM_PROMPT.format(
            guide=data_skill_registry().load(GUIDE_SKILL).body.strip(),
            max_limit=self._gate.max_limit,
            functions=", ".join(sorted(ALLOWED_FUNCTIONS)),
            schema_doc=self._schema_doc.render(),
        )

    def answer(self, question: str, *, area_hint: Optional[str] = None) -> DataAgentResult:
        if not isinstance(question, str) or not question.strip():
            return DataAgentResult(status="failed", question=str(question), error="empty question",
                                   failure="input")
        question = question.strip()[:MAX_QUESTION_CHARS]
        try:
            prompt = self.system_prompt()
        except QueryError as e:
            return DataAgentResult(status="failed", question=question, error=str(e), failure="database")

        text = question if not area_hint else f"{question}\n\n(Context from the app: {area_hint})"
        run = _Run(question=question, messages=[UserMessage(text=text)])
        model_idx = 0

        while run.failures < self.max_attempts and run.turns < MAX_TURNS:
            model = self.models[model_idx]
            try:
                turn = self.provider.generate(
                    model=model, system_prompt=prompt, tools=DATA_TOOL_SPECS, messages=run.messages,
                )
            except ProviderError as e:
                logger.warning(f"data agent: {model} failed: {e}")
                model_idx += 1
                if model_idx >= len(self.models):
                    return run.held or DataAgentResult(
                        status="failed", question=question, attempts=run.attempts,
                        error=f"model unavailable: {e}", failure="provider")
                continue
            run.turns += 1

            if turn is None or not turn.tool_calls:
                run.attempts.append(SQLAttempt(sql="", error="no tool call", stage="protocol"))
                if turn is not None and turn.text:
                    run.messages.append(turn)
                    run.messages.append(UserMessage(text="Answer by calling run_sql or refuse."))
                continue

            call, extra = turn.tool_calls[0], turn.tool_calls[1:]

            if call.name == "refuse":
                return run.held or DataAgentResult(
                    status="refused", question=question, attempts=run.attempts,
                    reason=str(call.args.get("reason") or "refused"), model=model)

            if call.name != "run_sql":
                response = run.fail(SQLAttempt(sql="", error=f"unknown tool {call.name}", stage="protocol"))
            elif call.args.get("purpose") == "lookup":
                response = self._lookup(run, call.args.get("sql"))
            else:
                response, result = self._final(run, call.args.get("sql"), model)
                if result is not None:
                    return result
            responses = [ToolResult(name=call.name, response=response)]
            responses.extend(
                ToolResult(name=c.name, response={"error": "only one tool call per turn is processed"})
                for c in extra
            )
            run.messages.append(turn)
            run.messages.append(ToolResults(results=responses))

        if run.held is not None:
            return run.held
        if run.failures >= self.max_attempts:
            last = next(a.error for a in reversed(run.attempts) if a.failed)
            error = f"gave up after {run.failures} attempts; last error: {last}"
        else:
            error = f"gave up after {run.turns} model turns without a final query"
        return DataAgentResult(status="failed", question=question, attempts=run.attempts,
                               failure="gave_up", error=error)

    def _gate_check(self, sql: Any) -> Tuple[Optional[str], Optional[SQLAttempt]]:
        """(the SQL to run, None) or (None, the rejected attempt)."""
        decision = self._gate.check(sql)
        if decision.ok:
            return decision.sql, None
        logger.info(f"data agent: gate rejected SQL: {decision.reason}")
        return None, SQLAttempt(sql=str(sql or ""), error=f"rejected by SQL gate: {decision.reason}",
                                stage="gate")

    def _lookup(self, run: _Run, sql: Any) -> Dict[str, Any]:
        """Run a query whose rows go back to the model only. Not reviewed: it answers nothing."""
        sql, rejected = self._gate_check(sql)
        if rejected is not None:
            return run.fail(rejected)
        if run.lookups >= MAX_LOOKUPS:
            run.attempts.append(SQLAttempt(sql=sql, error=_LOOKUP_LIMIT, stage="lookup"))
            return {"error": _LOOKUP_LIMIT}
        run.lookups += 1
        try:
            result = self.executor.execute(sql)
        except QueryError as e:
            return run.fail(SQLAttempt(sql=sql, error=str(e), stage="database"))
        run.attempts.append(SQLAttempt(sql=sql, stage="lookup"))
        return {"purpose": "lookup", "columns": result.columns,
                **rows_for_model(result.columns, result.rows[:MAX_LOOKUP_ROWS]),
                "row_count": result.row_count, "note": _LOOKUP_NOTE}

    def _final(self, run: _Run, sql: Any, model: str) -> Tuple[Dict[str, Any], Optional[DataAgentResult]]:
        """Gate, review, execute. (feedback for the model, None) or ({}, the accepted result)."""
        sql, rejected = self._gate_check(sql)
        if rejected is not None:
            return run.fail(rejected), None

        findings = review(sql)
        blocking = " ".join(f.message for f in findings if f.blocking)
        if blocking:
            error = f"rejected by review: {blocking}"
            return run.fail(SQLAttempt(sql=sql, error=error, stage="review", blocking=True)), None
        advice = [f for f in findings if f.code not in run.advised]
        if advice:
            run.advised.update(f.code for f in advice)
            note = " ".join([*(f.message for f in advice), _NOT_RUN_NOTE])
            run.attempts.append(SQLAttempt(sql=sql, error=note, stage="review"))
            return {"review": note}, None

        try:
            result = self.executor.execute(sql)
        except QueryError as e:
            return run.fail(SQLAttempt(sql=sql, error=str(e), stage="database")), None

        if not result.rows and not result.truncated and run.held is None:
            run.attempts.append(SQLAttempt(sql=sql, error=_EMPTY_NOTE, stage="empty"))
            run.held = run.accept(sql, result, model)
            return {"review": _EMPTY_NOTE}, None
        run.attempts.append(SQLAttempt(sql=sql))
        return {}, run.accept(sql, result, model)
