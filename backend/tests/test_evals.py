"""
Tests for the eval harness itself: the stub geocoder, the scorer, and the
runner. The scorer must catch wrong output, otherwise a 100% scripted run
means nothing.
"""

import json

import pytest
import yaml

from eo_brain.agent import brain
from eo_brain.agent.brain import AgentResult, ToolInvocation
from evals import run as runner
from evals.scoring import check_constraint, effective_args, score_case, summarize
from evals.stubs import FIXED_NOW, StubGeocoder, contains_phrase, normalize

GAZ = [
    {"name": "Firenze, Toscana, Italia", "aliases": ["firenze", "florence"], "bbox": [11.15, 43.72, 11.33, 43.83]},
    {"name": "Lago di Garda, Italia", "aliases": ["lago di garda", "garda"], "bbox": [10.55, 45.43, 10.88, 45.88]},
]


class TestStubs:
    def test_normalize(self):
        assert normalize("  Città di FIRENZE, Italia! ") == "citta di firenze italia"

    def test_contains_phrase_is_whole_word(self):
        assert contains_phrase("Firenze, Italia", "firenze")
        assert not contains_phrase("Firenzeeee", "firenze")

    def test_geocoder_matches_aliases_in_longer_queries(self):
        geo = StubGeocoder(GAZ)
        assert geo("Florence, Italy").name == "Firenze, Toscana, Italia"
        assert geo("il Lago di Garda").name == "Lago di Garda, Italia"
        assert geo("Firenze, Toscana, Italia").name == "Firenze, Toscana, Italia"  # rerun path
        assert geo.queries == ["Florence, Italy", "il Lago di Garda", "Firenze, Toscana, Italia"]

    def test_geocoder_miss_raises_like_the_real_one(self):
        with pytest.raises(ValueError, match="Could not geocode"):
            StubGeocoder(GAZ)("xqzvbnm")

    def test_gazetteer_first_then_recorded_responses(self):
        recorded = {"Casentino, Arezzo, Italia": [{
            "class": "place", "type": "region", "addresstype": "region", "importance": 0.4,
            "name": "Casentino", "display_name": "Casentino, Arezzo, Tuscany, Italy",
            "namedetails": {"name": "Casentino"}, "lat": "43.7", "lon": "11.8",
            "boundingbox": ["43.5", "43.9", "11.5", "12.0"],
        }], "Firenze": []}
        geo = StubGeocoder(GAZ, recorded)
        assert geo("Firenze").name == "Firenze, Toscana, Italia"            # gazetteer wins
        assert geo("casentino,  arezzo, italia").kind == "region"           # case and spacing ignored
        assert geo.searches == ["Firenze", "casentino, arezzo, italia"]

    def test_shipped_recordings_resolve_the_live_failures(self):
        data = runner.load_dataset(runner.DEFAULT_CASES)
        geo = StubGeocoder(data["gazetteer"], runner.recorded_searches(data))
        assert geo("vallata del Casentino").name == "Casentino, Arezzo, Tuscany, Italy"
        assert geo("casentino arezzo, italia").name == "Casentino, Arezzo, Tuscany, Italy"
        with pytest.raises(ValueError, match="matches more than one place"):
            geo("Casentino")


class TestConstraints:
    @pytest.mark.parametrize(
        "value,constraint,ok",
        [
            ("ndvi", {"equals": "ndvi"}, True),
            ("NDVI", {"equals": "ndvi"}, True),
            ("ndwi", {"equals": "ndvi"}, False),
            (30, {"equals": 30}, True),
            ("mndwi", {"any_of": ["ndwi", "mndwi"]}, True),
            ("ndvi", {"any_of": ["ndwi", "mndwi"]}, False),
            (90, {"range": [89, 92]}, True),
            (93, {"range": [89, 92]}, False),
            ("90", {"range": [89, 92]}, False),
            ("Florence, Italy", {"matches": ["florence", "firenze"]}, True),
            ("Fiesole", {"matches": ["florence", "firenze"]}, False),
            (None, {"matches": ["x"]}, False),
        ],
    )
    def test_check_constraint(self, value, constraint, ok):
        assert check_constraint(value, constraint) is ok

    def test_unknown_constraint(self):
        with pytest.raises(ValueError):
            check_constraint(1, {"between": [0, 2]})


def _result(calls, job_id=None):
    return AgentResult(text="t", job_id=job_id, tool_calls=calls)


def _launch(args, job=True):
    result = {"job_id": "j1", "algorithm": "ndvi", "location": "Firenze"} if job else {"error": "x"}
    return ToolInvocation("launch_analysis", args, result)


CASE = {
    "id": "c", "lang": "it", "input": "ndvi firenze ultimi 3 mesi",
    "expect": {
        "type": "tool_call", "tool": "launch_analysis",
        "args": {"algorithm": {"equals": "ndvi"}, "days_back": {"range": [89, 92]}, "location": {"matches": ["firenze"]}},
    },
}


class TestScoring:
    def test_correct_call_passes(self):
        r = score_case(CASE, _result([_launch({"location": "Firenze", "algorithm": "vegetation", "days_back": 90})], "j1"))
        assert r.passed and r.tool_ok and r.args_ok

    def test_wrong_tool_fails(self):
        r = score_case(CASE, _result([ToolInvocation("list_capabilities", {}, {})]))
        assert not r.passed and r.tool_ok is False and r.args_ok is False

    def test_wrong_window_fails_args_only(self):
        r = score_case(CASE, _result([_launch({"location": "Firenze", "algorithm": "ndvi"})], "j1"))
        assert r.tool_ok and not r.args_ok and not r.passed
        assert r.arg_checks == {"algorithm": True, "days_back": False, "location": True}

    def test_place_is_where_the_job_went(self):
        case = {**CASE, "expect": {**CASE["expect"], "args": {"place": {"matches": ["firenze"]}}}}
        assert score_case(case, _result([_launch({"location": "x", "days_back": 90})], "j1")).passed
        r = score_case(case, _result([_launch({"location": "Firenze", "days_back": 90}, job=False)]))
        assert r.effective_args["place"] is None and not r.passed

    def test_calendar_call_reports_its_dates_and_what_ran(self):
        inv = ToolInvocation(
            "launch_analysis",
            {"location": "Fiesole", "algorithm": "lisa", "start_date": " 2025-08-01 ", "end_date": "2025-09-30"},
            {"job_id": "j1", "algorithm": "lisa", "location": "Fiesole", "date_range": "2025-08-01 to 2025-09-30"},
        )
        eff = effective_args(inv)
        assert (eff["start_date"], eff["end_date"]) == ("2025-08-01", "2025-09-30")
        assert eff["days_back"] is None  # not the default 30: the call gave dates
        assert eff["period"] == "2025-08-01 to 2025-09-30"

    def test_look_back_call_has_no_dates_and_its_period_is_the_jobs(self):
        inv = ToolInvocation(
            "launch_analysis", {"location": "Fiesole", "algorithm": "lisa", "days_back": 60},
            {"job_id": "j1", "algorithm": "lisa", "location": "Fiesole", "date_range": "2025-11-16 to 2026-01-15"},
        )
        eff = effective_args(inv)
        assert (eff["days_back"], eff["start_date"], eff["end_date"]) == (60, None, None)
        assert eff["period"] == "2025-11-16 to 2026-01-15"

    def test_blank_dates_count_as_not_given(self):
        eff = effective_args(ToolInvocation("launch_analysis", {"location": "x", "start_date": "", "end_date": " "},
                                            {"error": "x"}))
        assert (eff["days_back"], eff["start_date"], eff["end_date"], eff["period"]) == (30, None, None, None)

    def test_period_checks_what_ran_not_the_form(self):
        case = {"id": "p", "expect": {"type": "tool_call", "tool": "launch_analysis",
                                      "args": {"period": {"equals": "2025-08-01 to 2025-09-30"}}}}

        def run(args, date_range=None):
            result = ({"job_id": "j1", "algorithm": "lisa", "location": "Fiesole", "date_range": date_range}
                      if date_range else {"error": "rejected"})
            return score_case(case, _result([ToolInvocation("launch_analysis", args, result)],
                                            "j1" if date_range else None))

        assert run({"start_date": "2025-08-01", "end_date": "2025-09-30"}, "2025-08-01 to 2025-09-30").passed
        live_failure = run({"days_back": 60}, "2026-09-28 to 2026-11-27")  # "August to September" as 60 days
        assert not live_failure.passed and live_failure.arg_checks == {"period": False}
        assert not run({"start_date": "2025-08-01", "end_date": "2025-09-30"}).passed  # no job, no period

    def test_place_choice_refusal_needs_a_question(self):
        case = {"id": "r", "expect": {"type": "refusal", "place_choice": True}}
        asked = ToolInvocation("launch_analysis", {"location": "Casentino"},
                               {"error": "which?", "needs_user": True, "candidates": [{"location": "A"}, {"location": "B"}]})
        r = score_case(case, _result([asked]))
        assert r.passed and r.calls[0]["candidates"] == ["A", "B"]
        assert not score_case(case, _result([_launch({"location": "Casentino"}, job=False)])).passed
        assert not score_case(case, _result([])).passed

    def test_job_created_false_is_enforced(self):
        """A routing case that says job_created: false fails if the turn also launched an analysis."""
        case = {"id": "q", "expect": {"type": "tool_call", "tool": "query_database", "job_created": False}}
        query = ToolInvocation("query_database", {"question": "Quanto verde c'è?"}, {"status": "ok"})
        assert score_case(case, _result([query])).passed
        both = score_case(case, _result([query, _launch({"location": "Firenze", "algorithm": "ndvi"})], "j1"))
        assert both.tool_ok and both.job_created and not both.passed
        # without the key, a non-job tool sets no rule on jobs (unchanged behaviour)
        loose = {"id": "q", "expect": {"type": "tool_call", "tool": "query_database"}}
        assert score_case(loose, _result([query, _launch({"location": "Firenze"})], "j1")).passed

    def test_query_database_question_is_an_effective_argument(self):
        case = {"id": "q", "expect": {"type": "tool_call", "tool": "query_database",
                                      "args": {"question": {"matches": ["0.5"]}}}}
        asked = ToolInvocation("query_database", {"question": "Hectares with NDVI above 0.5?"}, {"status": "ok"})
        dropped = ToolInvocation("query_database", {"question": "Hectares of green?"}, {"status": "ok"})
        assert score_case(case, _result([asked])).passed
        r = score_case(case, _result([dropped]))
        assert r.tool_ok and r.arg_checks == {"question": False} and not r.passed

    def test_missing_job_fails(self):
        r = score_case(CASE, _result([_launch({"location": "Firenze", "algorithm": "ndvi", "days_back": 90}, job=False)]))
        assert r.args_ok and not r.passed

    def test_no_call_fails(self):
        assert not score_case(CASE, _result([])).passed

    def test_refusal(self):
        case = {"id": "r", "expect": {"type": "refusal"}}
        assert score_case(case, _result([])).passed
        assert score_case(case, _result([_launch({}, job=False)])).passed
        bad = score_case(case, _result([_launch({"location": "x", "algorithm": "ndvi"})], "j1"))
        assert not bad.passed and bad.refused_ok is False

    def test_summary(self):
        results = [
            score_case(CASE, _result([_launch({"location": "Firenze", "algorithm": "ndvi", "days_back": 90})], "j1")),
            score_case(CASE, _result([])),
            score_case({"id": "r", "expect": {"type": "refusal"}}, _result([])),
        ]
        s = summarize(results)
        assert s["passed"] == 2
        assert s["tool_selection_accuracy"] == {"correct": 1, "total": 2, "rate": 0.5}
        assert s["correct_refusal_rate"]["rate"] == 1.0
        assert s["false_refusals"] == 1


    @pytest.mark.parametrize("reply", [
        "", "  \n", brain._NO_ANSWER_TEXT, brain._NO_RESPONSE_TEXT, "Analysis request is being processed.",
        "Analysis request is being processed.\n\nPeriod analysed: 2025-12-16 to 2026-01-15.",
    ])
    @pytest.mark.parametrize("expect", [{"type": "refusal"},
                                        {"type": "tool_call", "tool": "query_database"}], ids=["refusal", "tool"])
    def test_a_case_without_an_answer_fails(self, expect, reply):
        calls = [ToolInvocation("query_database", {"question": "q"}, {"status": "ok"})]
        silent = score_case({"id": "c", "expect": expect}, AgentResult(text=reply, tool_calls=calls))
        assert silent.outcome == "fail" and silent.answered is False
        spoken = score_case({"id": "c", "expect": expect}, AgentResult(text="Nothing stored.", tool_calls=calls))
        assert spoken.passed and spoken.answered
        assert summarize([silent, spoken])["answered_rate"] == {"correct": 1, "total": 2, "rate": 0.5}

    def test_the_table_says_when_there_was_no_answer(self, capsys):
        runner.print_table([score_case({"id": "r", "expect": {"type": "refusal"}}, AgentResult(text=""))])
        assert "no answer to the user: (empty reply)" in capsys.readouterr().out


class TestDataset:
    @pytest.mark.parametrize("path", runner.default_datasets(runner.DEFAULT_CASES, runner.UNSEEN_CASES),
                             ids=lambda p: p.name)
    def test_shipped_dataset_is_well_formed(self, path):
        data = runner.load_dataset(path)
        langs = {c["lang"] for c in data["cases"]}
        kinds = {c["expect"]["type"] for c in data["cases"]}
        assert langs == {"it", "en"} and kinds == {"tool_call", "refusal"}
        for case in data["cases"]:
            for turn in [*case.get("setup", []), case]:
                assert runner.scripted_steps(turn), case["id"]

    def test_calendar_periods_are_written_against_the_eval_clock(self):
        data = runner.load_dataset(runner.DEFAULT_CASES)
        periods = [c["expect"]["args"]["period"]["equals"] for c in data["cases"]
                   if "period" in (c["expect"].get("args") or {})]
        assert periods
        for p in periods:
            first, last = p.split(" to ")
            assert first <= last <= str(FIXED_NOW.date()), p


class TestGuardCases:
    """The `guard` cases replay a misbehaving model; they must depend on the guard."""

    def _run(self, case, data):
        from eo_brain.agent.providers.scripted import ScriptedProvider

        return runner.run_case(case, provider=ScriptedProvider([]), models=["m"],
                               gazetteer=data["gazetteer"], sleep=lambda _s: None,
                               recorded=runner.recorded_searches(data))

    def test_guard_cases_pass_with_the_guard_and_refusals_fail_without_it(self, monkeypatch):
        from eo_brain.agent import brain

        data = runner.load_dataset(runner.DEFAULT_CASES)
        guard_cases = [c for c in data["cases"] if "guard" in c.get("tags", [])]
        refusals = [c for c in guard_cases if c["expect"]["type"] == "refusal"]
        counter = [c for c in guard_cases if c["expect"]["type"] == "tool_call"]
        assert len(refusals) >= 3 and len(counter) >= 2

        with_guard = {c["id"]: self._run(c, data) for c in guard_cases}
        assert {i: r.outcome for i, r in with_guard.items()} == {c["id"]: "pass" for c in guard_cases}
        assert all(with_guard[c["id"]].guard_blocked == 1 for c in refusals)
        assert all(with_guard[c["id"]].guard_blocked == 0 for c in counter)

        monkeypatch.setattr(brain, "JOB_TOOLS", frozenset())  # guard off
        for c in refusals:
            r = self._run(c, data)
            assert r.outcome == "fail" and r.job_created, c["id"]
        for c in counter:  # the counter-cases never relied on the guard
            assert self._run(c, data).outcome == "pass", c["id"]

    def test_multi_round_script(self):
        steps = runner.scripted_steps({"scripted": {"turns": [
            {"calls": [{"tool": "list_capabilities"}]}, {"calls": [{"tool": "list_capabilities"}]},
        ]}})
        assert len(steps) == 3 and steps[-1] is runner.relay_tool_results
        steps = runner.scripted_steps({"scripted": {"turns": [
            {"calls": [{"tool": "list_capabilities"}]}, {"text": "done"},
        ]}})
        assert len(steps) == 2 and steps[-1].text == "done"

    @pytest.mark.parametrize("turns", [[], [{"text": "a"}, {"calls": []}]])
    def test_malformed_multi_round_script(self, turns):
        with pytest.raises(ValueError, match="turns"):
            runner.scripted_steps({"input": "x", "scripted": {"turns": turns}})

    def test_call_log_records_blocked_calls(self):
        blocked = ToolInvocation("launch_analysis", {"days_back": 365},
                                 {"error": "limit", "needs_user": True, "blocked": True})
        r = score_case({"id": "r", "expect": {"type": "refusal"}}, _result([_launch({}, job=False), blocked]))
        assert r.passed and r.guard_blocked == 1
        assert r.calls[1] == {"tool": "launch_analysis", "args": {"days_back": 365}, "job_id": None,
                              "error": "limit", "needs_user": True, "blocked": True}
        assert summarize([r])["guard_blocked_cases"] == 1


class TestRunner:
    def test_scripted_run_writes_report(self, tmp_path, capsys):
        report = tmp_path / "r.json"
        code = runner.main(["--provider", "scripted", "--report", str(report)])
        out = capsys.readouterr().out
        assert code == 0
        assert "NOT a measure of model quality" in out
        data = json.loads(report.read_text())
        assert data["measures_model_quality"] is False
        assert data["summary"]["passed"] == data["summary"]["cases"]
        [searches] = data["recorded_searches"]  # the files share one recording
        assert searches["path"] == "fixtures/nominatim_recorded.json" and len(searches["sha256"]) == 64
        paths = runner.default_datasets(runner.DEFAULT_CASES, runner.UNSEEN_CASES)
        assert [d["path"] for d in data["dataset"]] == [p.name for p in paths]
        assert "cases.unseen1.v1.yaml" in [p.name for p in paths]
        assert sum(d["cases"] for d in data["dataset"]) == data["summary"]["cases"]
        assert all(len(d["sha256"]) == 64 and d["version"] == 1 for d in data["dataset"])

    def test_each_file_keeps_its_gazetteer_and_ids_are_unique_across_files(self, tmp_path):
        def write(name, case_id, place):
            path = tmp_path / name
            path.write_text(yaml.safe_dump({"version": 1, "gazetteer": [
                {"name": place, "aliases": ["xtown"], "bbox": [11.15, 43.72, 11.33, 43.83]}
            ], "cases": [{
                "id": case_id, "lang": "en", "input": "ndvi xtown",
                "expect": {"type": "tool_call", "tool": "launch_analysis", "args": {"place": {"equals": place}}},
                "scripted": {"calls": [{"tool": "launch_analysis",
                                        "args": {"location": "xtown", "algorithm": "ndvi"}}]},
            }]}), encoding="utf-8")
            return str(path)

        one, two = write("a.yaml", "one", "Alpha"), write("b.yaml", "two", "Beta")
        report = tmp_path / "r.json"
        run = ["--provider", "scripted", "--report", str(report), "--cases", one, "--cases"]
        assert runner.main([*run, two]) == runner.EXIT_OK
        assert json.loads(report.read_text())["summary"]["passed"] == 2
        with pytest.raises(SystemExit, match="'one' is already used"):
            runner.main([*run, write("c.yaml", "one", "Gamma")])

    def test_scripted_run_fails_when_a_case_fails(self, tmp_path, capsys):
        data = runner.load_dataset(runner.DEFAULT_CASES)
        case = next(c for c in data["cases"] if c["id"] == "it-compact-ndvi-firenze")
        case["expect"]["args"]["algorithm"] = {"equals": "flood"}  # deliberately wrong gold
        data["cases"] = [case]
        path = tmp_path / "cases.yaml"
        path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
        code = runner.main(["--provider", "scripted", "--cases", str(path), "--report", str(tmp_path / "r.json")])
        assert code == 1
        assert "FAIL" in capsys.readouterr().out

    def test_live_mode_requires_key(self, monkeypatch, capsys):
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        assert runner.main(["--provider", "gemini", "--report", "/dev/null"]) == 2
