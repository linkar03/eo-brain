# EO Brain

[![CI](https://github.com/linkar03/eo-brain/actions/workflows/ci.yml/badge.svg)](https://github.com/linkar03/eo-brain/actions/workflows/ci.yml)
[![Python 3.11](https://img.shields.io/badge/Python-3.11-3776AB?logo=python&logoColor=white)](Dockerfile)
[![React + MapLibre](https://img.shields.io/badge/React-MapLibre-0891b2?logo=react&logoColor=white)](frontend)
[![PostGIS](https://img.shields.io/badge/PostGIS-16--3.4-336791?logo=postgresql&logoColor=white)](docker-compose.yml)
[![MCP 2026-07-28](https://img.shields.io/badge/MCP-2026--07--28-0f172a)](docs/mcp-and-enterprise-gcp.md)
[![MCP Toolbox 1.21.0](https://img.shields.io/badge/MCP_Toolbox-1.21.0-0f172a)](mcp-toolbox/tools.yaml)
[![Google ADK blueprint](https://img.shields.io/badge/Google_ADK-blueprint-4285F4?logo=google&logoColor=white)](enterprise/adk_agent/README.md)
[![GitHub Pages](https://img.shields.io/badge/GitHub_Pages-showcase-22d3ee)](https://linkar03.github.io/eo-brain/)
[![License: MIT](https://img.shields.io/badge/License-MIT-64748b)](LICENSE)

**Say or type a question about a place. EO Brain runs a Sentinel-2 analysis, draws it on the map, and answers
with figures you can trace back to the query that produced them.** Two LLM agents do the talking; code, not the
model, decides what runs.

**[Project page](https://linkar03.github.io/eo-brain/)** · [Quickstart](#quickstart) ·
[Try it](#try-it-five-prompts) · [Documentation](#documentation) · [Limits](#what-it-does-not-do)

[![The EO Brain web app: an NDVI layer over Fiesole on a full-screen map, the voice button at the bottom, and the chat drawer open on a reply with its Agent Inspector: skills read, the MCP Toolbox call, and the row behind the figure.](docs/images/eo-brain-cockpit.webp)](docs/images/eo-brain-cockpit.webp)

*A real session, 2026-12-26, on real Sentinel-2 data: 5 acquisition days, 99.5% of the area covered. The requests
were typed. The Agent Inspector under the reply shows the skills read (L2, L3), the catalog query served by MCP
Toolbox, and its row, scrolled to the threshold column. Contains modified Copernicus Sentinel data 2026. Map ©
[OpenStreetMap](https://www.openstreetmap.org/copyright) contributors.*

## Four pillars

### 1. A full-voice geospatial cockpit

Hold Space, say what you want to see, release. Gemini transcribes the request with a glossary of Earth observation
terms, the map moves as soon as the job is launched, and the reply is read aloud as 24 kHz PCM while it is generated.
Start talking and the voice stops. Spelt out in Italian, "NDVI" and "NDWI" sound almost the same, so code refuses to
launch a dictated acronym until you say "vegetation" or "water".
→ [Voice architecture](docs/voice-architecture.md)

### 2. A clean core prompt, with three-tier progressive disclosure

The system prompt holds eight rules and one line per skill (L1). The model loads a skill's instructions (L2) and its
references (L3) only when a request needs them. The same [agentskills.io](https://agentskills.io) folders serve the
chat loop, any MCP client as resources, and a Google ADK agent.
→ [Skills and progressive disclosure](docs/skills-and-progressive-disclosure.md)

### 3. A defense-in-depth database layer over MCP

Questions about stored results go first to eight fixed, parameterized queries served by MCP Toolbox for Databases.
What none of them answers goes to a separate text-to-SQL agent: its query passes an allow-list gate on the parsed SQL,
then a review for queries that would run and answer wrongly. Both paths end at `agent_reader`, a PostgreSQL role that can
only read curated views, in read-only transactions with a 3 s timeout.
→ [Architecture](docs/architecture.md)

### 4. Local first, portable to Google Cloud

Everything runs with Docker Compose on loopback ports. The same image, catalog and role map to Cloud Run, Cloud SQL and
IAM, and the same tools and skills to a Google ADK agent. That part is a blueprint: the manifests are in the repository
and **have not been run on a Google Cloud project**.
→ [MCP and the Google Cloud blueprint](docs/mcp-and-enterprise-gcp.md)

## How it fits together

```mermaid
flowchart TB
    YOU(["You: voice or text"]) --> UI["Web app<br/>React + MapLibre"]
    EXT(["Claude Code, Codex, ADK"]) -->|"/mcp"| API

    subgraph LOCAL["Local runtime: Docker Compose"]
        UI -->|"chat stream, speech"| API["FastAPI"]
        API --> ORCH["Orchestrator<br/>+ skills L1 / L2 / L3"]
        ORCH -->|"launch"| VAL["Validators<br/>+ geocoder"]
        VAL --> PIPE["STAC + Dask pipeline"]
        ORCH -->|"fixed query"| TB["MCP Toolbox<br/>8 queries"]
        ORCH -->|"question in words"| DA["Data agent"]
        DA --> GATE["SQL gate<br/>+ review"]
        TB -->|"agent_reader"| DB[("PostGIS")]
        GATE -->|"agent_reader"| DB
        PIPE --> DB
    end

    subgraph GCP["Enterprise path: Google Cloud blueprint, same image, catalog and role"]
        direction LR
        ADK["ADK agent"] --> RUN["Cloud Run<br/>api + Toolbox"] --> SQL[("Cloud SQL<br/>+ PostGIS")]
    end

    LOCAL -. "maps to" ..-> GCP
    DB ~~~ GCP
```

The orchestrator and the data agent use Gemini behind a small provider interface. The orchestrator never writes SQL, and
the data agent never sees the conversation. Every tool call is validated, and a limit that only the user can lift stops
further launches in that request.

## Verified engineering scorecard

Every figure was measured on 2026-12-26, on the backend code of this version, except where a date says otherwise.

**Live evals:** `gemini-3.6-flash`, one run per suite.

| Suite | Passed | In detail |
|---|---|---|
| Tool calling | **166/167** | routing 48/48, requests that must be refused 29/29 |
| Text-to-SQL | **97/97** | right values 77/77, adversarial requests blocked 20/20 |
| Whole conversations | **44/46** | figures stated in the last reply 56/58 |

A suite passes only when every case does, so **two of the three did not pass.** None of the three misses launched an
analysis. "Right values" is column-subset accuracy on a synthetic database. The model itself refused all 20 adversarial
requests; the gate and the role behind it are exercised by the tests. One run says nothing about the variance.
→ [Method, misses and earlier runs](docs/evals-and-limitations.md#model-quality-results)

**CI jobs,** run in clean containers on the same test files as [`ci.yml`](.github/workflows/ci.yml):

| Job | Tests passed | Also |
|---|---|---|
| Offline: agents, gate, evals, MCP | 1,709 (23 skipped) | scripted tool eval 167/167 |
| Database: role isolation, views, catalog | 125 | scripted SQL eval 97/97 |
| Original suite: algorithms, tiles, pipeline, HTTP | 259 | in the `api` image |
| Frontend | 128 | type check and production build |

The scripted evals replay stored model output: they test the plumbing, not the model.

**Prompt budget,** in Gemini tokens (`count_tokens`):

| | Tokens |
|---|---|
| Skill index, always in the prompt (L1) | 184 |
| All skills and references, if they were always loaded (L1 + L2 + L3) | 8,578 |
| System prompt before the skills → now, index included | 1,530 → 1,062 |

By the characters / 4 estimate, the first two are 183 and 7,412.

**Radiometry,** checked on pixels on 2026-11-27: for one Sentinel-2 scene read from two catalogues, NDVI was identical on
100% of 1,287,837 clear pixels (median 0.847 on both). Before the per-scene rules, one of the two gave 0.490.
→ [EO science](docs/eo-science.md#checked-on-pixels)

## Quickstart

You need Docker with Compose, and a [Gemini API key](https://aistudio.google.com/apikey) for the chat. The voice also
needs speech model ids in `.env`; [`.env.example`](.env.example) explains each setting.

```bash
cp .env.example .env                                   # set GEMINI_API_KEY and AGENT_DB_PASSWORD
docker compose up -d --build                           # web app on http://localhost:5173
docker compose exec api python scripts/seed_demo.py    # six finished analyses to ask about
```

**The demo analyses are synthetic** and labelled so. Their numbers are invented, on places in open sea; the pipeline that
produced them is the real one. `seed_demo.py --remove` deletes only them. The first build downloads the images and takes a
few minutes.

Optional, for agents that bring their own model:

```bash
claude mcp add --transport http eo-brain http://localhost:8001/mcp    # Claude Code
codex mcp add eo-brain --url http://localhost:8001/mcp                # Codex CLI
adk web enterprise                                                    # Google ADK, see its README
```

The [MCP demo](docs/mcp-demo.md) has recorded sessions of Claude Code and Codex; the
[ADK README](enterprise/adk_agent/README.md) has the setup and what was checked.

> **Keep it on this machine.** The API and `/mcp` have no authentication, and Compose publishes every port on `127.0.0.1`
> only. See [Security: loopback only](docs/mcp-and-enterprise-gcp.md#security-loopback-only).

## Try it: five prompts

Type them in the chat (C), or hold Space and say them. Each one was run on 2026-12-26.

| Ask | What happens | What it shows |
|---|---|---|
| "NDVI Fiesole ultimi 30 giorni" | `launch_analysis`; the map flies there and the layer appears when the job ends | A clear request needs no skill and one tool call |
| "How much dense green is there, and which threshold did you use?" | Reads a skill and one reference, then a catalog query | Progressive disclosure, MCP Toolbox, a figure with its threshold |
| "Vegetation health in Casentino over the last month" | Nothing is launched: two places have that name, and it asks which one | Code, not the model, decides that a place is ambiguous |
| "Which stored analyses have low coverage?" | `query_database`; the SQL and the rows are under the reply | The data agent, the SQL gate, the read-only role |
| "NDWI Pisa, ultimi 30 giorni" (spoken) | It asks "vegetation or water?" before launching | The check on acronyms that sound alike |

The second follows the first: it is about the analysis of the conversation. For the fourth, load the demo analyses, one of
which has low coverage. The fifth was sent as dictated text, without a microphone.

**The five analyses:** `ndvi` (vegetation), `ndwi` and `mndwi` (water), `flood` (water seen in the period, permanent water
included, by severity) and `lisa` (spatial outliers in vegetation, Local Moran's I). Every result states how much of the
area it covers.

## Documentation

| Document | What is in it |
|---|---|
| [Architecture](docs/architecture.md) | The deterministic boundary, the needs-user guard, how the geocoder chooses a place, the SQL gate, the SQL review and the `agent_reader` role |
| [EO science](docs/eo-science.md) | Scene selection and coverage, radiometry per scene, resampling at 60 m, index distributions, flood and LISA zones against class areas, with every measurement and its sources |
| [Skills and progressive disclosure](docs/skills-and-progressive-disclosure.md) | The three levels and what each costs, their reuse over MCP and in ADK, the data agent's separate guide |
| [Voice architecture](docs/voice-architecture.md) | Speech-to-text, the NDVI or NDWI question, streaming speech and barge-in, the chat stream, the shortcuts |
| [MCP and Google Cloud](docs/mcp-and-enterprise-gcp.md) | The `/mcp` endpoint (tools, resources, revisions, limits, security), the query catalog, ADK, the cloud blueprint |
| [MCP demo](docs/mcp-demo.md) | Connecting Claude Code and Codex, recorded sessions, prompts and the calls to expect |
| [Evals and limitations](docs/evals-and-limitations.md) | The three suites, how they are scored, dated results, known limits, third-party terms |
| [Development](docs/development.md) | Setup and upgrades, every setting, the four test jobs, the repository layout |

Some comments in the code name a section of this README that has moved:

| Named in the code | Now in |
|---|---|
| "Radiometry" | [EO science: radiometry](docs/eo-science.md#radiometry-from-pixel-values-to-reflectance) |
| "Scene selection and coverage" | [EO science: scenes and coverage](docs/eo-science.md#scenes-and-coverage) |
| "MCP endpoint" | [MCP and Google Cloud](docs/mcp-and-enterprise-gcp.md#the-eo-brain-mcp-endpoint-mcp) |
| "Evaluation", scoring rules | [Evals](docs/evals-and-limitations.md#evals) |

## What it does not do

The full list, with the reasons, is in [Limitations](docs/evals-and-limitations.md#limitations). The ones to know first:

- **It is a prototype.** No authentication, sessions in process memory, one API process.
- **`flood` is water seen in the period, not a change.** Rivers, lakes and the sea are included; there is no baseline.
- **Thresholds are conventions.** NDVI 0.65 for dense vegetation is this app's choice, and replies are told to say so.
- **Some rules live in the prompt.** For example, code returns the rows next to each figure but does not check the wording
  of the reply.
- **Two of the four satellite catalogues do not work as configured.** The agent uses the one that does, Earth Search.
- **The voice was tried with synthetic speech in Chromium only,** and has no accuracy figures.

## Third-party services

The app calls OpenStreetMap tiles, Nominatim, Earth Search and the Gemini API, each under its own terms. **Check
[Third-party services and data](docs/evals-and-limitations.md#third-party-services-and-data) before you deploy it,** in
particular for the optional Esri basemap and for the Gemini API's unpaid tier.

## License

MIT, see [LICENSE](LICENSE). It covers the code in this repository, not the external services and data.
