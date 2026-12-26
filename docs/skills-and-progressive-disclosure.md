# Skills and progressive disclosure

[README](../README.md) · [Architecture](architecture.md) · [EO science](eo-science.md) · **Skills** · [Voice](voice-architecture.md) · [MCP and Google Cloud](mcp-and-enterprise-gcp.md) · [MCP demo](mcp-demo.md) · [Evals and limitations](evals-and-limitations.md) · [Development](development.md)

EO Brain's agent needs about 30,000 characters of guidance: which period a request means, how to choose a
place, which hectares answer which question, how to word a reply that is read aloud. Most requests need almost
none of it. "ndvi firenze" needs a tool call.

So the guidance is split in three levels, in the folder layout of [agentskills.io](https://agentskills.io), and
the model pays for a level only when the request calls for it.

## The three levels

| Level | What it is | When the model sees it |
|---|---|---|
| **L1**, the index | One line per skill: its name and what it is for | Always, at the end of the system prompt |
| **L2**, the instructions | The body of one `SKILL.md` | When the model calls `load_skill(name)` |
| **L3**, the references | One file of the skill's `references/` folder | When the loaded instructions point to it and the model calls `read_skill_reference(skill_name, reference)` |

```mermaid
flowchart LR
    REQ["Request"] --> L1["L1: index<br/>4 lines, always in the prompt"]
    L1 -->|"clear launch: no skill"| ACT["Action tool"]
    L1 -->|"load_skill"| L2["L2: SKILL.md<br/>rules and steps"]
    L2 --> ACT
    L2 -->|"read_skill_reference"| L3["L3: references/*.md<br/>worked cases, exact values"]
    L3 --> ACT
```

### What each level costs

Characters are exact. "Estimate" is characters / 4, the yardstick of `SkillRegistry.prompt_budget_stats()`.
"Gemini" is `count_tokens` on `gemini-3.6-flash`, measured on 2026-12-26.

| Text | Characters | Estimate | Gemini |
|---|---|---|---|
| **L1: the index of the four skills** | 731 | **183** | **184** |
| L2 `eo-analysis-launch` | 2,789 | 698 | 779 |
| L2 `eo-coverage-diagnostics` | 2,303 | 576 | 611 |
| L2 `eo-postgis-analytics` | 5,524 | 1,381 | 1,467 |
| L2 `eo-voice-briefing` | 1,531 | 383 | 439 |
| L3 `eo-analysis-launch/algorithms.md` | 3,004 | 751 | 859 |
| L3 `eo-analysis-launch/temporal-geocoding.md` | 2,803 | 701 | 969 |
| L3 `eo-coverage-diagnostics/scenes-and-radiometry.md` | 2,508 | 627 | 695 |
| L3 `eo-postgis-analytics/metric-disambiguation.md` | 2,937 | 735 | 898 |
| L3 `eo-postgis-analytics/views-and-closed-sets.md` | 3,766 | 942 | 1,173 |
| L3 `eo-voice-briefing/eo-spoken-glossary.md` | 1,750 | 438 | 515 |
| **L1 + L2 + L3, everything** | 29,646 | **7,412** | **8,578** |

The estimate is stable and needs no network, so tests can use it. It is low for this text: Gemini counts 16% more
tokens for the whole set.

### Before and after

| | Before the skills (commit `c41361b`) | Now |
|---|---|---|
| System prompt | 6,199 characters, 1,530 tokens | 4,523 characters, 1,062 tokens, index included |
| Guidance the agent can reach | what fitted in those 1,530 tokens | 8,578 tokens on demand |

Tokens by Gemini's `count_tokens`, both measured again on 2026-12-26. Two costs do not show in that table:

- **The skill tools are not free.** Every request also carries the tool declarations: 1,891 tokens for the seven
  action tools, 2,117 with the two skill tools.
- **A loaded skill costs a model round.** The model asks, reads, then acts. That is why a clear launch is told to
  skip the skills, and why rounds that only read skills have a cap of their own (below).

## The four skills

They live in `backend/eo_brain/skills/`.

| Skill | The model loads it to | References |
|---|---|---|
| `eo-analysis-launch` | Read a period or a place that is not plain: calendar dates against `days_back`, a month with no year, a descriptor such as "vallata", candidate places | `algorithms.md`, `temporal-geocoding.md` |
| `eo-coverage-diagnostics` | Explain why a map is partial or patchy, only from what the tools return | `scenes-and-radiometry.md` |
| `eo-postgis-analytics` | Answer with stored figures: choose the query, state the threshold, keep zone counts apart from class areas, tell NULL from zero | `metric-disambiguation.md`, `views-and-closed-sets.md` |
| `eo-voice-briefing` | Word a reply for listening: one or two sentences, no markdown, figures rounded for speech | `eo-spoken-glossary.md` |

What stays in the core prompt is what every request needs: eight numbered rules (`CORE_RULES` in
`eo_brain/agent/brain.py`), the five analyses, and the index. A rule moves to a skill only when a request can be
answered correctly without it.

### In the loop

- A request may take 7 model rounds, of which at most 5 may call an action tool. A round that only reads skills
  does not count towards the 5.
- The reply lists the skills it read (`skills_loaded`), and the web app shows them in the Agent Inspector as `L2`
  and `L3` badges. The chat stream sends a `skill` event as each one is read.
- The evals score the first **action** call, not the skill read before it. Six cases also require a given skill to
  be read, or none. In the live run of 2026-12-26 on `gemini-3.6-flash` those six passed, and skills were read in 51
  of the 167 tool cases (see [Model-quality results](evals-and-limitations.md#model-quality-results)).

### What code guarantees, and what it does not

- `read_skill_reference` returns only regular files inside the skill's own `references/` folder: no `..`, no
  absolute path, no symlink out, at most 64 KiB.
- A malformed skill stops the registry when it is built: no frontmatter, a name that differs from its folder, a
  description missing or over 1,024 characters.
- **Whether the model loads the right skill, and follows it, is the model's choice.** The skills hold guidance. The
  limits that must hold are in code (see [The deterministic boundary](architecture.md#the-deterministic-boundary)).

## One set of folders, three consumers

No consumer has its own copy of the text.

| Consumer | How it reads the folders | Where |
|---|---|---|
| **The chat's own loop** | L1 in the prompt, L2 and L3 through `load_skill` and `read_skill_reference` | `eo_brain/agent/skills.py`, `brain.py` |
| **Any MCP client** | Resources: `resources/list` gives the ten documents, `resources/read` returns one | `eo_brain/mcp/server.py` |
| **Google ADK** | `SkillToolset` over `load_skill_from_dir`, with the tools `list_skills`, `load_skill` and `load_skill_resource` | `enterprise/adk_agent/agent.py` |

**As MCP resources.** `skill://eo-brain/<skill>` is a `SKILL.md`, frontmatter included;
`skill://eo-brain/<skill>/<file>` is a reference. An external agent such as Claude Code reads the guidance the chat
model gets ([a recorded exchange](mcp-demo.md#5-read-the-skills-as-mcp-resources)). The endpoint's `instructions` also
carry the `## Key rules` of two skills word for word, for clients that never read a resource.

**In Google ADK.** The agent loads the same folders:

```python
SkillToolset(skills=[load_skill_from_dir(p) for p in skill_dirs()], tool_filter=list(SKILL_TOOLS))
```

It was built and its toolsets were listed in a container, but it has not held a conversation with a real model. What
was checked and what was not is in [enterprise/adk_agent/README.md](../enterprise/adk_agent/README.md).

## The data agent's guide is separate, on purpose

`backend/eo_brain/data_skills/eo-sql-answers/SKILL.md` uses the same file format and does a different job. It
belongs to the SQL sub-agent behind `query_database`, which has its own prompt and never sees the conversation.

| | `skills/` | `data_skills/eo-sql-answers/` |
|---|---|---|
| Reader | The orchestrator, MCP clients, ADK | The data agent only |
| Loaded | On demand, level by level | Always: its body is part of the data agent's prompt on every question |
| Content | Which tool, which arguments, how to state a figure | How a question becomes one final query: the shape of the answer, the view that holds each measure, what users' words mean as filters, query patterns |
| Size | 731 characters always, the rest on demand | 6,486 characters, 1,858 Gemini tokens, every time |
| Served over MCP | Yes, as resources | No |

Three reasons to keep them apart:

- **Isolation.** The orchestrator never writes SQL and is told to pass questions in words. A guide to the views in its
  index would invite it to do the other agent's job.
- **Nothing to choose.** Every question the data agent gets is a question for SQL, so loading on demand would only add a
  round.
- **A different interface.** The MCP endpoint takes questions in words. The query patterns are an internal detail of
  the agent that answers them.

The gate, the review and the database role behind that agent are in
[Architecture](architecture.md#the-data-agent-and-its-isolation-model).

## Adding or changing a skill

1. Create `backend/eo_brain/skills/<name>/SKILL.md`: YAML frontmatter with `name` (lowercase letters, digits and
   hyphens, equal to the folder) and `description` (it is the L1 line, so it says when to load the skill).
2. Put the rules that external agents need under `## Key rules`, one bullet each.
3. Move worked cases and exact values to `references/*.md`, and name them in the body.
4. Run `python -m pytest -q tests/test_skills.py` from `backend/`, then the scripted `tools` suite.
5. Run the suites live again. The figures in [Model-quality results](evals-and-limitations.md#model-quality-results)
   belong to the exact tree they were measured on, skills included.
