# Engine API v1

The engine serves its OpenAPI 3.1 document at `GET /openapi.json`. The `/v1` path selects the API major version. OpenAPI's `info.version` identifies the engine release. The lifecycle below uses operator-approved images.

## Workspace identity

Send `Authorization: Bearer <workspace-api-key>` over a trusted local connection or HTTPS. The key supplies one workspace and its roles. For downstream apps, issue separate least-privilege keys per workspace from a tenant admin. An app validates its own user session before selecting an engine key. Keep those keys on the server.

| Roles | Operations |
| --- | --- |
| `viewer`, `runner`, `deployer`, `admin` | Read agents, versions, sessions, runs, events, artifacts and the sample catalog. |
| `deployer`, `admin` | Register agents, publish versions and deploy the configured sample. |
| `runner`, `admin` | Create sessions, submit runs and request cancellation. |

The bundled browser console also supports an optional loopback owner session. An operator configures the exact loopback origin and a server-side workspace admin credential file. `POST /v1/console/session` from that origin returns `{"mode":"local_admin"}` and an HttpOnly, SameSite=Strict cookie. It is scoped to the configured admin's workspace and the console's lifecycle routes. Keep requests same-origin and reopen the cookie session on expiration or API process restart. An explicit Authorization header takes precedence. Use bearer keys for service integrations.

## Register and run an approved image

| Method and path | Request | Success |
| --- | --- | --- |
| `POST /v1/agents` | JSON `name`. Names are unique within a workspace. | **201** with `id`, `agent_id` and `name`. |
| `POST /v1/agents/{agent_id}/versions` | JSON `image` and `entrypoint`. Optional `allowed_tools`, `manifest`, `limits` and `source_build`. | **201** with `id`, `agent_version_id`, `agent_id`, `image`, `entrypoint`, `allowed_tools` and the admitted `source_build` when supplied. |
| `POST /v1/sessions` | JSON `{}`. | **201** with `id`, `session_id` and `workspace_key`. |
| `POST /v1/sessions/{session_id}/runs` | JSON `agent_version_id`, `task` and optional `limits`. Send a nonblank `Idempotency-Key` of 1–200 characters. | **202** with the current run projection, including the stable `run_id` and `events_url`. |
| `POST /v1/runs/{run_id}/cancel` | No request body is required. | **202** with the current run projection. Poll for terminal status after cancellation is requested. |

Use the full OCI reference with an `@sha256:` digest. The engine checks this exact reference against the operator's configured allowlist when publishing a version. `entrypoint` is an argument array. Requested tools must fit workspace policy, and run limits must fit the published version's ceilings.

Save the returned version ID. The first admitted run pins the session to that version, even if execution later fails or is cancelled. Each run keeps the version ID and its immutable image and execution configuration. Publishing another version leaves the existing session pinned. Use a new session for a different version.

Run submission uses an idempotency key. Keep the original key and request across network timeouts. The key is workspace-wide and an exact retry compares the session, version, task and normalized limits, including defaults. An exact retry returns the existing run's **current** projection with 202 even after it reaches a terminal state. A different normalized request with the same key returns 409. When a workspace has already used the key, that conflict is evaluated before resolving the newly supplied session or version. Independent workspaces can use the same key. For an interrupted deploy, reuse the saved agent ID or find it through agent history before publishing a version.

An attempt to create an agent with an existing name can surface an internal server error. After an ambiguous create response, look up the agent by name before creating it again.

### Publish an image from a reviewed build

Set `DXSCALE_APPROVED_SOURCE_BUILDS` on the API to a JSON array of operator-reviewed entries. Each entry contains `workspace_id`, the exact full `image` reference, and a `source_build` object with these fields.

| Field | Value |
| --- | --- |
| `repository_id` | Stable, opaque repository identifier. Use 1–128 alphanumeric characters, dots, underscores or hyphens, starting with an ASCII letter or digit. |
| `commit_sha` | Full, lowercase Git commit object ID, with 40 or 64 hexadecimal characters. |
| `build_id` | Opaque build identifier, unique within the workspace. Uses the same syntax as `repository_id`. |
| `image_digest` | `sha256:` followed by 64 lowercase hexadecimal characters, matching the digest in `image`. |

Docker Compose defaults the array to `[]` and passes it to the API service. For an installation staged from a revision with source-build admission, supply the array in the environment of each `tools/install.py up` invocation alongside the existing image approval flags.

```sh
DXSCALE_APPROVED_SOURCE_BUILDS="$(cat "$bindings_file")" \
  python3 tools/install.py up --trusted-worker --approved-image "$image"
```

Set `bindings_file` to the reviewed JSON file and `image` to the exact full approved OCI reference. Supply one `--approved-image` per allowed reference. A container restart retains its configured bindings. A later `up` with the setting unset, empty, or `[]` clears source-build approval. The installer reads the command environment for this setting and runs Compose with its default environment file disabled.

Send the same `source_build` object and `image` when publishing. The bearer credential supplies the workspace, and all three values must match one binding. The image also needs to be in `DXSCALE_APPROVED_AGENT_IMAGES`. The operator binding is the evidence that the image came from the reviewed build. The API accepts an already-built image. Source checkout, build, scan and promotion happen outside this route.

Keep the original payload and agent ID across retries. While approval remains active, identical requests for one build ID in the same workspace and agent return the same version with 201. Reusing that build ID for a different version payload that passes validation, image approval and tool policy returns 409 `source_build_conflict`. Invalid provenance or an unapproved image can return 422 before the conflict check. The engine exposes admitted provenance as the top-level `source_build` field on the saved version. Manifests accompanying a source build must leave `dxscale:source-build` for engine storage.

## Deploy the configured sample

Set `DXSCALE_CONSOLE_SAMPLE_IMAGE` on the API to the published LangGraph sample image's full digest-pinned reference. Add the same reference to `DXSCALE_APPROVED_AGENT_IMAGES` on the API. The console uses the configured image, public example entrypoint and fixed execution limits. The sample needs no model-provider key.

For both sample routes, send `X-DxScale-Expected-Workspace` with the `tenant.id` from `GET /v1/console/overview`. Send the header on `POST /v1/sessions` and `POST /v1/sessions/{session_id}/runs` when issuing a request from the same console workspace. The header is optional on those two existing routes. Authentication supplies the actual workspace. A discrepancy returns 409 `workspace_mismatch` before the operation runs. Reopen the console workspace before retrying a stale action.

| Method and path | Result |
| --- | --- |
| `GET /v1/console/samples` | **200** with `items`. The approved configured item includes `id`, `name`, `description`, `example_task`, `limits`, `agent_id` and `agent_version_id`. The last two fields are null until the current reference is deployed in this workspace. If configuration is absent or unapproved, `items` is empty. |
| `POST /v1/console/samples/langgraph/deploy` | Send JSON `{}`. **200** with `agent_id` and `agent_version_id` on initial deployment and repeat calls. Unknown or unconfigured samples return 404. An invalid or unapproved configured reference returns 422 `unapproved_image`. |

The deployed agent uses the name `langgraph-sample`. If that name belongs to an existing workspace agent, deployment returns 409 `sample_name_conflict`. Once deployed, the engine owns the name for that workspace's sample record. Repeating deployment for the same exact approved image reference returns the same IDs. Changing the configured reference creates a new immutable version under the same agent. Existing runs keep their recorded versions.

Use the returned `agent_version_id` with the catalog item's `example_task` and `limits` in the ordinary run submission flow. The example task is the JSON text `{"a":2,"b":40}`.

A Kubernetes worker supports this sample using the same endpoints. Configure its
`DXSCALE_CONSOLE_SAMPLE_IMAGE` and `DXSCALE_APPROVED_AGENT_IMAGES` with the same
digest as the API. It accepts the published sample entrypoint and the two-integer
task only. Supply synthetic values because the sample input is present in the
Kubernetes Job spec until cleanup. The restricted sandbox runs on Kubernetes
1.31 or later with enforced deny-all ingress and egress, and its Jobs have no
workload credential grants or Kubernetes service account token. Keep workload
identity injection disabled in the sandbox namespace. The worker reads the typed
sample event and result from a termination message limited to 4 KiB. The engine
stores run history and the downloadable report on the configured persistence
services, independent of the Job's lifetime.

## Read saved activity

| Method and path | Result |
| --- | --- |
| `GET /v1/agents`, `GET /v1/agents/{agent_id}` | Agent summaries and version counts. `q` filters the collection by name. |
| `GET /v1/agents/{agent_id}/versions` | Immutable version records with the caller manifest, normalized limits, and any admitted `source_build` provenance. |
| `GET /v1/sessions`, `GET /v1/sessions/{session_id}` | Session summaries including the pinned `agent_version_id` once admitted. |
| `GET /v1/runs` | Run summaries. Optional `status`, `agent_id` and `session_id` filters intersect within the workspace. |
| `GET /v1/runs/{run_id}` | Stable IDs, current status, cancellation flag, saved result, creation time and event stream URL. |
| `GET /v1/console/overview` | Workspace roles, capacity and usage, resource counts, run states and recent runs. |
| `GET /v1/console/runs/{run_id}` | The core run projection plus task, limits, finish time and agent information. |
| `GET /v1/runs/{run_id}/events` | Server-sent execution events. |
| `GET /v1/runs/{run_id}/artifacts` | A JSON array of artifact metadata and retrieval links. |

Persist `run_id` and use it to reopen the saved run. States are `queued`, `running`, `completed`, `failed` and `cancelled`. The last three are terminal. `result` is nullable and `result.result` contains the workload output when present. A result can report unknown cost with `cost_usd: null`, `cost_status: "unknown"` and `budget_reservation: "held"`. Timestamps are ISO 8601 strings where available.

Paginated collections contain `items` and nullable `next_cursor`. The default `limit` is 25 and the range is 1–100. Pages are ordered by descending resource ID. Pass `next_cursor` as `after` with the same filters and workspace. An invalid or foreign cursor returns 422. A filter referencing a foreign resource returns an empty collection.

For SSE, send `Accept: text/event-stream`. The stream uses `event: execution`, a numeric `id` and JSON `data`. The JSON includes `sequence`, `event_key`, `type`, `payload`, `schema_version` and nullable `created_at`. Reconnect with `Last-Event-ID` to receive events strictly after the last sequence read. The stream drains durable events before closing on a terminal run. Fetch the saved run for the terminal result.

`GET /v1/runs/{run_id}/artifacts/{artifact_id}` returns a 307 with a short-lived `Location` and `Cache-Control: no-store`. Send engine credentials only to the engine and treat the download URL as a temporary credential. The console can instead request `GET /v1/console/runs/{run_id}/artifacts/{artifact_id}/download` for a same-origin attachment of at most 8 MiB. The engine checks workspace, run and artifact scope before accessing storage.

## Errors and retries

Service errors use `{"error":{"code":"…","message":"…"}}`. Use the code for branching and handle an unfamiliar code by HTTP status. Request-schema validation uses `{"detail":[…]}` with 422. Use a generic user message for validation failures because details can contain submitted values.

| Status | Codes and handling |
| --- | --- |
| **401** | `unauthorized` or `invalid_credentials` with `WWW-Authenticate: Bearer` for bearer authentication. The optional loopback session can return `console_session_expired`. |
| **403** | `forbidden` for role denial, `tool_policy` for workspace tool denial, `artifact_scope` for an object outside the run's storage prefix, or `console_origin` for a disallowed console origin. |
| **404** | `not_found` for a missing or foreign resource. |
| **409** | `idempotency_conflict` for a reused key with a different request, `session_version_conflict` for a different version on a pinned session, `session_busy` for an active run on that session, `workspace_mismatch` if an expected workspace differs from the authenticated workspace, or `sample_name_conflict` for a collision with the sample's agent name. |
| **413** | `artifact_too_large` for the same-origin download. |
| **422** | Request validation or a service code such as `unapproved_image`, `version_limit`, `invalid_idempotency_key`, `invalid_cursor` or `invalid_event_cursor`. |
| **429** | `concurrency_limit` or `budget_limit`. Inspect capacity or budget before retrying with the original key. |
| **502**, **504** | `artifact_unavailable` or `artifact_timeout` on the same-origin download. |

## Compatibility checks

Clients should tolerate additional response fields, event types and error codes. Keep resource identifiers opaque. The compatibility baseline is the lifecycle already consumed by the console and CLI at commit `8c95956f7e5dd16a3cb6b6f7175abd58382bcb18`. The Python suite exercises the OpenAPI contract and the HTTP lifecycle on persisted synthetic fixtures, including role and workspace scope, retries and saved run readback. Standalone Docker install and restart verification have their own acceptance procedure.
