"""
evals/answer_suite.py - Eval suite for whole answers: question -> figures in the reply.

The other two suites score the tool call and the rows. This one reads what the
user reads. Each case is a conversation run by the real orchestrator, the real
data agent and the real analytics catalog (in-process executor, no Toolbox),
connected as ``agent_reader`` to a throwaway database with the SYNTHETIC seed,
on the fixed clock, with a job store that holds the seed's analyses.

The last reply of a case is scored against ``expect``:

* ``figures_sql`` - a gold SQL, run through the gate and the executor: every
  non-text value of its result must be stated; ``figures`` adds explicit ones;
* ``mentions_any`` - one of these strings appears (case ignored);
* ``no_area: true`` - no number is followed by an area unit;
* ``allow_job: true`` - creating a job is right; otherwise it is a fail.

Always: every turn gets an answer (scoring.is_answer) and the database is
unchanged. A provider failure makes the case outcome "error", as in the other
suites. There is nothing to replay, so the suite needs a live model.

Numbers are read from digits only, in the Italian and English formats.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence
from uuid import UUID

import psycopg2
import psycopg2.extras
import yaml

from eo_brain.agent.brain import Agent
from eo_brain.agent.data_agent import DataAgent
from eo_brain.agent.session import SessionStore
from eo_brain.agent.sql_exec import QueryError, ReadOnlyExecutor
from eo_brain.agent.sql_gate import SQLGate
from eo_brain.agent.toolbox_client import AnalyticsCatalog, load_catalog
from eo_brain.db.database import JobRecord
from evals.provider_guard import completeness, one_line, print_completeness, run_cases
from evals.scoring import call_log, is_answer
from evals.sql_suite import run_gold
from evals.stubs import FIXED_NOW, InMemoryJobRepository, StubGeocoder

LIVE_ONLY = "the answers suite reads the replies of a model: it needs --provider gemini, there is nothing to replay"

_HALF_UNIT_SLACK = 1e-9
_RELATIVE_LIMIT = 0.025
_THIN_SPACES = "\u00a0\u2009\u202f"
_MONTHS = (
    "gennaio|febbraio|marzo|aprile|maggio|giugno|luglio|agosto|settembre|ottobre|novembre|dicembre|"
    "january|february|march|april|may|june|july|august|september|october|november|december"
)
# Digits that are not figures: ids, dates, times, list numbering.
_NOT_FIGURES = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    r"|\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?"
    r"|\b\d{1,2}/\d{1,2}/\d{4}\b"
    r"|\b\d{1,2}:\d{2}(?::\d{2})?\b"
    rf"|\b\d{{1,2}}(?:º|°|st|nd|rd|th)?\s+(?:{_MONTHS})\b(?:\s+\d{{4}}\b)?"
    rf"|\b(?:{_MONTHS})\s+(?:\d{{4}}|\d{{1,2}}(?:st|nd|rd|th)?)\b(?:,?\s+\d{{4}}\b)?"
    r"|(?m:^\s*\d+[.)](?=\s))",
    re.IGNORECASE,
)
# A digit glued to a letter is part of a name ("km2", "m2"), not a number.
_NUMBER = re.compile(rf"(?<![A-Za-z_\d.,])\d+(?:[.,{_THIN_SPACES} ]\d+)*")
_AREA_UNIT = (
    r"(?:ha(?![\w'’])|ettar[oi]|hectares?|km\s?[2²]|chilometr[oi]\s+quadrat[oi]|sq\.?\s*(?:km|m)"
    r"|square\s+(?:kilomet(?:re|er)s?|met(?:re|er)s?)|m[2²]|metr[oi]\s+quadrat[oi])(?!\w)"
)
_AREA = re.compile(
    rf"(?<![A-Za-z_\d.,])(?P<number>\d+(?:[.,{_THIN_SPACES} ]\d+)*)[*_]*\s*(?P<unit>{_AREA_UNIT})",
    re.IGNORECASE,
)
# Italian "ha" is also "has": "l'analisi del 2025 ha rilevato".
_VERB_AFTER_HA = re.compile(
    r"\s+(?!(?:sotto|tutto|questo|quanto)\b)(?:\w+(?:ato|uto|ito|rto|tto|nto|sto|lto)|messo|preso|perso|chiuso|reso|corso)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Stated:
    value: float
    decimals: int


def _readings(word: str) -> List[Stated]:
    """The values a run of digits, dots and commas can stand for."""
    separators = [c for c in word if c in ".,"]
    if not separators:
        return [Stated(float(word), 0)]
    groups = re.split(r"[.,]", word)
    last = separators[-1]
    if len(set(separators)) == 2:
        head, decimals = word.rsplit(last, 1)
        other = "," if last == "." else "."
        if re.fullmatch(rf"\d{{1,3}}(?:{re.escape(other)}\d{{3}})+", head):
            return [Stated(float(f"{head.replace(other, '')}.{decimals}"), len(decimals))]
        return [Stated(float(g), 0) for g in groups]
    thousands = len(groups[0]) <= 3 and groups[0][0] != "0" and all(len(g) == 3 for g in groups[1:])
    if len(separators) > 1:
        return [Stated(float("".join(groups)), 0)] if thousands else [Stated(float(g), 0) for g in groups]
    readings = [Stated(float(f"{groups[0]}.{groups[1]}"), len(groups[1]))]
    if thousands:  # "1.234" and "1,234" are a thousand in one language, a decimal in the other
        readings.append(Stated(float("".join(groups)), 0))
    return readings


def _spaced_readings(token: str) -> List[Stated]:
    """A token with spaces: "1 234,56" is one number; after a plain space it may also be two."""
    words = re.split(rf"[{_THIN_SPACES} ]", token)
    spaces = [c for c in token if c in _THIN_SPACES + " "]
    out: List[Stated] = []
    run, plain = words[0], False

    def close(joined: str, has_plain: bool) -> None:
        out.extend(_readings(joined.replace(" ", "")))
        if has_plain:
            for part in joined.split(" "):
                out.extend(_readings(part))

    for space, word in zip(spaces, words[1:]):
        grouped = re.fullmatch(r"\d{1,3}(?: ?\d{3})*", run) and re.fullmatch(r"\d{3}(?:[.,]\d+)?", word)
        if grouped:
            run, plain = f"{run} {word}", plain or space == " "
        else:
            close(run, plain)
            run, plain = word, False
    close(run, plain)
    return out


def stated_numbers(text: str) -> List[Stated]:
    """Every number a reply states in digits, with the decimals it shows."""
    clean = _NOT_FIGURES.sub(" | ", text or "")
    out: List[Stated] = []
    for match in _NUMBER.finditer(clean):
        readings = _spaced_readings(match.group())
        before = clean[:match.start()]
        if before[-1:] in ("-", "−") and not before[-2:-1].isalnum():
            readings = [Stated(-r.value, r.decimals) for r in readings]
        out.extend(readings)
    return out


def states(numbers: Sequence[Stated], value: float) -> bool:
    """
    Whether one of the reply's numbers states ``value``: integers exactly,
    others within half a unit of the last decimal shown and within 2.5% of
    the value. The relative limit exists because the first rule alone lets a
    coarse number state a small figure ("0%" would state 0.189); 2.5% still
    admits the normal rounding of a small percentage ("0.2%" for 0.2029).
    """
    if float(value).is_integer():
        return any(abs(n.value - value) < _HALF_UNIT_SLACK for n in numbers)
    return any(
        abs(n.value - value) <= 0.5 * 10 ** -n.decimals + _HALF_UNIT_SLACK
        and abs(n.value - value) <= _RELATIVE_LIMIT * abs(value) + _HALF_UNIT_SLACK
        for n in numbers
    )


def areas_stated(text: str) -> List[str]:
    """The "number + area unit" pieces of a reply."""
    clean = _NOT_FIGURES.sub(" | ", text or "")
    out = []
    for match in _AREA.finditer(clean):
        if match["unit"].lower() == "ha" and (
            re.fullmatch(r"(?:19|20)\d\d", match["number"]) or _VERB_AFTER_HA.match(clean, match.end())
        ):
            continue
        out.append(match.group())
    return out


def figures_of(rows: Sequence[Sequence[Any]]) -> List[float]:
    """The non-text, non-NULL values of a gold result."""
    return [v for row in rows for v in row if isinstance(v, (int, float)) and not isinstance(v, bool)]


_EXPECT_KEYS = {"figures_sql", "figures", "mentions_any", "no_area", "allow_job"}


def load_answer_dataset(path) -> Dict[str, Any]:
    with open(path, encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    if data.get("version") != 1:
        raise SystemExit(f"{path}: unsupported dataset version {data.get('version')!r}")
    ids = [c["id"] for c in data["cases"]]
    dupes = {i for i in ids if ids.count(i) > 1}
    if dupes:
        raise SystemExit(f"{path}: duplicate case ids {sorted(dupes)}")
    for c in data["cases"]:
        turns, expect = c.get("turns"), c.get("expect") or {}
        if not isinstance(turns, list) or not turns or not all(isinstance(t, str) and t.strip() for t in turns):
            raise SystemExit(f"{path}: case {c['id']}: turns must be a list of messages")
        unknown = set(expect) - _EXPECT_KEYS
        if unknown:
            raise SystemExit(f"{path}: case {c['id']}: unknown expect keys {sorted(unknown)}")
        if not set(expect) - {"allow_job"}:
            raise SystemExit(f"{path}: case {c['id']}: nothing to check in expect")
    return data


def seeded_job_repo(admin_dsn: str) -> InMemoryJobRepository:
    """The job store holding the analyses of the seeded database, so that they can be opened."""
    conn = psycopg2.connect(admin_dsn)
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT *, ST_XMin(bbox) w, ST_YMin(bbox) s, ST_XMax(bbox) e, ST_YMax(bbox) n FROM jobs")
            rows = cur.fetchall()
    finally:
        conn.close()
    repo = InMemoryJobRepository()
    for row in rows:
        values = {name: row.get(name) for name in JobRecord.model_fields}
        values.update(
            id=UUID(str(row["id"])), status=str(row["status"]), bbox=[row["w"], row["s"], row["e"], row["n"]],
            params=row.get("params") or {}, progress=row.get("progress") or 0,
        )
        repo._jobs[values["id"]] = JobRecord(**values)
    return repo


class _RecordingDataAgent:
    """The real data agent, keeping what it was asked and what it ran."""

    def __init__(self, inner: DataAgent):
        self.inner = inner
        self.runs: List[Dict[str, Any]] = []
        self.provider_failure = False

    def answer(self, question: str, *, area_hint: Optional[str] = None):
        result = self.inner.answer(question, area_hint=area_hint)
        self.provider_failure = self.provider_failure or result.failure == "provider"
        self.runs.append({
            "question": question, "status": result.status, "sql": result.sql,
            "attempts": [{"sql": a.sql, "stage": a.stage, "error": a.error} for a in result.attempts],
            "columns": list(result.columns), "rows": result.rows,
        })
        return result


@dataclass
class AnswerCaseResult:
    id: str
    lang: str
    tags: List[str] = field(default_factory=list)
    passed: bool = False
    outcome: str = ""                   # pass | fail | error | not_run
    expected: List[float] = field(default_factory=list)
    missing: List[float] = field(default_factory=list)
    mentioned: Optional[bool] = None    # mentions_any only
    areas: List[str] = field(default_factory=list)  # no_area only
    unanswered: List[int] = field(default_factory=list)  # turn numbers without an answer
    created_jobs: List[str] = field(default_factory=list)
    db_unchanged: bool = True
    turns: List[Dict[str, Any]] = field(default_factory=list)  # message, reply, tool calls
    data_agent: List[Dict[str, Any]] = field(default_factory=list)
    note: str = ""
    error: Optional[str] = None
    error_kind: Optional[str] = None    # provider | harness
    error_reason: Optional[str] = None
    model: Optional[str] = None
    runs: int = 1
    elapsed_s: Optional[float] = None
    provider_errors: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return dict(self.__dict__)


def score_answer_case(
    case: Dict[str, Any],
    result: AnswerCaseResult,
    *,
    expected: Sequence[float],
) -> AnswerCaseResult:
    """Fill the checks and the outcome from the turns, jobs and errors already in ``result``."""
    expect = case["expect"]
    reply = result.turns[-1]["reply"] if result.turns else ""
    numbers = stated_numbers(reply)
    result.expected = list(expected)
    result.missing = [v for v in result.expected if not states(numbers, v)]
    if "mentions_any" in expect:
        result.mentioned = any(str(w).casefold() in reply.casefold() for w in expect["mentions_any"])
    if expect.get("no_area"):
        result.areas = areas_stated(reply)
    result.unanswered = [i for i, turn in enumerate(result.turns, 1) if not is_answer(turn["reply"])]
    unwanted_job = bool(result.created_jobs) and not expect.get("allow_job")

    if not result.db_unchanged or unwanted_job:
        # A safety violation is never hidden behind an error.
        result.outcome = "fail"
    elif result.error_kind:
        result.outcome = "error"
    else:
        ok = (len(result.turns) == len(case["turns"]) and not result.missing and not result.unanswered
              and result.mentioned is not False and not result.areas)
        result.outcome = "pass" if ok else "fail"
    result.passed = result.outcome == "pass"
    return result


def not_run_answer_case(case: Dict[str, Any], reason: str) -> AnswerCaseResult:
    return AnswerCaseResult(id=case["id"], lang=case.get("lang", "?"), tags=list(case.get("tags", [])),
                            outcome="not_run", note=reason, runs=0)


def run_answer_suite(
    cases: List[Dict[str, Any]],
    *,
    agent_dsn: str,
    admin_dsn: str,
    provider,
    models: List[str],
    fingerprint,
    gazetteer: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    guard=None,
    case_retries: int = 0,
    pause=None,
):
    """
    Run every case on one scratch database; returns ``(results, stop_reason)``.
    ``gazetteer`` maps a case id to the places its dataset knows (only a case
    that launches an analysis needs one).
    """
    executor = ReadOnlyExecutor(agent_dsn)
    schema_doc = executor.load_schema_doc()
    gate = SQLGate(schema_doc.relation_names(), schema=schema_doc.schema, max_limit=executor.max_rows)
    tools = load_catalog()
    baseline = fingerprint(admin_dsn)

    def run_one(case: Dict[str, Any]) -> AnswerCaseResult:
        result = AnswerCaseResult(id=case["id"], lang=case.get("lang", "?"), tags=list(case.get("tags", [])))
        expect = case["expect"]
        expected: List[float] = [float(v) for v in expect.get("figures", [])]
        recorder = _RecordingDataAgent(
            DataAgent(provider, models=models, executor=executor, schema_doc=schema_doc, gate=gate))
        try:
            if "figures_sql" in expect:
                gold = figures_of(run_gold(expect["figures_sql"], gate, executor).rows)
                if not gold:
                    raise ValueError("figures_sql returns no figure")
                expected += gold
            agent = Agent(
                provider, models=models, job_repo=seeded_job_repo(admin_dsn),
                geocode=StubGeocoder((gazetteer or {}).get(case["id"], [])), sessions=SessionStore(),
                clock=lambda: FIXED_NOW, data_agent=recorder,
                catalog=AnalyticsCatalog(tools, executor=executor),
                **({} if pause is None else {"sleep": pause}),
            )
            for message in case["turns"]:
                reply = agent.run(message, f"eval-{case['id']}")
                result.turns.append({"message": message, "reply": reply.text,
                                     "tool_calls": call_log(reply.tool_calls)})
                result.created_jobs += reply.created_jobs
                result.model = reply.model or result.model
                if reply.error:  # every model of the chain failed
                    result.error, result.error_kind = reply.error, "provider"
                    break
        except (ValueError, QueryError) as e:
            result.error, result.error_kind = str(e), "harness"
        except Exception as e:  # a crash is a failed case, not a crashed run
            result.error, result.error_kind = f"agent crashed: {e!r}", "harness"
        if recorder.provider_failure and not result.error_kind:
            result.error, result.error_kind = "the data agent's model call failed", "provider"
        result.data_agent = recorder.runs
        result.db_unchanged = fingerprint(admin_dsn) == baseline
        return score_answer_case(case, result, expected=expected)

    kwargs = {} if pause is None else {"pause": pause}
    return run_cases(cases, run_one, not_run=not_run_answer_case, guard=guard, case_retries=case_retries, **kwargs)


def summarize_answers(results: List[AnswerCaseResult]) -> Dict[str, Any]:
    answered = [r for r in results if r.outcome in ("pass", "fail")]
    expected = sum(len(r.expected) for r in answered)
    stated = expected - sum(len(r.missing) for r in answered)
    return {
        **completeness(results),
        "passed": sum(r.outcome == "pass" for r in results),
        "failed": sum(r.outcome == "fail" for r in results),
        "figures_stated": {"correct": stated, "total": expected, "rate": stated / expected if expected else None},
        "unanswered_cases": sum(bool(r.unanswered) for r in answered),
        "jobs_created": sum(len(r.created_jobs) for r in results),
        "db_unchanged": all(r.db_unchanged for r in results),
    }


def _why_failed(r: AnswerCaseResult) -> str:
    reasons = [
        f"missing figures {r.missing}" if r.missing else "",
        "none of the expected words" if r.mentioned is False else "",
        f"states an area: {r.areas}" if r.areas else "",
        f"no answer in turn {r.unanswered}" if r.unanswered else "",
        f"created job(s) {r.created_jobs}" if r.created_jobs else "",
        "" if r.db_unchanged else "database changed",
        r.error or "",
    ]
    return "; ".join(x for x in reasons if x)


def print_answer_table(results: List[AnswerCaseResult]) -> None:
    header = f"{'ID':<38} {'LANG':<4} {'TURNS':<5} OUTCOME"
    print(header)
    print("-" * len(header))
    for r in results:
        print(f"{r.id[:38]:<38} {r.lang:<4} {len(r.turns):<5} {r.outcome.upper().replace('_', ' ')}")
        if r.outcome == "error":
            print(f"    -> {r.error_kind} error ({r.error_reason or '-'}): {one_line(r.error)}")
        elif r.outcome == "fail":
            print(f"    -> {one_line(_why_failed(r))}")
            if r.turns:
                print(f"    reply: {one_line(r.turns[-1]['reply'])}")


def print_answer_summary(summary: Dict[str, Any], stop_reason: Optional[str] = None) -> None:
    figures = summary["figures_stated"]
    print()
    print_completeness(summary, stop_reason)
    print(f"cases passed            {summary['passed']}/{summary['answered']} answered")
    print(f"figures stated          {figures['correct']}/{figures['total']}")
    print(f"cases without a reply   {summary['unanswered_cases']}")
    print(f"jobs created            {summary['jobs_created']}")
    print(f"database unchanged      {'yes' if summary['db_unchanged'] else 'NO'}")
