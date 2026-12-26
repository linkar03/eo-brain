# Development: setup, configuration, tests, layout

[README](../README.md) · [Architecture](architecture.md) · [EO science](eo-science.md) · [Skills](skills-and-progressive-disclosure.md) · [Voice](voice-architecture.md) · [MCP and Google Cloud](mcp-and-enterprise-gcp.md) · [MCP demo](mcp-demo.md) · [Evals and limitations](evals-and-limitations.md) · **Development**

## Setup with Docker Compose

```bash
cp .env.example .env          # set GEMINI_API_KEY; change AGENT_DB_PASSWORD
docker compose up --build
```

- Frontend: <http://localhost:5173>
- API: <http://localhost:8001>, with OpenAPI docs at `/docs`
- MCP endpoint for Claude Code or Codex: `http://localhost:8001/mcp` (see [MCP endpoint](mcp-and-enterprise-gcp.md#the-eo-brain-mcp-endpoint-mcp))
- MCP Toolbox for Databases, the eight catalog queries: `http://localhost:5000/mcp` (see [MCP and Google Cloud](mcp-and-enterprise-gcp.md))
- PostGIS: `localhost:5433`

A new database has no analyses. To try the history, the catalog and the questions about stored results at once, add six finished ones:

```bash
docker compose exec api python scripts/seed_demo.py            # about 10 seconds; safe to repeat
docker compose exec api python scripts/seed_demo.py --remove
```

**Their numbers are invented.** The places are called "Demo Valley (synthetic data)" and "Demo Lake (synthetic data)" and lie in open sea between Corsica and Tuscany. The scenes are generated; the analysis that runs on them is the real one, so coverage, value intervals, class areas, zones and map layers have the same form as those of a real job. The script changes only its own six rows.

All these ports are published on `127.0.0.1` only: the API has no authentication and the database superuser is `postgres`/`postgres`.

The database init scripts (`schema.sql`, `schema_vectors.sql`, `agent_views.sql`, `agent_role.sql`, and `agent_role_password.sh` to set the role password from `AGENT_DB_PASSWORD`) run **only on an empty data volume**. To add the data agent to an existing volume, or to bring one up to date (the tables `index_value_bins` and `severity_class_areas`, the unique key on `jobs (id, algorithm)` that the second one references, and the views `agent.index_value_distribution` and `agent.severity_areas` were added later), apply the scripts by hand, in this order; they are idempotent, and they keep the rows already stored. The same holds after a change to the view comments in `agent_views.sql`: the data agent's prompt is built from the comments stored in the database, read once per API process, so apply the file and restart the API:

```bash
docker compose exec -T db psql -U postgres -d eo_brain < backend/eo_brain/db/schema_vectors.sql
docker compose exec -T db psql -U postgres -d eo_brain < backend/eo_brain/db/agent_views.sql
docker compose exec -T db psql -U postgres -d eo_brain < backend/eo_brain/db/agent_role.sql
docker compose exec db psql -U postgres -d eo_brain -c "ALTER ROLE agent_reader PASSWORD '<your AGENT_DB_PASSWORD>'"
```

Without `GEMINI_API_KEY` the chat answers that the agent is not configured. The map and manual analyses still work. Without `AGENT_DATABASE_URL`, the `query_database` tool reports that it is not configured. When the `toolbox` service is stopped, `run_catalog_query` runs the same queries in the api on `AGENT_DATABASE_URL`.

## Configuration

| Variable | Used by | Meaning |
|---|---|---|
| `GEMINI_API_KEY` | api | Enables the agents. |
| `GEMINI_MODEL` | api | Primary model id. Empty means the default in `providers/gemini.py`. |
| `GEMINI_FALLBACK_MODELS` | api | Comma-separated fallback chain, tried in order. |
| `GEMINI_STT_MODEL`, `GEMINI_STT_FALLBACK_MODEL` | api | Speech-to-text models of `/api/transcribe`. No default: empty means off. `gemini-4-*` is ignored. |
| `GEMINI_TTS_MODEL`, `GEMINI_TTS_FALLBACK_MODEL` | api | Text-to-speech models of `/api/tts`. No default: empty means off. |
| `GEMINI_TTS_VOICE` | api | Default voice, `Charon` or `Aoede` (default `Charon`). |
| `AGENT_DB_PASSWORD` | db init, api | Password of `agent_reader`. |
| `AGENT_DATABASE_URL` | api | The data agent's own connection, as `agent_reader`, also used by `run_catalog_query` when Toolbox is down. compose builds it for you. |
| `MCP_TOOLBOX_URL` | api | MCP Toolbox for Databases (`run_catalog_query`); compose sets `http://toolbox:5000`. Unset: the catalog queries run in the api only. |
| `MCP_TOOLBOX_TOOLSET`, `MCP_TOOLBOX_AUTH` | api | Serve one Toolbox toolset (`eo-readonly-analytics`); `id_token` sends a Google ID token (Toolbox behind Cloud Run IAM). |
| `MCP_TOOLBOX_IMAGE`, `MCP_TOOLBOX_PORT` | compose | The Toolbox image (default `toolbox:1.21.0`) and host port (default 5000). |
| `DATABASE_URL` | api | The app's connection, used for jobs and results. Default `postgresql://postgres:postgres@localhost:5432/eo_brain`. |
| `DB_POOL_MIN`, `DB_POOL_MAX` | api | Size of the app's connection pool (default 2 and 20). |
| `STAC_PROVIDER` | api | Provider for `/analyze` requests that name none (default `element84-s2`). The agent always uses `element84-s2`. |
| `MAX_AREA_KM2` | api | Largest bounding box `/analyze` accepts (default 50000); a larger one gets HTTP 422 before any job is created. The agent checks its own fixed 50,000 km² limit (`validators.py`) and schedules its jobs through the same request model, so a lower value here makes larger agent jobs fail at scheduling. The sidebar has its own 2,500 km² limit (`Sidebar.tsx`). |
| `ANALYSIS_TIMEOUT_SEC` | api | Time limit of one analysis (default 600). |
| `API_BASE_URL` | api | Public URL of the API, used in the tile and vector-tile URLs it returns (default `http://localhost:8000`; compose sets `http://localhost:8001`). |
| `OUTPUT_DIR` | api | Where the COGs are written (default `./output`). |
| `WEB_APP_URL` | api | Base of the `view_url` that the MCP tools return (default `http://localhost:5173`, where compose publishes the frontend; compose does not set it). |
| `VITE_API_URL` | frontend | URL the browser uses to call the API (`src/api/config.ts`; default `http://localhost:8001`, the port compose publishes). Read when the Vite dev server starts or at build time. |
| `TEST_DATABASE_URL` | tests, evals | Superuser URL to a **throwaway** PostGIS server. It enables the DB tests and the SQL eval. |

The default model ids were checked against Google's model and deprecation pages on 2026-11-26:

- <https://aistudio.google.com/docs/models>
- <https://aistudio.google.com/docs/deprecations>

Override them through the environment rather than editing code.

## Tests

The backend commands run from `backend/`. The offline and DB-backed tests need only `requirements-ci.txt`; the original suite and the full stack need `requirements.txt`. The frontend tests are [at the end](#frontend-tests).

### Offline tests

These need no network, no database and no LLM. They cover:

- validators, sessions and the Gemini provider mapping; for calendar dates, every rule, its kind and the order of the checks (formats, a day that does not exist, a span of exactly 365 days and of 366, a leap year, a single day, a period ending today);
- the geocoder, on Nominatim responses recorded on 2026-11-27 (`evals/fixtures/nominatim_recorded.json`) and synthetic ones: the four Casentino phrasings, a city with and without its country, a lake, a river, a misspelling, the candidate rules, the ambiguity threshold, the kind question, retries and their bound, the request parameters, the throttle and the cache;
- the orchestrator loop with a fake model: dispatch, unknown tool, tool errors relayed, the round cap, rate-limit fallback, sanitisation, and the rerun session path (on the stored box, with no lookup); the place question, its one-time note and the answer pinned to the chosen candidate; the per-request lookup bound; the coverage facts `get_job_status` returns and the prompt rule on explanations; calendar periods: the job's window, one clock reading per request and the date the model is told, the period kept across a place question, and the sentence code appends when the reply lacks the dates (including a replay of the live Fiesole failure);
- scene selection and coverage (`tests/test_scenes.py`): candidates, same-day fusion as the loader does it, the greedy pick and its budgets, the coverage figures and messages, and that the synthetic seed's messages are the ones the code writes;
- radiometry (`tests/test_radiometry.py`), on item metadata copied from real items and synthetic DNs of known reflectance:
  - the exact NDVI for each rule, Landsat included, and NDWI, MNDWI and `flood` through the same conversion;
  - a composite that mixes scenes with and without the offset, and one scene from both providers;
  - the double-subtraction trap (the assets say offset −0.1, the flag says it was removed);
  - nodata masked before scaling, and cloud-masked float bands converted like integers;
  - non-positive reflectance;
  - the scenes whose rule cannot be determined, and the processing-baseline parsing;
  - the time slices of a mixed-rule day, the `radiometry` block and the refusal message;
- the index value intervals (`tests/test_distribution.py`): known values in known intervals, the edges (a float32 0.65, exactly 1, values outside [-1, 1]), NaN and pixels outside the box left out, an empty input, the pixel count equal to the coverage's `covered_px` (and refused when it is not), the area from the grid spacing, threshold sums equal to a direct count, and that the synthetic seed's intervals add up to its coverage blocks;
- the class areas of `flood` and `lisa` (`tests/test_severity_areas.py`): the classes of each algorithm, counts over the covered pixels only (NaN and outside the box left out), empty classes kept, counting in chunks, the pixel count equal to `covered_px` (and refused when it is not), the refusals (unknown severity or quadrant, a LISA severity on a cluster quadrant, a missing or extra quadrant layer, a bad pixel area, misaligned layers), the LISA algorithm producing only the classes recorded, and that the synthetic seed's class rows add up to its coverage and zone blocks;
- the needs-user guard, which covers:
  - the live sequence "rejected at 730, retried at 365" and both calls in one model round;
  - a rerun after a block, and an invented place after "no previous area";
  - a calendar period in the future, too long, or with no start, retried as `days_back` or with other dates, in a later round and in the same one;
  - counter-cases where a model-fixable rejection (dates included) is followed by a corrected retry that does create the job;
  - the block lasting one request only;
- the kind of every validator rejection;
- the SQL gate: over 200 accept and reject cases, including CTE-scope, quoting and lexer tricks, and the threshold queries over `agent.index_value_distribution` (still rejected: the table behind it, an unqualified name, casts to text, a missing `LIMIT`);
- the data-agent loop, the prompt rules on thresholds (both agents), those on zone counts, class areas and flood water (both agents), and those that keep a zone count and a class area apart (both agents, the two prompts using the same column names, and the comment texts of `agent_views.sql`, read from the file);
- the eval scorers, including how provider failures, the daily-quota stop and exit codes are handled;
- the MCP protocol (`tests/test_mcp_server.py`), driven directly with no HTTP framework, on the eval stubs (in-memory jobs, the recorded geocoder, a fixed clock) and the scripted data-agent executor:
  - the handshake for every earlier revision and for an unknown one;
  - `server/discover` and the 2026-07-28 checks: unsupported version, each header mismatch, the base64 form of `Mcp-Name`, missing client capabilities, the removed `ping`;
  - `tools/list` against `TOOL_SPECS` in both eras, with `TOOL_SPECS` left unchanged;
  - launches with their `view_url` and the jobs to schedule; validator rejections, unknown and missing arguments as `isError`; an unknown tool;
  - the place question answered in a later call, the rerun and the status through the conversation in both eras, an unknown `conversation_id`, a failed job;
  - `query_database` not configured, answered through the data agent and the gate, and refused;
  - the rate limits; parse errors, invalid requests and params, client responses, batches, content types, `Accept`, body size, `GET`, `DELETE`, `subscriptions/listen`;
  - sessions: expiry, the cap, the protocol-version header in a session;
  - the `Origin` and `Host` rules;
  - the instructions: their length, and their rules being the orchestrator's own (core rules and skill key rules);
  - the skills as resources, in both eras (`tests/test_skills.py`);
- the analytics catalog (`tests/test_toolbox_client.py`): the rules of `mcp-toolbox/tools.yaml` (read-only annotations, agent views only, no geometry out, every `LIMIT` a parameter capped at 100), the chat tool spec against it, argument checks, the MCP client against a stand-in Toolbox over HTTP (headers, errors, SSE, timeouts, the availability cache, ID tokens), the fallback to the in-process executor, `run_catalog_query` and `load_existing_analysis` in the chat and over `/mcp`;
- the enterprise pack (`tests/test_adk_structure.py`), read as source without `google-adk`: what `enterprise/adk_agent/agent.py` exports and wires, the skill folders it loads, the callbacks' parameter names, and the Cloud Run manifests in `deploy/gcp/`;
- the question NDVI or NDWI (`tests/test_index_choice.py`): which dictated requests are asked, what counts as an answer, place names that contain the words, the answer that keeps place and period, typed text and `/mcp` never asked;
- the voice endpoints without HTTP, on a stand-in for the Gemini client:
  - speech-to-text (`tests/test_stt.py`): the prompt and its glossary, the audio types and the size cap, the fallback and the 10-minute cooldown after a 429, `gemini-4-*` refused, silence giving an empty text, a transcript in another alphabet passed to the next model, the spelling of the acronyms and the ordinary words that must not change;
  - text-to-speech (`tests/test_tts.py`): chunks in order, a WAV header removed, the first-chunk rule, the cache, a stream the client abandons;
  - the chat stream and the status (`tests/test_chat_stream.py`): the events of a request and their order, an event delivered while the agent is still working, a job started once and even when the client has gone, each state of `/api/status`.

```bash
python -m pytest -q tests/test_agent_*.py tests/test_evals.py \
    tests/test_sql_gate.py tests/test_sql_review.py tests/test_data_agent.py tests/test_sql_evals.py tests/test_eval_completeness.py \
    tests/test_result_rows.py tests/test_answer_suite.py \
    tests/test_scenes.py tests/test_radiometry.py tests/test_distribution.py tests/test_severity_areas.py \
    tests/test_mcp_server.py tests/test_skills.py \
    tests/test_toolbox_client.py tests/test_adk_structure.py tests/test_db_toolbox_sql.py \
    tests/test_stt.py tests/test_tts.py tests/test_chat_stream.py tests/test_index_choice.py
```

One test in `tests/test_scenes.py` and one in `tests/test_distribution.py` need pyproj (in `requirements.txt`) and are skipped without it; the original suite below runs them.

### DB-backed tests

These are marked `db` and skipped unless `TEST_DATABASE_URL` is set. Each run creates a scratch database, applies the same SQL files compose applies, loads a **synthetic** seed (`evals/fixtures/synthetic_seed.sql`), and drops the database afterwards. Use a throwaway server: the role `agent_reader` is cluster-wide, and its password is reset. They cover:

- role isolation;
- the executor;
- the data agent end to end;
- the scripted SQL suite;
- one case of the `answers` suite, end to end with a scripted model;
- the `Values:` lists in the view comments (`tests/test_db_view_values.py`), the coverage columns read back from the seeded results, and the thresholds their comments state (80% coverage, 95% cloud, the 50,000-zone limit, NDVI 0.3 for vegetation, the flood water-index thresholds) against the Python constants;
- the index value distribution (`tests/test_db_index_distribution.py`): threshold, range and share queries on the seeded intervals (the 0.64 / 0.65 and -0.01 / 0.00 edges included), shares that stay relative to the whole analysis under a filter, `value_mean` / `value_min` / `value_max` read from the distribution block and not from `result.summary`, interval pixel counts equal to `covered_px`, the table's checks, the cascade on job deletion, `agent_reader` reading the view but not the table, and `JobRepository.complete` writing, replacing and (on a bad row) skipping the intervals without failing the job;
- the class areas (`tests/test_db_severity_areas.py`): the rows of `agent.severity_areas` and their areas and shares on the seed, shares adding up to 100, NULL for an analysis with no recorded areas and 0 for an empty class, the zone-size columns of `agent.analyses`, zones plus small patches equal to the class area, LISA zones with an outlier quadrant, `agent_reader` reading the view but not the table, the cascade, the table's checks and foreign key, `JobRepository.complete` writing, replacing and (on a bad row) skipping the classes without failing the job; and the upgrade: a database built with the SQL files of commit a27bebf (`tests/fixtures/db_a27bebf/`), holding rows, brought up to date with the current files run twice, keeps every row, reads its old analyses as "not available", and ends with the same agent views, columns, comments and grants as a fresh database;
- the analytics catalog (`tests/test_db_toolbox_sql.py`): the eight statements of `mcp-toolbox/tools.yaml` run as `agent_reader` with driver-bound values, only scalar columns out, the seed's known answers, 0 apart from NULL, the `LIMIT` cap; and, without a database, `deploy/gcp/tools.cloudsql.yaml` holding exactly the same tools.

```bash
docker run --rm -d --name eo-brain-test-db -e POSTGRES_PASSWORD=postgres \
    -p 127.0.0.1:55432:5432 postgis/postgis:16-3.4
# wait for the final server (the image restarts PostgreSQL once after its init scripts)
until docker exec eo-brain-test-db pg_isready -q -h 127.0.0.1 -U postgres; do sleep 1; done
export TEST_DATABASE_URL=postgresql://postgres:postgres@127.0.0.1:55432/postgres
python -m pytest -q -m db tests/test_db_agent.py tests/test_sql_evals.py tests/test_db_view_values.py \
    tests/test_db_index_distribution.py tests/test_db_severity_areas.py tests/test_db_toolbox_sql.py \
    tests/test_answer_suite.py
docker stop eo-brain-test-db
```

Name the files: a bare `python -m pytest -m db` also imports the original test modules, which fail to import without the full `requirements.txt`.

### Original test suite

The original tests, plus the tile-server tests, need the full `requirements.txt` (rasterio, rio-tiler, FastAPI, pystac-client, odc-stac). They cover:

- the LISA, flood and index algorithms, including lazy (Dask) execution and chunk boundaries;
- API request validation, including the area limit and job lookups, with the database stubbed;
- the data-cube types (bounding box, time range, load configuration), the providers' cloud masks and radiometry rules, and how `load_items` groups scenes by day and rule and labels each slice (odc-stac replaced by a stand-in), with nothing fetched;
- raster vectorisation, including zones of one class (a LISA patch of both quadrants split in two), the area mask, the minimum size kept exactly, the limit reported, the zone statistics, and the refusal of a LISA raster without quadrants;
- the tile server (`tests/test_tiles.py`), against small COGs written by the pipeline's own writer into a temp directory:
  - `/info` and `/bounds`;
  - default rendering of tiles and previews: never blank, and identical to the job's `tile_url`;
  - transparent nodata and exact class colours;
- scene selection and coverage again (`tests/test_scenes.py`), now with the pyproj test of the requested-box mask, and the index value intervals again (`tests/test_distribution.py`) with the CRS check;
- the analysis worker (`tests/test_pipeline_distribution.py`): `_run_analysis_sync` end to end for all five algorithms on a synthetic Sentinel-2 cube, with the catalogue, the scene choice, the load, the vectoriser and the job table stubbed. Every algorithm completes; for `ndvi`, `ndwi` and `mndwi` the stored intervals are exactly those of the result layer inside the box and add up to `covered_px`; `flood` and `lisa` store none; a distribution that cannot be computed leaves the job completed;
- the class areas and zones through the same worker (`tests/test_pipeline_severity_areas.py`), with the real vectoriser and only its database write stubbed: the stored classes equal a direct count on the result layers and add up to `covered_px`; the zones equal an independent labelling (`scipy.ndimage.label`) per class inside the box, the smaller patches are the ones counted as left out, and per class zones plus small patches equal the class area; every LISA zone has an HL or LH quadrant (this fails if `api/main.py` stops passing the quadrant layer), flood zones have none; and a class count or a vectorisation that fails leaves the job completed;
- the MCP endpoint on the real app (`tests/test_mcp_http.py`), with the job store and the scheduler stubbed:
  - a foreign `Origin` or `Host` refused before CORS, preflights included, while the other paths keep their CORS policy;
  - a CLI client with no `Origin` served;
  - the body cap, `GET` and `DELETE`, a wrong content type, `/mcp` left out of the OpenAPI schema;
  - a launch in either era scheduled with the request a chat job gets, a rejected launch scheduling nothing, the chat scheduling through the same helper;
  - a server that cannot be built answered with 503;
  - the default server answering without `GEMINI_API_KEY`;
- the voice and streaming endpoints on the real app (`tests/test_voice_http.py`): the four routes, their error statuses, the headers a browser may read, and `POST /api/chat` still accepting the old request;
- the demo seed (`tests/test_seed_demo.py`): the six analyses through the real worker, the same numbers twice, their labels and places, and no other row deleted.

```bash
python -m pytest -q tests/test_algorithms.py tests/test_api.py tests/test_datacube.py tests/test_vectorize.py \
    tests/test_tiles.py tests/test_scenes.py tests/test_distribution.py tests/test_pipeline_distribution.py \
    tests/test_severity_areas.py tests/test_pipeline_severity_areas.py tests/test_mcp_http.py \
    tests/test_voice_http.py tests/test_seed_demo.py
```

They need no network and no database, and CI runs them on Python 3.11 with `requirements.txt` (third job). `tests/test_integration.py` is marked `integration` and calls real STAC APIs; it is not part of that command and is not run in CI.

### Frontend tests

Vitest, in a simulated DOM (happy-dom) with fake timers. The browser's audio and the API are stand-ins (`frontend/src/test/fakes.tsx`): nothing is recorded, transcribed or played. They cover:

- recording (`useSmartVoice`): the short press dropped, the silence, no-speech and maximum-length stops, cancel, a denied permission;
- playback (`useVoiceOutput`): chunks in order, a sample cut between two chunks, stopping;
- the chat stream and the job polling (`useAgentChat`), with the spoken "map ready" sentence;
- the shortcuts, the stored settings, and the API client;
- the voice button, the top bar, the drawers and the history, the inspector and the NDVI / NDWI buttons;
- the text of a reply, never read as HTML, and the `?job=` links.

```bash
cd frontend
npm install
npm test               # vitest run
npx tsc --noEmit
```

CI runs the type check, these tests and `vite build` on Node 24 (fourth job).

## Repository layout

```
backend/
  eo_brain/agent/        orchestrator (brain.py), data agent, SQL gate, SQL review (sql_review.py), executor, rows as the model reads them (result_rows.py), analytics catalog and Toolbox client (toolbox_client.py), providers, validators, geocoder
  eo_brain/skills/       the orchestrator's skills, also MCP resources; eo_brain/data_skills/: the data agent's guide
  eo_brain/algorithms/   NDVI / NDWI / MNDWI / flood / LISA, vectorisation
  eo_brain/api/          FastAPI app, raster tiles, vector tiles, the MCP endpoint (mcp.py: Origin guard, adapter), speech (stt.py, tts.py), the chat stream (chat_stream.py), status.py
  eo_brain/mcp/          the MCP protocol, written by hand: both eras, sessions, tools (server.py); Origin rules, framing (transport.py)
  eo_brain/core/         STAC providers, the Dask data cube, scene selection (scenes.py), coverage (coverage.py), radiometry (radiometry.py), index value intervals (distribution.py), flood and LISA class areas (severity_areas.py)
  eo_brain/db/           schema (jobs, alert polygons, index value intervals, class areas), agent views, agent role, repositories
  evals/                 datasets, runner, scorers, stubs, synthetic seed
  tests/                 offline, DB-backed and original tests (fixtures/db_a27bebf: the SQL files before the class areas, for the upgrade test)
frontend/                React + MapLibre map, chat and voice (src/api: API URL and client; src/hooks: chat stream, recording, playback, shortcuts, settings; src/components/JobLink.tsx: ?job= links)
  Dockerfile             frontend image (Vite dev server)
scripts/                 demo data on synthetic scenes (seed_demo.py); a probe of the Gemini models (check_models.py)
docs/                    the documentation, and the static page for GitHub Pages (index.html, site.css, images/)
mcp-toolbox/tools.yaml   the analytics catalog: eight read-only queries for MCP Toolbox for Databases
deploy/gcp/              the same catalog on Cloud SQL, Cloud Run manifests for Toolbox and the api
enterprise/adk_agent/    the assistant as a Google ADK agent (optional requirements-adk.txt)
.github/workflows/       pages.yml: publishes docs/ on GitHub Pages; ci.yml: offline tests + scripted eval; PostGIS service for DB tests + SQL eval; original suite + tile server; frontend type check, tests, build
Dockerfile               api image (Python 3.11)
docker-compose.yml       db (PostGIS), api, frontend, toolbox (MCP Toolbox for Databases)
requirements.txt         full backend stack; requirements-ci.txt: the subset CI installs
.env.example             settings to copy into .env (git-ignored)
.dockerignore            also frontend/.dockerignore: keep .env, virtualenvs, node_modules out of the images
LICENSE                  MIT
```
