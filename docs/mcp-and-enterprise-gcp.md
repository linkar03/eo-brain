# MCP, the analytics catalog and the Google Cloud blueprint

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

## The eight queries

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

## Local: Docker Compose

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

Any MCP client can use the same endpoint; EO Brain's own `/mcp` (port 8001)
serves the analysis tools, see `docs/mcp-demo.md`.

## Google Cloud: the same pieces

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
