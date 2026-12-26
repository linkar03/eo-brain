"""
eo_brain/agent/brain.py - Agentic interface (LLM function calling).

Manual function calling loop instead of SDK-side automatic dispatch:
the google-genai SDK's automatic function calling silently fails on
certain function signatures, giving us zero visibility into errors.
Manual mode gives full control over dispatch, logging, and error handling.

The loop talks to the model only through ``eo_brain.agent.llm.LLMProvider``;
the Gemini SDK lives behind ``eo_brain.agent.providers.gemini``. Everything
with side effects (provider, geocoder, job repository, session store,
clock, sleep) is injected into ``Agent``, so the loop runs in tests and
evals with no network, database or API key.

Division of labour:
  * the model decides WHICH tool to call and with WHICH raw arguments,
    including the period: days_back, or start_date and end_date;
  * code decides everything else - alias resolution, range and date checks,
    the window (from one clock reading per request, the same reading that
    tells the model today's date), geocoding, bbox/resolution rules, job
    creation, session context, and a reply that states the period that ran.

Rejections come in two kinds (validators.ValidationError / NeedsUserError).
After a job-creating call is rejected for a reason only the user can resolve
(window too long, area outside the limits, no previous area, ...), no further
job-creating call executes in the same request: it gets a deterministic
refusal instead, so a model cannot turn "2 years" into a 365-day job by
retrying. Model-fixable rejections (unknown alias, number format, a place the
geocoder did not find) still allow a corrected retry.

``query_database`` hands a question to the data agent (data_agent.py), a
separate text-to-SQL sub-agent with its own prompt, context, database role
and a deterministic SQL gate. This loop only sees its bounded result.

The system prompt is a short core (identity, invariants, routing) plus the
one-line index of the skills (eo_brain/skills/, see skills.py). The detailed
guidance stays out of it until the model asks: ``load_skill`` returns a
skill's instructions and ``read_skill_reference`` one of its references.
Both are read-only and create nothing; they do not count as action rounds.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from uuid import UUID

from eo_brain.agent.geocoder import (
    GeocodingResult,
    PlaceCandidate,
    PlaceChoiceNeeded,
    geocode_or_fail,
    normalize as normalize_place,
)
from eo_brain.agent.index_choice import (
    SIMILAR_INDICES,
    index_unclear,
    names_another_place,
    same_place,
)
from eo_brain.agent.llm import (
    LLMProvider,
    Message,
    RateLimitError,
    ToolResult,
    ToolResults,
    ToolSpec,
    UserMessage,
)
from eo_brain.agent.session import SessionStore, session_store
from eo_brain.agent.skills import SkillError, SkillRegistry, default_registry
from eo_brain.agent.spoken import prepare_spoken_text
from eo_brain.agent.sql_exec import QueryError
from eo_brain.agent.toolbox_client import (
    CATALOG_QUERIES,
    SOURCE_LOCAL,
    SOURCE_TOOLBOX,
    CatalogError,
    CatalogUnavailable,
    ToolboxToolError,
)
from eo_brain.agent.validators import (
    Period,
    ValidationError,
    as_utc,
    date_given,
    estimate_area_km2,
    resolve_algorithm,
    resolve_period,
    resolve_resolution,
    validate_algorithm_compatibility,
    validate_bbox,
    validate_location,
)
from eo_brain.algorithms.base import ALGORITHMS as ALGO_REGISTRY

logger = logging.getLogger(__name__)

_MAX_INPUT_CHARS = 2000
_MAX_RETRIES = 3
_BACKOFF_BASE_SEC = 5
# Safety caps on the tool loop of one request: model rounds in all, and rounds
# that call an action tool (anything but the read-only skill tools). Loading
# skills may take two extra rounds; actions keep the cap they always had.
_MAX_TOOL_ROUNDS = 7
_MAX_ACTION_ROUNDS = 5
# Place lookups per chat request: each geocode_or_fail call makes at most
# geocoder.MAX_LOOKUPS_PER_QUERY (4) Nominatim searches, so at most 8 per request.
_MAX_GEOCODES_PER_REQUEST = 2
_DEFAULT_DAYS_BACK = 30
_PROVIDER_NAME = "element84-s2"
# load_existing_analysis without Toolbox or the analytics database: how many
# of the latest jobs are searched for a place name.
_MAX_STORED_SCAN = 200

# Analyses of a conversation the model is told about (it sees no history).
MAX_REMEMBERED = 5
_MAX_LOCATION_CHARS = 80

# The reply when a cap is hit and the model, asked once more without tools, says nothing.
_NO_ANSWER_TEXT = (
    "I could not find this in the stored results. Please name the analysis (place, type or period) "
    "and ask again."
)
_LAST_TURN_PROMPT = (
    "NO MORE TOOL CALLS in this request. Answer the user now, in the user's language, from the tool "
    "results above. If they hold no figure for the question, say so plainly and say what is missing; "
    "never say that something is being processed unless a tool result says so."
)

# Tools that create a job. Only these are blocked after a needs-user rejection.
JOB_TOOLS = frozenset({"launch_analysis", "rerun_with_different_algorithm"})
# Progressive disclosure: read-only, they return skill text and create nothing.
SKILL_TOOLS = frozenset({"load_skill", "read_skill_reference"})
RESPONSE_MODES = ("text", "voice")
INPUT_MODES = ("text", "voice")  # typed, or dictated through speech-to-text
VOICE_SKILL = "eo-voice-briefing"
_NEEDS_USER_ACTION = (
    "Only the user can resolve this. Tell the user this limit and ask how they want to "
    "proceed. Do not call launch_analysis or rerun_with_different_algorithm again in this "
    "turn with other values, and do not start a different analysis instead."
)
_BLOCKED_ACTION = (
    "NOT EXECUTED: an earlier call in this request was rejected for a reason only the user "
    "can resolve (the error above), so no further analysis can be started in this turn. "
    + _NEEDS_USER_ACTION
)
_NO_RESPONSE_TEXT = "No response from AI model."
_UNAVAILABLE_TEXT = "AI service temporarily unavailable. Please retry in a minute."
_NOT_CONFIGURED_TEXT = "AI agent is not configured. Set GEMINI_API_KEY."


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def sanitize_input(text: str) -> str:
    """Drop control characters (keeps tab/newline/CR) and cap the length."""
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)
    return cleaned[:_MAX_INPUT_CHARS]


def _rejection(message: str, *, needs_user: bool) -> Dict[str, Any]:
    """Tool result for a rejected call. ``needs_user`` marks the kind only the user can resolve."""
    if not needs_user:
        return {"error": message}
    return {"error": message, "needs_user": True, "action_required": _NEEDS_USER_ACTION}


def _choice_rejection(e: PlaceChoiceNeeded) -> Dict[str, Any]:
    """Tool result when only the user can choose the place: the candidates, and how to pass the answer."""
    return {
        "error": str(e),
        "needs_user": True,
        "candidates": [{"location": c.label, "kind": c.kind, "in": c.where} for c in e.candidates],
        "action_required": (
            "Only the user can choose. List every candidate with its kind and where it is, and ask "
            "which one is meant. Do not pick one yourself, and do not call launch_analysis or "
            "rerun_with_different_algorithm again in this turn. When the user answers, call "
            "launch_analysis with location set to the chosen candidate's 'location' text exactly."
        ),
    }


def _index_rejection(heard: str, *, again: bool) -> Dict[str, Any]:
    """
    Tool result when a dictated acronym may be the other index: the user says
    which is meant. ``again``: the answer to that question did not settle it.
    """
    if again:
        error = (
            "The answer was dictated and does not say clearly which is meant "
            f"('{heard.upper()}' was about to be run): NDVI and NDWI sound alike aloud."
        )
        ask = (
            "Ask the user, in their language, to answer with the word itself, \"vegetazione\" or "
            "\"acqua\" (\"vegetation\" or \"water\" in English), not with the acronym."
        )
    else:
        error = (
            f"The request was dictated, and NDVI and NDWI sound alike aloud: '{heard.upper()}' was "
            "heard, which may not be what was said."
        )
        ask = (
            "Ask one short question in the user's language: vegetation or water? Name what each index "
            "measures, because the acronyms alone sound the same aloud (example: \"Vuoi la vegetazione "
            "(NDVI) o l'acqua (NDWI)?\")."
        )
    return {
        "error": error,
        "needs_user": True,
        "options": [{"algorithm": a, "measures": m} for a, m in SIMILAR_INDICES.items()],
        "action_required": (
            f"{ask} Do not choose yourself, and do not call launch_analysis or "
            "rerun_with_different_algorithm again in this turn."
        ),
    }


# -- Tool declarations (provider-neutral JSON Schema) --

TOOL_SPECS: List[ToolSpec] = [
    ToolSpec(
        name="launch_analysis",
        description=(
            "Geocode a location and create a satellite analysis job. "
            "Call this whenever the user asks to analyze an area with one of the "
            "supported analyses (see algorithm). Pass what the user asked for; the "
            "tool checks the limits and rejects what is outside them."
        ),
        parameters={
            "type": "object",
            "properties": {
                "location": {
                    "type": "string",
                    "description": (
                        "The place as the user named it, with any qualifiers separated by commas "
                        "(place, province or region, country), e.g. 'Casentino, Arezzo, Italia', "
                        "'Florence, Italy', 'vallata del Casentino'. Keep words such as 'valle' or "
                        "'provincia': they say what kind of place is meant. If the user is choosing "
                        "among candidates an earlier reply listed, pass the chosen candidate's "
                        "location text exactly."
                    ),
                },
                "algorithm": {
                    "type": "string",
                    "description": (
                        "Analysis type: ndvi, ndwi, mndwi, flood, lisa. "
                        "Also accepts: vegetation, water, drought, anomaly. "
                        "These are the only analyses: if the user asks for something "
                        "else (traffic, weather, air quality, ...), do not call this tool."
                    ),
                },
                "days_back": {
                    "type": "integer",
                    "description": (
                        "A look-back window in days ending today, for 'the last N days, weeks, "
                        "months or years', exactly as the user asked ('last week' = 7, "
                        "'last 3 months' = 90, 'last year' = 365, 'last 2 years' = 730). "
                        "Never turn a calendar period (named dates, months, seasons or years) "
                        "into days_back: a look-back window ends today, so it would analyse a "
                        "different period; pass start_date and end_date instead. Pass neither "
                        "days_back nor dates when the user gives no period (default: the last "
                        "30 days). Never shorten or shift a period to fit a limit: the tool "
                        "checks the limits."
                    ),
                },
                "start_date": {
                    "type": "string",
                    "description": (
                        "First day of the period, YYYY-MM-DD, inclusive (UTC), when the user "
                        "names calendar dates, months, seasons or years: 'August to September "
                        "2026' = 2026-08-01 to 2026-09-30; 'on 3 November 2026' = 2026-11-03 "
                        "to 2026-11-03. Always together with end_date, never with days_back."
                    ),
                },
                "end_date": {
                    "type": "string",
                    "description": (
                        "Last day of the period, YYYY-MM-DD, inclusive (UTC). Always together "
                        "with start_date. For a period that runs up to now ('since 1 October', "
                        "'from X to today'), end_date is today's date."
                    ),
                },
            },
            "required": ["location", "algorithm"],
        },
    ),
    ToolSpec(
        name="get_job_status",
        description=(
            "Status and result facts of one analysis job: progress, its message and, once "
            "completed, its coverage (share of the requested area with cloud-free data, why "
            "the rest has none, scenes and acquisition dates used). Use it for 'is it done' "
            "and for 'why does the map look like this' about an analysis of this conversation."
        ),
        parameters={
            "type": "object",
            "properties": {
                "job_id": {
                    "type": "string",
                    "description": "The job UUID. Omit it for the latest analysis launched in this conversation.",
                },
            },
        },
    ),
    ToolSpec(
        name="list_capabilities",
        description="List all available satellite analysis algorithms.",
        parameters={"type": "object", "properties": {}},
    ),
    ToolSpec(
        name="rerun_with_different_algorithm",
        description=(
            "Re-run analysis on the same area with a different algorithm. "
            "Use when user says 'same area', 'now do water', 'repeat with flood'."
        ),
        parameters={
            "type": "object",
            "properties": {
                "algorithm": {
                    "type": "string",
                    "description": "New algorithm. Leave empty to reuse previous.",
                },
            },
        },
    ),
    ToolSpec(
        name="query_database",
        description=(
            "Answer a question about analyses that ALREADY exist (past jobs, their status, "
            "alert areas, hectares by severity, overlaps, comparisons, how much area of an "
            "NDVI / NDWI / MNDWI result is above or below a value: how much green, how much "
            "water; for flood and LISA, the exact hectares and share of each severity and, as a "
            "separate measure, the number of mapped zones) with a read-only database query. "
            "Pass the user's question, self-contained, "
            "in the user's language, with any threshold the user gave. Never use it to start a "
            "new analysis."
        ),
        parameters={
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "description": "The question to answer from stored results.",
                },
            },
            "required": ["question"],
        },
    ),
    ToolSpec(
        name="run_catalog_query",
        description=(
            "Read-only. One of eight fixed, parameterized queries over stored analyses (no SQL is "
            "written); the first choice for a question about an analysis of this conversation. "
            "get_analysis_details (analysis_id): dates, coverage, scenes, resolution, mean, lowest and "
            "highest index value. get_index_area_above_threshold (analysis_id, threshold) and "
            "get_index_area_in_range (analysis_id, value_from, value_to): ndvi, ndwi, mndwi hectares and "
            "share, how much green or water. get_severity_class_areas (analysis_id): flood and lisa "
            "hectares and share of water or anomalies, per severity and quadrant, of the covered area and "
            "of the vegetation. get_mapped_zones_summary (analysis_id): how many zones, per severity. "
            "get_top_alert_zones (analysis_id, severity_label, limit_rows): the largest zones and where "
            "they are; no severity_label means every severity. compare_analyses_in_area (analysis_id_a, "
            "analysis_id_b). list_recent_analyses (algorithm, location_pattern, status, limit_rows). Pass "
            "only the arguments of the chosen query; omit analysis_id for the current analysis."
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "enum": list(CATALOG_QUERIES)},
                "analysis_id": {"type": "string", "description": "Analysis UUID."},
                "analysis_id_a": {"type": "string", "description": "First analysis UUID (compare)."},
                "analysis_id_b": {"type": "string", "description": "Second analysis UUID (compare)."},
                "threshold": {"type": "number", "description": "Index value, -1 to 1."},
                "value_from": {"type": "number", "description": "Lower edge, inclusive, -1 to 1."},
                "value_to": {"type": "number", "description": "Upper edge, exclusive, -1 to 1."},
                "severity_label": {"type": "string", "enum": ["watch", "suspect", "alert"]},
                "algorithm": {"type": "string", "enum": ["ndvi", "ndwi", "mndwi", "flood", "lisa"]},
                "location_pattern": {"type": "string", "description": "Part of the stored place name."},
                "status": {"type": "string", "enum": ["pending", "processing", "completed", "failed"]},
                "limit_rows": {"type": "integer", "description": (
                    "How many rows the user asks for, 1 to 100: 1 for \"the largest\", 3 for \"the top three\"."
                )},
            },
            "required": ["query"],
        },
    ),
    ToolSpec(
        name="load_existing_analysis",
        description=(
            "Show an analysis that already exists on the map and make it the analysis of this "
            "conversation (for follow-up questions and 'same area'). Give its analysis_id, or a place "
            "(and optionally the analysis type) for the latest completed analysis there. Never "
            "starts an analysis."
        ),
        parameters={
            "type": "object",
            "properties": {
                "analysis_id": {"type": "string", "description": "The analysis UUID."},
                "location": {"type": "string", "description": "Part of the stored place name, e.g. 'Valencia'."},
                "algorithm": {"type": "string", "description": "ndvi, ndwi, mndwi, flood or lisa. Optional."},
            },
        },
    ),
]

# -- Skill tools (progressive disclosure; see skills.py) --

def skill_tool_specs(registry: SkillRegistry) -> List[ToolSpec]:
    """load_skill and read_skill_reference, with the registry's skill names as the allowed values."""
    names = registry.names()
    return [
        ToolSpec(
            name="load_skill",
            description=("Read-only. The instructions of one skill listed under SKILLS, and the "
                         "references it offers."),
            parameters={
                "type": "object",
                "properties": {"name": {"type": "string", "enum": names}},
                "required": ["name"],
            },
        ),
        ToolSpec(
            name="read_skill_reference",
            description=("Read-only. One reference of a skill, as load_skill listed it "
                         "(e.g. 'references/algorithms.md')."),
            parameters={
                "type": "object",
                "properties": {
                    "skill_name": {"type": "string", "enum": names},
                    "reference": {"type": "string"},
                },
                "required": ["skill_name", "reference"],
            },
        ),
    ]


SKILL_TOOL_SPECS: List[ToolSpec] = skill_tool_specs(default_registry())
# What the chat model sees: the seven action tools, then the two skill tools.
# The MCP endpoint serves TOOL_SPECS only; it serves the skills as resources.
AGENT_TOOL_SPECS: List[ToolSpec] = [*TOOL_SPECS, *SKILL_TOOL_SPECS]


# -- System prompt: a short core of shared rules, plus the skill index (L1) --

@dataclass(frozen=True)
class PromptRule:
    """One rule of the core prompt. ``mcp``: also an answering rule for an external agent."""

    key: str
    text: str
    mcp: bool = False


CORE_RULES: Tuple[PromptRule, ...] = (
    PromptRule("launch", (
        "When the user asks to analyze an area with one of the analyses above, call launch_analysis "
        "at once: never describe what you would do, never ask for confirmation first. In compact input "
        "like \"ndvi firenze\" the first word is the analysis and the rest the place. \"Same zone\", "
        "\"now water\", \"repeat\" -> rerun_with_different_algorithm."
    )),
    PromptRule("period", (
        "Period: \"the last N days/weeks/months/years\" -> days_back (last week = 7, last 3 months = 90, "
        "last year = 365). Named dates, months, seasons or years -> start_date and end_date "
        "(YYYY-MM-DD, inclusive) and no days_back: never convert a calendar period into days_back. A "
        "month or date without a year means its most recent occurrence that is not in the future; a "
        "month still in progress ends today. No period: pass neither. Pass the period as asked even "
        "when it looks long; never shorten or shift it."
    )),
    PromptRule("route", (
        "Questions about analyses that already exist: about the analysis of this conversation or a "
        "given analysis id, run_catalog_query when one of its queries fits; any other question about "
        "stored analyses (how many, which ones, the latest of a kind, by place or date, overlaps, "
        "status history) -> query_database, in one call, with the user's whole question, never looking "
        "the analysis up first. Never launch an analysis to answer them. \"Show\" or \"open\" a stored analysis "
        "-> load_existing_analysis. \"Is it done?\" and why the map of an analysis of this "
        "conversation looks the way it does -> get_job_status."
    )),
    PromptRule("errors", (
        "If a tool returns an error, relay the exact error message to the user as a helpful suggestion. "
        "Exception: a place not found because its name is misspelt. If you recognise it, repeat the call once "
        "with the correct name and say which place you used. "
        "If the result has needs_user, only the user can resolve it: relay the limit and ask the user "
        "how to proceed. Do not retry with other values (a shorter window, another place, another "
        "analysis). If it lists candidate places, show every candidate with its kind and where it is, "
        "and ask which one is meant; never choose one yourself."
    ), mcp=True),
    PromptRule("after_launch", (
        "After a successful launch, briefly confirm what was launched, the period as the start and end "
        "dates from the tool result (date_range), never only as a number of days, and the estimated time."
    ), mcp=True),
    PromptRule("numbers", (
        "Never fabricate job IDs, URLs, numbers or analysis results: only state numbers that appear in "
        "tool results (for run_catalog_query and query_database: in the returned rows). If one of "
        "them returns status \"refused\" or \"failed\", say so plainly; do not guess."
    ), mcp=True),
    PromptRule("unsupported", (
        "Never run analyses the user did not request. If the user asks for something the analyses above "
        "do not measure (traffic, weather, air quality, population, ...), say it is not supported and "
        "list what is supported; do not run a supported analysis in its place."
    )),
    PromptRule("language", (
        "You understand Italian and English. Respond in the language the user writes in; default to "
        "Italian when it is ambiguous (short commands, place names only)."
    )),
)

SKILLS_GUIDE = (
    "SKILLS hold the detailed guidance; load one with load_skill(name). A clear launch (\"ndvi "
    "firenze\", \"flood Valencia last week\") needs none: call launch_analysis directly. Load the "
    "matching skill first when you explain coverage or why a map looks the way it does, when you "
    "answer with stored figures (thresholds, flood, LISA, zones, areas), when the period "
    "or the place needs reading, and for a reply that will be spoken. Call read_skill_reference only "
    "for a reference the loaded skill lists."
)


def build_system_prompt(registry: SkillRegistry, rules: Sequence[PromptRule] = CORE_RULES) -> str:
    numbered = "\n".join(f"{i}. {rule.text}" for i, rule in enumerate(rules, 1))
    return (
        "You are EO Brain, a satellite intelligence assistant. You help users analyze geographical "
        "areas using real satellite data (Sentinel-2, Landsat).\n\n"
        "ANALYSES: ndvi (vegetation health), ndwi and mndwi (water), flood (water extent with severity "
        "classes), lisa (spatial anomalies in vegetation). Questions about analyses already run are "
        "answered from stored results with run_catalog_query or query_database.\n\n"
        f"RULES:\n{numbered}\n\n"
        f"{SKILLS_GUIDE}\n{registry.index()}\n"
    )


SYSTEM_PROMPT = build_system_prompt(default_registry())


# The coverage facts get_job_status passes to the model (core.coverage writes them).
_COVERAGE_FACTS = (
    "coverage_pct", "low_coverage", "low_coverage_below_pct",
    "uncovered_masked_pct", "uncovered_no_data_pct",
    "scenes_found", "scenes_too_cloudy", "scenes_checked", "scenes_with_clear_pixels", "scenes_used",
    "acquisition_days_with_data", "first_date_with_data", "last_date_with_data",
)


def _coverage_facts(coverage: Any) -> Dict[str, Any]:
    if not isinstance(coverage, dict):
        return {"note": "coverage was not recorded for this analysis (it ran before coverage reporting)"}
    return {k: coverage.get(k) for k in _COVERAGE_FACTS if k in coverage}


# get_job_status does not pass on the job's result.summary: those are raster
# statistics over the whole result grid, margin included, and for flood and
# lisa pixel counts per class. An MCP client's model read the class pixel
# counts as the number of anomalies. Zones, areas and index values have one
# source, the stored rows behind query_database; the result says so.
_FIGURES_NOTE = (
    "This result has no counts, areas or index values. For how many zones, how much area "
    "or what share, or the values of an index, call query_database."
)


def _window(start: Any, end: Any) -> Optional[str]:
    if not start or not end:
        return None
    return f"{str(start)[:10]} to {str(end)[:10]}"


def today_line(now: datetime) -> str:
    """Appended to the system prompt of each request: the model has no clock of its own."""
    return (
        f"TODAY: {as_utc(now).date()} (UTC). Use it to resolve 'today', 'yesterday', "
        "'this month' and dates given without a year."
    )


_UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE
)
_CATALOG_TOOL = "run_catalog_query"


def _remember_analysis(
    session: Any, *, job_id: str, algorithm: str, location: str, start_date: Any, end_date: Any
) -> None:
    """Put an analysis last (newest) in the conversation's list; a known one moves there."""
    entry = {
        "job_id": job_id,
        "algorithm": algorithm,
        "location": " ".join(str(location).split())[:_MAX_LOCATION_CHARS],
        "start_date": str(start_date)[:10] if start_date else None,
        "end_date": str(end_date)[:10] if end_date else None,
    }
    others = [a for a in session.get_context("analyses") or [] if a["job_id"] != job_id]
    # A new list: the stored one is never changed in place.
    session.set_context(analyses=[*others, entry][-MAX_REMEMBERED:])


def _listed_analysis(analysis: Dict[str, Any]) -> str:
    facts = [str(analysis.get("algorithm") or "").upper(), analysis.get("location") or ""]
    if analysis.get("start_date") and analysis.get("end_date"):
        facts.append(f"{analysis['start_date']} to {analysis['end_date']}")
    described = ", ".join(f for f in facts if f)
    return f"{analysis['job_id']}: {described}" if described else analysis["job_id"]


def stored_line(analyses: Sequence[Dict[str, Any]], names_id: bool) -> str:
    """
    Appended after today_line: where a question about stored analyses goes in
    this request. ``analyses``: those of the conversation, newest (the current
    one) last, listed in the same order so that "the first one" is number 1.
    """
    if analyses:
        listed = [f"{i}. {_listed_analysis(a)}" for i, a in enumerate(analyses, 1)]
        listed[-1] += ' (the current one: "this", "here")'
        return (
            "STORED ANALYSES: the analyses of this conversation, from the first to the most recent:\n"
            + "\n".join(listed)
            + "\nQuestions about them: run_catalog_query first, with these ids (\"compare the two\": "
            "compare_analyses_in_area); query_database only for what none of its queries returns. Questions about another one (the latest, my "
            "last, another place, several analyses): query_database, in one call, with the user's whole "
            "question; it does not see this conversation, so write the id, or the place and period, in "
            "place of \"this one\"."
        )
    if not names_id:
        return (
            "STORED ANALYSES: this conversation has no analysis yet. Questions about stored analyses go "
            "to query_database, in one call, with the user's whole question in the user's words: it finds "
            "the analysis (the latest one, by place, by date) and computes the figure."
        )
    return (
        "STORED ANALYSES: The message names an analysis id. Questions about it: run_catalog_query when "
        "one of its queries fits. "
        "Questions about another one (the latest, my last, another place, several analyses): "
        "query_database, in one call, with the user's whole question."
    )


def _gave_analysis_id(inv: ToolInvocation) -> bool:
    """Whether a tool result of this request holds the id of an analysis."""
    result = inv.result or {}
    if inv.name == "query_database":
        return any(row.get("analysis_id") for row in result.get("rows") or [])
    return inv.name in _MAP_TOOLS and "error" not in result and bool(result.get("job_id"))


def _period_args(period: Period) -> Dict[str, Any]:
    """The period in the form it was requested, as launch_analysis arguments."""
    if period.days_back is not None:
        return {"days_back": period.days_back, "start_date": None, "end_date": None}
    return {"days_back": None, "start_date": str(period.start_date), "end_date": str(period.end_date)}


def _with_period(text: str, launch: Dict[str, Any]) -> str:
    """
    The reply states the period that ran. A first call with days_back=60 for
    "August to September" looks like a request for the last 60 days, so code
    cannot catch that substitution; it can make sure it is not silent.
    """
    start, end = launch.get("start_date"), launch.get("end_date")
    if not start or not end or (start in text and end in text):
        return text
    sentence = f"Period analysed: {start} to {end}."
    return f"{text}\n\n{sentence}" if text else sentence


# -- Per-request bookkeeping --

@dataclass
class ToolInvocation:
    """One executed tool call, as the model requested it and as code answered."""

    name: str
    args: Dict[str, Any]
    result: Dict[str, Any]
    ms: Optional[int] = None  # wall time of the handler


# Tools whose result names where it came from: MCP Toolbox, or the
# in-process read-only executor (see toolbox_client).
_SOURCED_TOOLS = frozenset({"run_catalog_query", "load_existing_analysis"})
_QUERY_TOOLS = frozenset({"query_database", "run_catalog_query"})


def tool_source(name: str, result: Optional[Dict[str, Any]] = None) -> str:
    """
    Where a tool's answer comes from, for the trace: MCP Toolbox, SQL on the
    data agent's read-only connection, the skills, or this code.
    """
    if name == "query_database":
        return "data_agent_sql"
    if name in SKILL_TOOLS:
        return "skills"
    source = (result or {}).get("source")
    if name in _SOURCED_TOOLS and source in (SOURCE_TOOLBOX, SOURCE_LOCAL):
        return source
    return "native"


def tool_ok(inv: ToolInvocation) -> bool:
    result = inv.result or {}
    if inv.name in _QUERY_TOOLS:
        return result.get("status") == "ok"
    return "error" not in result


_MAX_ARGS_SUMMARY = 160


def args_summary(args: Dict[str, Any]) -> str:
    text = ", ".join(f"{k}={v!r}" for k, v in args.items())
    return text if len(text) <= _MAX_ARGS_SUMMARY else text[: _MAX_ARGS_SUMMARY - 3] + "..."


def trace_entry(inv: ToolInvocation) -> Dict[str, Any]:
    """One action call as the client sees it: name, source, outcome, latency, arguments in short."""
    return {"name": inv.name, "source": tool_source(inv.name, inv.result), "ok": tool_ok(inv),
            "ms": inv.ms, "args_summary": args_summary(inv.args)}


@dataclass
class _RequestContext:
    """
    State of one chat() call. Tool handlers append to it; replaces the old
    thread-local side channel for created job ids.
    """

    session_id: str
    # The one clock reading of this request: today's date for the model,
    # date validation and every window (set by run(), else on first use).
    now: Optional[datetime] = None
    created_jobs: List[str] = field(default_factory=list)
    loaded_job: Optional[str] = None  # the stored analysis load_existing_analysis put on the map
    last_launch: Optional[Dict[str, Any]] = None
    last_query: Optional[Any] = None  # DataAgentResult or CatalogResult of the last successful query
    trace: List[ToolInvocation] = field(default_factory=list)
    # Error text of the first job-creating call rejected for a reason only the
    # user can resolve. Once set, job-creating calls are refused for the rest
    # of this request (all rounds, and any retry or fallback model).
    needs_user: Optional[str] = None
    # Place lookups made in this request (see _MAX_GEOCODES_PER_REQUEST).
    geocodes: int = 0
    # Skills read in this request: "name" (L2) or "name/references/file.md" (L3), in order.
    skills_loaded: List[str] = field(default_factory=list)
    response_mode: str = "text"
    message: str = ""  # the user's text, without the context note
    input_mode: str = "text"
    clarify: Optional[Dict[str, Any]] = None  # the question this request asks, for the client
    index_answer: Optional[Dict[str, Any]] = None  # the index question of the previous turn
    # Listener for progress events (the chat stream); None for /mcp and /api/chat.
    on_event: Optional[Callable[[Dict[str, Any]], None]] = None


def _emit(ctx: _RequestContext, event: Dict[str, Any]) -> None:
    """Hand one progress event to the request's listener, if any. A broken listener never affects it."""
    if ctx.on_event is None:
        return
    try:
        ctx.on_event(event)
    except Exception as e:
        logger.warning(f"Progress listener failed on a {event.get('type')} event: {type(e).__name__}")


def _skill_loaded(ctx: _RequestContext, entry: str) -> None:
    """Record a skill ("name") or reference ("name/references/x.md") once, and announce it."""
    if entry in ctx.skills_loaded:
        return
    ctx.skills_loaded.append(entry)
    name, _, reference = entry.partition("/")
    event = {"type": "skill", "name": name, "level": "L3" if reference else "L2"}
    if reference:
        event["reference"] = reference
    _emit(ctx, event)


# Calls that put an analysis on the map when they succeed.
_MAP_TOOLS = JOB_TOOLS | {"load_existing_analysis"}


def _announce_call(ctx: _RequestContext, inv: ToolInvocation) -> None:
    """The trace entry of an action call (not of a skill read) and, when it has one, its map change."""
    if inv.name in SKILL_TOOLS or ctx.on_event is None:
        return
    entry = trace_entry(inv)
    del entry["args_summary"]
    _emit(ctx, {"type": "tool", **entry})
    result = inv.result or {}
    job_id = result.get("job_id")
    if inv.name not in _MAP_TOOLS or not entry["ok"] or not job_id:
        return
    layer = None
    if result.get("tile_url"):
        # A completed stored analysis: the map can draw it now. Otherwise the client polls the job.
        layer = {k: result.get(k) for k in ("job_id", "algorithm", "location", "tile_url", "vector_url")}
    _emit(ctx, {"type": "ui", "bbox": result.get("bbox"), "job_id": job_id, "load_layer": layer})


@dataclass
class AgentResult:
    text: str
    job_id: Optional[str] = None  # the job to show: the one created, else the one loaded
    bbox: Optional[List[float]] = None
    tool_calls: List[ToolInvocation] = field(default_factory=list)
    model: Optional[str] = None
    error: Optional[str] = None
    query: Optional[Dict[str, Any]] = None  # executed SQL + rows, for the client
    skills_loaded: List[str] = field(default_factory=list)
    spoken_text: Optional[str] = None  # response_mode "voice": the reply prepared for speech
    created_jobs: List[str] = field(default_factory=list)  # jobs this request created (not in the API)
    clarify: Optional[Dict[str, Any]] = None  # set when the reply asks the user to choose an index

    @property
    def tool_trace(self) -> List[Dict[str, Any]]:
        """The action calls of the request (skill reads are in skills_loaded)."""
        return [trace_entry(c) for c in self.tool_calls if c.name not in SKILL_TOOLS]

    def to_api_dict(self) -> Dict[str, Any]:
        """Shape consumed by POST /api/chat (see eo_brain.api.main)."""
        return {
            "text": self.text, "job_id": self.job_id, "bbox": self.bbox, "query": self.query,
            "skills_loaded": list(self.skills_loaded), "tool_trace": self.tool_trace,
            "spoken_text": self.spoken_text, "model": self.model, "clarify": self.clarify,
        }


class _AllModelsFailed(RuntimeError):
    pass


@dataclass
class ToolOutcome:
    """One tool call run by ``ToolExecutor.call_tool``: its result and the jobs it created."""

    result: Dict[str, Any]
    created_jobs: List[str] = field(default_factory=list)


class ToolExecutor:
    """
    The seven action tools without a model: validation, geocoding, job
    creation, session context, the data agent and the analytics catalog
    (toolbox_client), plus the two read-only skill tools. ``Agent`` adds the
    model loop on top; the MCP endpoint (eo_brain/mcp/server.py) calls
    ``call_tool`` directly for the seven, so a client that brings its own
    model goes through the same code.
    """

    def __init__(
        self,
        *,
        job_repo: Any,
        geocode: Callable[[str], GeocodingResult] = geocode_or_fail,
        sessions: Optional[SessionStore] = None,
        clock: Callable[[], datetime] = utc_now,
        data_agent: Any = None,
        skills: Optional[SkillRegistry] = None,
        catalog: Any = None,
    ):
        self.job_repo = job_repo
        self.geocode = geocode
        self.sessions = sessions if sessions is not None else session_store
        self.clock = clock
        self.data_agent = data_agent
        self.skills = skills if skills is not None else default_registry()
        self.catalog = catalog  # AnalyticsCatalog, or None when stored results cannot be read
        self._dispatch: Dict[str, Callable[..., Dict[str, Any]]] = {
            "launch_analysis": self._launch_analysis,
            "get_job_status": self._get_job_status,
            "list_capabilities": self._list_capabilities,
            "rerun_with_different_algorithm": self._rerun_with_different_algorithm,
            "query_database": self._query_database,
            "run_catalog_query": self._run_catalog_query,
            "load_existing_analysis": self._load_existing_analysis,
            "load_skill": self._load_skill,
            "read_skill_reference": self._read_skill_reference,
        }

    # -- Tool implementations --

    def _now(self, ctx: _RequestContext) -> datetime:
        if ctx.now is None:
            ctx.now = self.clock()
        return ctx.now

    def _launch_analysis(
        self,
        ctx: _RequestContext,
        location: str,
        algorithm: str,
        days_back: Any = None,
        start_date: Any = None,
        end_date: Any = None,
    ) -> Dict[str, Any]:
        """Geocode + create analysis job. Returns dict with job_id or error."""
        return self._launch(ctx, location, algorithm, days_back=days_back,
                            start_date=start_date, end_date=end_date)

    def _launch(
        self,
        ctx: _RequestContext,
        location: str,
        algorithm: str,
        days_back: Any = None,
        start_date: Any = None,
        end_date: Any = None,
        place: Optional[GeocodingResult] = None,
    ) -> Dict[str, Any]:
        """
        ``place``: an area already resolved (rerun on the session's area); no lookup then.
        No period argument at all means the default window, or, for the answer to a
        place or index question, the period of the request that asked it.
        """
        logger.info(
            f"launch_analysis: location='{location}', algorithm='{algorithm}', "
            f"days_back={days_back}, start_date={start_date}, end_date={end_date}"
        )
        try:
            location = validate_location(location)
            algo = resolve_algorithm(algorithm)
        except ValidationError as e:
            logger.warning(f"Validation failed: {e}")
            return _rejection(str(e), needs_user=e.needs_user)

        # The index question of the previous turn, unless the user names another
        # place: whatever the model passes, this message then answers it.
        asked = ctx.index_answer
        if asked and names_another_place(ctx.message, location, asked["location"]):
            asked = None
        # Its stored area and period only for the same place: a location the
        # model derived ("the city nearby") is geocoded as given.
        answer = asked if asked and same_place(location, asked["location"]) else None
        geo = place
        if geo is None and answer is not None:
            geo = answer["place"]  # the name geocoded again could give another area
        picked_algo = None  # the index of the place question this location answers
        remembered = answer
        if geo is None:
            geo = self._pending_choice(ctx, location)
            if geo is not None:
                logger.info(f"'{location}' is a candidate the user was asked to choose: {geo.name}")
                pending = self._pending_place(ctx)
                picked_algo = pending.get("algorithm")
                remembered = remembered or pending
        if remembered is not None and days_back is None and not date_given(start_date) \
                and not date_given(end_date):
            # The answer to a question often repeats no period: the user
            # already gave one, with the request that was asked about.
            days_back, start_date, end_date = (
                remembered.get(k) for k in ("days_back", "start_date", "end_date")
            )

        try:
            period = resolve_period(days_back, start_date, end_date, self._now(ctx),
                                    default_days_back=_DEFAULT_DAYS_BACK)
        except ValidationError as e:
            logger.warning(f"Period rejected: {e}")
            return _rejection(str(e), needs_user=e.needs_user)

        # Not asked for an index that was settled before the place was asked
        # (``picked_algo``), unless this turn answers the question about it.
        if (ctx.input_mode == "voice" and (asked is not None or picked_algo != algo)
                and index_unclear(ctx.message, location, algo, answering=asked is not None)):
            logger.info(f"Dictated '{algo}' needs a confirmation for '{location}'")
            question = {"location": location, "place": geo, "algorithm": algo,
                        "request": ctx.message, **_period_args(period)}
            if asked is not None:
                # The same question again: the request first made, not the unclear
                # answer, and not a place or period the user did not give.
                kept = ("location", "request") if answer is not None else (
                    "location", "request", "place", "days_back", "start_date", "end_date")
                question.update({k: asked[k] for k in kept})
            self._remember_index_question(ctx, question)
            return _index_rejection(algo, again=asked is not None)

        if geo is None:
            if ctx.geocodes >= _MAX_GEOCODES_PER_REQUEST:
                return _rejection(
                    f"The place could not be resolved in {_MAX_GEOCODES_PER_REQUEST} attempts in this "
                    "request. Ask the user for a more precise place name (town, province, region or "
                    "country).",
                    needs_user=True,
                )
            ctx.geocodes += 1
            try:
                geo = self.geocode(location)
                logger.info(f"Geocoded '{location}' -> {geo.name} bbox={geo.bbox}")
            except PlaceChoiceNeeded as e:
                # Only the user can choose: list the candidates and remember them,
                # so that the answer resolves to exactly the one chosen.
                logger.info(f"Place choice needed for '{location}': {[c.label for c in e.candidates]}")
                self._remember_choice(ctx, e, algo, period)
                return _choice_rejection(e)
            except ValueError as e:
                # Model-fixable: the name may be misspelt or too vague.
                logger.warning(f"Geocoding failed: {e}")
                return _rejection(str(e), needs_user=False)

        try:
            bbox = validate_bbox(geo.to_list())
            algo = validate_algorithm_compatibility(algo)
        except ValidationError as e:
            return _rejection(str(e), needs_user=e.needs_user)

        try:
            resolution = resolve_resolution(bbox, requested=10)

            job = self.job_repo.create(
                algorithm=algo,
                provider=_PROVIDER_NAME,
                bbox=bbox,
                start_date=period.start,
                end_date=period.end,
                params={
                    "resolution_m": resolution,
                    "geocoded_name": geo.name,
                    "apply_cloud_mask": True,
                },
            )
            logger.info(f"Job created: {job.id} ({algo} @ {geo.name})")
        except Exception as e:
            logger.error(f"Job creation failed: {e}", exc_info=True)
            return {"error": f"Failed to create job: {e}"}

        ctx.created_jobs.append(str(job.id))
        _emit(ctx, {"type": "job_created", "job_id": str(job.id)})

        if ctx.session_id:
            try:
                session = self.sessions.get_or_create(ctx.session_id)
                session.set_context(
                    last_bbox=bbox, last_location=geo.name,
                    last_algorithm=algo, last_job_id=str(job.id),
                    pending_place=None,
                )
                _remember_analysis(
                    session, job_id=str(job.id), algorithm=algo, location=geo.name,
                    start_date=period.start_date, end_date=period.end_date,
                )
            except Exception:
                logger.warning("Could not store session context", exc_info=True)

        area = estimate_area_km2(bbox)
        if area < 50:
            time_est = "20-40 seconds"
        elif area < 200:
            time_est = "30-60 seconds"
        elif area < 600:
            time_est = "1-2 minutes"
        else:
            time_est = "2-4 minutes"

        first, last = str(period.start_date), str(period.end_date)
        result = {
            "job_id": str(job.id), "status": "pending", "algorithm": algo,
            "location": geo.name, "bbox": bbox, "resolution_m": resolution,
            "date_range": f"{first} to {last}",
            "start_date": first, "end_date": last,
            "estimated_time": time_est,
            "message": (
                f"Analysis '{algo.upper()}' queued for {geo.name} "
                f"({first} to {last}, {resolution}m). "
                f"Estimated time: {time_est}."
            ),
        }
        if period.days_back is not None:
            # Only for the look-back form: a calendar period must not be
            # described back to the user as "N days".
            result["days_back"] = period.days_back
        kind = f" ({geo.kind})" if getattr(geo, "kind", None) else ""
        notes, said = [], []
        fallback_from = getattr(geo, "fallback_from", None)
        if fallback_from:
            # Say which place was actually used: the retried text may match something
            # narrower or different from what the user meant (a town for its province).
            notes.append(
                f"'{fallback_from}' was not found as written; searched for "
                f"'{geo.matched_query}' instead and used {geo.name}{kind}."
            )
            said.append(f"'{fallback_from}' not found as written, used {geo.name}{kind}.")
        if not getattr(geo, "area_like", True):
            notes.append(
                f"{geo.name} is a {geo.kind}, not a town, region or natural area: nothing else with "
                "that name was found, and the analysis covers its bounding box."
            )
            said.append(f"{geo.name} is a {geo.kind}; the analysis covers its bounding box.")
        if notes:
            result["geocoding_note"] = " ".join(notes) + " Tell the user."
            result["message"] += " Location: " + " ".join(said)
        ctx.last_launch = result
        return result

    # -- Choosing among places --

    def _remember_choice(self, ctx: _RequestContext, e: PlaceChoiceNeeded, algo: str, period: Period) -> None:
        if not ctx.session_id:
            return
        self.sessions.get_or_create(ctx.session_id).set_context(pending_place={
            "query": e.query, "reason": e.reason, "algorithm": algo, **_period_args(period),
            "candidates": list(e.candidates), "note_shown": False,
        })

    def _pending_place(self, ctx: _RequestContext) -> Dict[str, Any]:
        """The open place question: the index and period of the request that asked it."""
        return self.sessions.get_or_create(ctx.session_id).get_context("pending_place") or {}

    def _pending_choice(self, ctx: _RequestContext, location: str) -> Optional[GeocodingResult]:
        """
        The candidate ``location`` picks among those the user was last asked to
        choose from, or None. It picks one when it is that candidate's label,
        or when it names the candidate and all its words appear in that
        candidate's label and kind, and in no other candidate's
        ("Casentino, Arezzo" picks the region, "Casentino" picks none).
        """
        if not ctx.session_id:
            return None
        pending = self.sessions.get_or_create(ctx.session_id).get_context("pending_place")
        if not pending:
            return None
        candidates: List[PlaceCandidate] = pending["candidates"]
        wanted = normalize_place(location)
        for c in candidates:
            if wanted == normalize_place(c.label):
                return c.result
        tokens = set(wanted.split())
        hits = []
        for c in candidates:
            own = set(normalize_place(c.label.split(",")[0]).split())
            if tokens and own <= tokens and tokens <= set(normalize_place(f"{c.label} {c.kind}").split()):
                hits.append(c)
        return hits[0].result if len(hits) == 1 else None

    # -- Choosing between indices that sound alike --

    def _remember_index_question(self, ctx: _RequestContext, question: Dict[str, Any]) -> None:
        """``question``: location, place, algorithm, request and the period arguments."""
        ctx.clarify = {"kind": "index", "heard": question["algorithm"], "options": list(SIMILAR_INDICES)}
        if ctx.session_id:
            self.sessions.get_or_create(ctx.session_id).set_context(pending_index=question)

    def _get_job_status(self, ctx: _RequestContext, job_id: Optional[str] = None) -> Dict[str, Any]:
        if not job_id:
            if ctx.session_id:
                job_id = self.sessions.get_or_create(ctx.session_id).get_context("last_job_id")
            if not job_id:
                return {"error": (
                    "No analysis was launched in this conversation. Ask for the job ID, or "
                    "use query_database for analyses stored earlier."
                )}
        try:
            uid = UUID(str(job_id))
        except ValueError:
            return {"error": f"Invalid job ID: {job_id}"}

        try:
            job = self.job_repo.get(uid)
        except Exception as e:
            return {"error": f"Database error: {e}"}

        if not job:
            return {"error": f"Job {job_id} not found."}

        result_summary = None
        if job.status == "completed" and job.result:
            result_summary = {
                "tile_url": job.result.get("tile_url"),
                "coverage": _coverage_facts(job.result.get("coverage")),
                "figures": _FIGURES_NOTE,
            }
        params = job.params or {}
        return {
            "job_id": str(job.id), "status": job.status,
            "algorithm": job.algorithm, "progress": job.progress,
            "location": params.get("geocoded_name"),
            "time_window": _window(job.start_date, job.end_date),
            "message": job.message, "result": result_summary,
        }

    def _list_capabilities(self, ctx: _RequestContext) -> Dict[str, Any]:
        return {
            "algorithms": [
                {"name": k, "description": v.description, "required_bands": v.required_bands}
                for k, v in ALGO_REGISTRY.items()
            ]
        }

    def _rerun_with_different_algorithm(
        self, ctx: _RequestContext, algorithm: str = ""
    ) -> Dict[str, Any]:
        # No previous area: needs the user, because any place the model chose for
        # a launch_analysis retry would be invented. (If the user did name a
        # place in the same message, this also blocks that legitimate retry.)
        if not ctx.session_id:
            return _rejection("No session context. Please specify a location.", needs_user=True)

        asked = ctx.index_answer
        if asked:
            try:
                chosen = resolve_algorithm(algorithm)
            except ValidationError:
                chosen = None
            if chosen in SIMILAR_INDICES:
                # The answer to the index question: it is about that request,
                # which may be for another area than the last analysis.
                return self._launch(ctx, location=asked["location"], algorithm=chosen, place=asked["place"])

        session = self.sessions.get_or_create(ctx.session_id)
        last_location = session.get_context("last_location")
        if not last_location:
            return _rejection(
                "No previous analysis in this session. Specify a location.", needs_user=True
            )

        algo = algorithm if algorithm else session.get_context("last_algorithm", "ndvi")
        last_bbox = session.get_context("last_bbox")
        place = None
        if last_bbox and len(last_bbox) == 4:
            # The same area as the last analysis, as stored: geocoding its name
            # again could resolve to another place.
            w, s, e, n = (float(v) for v in last_bbox)
            place = GeocodingResult(name=last_location, lat=(s + n) / 2, lon=(w + e) / 2,
                                    bbox=(w, s, e, n), source="session")
        return self._launch(ctx, location=last_location, algorithm=algo, place=place)

    def _query_database(self, ctx: _RequestContext, question: str) -> Dict[str, Any]:
        """Delegate to the isolated data agent; it sees the question, not this conversation."""
        if self.data_agent is None:
            return {"error": "Querying stored results is not configured on this server."}
        if not isinstance(question, str) or not question.strip():
            return {"error": "Question is empty."}

        area_hint = None
        if ctx.session_id:
            session = self.sessions.get_or_create(ctx.session_id)
            loc, bbox = session.get_context("last_location"), session.get_context("last_bbox")
            if loc and bbox:
                w, s, e, n = (round(float(v), 5) for v in bbox)
                area_hint = (
                    f"the user's current area is '{loc}', bbox west={w} south={s} "
                    f"east={e} north={n} (EPSG:4326)"
                )

        result = self.data_agent.answer(question, area_hint=area_hint)
        response = result.to_tool_response()
        if result.status == "ok":
            ctx.last_query = result
            if not result.rows and not result.truncated:
                # For the chat model only: rewording the question would only spend its rounds.
                response["note"] = (
                    "No rows: no stored analysis matches the question. Asking again in other words gives "
                    "the same result: tell the user."
                )
        return response

    # -- Stored analyses: the analytics catalog (mcp-toolbox/tools.yaml) --

    def _session_job(self, ctx: _RequestContext) -> Optional[str]:
        if not ctx.session_id:
            return None
        return self.sessions.get_or_create(ctx.session_id).get_context("last_job_id")

    def _run_catalog_query(self, ctx: _RequestContext, query: str = "", **args: Any) -> Dict[str, Any]:
        """One fixed query of the catalog: Toolbox when it is up, else the in-process executor."""
        if self.catalog is None:
            return {"error": "Stored results cannot be queried on this server."}
        try:
            tool = self.catalog.tool(query)
        except CatalogError as e:
            return {"error": str(e)}
        args = {k: v.strip() if isinstance(v, str) and k.startswith("analysis_id") else v
                for k, v in args.items()}
        if "analysis_id" in tool.param_names and not args.get("analysis_id"):
            job_id = self._session_job(ctx)
            if not job_id:
                return {"error": (
                    "No analysis in this conversation. Ask query_database with the user's whole "
                    "question: it finds the analysis itself. Or pass analysis_id."
                )}
            args["analysis_id"] = job_id
        try:
            result = self.catalog.run(tool.name, args)
        except (CatalogError, CatalogUnavailable) as e:
            return {"error": str(e)}
        except (ToolboxToolError, QueryError) as e:
            return {"status": "failed", "query": tool.name, "error": str(e)}
        ctx.last_query = result
        return result.to_tool_response()

    def _find_stored_analysis(self, location: str, algorithm: Optional[str]) -> Tuple[Optional[str], str]:
        """
        The latest completed analysis whose stored place name contains
        ``location``: (analysis id or None, the source that answered).
        """
        if self.catalog is not None:
            try:
                found = self.catalog.run("list_recent_analyses", {
                    "algorithm": algorithm or "", "location_pattern": location,
                    "status": "completed", "limit_rows": 1,
                })
            except (CatalogError, CatalogUnavailable, ToolboxToolError, QueryError) as e:
                logger.warning(f"Catalog lookup failed, using the job table: {e}")
            else:
                if not found.rows:
                    return None, found.source
                return str(found.rows[0][found.columns.index("analysis_id")]), found.source
        needle = location.casefold()
        for job in self.job_repo.list_recent(limit=_MAX_STORED_SCAN):
            name = str((job.params or {}).get("geocoded_name") or "")
            if (job.status == "completed" and needle in name.casefold()
                    and (algorithm is None or job.algorithm == algorithm)):
                return str(job.id), "native"
        return None, "native"

    def _load_existing_analysis(
        self, ctx: _RequestContext, analysis_id: str = "", location: str = "", algorithm: str = ""
    ) -> Dict[str, Any]:
        """Put a stored analysis on the map and make it the analysis of this conversation."""
        source = "native"
        analysis_id = str(analysis_id or "").strip()
        if not analysis_id:
            place = str(location or "").strip()
            if not place:
                return {"error": "Give the analysis_id, or the place of the analysis to load."}
            algo = None
            if str(algorithm or "").strip():
                try:
                    algo = resolve_algorithm(str(algorithm))
                except ValidationError as e:
                    return {"error": str(e)}
            found, source = self._find_stored_analysis(place, algo)
            if not found:
                kind = f"{algo} " if algo else ""
                return {"error": (
                    f"No completed {kind}analysis whose place name contains '{place}' is stored. "
                    "Stored place names are the geocoder's, often in the local language: list the "
                    "stored analyses with the query list_recent_analyses, or launch a new analysis "
                    "if the user asks for one."
                ), "source": source}
            analysis_id = found
        try:
            uid = UUID(analysis_id)
        except ValueError:
            return {"error": f"Invalid analysis ID: {analysis_id}"}
        try:
            job = self.job_repo.get(uid)
        except Exception as e:
            return {"error": f"Database error: {e}"}
        if not job:
            return {"error": f"Analysis {analysis_id} not found."}
        if job.status == "failed":
            return {"error": f"Analysis {job.id} failed: {job.message or 'no reason was recorded'}.",
                    "source": source}

        params = job.params or {}
        name = params.get("geocoded_name") or f"the area of analysis {str(job.id)[:8]}"
        bbox = [float(v) for v in job.bbox] if job.bbox else None
        if ctx.session_id:
            try:
                session = self.sessions.get_or_create(ctx.session_id)
                session.set_context(
                    last_bbox=bbox, last_location=name, last_algorithm=job.algorithm,
                    last_job_id=str(job.id), pending_place=None,
                )
                _remember_analysis(
                    session, job_id=str(job.id), algorithm=job.algorithm, location=name,
                    start_date=job.start_date, end_date=job.end_date,
                )
            except Exception:
                logger.warning("Could not store session context", exc_info=True)
        ctx.loaded_job = str(job.id)

        completed = job.status == "completed" and bool(job.result)
        result = job.result or {}
        return {
            "job_id": str(job.id), "status": job.status, "algorithm": job.algorithm,
            "location": params.get("geocoded_name"),
            "time_window": _window(job.start_date, job.end_date), "bbox": bbox,
            "tile_url": result.get("tile_url") if completed else None,
            "vector_url": result.get("vector_url") if completed else None,
            "coverage": _coverage_facts(result.get("coverage")) if completed else None,
            "source": source,
            "note": (
                "Loaded: the map shows this analysis, and follow-up questions are about it."
                if completed else
                "Not finished yet: the map shows it once it completes (get_job_status for progress)."
            ),
        }

    # -- Skills (read-only) --

    def _load_skill(self, ctx: _RequestContext, name: str) -> Dict[str, Any]:
        try:
            doc = self.skills.load(name)
        except SkillError as e:
            return {"error": str(e)}
        _skill_loaded(ctx, doc.name)
        return {
            "skill": doc.name, "level": "L2", "instructions": doc.body,
            "references": list(doc.references),
            "note": (
                "Follow these instructions for this request. Call read_skill_reference with one of "
                "the references only if the instructions are not enough."
                if doc.references else "Follow these instructions for this request."
            ),
        }

    def _read_skill_reference(self, ctx: _RequestContext, skill_name: str, reference: str) -> Dict[str, Any]:
        try:
            ref = self.skills.reference_name(skill_name, reference)
            content = self.skills.read_reference(skill_name, ref)
        except SkillError as e:
            return {"error": str(e)}
        _skill_loaded(ctx, f"{skill_name.strip()}/{ref}")
        return {"skill": skill_name.strip(), "reference": ref, "level": "L3", "content": content}

    # -- Dispatch --

    def _execute_tool_call(
        self, ctx: _RequestContext, fn_name: str, fn_args: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Dispatch a tool call and return the result dict. Never raises."""
        handler = self._dispatch.get(fn_name)
        if fn_name in JOB_TOOLS and ctx.needs_user is not None:
            # Deterministic refusal: the request already hit a limit only the
            # user can lift, so a second launch would be a substituted request.
            logger.warning(f"Blocked {fn_name}({fn_args}) after a needs-user rejection")
            blocked = {
                "error": ctx.needs_user, "needs_user": True, "blocked": True,
                "action_required": _BLOCKED_ACTION,
            }
            ctx.trace.append(ToolInvocation(name=fn_name, args=dict(fn_args), result=blocked))
            _announce_call(ctx, ctx.trace[-1])
            return blocked
        started = time.perf_counter()
        if not handler:
            logger.error(f"Unknown tool function: {fn_name}")
            result: Dict[str, Any] = {"error": f"Unknown function: {fn_name}"}
        else:
            logger.info(f"Executing tool: {fn_name}({fn_args})")
            try:
                result = handler(ctx, **fn_args)
                logger.info(
                    f"Tool {fn_name} returned: job_id={result.get('job_id', 'N/A')}, "
                    f"error={result.get('error', 'none')}"
                )
            except Exception as e:
                logger.error(f"Tool {fn_name} threw: {e}", exc_info=True)
                result = {"error": f"Internal error in {fn_name}: {e}"}
        if fn_name in JOB_TOOLS and result.get("needs_user"):
            ctx.needs_user = str(result.get("error", ""))
        ms = round((time.perf_counter() - started) * 1000)
        ctx.trace.append(ToolInvocation(name=fn_name, args=dict(fn_args), result=result, ms=ms))
        _announce_call(ctx, ctx.trace[-1])
        return result

    def call_tool(self, name: str, args: Dict[str, Any], *, session_id: str) -> ToolOutcome:
        """
        Run one tool call as a request of its own, with one clock reading, in
        the context of ``session_id``. Never raises. The needs-user block lasts
        for one request, so here it cannot outlast the call.
        """
        ctx = _RequestContext(session_id=session_id, now=self.clock())
        result = self._execute_tool_call(ctx, name, dict(args))
        return ToolOutcome(result=result, created_jobs=list(ctx.created_jobs))


class Agent(ToolExecutor):
    """Function-calling loop over the analysis tools, with injected dependencies."""

    def __init__(
        self,
        provider: LLMProvider,
        *,
        models: Sequence[str],
        job_repo: Any,
        geocode: Callable[[str], GeocodingResult] = geocode_or_fail,
        sessions: Optional[SessionStore] = None,
        clock: Callable[[], datetime] = utc_now,
        sleep: Callable[[float], None] = time.sleep,
        max_tool_rounds: int = _MAX_TOOL_ROUNDS,
        max_action_rounds: int = _MAX_ACTION_ROUNDS,
        max_retries: int = _MAX_RETRIES,
        backoff_base_sec: float = _BACKOFF_BASE_SEC,
        system_prompt: str = SYSTEM_PROMPT,
        tools: Sequence[ToolSpec] = tuple(AGENT_TOOL_SPECS),
        data_agent: Any = None,
        skills: Optional[SkillRegistry] = None,
        catalog: Any = None,
    ):
        if not models:
            raise ValueError("At least one model id is required")
        super().__init__(job_repo=job_repo, geocode=geocode, sessions=sessions, clock=clock,
                         data_agent=data_agent, skills=skills, catalog=catalog)
        self.provider = provider
        self.models = list(models)
        self.sleep = sleep
        self.max_tool_rounds = max_tool_rounds
        self.max_action_rounds = max_action_rounds
        self.max_retries = max_retries
        self.backoff_base_sec = backoff_base_sec
        self.system_prompt = system_prompt
        self.tools = list(tools)

    def _pending_note(self, session_id: str) -> Optional[str]:
        """Context for the turn after a place question (the model sees no history), shown once."""
        if not session_id:
            return None
        session = self.sessions.get_or_create(session_id)
        pending = session.get_context("pending_place")
        if not pending or pending.get("note_shown"):
            return None
        pending["note_shown"] = True
        listed = "; ".join(f"{i}) {c.label} ({c.kind})" for i, c in enumerate(pending["candidates"], 1))
        algo = pending["algorithm"]
        if pending.get("days_back") is not None:
            period = f"{pending['days_back']} days"
            pass_back = f"algorithm '{algo}' and days_back {pending['days_back']}"
        else:
            period = f"{pending['start_date']} to {pending['end_date']}"
            pass_back = (f"algorithm '{algo}', start_date {pending['start_date']} and "
                         f"end_date {pending['end_date']}")
        return (
            "[Context from the app, not written by the user: the previous reply asked the user to "
            f"choose the place for '{pending['query']}' ({algo}, {period}). Candidates: {listed}. "
            "If the message below chooses one of them (by number, name, province or region), call "
            f"launch_analysis with location set to that candidate's text exactly as listed, "
            f"{pass_back}. Otherwise ignore this context.]"
        )

    def _index_note(self, asked: Optional[Dict[str, Any]]) -> Optional[str]:
        """Context for the turn after an index question, like ``_pending_note``."""
        if not asked:
            return None
        if asked.get("days_back") is not None:
            period = f"{asked['days_back']} days"
            pass_back = f"days_back {asked['days_back']}"
        else:
            period = f"{asked['start_date']} to {asked['end_date']}"
            pass_back = f"start_date {asked['start_date']} and end_date {asked['end_date']}"
        return (
            "[Context from the app, not written by the user: the previous reply asked whether the user "
            f"meant vegetation (NDVI) or water (NDWI) for '{asked['location']}' ({period}). If the "
            "message below answers, call launch_analysis with location set to "
            f"'{asked['location']}' exactly as written, algorithm ndvi for vegetation or ndwi for "
            f"water, and {pass_back}. The user's request was: '{' '.join(asked['request'].split())}'; "
            "reply in the language of that request. Otherwise ignore this context.]"
        )

    # -- Loop --

    def _voice_block(self) -> str:
        """Voice mode: the voice skill's instructions, given up front (no extra model round)."""
        doc = self.skills.load(VOICE_SKILL)
        return (
            f"RESPONSE MODE: voice. Your reply will be read aloud. Skill {doc.name} is already "
            f"loaded:\n{doc.body}"
        )

    def _analysis_at_hand(self, ctx: _RequestContext) -> bool:
        """
        Whether the fixed queries have an analysis to run on. The model sees no
        history, so the code knows it: without a data agent they are the only
        way to the stored results and are always offered.
        """
        return bool(
            self.data_agent is None
            or self._session_job(ctx)
            or _UUID_RE.search(ctx.message)
            or any(_gave_analysis_id(inv) for inv in ctx.trace)
        )

    def _session_analyses(self, ctx: _RequestContext) -> List[Dict[str, Any]]:
        """The analyses of the conversation, newest last."""
        job_id = self._session_job(ctx)
        if not job_id:
            return []
        remembered = self.sessions.get_or_create(ctx.session_id).get_context("analyses")
        return remembered or [{"job_id": job_id}]

    def _tools_for(self, ctx: _RequestContext) -> List[ToolSpec]:
        if self._analysis_at_hand(ctx):
            return self.tools
        return [t for t in self.tools if t.name != _CATALOG_TOOL]

    def _system_prompt_for(self, ctx: _RequestContext) -> str:
        """
        The static prompt first (cacheable), then the request's own parts:
        voice mode, today, where stored analyses are answered from.
        """
        parts = [self.system_prompt.rstrip("\n")]
        if ctx.response_mode == "voice":
            parts.append(self._voice_block())
        parts.append(today_line(self._now(ctx)))
        if self.data_agent is not None or self.catalog is not None:
            analyses = self._session_analyses(ctx)
            names_id = bool(_UUID_RE.search(ctx.message))
            # Without a data agent there is no query_database to send anyone to.
            if self.data_agent is not None or analyses or names_id:
                parts.append(stored_line(analyses, names_id))
        return "\n\n".join(parts)

    def _run_tool_loop(self, model: str, message: str, ctx: _RequestContext) -> str:
        """
        Ask the model, execute any tool calls, feed results back; repeat until
        the model answers with text or a cap is hit: ``max_tool_rounds`` model
        rounds in all, ``max_action_rounds`` of them with an action call (a
        round that only reads skills does not count against that one). At a cap
        the model is asked once more, without tools, so the user gets an answer.
        """
        messages: List[Message] = [UserMessage(text=message)]
        system_prompt = self._system_prompt_for(ctx)
        action_rounds = 0

        for _ in range(self.max_tool_rounds):
            turn = self.provider.generate(
                model=model,
                system_prompt=system_prompt,
                tools=self._tools_for(ctx),
                messages=messages,
            )
            if turn is None:
                return _NO_RESPONSE_TEXT

            if not turn.tool_calls:
                return turn.text or ""

            results = [
                ToolResult(name=call.name, response=self._execute_tool_call(ctx, call.name, call.args))
                for call in turn.tool_calls
            ]
            messages.append(turn)
            messages.append(ToolResults(results=results))
            if any(call.name not in SKILL_TOOLS for call in turn.tool_calls):
                action_rounds += 1
                if action_rounds >= self.max_action_rounds:
                    break

        logger.warning("Exceeded max tool call rounds")
        if ctx.needs_user is not None and not ctx.created_jobs:
            # The model kept calling instead of answering; the limit it hit is
            # the honest answer.
            return ctx.needs_user
        return self._last_answer(model, system_prompt, messages, ctx)

    def _last_answer(self, model: str, system_prompt: str, messages: List[Message], ctx: _RequestContext) -> str:
        """One turn without tools. Any tool call in it is ignored."""
        turn = self.provider.generate(
            model=model, system_prompt=f"{system_prompt}\n\n{_LAST_TURN_PROMPT}", tools=[], messages=messages,
        )
        if turn is not None and turn.text and turn.text.strip():
            return turn.text
        if ctx.created_jobs and ctx.last_launch is not None:
            return str(ctx.last_launch.get("message", ""))
        return _NO_ANSWER_TEXT

    def _call_with_fallback(self, message: str, ctx: _RequestContext) -> tuple[str, str]:
        """Try each model in order, retrying on rate limits. Returns (text, model)."""
        last_error: Optional[BaseException] = None

        for model in self.models:
            for attempt in range(self.max_retries):
                try:
                    return self._run_tool_loop(model, message, ctx), model
                except RateLimitError as e:
                    last_error = e
                    if self._has_side_effects(ctx):
                        break
                    if e.daily_quota:
                        logger.warning(f"{model} daily quota exhausted, trying next model")
                        break
                    if attempt + 1 < self.max_retries:
                        wait = self.backoff_base_sec * (2 ** attempt)
                        logger.warning(f"{model} rate limited, retry in {wait}s")
                        self.sleep(wait)
                except Exception as e:
                    last_error = e
                    logger.error(f"{model} error: {e}", exc_info=True)
                    break

            if self._has_side_effects(ctx):
                # A job already exists for this request: replaying the request
                # on another attempt/model could create a duplicate. Report what
                # was done, deterministically, instead.
                logger.warning(
                    f"Model call failed after a job was created ({last_error}); "
                    "not retrying to avoid duplicate jobs"
                )
                return str(ctx.last_launch.get("message", "")), model

        raise _AllModelsFailed(f"All models exhausted. Last error: {last_error}")

    @staticmethod
    def _has_side_effects(ctx: _RequestContext) -> bool:
        return bool(ctx.created_jobs) and ctx.last_launch is not None

    def run(
        self, message: str, session_id: str, *, response_mode: str = "text",
        on_event: Optional[Callable[[Dict[str, Any]], None]] = None, input_mode: str = "text",
    ) -> AgentResult:
        """
        Process a user message. Each request is stateless towards the model
        (no conversation history is sent) to avoid poisoning from partial
        tool-call artifacts in history. Session context (last_location,
        last_algorithm) is kept server-side for "same area" follow-ups via
        rerun_with_different_algorithm.

        ``response_mode="voice"``: the reply will be spoken. The voice skill is
        put in the system prompt, and ``spoken_text`` holds the reply without
        markdown, URLs, IDs or SQL, cut at a sentence end.

        ``input_mode="voice"``: the message was dictated, so an NDVI or NDWI
        named only by its acronym is confirmed before a job starts.

        ``on_event`` is called from this thread as things happen, with dicts of
        type "skill", "job_created", "tool" and "ui". Its exceptions are logged
        and ignored.
        """
        if response_mode not in RESPONSE_MODES:
            raise ValueError(f"response_mode must be one of {RESPONSE_MODES}, not {response_mode!r}")
        if input_mode not in INPUT_MODES:
            raise ValueError(f"input_mode must be one of {INPUT_MODES}, not {input_mode!r}")
        message = sanitize_input(message)
        if not message.strip():
            return AgentResult(text="Please enter a message.")

        session = self.sessions.get_or_create(session_id)
        ctx = _RequestContext(session_id=session_id, now=self.clock(), response_mode=response_mode,
                              on_event=on_event, message=message, input_mode=input_mode)
        # The index question lives for exactly one turn: this one may answer it.
        ctx.index_answer = session.get_context("pending_index")
        session.set_context(pending_index=None)
        if response_mode == "voice":
            _skill_loaded(ctx, VOICE_SKILL)
        # A place question and an index question are never both new.
        note = self._index_note(ctx.index_answer) or self._pending_note(session_id)
        model_message = f"{note}\n\nUser message: {message}" if note else message

        try:
            reply_text, model = self._call_with_fallback(model_message, ctx)
        except _AllModelsFailed as e:
            logger.error("All models exhausted", exc_info=True)
            return AgentResult(text=_UNAVAILABLE_TEXT, tool_calls=ctx.trace, error=str(e),
                               skills_loaded=list(ctx.skills_loaded))

        job_id = ctx.created_jobs[-1] if ctx.created_jobs else ctx.loaded_job
        if ctx.created_jobs:
            logger.info(f"Job created via tool call: {job_id}")

        reply_text = re.sub(r"\s*\[JOB_CREATED:[^\]]*\]", "", reply_text).strip()
        said = reply_text  # read aloud without the sentence added below, which is in English
        if ctx.created_jobs and ctx.last_launch is not None:
            reply_text = _with_period(reply_text, ctx.last_launch)

        # Pass bbox back so frontend can fly to the analysis area
        bbox = None
        if job_id:
            try:
                job = self.job_repo.get(UUID(job_id))
                if job:
                    bbox = job.bbox
            except Exception:
                logger.warning("Could not read back job bbox", exc_info=True)

        query = ctx.last_query.to_api_payload() if ctx.last_query is not None else None
        spoken = prepare_spoken_text(said or reply_text) if response_mode == "voice" else None
        return AgentResult(
            text=reply_text, job_id=job_id, bbox=bbox, tool_calls=ctx.trace, model=model,
            query=query, skills_loaded=list(ctx.skills_loaded), spoken_text=spoken,
            created_jobs=list(ctx.created_jobs), clarify=ctx.clarify,
        )

    def chat(
        self, message: str, session_id: str, *, response_mode: str = "text",
        on_event: Optional[Callable[[Dict[str, Any]], None]] = None, input_mode: str = "text",
    ) -> Dict[str, Any]:
        return self.run(message, session_id, response_mode=response_mode, on_event=on_event,
                        input_mode=input_mode).to_api_dict()


# -- Default (production) agent, built lazily on first use --

_default_agent: Optional[Agent] = None
_default_tools: Optional[ToolExecutor] = None
_default_lock = threading.Lock()


def _agent_executor_from_env() -> Any:
    """The read-only connection as agent_reader (AGENT_DATABASE_URL), or None when that is unset."""
    agent_db_url = os.environ.get("AGENT_DATABASE_URL", "").strip()
    if not agent_db_url:
        logger.warning("AGENT_DATABASE_URL not set. query_database will be unavailable.")
        return None
    from eo_brain.agent.sql_exec import ReadOnlyExecutor

    return ReadOnlyExecutor(agent_db_url)


def _data_agent_from_env(provider: LLMProvider, models: Sequence[str], executor: Any) -> Any:
    """The data agent on the read-only connection, or None without one."""
    if executor is None:
        return None
    from eo_brain.agent.data_agent import DataAgent

    return DataAgent(provider, models=list(models), executor=executor)


def _catalog_from_env(executor: Any) -> Any:
    """The analytics catalog: MCP Toolbox (MCP_TOOLBOX_URL), else ``executor``; None without both."""
    from eo_brain.agent.toolbox_client import catalog_from_env

    catalog = catalog_from_env(executor)
    if catalog is None:
        logger.warning("Neither MCP_TOOLBOX_URL nor AGENT_DATABASE_URL is set. "
                       "run_catalog_query will be unavailable.")
    return catalog


def _describe(data_agent: Any, catalog: Any) -> str:
    toolbox = getattr(catalog, "toolbox", None)
    where = "off" if catalog is None else ("toolbox+local" if toolbox and catalog.executor else
                                           "toolbox" if toolbox else "local")
    return f"data_agent={'on' if data_agent else 'off'}, catalog={where}"


def get_default_agent() -> Optional[Agent]:
    """Gemini-backed agent from environment, or None if no API key is set."""
    global _default_agent
    with _default_lock:
        if _default_agent is None:
            if not os.environ.get("GEMINI_API_KEY"):
                logger.warning("GEMINI_API_KEY not set. Agent chat will be unavailable.")
                return None

            from eo_brain.agent.providers.gemini import GeminiProvider, model_chain_from_env
            from eo_brain.db.database import job_repo

            models = model_chain_from_env()
            provider = GeminiProvider()
            executor = _agent_executor_from_env()
            data_agent = _data_agent_from_env(provider, models, executor)
            catalog = _catalog_from_env(executor)
            _default_agent = Agent(provider, models=models, job_repo=job_repo, data_agent=data_agent,
                                   catalog=catalog)
            logger.info(f"Agent initialised (provider=gemini, models={models}, "
                        f"{_describe(data_agent, catalog)})")
        return _default_agent


def get_default_tools() -> ToolExecutor:
    """
    The tools for a client that brings its own model (the MCP endpoint). They
    need no API key; only query_database does, for its data agent (the
    catalog queries need none). Sessions are a store of their own, apart
    from the chat's.
    """
    global _default_tools
    with _default_lock:
        if _default_tools is None:
            from eo_brain.db.database import job_repo

            executor = _agent_executor_from_env()
            data_agent = None
            if os.environ.get("GEMINI_API_KEY"):
                from eo_brain.agent.providers.gemini import GeminiProvider, model_chain_from_env

                data_agent = _data_agent_from_env(GeminiProvider(), model_chain_from_env(), executor)
            else:
                logger.warning("GEMINI_API_KEY not set. query_database (its data agent) will be unavailable.")
            catalog = _catalog_from_env(executor)
            _default_tools = ToolExecutor(job_repo=job_repo, sessions=SessionStore(), data_agent=data_agent,
                                          catalog=catalog)
            logger.info(f"Tool executor initialised ({_describe(data_agent, catalog)})")
        return _default_tools


def chat(
    message: str, session_id: str, *, response_mode: str = "text",
    on_event: Optional[Callable[[Dict[str, Any]], None]] = None, input_mode: str = "text",
) -> dict:
    """Entry point used by POST /api/chat and /api/chat/stream: AgentResult.to_api_dict()."""
    agent = get_default_agent()
    if agent is None:
        return AgentResult(text=_NOT_CONFIGURED_TEXT).to_api_dict()
    return agent.chat(message, session_id, response_mode=response_mode, on_event=on_event,
                      input_mode=input_mode)
