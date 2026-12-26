# Architecture

[README](../README.md) · **Architecture** · [EO science](eo-science.md) · [Skills](skills-and-progressive-disclosure.md) · [Voice](voice-architecture.md) · [MCP and Google Cloud](mcp-and-enterprise-gcp.md) · [MCP demo](mcp-demo.md) · [Evals and limitations](evals-and-limitations.md) · [Development](development.md)

EO Brain has two LLM agents. The orchestrator turns a request into tool calls; the data agent turns a
question about stored results into SQL. Neither runs anything itself: code validates every tool call, checks
every query, executes both and returns structured results. This page covers that boundary, the geocoder, and
how the data agent is isolated from the database.

## What it does

| Algorithm | What it shows |
|---|---|
| `ndvi`  | Vegetation health composite |
| `ndwi`  | Water detection (green / NIR) |
| `mndwi` | Water detection (green / SWIR) |
| `flood` | Flood extent with severity classes (watch / suspect / alert) |
| `lisa`  | Spatial outliers in vegetation (Local Moran's I, HH / LL / HL / LH quadrants). Only vegetated pixels (NDVI ≥ `bio_gate`, default 0.3) enter the statistics and the neighbourhood. |

- **Data sources:** STAC providers `element84-s2` (default, and the only one the agent uses), `element84-landsat`, `copernicus-s2` and `planetary-s2`. `element84-landsat` and `copernicus-s2` do not work as configured (see [Limitations](evals-and-limitations.md#limitations)).
- **Processing:** lazy Dask/xarray pipelines, so large areas do not load into memory at once. Scenes are chosen by what their pixel mask shows over the area, not by their tile-level cloud cover, and every result states how much of the area it covers (see [Scenes and coverage](eo-science.md#scenes-and-coverage)). Pixel values become surface reflectance scene by scene, with a rule declared per provider and recorded in the result (see [Radiometry](eo-science.md#radiometry-from-pixel-values-to-reflectance)).
- **Index values:** for every completed `ndvi`, `ndwi` and `mndwi` analysis, how its values are spread over the covered area is stored in intervals 0.01 wide, so the data agent answers "how much green" or "how much water" as a sum over a threshold (see [Index values](eo-science.md#index-values-how-much-green-how-much-water)).
- **Outputs:** Cloud-Optimised GeoTIFFs served as XYZ tiles and a preview image (`/tiles/...`), and alert polygons stored in PostGIS and served as vector tiles or GeoJSON (`/vectors/...`). A tile or preview requested without `colormap` is drawn with the colormap of the algorithm that produced the raster, the same one the job's `tile_url` names (`ndvi`; `water` for NDWI and MNDWI; `flood`; `severity` for LISA).
- **Frontend:** a full-screen MapLibre map (React) with everything else floating over it: a chat drawer, a drawer for layers and stored analyses, and a voice button. Basemaps: OpenStreetMap (default) and Esri World Imagery (opt-in, see [Third-party services and data](evals-and-limitations.md#third-party-services-and-data)).
  - **Under every reply** an inspector shows how it was produced: the skills read, each tool call with its source (MCP Toolbox, the SQL gate, STAC) and its time, the model, and the query with its rows.
  - **Stored analyses** are listed with place, period and coverage; a click puts one back on the map. Removing a layer from the map does not delete the analysis.
- **Voice (optional):** hold Space and talk; the reply to a spoken request is also spoken. Speech goes through this API to Gemini models (see [The web app: voice and keyboard](voice-architecture.md#the-web-app-voice-and-keyboard)). Without speech models in `.env` the button is off and says so; everything else works.

## The two agents

```mermaid
flowchart LR
    UI["Frontend<br/>React + MapLibre<br/>map, chat, voice"] -->|POST /api/chat/stream<br/>/api/transcribe, /api/tts| API["FastAPI<br/>eo_brain/api/main.py"]
    API --> ORCH["Orchestrator agent<br/>eo_brain/agent/brain.py"]
    ORCH <-->|LLMProvider seam| LLM[("Gemini<br/>or scripted replay")]

    ORCH -->|launch_analysis<br/>rerun_with_different_algorithm| VAL["Validators + geocoder<br/>(deterministic)"]
    VAL --> JOBS[("PostGIS<br/>jobs, alert_features,<br/>index_value_bins")]
    API -->|worker thread| PIPE["STAC search + Dask pipeline<br/>COG + vectorised polygons"]
    PIPE --> JOBS
    ORCH -->|get_job_status| JOBS

    ORCH -->|"query_database(question)"| DA["Data agent<br/>eo_brain/agent/data_agent.py"]
    DA <-->|own prompt + own context| LLM
    DA --> GATE["SQL gate<br/>sql_gate.py (sqlglot AST)"]
    GATE --> EXEC["Read-only executor<br/>sql_exec.py"]
    EXEC -->|role agent_reader| VIEWS[("schema agent<br/>curated views")]
    VIEWS -. reads .-> JOBS

    ORCH -->|"run_catalog_query<br/>load_existing_analysis"| TB["MCP Toolbox for Databases<br/>mcp-toolbox/tools.yaml"]
    TB -->|role agent_reader| VIEWS
    ORCH -. Toolbox down: same statement .-> EXEC
```

The orchestrator is a manual function-calling loop. The model sees seven action tools:

1. `launch_analysis`
2. `get_job_status`
3. `list_capabilities`
4. `rerun_with_different_algorithm`
5. `query_database`
6. `run_catalog_query`: one of eight fixed, parameterized read-only queries
   (`mcp-toolbox/tools.yaml`), served by MCP Toolbox for Databases, or run in process on the data
   agent's read-only connection when Toolbox is down (see
   [MCP and Google Cloud](mcp-and-enterprise-gcp.md))
7. `load_existing_analysis`: puts a stored analysis on the map and makes it the analysis of the
   conversation

and two read-only skill tools, `load_skill` and `read_skill_reference`. The system prompt is a short
core of rules plus a one-line index of the skills in `eo_brain/skills/` (agentskills.io folders: a
`SKILL.md` and its `references/`). The model loads a skill's instructions before the task it covers,
and one of its references only when the instructions are not enough. A clear launch needs none.

Code executes every call and returns a structured result. Each request is capped at 7 model rounds, of
which at most 5 may call an action tool; a round that only reads skills does not count towards the 5.
At either cap the model is asked once more, without tools, so that the reply answers the user.

The model does not see the earlier messages. Code gives it what it needs of them: the last five analyses
of the conversation (id, type, place, period), numbered from the first to the most recent, so that "this
one", "the first one" and "compare the two" have a meaning, and where a question about stored results goes.
`run_catalog_query` is offered only when there is an analysis to run it on.

The same seven tools are served at `/mcp` to agents that bring their own model, such as Claude Code
or Codex. There the client's model takes the place of this loop, and code on this side still
executes every call (see [MCP endpoint](mcp-and-enterprise-gcp.md#the-eo-brain-mcp-endpoint-mcp)).

The model sits behind a small provider interface (`eo_brain/agent/llm.py`) with two implementations:

- `GeminiProvider` (`providers/gemini.py`, google-genai SDK, automatic function calling disabled);
- `ScriptedProvider` (`providers/scripted.py`), a deterministic replay used by tests and offline evals.

The model id and its fallback chain come from configuration (see [Configuration](development.md#configuration)).

## The deterministic boundary

The model only turns free text into a tool name and arguments, or into SQL for the data agent.
Code decides everything else.

### Orchestrator

| Decided by the model | Decided by code |
|---|---|
| Which tool to call | Input sanitisation (control characters stripped, 2000-character cap) |
| `algorithm`, `location` and the period (`days_back`, or `start_date` and `end_date`) taken from the text | Algorithm alias resolution (`"alluvione"` becomes `flood`); unknown algorithms are rejected |
| | Location validation (at most 200 characters) |
| | `days_back` coerced to a whole number; values outside 1–365 are rejected, not clamped |
| | Dates validated: `YYYY-MM-DD` and a real day, start not after end, not in the future, at most 365 days from start to end, both given, not together with `days_back` |
| | Geocoding through Nominatim: code chooses the area among the candidates (areas only, the name must match, a descriptor such as "vallata" or "provincia" states the kind), retries without the descriptor and with commas between name and qualifiers, and asks the user when two places of one name are about equally likely or only another kind of place matches. Bounding boxes are padded or clamped; transient geocoder errors are not cached (see [How the geocoder chooses a place](#how-the-geocoder-chooses-a-place)). |
| | The window computed from an injected clock, read once per request; the model is told today's date from that same reading |
| | The reply states the period that ran: when the model's text lacks the start and end dates, code appends them ("Period analysed: …") |
| | Area and band checks, and job creation |
| | **Needs-user guard:** once a job-creating call is rejected for a reason only the user can resolve, no further job-creating call runs in that request (see below) |
| | Session memory, kept per server process |
| | Retry with backoff on HTTP 429, a model fallback chain, and no second job if a retry follows a job that was already created |
| | Tool-round cap |

**Two kinds of rejection.** Every validator rejection (`eo_brain/agent/validators.py`) says which kind it is:

| Kind | Rejections | What happens next in the same request |
|---|---|---|
| Only the user can resolve it (`NeedsUserError`) | `days_back` over 365; a period that starts in the future; a period of more than 365 days from start to end; an end date with no start date; area too large, too small or too narrow; bounding box across the anti-meridian; empty location; MNDWI on a provider without SWIR; `rerun_with_different_algorithm` with no previous area in the session; a place name that matches several places, or only another kind of place than the one named (the result lists the candidates); a third place lookup in one request | The tool result carries `needs_user: true` and an instruction to relay the limit and ask. Every later `launch_analysis` or `rerun_with_different_algorithm` call in the request, in the same model round or a later one, is refused deterministically (`blocked: true`, no geocoding, no job). Other tools still run. The block ends with the request. |
| The model can fix it (`ValidationError`) | Unknown algorithm or alias; `days_back` not a whole number, or below 1; a date not in `YYYY-MM-DD` form or not a real day; a start date after the end date; an end date in the future with a past start date; only a start date; dates together with `days_back`; location over 200 characters; a place the geocoder did not find; a malformed geocoder box | A corrected retry is allowed and can create the job. |

This is what stops the observed failure "rejected at 730 days, called again with 365": the second call never reaches the job repository. The same holds for dates: a two-year calendar period, once rejected, cannot be retried as `days_back=365` or as a shorter range. An end date in the future is model-fixable because the corrected call, ending today, still covers every day of the requested period that has happened. A period that starts in the future has no such day, so any period the model chose instead would be a different request. Some rejections do not fit either kind cleanly. An empty location and a rerun with no previous area are treated as needs-user, so if the user did name a place in the same message, the model cannot correct its own call and the user has to repeat the request. The "area too large" and band checks cannot be reached through the agent today (see [Limitations](evals-and-limitations.md#limitations)).

**Three rules are prompt rules, not guarantees.** The prompt and the tool descriptions ask the model to pass the window the user asked for (the `days_back` description no longer states the maximum), to pass a calendar period as `start_date` and `end_date` and never as a look-back window, and not to run a supported analysis in place of an unsupported one (traffic, weather, air quality). Code cannot enforce any of them:

- A **first** call with `days_back=365` for "the last 2 years" looks exactly like a request for one year.
- A **first** call with `days_back=60` for "August to September" looks exactly like a request for the last 60 days. This was observed live on 2026-11-27, before calendar dates were supported: "Find spatial outliers in vegetation around Fiesole, August to September 2026" was launched as `days_back=60`, that is 2026-09-28 to 2026-11-27, and the reply said only "Temporal Window: 60 days".
- Code cannot check that the dates the model passes are the ones the user wrote either. The prompt tells the model today's date and says that a month or date without a year means its most recent occurrence, so "in August" is read as the most recent August; whether the model does so is not checked.
- `launch_analysis(algorithm="ndvi")` for "analyse the traffic" looks exactly like a request for NDVI.
- An unknown algorithm stays model-fixable on purpose: a misspelt alias must be correctable. So "traffic" rejected and retried as "ndvi" is not blocked either.

What code does guarantee for the period is the date validation above, and that the reply states the dates that ran: when the model's text does not contain both the start and the end date of the job, code appends "Period analysed: <start> to <end>." So a substituted period can still run, but not silently.

The eval measures how often the model follows these rules: the `refusal` cases of the `tools` suite, and for calendar periods the `calendar` cases (see [Evals](evals-and-limitations.md#evals)).

**A fourth prompt rule: explanations come from tool results.** Asked what an analysis shows or why it looks the way it does (a map covering a strip of the area, say), the model must call `get_job_status` or `query_database` and answer from their results; when they do not explain it, it must say so, and never offer causes they do not state. Code gives it the facts to answer with (the coverage block, see [Scenes and coverage](eo-science.md#scenes-and-coverage)) but cannot check the reply. The `tools` suite checks that such a question is routed to one of those two tools and creates no job (`it-why-partial-map`, `en-why-gaps-stored`); it does not score what the reply says.

**A fifth prompt rule: a figure that depends on a threshold states it.** An area or share above or below an index value (how much green, how much water) must be given with its threshold, read from the threshold column the data agent returns, and with a note when it is the app's default (NDVI 0.65; 0 for NDWI and MNDWI). A NULL area must be reported as no figure, not as zero. Code returns the rows, threshold included, next to the reply, but does not check the reply (see [Index values](eo-science.md#index-values-how-much-green-how-much-water)). The `tools` suite checks only that "how much green / how much water in the latest analysis" is routed to `query_database` and creates no job, and that a threshold the user gave reaches the data agent's question.

#### How the geocoder chooses a place

`eo_brain/agent/geocoder.py` asks Nominatim for up to 10 candidates per search (class, type, names, importance, bounding box) and code chooses among them. It replaced a first-result lookup after two live failures on 2026-11-27: "vallata del Casentino" was retried as "Casentino" and launched on a village of that name in Abruzzo, and "casentino arezzo, italia" matched a street, Viale Italia. The rules:

1. **Only areas compete.** A candidate is an area when its OSM class is a boundary, place, natural feature, waterway, water body, land use or leisure area, minus point types (a single tree, a peak, a spring, a house), and its box passes the analysis's own extent check (`validate_bbox`). Roads, buildings and points of interest never win over an area. One is used only when no area matches at all and its own box (not padding around a point) passes the check; the result then says what it is ("Via Roma, Pisa is a road, …; the analysis covers its bounding box").
2. **The name must match.** The searched name (the first comma-separated part, without article or descriptor) must equal one of the candidate's names (`namedetails`: name, translations, alternative, official and old names), or one must contain the other word for word. Codes are not names: `short_name` and `ref` are ignored (Prato's short name is "PO"). A candidate that matches only through other words of its address is a reinterpretation and is never taken.
3. **A descriptor states the kind.** *vallata, valle, regione, territorio, comprensorio, piana, pianura, valley, region* ask for a region, so a town or village does not qualify; *provincia, province* ask for a province. When nothing of that kind matches, the user is asked: a region asked for and a village found is never a silent substitution. *zona, area, dintorni, around, near* state no kind.
4. **Genuinely ambiguous** means: two or more candidates have exactly the searched name, they are different places (neither one's centre lies inside the other's box, so Florence the city and Florence the metropolitan city are one place), and the runner-up's Nominatim importance is at least 90% of the best one's. "Casentino" qualifies: a village near L'Aquila (0.405) and the valley region in the province of Arezzo (0.396). "Valencia" does not: Spain 0.73, Venezuela 0.55. Otherwise the exact-name candidate with the highest importance wins.
5. **Punctuation does not decide.** When the text as written gives no usable candidate, it is searched again without its descriptor ("vallata del Casentino" → "Casentino"), then with a comma before the last word of its name part, then before the last two ("casentino arezzo, italia" → "casentino, arezzo, italia"). So "casentino arezzo, italia" and "Casentino, Arezzo, Italia" end in the same place.

The descriptors removed before searching the bare name:

- Italian: *vallata, valle, zona, area, regione, provincia, dintorni, territorio, comprensorio, piana* or *pianura* followed by *di, del, della, dell', dei, …* ("valle del Casentino", "nei dintorni di Arezzo"), and *intorno a, attorno a, vicino a*.
- English: *valley, area, zone, region, province, surroundings, outskirts* or *vicinity* followed by *of* ("the valley of the Arno"); *area, zone* or *region* followed by *around* or *near*; *around, near, close to*; and a trailing *valley, area, zone, region, province, surroundings* or *outskirts* ("Mugello valley").
- A leading article or preposition goes with the descriptor ("nella zona di", "the area around"). An article alone is not a descriptor ("La Spezia" is never retried as "Spezia"), and neither is "Val", which is part of many place names ("Val d'Orcia").

**Asking the user.** When rule 3 or 4 leaves the choice to the user, `launch_analysis` returns a needs-user result listing the candidates, each with the text to pass back (`location`), its kind and where it is (province, region, country), and the needs-user guard refuses any further launch in that request, so the model cannot pick one itself. The candidates are kept in the session. The model sees no conversation history, so on the next request code prepends a note, once, saying which candidates were offered and that a choice is passed as the candidate's text exactly. A later `launch_analysis` whose location is a listed candidate's text, or names the place with words found in one candidate only ("Casentino, Arezzo"), runs on exactly that candidate's box, with no new search. The period of the request is kept with the candidates, in the form it was given (`days_back`, or the two dates), and the note names it. Such a call runs on that period when it gives none, instead of the default 30 days; when it gives its own, that one is used. The tool's `location` description asks for qualifiers separated by commas and for the candidate's text when the user chose one; the code does not rely on either.

**Saying what was used.** When only a retry matched, the result keeps `matched_query` (the text searched) and `fallback_from` (the text as written); `launch_analysis` adds a `geocoding_note` and a sentence to its message naming the place used and its kind. When nothing matches, the error names every text tried and what was found instead ("'Prato' (province or county), …: none of them is an area with that name"). `rerun_with_different_algorithm` reuses the stored box of the last analysis instead of geocoding its name again.

**Bounds.** At most 4 searches per place (the text, the bare name, two comma splits) and at most 2 places per chat request (a third is refused as needs-user), so at most 8 Nominatim requests per chat request. All requests in the process pass one throttle, at least 1.1 s apart. Results are cached per process (512 searches, keyed ignoring case and spacing); transient errors are not cached.

### Data agent

| Decided by the model | Decided by code |
|---|---|
| SQL text, or a refusal | Accepting or rejecting the SQL (the gate) |
| | What the database lets the role do (the role) |
| | Timeouts |
| | Row and payload caps |
| | Which column types may leave the database |
| | The number of attempts |

Four rules are **not** enforced by code: the instruction to "only state numbers that appear in the rows", the data agent's rule to return any index threshold it filtered on as a column, its rule to return the minimum zone size and the patches left out with any number of zones, and its rule to name a zone count and a class area as two measures (`mapped_zones`, `…_incl_small_patches`). The orchestrator prompt asks for the first, the data-agent prompt for the other three, and the chat API returns the executed SQL and the rows next to the model's text, so a reader can check. The gate accepts the threshold and class-area queries as they are (literals, `SUM`, `CASE`, `FILTER`, `BETWEEN`, scalar subqueries): nothing was widened for them.

**Closed-set columns list their exact values.** A view column with a fixed set of values says so in its comment as `Values: 'HL', 'LH'`. Quoted text is the exact, case-sensitive value the view returns, and integer codes are bare. Explanations follow the list. The data-agent prompt says to filter those columns with `=` or `IN` on the listed values. `tests/test_db_view_values.py` (DB-backed) checks that each list is exactly what the column can produce. The expected values are not a second hand-written list. They come from what decides the values:

- the view's own `CASE` mappings, read back with `pg_get_viewdef`;
- the `job_status` enum;
- the Python constants the writers use: the algorithm registry, `Severity`, `MoranQuadrant`, `OUTLIER_QUADRANTS` (the quadrants a LISA anomaly, and so a LISA zone, can have), `DISCRETE_OUTPUT_ALGORITHMS` and `CONTINUOUS_OUTPUT_ALGORITHMS`.

The test also pins the view's `CASE` mappings to those constants.

## The data agent and its isolation model

`query_database(question)` hands the question to a separate sub-agent. The sub-agent has:

- **its own prompt**, generated from the database catalogue (`COMMENT ON` of every view and column), not hand-written;
- **its own context**: only that prompt plus the question and an optional area hint computed by code. It never sees the orchestrator's conversation.
- **a guide**, `eo_brain/data_skills/eo-sql-answers/SKILL.md`: the shape of the answer, the view that holds each measure, what users' words mean as filters, query patterns. It is always in the prompt, and is neither offered to the orchestrator nor served over MCP;
- **a structured answer**: exactly one `run_sql(sql, purpose)` or `refuse(reason)` per turn. The rows of a query with purpose `final` are the answer; those of a `lookup` (at most 2) go back to the sub-agent only. Gate rejections, blocking review findings and database errors go back to it for at most 3 attempts in total, then it fails honestly with the last error;
- **a review of its SQL** (`eo_brain/agent/sql_review.py`), after the gate and before the query runs. It is not a security layer: it catches queries that would run and answer wrongly. Three findings block (two many-row views joined, which multiplies sums and counts; a place name matched without wildcards; a date bound that loses the last day of a window). Four are advice, sent back once (no threshold column, no minimum zone size, the area of the zones instead of the class, a figure without its unit). A first empty result is also sent back once;
- **its own connection** as the role `agent_reader`, which is configured separately from the app's connection (`AGENT_DATABASE_URL`).

It reads five views in schema `agent` (`eo_brain/db/agent_views.sql`), never the tables behind them:

- `agent.analyses`: one row per analysis (place, algorithm, window, status, coverage; for `ndvi`, `ndwi` and `mndwi` the mean, lowest and highest value; for `flood` and `lisa` the minimum zone size and the patches left out);
- `agent.alert_areas`: one row per mapped zone (alert polygon) of a `flood` or `lisa` analysis;
- `agent.analysis_severity_summary`: the zones per analysis and severity;
- `agent.index_value_distribution`: the value intervals of the continuous indices (see [Index values](eo-science.md#index-values-how-much-green-how-much-water));
- `agent.severity_areas`: the area of every class of a `flood` or `lisa` analysis (see [Flood and LISA](eo-science.md#flood-and-lisa-zones-and-areas)).

Two independent layers sit between the model and the data. Each one alone blocks writes.

### Layer 1: the SQL gate (`eo_brain/agent/sql_gate.py`)

The gate parses the SQL with sqlglot (postgres dialect) and walks the AST against allow-lists.

**Before parsing,** the raw text is rejected if it contains any of these. This closes the gaps between how sqlglot and PostgreSQL tokenise:

- `;` (one trailing `;` is stripped first)
- comments
- backslashes
- `$`
- `U&` / `UESCAPE`
- control characters

**The statement:**

- Only a single `SELECT`, `WITH … SELECT`, or set operation (`UNION` / `INTERSECT` / `EXCEPT`) is accepted.
- `INSERT`, `UPDATE`, `DELETE`, `MERGE`, DDL, `COPY`, `SET`, `SELECT … INTO`, locking clauses (`FOR UPDATE` and similar), `RETURNING`, `LATERAL`, `VALUES`, `FETCH` and unparsed commands are rejected, including inside CTEs.

**Relations:**

- Only the views in schema `agent` are allowed, schema-qualified.
- Unqualified names are accepted only when they refer to a CTE that is actually visible at that point. A non-recursive CTE sees only earlier CTEs, and CTEs defined inside a subquery are not visible outside it.

**Functions** are allow-listed by name:

- **Aggregates and window functions:** `count sum avg min max stddev row_number rank dense_rank lag lead`
- **Scalar:** `round abs ceil floor coalesce nullif greatest least`
- **Time:** `current_timestamp current_date date_trunc extract age` (sqlglot parses `date_trunc` as `timestamp_trunc`)
- **PostGIS predicates:** `st_intersects st_within st_contains st_covers st_coveredby st_overlaps st_touches st_disjoint st_dwithin st_equals`
- **PostGIS measures and constructors:** `st_area st_perimeter st_distance st_intersection st_union st_envelope st_centroid st_x st_y st_xmin st_ymin st_xmax st_ymax st_makeenvelope st_makepoint st_point st_setsrid`

Notably, nothing that serialises geometry is on the list: no `ST_AsText`, no `ST_AsGeoJSON`.

**Everything else:**

- Casts are allowed only to numeric, boolean, date and time, interval, `geometry` and `geography` types. Casts to text are not allowed.
- The string-concatenation operator `||` is rejected.
- The outer query needs a literal `LIMIT` between 1 and the row cap (100 in the app). `OFFSET`, if present, must be a literal of at most 10,000.

### Between the two: the SQL review (`eo_brain/agent/sql_review.py`)

The gate decides what may run. The review looks for queries that may run and would still answer wrongly. It
parses the accepted SQL again with sqlglot and returns findings worded for the model that wrote the query. It
never raises: on an unexpected error it finds nothing, because it is not a security layer.

| Finding | What it catches | Effect |
|---|---|---|
| `fan_out` | Two views with many rows per analysis joined, which multiplies sums and counts | blocks |
| `exact_place` | A place name compared without wildcards; stored names are longer than what users write | blocks |
| `day_cut_off` | `<=` or `BETWEEN` with a date on a timestamp, which loses the last day of the window | blocks |
| `threshold_missing` | A filter on an index value without the threshold among the columns | advice, once |
| `zone_size_missing` | A zone count without `min_zone_area_m2` and `small_patches_left_out` | advice, once |
| `zone_area` | The area of the mapped zones where the area of the class is probably meant | advice, once |
| `unit_missing` | A figure whose column name has lost its unit (`_ha`, `_km2`, `_m2`, `_pct`) | advice, once |

### Layer 2: the database role (`eo_brain/db/agent_role.sql`)

The role `agent_reader`:

- is a plain `LOGIN` role: not a superuser, cannot create databases or roles, does not inherit, cannot replicate, does not bypass row-level security, and has a connection limit of 10;
- has `SELECT` on schema `agent` and nothing else in the application schema;
- has these settings on the role itself: `default_transaction_read_only = on`, `statement_timeout = 3s`, `lock_timeout = 1s`, `idle_in_transaction_session_timeout = 10s`;
- cannot create temporary tables (`TEMPORARY` is revoked from `PUBLIC`), and `PUBLIC` cannot create anything in schema `public`.

The executor also opens every connection read-only, with its own `statement_timeout`. It runs one transaction per query and always rolls it back.

The DB tests prove the role alone with the gate bypassed: they talk to PostgreSQL as `agent_reader` directly. For example:

- `DELETE`, `UPDATE`, `INSERT`, `TRUNCATE`, `CREATE TABLE`, `CREATE VIEW`, `CREATE SCHEMA`, `CREATE TEMP TABLE` and `COPY` fail, even after the session runs `SET TRANSACTION READ WRITE`;
- reading `public.jobs`, `public.alert_features` or `public.index_value_bins` fails, and so do `pg_read_file`, `pg_ls_dir` and `lo_import`;
- `pg_sleep(10)` is cancelled by the role's statement timeout.

### Output shaping (`eo_brain/agent/sql_exec.py`)

- Only scalar column types (numbers, text, booleans, dates and times, UUIDs) are returned.
- Geometry and other non-scalar values become `"<geometry omitted>"`.
- At most 100 rows, about 16,000 characters of JSON and 300 characters per text value, with `truncated` set when a cap is hit.
- The model gets each row as an object, with the units its column names carry and a note on NULL (`eo_brain/agent/result_rows.py`), in the chat and over `/mcp`.

### Rows as the model reads them (`eo_brain/agent/result_rows.py`)

A bare array leaves the model to pair each value with a column, and it got that wrong: a coverage percentage
next to a NULL area was read out as hectares. So every row reaches the model as an object, next to two more keys:

- `units` spells out the unit each column name carries (`_ha` is hectares; `_pct` is a percentage already out of
  100, so 0.19 means 0.19%);
- `null_note`, when a value is NULL: there is no figure, and the value of another column must not take its place.

### Known residual risk

`pg_catalog` and `information_schema` are readable by `PUBLIC` in PostgreSQL. That does not expose table contents, but at the role level `agent_reader` can list object names and its own settings. Only the gate stops the model from querying those catalogues, and a DB test documents this explicitly.

`agent_reader` is also granted `SELECT` on `public.spatial_ref_sys`, because PostGIS reads it for `::geography` casts (used by the area columns). That table holds public projection definitions.
