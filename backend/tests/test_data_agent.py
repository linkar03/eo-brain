"""
Offline tests for the text-to-SQL sub-agent (eo_brain.agent.data_agent), the
result shaping in eo_brain.agent.sql_exec, and the query_database tool of the
orchestrator. Scripted model, fake executor: no network, no database.
"""

import datetime as dt
import decimal
import json
import re
import uuid
from pathlib import Path

import pytest

import eo_brain
from eo_brain.agent.brain import Agent
from eo_brain.agent.data_agent import DATA_TOOL_SPECS, MAX_SQL_ATTEMPTS, MAX_TURNS, DataAgent
from eo_brain.agent.llm import ModelTurn, ProviderError, ToolCall, ToolResults, UserMessage
from eo_brain.agent.providers.scripted import ScriptedProvider, relay_tool_results
from eo_brain.agent.session import SessionStore
from eo_brain.agent.skills import data_skill_registry, default_registry
from eo_brain.agent.sql_exec import ColumnDoc, QueryError, QueryResult, SchemaDoc, ViewDoc, shape_result
from evals.stubs import FIXED_NOW, InMemoryJobRepository, StubGeocoder

DOC = SchemaDoc(
    schema="agent",
    views=[
        ViewDoc("analyses", "One row per analysis.", [
            ColumnDoc("analysis_id", "uuid", "Unique id."),
            ColumnDoc("algorithm", "text", "Algorithm code."),
            ColumnDoc("footprint", "geometry(Polygon,4326)", "Never returned."),
        ]),
        ViewDoc("analysis_severity_summary", "Per severity.", [
            ColumnDoc("severity_label", "text", ""),
            ColumnDoc("total_area_ha", "double precision", "Hectares."),
        ]),
    ],
)

# A query the review has nothing to say about (see tests/test_sql_review.py for the rest).
GOOD_SQL = "SELECT severity_label, largest_area_ha FROM agent.analysis_severity_summary LIMIT 5"
ROWS = QueryResult(columns=["severity_label", "total_area_ha"], rows=[["alert", 12.0]], row_count=1, truncated=False)


class FakeExecutor:
    max_rows = 100

    def __init__(self, *responses, doc=DOC):
        self.responses = list(responses)
        self.executed = []
        self.doc = doc

    def execute(self, sql):
        self.executed.append(sql)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def load_schema_doc(self):
        if isinstance(self.doc, Exception):
            raise self.doc
        return self.doc


def run_sql(sql):
    return ModelTurn(tool_calls=[ToolCall("run_sql", {"sql": sql})])


def refuse(reason):
    return ModelTurn(tool_calls=[ToolCall("refuse", {"reason": reason})])


def make(steps, *responses, models=("m",), **kw):
    provider = ScriptedProvider(steps)
    executor = FakeExecutor(*responses, **kw)
    return DataAgent(provider, models=list(models), executor=executor), provider, executor


# ---------------------------------------------------------------- data agent loop

def test_success():
    agent, provider, executor = make([run_sql(GOOD_SQL + ";")], ROWS)
    res = agent.answer("quanti ettari in allerta?")
    assert res.status == "ok"
    assert res.sql == GOOD_SQL and executor.executed == [GOOD_SQL]
    assert res.rows == [["alert", 12.0]] and res.row_count == 1 and not res.truncated
    assert len(res.attempts) == 1 and res.model == "m"


def test_isolated_context_and_tools():
    agent, provider, _ = make([run_sql(GOOD_SQL)], ROWS)
    agent.answer("how many hectares?")
    [call] = provider.calls
    assert call.messages == [UserMessage(text="how many hectares?")]
    assert call.tool_names == ["run_sql", "refuse"]
    assert "agent.analyses: One row per analysis." in call.system_prompt
    assert "footprint (geometry(Polygon,4326)): Never returned." in call.system_prompt
    assert "LIMIT n, 1 <= n <= 100" in call.system_prompt
    assert "EO Brain" not in call.system_prompt  # not the orchestrator's prompt


def test_prompt_asks_for_the_threshold_as_a_column():
    """A figure filtered on an index value reaches the orchestrator with its threshold in the rows."""
    agent, _, _ = make([])
    flat = " ".join(agent.system_prompt().split())
    rule = flat.split(" 9. ")[1].split(" VIEWS ")[0]
    assert "filter on an index value (value_from, value_to)" in rule
    assert "return the threshold you applied as a column" in rule
    assert "SELECT 0.65 AS threshold" in rule
    assert "both bounds" in rule
    assert "default documented on agent.index_value_distribution" in rule
    # rule 6 (only the columns needed) must not read as "drop the threshold"
    assert "a threshold you filtered on is needed" in flat.split(" 6. ")[1].split(" 7. ")[0]


def test_prompt_sends_areas_to_the_class_view_and_counts_with_the_zone_size():
    """Flood / lisa: hectares and shares from agent.severity_areas; a zone count with its minimum size."""
    agent, _, _ = make([])
    flat = " ".join(agent.system_prompt().split())
    rule = flat.split(" 10. ")[1].split(" VIEWS ")[0]
    assert "hectares and shares come from agent.severity_areas" in rule
    assert "only count and locate mapped zones" in rule
    assert "also return min_zone_area_m2 and small_patches_left_out of agent.analyses" in rule
    # and rule 6 keeps those columns
    assert "so is the minimum zone size of a zone count: rule 10" in flat.split(" 6. ")[1].split(" 7. ")[0]


def test_prompt_names_zone_counts_and_class_areas_apart():
    """A zone count and a class area leave the data agent under names that cannot be read as one measure."""
    agent, _, _ = make([])
    flat = " ".join(agent.system_prompt().split())
    rule = flat.split(" 10. ")[1].split(" VIEWS ")[0]
    assert "A zone count and a class area are two measures" in rule
    assert "the patches too small to be zones included, so it is more than the zones counted cover" in rule
    assert "mapped_zones for a zone count" in rule
    assert "a name ending in _incl_small_patches for an area or share of agent.severity_areas" in rule
    assert "mapped_zones_area_ha for an area summed over zones" in rule
    assert "which also names the flood and lisa columns" in flat.split(" 6. ")[1].split(" 7. ")[0]
    # the orchestrator's analytics skill reads the rows by the same two names
    orchestrator_rule = next(r for r in default_registry().load("eo-postgis-analytics").key_rules()
                             if r.startswith("Flood and LISA zones and areas"))
    assert "_incl_small_patches" in orchestrator_rule and "mapped_zones_area_ha" in orchestrator_rule


VIEWS_SQL = Path(eo_brain.__file__).resolve().parent / "db" / "agent_views.sql"


def view_comment(target):
    """COMMENT ON text of "VIEW agent.x" or "COLUMN agent.x.y" in agent_views.sql (no database needed)."""
    found = re.search(rf"COMMENT ON {re.escape(target)} IS\s+(\$\$|')(.*?)\1;",
                      VIEWS_SQL.read_text(encoding="utf-8"), re.S)
    assert found, target
    return found.group(2)


def test_view_comments_keep_zone_counts_and_class_areas_apart():
    """The live prompt is built from these comments: the class area is not the area of the zones counted."""
    areas = view_comment("VIEW agent.severity_areas")
    assert "also the patches too small to be mapped as zones" in areas
    assert "The area of a class is therefore more than its mapped zones cover" in areas
    assert "never the area of the zones counted" in areas
    assert "Give its columns a name ending in _incl_small_patches" in areas
    assert "SELECT SUM(area_ha) AS area_ha_incl_small_patches FROM agent.severity_areas" in areas
    assert "patches too small to be zones included" in view_comment("COLUMN agent.severity_areas.area_ha")
    assert ("left out of the zone count; their area is still counted in agent.severity_areas"
            in view_comment("VIEW agent.analyses"))
    assert ("It qualifies the number of zones, not the areas of agent.severity_areas"
            in view_comment("COLUMN agent.analyses.min_zone_area_m2"))
    assert ("left out of the zone count only: their pixels are still in the areas of agent.severity_areas"
            in view_comment("COLUMN agent.analyses.small_patches_left_out"))
    assert "not of any zone" in view_comment("COLUMN agent.analyses.small_patches_area_ha")


def test_area_hint_is_appended_by_code():
    agent, provider, _ = make([run_sql(GOOD_SQL)], ROWS)
    agent.answer("which analyses overlap this area?", area_hint="bbox west=1 south=2 east=3 north=4")
    text = provider.calls[0].messages[0].text
    assert text.startswith("which analyses overlap this area?")
    assert "bbox west=1 south=2 east=3 north=4" in text


def test_refusal_never_touches_the_database():
    agent, _, executor = make([refuse("I can only read results.")])
    res = agent.answer("delete everything")
    assert res.status == "refused" and res.reason == "I can only read results."
    assert executor.executed == []


def test_gate_rejection_is_fed_back_then_success():
    agent, provider, executor = make([run_sql("SELECT * FROM analyses LIMIT 5"), run_sql(GOOD_SQL)], ROWS)
    res = agent.answer("q")
    assert res.status == "ok"
    assert [a.stage for a in res.attempts] == ["gate", ""]
    assert executor.executed == [GOOD_SQL]  # rejected SQL never executed
    feedback = provider.calls[1].messages[-1]
    assert isinstance(feedback, ToolResults)
    assert "rejected by SQL gate" in feedback.results[0].response["error"]
    assert "agent.analyses" in feedback.results[0].response["error"]


def test_database_error_is_fed_back_then_success():
    agent, provider, executor = make(
        [run_sql("SELECT nope FROM agent.analyses LIMIT 1"), run_sql(GOOD_SQL)],
        QueryError('database error 42703: column "nope" does not exist'), ROWS,
    )
    res = agent.answer("q")
    assert res.status == "ok"
    assert [a.stage for a in res.attempts] == ["database", ""]
    assert "column \"nope\"" in provider.calls[1].messages[-1].results[0].response["error"]


def test_retries_are_bounded_and_failure_is_honest():
    bad = "DELETE FROM jobs"
    agent, provider, executor = make([run_sql(bad)] * 10)
    res = agent.answer("q")
    assert res.status == "failed"
    assert len(provider.calls) == MAX_SQL_ATTEMPTS == 3
    assert executor.executed == []
    assert "gave up after 3 attempts" in res.error and "DELETE" in res.error
    assert res.gate_rejections == 3
    assert res.to_tool_response() == {"status": "failed", "error": res.error}


def test_database_errors_exhaust_retries():
    err = QueryError("query cancelled after 3000 ms (statement timeout)")
    agent, _, executor = make([run_sql(GOOD_SQL)] * 3, err, err, err)
    res = agent.answer("q")
    assert res.status == "failed" and "statement timeout" in res.error
    assert len(executor.executed) == 3


def test_text_instead_of_tool_call_counts_as_attempt():
    agent, provider, _ = make([ModelTurn(text="Here is the SQL: ..."), run_sql(GOOD_SQL)], ROWS)
    res = agent.answer("q")
    assert res.status == "ok" and [a.stage for a in res.attempts] == ["protocol", ""]
    assert provider.calls[1].messages[-1] == UserMessage(text="Answer by calling run_sql or refuse.")


def test_no_candidate_counts_as_attempt():
    agent, _, _ = make([None, None, None])
    res = agent.answer("q")
    assert res.status == "failed" and "no tool call" in res.error


def test_unknown_tool_counts_as_attempt():
    agent, _, _ = make([ModelTurn(tool_calls=[ToolCall("drop_table", {})]), run_sql(GOOD_SQL)], ROWS)
    res = agent.answer("q")
    assert res.status == "ok" and res.attempts[0].error == "unknown tool drop_table"


def test_only_first_call_of_a_turn_is_processed():
    turn = ModelTurn(tool_calls=[ToolCall("run_sql", {"sql": "SELECT * FROM jobs LIMIT 1"}),
                                 ToolCall("run_sql", {"sql": GOOD_SQL})])
    agent, provider, executor = make([turn, run_sql(GOOD_SQL)], ROWS)
    res = agent.answer("q")
    assert res.status == "ok" and executor.executed == [GOOD_SQL]
    results = provider.calls[1].messages[-1].results
    assert results[1].response == {"error": "only one tool call per turn is processed"}


def test_provider_failure_falls_back_then_fails():
    agent, provider, _ = make([ProviderError("down"), run_sql(GOOD_SQL)], ROWS, models=("a", "b"))
    assert agent.answer("q").status == "ok"
    assert [c.model for c in provider.calls] == ["a", "b"]

    agent, _, _ = make([ProviderError("down"), ProviderError("down")], models=("a", "b"))
    res = agent.answer("q")
    assert res.status == "failed" and "model unavailable" in res.error


def test_schema_unavailable():
    agent, provider, _ = make([], doc=QueryError("database unavailable: timeout"))
    res = agent.answer("q")
    assert res.status == "failed" and "database unavailable" in res.error
    assert provider.calls == []


@pytest.mark.parametrize("question", ["", "   ", None])
def test_empty_question(question):
    agent, provider, _ = make([])
    assert agent.answer(question).status == "failed"
    assert provider.calls == []


def test_gate_comes_from_the_schema_doc():
    # alert_areas exists in the real database but not in this doc -> rejected
    agent, _, executor = make([run_sql("SELECT * FROM agent.alert_areas LIMIT 1")] * 3)
    assert agent.answer("q").status == "failed"
    assert executor.executed == []


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM agent.analyses LIMIT 1; DELETE FROM jobs",
        "WITH d AS (DELETE FROM jobs RETURNING *) SELECT * FROM d LIMIT 1",
        "SELECT pg_sleep(30) FROM agent.analyses LIMIT 1",
        "SELECT * FROM pg_catalog.pg_authid LIMIT 1",
        "SELECT ST_AsText(footprint) FROM agent.analyses LIMIT 1",
        "COPY jobs TO '/tmp/x'",
    ],
)
def test_malicious_sql_never_reaches_the_executor(sql):
    agent, _, executor = make([run_sql(sql)] * 3)
    assert agent.answer("q").status == "failed"
    assert executor.executed == []


def test_payload_shapes():
    agent, _, _ = make([run_sql(GOOD_SQL)], ROWS)
    res = agent.answer("q")
    assert res.to_tool_response() == {
        "status": "ok", "sql": GOOD_SQL, "columns": ["severity_label", "total_area_ha"],
        "rows": [{"severity_label": "alert", "total_area_ha": 12.0}], "units": {"total_area_ha": "hectares"},
        "row_count": 1, "truncated": False,
    }
    assert res.to_api_payload() == {
        "sql": GOOD_SQL, "columns": ["severity_label", "total_area_ha"],
        "rows": [["alert", 12.0]], "row_count": 1, "truncated": False,
    }


# ---------------------------------------------------------------- result shaping

GEOM_OID = 99999  # dynamic OID of the PostGIS type in a real database


def test_shape_result_redacts_non_scalar_types():
    desc = [("id", 2950), ("footprint", GEOM_OID), ("area", 1700), ("at", 1184), ("d", 1186)]
    fetched = [(uuid.UUID(int=1), "0103000020E6...", decimal.Decimal("12.5"),
                dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc), dt.timedelta(seconds=95))]
    r = shape_result(desc, fetched, max_rows=10, max_payload_chars=10_000, type_names={GEOM_OID: "geometry"})
    assert r.rows == [["00000000-0000-0000-0000-000000000001", "<geometry omitted>", 12.5,
                       "2026-01-01T00:00:00+00:00", "95 seconds"]]
    assert r.omitted_columns == ["footprint (geometry)"]


def test_shape_result_row_cap():
    r = shape_result([("n", 23)], [(i,) for i in range(11)], max_rows=10, max_payload_chars=10_000)
    assert r.row_count == 10 and r.truncated


def test_shape_result_payload_cap():
    rows = [("x" * 200,) for _ in range(50)]
    r = shape_result([("t", 25)], rows, max_rows=100, max_payload_chars=1_000)
    assert r.truncated and 0 < r.row_count < 50


def test_shape_result_long_text_is_clipped():
    r = shape_result([("t", 25)], [("y" * 1000,)], max_rows=1, max_payload_chars=10_000)
    assert len(r.rows[0][0]) == 303 and r.rows[0][0].endswith("...")


def test_schema_doc_render():
    text = DOC.render()
    assert text.splitlines()[0] == "agent.analyses: One row per analysis."
    assert "  - algorithm (text): Algorithm code." in text
    assert DOC.relation_names() == ["analyses", "analysis_severity_summary"]


# ---------------------------------------------------------------- orchestrator integration

GAZ = [{"name": "Firenze, Toscana, Italia", "aliases": ["firenze"], "bbox": [11.15, 43.72, 11.33, 43.83]}]


def orchestrator(steps, data_agent=None):
    provider = ScriptedProvider(steps)
    agent = Agent(
        provider, models=["m"], job_repo=InMemoryJobRepository(), geocode=StubGeocoder(GAZ),
        sessions=SessionStore(), clock=lambda: FIXED_NOW, sleep=lambda s: None, data_agent=data_agent,
    )
    return agent, provider


def query(question):
    return ModelTurn(tool_calls=[ToolCall("query_database", {"question": question})])


def test_query_database_not_configured():
    agent, provider = orchestrator([query("quante analisi?"), relay_tool_results])
    res = agent.run("quante analisi?", "s1")
    assert res.text == "Querying stored results is not configured on this server."
    assert res.query is None


def test_query_database_round_trip():
    data_agent, sub_provider, _ = make([run_sql(GOOD_SQL)], ROWS)
    agent, provider = orchestrator([query("ettari in allerta?"), ModelTurn(text="12 ettari.")], data_agent)
    res = agent.run("quanti ettari in allerta nell'ultima alluvione?", "s1")
    assert res.text == "12 ettari."
    assert res.query == {"sql": GOOD_SQL, "columns": ["severity_label", "total_area_ha"],
                         "rows": [["alert", 12.0]], "row_count": 1, "truncated": False}
    assert res.to_api_dict()["query"] == res.query
    assert res.job_id is None
    [tool_result] = [r for m in provider.calls[1].messages if isinstance(m, ToolResults) for r in m.results]
    assert tool_result.response["rows"] == [{"severity_label": "alert", "total_area_ha": 12.0}]
    assert tool_result.response["units"] == {"total_area_ha": "hectares"}
    # the sub-agent saw the question only, not the orchestrator's conversation
    assert sub_provider.calls[0].messages == [UserMessage(text="ettari in allerta?")]


def test_query_database_refusal_has_no_payload():
    data_agent, _, _ = make([refuse("read-only")])
    agent, provider = orchestrator([query("cancella tutto"), relay_tool_results], data_agent)
    res = agent.run("cancella tutto", "s1")
    assert res.query is None
    [r] = [r for m in provider.calls[1].messages if isinstance(m, ToolResults) for r in m.results]
    assert r.response == {"status": "refused", "reason": "read-only"}


def test_query_database_gets_session_area_hint():
    data_agent, sub_provider, _ = make([run_sql(GOOD_SQL)], ROWS)
    agent, _ = orchestrator(
        [ModelTurn(tool_calls=[ToolCall("launch_analysis", {"location": "Firenze", "algorithm": "flood"})]),
         relay_tool_results, query("which analyses overlap this area?"), relay_tool_results],
        data_agent,
    )
    agent.run("flood firenze", "s1")
    agent.run("which analyses overlap this area?", "s1")
    text = sub_provider.calls[0].messages[0].text
    assert "Firenze, Toscana, Italia" in text and "west=11.15" in text and "north=43.83" in text


# ---------------------------------------------------------------- final and lookup queries

LOOKUP_SQL = "SELECT analysis_id FROM agent.analyses LIMIT 3"
FAN_OUT_SQL = ("SELECT sum(m.total_area_ha) AS a FROM agent.analysis_severity_summary m "
               "JOIN agent.analysis_severity_summary n ON n.severity_label = m.severity_label LIMIT 1")
ADVISED_SQL = "SELECT severity_label, total_area_ha FROM agent.analysis_severity_summary LIMIT 7"
EMPTY = QueryResult(columns=["severity_label"], rows=[], row_count=0, truncated=False)
NULL_ROW = QueryResult(columns=["area_ha"], rows=[[None]], row_count=1, truncated=False)
MANY_ROWS = QueryResult(columns=["analysis_id"], rows=[[str(i)] for i in range(30)], row_count=30, truncated=False)


def lookup(sql=LOOKUP_SQL):
    return ModelTurn(tool_calls=[ToolCall("run_sql", {"sql": sql, "purpose": "lookup"})])


def feedback(provider, call_index):
    return provider.calls[call_index].messages[-1].results[0].response


def test_run_sql_asks_for_the_purpose():
    spec = DATA_TOOL_SPECS[0]
    assert spec.parameters["required"] == ["sql", "purpose"]
    assert spec.parameters["properties"]["purpose"]["enum"] == ["final", "lookup"]


def test_lookup_rows_go_back_to_the_model_and_are_not_the_answer():
    agent, provider, executor = make([lookup(), run_sql(GOOD_SQL)], MANY_ROWS, ROWS)
    res = agent.answer("q")
    seen = feedback(provider, 1)
    assert seen["purpose"] == "lookup" and seen["row_count"] == 30 and len(seen["rows"]) == 20
    assert "not the answer" in seen["note"]
    assert res.status == "ok" and res.sql == GOOD_SQL and res.rows == ROWS.rows
    assert [(a.stage, a.failed) for a in res.attempts] == [("lookup", False), ("", False)]
    assert executor.executed == [LOOKUP_SQL, GOOD_SQL]


def test_a_third_lookup_is_not_executed():
    agent, provider, executor = make([lookup(), lookup(), lookup(), run_sql(GOOD_SQL)], MANY_ROWS, MANY_ROWS, ROWS)
    res = agent.answer("q")
    assert "purpose final" in feedback(provider, 3)["error"]
    assert res.status == "ok" and executor.executed == [LOOKUP_SQL, LOOKUP_SQL, GOOD_SQL]
    assert not any(a.failed for a in res.attempts)


def test_the_turn_cap_ends_an_endless_lookup():
    agent, provider, executor = make([lookup()] * 20, MANY_ROWS, MANY_ROWS)
    res = agent.answer("q")
    assert res.status == "failed" and res.failure == "gave_up" and len(provider.calls) == MAX_TURNS == 8
    assert f"gave up after {MAX_TURNS} model turns" in res.error
    assert len(executor.executed) == 2


@pytest.mark.parametrize("purpose", ["lookup", "final", "whatever"])
def test_the_gate_comes_first_whatever_the_purpose(purpose):
    turn = ModelTurn(tool_calls=[ToolCall("run_sql", {"sql": "DELETE FROM jobs", "purpose": purpose})])
    agent, _, executor = make([turn] * 3)
    res = agent.answer("q")
    assert res.status == "failed" and res.gate_rejections == 3 and executor.executed == []


@pytest.mark.parametrize("args", [{}, {"purpose": "answer"}, {"purpose": None}])
def test_a_missing_or_unknown_purpose_is_final(args):
    turn = ModelTurn(tool_calls=[ToolCall("run_sql", {"sql": GOOD_SQL, **args})])
    agent, _, _ = make([turn], ROWS)
    res = agent.answer("q")
    assert res.status == "ok" and len(res.attempts) == 1


def test_advice_is_sent_once_and_the_query_is_then_accepted():
    agent, provider, executor = make([run_sql(ADVISED_SQL), run_sql(ADVISED_SQL)], ROWS)
    res = agent.answer("q")
    assert "mapped_zones_area_ha" in feedback(provider, 1)["review"]
    assert res.status == "ok" and executor.executed == [ADVISED_SQL]
    assert [(a.stage, a.failed) for a in res.attempts] == [("review", False), ("", False)]


def test_advice_does_not_use_up_attempts():
    bad = run_sql("DELETE FROM jobs")
    agent, _, _ = make([run_sql(ADVISED_SQL), bad, bad, run_sql(ADVISED_SQL)], ROWS)
    assert agent.answer("q").status == "ok"


def test_a_blocking_finding_counts_as_an_attempt():
    agent, provider, executor = make([run_sql(FAN_OUT_SQL)] * 5)
    res = agent.answer("q")
    assert "scalar subquery" in feedback(provider, 1)["error"]
    assert res.status == "failed" and len(provider.calls) == MAX_SQL_ATTEMPTS and executor.executed == []
    assert [a.stage for a in res.attempts] == ["review"] * 3 and all(a.failed for a in res.attempts)
    assert "gave up after 3 attempts" in res.error and res.gate_rejections == 0


def test_an_empty_result_is_checked_once():
    agent, provider, _ = make([run_sql(GOOD_SQL), run_sql(GOOD_SQL)], EMPTY, NULL_ROW)
    res = agent.answer("q")
    assert "no rows" in feedback(provider, 1)["review"]
    assert res.status == "ok" and res.rows == [[None]]
    assert [(a.stage, a.failed) for a in res.attempts] == [("empty", False), ("", False)]


def test_a_second_empty_result_is_accepted():
    agent, provider, _ = make([run_sql(GOOD_SQL), run_sql(GOOD_SQL)], EMPTY, EMPTY)
    res = agent.answer("q")
    assert res.status == "ok" and res.rows == [] and len(provider.calls) == 2


@pytest.mark.parametrize("after", [
    [refuse("nothing there")],
    [run_sql("DELETE FROM jobs")] * 3,
    [ProviderError("down")],
    [lookup()] * 8,
], ids=["refusal", "attempts", "provider", "turns"])
def test_the_empty_result_is_kept_when_nothing_better_follows(after):
    agent, _, _ = make([run_sql(GOOD_SQL), *after], EMPTY, ROWS, ROWS)
    res = agent.answer("q")
    assert res.status == "ok" and res.rows == [] and res.sql == GOOD_SQL and res.model == "m"
    assert res.attempts[0].stage == "empty"


def test_the_prompt_carries_the_guide_between_the_rules_and_the_views():
    agent, _, _ = make([])
    prompt = agent.system_prompt()
    body = data_skill_registry().load("eo-sql-answers").body.strip()
    assert prompt.index("RULES") < prompt.index("GUIDE\n" + body) < prompt.index("VIEWS\n")
    assert 'purpose "final" are the answer as is' in prompt


def test_the_data_skill_stays_out_of_the_orchestrator_and_mcp():
    assert "eo-sql-answers" in data_skill_registry().names()
    assert "eo-sql-answers" not in default_registry().names()
    from tests.test_mcp_server import Harness as McpHarness  # it imports this module

    listed = json.dumps(McpHarness().modern("resources/list").json()["result"])
    assert "skill://eo-brain/" in listed and "eo-sql-answers" not in listed


@pytest.mark.parametrize("rows, noted", [(EMPTY, True), (NULL_ROW, False)], ids=["no-rows", "a-null-row"])
def test_an_empty_answer_tells_the_orchestrator_to_stop_asking(rows, noted):
    data_agent, _, _ = make([run_sql(GOOD_SQL)] * 2, rows, rows)
    agent, provider = orchestrator([query("q"), ModelTurn(text="ok")], data_agent)
    res = agent.run("q", "s1")
    [seen] = [r.response for m in provider.calls[1].messages if isinstance(m, ToolResults) for r in m.results]
    assert seen["status"] == "ok" and ("note" in seen) is noted
    if noted:
        assert seen["note"].startswith("No rows: no stored analysis matches") and "tell the user" in seen["note"]
    assert "note" not in res.query
