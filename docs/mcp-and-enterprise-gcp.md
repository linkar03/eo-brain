# MCP, the analytics catalog and the Google Cloud blueprint

[README](../README.md) · [Architecture](architecture.md) · [EO science](eo-science.md) · [Skills](skills-and-progressive-disclosure.md) · [Voice](voice-architecture.md) · **MCP and Google Cloud** · [MCP demo](mcp-demo.md) · [Evals and limitations](evals-and-limitations.md) · [Development](development.md)

This page covers the three MCP surfaces of EO Brain and how the same pieces map to Google Cloud.

| Surface | Address (local) | Serves | For |
|---|---|---|---|
| **EO Brain MCP endpoint** | `http://localhost:8001/mcp` | Seven tools: launch, follow, load and question analyses | Agents with their own model: Claude Code, Codex, ADK |
| **Skills as MCP resources** | the same endpoint, `skill://eo-brain/…` | Ten documents: four skills and their references | The same agents, for the guidance the chat model gets |
| **MCP Toolbox for Databases** | `http://localhost:5000/mcp` | Eight fixed, read-only queries | The API itself, and any MCP client that only needs stored figures |

To connect a client and see real exchanges: [Driving EO Brain from Claude Code and Codex](mcp-demo.md).

## Two tiers of access to stored results

EO Brain reads stored results in two tiers, both read-only and both as the
least-privilege role `agent_reader` (SELECT on the `agent` views only, read-only
transactions, 3 s statement timeout; `backend/eo_brain/db/agent_role.sql`):

| Tier | What | Where the SQL comes from |
|---|---|---|
| 1. Analytics catalog | `run_catalog_query`: eight fixed, parameterized queries (`mcp-toolbox/tools.yaml`) | Written and reviewed in the repository; values are bound by the driver, never spliced in |
| 2. Data agent | `query_database`: any other question, in words | Written by the model, accepted only by the SQL gate (`sql_gate.py`, sqlglot AST allow-list) |

Tier 1 is served by [MCP Toolbox for Databases](https://mcp-toolbox.dev). When
Toolbox is not running, the api runs the same statement itself on the data
agent's read-only connection, so the answer does not depend on it. The trace
of a chat turn says which one answered: `source` is `mcp_toolbox` or
`data_agent_sql` (and `data_agent_sql` for `query_database`, `native` for the
other tools).

### The eight queries

| Query | Parameters | Answers |
|---|---|---|
| `list_recent_analyses` | `algorithm`, `location_pattern`, `status`, `limit_rows` (all optional) | Which analyses exist, newest first; never the footprint |
| `get_analysis_details` | `analysis_id` | Status, period, coverage and why the rest has none, scenes, index statistics, minimum zone size, bounding box |
| `get_index_area_above_threshold` | `analysis_id`, `threshold` | ndvi / ndwi / mndwi: area and share at or above a value; 0 when no pixel reaches it, NULL when no distribution was recorded |
| `get_index_area_in_range` | `analysis_id`, `value_from`, `value_to` | The same for a range |
| `get_severity_class_areas` | `analysis_id` | flood / lisa: exact area and share of each class, smaller patches included (`*_incl_small_patches`) |
| `get_mapped_zones_summary` | `analysis_id` | flood / lisa: number of mapped zones per severity, minimum zone size, patches left out |
| `get_top_alert_zones` | `analysis_id`, `severity_label`, `limit_rows` | The largest zones with area, perimeter and centroid; never the outline |
| `compare_analyses_in_area` | `analysis_id_a`, `analysis_id_b` | Overlap (yes/no and hectares), periods, coverage, index mean, class areas, zone counts |

Every `LIMIT` is a parameter capped at 100, geometry only appears inside
`ST_Intersects` / `ST_Intersection` / `ST_Area`, and every tool is annotated
read-only (Toolbox marks a tool destructive unless told otherwise). Toolsets:
`eo-readonly-analytics` (all eight) and `eo-diagnostics` (the first two).

`load_existing_analysis` (analysis id, or a place and optionally a type) puts
a stored analysis on the map and makes it the analysis of the conversation. It
finds the analysis by place with `list_recent_analyses`, and reads its tiles
and bounding box from the job table.

## The EO Brain MCP endpoint: `/mcp`

The API serves the seven orchestrator tools over the [Model Context Protocol](https://modelcontextprotocol.io/specification/2026-07-28) at `/mcp`, on the Streamable HTTP transport. An agent with its own model, such as Claude Code or Codex, can launch analyses, follow them and ask about stored results. The client's model chooses the tool and its arguments. Everything after that runs on this side, through the code the chat runs.

To connect a client, start the stack ([Quickstart](development.md#setup-with-docker-compose)). Then:

```bash
# Claude Code: HTTP transport; scope local by default, -s user for every project
claude mcp add --transport http eo-brain http://localhost:8001/mcp
# Codex CLI: --url is its form for a streamable HTTP server
codex mcp add eo-brain --url http://localhost:8001/mcp
```

Both commands were checked against `claude mcp add --help` (Claude Code 2.1.332) and `codex mcp add --help` (Codex CLI 0.167.0). Both clients were connected on 2026-11-29 and ran the same request end to end: the recorded sessions, demo prompts, the calls to expect and how to remove the server are in [the MCP demo](mcp-demo.md).

### What is exposed

- **Tools:** `launch_analysis`, `get_job_status`, `list_capabilities`, `rerun_with_different_algorithm`, `query_database`, `run_catalog_query` and `load_existing_analysis`, and nothing else. Their names, descriptions and input schemas are those of `TOOL_SPECS` (`eo_brain/agent/brain.py`), in the same order. A test fails if `tools/list` drifts from them.
- **The guards stay on the server.** A call runs through `ToolExecutor.call_tool`, the dispatch the chat's loop uses (`Agent` extends `ToolExecutor`). That covers the validators, the geocoder and its place question, the session context and the data agent behind the SQL gate and the read-only role (see [The deterministic boundary](architecture.md#the-deterministic-boundary)).
- **Rejections are tool results.** A validator rejection, a failed tool or an unknown or missing argument comes back with `isError: true`. The text is the result the chat model would get, so the client's model can relay it or correct its call. An unknown tool or arguments that are not an object are a JSON-RPC error (`-32602`). A job that failed is a successful `get_job_status` result.
- **`query_database` takes the question in words** and runs the internal data agent: the client never sends SQL. It needs `GEMINI_API_KEY` and `AGENT_DATABASE_URL`. Without them the result says the data agent is not configured. The other six tools call no model and need no key; `run_catalog_query` needs MCP Toolbox (`MCP_TOOLBOX_URL`) or `AGENT_DATABASE_URL`.
- **`get_job_status` carries no figures.** It returns the status, the progress message, the coverage facts and the tile URL, and a note that counts, areas and index values come from `query_database`. It does not pass on the job's raster summary (`result.summary`): those are statistics of the whole result grid, and for `flood` and `lisa` pixel counts per class, which read as figures they are not. This holds for the chat as well, since the tool is the same.
- **A job starts like a chat job.** After a launch or a rerun, the endpoint schedules the job with the helper `POST /api/chat` uses (`_schedule_pending_job` in `eo_brain/api/main.py`).
- **`view_url`.** Every result that names a job and is not an error adds `view_url`, `http://localhost:5173/?job=<id>` by default (`WEB_APP_URL`). The web app opens such a link (`frontend/src/components/JobLink.tsx`): it waits while the job is pending or running, polling as the chat does. Then it adds the layer as for a chat result and flies to it. An invalid ID, an unknown job or a failed job gets a message instead.
- **The server's `instructions`** tell the client's agent four things:
  - to call `get_job_status` until the job completes or fails;
  - to give the user `view_url`;
  - to pass the question to `query_database` in words;
  - eight rules of the orchestrator: errors and needs-user limits relayed, the period stated as dates, numbers only from results (three core rules of the system prompt); explanations only from results, coverage included (the key rules of the skill `eo-coverage-diagnostics`); thresholds stated, zone counts kept apart from class areas, `flood` as the water seen in the period (those of `eo-postgis-analytics`).

  The rules are built when the server starts from the same structured rules as the system prompt (`CORE_RULES` in `eo_brain/agent/brain.py`, the `## Key rules` of the two skills), word for word, and a test checks that they are the orchestrator's own. The text stays under 4,096 characters. As in the chat, nothing checks that the model follows them.
- **Resources: the skills, read only.** `resources/list` lists every skill (`skill://eo-brain/<skill>`, its `SKILL.md`) and every reference (`skill://eo-brain/<skill>/<file>`), all `text/markdown`; `resources/read` returns one. An unknown URI is `-32002` up to 2025-11-25 and `-32602` in 2026-07-28, with the URI in `data`. In 2026-07-28 `resources/read` needs `Mcp-Name` equal to the URI. A reference is read only from its skill's `references/` folder. The skill tools themselves are not MCP tools.

Not exposed:

- the chat (`/api/chat`) and its model loop, `/analyze`, the raster and vector tiles;
- every MCP feature other than tools and resources: prompts, completions, logging, sampling, elicitation, roots, tasks, `listChanged`, resource subscriptions and templates, and any message the server sends unasked.

### Protocol revisions

| Revision | How a client gets it |
|---|---|
| `2026-07-28` (current) | Stateless. Every request carries the version in `params._meta["io.modelcontextprotocol/protocolVersion"]` and in the `MCP-Protocol-Version` header, plus the client capabilities in `_meta`. `server/discover` lists the five revisions accepted. |
| `2025-11-25`, `2025-06-18`, `2025-03-26`, `2024-11-05` | `initialize`, then `notifications/initialized`. The server echoes the requested revision when it is one of these four. Otherwise it answers `2025-11-25`, and the client decides whether to go on. |

The revisions were read on the specification site on 2026-11-29: [versioning](https://modelcontextprotocol.io/specification/2026-07-28/basic/versioning), [Streamable HTTP](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/streamable-http), [changelog](https://modelcontextprotocol.io/specification/2026-07-28/changelog), and the lifecycle and transport pages of each earlier revision.

- **2026-07-28 requests are checked.** An unsupported version gets HTTP 400 with `-32022`, and `data` lists the supported and the requested version. A header that disagrees with the body gets `-32020`: `MCP-Protocol-Version`, `Mcp-Method`, and `Mcp-Name` on `tools/call`, which may use the `=?base64?…?=` form. Missing client capabilities get `-32602`. `server/discover` and `tools/list` carry `ttlMs` (5 minutes) and `cacheScope`, and every result carries `resultType` and the server's identity in `_meta`. `ping`, which this revision removed, gets 404 with `-32601`.
- **Earlier revisions:** after `initialize`, every request must carry `Mcp-Session-Id`. A method this server does not have gets `-32601` with HTTP 200. Tool annotations appear from 2025-03-26 on, and `structuredContent` from 2025-06-18 on. JSON-RPC batches are accepted only in a 2025-03-26 session, the one revision that defines them. `ping` works, before `initialize` too.
- **Requests with no revision.** A request other than `initialize` that carries neither a session nor `_meta` gets 400 with `-32602`, and the message says how to send one. The exception is `ping`, which is answered.
- **Both eras:**
  - a notification gets 202 with no body, or 404 in an unknown session;
  - a JSON-RPC response from the client gets 202 in a session and 400 outside one, because this server sends no requests;
  - a body that is not JSON gets `-32700`, and a malformed message `-32600`;
  - other content types get 415, an `Accept` header that excludes JSON 406, a body over 1 MiB 413;
  - `GET` gets 405, because this server opens no stream of its own, and so does `DELETE` without a session;
  - `subscriptions/listen` is acknowledged with no notification types and closed at once, because nothing it could report changes while the server runs.
- **2024-11-05 is served on Streamable HTTP.** That revision's own transport (HTTP+SSE, with a separate event endpoint) is not implemented, so a client that speaks only that transport cannot connect.

### Conversations

One conversation is one orchestrator session with the same ID. It holds its last five analyses (the latest one is used by `rerun_with_different_algorithm` and by `get_job_status` without `job_id`) and a place question waiting for the user's answer. The model gets the five numbered from the first to the most recent. An analysis opened again moves to the end, and a sixth one pushes the oldest out, so "the first one" then means the first of the list, not the first ever launched.

- **Earlier revisions: the session is the conversation.** `initialize` opens it and returns its ID in `Mcp-Session-Id`. `DELETE /mcp` with that header ends it (204). An unknown or expired ID gets 404 with `-32001` "Session not found". The 404 is what the specification prescribes, and it tells the client to `initialize` again. The code `-32001` is not in the specification; the reference SDK server sends it.
- **2026-07-28 has no sessions.** The four tools that use state take one more argument there, `conversation_id`, which appears only in that revision's `tools/list`. Their results return it. A call without it starts a new conversation, and an unknown or expired one gets an `isError` result that says to omit it and repeat the request. This follows the specification's guidance for state across calls: a handle minted by the server (a random UUID), passed as an ordinary tool argument, with its lifetime stated in the argument's description. `list_capabilities` uses no state and takes no handle.
- **Expiry:** a conversation ends after 30 minutes without calls, the chat's session lifetime. At most 256 are open at once, and the least recently used is dropped first; dropping one deletes its orchestrator session. They live in process memory, so an API restart ends them all, and in compose the API restarts on every code change.

### Limits

The chat caps one request (7 model rounds with at most 5 of actions, 2 place lookups), but an external agent can send any number of requests. The tools specification asks servers to rate-limit tool calls. So, for the whole server:

- at most 10 job-creating calls (`launch_analysis` and `rerun_with_different_algorithm` together) in any 10 minutes, because every analysis loads satellite data;
- at most 30 database questions (`query_database` and `run_catalog_query` together) in any 10 minutes, because every `query_database` question runs the data agent's model and every one of them queries the database.

A call over the limit gets an `isError` result with `retry_after_sec`.

### Written by hand, on purpose

The protocol is about 930 lines of standard-library Python (`eo_brain/mcp/`), plus a FastAPI adapter (`eo_brain/api/mcp.py`). It uses no `mcp` package or other MCP library, so it adds no dependency to the image. It can be read in one sitting, and it is tested offline without an HTTP framework. The cost is that it implements only what seven tools and a fixed set of resources over HTTP need, and a new revision of the protocol has to be added by hand.

Not implemented:

- the stdio transport, and the HTTP+SSE transport of 2024-11-05;
- any message from the server that was not asked for: no `GET` stream, no notifications, no requests to the client (sampling, elicitation, roots), no `input_required` results;
- progress notifications, cancellation, stream resumability (`Last-Event-ID`), and SSE replies to `tools/call` (every reply is one JSON body);
- prompts, completions, logging, resource subscriptions and templates, the tasks extension, `extensions`, pagination (seven tools and ten resources fit one page), `x-mcp-header`;
- authorization of any kind (see below).

### Security: loopback only

**The endpoint has no authentication.** Anyone who can reach the port can start analyses, each of which downloads satellite data. They can also ask the data agent questions, which spends the Gemini key. So it is meant for clients on this machine only:

- Compose publishes the API on `127.0.0.1` only.
- Do not publish port 8001 on another interface, put it behind a tunnel or a reverse proxy, or run `python -m eo_brain.api.main` (it binds `0.0.0.0`) on a machine that others can reach.

**DNS rebinding.** A web page in a browser on this machine could try to reach the endpoint through a host name that resolves to 127.0.0.1. `McpOriginGuard` (`eo_brain/api/mcp.py`) runs before the CORS middleware on `/mcp` and `/mcp/`. It refuses with 403 and no CORS headers, preflights included:

- an `Origin` that is not `http` or `https` on `localhost`, `127.0.0.1` or `[::1]` (any port). The `null` origin is refused too.
- a `Host` that is not one of those names. A rebound name keeps its own `Host`.
- two `Origin` or two `Host` headers.

A request with no `Origin` is served, which is how the CLI clients connect. The API's `allow_origins=["*"]` is unchanged for every other path. On `/mcp`, a preflight from a foreign origin never gets an answer that would let the page through.

A client that connects by a non-loopback name (a LAN address, `host.docker.internal`) is refused by the `Host` check. That is intended.

## MCP Toolbox in Docker Compose

`docker compose up` starts `db`, `api`, `frontend` and `toolbox`:

- `toolbox` runs the pinned image
  `us-central1-docker.pkg.dev/database-toolbox/toolbox/toolbox:1.21.0`
  (`MCP_TOOLBOX_IMAGE` to change it) with `mcp-toolbox/tools.yaml`, connected
  as `agent_reader`. Its MCP endpoint is `http://127.0.0.1:5000/mcp` on the
  host (`MCP_TOOLBOX_PORT` to change the port). The image listens on
  127.0.0.1 unless told otherwise, hence `--address=0.0.0.0` inside the
  container; `--allowed-hosts` rejects any other Host header (HTTP 403).
- `api` reaches it at `http://toolbox:5000`. If it does not answer, the api
  logs it once, runs the queries in process for 30 s, then tries again.

Toolbox 1.21.0 speaks MCP 2024-11-05 to 2026-07-28. Its HTTP `/api` endpoint
is off unless started with `--enable-api` (it answers 410 Gone), so the api's client
(`backend/eo_brain/agent/toolbox_client.py`) uses MCP: `server/discover`,
`tools/list` and `tools/call` over Streamable HTTP, protocol 2026-07-28,
standard library only.

Try it from the host:

```bash
curl -s http://127.0.0.1:5000/mcp \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -H 'MCP-Protocol-Version: 2026-07-28' -H 'Mcp-Method: tools/list' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{"_meta":{
       "io.modelcontextprotocol/protocolVersion":"2026-07-28",
       "io.modelcontextprotocol/clientCapabilities":{},
       "io.modelcontextprotocol/clientInfo":{"name":"curl","version":"0"}}}}'
```

Any MCP client can use the same endpoint. EO Brain's own `/mcp` (port 8001) serves the analysis
tools: see [The EO Brain MCP endpoint](#the-eo-brain-mcp-endpoint-mcp).

## Google ADK: the same assistant on another framework

`enterprise/adk_agent/` runs the assistant on the [Agent Development Kit](https://adk.dev) in place of the in-house
loop. It copies no logic: three toolsets point at what the repository already serves.

| Toolset | Points at |
|---|---|
| `SkillToolset` | The folders in `backend/eo_brain/skills/` (see [Skills](skills-and-progressive-disclosure.md#one-set-of-folders-three-consumers)) |
| `ToolboxToolset` (or `McpToolset` with ID tokens on Cloud Run) | The eight catalog queries, toolset `eo-readonly-analytics` |
| `McpToolset` | The EO Brain endpoint `/mcp`, filtered to six tools |

The needs-user guard comes along as tool callbacks: after a result with `needs_user`, the tools that create jobs are
refused for the rest of the invocation. Every tool call is written to an audit log.

```bash
pip install -r enterprise/adk_agent/requirements-adk.txt   # in its own Python 3.11 environment
adk web enterprise                                         # with GEMINI_MODEL and GOOGLE_API_KEY set
```

It was built, and its toolsets listed, in a container against a real Toolbox. It has not held a conversation with a real
model: [enterprise/adk_agent/README.md](../enterprise/adk_agent/README.md) says what was checked and what was not.

## Google Cloud: the same pieces

```mermaid
flowchart LR
    subgraph L["Local: Docker Compose"]
        LA["api<br/>127.0.0.1:8001"] --> LT["toolbox<br/>tools.yaml"]
        LT -->|agent_reader| LD[("db<br/>PostGIS")]
        LA --> LD
    end
    subgraph G["Google Cloud: blueprint"]
        LB["Load balancer + IAP"] --> GA["Cloud Run<br/>eo-brain-api"]
        GA -->|ID token| GT["Cloud Run<br/>eo-brain-toolbox"]
        GT -->|IAM database user| GD[("Cloud SQL<br/>PostgreSQL + PostGIS")]
        GA --> GD
        ADK["ADK agent"] --> GT
        ADK --> GA
    end
    L -. "same image, same catalog, same role" .-> G
```

| Local (Compose) | Google Cloud |
|---|---|
| `db` (PostGIS container) | Cloud SQL for PostgreSQL with PostGIS, private IP only |
| `agent_reader` password in `.env` | Toolbox: IAM database authentication as its service account, a member of `agent_reader`. Api: `AGENT_DATABASE_URL` in Secret Manager |
| `toolbox` + `mcp-toolbox/tools.yaml` | Cloud Run `eo-brain-toolbox` (`deploy/gcp/cloudrun-toolbox.yaml`), ingress internal, catalog `deploy/gcp/tools.cloudsql.yaml` from Secret Manager |
| `api` on 127.0.0.1:8001 | Cloud Run `eo-brain-api` (`deploy/gcp/cloudrun-api.yaml`), ingress internal and load balancing, behind an HTTPS load balancer with Identity-Aware Proxy |
| `MCP_TOOLBOX_URL=http://toolbox:5000` | The toolbox service URL, `MCP_TOOLBOX_AUTH=id_token`: a Google ID token, audience the service URL, for which the api's service account holds `roles/run.invoker` |
| Gemini API key in `.env` | `GEMINI_API_KEY` in Secret Manager. The ADK agent can also use Vertex AI |
| The in-house agent loop | Also available as a Google ADK agent: `enterprise/adk_agent/` |

`deploy/gcp/tools.cloudsql.yaml` holds the same eight tools and toolsets as
`mcp-toolbox/tools.yaml`; only the source differs (`type: cloud-sql-postgres`,
`ipType: private`, IAM user, `readOnly: true`).
`backend/tests/test_db_toolbox_sql.py` fails when the two files differ in any
tool name, description, parameter or statement. Toolbox 1.21.0 accepts this
source: it rejects unknown fields and fails here only for lack of Google
credentials.

### Setup outline

The values in `${...}` are yours. The manifests use the same placeholders:
fill them with `envsubst` before `gcloud run services replace`.

1. **Network.** A VPC subnet for Direct VPC egress with Private Google Access,
   and Cloud NAT (the api reaches the STAC catalog, the geocoder and the
   Gemini API). Cloud SQL with a private IP on that VPC.
2. **Database.** Apply `schema.sql`, `schema_vectors.sql`, `agent_views.sql`
   and `agent_role.sql` as an administrator. Add the Toolbox service account as
   an IAM database user (`eo-brain-toolbox@${PROJECT_ID}.iam`, its e-mail
   without `.gserviceaccount.com`). A new IAM database user has no privileges,
   and `ALTER ROLE ... SET` settings do not pass to role members, so grant the
   role and repeat its settings:

   ```sql
   GRANT agent_reader TO "eo-brain-toolbox@${PROJECT_ID}.iam";
   ALTER ROLE "eo-brain-toolbox@${PROJECT_ID}.iam" SET default_transaction_read_only = on;
   ALTER ROLE "eo-brain-toolbox@${PROJECT_ID}.iam" SET statement_timeout = '3s';
   ALTER ROLE "eo-brain-toolbox@${PROJECT_ID}.iam" SET search_path = agent, public;
   ```

   The api's `AGENT_DATABASE_URL` keeps the password login of `agent_reader`
   (stored in Secret Manager).
3. **Service accounts.**
   - `eo-brain-toolbox`: `roles/cloudsql.client`, `roles/cloudsql.instanceUser`,
     `roles/secretmanager.secretAccessor` on the secret `eo-brain-toolbox-catalog`.
   - `eo-brain-api`: `roles/secretmanager.secretAccessor` on
     `eo-brain-gemini-api-key`, `eo-brain-database-url` and
     `eo-brain-agent-database-url`; `roles/run.invoker` on `eo-brain-toolbox`.
4. **Catalog secret.**
   `gcloud secrets create eo-brain-toolbox-catalog --data-file=deploy/gcp/tools.cloudsql.yaml`
   (new versions with `gcloud secrets versions add`). Cloud Run mounts it at
   `/secrets/toolbox/tools.yaml`, a directory of its own: a secret mount hides
   whatever the image has in that directory.
5. **Toolbox service.** Fill `deploy/gcp/cloudrun-toolbox.yaml`
   (`TOOLBOX_HOST` is the host name of the service URL, for `--allowed-hosts`)
   and deploy it. It has no `allUsers` binding: only the api can invoke it.
6. **Api service.** Build the repository's `Dockerfile` into Artifact
   Registry, fill `deploy/gcp/cloudrun-api.yaml` (`TOOLBOX_URL` is the toolbox
   service URL) and deploy it. Put it behind an external Application Load
   Balancer with IAP: the api has no user authentication of its own.

### Known gaps

- Not deployed or tested on a Google Cloud project in this repository: the
  manifests follow the Cloud Run YAML reference (`serving.knative.dev/v1`), and
  only the Toolbox catalogs were run, locally, against the real binary.
- Analyses write their rasters to the instance's disk and run in background
  threads, so the api runs as one instance with CPU always allocated. Shared
  storage for the outputs (Cloud Storage) and a job queue are not implemented.
- The frontend is not part of the blueprint (a static build behind the same
  load balancer would do).
