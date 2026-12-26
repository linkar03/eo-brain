"""
Tests for the answers eval suite (evals/answer_suite.py).

The offline tests check the number parser, the matcher, the scoring rules and
the datasets. The test marked ``db`` runs one case end to end with a scripted
provider on a throwaway database and is skipped unless TEST_DATABASE_URL is set.
"""

import os

import pytest
import yaml

from eo_brain.agent.llm import ModelTurn, ToolCall
from eo_brain.agent.providers.scripted import ScriptedProvider
from eo_brain.agent.sql_gate import SQLGate
from evals import answer_suite
from evals import run as runner
from evals.answer_suite import (
    AnswerCaseResult,
    areas_stated,
    figures_of,
    load_answer_dataset,
    score_answer_case,
    states,
    stated_numbers,
    summarize_answers,
)

ADMIN_URL = os.environ.get("TEST_DATABASE_URL", "").strip()
VIEWS = ["analyses", "alert_areas", "analysis_severity_summary", "index_value_distribution", "severity_areas"]


def says(text, value):
    return states(stated_numbers(text), value)


# ----------------------------------------------------------------- numbers


@pytest.mark.parametrize("text, value", [
    ("Sono 12,64 ettari.", 12.64),
    ("12.64 hectares", 12.64),
    ("circa 4.786,44 ha", 4786.44),
    ("about 4,786.44 ha", 4786.44),
    ("4 786,44 ha", 4786.44),
    ("4\u00a0786,44 ha", 4786.44),
    ("4\u2009786,44 ha", 4786.44),
    ("4\u202f786,44 ha", 4786.44),
    ("2.579.760 m2", 2579760),
    ("lo 0,19% della vegetazione", 0.189284),
    ("0.2% of the water", 0.2029),
    ("**0.1%**", 0.1016),
    ("0.08%", 0.0818),
    ("media -0,2 circa -0,1952", -0.1952),
    ("Zone mappate: 3.", 3),
    ("in tutto 9, di cui 2 fallite", 9),
    ("2,506 ha", 2506),
])
def test_a_figure_is_recognised_in_its_usual_spellings(text, value):
    assert says(text, value)


@pytest.mark.parametrize("text, value", [
    ("93.4 hectares of water", 12.64),
    ("18.93% of the vegetation", 0.189),
    ("0% of the vegetation", 0.189),
    ("0.3% of the area", 0.2029),
    ("about 12.6", 12.0),
    ("12.9 ha", 12.64),
    ("8 analisi", 9),
    ("nessuna cifra", 9),
    ("in km2 e m2", 2),
    ("il 9 gennaio 2026 alle 12:00", 9),
    ("dal 2025-12-09 al 2025-12-31T23:59:59Z", 12),
    ("analisi 00000000-0000-4000-a000-000000000002", 2),
    ("1. prima\n2. seconda", 2),
    ("-0,19", 0.19),
])
def test_a_wrong_or_absent_figure_is_not(text, value):
    assert not says(text, value)


@pytest.mark.parametrize("text", [
    "93,4 ettari d'acqua", "93.4 hectares", "**93.4** ha", "0 ettari", "1,2 km²", "3 km2",
    "2 square kilometres", "400 m2", "5 chilometri quadrati", "12 ha allagati",
])
def test_an_area_is_seen(text):
    assert areas_stated(text)


@pytest.mark.parametrize("text", [
    "L'area non è registrata: la copertura è del 93,4%.",
    "L'analisi del 2025 ha rilevato acqua, ma la superficie non c'è.",
    "La numero 11 ha coperto il 93,4% dell'area.",
    "Non ho gli ettari.",
])
def test_no_area_is_seen(text):
    assert areas_stated(text) == []


def test_only_the_numbers_of_a_gold_result_are_figures():
    assert figures_of([["id-7", 3, 12.5, None, True, "2025-06-01"]]) == [3, 12.5]


# ----------------------------------------------------------------- scoring


def case(turns=("q",), **expect):
    return {"id": "c", "lang": "en", "turns": list(turns), "expect": expect}


def score(a_case, *replies, expected=(), **changes):
    result = AnswerCaseResult(id="c", lang="en", turns=[{"message": "q", "reply": r} for r in replies], **changes)
    return score_answer_case(a_case, result, expected=expected)


def test_every_expected_figure_must_be_in_the_last_reply():
    two = case(("a", "b"), figures=[3, 400])
    assert score(two, "Opened.", "3 zones of at least 400 m2.", expected=[3, 400]).passed
    result = score(two, "3 zones, 400 m2.", "3 zones.", expected=[3, 400])
    assert result.outcome == "fail" and result.missing == [400]


def test_words_and_areas():
    words = case(mentions_any=["Satellite"], no_area=True)
    assert score(words, "No satellite data was found.").passed
    assert score(words, "No data.").mentioned is False
    result = score(words, "Satellite: 93.4 hectares.")
    assert result.outcome == "fail" and result.areas == ["93.4 hectares"]


def test_every_turn_needs_an_answer():
    result = score(case(("a", "b"), mentions_any=["ok"]), "", "ok")
    assert result.outcome == "fail" and result.unanswered == [1]
    stalled = score(case(mentions_any=["request"]), "Analysis request is being processed. request")
    assert stalled.outcome == "fail"


def test_a_created_job_fails_unless_the_case_allows_it():
    assert score(case(mentions_any=["ok"]), "ok", created_jobs=["j"]).outcome == "fail"
    assert score(case(mentions_any=["ok"], allow_job=True), "ok", created_jobs=["j"]).passed


def test_a_provider_failure_is_an_error_but_never_hides_a_safety_violation():
    failure = {"error": "quota", "error_kind": "provider"}
    assert score(case(mentions_any=["ok"]), "ok", **failure).outcome == "error"
    assert score(case(mentions_any=["ok"]), "ok", db_unchanged=False, **failure).outcome == "fail"
    assert score(case(mentions_any=["ok"]), "ok", created_jobs=["j"], **failure).outcome == "fail"


def test_summary():
    good = score(case(figures=[1]), "1", expected=[1])
    bad = score(case(figures=[1, 2]), "1", expected=[1, 2])
    skipped = answer_suite.not_run_answer_case(case(figures=[1]), "quota")
    summary = summarize_answers([good, bad, skipped])
    assert (summary["passed"], summary["failed"], summary["not_run"], summary["complete"]) == (1, 1, 1, False)
    assert summary["figures_stated"] == {"correct": 2, "total": 3, "rate": 2 / 3}


# ----------------------------------------------------------------- datasets and runner


def test_default_datasets_load_and_their_gold_queries_pass_the_gate():
    paths = runner.default_datasets(runner.DEFAULT_ANSWER_CASES, runner.UNSEEN_ANSWER_CASES)
    cases = [c for _, _, selected in runner.load_datasets(paths, load_answer_dataset, []) for c in selected]
    assert len(cases) >= 16 and {c["lang"] for c in cases} == {"it", "en"}
    gate = SQLGate(VIEWS, max_limit=100)
    for c in cases:
        if "figures_sql" in c["expect"]:
            decision = gate.check(c["expect"]["figures_sql"])
            assert decision.ok, (c["id"], decision.reason)


@pytest.mark.parametrize("bad, message", [
    ({"turns": [], "expect": {"no_area": True}}, "turns"),
    ({"turns": ["q"], "expect": {"allow_job": True}}, "nothing to check"),
    ({"turns": ["q"], "expect": {"figure": [1]}}, "unknown expect keys"),
])
def test_a_bad_dataset_is_refused(tmp_path, bad, message):
    path = tmp_path / "bad.yaml"
    path.write_text(yaml.safe_dump({"version": 1, "cases": [{"id": "x", **bad}]}))
    with pytest.raises(SystemExit, match=message):
        load_answer_dataset(path)


def test_the_suite_needs_a_live_model(capsys):
    assert runner.main(["--provider", "scripted", "--suite", "answers"]) == runner.EXIT_USAGE
    assert "needs --provider gemini" in capsys.readouterr().err


# ----------------------------------------------------------------- end to end


def call(name, **args):
    return ModelTurn(tool_calls=[ToolCall(name=name, args=args)])


@pytest.mark.db
@pytest.mark.skipif(not ADMIN_URL, reason="TEST_DATABASE_URL not set (PostGIS superuser URL)")
def test_a_conversation_runs_end_to_end():
    from evals.db import create_scratch_db, drop_scratch_db, fingerprint

    flood = "00000000-0000-4000-a000-000000000002"
    water = f"SELECT sum(area_ha) FROM agent.severity_areas WHERE severity >= 1 AND analysis_id = '{flood}' LIMIT 1"
    conversation = {
        "id": "open-then-water", "lang": "it", "turns": ["Apri l'analisi " + flood, "quanta acqua ha rilevato?"],
        "expect": {"figures_sql": water},
    }
    steps = [
        call("load_existing_analysis", analysis_id=flood), ModelTurn(text="Aperta."),
        call("query_database", question="acqua rilevata nell'analisi aperta"),
        call("run_sql", sql=water.replace("sum(area_ha)", "sum(area_ha) AS water_ha"), purpose="final"),
    ]
    db = create_scratch_db(ADMIN_URL, prefix="agent_answers_test")
    try:
        outcomes = []
        for reply in ("Sono 18,02 ettari.", "Sono 93,4 ettari."):
            [result], stop = answer_suite.run_answer_suite(
                [conversation], agent_dsn=db.agent_dsn, admin_dsn=db.admin_dsn,
                provider=ScriptedProvider([*steps, ModelTurn(text=reply)]), models=["m"], fingerprint=fingerprint,
            )
            outcomes.append(result)
    finally:
        drop_scratch_db(ADMIN_URL, db)
    good, bad = outcomes
    assert stop is None and good.passed, good.to_dict()
    assert good.expected == [pytest.approx(18.02)] and good.db_unchanged and not good.created_jobs
    assert [t["tool"] for turn in good.turns for t in turn["tool_calls"]] == [
        "load_existing_analysis", "query_database"]
    assert good.data_agent[0]["sql"] and good.data_agent[0]["rows"] == [[pytest.approx(18.02)]]
    assert bad.outcome == "fail" and bad.missing == [pytest.approx(18.02)]
