"""
evals/run.py - Eval runner for both agents.

    python -m evals.run --provider scripted                      # tool suite, offline
    python -m evals.run --provider scripted --suite sql \
        --admin-url postgresql://postgres:postgres@127.0.0.1:5432/postgres
    python -m evals.run --provider gemini [--suite all]          # live, needs GEMINI_API_KEY
    python -m evals.run --provider gemini --suite answers --admin-url ...

Suites:
* ``tools`` (default) - text -> tool call for the orchestrator, including the
  routing cases (stored results vs new analysis). Runs the real ``Agent``
  loop, dispatch and validators; geocoding, job storage, the clock and the
  data agent are stubbed, and the analytics catalog answers every query with
  no rows (evals/stubs.py), so no network and no database.
* ``sql`` - question -> SQL -> rows for the data agent, on a throwaway
  database with the SYNTHETIC seed (evals/sql_suite.py). Needs a PostGIS
  superuser URL (``--admin-url`` or ``TEST_DATABASE_URL``); the runner
  creates and drops its own database.
* ``answers`` - question -> the figures in the reply, over whole conversations
  with the real orchestrator, data agent and catalog on the same kind of
  database (evals/answer_suite.py). Live only: ``--suite all`` skips it with
  the scripted provider.

``scripted`` replays the canned model output stored in each case
(``scripted:``). It checks the harness, the loops, the validators, the SQL
gate and the read-only role. It is NOT a measure of model quality: by
construction it only shows whether the plumbing turns ideal model output
into the expected outcome.

Live runs: a case whose model call failed is outcome "error" and is left out
of every rate; once every model in the chain reports an exhausted daily
quota the run stops and the remaining cases are "not run" (see
evals/provider_guard.py). Each report says how many cases were answered and
whether the run is ``complete``.

All or nothing: a run passes only when every case passes. ``--repeat N`` runs
each selected suite N times in a row, and the verdict is a pass only when every
case passes in every run; the scores of the runs and the cases that did not pass
every time are printed at the end, and each run has its own report
(``<name>-run2.json`` and so on from the second). Repeating stops once the daily
quota is exhausted.

Exit codes:
  0  every case passed, in every run
  1  some case did not pass (live: every run complete, some case failed)
  2  usage or configuration error (missing API key, missing database URL)
  3  live run INCOMPLETE (some case errored or was not run, or a repeat was
     skipped): not a result, whatever else failed
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import yaml

from eo_brain.agent.brain import Agent
from eo_brain.agent.llm import ModelTurn, ToolCall
from eo_brain.agent.providers.scripted import ScriptedProvider, relay_tool_results
from eo_brain.agent.session import SessionStore
from evals.provider_guard import (
    DEFAULT_CASE_RETRIES,
    ProviderGuard,
    one_line,
    print_completeness,
    run_cases,
)
from evals.scoring import CaseResult, errored_case, not_run_case, score_case, summarize
from evals.stubs import (
    FIXED_NOW, InMemoryJobRepository, StubDataAgent, StubGeocoder, load_recorded_searches,
    routing_catalog,
)

HERE = Path(__file__).resolve().parent
DEFAULT_CASES = HERE / "cases.v1.yaml"
DEFAULT_SQL_CASES = HERE / "sql_cases.v1.yaml"
DEFAULT_ANSWER_CASES = HERE / "answer_cases.v1.yaml"
# Sets written without sight of the prompts, run with the two above by default.
UNSEEN_CASES = "cases.unseen*.v1.yaml"
UNSEEN_SQL_CASES = "sql_cases.unseen*.v1.yaml"
UNSEEN_ANSWER_CASES = "answer_cases.unseen*.v1.yaml"
DEFAULT_REPORT_DIR = HERE / "reports"
SCRIPTED_MODEL = "scripted-replay"

EXIT_OK = 0
EXIT_REGRESSION = 1     # some case is not a pass
EXIT_USAGE = 2
EXIT_INCOMPLETE = 3     # live: some case errored or was not run

SCRIPTED_BANNER = (
    "PROVIDER: scripted - replays canned tool calls stored in the case file.\n"
    "This checks the eval harness, the dispatch loop, the stubbed geocoder and the\n"
    "deterministic validators. It is NOT a measure of model quality."
)
LIVE_BANNER = (
    "PROVIDER: {provider} (live) - models: {models}\n"
    "Geocoding, job storage and the clock are stubbed; the model calls are real."
)


def load_dataset(path: Path) -> Dict[str, Any]:
    with open(path, encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    if data.get("version") != 1:
        raise SystemExit(f"{path}: unsupported dataset version {data.get('version')!r}")
    ids = [c["id"] for c in data["cases"]]
    dupes = {i for i in ids if ids.count(i) > 1}
    if dupes:
        raise SystemExit(f"{path}: duplicate case ids {sorted(dupes)}")
    if data.get("recorded_searches"):
        # Recorded Nominatim responses, relative to the dataset; stored absolute
        # so that a copy of the dataset written elsewhere still finds them.
        rec = (Path(path).parent / data["recorded_searches"]).resolve()
        if not rec.is_file():
            raise SystemExit(f"{path}: recorded_searches file not found: {rec}")
        data["recorded_searches"] = str(rec)
    return data


def default_datasets(main_file: Path, unseen: str) -> List[Path]:
    return [main_file, *sorted(HERE.glob(unseen))]


def load_datasets(paths: List[Path], load: Callable[[Path], Dict[str, Any]],
                  only: List[str]) -> List[Tuple[Path, Dict[str, Any], List[Dict[str, Any]]]]:
    """(path, dataset, selected cases) per file. A case id may appear in one file only."""
    loaded = [(path, load(path)) for path in paths]
    seen: Dict[str, Path] = {}
    for path, data in loaded:
        for case in data["cases"]:
            if case["id"] in seen:
                raise SystemExit(f"{path}: case id {case['id']!r} is already used in {seen[case['id']]}")
            seen[case["id"]] = path
    return [(path, data, [c for c in data["cases"] if not only or c["id"] in only]) for path, data in loaded]


def _dataset_meta(datasets) -> List[Dict[str, Any]]:
    return [{"path": path.name, "version": data["version"], "sha256": _sha256(path), "cases": len(cases)}
            for path, data, cases in datasets]


def _print_datasets(suite: str, datasets, extra: str = "") -> None:
    print(f"suite: {suite} - {sum(len(cases) for _, _, cases in datasets)} cases{extra}")
    for path, data, cases in datasets:
        print(f"  dataset: {path.name} (version {data['version']}, {len(cases)} cases)")
    print()


def recorded_searches(data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The dataset's recorded Nominatim responses (searched after the gazetteer), or None."""
    path = data.get("recorded_searches")
    return load_recorded_searches(path) if path else None


def _model_turn(step: Dict[str, Any]) -> ModelTurn:
    if "calls" in step:
        return ModelTurn(tool_calls=[
            ToolCall(name=c["tool"], args=dict(c.get("args") or {})) for c in step["calls"]
        ])
    return ModelTurn(text=step.get("text", ""))


def scripted_steps(turn: Dict[str, Any]) -> List[Any]:
    """
    Canned model output for one user turn:
      {calls: [...]}            one round of tool calls, then relay the results as text
      {text: "..."}             a text answer, no tool call
      {turns: [{calls}, ...]}   several model rounds in the same user turn (e.g. a retry
                                after a rejected call); ends with relay unless the last
                                round is {text}
    """
    script = turn.get("scripted")
    if script is None:
        raise ValueError(f"turn {turn.get('input')!r} has no 'scripted' reply")
    if "turns" in script:
        rounds = list(script["turns"])
        if not rounds or any("calls" not in r for r in rounds[:-1]):
            raise ValueError(f"turn {turn.get('input')!r}: 'turns' needs {{calls}} rounds, "
                             f"optionally ending with one {{text}}")
        steps: List[Any] = [_model_turn(r) for r in rounds]
        if "calls" in rounds[-1]:
            steps.append(relay_tool_results)
        return steps
    if "calls" in script:
        return [_model_turn(script), relay_tool_results]
    return [_model_turn(script)]


def run_case(case: Dict[str, Any], *, provider, models: List[str], gazetteer, sleep,
             recorded: Optional[Dict[str, Any]] = None) -> CaseResult:
    turns = [*case.get("setup", []), case]
    if getattr(provider, "name", "") == "scripted":
        provider = ScriptedProvider([step for t in turns for step in scripted_steps(t)])

    agent = Agent(
        provider,
        models=models,
        job_repo=InMemoryJobRepository(),
        geocode=StubGeocoder(gazetteer, recorded),
        sessions=SessionStore(),
        clock=lambda: FIXED_NOW,
        sleep=sleep,
        data_agent=StubDataAgent(),
        catalog=routing_catalog(),
    )
    session_id = f"eval-{case['id']}"

    for setup in case.get("setup", []):
        res = agent.run(setup["input"], session_id)
        if res.error:  # the model never answered the setup turn: nothing to score
            return errored_case(case, res, during=f"setup turn {setup['input']!r}")
        if setup.get("expect_job", True) and res.job_id is None:
            return score_case(case, res, note=f"setup turn {setup['input']!r} created no job")

    result = agent.run(case["input"], session_id)
    return score_case(case, result)


def _fmt_rate(metric: Dict[str, Any]) -> str:
    if metric["rate"] is None:
        return "n/a"
    return f"{metric['correct']}/{metric['total']} ({metric['rate']:.1%})"


def print_table(results: List[CaseResult]) -> None:
    header = f"{'ID':<36} {'LANG':<4} {'EXPECTED':<31} {'CALLED':<31} {'ARGS':<5} {'JOB':<4} RESULT"
    print(header)
    print("-" * len(header))
    for r in results:
        expected = r.expected_tool or "(refuse)"
        called = ",".join(r.called_tools) or "(none)"
        args = "-" if r.args_ok is None else ("ok" if r.args_ok else "FAIL")
        job = "yes" if r.job_created else "no"
        verdict = r.outcome.upper().replace("_", " ")
        if r.outcome in ("error", "not_run"):
            called, args, job = "-", "-", "-"
        print(f"{r.id[:36]:<36} {r.lang:<4} {expected[:31]:<31} {called[:31]:<31} {args:<5} {job:<4} {verdict}")
        if r.outcome == "error":
            where = f", {r.note}" if r.note else ""
            print(f"    -> no model answer ({r.error_reason or r.error_kind}{where}): {one_line(r.error)}")
        elif r.outcome == "fail":
            bad = [k for k, ok in r.arg_checks.items() if not ok]
            detail = f"args failed: {bad} effective={r.effective_args}" if bad else ""
            print(f"    -> {one_line(r.note or detail or r.tool_errors or r.reply_text)}")
            if not r.answered:
                print(f"    -> no answer to the user: {one_line(r.reply_text) or '(empty reply)'}")
        if r.guard_blocked:
            print(f"    -> needs-user guard refused {r.guard_blocked} job-creating call(s)")
        if r.skills_loaded or r.skills_ok is False:
            verdict = "" if r.skills_ok is None else (" (as expected)" if r.skills_ok else " (NOT as expected)")
            print(f"    -> skills read: {', '.join(r.skills_loaded) or 'none'}{verdict}")


def print_summary(summary: Dict[str, Any], stop_reason: Optional[str] = None) -> None:
    print()
    print_completeness(summary, stop_reason)
    print(f"cases passed            {summary['passed']}/{summary['answered']} answered")
    print(f"replies with an answer  {_fmt_rate(summary['answered_rate'])}")
    print(f"tool-selection accuracy {_fmt_rate(summary['tool_selection_accuracy'])}")
    print(f"argument accuracy       {_fmt_rate(summary['argument_accuracy'])}")
    print(f"correct-refusal rate    {_fmt_rate(summary['correct_refusal_rate'])}")
    print(f"routing accuracy        {_fmt_rate(summary['routing_accuracy'])}  (stored results vs new analysis)")
    print(f"skill loading accuracy  {_fmt_rate(summary['skill_loading_accuracy'])}  "
          f"(cases with expect.skills_loaded; skills read in {summary['cases_with_skills_loaded']} case(s))")
    print(f"false refusals          {summary['false_refusals']}")
    print(f"setup failures          {summary['setup_failures']}  (a setup turn was answered but created no job)")
    print(f"needs-user guard fired  {summary['guard_blocked_cases']} case(s)  "
          f"(a job-creating call was refused after a limit only the user can lift)")


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_report(path: Path, report: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    print(f"\nreport: {path}")


def _run_meta(args, models, banner, guard: Optional[ProviderGuard], summary, stop_reason, started) -> Dict[str, Any]:
    live = args.provider != "scripted"
    warning = None
    if not summary["complete"]:
        warning = (
            f"INCOMPLETE RUN: only {summary['answered']} of {summary['cases']} cases have a scored answer "
            f"({summary['errored']} errored, {summary['not_run']} not run). The rates cover the answered "
            f"cases only and are NOT a result for the dataset."
        )
    return {
        "provider": args.provider,
        "models": models,
        "measures_model_quality": live,
        "complete": summary["complete"],
        "counts": {k: summary[k] for k in ("cases", "answered", "errored", "not_run")},
        "warning": warning,
        "stopped_early": stop_reason,
        "model_requests_sent": guard.requests_sent if guard is not None else None,
        "daily_quota_exhausted": list(guard.exhausted) if guard is not None else [],
        "note": banner,
        "started_at": started.isoformat(),
        "finished_at": datetime.now(timezone.utc).isoformat(),
    }


# What one run of one suite gives back: its summary and the outcome of every case.
SuiteRun = Tuple[Dict[str, Any], Dict[str, str]]


def _run_path(path: Path, run: int) -> Path:
    return path if run == 1 else path.with_name(f"{path.stem}-run{run}{path.suffix}")


def run_tools_suite(args, provider, models, sleep, banner, guard: Optional[ProviderGuard] = None,
                    run: int = 1) -> SuiteRun:
    datasets = load_datasets(args.cases, load_dataset, args.only)
    cases = [c for _, _, selected in datasets for c in selected]
    print(banner)
    _print_datasets("tools", datasets)

    started = datetime.now(timezone.utc)
    # Each case runs on the gazetteer and recorded searches of its own file.
    places: Dict[str, Dict[str, Any]] = {}
    for _, data, selected in datasets:
        recorded = recorded_searches(data)
        for case in selected:
            places[case["id"]] = {"gazetteer": data["gazetteer"], "recorded": recorded}
    results, stop_reason = run_cases(
        cases,
        lambda c: run_case(c, provider=provider, models=models, sleep=sleep, **places[c["id"]]),
        not_run=not_run_case,
        guard=guard,
        case_retries=args.case_retries if guard is not None else 0,
        pause=sleep,
    )
    summary = summarize(results)
    print_table(results)
    print_summary(summary, stop_reason)

    searches = sorted({data["recorded_searches"] for _, data, _ in datasets if data.get("recorded_searches")})
    _write_report(_run_path(args.report or DEFAULT_REPORT_DIR / f"{args.provider}.json", run), {
        "schema": "agent-tool-call-eval-report/v2",
        **_run_meta(args, models, banner, guard, summary, stop_reason, started),
        "dataset": _dataset_meta(datasets),
        "recorded_searches": [{"path": os.path.relpath(p, HERE), "sha256": _sha256(Path(p))} for p in searches],
        "summary": summary,
        "cases": [r.to_dict() for r in results],
    })
    return summary, {r.id: r.outcome for r in results}


def run_sql_suite_cli(args, provider, models, banner, guard: Optional[ProviderGuard] = None,
                      sleep=time.sleep, run: int = 1) -> Optional[SuiteRun]:
    from evals import sql_suite
    from evals.db import create_scratch_db, drop_scratch_db, fingerprint

    admin_url = args.admin_url or os.environ.get("TEST_DATABASE_URL")
    if not admin_url:
        print("--suite sql needs --admin-url or TEST_DATABASE_URL (a PostGIS superuser URL).", file=sys.stderr)
        return None
    datasets = load_datasets(args.sql_cases, sql_suite.load_sql_dataset, args.only)
    cases = [c for _, _, selected in datasets for c in selected]
    if args.provider == "scripted":
        banner = sql_suite.SCRIPTED_SQL_BANNER
    print(banner)
    _print_datasets("sql", datasets, ", SYNTHETIC seed")

    started = datetime.now(timezone.utc)
    if guard is not None and guard.all_exhausted:
        # Nothing can be answered: do not even build the scratch database.
        stop_reason = guard.stop_reason()
        results = [sql_suite.not_run_sql_case(c, stop_reason) for c in cases]
    else:
        db = create_scratch_db(admin_url, prefix="agent_eval")
        try:
            results, stop_reason = sql_suite.run_sql_suite(
                cases, agent_dsn=db.agent_dsn, admin_dsn=db.admin_dsn,
                provider=provider, models=models, fingerprint=fingerprint,
                guard=guard, case_retries=args.case_retries if guard is not None else 0, pause=sleep,
            )
        finally:
            drop_scratch_db(admin_url, db)
    summary = sql_suite.summarize_sql(results)
    sql_suite.print_sql_table(results)
    sql_suite.print_sql_summary(summary, stop_reason)

    _write_report(_run_path(args.sql_report or DEFAULT_REPORT_DIR / f"{args.provider}-sql.json", run), {
        "schema": "data-agent-sql-eval-report/v2",
        **_run_meta(args, models, banner, guard, summary, stop_reason, started),
        "dataset": _dataset_meta(datasets),
        "seed": {"path": "fixtures/synthetic_seed.sql", "sha256": _sha256(HERE / "fixtures" / "synthetic_seed.sql")},
        "summary": summary,
        "cases": [r.to_dict() for r in results],
    })
    return summary, {r.id: r.outcome for r in results}


def run_answer_suite_cli(args, provider, models, banner, guard: Optional[ProviderGuard] = None,
                         sleep=time.sleep, run: int = 1) -> Optional[SuiteRun]:
    from evals import answer_suite
    from evals.db import create_scratch_db, drop_scratch_db, fingerprint

    admin_url = args.admin_url or os.environ.get("TEST_DATABASE_URL")
    if not admin_url:
        print("--suite answers needs --admin-url or TEST_DATABASE_URL (a PostGIS superuser URL).", file=sys.stderr)
        return None
    datasets = load_datasets(args.answer_cases, answer_suite.load_answer_dataset, args.only)
    cases = [c for _, _, selected in datasets for c in selected]
    print(banner)
    _print_datasets("answers", datasets, ", SYNTHETIC seed")

    started = datetime.now(timezone.utc)
    if guard is not None and guard.all_exhausted:
        stop_reason = guard.stop_reason()
        results = [answer_suite.not_run_answer_case(c, stop_reason) for c in cases]
    else:
        gazetteer = {c["id"]: data.get("gazetteer", []) for _, data, selected in datasets for c in selected}
        db = create_scratch_db(admin_url, prefix="agent_answers")
        try:
            results, stop_reason = answer_suite.run_answer_suite(
                cases, agent_dsn=db.agent_dsn, admin_dsn=db.admin_dsn,
                provider=provider, models=models, fingerprint=fingerprint, gazetteer=gazetteer,
                guard=guard, case_retries=args.case_retries if guard is not None else 0, pause=sleep,
            )
        finally:
            drop_scratch_db(admin_url, db)
    summary = answer_suite.summarize_answers(results)
    answer_suite.print_answer_table(results)
    answer_suite.print_answer_summary(summary, stop_reason)

    _write_report(_run_path(args.answer_report or DEFAULT_REPORT_DIR / f"{args.provider}-answers.json", run), {
        "schema": "answer-eval-report/v1",
        **_run_meta(args, models, banner, guard, summary, stop_reason, started),
        "dataset": _dataset_meta(datasets),
        "seed": {"path": "fixtures/synthetic_seed.sql", "sha256": _sha256(HERE / "fixtures" / "synthetic_seed.sql")},
        "summary": summary,
        "cases": [r.to_dict() for r in results],
    })
    return summary, {r.id: r.outcome for r in results}


def repeat_suite(run_once: Callable[[int], Optional[SuiteRun]], repeat: int,
                 guard: Optional[ProviderGuard]) -> Optional[List[SuiteRun]]:
    """Up to ``repeat`` runs of one suite; fewer once the daily quota is gone. None: it cannot run."""
    runs: List[SuiteRun] = []
    for run in range(1, repeat + 1):
        if repeat > 1:
            print(f"{'' if run == 1 else chr(10)}run {run} of {repeat}")
        done = run_once(run)
        if done is None:
            return None
        runs.append(done)
        if guard is not None and guard.all_exhausted:
            break
    return runs


def print_repeats(suite: str, runs: List[SuiteRun], repeat: int) -> None:
    scores = ", ".join(f"run {i}: {s['passed']}/{s['cases']}" for i, (s, _) in enumerate(runs, 1))
    print(f"\n{suite} suite over {len(runs)} of {repeat} runs - {scores}")
    passes = {case: sum(outcomes[case] == "pass" for _, outcomes in runs) for case in runs[0][1]}
    unstable = {case: k for case, k in passes.items() if k < len(runs)}
    if not unstable:
        print("every case passed in every run made")
        return
    print("cases that did not pass every time (passes/runs):")
    for case, k in unstable.items():
        print(f"  {case}  {k}/{len(runs)}")


def make_live_provider(args):
    """(provider, models) for --provider gemini. Separate so tests can swap in a fake."""
    from eo_brain.agent.providers.gemini import GeminiProvider, model_chain_from_env

    return GeminiProvider(), (args.model or model_chain_from_env())


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--provider", choices=["scripted", "gemini"], required=True)
    ap.add_argument("--suite", choices=["tools", "sql", "answers", "all"], default="tools")
    ap.add_argument("--cases", type=Path, action="append",
                    help=f"tool-suite dataset, repeatable (default: {DEFAULT_CASES.name} and {UNSEEN_CASES})")
    ap.add_argument("--sql-cases", type=Path, action="append",
                    help=f"sql-suite dataset, repeatable (default: {DEFAULT_SQL_CASES.name} and {UNSEEN_SQL_CASES})")
    ap.add_argument("--answer-cases", type=Path, action="append",
                    help=f"answers-suite dataset, repeatable (default: {DEFAULT_ANSWER_CASES.name} "
                         f"and {UNSEEN_ANSWER_CASES})")
    ap.add_argument("--admin-url", help="PostGIS superuser URL for the sql and answers suites (default: $TEST_DATABASE_URL)")
    ap.add_argument("--model", action="append", help="model id (repeat for a fallback chain); gemini only")
    ap.add_argument("--only", action="append", default=[], help="run only these case ids")
    ap.add_argument("--repeat", type=int, default=1,
                    help="run each selected suite N times in a row; a pass needs every case to pass in "
                         "every run (default 1)")
    ap.add_argument("--case-retries", type=int, default=DEFAULT_CASE_RETRIES,
                    help="live only: re-runs of a case that errored on a transient provider failure "
                         f"(5xx, timeout, per-minute 429), after a pause (default {DEFAULT_CASE_RETRIES}; 0 = off)")
    ap.add_argument("--report", type=Path, help="tool-suite JSON report (default: evals/reports/<provider>.json)")
    ap.add_argument("--sql-report", type=Path,
                    help="sql-suite JSON report (default: evals/reports/<provider>-sql.json)")
    ap.add_argument("--answer-report", type=Path,
                    help="answers-suite JSON report (default: evals/reports/<provider>-answers.json)")
    ap.add_argument("--verbose", action="store_true", help="show agent logs")
    args = ap.parse_args(argv)
    if args.repeat < 1:
        ap.error("--repeat must be at least 1")
    args.cases = args.cases or default_datasets(DEFAULT_CASES, UNSEEN_CASES)
    args.sql_cases = args.sql_cases or default_datasets(DEFAULT_SQL_CASES, UNSEEN_SQL_CASES)
    args.answer_cases = args.answer_cases or default_datasets(DEFAULT_ANSWER_CASES, UNSEEN_ANSWER_CASES)
    logging.basicConfig(level=logging.INFO if args.verbose else logging.CRITICAL)

    guard: Optional[ProviderGuard] = None
    if args.provider == "scripted" and args.suite == "answers":
        from evals.answer_suite import LIVE_ONLY

        print(f"--suite answers with --provider scripted: {LIVE_ONLY}.", file=sys.stderr)
        return EXIT_USAGE
    if args.provider == "scripted":
        provider: Any = ScriptedProvider([])
        models = [SCRIPTED_MODEL]
        sleep = lambda _s: None  # noqa: E731 - no real waiting offline
        banner = SCRIPTED_BANNER
    else:
        if not os.environ.get("GEMINI_API_KEY"):
            print("--provider gemini needs GEMINI_API_KEY in the environment.", file=sys.stderr)
            return EXIT_USAGE
        live_provider, models = make_live_provider(args)
        guard = provider = ProviderGuard(live_provider, models)
        sleep = time.sleep
        banner = LIVE_BANNER.format(provider=args.provider, models=", ".join(models))

    suites: Dict[str, List[SuiteRun]] = {}
    if args.suite in ("tools", "all"):
        suites["tools"] = repeat_suite(
            lambda run: run_tools_suite(args, provider, models, sleep, banner, guard, run), args.repeat, guard)
    if args.suite in ("sql", "all"):
        if args.suite == "all":
            print("\n" + "=" * 100 + "\n")
        runs = repeat_suite(
            lambda run: run_sql_suite_cli(args, provider, models, banner, guard, sleep, run), args.repeat, guard)
        if runs is None:
            return EXIT_USAGE
        suites["sql"] = runs
    if args.suite == "all" and args.provider == "scripted":
        from evals.answer_suite import LIVE_ONLY

        print(f"\nanswers suite skipped: {LIVE_ONLY}.")
    elif args.suite in ("answers", "all"):
        if args.suite == "all":
            print("\n" + "=" * 100 + "\n")
        runs = repeat_suite(
            lambda run: run_answer_suite_cli(args, provider, models, banner, guard, sleep, run), args.repeat, guard)
        if runs is None:
            return EXIT_USAGE
        suites["answers"] = runs
    if args.repeat > 1:
        for name, runs in suites.items():
            print_repeats(name, runs, args.repeat)

    summaries = [summary for runs in suites.values() for summary, _ in runs]
    if args.provider != "scripted":
        skipped = any(len(runs) < args.repeat for runs in suites.values())
        if skipped or not all(s["complete"] for s in summaries):
            print(f"\nexit {EXIT_INCOMPLETE}: the live run is INCOMPLETE - see the warning in the report(s).")
            return EXIT_INCOMPLETE
    # All or nothing: one case that does not pass, in one run, fails the whole.
    return EXIT_OK if all(s["passed"] == s["cases"] for s in summaries) else EXIT_REGRESSION


if __name__ == "__main__":
    sys.exit(main())
