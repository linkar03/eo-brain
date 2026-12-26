"""
Offline tests for the skills and their progressive disclosure: the registry
(eo_brain.agent.skills), the two read-only skill tools in the agent loop, the
skill index in the system prompt, voice mode, the trace of a request, the
eval scoring of skill reads, and the skills served as MCP resources in both
protocol eras. No network, no database, no LLM.
"""

import base64
import os
import re
from pathlib import Path

import pytest

from eo_brain.agent import brain
from eo_brain.agent.brain import (
    AGENT_TOOL_SPECS, Agent, SKILL_TOOL_SPECS, SKILL_TOOLS, SYSTEM_PROMPT, TOOL_SPECS, ToolInvocation,
)
from eo_brain.agent.llm import ModelTurn, ToolCall, ToolResults
from eo_brain.agent.providers.scripted import ScriptedProvider, relay_tool_results
from eo_brain.agent.session import SessionStore
from eo_brain.agent.skills import (
    SKILLS_DIR, SkillError, SkillRegistry, default_registry, parse_skill_file,
)
from eo_brain.agent.spoken import prepare_spoken_text
from eo_brain.mcp import server as mcp
from evals.scoring import score_case
from evals.stubs import FIXED_NOW, InMemoryJobRepository, StubDataAgent, StubGeocoder
from tests.test_mcp_server import MODERN, Harness as McpHarness, error_of

SKILLS = ["eo-analysis-launch", "eo-coverage-diagnostics", "eo-postgis-analytics", "eo-voice-briefing"]
GAZETTEER = [
    {"name": "Firenze, Toscana, Italia", "aliases": ["firenze", "florence"], "bbox": [11.15, 43.72, 11.33, 43.83]},
]


def call(tool, **args):
    return ModelTurn(tool_calls=[ToolCall(name=tool, args=args)])


def text(t):
    return ModelTurn(text=t)


def make_agent(steps, **kw):
    provider = ScriptedProvider(steps)
    agent = Agent(provider, models=["model-a"], job_repo=InMemoryJobRepository(),
                  geocode=StubGeocoder(GAZETTEER), sessions=SessionStore(), clock=lambda: FIXED_NOW,
                  sleep=lambda _s: None, data_agent=StubDataAgent(), **kw)
    return agent, provider


def write_skill(root: Path, name: str, *, description="A test skill.", body="# Body\n", refs=None,
                frontmatter=None):
    folder = root / name
    folder.mkdir(parents=True)
    head = frontmatter if frontmatter is not None else f"---\nname: {name}\ndescription: {description}\n---\n"
    (folder / "SKILL.md").write_text(head + body, encoding="utf-8")
    for ref, content in (refs or {}).items():
        (folder / "references").mkdir(exist_ok=True)
        (folder / "references" / ref).write_text(content, encoding="utf-8")
    return folder


# ---------------------------------------------------------------- the shipped skills

def test_the_four_skills_are_discovered_in_name_order():
    registry = default_registry()
    assert registry.names() == SKILLS
    assert sorted(p.parent.name for p in SKILLS_DIR.glob("*/SKILL.md")) == SKILLS
    for meta in registry.metadata():
        assert meta.path == SKILLS_DIR / meta.name
        assert 20 < len(meta.description) <= 1024


def test_each_skill_offers_its_references():
    registry = default_registry()
    assert {name: list(registry.load(name).references) for name in SKILLS} == {
        "eo-analysis-launch": ["references/algorithms.md", "references/temporal-geocoding.md"],
        "eo-coverage-diagnostics": ["references/scenes-and-radiometry.md"],
        "eo-postgis-analytics": ["references/metric-disambiguation.md", "references/views-and-closed-sets.md"],
        "eo-voice-briefing": ["references/eo-spoken-glossary.md"],
    }
    for name in SKILLS:
        doc = registry.load(name)
        for ref in doc.references:
            assert f"`{ref}`" in doc.body, (name, ref)  # the instructions say when to read it
            assert registry.read_reference(name, ref).startswith("# ")


def test_l1_index_is_one_line_per_skill_and_within_budget():
    index = default_registry().index()
    lines = index.splitlines()
    assert [line.split(":", 1)[0] for line in lines] == [f"- {name}" for name in SKILLS]
    stats = default_registry().prompt_budget_stats()
    assert stats["L1"]["chars"] == len(index)
    assert stats["L1"]["tokens_est"] <= 200  # the index the prompt always carries stays small
    assert index in SYSTEM_PROMPT


def test_prompt_budget_stats_add_up_level_by_level():
    registry = default_registry()
    stats = registry.prompt_budget_stats()
    assert stats["skills"] == 4 and stats["references"] == 6
    l2 = sum(len(registry.load(n).body) for n in SKILLS)
    l3 = sum(len(registry.read_reference(n, r)) for n in SKILLS for r in registry.load(n).references)
    assert stats["L1+L2"]["chars"] == stats["L1"]["chars"] + l2
    assert stats["L1+L2+L3"]["chars"] == stats["L1+L2"]["chars"] + l3
    assert stats["L1"]["chars"] < stats["L1+L2"]["chars"] < stats["L1+L2+L3"]["chars"]
    for level in ("L1", "L1+L2", "L1+L2+L3"):
        assert stats[level]["tokens_est"] == -(-stats[level]["chars"] // 4)
    assert set(stats["per_skill_L2"]) == set(SKILLS)
    assert len(stats["per_reference_L3"]) == 6


def test_no_skill_states_a_maximum_period():
    """The period limit is the tool's to check: a stated maximum makes the model pre-shorten."""
    limit = re.compile(r"\b(maximum|max|longest|at most|up to)\b\W+(\w+\W+){0,3}(period|window|days|years)", re.I)
    for path in SKILLS_DIR.rglob("*.md"):
        found = limit.search(path.read_text(encoding="utf-8"))
        assert found is None, (path, found and found.group(0))


def test_key_rules_are_the_bullets_of_their_section():
    registry = default_registry()
    assert registry.load("eo-analysis-launch").key_rules() == []
    assert len(registry.load("eo-coverage-diagnostics").key_rules()) == 2
    assert len(registry.load("eo-postgis-analytics").key_rules()) == 3
    assert len(registry.load("eo-voice-briefing").key_rules()) == 4


def test_key_rules_join_wrapped_lines_and_stop_at_the_next_heading(tmp_path):
    write_skill(tmp_path, "wrapped", body=(
        "# T\n\n## Key rules\n\n- First rule,\n  wrapped here.\n- Second rule.\n\n## Other\n\n- Not a key rule.\n"))
    assert SkillRegistry(tmp_path).load("wrapped").key_rules() == ["First rule, wrapped here.", "Second rule."]


# ---------------------------------------------------------------- frontmatter

def test_parse_skill_file_splits_frontmatter_and_body():
    meta, body = parse_skill_file("---\nname: x\ndescription: >\n  folded\n  text\n---\n\n# Title\nbody\n")
    assert meta == {"name": "x", "description": "folded text"}
    assert body == "# Title\nbody\n"


@pytest.mark.parametrize("source, says", [
    ("# no frontmatter\n", "no YAML frontmatter"),
    ("---\nname: x\n", "not closed"),
    ("---\nname: [unclosed\n---\n", "invalid YAML"),
    ("---\n- a list\n---\n", "must be a mapping"),
])
def test_parse_skill_file_rejects_bad_frontmatter(source, says):
    with pytest.raises(SkillError, match=says):
        parse_skill_file(source)


@pytest.mark.parametrize("folder, frontmatter, says", [
    ("good-name", "---\nname: other-name\ndescription: d\n---\n", "differs from its folder"),
    ("Bad_Name", "---\nname: Bad_Name\ndescription: d\n---\n", "lowercase letters"),
    ("double--hyphen", "---\nname: double--hyphen\ndescription: d\n---\n", "lowercase letters"),
    ("no-description", "---\nname: no-description\n---\n", "description is missing"),
    ("long-description", "---\nname: long-description\ndescription: " + "x" * 1025 + "\n---\n", "over 1024"),
])
def test_registry_rejects_invalid_skills(tmp_path, folder, frontmatter, says):
    write_skill(tmp_path, folder, frontmatter=frontmatter)
    with pytest.raises(SkillError, match=says):
        SkillRegistry(tmp_path)


def test_registry_needs_at_least_one_skill(tmp_path):
    with pytest.raises(SkillError, match="No skills found"):
        SkillRegistry(tmp_path)


# ---------------------------------------------------------------- L2 and L3

def test_load_returns_the_body_without_frontmatter():
    doc = default_registry().load("eo-coverage-diagnostics")
    assert doc.body.startswith("# Explaining coverage and partial maps")
    assert "description:" not in doc.body
    assert doc.source.startswith("---\nname: eo-coverage-diagnostics\n")


@pytest.mark.parametrize("name", ["nope", "", "../eo-voice-briefing", None, 3])
def test_unknown_skill_is_an_error_that_lists_the_skills(name):
    with pytest.raises(SkillError, match="Available: eo-analysis-launch"):
        default_registry().load(name)


def test_a_reference_is_found_by_file_name_or_path():
    registry = default_registry()
    by_name = registry.read_reference("eo-analysis-launch", "algorithms.md")
    assert by_name == registry.read_reference("eo-analysis-launch", "references/algorithms.md")
    assert registry.reference_name("eo-analysis-launch", "algorithms.md") == "references/algorithms.md"


@pytest.mark.parametrize("reference", [
    "../SKILL.md",
    "references/../SKILL.md",
    "../../eo-voice-briefing/SKILL.md",
    "../../../agent/brain.py",
    "/etc/passwd",
    "..",
    ".",
    "",
    "   ",
    "missing.md",
    "references\\..\\SKILL.md",
])
def test_read_reference_never_leaves_the_references_folder(reference):
    with pytest.raises(SkillError, match="has no reference|is empty"):
        default_registry().read_reference("eo-analysis-launch", reference)


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="no symlinks")
def test_a_symlink_out_of_references_is_refused(tmp_path):
    secret = tmp_path / "secret.md"
    secret.write_text("# secret\n", encoding="utf-8")
    folder = write_skill(tmp_path / "skills", "linked", refs={"ok.md": "# ok\n"})
    (folder / "references" / "leak.md").symlink_to(secret)
    (folder / "references" / "sub").mkdir()
    registry = SkillRegistry(tmp_path / "skills")
    assert registry.load("linked").references == ("references/ok.md",)  # neither the link nor the folder
    assert registry.read_reference("linked", "ok.md") == "# ok\n"
    for ref in ("leak.md", "sub", "../SKILL.md"):
        with pytest.raises(SkillError):
            registry.read_reference("linked", ref)


def test_an_oversized_reference_is_refused(tmp_path):
    write_skill(tmp_path, "big", refs={"huge.md": "x" * (64 * 1024 + 1)})
    with pytest.raises(SkillError, match="over"):
        SkillRegistry(tmp_path).read_reference("big", "huge.md")


# ---------------------------------------------------------------- the system prompt and the tools

def test_core_prompt_is_short_and_points_to_the_skills():
    assert len(SYSTEM_PROMPT.splitlines()) <= 25
    assert "load_skill(name)" in SYSTEM_PROMPT and "read_skill_reference" in SYSTEM_PROMPT
    assert "A clear launch" in SYSTEM_PROMPT and "needs none" in SYSTEM_PROMPT
    assert "default to Italian" in SYSTEM_PROMPT
    assert "maximum" not in SYSTEM_PROMPT


def test_skill_tools_follow_the_action_tools_and_list_the_skills():
    assert [t.name for t in AGENT_TOOL_SPECS] == [t.name for t in TOOL_SPECS] + ["load_skill", "read_skill_reference"]
    assert {t.name for t in SKILL_TOOL_SPECS} == SKILL_TOOLS
    load, read = SKILL_TOOL_SPECS
    assert load.parameters["properties"]["name"]["enum"] == SKILLS
    assert read.parameters["properties"]["skill_name"]["enum"] == SKILLS
    assert read.parameters["required"] == ["skill_name", "reference"]
    assert "Read-only" in load.description and "Read-only" in read.description


def test_mcp_tools_stay_the_five_action_tools():
    h = McpHarness()
    r = h.modern("tools/list")
    assert [t["name"] for t in r.json()["result"]["tools"]] == [t.name for t in TOOL_SPECS]
    r = h.modern("tools/call", {"name": "load_skill", "arguments": {"name": "eo-voice-briefing"}})
    assert error_of(r)["code"] == -32602  # unknown tool: MCP serves the skills as resources


# ---------------------------------------------------------------- the loop with skills

def test_progressive_disclosure_loop_reads_l2_then_l3_then_acts():
    agent, provider = make_agent([
        call("load_skill", name="eo-postgis-analytics"),
        call("read_skill_reference", skill_name="eo-postgis-analytics", reference="references/metric-disambiguation.md"),
        call("query_database", question="Quanto verde c'è nell'ultima analisi NDVI?"),
        text("Le righe non danno una cifra."),
    ])
    res = agent.run("quanto verde c'è nell'ultima analisi ndvi?", "s1")
    assert res.text == "Le righe non danno una cifra."
    assert res.skills_loaded == ["eo-postgis-analytics", "eo-postgis-analytics/references/metric-disambiguation.md"]
    assert [c.name for c in res.tool_calls] == ["load_skill", "read_skill_reference", "query_database"]

    # what the model got back: the L2 instructions with their references, then the L3 document
    results = [m for m in provider.calls[-1].messages if isinstance(m, ToolResults)]
    l2, l3, _ = (r.results[0].response for r in results)
    registry = default_registry()
    assert l2["level"] == "L2" and l2["instructions"] == registry.load("eo-postgis-analytics").body
    assert l2["references"] == ["references/metric-disambiguation.md", "references/views-and-closed-sets.md"]
    assert l3 == {"skill": "eo-postgis-analytics", "reference": "references/metric-disambiguation.md", "level": "L3",
                  "content": registry.read_reference("eo-postgis-analytics", "metric-disambiguation.md")}

    # the trace shows the action only; the skill reads are in skills_loaded
    api = res.to_api_dict()
    assert api["skills_loaded"] == res.skills_loaded
    assert [t["name"] for t in api["tool_trace"]] == ["query_database"]
    entry = api["tool_trace"][0]
    assert entry["source"] == "data_agent_sql" and entry["ok"] is True
    assert isinstance(entry["ms"], int) and entry["ms"] >= 0
    assert entry["args_summary"].startswith("question=")
    assert api["spoken_text"] is None


def test_a_skill_is_listed_once_however_often_it_is_loaded():
    agent, _ = make_agent([
        ModelTurn(tool_calls=[ToolCall(name="load_skill", args={"name": "eo-analysis-launch"}),
                              ToolCall(name="load_skill", args={"name": "eo-analysis-launch"})]),
        call("launch_analysis", location="Firenze", algorithm="ndvi"),
        relay_tool_results,
    ])
    res = agent.run("ndvi firenze la scorsa estate", "s1")
    assert res.skills_loaded == ["eo-analysis-launch"]
    assert res.job_id is not None


def test_bad_skill_tool_calls_return_errors_and_read_nothing():
    agent, provider = make_agent([
        ModelTurn(tool_calls=[
            ToolCall(name="load_skill", args={"name": "eo-secrets"}),
            ToolCall(name="read_skill_reference", args={"skill_name": "eo-analysis-launch", "reference": "../SKILL.md"}),
            ToolCall(name="read_skill_reference", args={"skill_name": "eo-analysis-launch", "reference": "/etc/passwd"}),
        ]),
        text("ok"),
    ])
    res = agent.run("ciao", "s1")
    responses = [r.response for r in provider.calls[-1].messages[-1].results]
    assert "Unknown skill 'eo-secrets'" in responses[0]["error"]
    assert all("has no reference" in r["error"] for r in responses[1:])
    assert all("content" not in r for r in responses)
    assert res.skills_loaded == [] and res.tool_trace == []


def test_skill_rounds_do_not_use_up_the_action_rounds():
    """Two skill rounds and five action rounds fit in the seven rounds of a request."""
    steps = [call("load_skill", name="eo-coverage-diagnostics"),
             call("read_skill_reference", skill_name="eo-coverage-diagnostics", reference="scenes-and-radiometry.md")]
    steps += [call("list_capabilities") for _ in range(5)]
    agent, provider = make_agent([*steps, text("ecco")])
    res = agent.run("perché?", "s1")
    assert len(provider.calls) == 8 and provider.calls[-1].tool_names == []
    assert res.text == "ecco"
    assert len(res.tool_trace) == 5


def test_the_action_cap_still_stops_at_five_rounds():
    agent, provider = make_agent([*(call("list_capabilities") for _ in range(5)), text("done")])
    res = agent.run("loop", "s1")
    assert len(provider.calls) - 1 == brain._MAX_ACTION_ROUNDS == 5  # then the turn without tools
    assert res.text == "done"


def test_skill_reads_alone_stop_at_the_total_cap():
    steps = [call("load_skill", name="eo-voice-briefing") for _ in range(7)]
    agent, provider = make_agent([*steps, text("done")])
    res = agent.run("loop", "s1")
    assert len(provider.calls) - 1 == brain._MAX_TOOL_ROUNDS == 7
    assert res.text == "done" and res.job_id is None


# ---------------------------------------------------------------- voice mode

def test_voice_mode_preloads_the_voice_skill_and_prepares_spoken_text():
    reply = ("**Analisi avviata** per Firenze (job 3f1c2a9e-8b7d-4c6e-9f10-2a3b4c5d6e7f): "
             "dal 16 dicembre 2025 al 15 gennaio 2026. La mappa è nell'app (https://example.org/map).")
    agent, provider = make_agent([text(reply)])
    res = agent.run("ndvi firenze", "s1", response_mode="voice")
    prompt = provider.calls[0].system_prompt
    assert prompt.startswith(SYSTEM_PROMPT.rstrip("\n"))
    assert "RESPONSE MODE: voice" in prompt
    assert default_registry().load("eo-voice-briefing").body in prompt
    today = prompt.index("\n\nTODAY: ")  # the voice block stays ahead of the request's own lines
    assert prompt.index("RESPONSE MODE: voice") < today < prompt.find("STORED ANALYSES:", today)
    assert len(provider.calls) == 1  # no extra round to load it
    assert res.skills_loaded == ["eo-voice-briefing"]
    assert res.text == reply
    assert res.spoken_text == ("Analisi avviata per Firenze: dal 16 dicembre 2025 al 15 gennaio 2026. "
                               "La mappa è nell'app.")
    assert res.to_api_dict()["spoken_text"] == res.spoken_text


def test_text_mode_has_no_voice_block_and_no_spoken_text():
    agent, provider = make_agent([text("ciao")])
    res = agent.run("ciao", "s1")
    assert "RESPONSE MODE" not in provider.calls[0].system_prompt
    assert res.spoken_text is None and res.skills_loaded == []


def test_an_unknown_response_mode_is_an_error():
    agent, _ = make_agent([text("ciao")])
    with pytest.raises(ValueError, match="response_mode"):
        agent.run("ciao", "s1", response_mode="audio")


# ---------------------------------------------------------------- spoken text

def test_spoken_text_drops_what_is_shown_on_screen():
    reply = (
        "## Risultato\n\n"
        "- **Anomalie**: 12,64 ha, 4,2% dell'area coperta.\n"
        "- [Apri la mappa](http://localhost:5173/?job=3f1c2a9e-8b7d-4c6e-9f10-2a3b4c5d6e7f)\n\n"
        "```sql\nSELECT * FROM agent.analyses\n```\n"
        "SELECT total_area_ha FROM agent.analysis_severity_summary\n"
        "| severità | ha |\n|---|---|\n| alert | 12,64 |\n"
        "Fonte: www.example.org"
    )
    assert prepare_spoken_text(reply) == "Risultato Anomalie: 12,64 ha, 4,2% dell'area coperta. Apri la mappa Fonte:"


def test_spoken_text_is_cut_at_a_sentence_end():
    sentence = "Questa è una frase di prova abbastanza lunga. "
    out = prepare_spoken_text(sentence * 20, max_chars=120)
    assert out == (sentence * 2).strip() and len(out) <= 120
    assert prepare_spoken_text("parola " * 100, max_chars=50).endswith("parola")
    assert len(prepare_spoken_text("parola " * 100, max_chars=50)) <= 50
    assert prepare_spoken_text("") == "" and prepare_spoken_text("Breve.") == "Breve."


def test_spoken_text_drops_brackets_left_with_only_an_id_label():
    for label in ("job", "ID:", "job_id", "Job ID #"):
        assert prepare_spoken_text(f"Avviata ({label} 3f1c2a9e-8b7d-4c6e-9f10-2a3b4c5d6e7f).") == "Avviata."
    assert prepare_spoken_text("Firenze (Toscana).") == "Firenze (Toscana)."


def test_spoken_text_keeps_words_and_numbers():
    assert prepare_spoken_text("Copertura dell'84,4%: 8 giorni di acquisizione.") == \
        "Copertura dell'84,4%: 8 giorni di acquisizione."


# ---------------------------------------------------------------- the trace

def test_trace_entries_name_their_source_and_outcome():
    inv = ToolInvocation(name="launch_analysis", args={"location": "Atlantide", "algorithm": "ndvi"},
                         result={"error": "Location not found"}, ms=3)
    entry = brain.trace_entry(inv)
    assert entry == {"name": "launch_analysis", "source": "native", "ok": False, "ms": 3,
                     "args_summary": "location='Atlantide', algorithm='ndvi'"}
    refused = ToolInvocation(name="query_database", args={"question": "q"}, result={"status": "refused"})
    assert brain.trace_entry(refused)["ok"] is False and brain.tool_source("query_database") == "data_agent_sql"
    assert brain.tool_source("load_skill") == "skills"
    long_args = brain.args_summary({"question": "x" * 500})
    assert len(long_args) == 160 and long_args.endswith("...")


# ---------------------------------------------------------------- eval scoring

def test_scoring_skips_skill_reads_when_picking_the_scored_call():
    agent, _ = make_agent([
        call("load_skill", name="eo-analysis-launch"),
        call("launch_analysis", location="Firenze", algorithm="ndvi", start_date="2025-06-01", end_date="2025-08-31"),
        relay_tool_results,
    ])
    res = agent.run("ndvi firenze la scorsa estate", "s1")
    case = {"id": "c", "lang": "it", "input": "x", "tags": ["skills"], "expect": {
        "type": "tool_call", "tool": "launch_analysis", "skills_loaded": ["eo-analysis-launch"],
        "args": {"period": {"equals": "2025-06-01 to 2025-08-31"}}}}
    scored = score_case(case, res)
    assert scored.passed and scored.tool_ok and scored.args_ok and scored.skills_ok
    assert scored.called_tools == ["load_skill", "launch_analysis"]
    assert scored.skills_loaded == ["eo-analysis-launch"]

    missing = {**case, "expect": {**case["expect"], "skills_loaded": ["eo-postgis-analytics"]}}
    assert score_case(missing, res).passed is False
    none_wanted = {**case, "expect": {**case["expect"], "skills_loaded": []}}
    assert score_case(none_wanted, res).passed is False
    no_rule = {**case, "expect": {k: v for k, v in case["expect"].items() if k != "skills_loaded"}}
    assert score_case(no_rule, res).passed is True and score_case(no_rule, res).skills_ok is None


def test_a_skill_read_alone_is_no_tool_call():
    agent, _ = make_agent([call("load_skill", name="eo-analysis-launch"), text("Quale periodo?")])
    res = agent.run("ndvi firenze", "s1")
    case = {"id": "c", "lang": "it", "input": "x", "expect": {"type": "tool_call", "tool": "launch_analysis"}}
    scored = score_case(case, res)
    assert scored.passed is False and scored.tool_ok is False
    refusal = {"id": "r", "lang": "it", "input": "x", "expect": {"type": "refusal"}}
    assert score_case(refusal, res).passed is True  # reading a skill creates nothing


# ---------------------------------------------------------------- MCP resources

URI = "skill://eo-brain/"


def expected_resources():
    registry = default_registry()
    uris = []
    for name in SKILLS:
        uris.append(URI + name)
        uris += [f"{URI}{name}/{ref.split('/', 1)[1]}" for ref in registry.load(name).references]
    return uris


def test_legacy_resources_list_and_read():
    h = McpHarness()
    sid, init = h.initialize("2025-11-25")
    assert init["capabilities"] == {"tools": {}, "resources": {}}
    r = h.legacy(sid, "resources/list", version="2025-11-25")
    result = r.json()["result"]
    assert set(result) == {"resources"}  # no paging: everything fits
    resources = result["resources"]
    assert [x["uri"] for x in resources] == expected_resources()
    first = resources[0]
    assert first == {"uri": URI + "eo-analysis-launch", "name": "eo-analysis-launch", "mimeType": "text/markdown",
                     "description": default_registry().load("eo-analysis-launch").metadata.description}
    assert resources[1]["description"].startswith("Reference of the skill eo-analysis-launch: ")

    r = h.legacy(sid, "resources/read", {"uri": URI + "eo-voice-briefing"}, version="2025-11-25")
    contents = r.json()["result"]["contents"]
    assert contents == [{"uri": URI + "eo-voice-briefing", "mimeType": "text/markdown",
                         "text": default_registry().load("eo-voice-briefing").source}]
    r = h.legacy(sid, "resources/read", {"uri": URI + "eo-analysis-launch/algorithms.md"})
    assert r.json()["result"]["contents"][0]["text"] == \
        default_registry().read_reference("eo-analysis-launch", "algorithms.md")


@pytest.mark.parametrize("uri", [
    URI + "nope",
    URI + "eo-analysis-launch/missing.md",
    URI + "eo-analysis-launch/../eo-voice-briefing",
    URI + "eo-analysis-launch/..%2FSKILL.md",
    URI + "eo-analysis-launch/references/algorithms.md",
    URI + "eo-analysis-launch/SKILL.md",
    URI,
    "file:///etc/passwd",
    "skill://other/eo-analysis-launch",
])
def test_an_unknown_resource_is_not_found_in_both_eras(uri):
    h = McpHarness()
    sid, _ = h.initialize()
    r = h.legacy(sid, "resources/read", {"uri": uri})
    assert r.status == 200
    assert error_of(r) == {"code": -32002, "message": "Resource not found", "data": {"uri": uri}}
    r = h.modern("resources/read", {"uri": uri})
    assert r.status == 200
    assert error_of(r) == {"code": -32602, "message": "Resource not found", "data": {"uri": uri}}


def test_resources_read_needs_a_uri():
    h = McpHarness()
    sid, _ = h.initialize()
    for params in ({}, {"uri": ""}, {"uri": 3}):
        assert error_of(h.legacy(sid, "resources/read", params))["code"] == -32602


def test_modern_resources_list_and_read_carry_cache_hints():
    h = McpHarness()
    r = h.modern("resources/list")
    assert r.status == 200
    result = r.json()["result"]
    assert result["resultType"] == "complete" and result["cacheScope"] == "public"
    assert isinstance(result["ttlMs"], int) and result["ttlMs"] >= 0
    assert result["_meta"]["io.modelcontextprotocol/serverInfo"]["name"] == "eo-brain"
    assert [x["uri"] for x in result["resources"]] == expected_resources()

    uri = URI + "eo-postgis-analytics/views-and-closed-sets.md"
    r = h.modern("resources/read", {"uri": uri})
    assert r.status == 200
    result = r.json()["result"]
    assert result["resultType"] == "complete" and result["cacheScope"] == "public" and "ttlMs" in result
    assert result["_meta"]["io.modelcontextprotocol/serverInfo"]["name"] == "eo-brain"
    assert result["contents"][0]["uri"] == uri
    assert result["contents"][0]["text"].startswith("# ")


def test_modern_resources_read_needs_a_matching_mcp_name():
    h = McpHarness()
    uri = URI + "eo-voice-briefing"
    for header in (None, URI + "eo-analysis-launch", "=?base64?not base64!?="):
        r = h.modern("resources/read", {"uri": uri}, headers={"Mcp-Name": header})
        assert r.status == 400 and error_of(r)["code"] == -32020, header
    encoded = "=?base64?" + base64.b64encode(uri.encode()).decode() + "?="
    r = h.modern("resources/read", {"uri": uri}, headers={"Mcp-Name": encoded})
    assert r.status == 200 and r.json()["result"]["contents"][0]["uri"] == uri
    # resources/list names nothing, so it needs no Mcp-Name
    r = h.modern("resources/list", headers={"Mcp-Name": None})
    assert r.status == 200


def test_modern_discover_declares_resources():
    h = McpHarness()
    result = h.modern("server/discover").json()["result"]
    assert result["capabilities"] == {"tools": {}, "resources": {}}
    assert result["supportedVersions"][0] == MODERN


def test_the_resources_are_the_registry_of_the_tools():
    registry = SkillRegistry(SKILLS_DIR)
    assert mcp.resource_definitions(registry) == mcp.resource_definitions(default_registry())
    assert mcp.read_resource(registry, URI + "eo-analysis-launch") == registry.load("eo-analysis-launch").source
    assert mcp.read_resource(registry, "skill://eo-brain/eo-analysis-launch/temporal-geocoding.md").startswith("# ")
