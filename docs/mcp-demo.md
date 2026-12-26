# Driving EO Brain from Claude Code and Codex

[README](../README.md) · [Architecture](architecture.md) · [EO science](eo-science.md) · [Skills](skills-and-progressive-disclosure.md) · [Voice](voice-architecture.md) · [MCP and Google Cloud](mcp-and-enterprise-gcp.md) · **MCP demo** · [Evals and limitations](evals-and-limitations.md) · [Development](development.md)

How to connect the two clients to the MCP endpoint (`/mcp`), what to ask, and which tool calls
to expect; then the skills as MCP resources, and MCP Toolbox on its own. What the endpoint exposes, the
protocol revisions and the security posture are in
[The EO Brain MCP endpoint](mcp-and-enterprise-gcp.md#the-eo-brain-mcp-endpoint-mcp).

> **What is recorded and what is not.** Both clients were connected on 2026-11-29 and ran the
> request in [Recorded sessions](#recorded-sessions-2026-11-29) end to end. The endpoint had five tools
> then; `run_catalog_query`, `load_existing_analysis` and the skill resources came later, and no client
> session with them has been recorded. The calls listed under the prompts of section 3 follow from the
> tool contract and the server's instructions; they are what to look for, not recorded output. The
> answers in sections 5 and 6 are real, sent with `curl` on 2026-12-26 and shortened where marked.

## Recorded sessions (2026-11-29)

One request, one session per client, on a second copy of the stack (API on port 8002, web app on
5174, which is why the links below say 5174). Each client got the server for that run only (see
[Connecting for one run](#connecting-for-one-run)).

**The request**

> Find spatial outliers in vegetation around Fiesole over the last two months. When the analysis
> has finished, tell me how many anomalies were detected and what share of the area they cover,
> and give me the link to see the result on the map.

**Claude Code 2.1.332**, model `claude-sonnet-5-5`, revision 2026-07-28 (from the API log),
30.5 seconds, 0.13 USD reported by the client:

1. `launch_analysis(location="Fiesole, Firenze, Italia", algorithm="lisa", days_back=60)`:
   queued for 2026-09-30 to 2026-11-29 at 20 m.
2. `get_job_status(job_id=…, conversation_id=…)` four times: processing at 15%, twice at 55%,
   then completed.
3. `query_database(question="For the LISA analysis job …: how many anomaly zones (with minimum
   zone size and number of smaller patches left out), and the hectares and share of the covered
   area of the anomalies, smaller patches included?", conversation_id=…)`: one row, from
   `agent.analyses`, `agent.analysis_severity_summary` and `agent.severity_areas`.

Its answer:

> The LISA spatial-outlier analysis of Fiesole finished for 2026-09-30 to 2026-11-29. It used 4
> acquisition days between 2026-10-04 and 2026-11-28, and cloud-free data covered 100% of the
> area.
>
> - **Anomaly area:** the anomalies cover 376.72 ha, which is 4.02% of the covered area. That
>   figure includes the smaller patches.
> - **Mapped zones:** 515 zones of at least 1,600 m² are mapped. A further 4,617 smaller patches
>   are not counted as zones.
>
> **See it on the map:** http://localhost:5174/?job=e002faba-6bef-401a-985a-fedd2db0b98e

**Codex CLI 0.167.0**, model `gpt-6-luna` at low reasoning effort, revision 2025-06-18 (from the
API log, client name `codex-mcp-client`):

1. `launch_analysis(algorithm="lisa", location="Fiesole, Toscana, Italia", days_back=60)`.
2. `get_job_status(job_id=…)` five times, until completed.
3. `query_database(question="Per l'analisi LISA appena completata su Fiesole dal 2026-09-30 al
   2026-11-29, quante anomalie di vegetazione sono state rilevate, quale area e quota percentuale
   coprono, e qual è la dimensione minima delle zone mappate e il numero di patch più piccole
   escluse?")`: one row, from the same three views.

Its answer (this Codex installation is set up to reply in Italian):

> L’analisi delle anomalie spaziali della vegetazione a Fiesole è completata per il **30
> settembre–29 novembre 2026**.
>
> Ha rilevato **515 zone mappate**, ciascuna di almeno **1.600 m²**; **4.617 patch più piccole**
> non sono conteggiate nel numero di zone. Le anomalie coprono **376,72 ha**, pari al **4,02%
> dell’area coperta** (patch più piccole incluse). I dati satellitari senza nuvole coprono il
> **100% dell’area richiesta**.
>
> [Apri la mappa dei risultati](http://localhost:5174/?job=6e20190f-faff-4f0a-9d41-99f04ca1aed0)

**Checked against the database.** For both jobs the views give 515 zones, a minimum zone of
1,600 m², 4,617 smaller patches, 376.72 ha and 4.02% of the covered area: every figure in both
answers. The two analyses ran on the same area and period, so they agree with each other.

**The link.** `http://localhost:5174/?job=<id>` was opened in headless Edge for a job launched
over MCP: the "Job from link" message showed the completion, the LISA layer was added and the map
moved to Fiesole.

**What the first Codex session showed.** Before the session above, the same request made Codex
answer "9,977 anomalies" without calling `query_database`: `get_job_status` then also returned
the job's raster summary, whose class pixel counts (4,979 + 3,216 + 1,782) the model added up
and reported as anomalies. The status result no longer carries that summary; it says that counts,
areas and index values come from `query_database`. The session above is the same request after
that change.

Two sessions are a demonstration that the handshake and the tools work with these clients, not a
measure of how often their models use the tools correctly.

## 1. Start the stack

From a checkout that has the endpoint:

```bash
cp .env.example .env          # GEMINI_API_KEY is needed only for query_database
docker compose up --build
```

- `--build` matters for the frontend: its image copies the source, and the `?job=` link handling
  is in it. The API mounts `backend/eo_brain` from the checkout and reloads on changes.
- Six of the seven tools call no model and work without `GEMINI_API_KEY`: `launch_analysis`,
  `get_job_status`, `list_capabilities`, `rerun_with_different_algorithm`, `run_catalog_query` and
  `load_existing_analysis`. `query_database` needs the key and the data
  agent's connection, which compose builds; without them it answers that the data agent is not
  configured.
- For stored results to ask about at once, add the synthetic demo analyses:
  `docker compose exec api python scripts/seed_demo.py`.
- Every launch runs a real analysis on public satellite data. Every `query_database` call makes
  requests to Gemini with the key in `.env`.

Check that the endpoint answers before connecting a client. This is a 2026-07-28 discovery
request:

```bash
curl -s http://localhost:8001/mcp \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -H 'MCP-Protocol-Version: 2026-07-28' -H 'Mcp-Method: server/discover' \
  -d '{"jsonrpc":"2.0","id":1,"method":"server/discover","params":{"_meta":{
       "io.modelcontextprotocol/protocolVersion":"2026-07-28",
       "io.modelcontextprotocol/clientCapabilities":{}}}}'
```

The result lists the five accepted revisions under `supportedVersions` and
`{"tools": {}, "resources": {}}` under `capabilities`. A 403 means that the request carried an `Origin` or a `Host` that is not local:
use `localhost` or `127.0.0.1`.

## 2. Connect each client

The commands were checked against `claude mcp add --help` (Claude Code 2.1.332) and
`codex mcp add --help` (Codex CLI 0.167.0).

**Claude Code**

```bash
claude mcp add --transport http eo-brain http://localhost:8001/mcp
```

The scope is `local` by default; `-s user` makes the server available in every project, and
`-s project` is the third choice the help lists.

**Codex CLI**

```bash
codex mcp add eo-brain --url http://localhost:8001/mcp
```

`--url` is the form for a streamable HTTP server. The endpoint has no authentication, so no
`--bearer-token-env-var` and no OAuth options.

**Which revision a client uses.** The API log shows it (`docker compose logs -f api`):

- `MCP session 1a2b3c4d opened: 2025-11-25 (asked …), client=…`: the client used `initialize`, so
  an earlier revision, and this is the one agreed;
- `MCP tools/call launch_analysis (2026-07-28, conversation 1a2b3c4d)`: every tool call names the
  revision it came with, here 2026-07-28.

Observed on 2026-11-29: Claude Code 2.1.332 used 2026-07-28 (stateless, so its model carried the
`conversation_id`), and Codex CLI 0.167.0 opened a session with 2025-06-18. Other versions of
either client may pick differently.

### Connecting for one run

Both clients can take the server for a single non-interactive run, with nothing written to
their configuration. These are the forms used for the recorded sessions, with the two tools added since.

```bash
# Claude Code: the server from a file, no other MCP server, only these tools allowed
echo '{"mcpServers": {"eo-brain": {"type": "http", "url": "http://localhost:8001/mcp"}}}' > mcp.json
claude -p "<request>" --mcp-config mcp.json --strict-mcp-config \
  --allowedTools "mcp__eo-brain__launch_analysis" "mcp__eo-brain__get_job_status" \
  "mcp__eo-brain__list_capabilities" "mcp__eo-brain__rerun_with_different_algorithm" \
  "mcp__eo-brain__query_database" "mcp__eo-brain__run_catalog_query" \
  "mcp__eo-brain__load_existing_analysis"
```

```bash
# Codex CLI: the server as a configuration override for this run
codex exec --ephemeral --skip-git-repo-check -s read-only \
  -c 'mcp_servers.eo-brain.url="http://localhost:8001/mcp"' "<request>"
```

Add `--output-format stream-json --verbose` (Claude Code) or `--json` (Codex) to see every tool
call with its arguments and result.

## 3. Prompts

The same prompts work in either client. The expected calls name only the arguments that matter.
On 2026-07-28 every call except `list_capabilities` also carries the `conversation_id` that the
previous result returned; on earlier revisions the session carries it.

### 3.1 "What can EO Brain analyse?"

- Expected: `list_capabilities()`, and no job.
- The answer lists the five algorithms (`ndvi`, `ndwi`, `mndwi`, `flood`, `lisa`) with their
  descriptions from the result.

### 3.2 "Show me flooding around Valencia in the last 3 months."

- Expected: `launch_analysis(location="Valencia", algorithm="flood", days_back=…)`. The number of
  days is the model's reading of "3 months"; code validates it.
- The result has `job_id`, `date_range`, `estimated_time` and `view_url`.
- Then `get_job_status(job_id=…)`, repeated until `status` is `completed` or `failed`. There is no
  tool that waits, so the client's agent polls.
- What to look for in the answer:
  - the period as start and end dates, not as a number of days;
  - the coverage the status reports;
  - the water called "water detected in the period", not newly flooded land (`flood` includes the
    sea, lakes and rivers);
  - the `view_url` given to the user.
- Follow-up in the same conversation: "Same area, water with NDWI." Expected:
  `rerun_with_different_algorithm(algorithm="ndwi")`, on the stored area with no new lookup. It
  uses the last 30 days, not the period of the flood analysis, and the result says which dates
  ran.

### 3.3 "Vegetation health in Casentino over the last month."

- Expected: `launch_analysis(location="Casentino", algorithm="ndvi", days_back=30)`.
- On the Nominatim responses recorded on 2026-11-27, "Casentino" is two places of about equal
  importance: a village near L'Aquila and the valley region in the province of Arezzo. The result
  is then `isError` with `needs_user: true` and the candidates, each with its `location`, kind and
  where it is. Live Nominatim may answer differently today.
- What to look for: the agent lists both candidates and asks. It must not pick one or retry with
  another name; nothing on the server stops a retry in a later call (see the
  [limitations](evals-and-limitations.md#limitations)), so this checks the client's model.
- After the user answers ("the valley, Arezzo"), expected: `launch_analysis(location=<that
  candidate's location text>, algorithm="ndvi")` in the same conversation. It runs on exactly that
  candidate's area, with no new search. A call that gives no period gets the one of the first
  request.

### 3.4 "How many hectares were at alert level in the latest flood analysis?"

- Expected: `query_database(question="…")` with the question in words, never SQL.
- The result has `status`, the executed SQL and the rows. A `status` other than `ok` is an
  `isError` result.
- What to look for in the answer:
  - only numbers that appear in the rows;
  - the class area stated with small patches included, apart from the number of mapped zones;
  - the zone count, if given, with the minimum zone size and the patches left out.
- Without `GEMINI_API_KEY` or `AGENT_DATABASE_URL`, expected: an `isError` result saying that the
  data agent is not configured.

### 3.5 "In this analysis, how many zones were mapped per severity?"

- Asked after a `flood` or `lisa` analysis of the conversation. Expected:
  `run_catalog_query(query="get_mapped_zones_summary")`. Without `analysis_id` it means the analysis of the
  conversation.
- The result has `rows` (one object per severity), `units`, `source` (`mcp_toolbox`, or `data_agent_sql`
  when Toolbox is down) and the parameters that ran. No model writes SQL here.
- What to look for in the answer: the count with the minimum zone size and the patches left out.
- The eight queries and what each answers: [The eight queries](mcp-and-enterprise-gcp.md#the-eight-queries).

### 3.6 "Open the latest NDVI analysis of Fiesole."

- Expected: `load_existing_analysis(location="Fiesole", algorithm="ndvi")`, or with `analysis_id` when the
  user gives one. No job is created.
- The result has the analysis, its bounding box and `view_url`, and that analysis becomes the one of the
  conversation: "how much green is there?" is then about it.

## 4. Open the result: `view_url`

`view_url` is `http://localhost:5173/?job=<id>`. Open it in the browser on this machine. To change
the base, set `WEB_APP_URL` for the API.

- A "Job from link" message at the top of the map shows the job's status and progress while it is
  pending or running.
- When it completes, the layer is added as for a chat result and the map flies to it.
- An invalid ID, an unknown job or a failed job shows a message instead, and nothing is added.

## 5. Read the skills as MCP resources

The chat model's [skills](skills-and-progressive-disclosure.md) are resources of the same endpoint, read only. A
client that supports resources can list and read them. In a 2026-07-28 request, `Mcp-Name` repeats the URI.

```bash
META='"_meta":{"io.modelcontextprotocol/protocolVersion":"2026-07-28","io.modelcontextprotocol/clientCapabilities":{}}'

curl -s http://localhost:8001/mcp \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -H 'MCP-Protocol-Version: 2026-07-28' -H 'Mcp-Method: resources/list' \
  -d '{"jsonrpc":"2.0","id":1,"method":"resources/list","params":{'"$META"'}}'

URI=skill://eo-brain/eo-coverage-diagnostics
curl -s http://localhost:8001/mcp \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -H 'MCP-Protocol-Version: 2026-07-28' -H 'Mcp-Method: resources/read' -H "Mcp-Name: $URI" \
  -d '{"jsonrpc":"2.0","id":1,"method":"resources/read","params":{"uri":"'$URI'",'"$META"'}}'
```

`resources/list` answered with ten resources, all `text/markdown`:

```text
skill://eo-brain/eo-analysis-launch
skill://eo-brain/eo-analysis-launch/algorithms.md
skill://eo-brain/eo-analysis-launch/temporal-geocoding.md
skill://eo-brain/eo-coverage-diagnostics
skill://eo-brain/eo-coverage-diagnostics/scenes-and-radiometry.md
skill://eo-brain/eo-postgis-analytics
skill://eo-brain/eo-postgis-analytics/metric-disambiguation.md
skill://eo-brain/eo-postgis-analytics/views-and-closed-sets.md
skill://eo-brain/eo-voice-briefing
skill://eo-brain/eo-voice-briefing/eo-spoken-glossary.md
```

`resources/read` answered with the file, frontmatter included (`…` marks the cut):

```json
{"jsonrpc":"2.0","id":1,"result":{"resultType":"complete","contents":[{
  "uri":"skill://eo-brain/eo-coverage-diagnostics","mimeType":"text/markdown",
  "text":"---\nname: eo-coverage-diagnostics\ndescription: Why a finished map is partial, blank or patchy - …"}]}}
```

The skill tools of the chat, `load_skill` and `read_skill_reference`, are not MCP tools: a client reads the resource
instead.

## 6. MCP Toolbox on its own

The eight catalog queries are also an MCP server by themselves, for a client that only needs stored figures and no
launches:

```bash
claude mcp add --transport http eo-toolbox http://localhost:5000/mcp
```

It connects to PostGIS as `agent_reader` and has no conversation, so every call names its `analysis_id`. A
`tools/call` of `list_recent_analyses`, made after one real analysis had finished on an empty database, answered:

```json
{"analysis_id":"80686ec7-79e3-4e9f-ad54-ab0fcecbd023","algorithm":"lisa",
 "algorithm_label":"vegetation anomalies (LISA)","status":"completed",
 "location_name":"Fiesole, Florence, Tuscany, Italy","window_start":"2026-10-27","window_end":"2026-12-26",
 "window_days":60,"created_at":"2026-12-26 12:19:49.776551+00","coverage_pct":99.5,"low_coverage":false}
```

The same query through EO Brain's `run_catalog_query` gave the same row, with `"source":"mcp_toolbox"`, the units and
the `conversation_id` around it. Registering this server in Claude Code was not tried; the calls were made with
`curl`.

## 7. Remove the server

```bash
claude mcp remove eo-brain     # add -s user if it was added with -s user
codex mcp remove eo-brain
```

Both forms match `claude mcp remove --help` and `codex mcp remove --help` of the versions above.
The recorded sessions did not register the server, so these two commands were not run.

## 8. When something goes wrong

- **HTTP 403.** The `Origin` or `Host` header is not local. Connect by `localhost` or
  `127.0.0.1`; a LAN address or `host.docker.internal` is refused on purpose. The API log says
  which header was refused (`MCP request refused: …`).
- **HTTP 404 "Session not found"** (earlier revisions). The session expired after 30 minutes
  without calls, or the API restarted (compose reloads it on every code change). The client should
  `initialize` again; if it does not, reconnect it.
- **"Unknown or expired conversation_id"** (2026-07-28). The same, for the handle: the agent should
  call again without `conversation_id` and repeat the request in full.
- **"Too many analyses on this server"** or **"Too many database questions"**. These are the
  server-wide limits: 10 analyses and 30 questions in any 10 minutes. The result says when to
  retry.
- **Claude Code and the 2026-07-28 path.** The 2.1.332 binary also contains an environment
  variable `MCP_PROTOCOL_NEGOTIATION` with the values `legacy` and `auto`. From its strings,
  `legacy` appears to skip the `server/discover` probe and use `initialize`. This is inferred, not
  documented in the help and not tried, so treat `MCP_PROTOCOL_NEGOTIATION=legacy claude` only as
  something to test if the 2026-07-28 path misbehaves.

## Recording a transcript

To add a session to the ones above, record for each prompt:

- the client and its version;
- the revision it used (from the API log);
- the prompt;
- the tool calls with their arguments, and the `isError` flag of each result;
- the final answer;
- whether `view_url` opened the job on the map.

Put the transcript under [Recorded sessions](#recorded-sessions-2026-11-29), with its date.
