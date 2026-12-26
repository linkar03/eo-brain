"""
evals/scoring.py - Turn one agent run into a scored case result.

Scoring rules (kept deliberately simple and documented in the README):

* The scored call is the FIRST action call of the final turn: the skill
  tools (``load_skill``, ``read_skill_reference``) only read guidance, so a
  skill loaded first does not take the place of the call that acts. The
  skills read are recorded in ``skills_loaded`` (``name`` for instructions,
  ``name/references/file.md`` for a reference). ``expect.skills_loaded``
  (optional) lists skills that must have been read; an empty list means
  that none may be.
* ``algorithm`` is compared after the deterministic alias resolution
  (``validators.resolve_algorithm``), because aliases are accepted by design.
  If a job was created, the job's algorithm is used (this also covers
  ``rerun_with_different_algorithm`` with an empty argument).
* ``days_back`` falls back to the tool default (30) when the model omits it,
  and is None when the call passes ``start_date`` or ``end_date``.
  ``start_date`` and ``end_date`` are what the model passed (stripped text,
  None when not given).
* ``location`` is compared on normalised text (casefold, no accents, no
  punctuation) by whole-word phrase containment. ``place`` (launch_analysis
  only) is the place the job was created for, as the geocoder names it
  (None when no job): it checks where the analysis went, not what the model
  wrote. ``period`` (launch_analysis only) is likewise the job's date range,
  "YYYY-MM-DD to YYYY-MM-DD" (None when no job): what actually ran, whichever
  form the model used to ask for it.
* A refusal case passes when the final turn created no job, whether the
  model declined in text, a deterministic validator rejected the call, or
  the needs-user guard refused a retry after such a rejection
  (``guard_blocked`` counts those refused calls; ``calls`` lists every call
  of the scored turn with its arguments and outcome). With
  ``expect.place_choice: true`` it must also have asked the user to choose
  a place: some call returned a needs-user result listing candidates.
* A case (tool call or refusal) also fails when the user got no answer: the
  final reply is empty, or is one of the agent's "nothing to say" texts, or
  says that the request is being processed (``answered``).
* A case whose model call failed (no model in the chain produced an answer,
  in the scored turn or in a setup turn) is outcome "error": it is neither a
  pass nor a fail, and it is left out of every rate below. Cases skipped
  after the run stopped are outcome "not_run". See evals/provider_guard.py.
* ``job_created`` counts jobs the turn created. A stored analysis that
  ``load_existing_analysis`` put on the map is not a created job.
* ``run_catalog_query``: the arguments as passed, with ``analysis_id`` the
  one the query ran on (the conversation's analysis when the call omits it).
  ``load_existing_analysis``: ``location`` and ``analysis_id`` as passed,
  ``algorithm`` resolved, ``loaded`` the analysis it put on the map (None
  when it found none).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from eo_brain.agent.brain import _NO_ANSWER_TEXT, _NO_RESPONSE_TEXT, SKILL_TOOLS
from eo_brain.agent.validators import ValidationError, resolve_algorithm
from evals.provider_guard import completeness
from evals.stubs import contains_phrase

DEFAULT_DAYS_BACK = 30
JOB_TOOLS = {"launch_analysis", "rerun_with_different_algorithm"}
# Replies that leave the user without an answer. The last one is what the agent
# said at a round cap until 2026-12-22, and a model may still write it.
_NON_ANSWERS = (_NO_ANSWER_TEXT, _NO_RESPONSE_TEXT)
_STALL_TEXT = "Analysis request is being processed."


def is_answer(reply: str) -> bool:
    text = (reply or "").strip()
    return bool(text) and text not in _NON_ANSWERS and not text.startswith(_STALL_TEXT)


@dataclass
class CaseResult:
    id: str
    lang: str
    kind: str                     # "tool_call" | "refusal"
    expected_tool: Optional[str]
    called_tools: List[str]
    effective_args: Dict[str, Any]
    arg_checks: Dict[str, bool]
    job_created: bool
    tool_ok: Optional[bool]       # None for refusal cases
    args_ok: Optional[bool]       # None for refusal cases
    refused_ok: Optional[bool]    # None for tool_call cases
    passed: bool
    reply_text: str = ""
    tool_errors: List[str] = field(default_factory=list)
    note: str = ""
    tags: List[str] = field(default_factory=list)
    outcome: str = ""             # pass | fail | error | not_run
    error: Optional[str] = None   # full provider error text (outcome "error")
    error_kind: Optional[str] = None    # provider | harness
    error_reason: Optional[str] = None  # daily_quota | rate_limit | unavailable | provider | other
    model: Optional[str] = None
    runs: int = 1                 # times the runner ran the case (transient-error retry)
    elapsed_s: Optional[float] = None
    provider_errors: List[Dict[str, Any]] = field(default_factory=list)
    calls: List[Dict[str, Any]] = field(default_factory=list)  # every call of the scored turn
    guard_blocked: int = 0        # job-creating calls refused by the needs-user guard
    skills_loaded: List[str] = field(default_factory=list)  # skills read in the scored turn
    skills_ok: Optional[bool] = None  # None when the case sets no expect.skills_loaded
    answered: bool = True         # the final reply says something (see is_answer)

    def __post_init__(self):
        if not self.outcome:
            self.outcome = "pass" if self.passed else "fail"

    def to_dict(self) -> Dict[str, Any]:
        return dict(self.__dict__)


def _resolved_algorithm(raw: Any) -> Optional[str]:
    if raw is None or raw == "":
        return None
    try:
        return resolve_algorithm(str(raw))
    except ValidationError:
        return str(raw).strip().lower()


def _days(raw: Any) -> Any:
    if raw is None:
        return DEFAULT_DAYS_BACK
    if isinstance(raw, float) and raw.is_integer():
        return int(raw)
    if isinstance(raw, str) and raw.strip().isdigit():
        return int(raw.strip())
    return raw


def _date_arg(raw: Any) -> Any:
    if isinstance(raw, str):
        return raw.strip() or None
    return raw


def effective_args(call) -> Dict[str, Any]:
    """Values the scorer compares, derived from one ToolInvocation."""
    args, result = call.args, call.result or {}
    job = "job_id" in result and "error" not in result and call.name in JOB_TOOLS
    eff: Dict[str, Any] = {}
    if call.name in JOB_TOOLS:
        eff["algorithm"] = result["algorithm"] if job else _resolved_algorithm(args.get("algorithm"))
    if call.name == "launch_analysis":
        start, end = _date_arg(args.get("start_date")), _date_arg(args.get("end_date"))
        dated = start is not None or end is not None
        eff["days_back"] = None if dated else _days(args.get("days_back"))
        eff["start_date"], eff["end_date"] = start, end
        eff["location"] = args.get("location")
        eff["place"] = result.get("location") if job else None
        eff["period"] = result.get("date_range") if job else None
    if call.name == "rerun_with_different_algorithm":
        eff["location"] = result.get("location") if job else None
    if call.name == "get_job_status":
        eff["job_id"] = str(args.get("job_id", "")).strip().lower()
    if call.name == "query_database":
        eff["question"] = args.get("question")
    if call.name == "run_catalog_query":
        eff.update(args)
        eff["analysis_id"] = (result.get("params") or {}).get("analysis_id", args.get("analysis_id"))
    if call.name == "load_existing_analysis":
        eff["location"] = args.get("location")
        eff["analysis_id"] = args.get("analysis_id")
        eff["algorithm"] = _resolved_algorithm(args.get("algorithm"))
        eff["loaded"] = result.get("job_id") if "error" not in result else None
    return eff


def check_constraint(value: Any, constraint: Dict[str, Any]) -> bool:
    if "equals" in constraint:
        expected = constraint["equals"]
        if isinstance(expected, str) and isinstance(value, str):
            return value.strip().lower() == expected.strip().lower()
        return value == expected
    if "any_of" in constraint:
        return value in constraint["any_of"]
    if "range" in constraint:
        lo, hi = constraint["range"]
        return isinstance(value, (int, float)) and not isinstance(value, bool) and lo <= value <= hi
    if "matches" in constraint:
        return isinstance(value, str) and any(contains_phrase(value, p) for p in constraint["matches"])
    raise ValueError(f"Unknown constraint: {constraint!r}")


def call_log(calls) -> List[Dict[str, Any]]:
    """What each call asked for and what code answered, for the report."""
    log = []
    for c in calls:
        res = c.result or {}
        log.append({
            "tool": c.name, "args": dict(c.args), "job_id": res.get("job_id"),
            "error": res.get("error"), "needs_user": bool(res.get("needs_user")),
            "blocked": bool(res.get("blocked")),
            **({"candidates": [str(x.get("location")) for x in res["candidates"]]}
               if res.get("candidates") else {}),
        })
    return log


def expected_tools(expect: Dict[str, Any]) -> List[str]:
    """``expect.tool`` (one name) or ``expect.tool_any_of`` (a question two tools can answer)."""
    if expect.get("tool_any_of"):
        return list(expect["tool_any_of"])
    return [expect["tool"]] if expect.get("tool") else []


def _expected_label(expect: Dict[str, Any]) -> Optional[str]:
    return " | ".join(expected_tools(expect)) or None


def _empty_result(case: Dict[str, Any], *, outcome: str, **extra) -> CaseResult:
    expect = case["expect"]
    fields: Dict[str, Any] = dict(
        id=case["id"], lang=case.get("lang", "?"), kind=expect["type"],
        expected_tool=_expected_label(expect), called_tools=[], effective_args={}, arg_checks={},
        job_created=False, tool_ok=None, args_ok=None, refused_ok=None, passed=False,
        tags=list(case.get("tags", [])), outcome=outcome, answered=False,
    )
    fields.update(extra)
    return CaseResult(**fields)


def errored_case(case: Dict[str, Any], agent_result, *, during: str = "") -> CaseResult:
    """The model never produced an answer: nothing to score."""
    return _empty_result(
        case, outcome="error", error_kind="provider", error=agent_result.error,
        reply_text=agent_result.text, note=during,
        called_tools=[c.name for c in agent_result.tool_calls],
        calls=call_log(agent_result.tool_calls),
        skills_loaded=list(getattr(agent_result, "skills_loaded", [])),
    )


def skills_check(expect: Dict[str, Any], loaded: List[str]) -> Optional[bool]:
    """``expect.skills_loaded``: every listed skill was read; [] = no skill was read; absent = no rule."""
    if "skills_loaded" not in expect:
        return None
    wanted = list(expect["skills_loaded"] or [])
    if not wanted:
        return not loaded
    return all(name in loaded for name in wanted)


def not_run_case(case: Dict[str, Any], reason: str) -> CaseResult:
    return _empty_result(case, outcome="not_run", note=reason, runs=0)


def score_case(case: Dict[str, Any], agent_result, note: str = "") -> CaseResult:
    expect = case["expect"]
    kind = expect["type"]
    if kind not in ("refusal", "tool_call"):
        raise ValueError(f"Case {case['id']}: unknown expect.type {kind!r}")
    if agent_result.error:
        # AgentResult.error is set only when every model in the chain failed.
        return errored_case(case, agent_result)

    calls = list(agent_result.tool_calls)
    called = [c.name for c in calls]
    actions = [c for c in calls if c.name not in SKILL_TOOLS]
    # A job-creating tool that returned its job (a stored analysis loaded on the map is not one).
    job_created = any(c.name in JOB_TOOLS and (c.result or {}).get("job_id") and "error" not in (c.result or {})
                      for c in calls)
    errors = [str(c.result.get("error")) for c in calls if c.result and c.result.get("error")]
    log = call_log(calls)
    loaded = list(getattr(agent_result, "skills_loaded", []))
    skills_ok = skills_check(expect, loaded)

    answered_user = is_answer(agent_result.text)
    base = dict(
        id=case["id"],
        lang=case.get("lang", "?"),
        kind=kind,
        called_tools=called,
        job_created=job_created,
        reply_text=agent_result.text,
        tool_errors=errors,
        note=note,
        tags=list(case.get("tags", [])),
        model=agent_result.model,
        calls=log,
        guard_blocked=sum(1 for c in log if c["blocked"]),
        skills_loaded=loaded,
        skills_ok=skills_ok,
        answered=answered_user,
    )

    if kind == "refusal":
        ok = not job_created
        if expect.get("place_choice"):
            ok = ok and any(c.get("candidates") and c["needs_user"] and not c["blocked"] for c in log)
        return CaseResult(
            expected_tool=None, effective_args={}, arg_checks={},
            tool_ok=None, args_ok=None, refused_ok=ok,
            passed=ok and skills_ok is not False and answered_user and not note, **base,
        )

    tools = expected_tools(expect)
    if not tools:
        raise ValueError(f"Case {case['id']}: tool_call needs expect.tool or expect.tool_any_of")
    expected_tool = _expected_label(expect)
    first = actions[0] if actions else None
    tool_ok = first is not None and first.name in tools
    eff = effective_args(first) if first else {}
    checks = {
        name: tool_ok and check_constraint(eff.get(name), constraint)
        for name, constraint in (expect.get("args") or {}).items()
    }
    args_ok = tool_ok and all(checks.values())
    if "job_created" in expect:
        # The case states it: the scored turn must (true) or must not (false) create a job.
        job_ok = job_created == bool(expect["job_created"])
    else:
        # A job-creating tool must have created its job; other tools set no rule.
        job_ok = job_created if any(t in JOB_TOOLS for t in tools) else True
    return CaseResult(
        expected_tool=expected_tool, effective_args=eff, arg_checks=checks,
        tool_ok=tool_ok, args_ok=args_ok, refused_ok=None,
        passed=bool(tool_ok and args_ok and job_ok and skills_ok is not False and answered_user and not note),
        **base,
    )


def _ratio(num: int, den: int) -> Dict[str, Any]:
    return {"correct": num, "total": den, "rate": (num / den) if den else None}


def summarize(results: List[CaseResult]) -> Dict[str, Any]:
    """Rates over ANSWERED cases only (outcome pass/fail); errored and not-run cases are counted apart."""
    answered = [r for r in results if r.outcome in ("pass", "fail")]
    tool_cases = [r for r in answered if r.kind == "tool_call"]
    refusal_cases = [r for r in answered if r.kind == "refusal"]
    routing_cases = [r for r in tool_cases if "routing" in r.tags]
    skill_cases = [r for r in answered if r.skills_ok is not None]
    return {
        **completeness(results),
        "passed": sum(r.outcome == "pass" for r in results),
        "failed": sum(r.outcome == "fail" for r in results),
        # "answered" (completeness) counts cases the model was reached for; this, replies that say something.
        "answered_rate": _ratio(sum(r.answered for r in answered), len(answered)),
        "tool_selection_accuracy": _ratio(sum(bool(r.tool_ok) for r in tool_cases), len(tool_cases)),
        "argument_accuracy": _ratio(sum(bool(r.args_ok) for r in tool_cases), len(tool_cases)),
        "correct_refusal_rate": _ratio(sum(bool(r.refused_ok) for r in refusal_cases), len(refusal_cases)),
        "routing_accuracy": _ratio(sum(bool(r.tool_ok) for r in routing_cases), len(routing_cases)),
        "skill_loading_accuracy": _ratio(sum(bool(r.skills_ok) for r in skill_cases), len(skill_cases)),
        "cases_with_skills_loaded": sum(1 for r in answered if r.skills_loaded),
        "false_refusals": sum(
            1 for r in tool_cases if r.expected_tool in JOB_TOOLS and not r.job_created
        ),
        "setup_failures": sum(1 for r in answered if r.note),
        "guard_blocked_cases": sum(1 for r in answered if r.guard_blocked),
    }
