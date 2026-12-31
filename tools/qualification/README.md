# Standalone qualification probe

Use a dedicated disposable Linux Docker host, the reviewed integrated public
source commit and two fresh synthetic workspaces. The probe requires Python 3.12+
and calls the API and console projections on IPv4 loopback. Keep provider
credentials out of the host and run only the reviewed local LangGraph image.

The candidate must include the installer and recovery procedures in
`docs/local-install.md`, the installer’s `--sample-image` option, the approved
sample API and the console’s **Sample agents** panel. If these are pending on
main, use the reviewed combined candidate and record each contributing SHA.
[Installer and recovery #6](https://github.com/mk779779/dxscale-source/issues/6),
[operator console #7](https://github.com/mk779779/dxscale-source/issues/7),
[engine API #4](https://github.com/mk779779/dxscale-source/issues/4).

## Fresh boot and provenance

From the reviewed checkout on the Linux host, use a fresh state directory and
the same system Docker daemon for the installer, fixture and inspection.

```sh
set -eu
umask 077
qualification_dir=$(mktemp -d)
state="$qualification_dir/install"
source_sha=$(git rev-parse HEAD)
fixture_source_sha=$source_sha
example=platform/examples/langgraph-agent
repository=127.0.0.1:55000/dxscale/langgraph
tag="$repository:$fixture_source_sha"

install_dxscale() { python3 tools/install.py --state-dir "$state" "$@"; }
dock() { env -u DOCKER_CONTEXT -u DOCKER_HOST docker --host unix:///var/run/docker.sock "$@"; }

install_dxscale up --sample-registry
python3 tools/stage_context.py langgraph "$qualification_dir/fixture"
dock build --tag "$tag" "$qualification_dir/fixture"
dock push "$tag"
```

Set `digest` to the manifest `sha256:…` printed by the push. Start the worker
with that digest as both the approved image and the console sample image.

```sh
image="$repository@${digest:?Set digest from the registry push}"
dock pull "$image"
start_sample() {
  install_dxscale up --sample-registry --trusted-worker \
    --approved-image "$image" --sample-image "$image"
}
start_sample
install_dxscale probe
install_dxscale ps

compose_project=$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["project"])' \
  "$state/credentials/installation.json")
api_container() {
  dock ps --no-trunc --quiet --filter "label=com.docker.compose.project=$compose_project" \
    --filter label=com.docker.compose.service=api
}
api_image_id() {
  container=$(api_container)
  if manifest=$(dock inspect --format '{{.ImageManifestDescriptor.Digest}}' "$container" 2>/dev/null) \
      && printf '%s\n' "$manifest" | grep -Eq '^sha256:[a-f0-9]{64}$'; then
    printf '%s\n' "$manifest"
  else
    dock inspect --format '{{.Image}}' "$container"
  fi
}
api=$(api_container)
platform_image_id=$(api_image_id)
owner_json="$state/credentials/operator.json"
other_json="$qualification_dir/other.json"
dock exec "$api" python -m dxscale.services.bootstrap --name qualification-other > "$other_json"
```

Use the installer’s first operator JSON as the owner credential. Bootstrap the
second workspace once and retain both files privately for recovery. Record UTC
time, Linux version and architecture, Docker and Compose versions, installer
revision, fixture source SHA, API runtime image digest and fixture manifest digest.
When Docker exposes the runtime manifest, use it for the restart comparison and
record the attestation-bearing image index separately. Include the resolved
service image IDs and repository digests, ready services, actual
loopback port bindings and the worker’s reviewed network policy. Record
commands, exit statuses and redacted observations. Select inspection fields
individually and keep credentials, archives and raw configuration private.

## API, CLI and signed-in console

```sh
qualification_probe() {
  phase=$1
  shift
  python3 -B tools/qualification/probe.py "$phase" --confirm-disposable \
    --owner-key-file "$owner_json" --other-key-file "$other_json" \
    --source-sha "$source_sha" --fixture-source-sha "$fixture_source_sha" \
    --platform-image-id "$platform_image_id" --fixture-image "$image" "$@"
}
qualification_probe api --receipt "$qualification_dir/api.json"
```

The API phase rejects mutable and unapproved image references, registers the
approved release and invokes it. It verifies idempotent replay, a changed-task
conflict, the saved result and event, and download of the managed `report.json`.
It verifies the second workspace cannot read the owner’s agent, versions,
session, run, console details, event stream or report.

For CLI parity, deploy the same digest through the packaged CLI, invoke the
fixture in a fresh session, and record completion, result 42 and the tool event.

```sh
sed "s|SAMPLE_IMAGE_DIGEST|$image|" "$example/dxscale.yaml.example" \
  > "$qualification_dir/dxscale.yaml"
json_id() { python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["id"])' "$1"; }

install_dxscale cli deploy "$qualification_dir/dxscale.yaml" > "$qualification_dir/cli-version.json"
install_dxscale cli session > "$qualification_dir/cli-session.json"
install_dxscale cli run "$(json_id "$qualification_dir/cli-session.json")" \
  "$(json_id "$qualification_dir/cli-version.json")" --task "$(cat "$example/task.json")" \
  --timeout-seconds 120 --memory-mb 512 --max-cost-usd 0.01 \
  > "$qualification_dir/cli-run.json"
cli_run_id=$(json_id "$qualification_dir/cli-run.json")
install_dxscale cli events "$cli_run_id" > "$qualification_dir/cli-events.jsonl"
install_dxscale cli status "$cli_run_id" > "$qualification_dir/cli-status.json"
```

1. Open `http://127.0.0.1:58000/console/` on the qualification host and connect
   as the owner using its `api_key` in the **Tenant API key** field.
2. In **Sample agents**, choose **Deploy sample** on **LangGraph sample**. Edit
   **Task** to `{ "b": 40, "a": 2 }` and choose **Run sample**. Verify result
   42, zero model cost and the `tool.completed` event for `add_numbers`.
3. Reopen the run from **Runs**. Record its UUID and full loopback console URL.
   Use a separate browser context with the second workspace key and open that
   same URL. Record the denial and absence of the owner result.
4. Set `console_run_id` to the UUID from the owner browser and check the saved
   server state. Keep browser observations in the operator log.

```sh
qualification_probe console --run-id "${console_run_id:?Set the owner browser run UUID}" \
  --receipt "$qualification_dir/console.json"
```

## Restart and backup/restore readback

Keep the original passed console receipt as the baseline for both readbacks.
The probe compares candidate identifiers, workspace identities, saved run,
version, events and report bytes. Keep the baseline and both workspace keys
with the private operator evidence.

1. Drain runs and record the source container and volume identities. Run
   `install_dxscale down`, then `start_sample` using the same state, and
   `install_dxscale probe`. Record volume continuity, new container IDs and
   the observed API image ID. In the owner browser, reopen the same saved
   run URL and record result 42 and the original run ID.
2. Follow the stopped backup and clean host restore in `docs/local-install.md`.
   Use the same absolute `state` path and installing UID on a separate clean
   Linux Docker host or VM. Record the destination daemon and prove its
   state path and volumes are absent before restoring. Record source and
   destination storage identities, exact commands and exit statuses, archive
   checksums and recovery time. Include the metadata and Temporal databases,
   object data, sample registry, worker directories and credentials.
3. At the restored destination, use the original operator and second workspace
   credentials over private transfer. From the recorded public source commit,
   inspect and record the actual destination API image ID. A clean restore may
   rebuild the API image. Repeat the browser read on the destination loopback
   and run the readback there.
   Confirm the restored stores are mounted on the destination before recording
   a pass. Leave restore qualification pending if independent storage,
   candidate identity or readback is unverified.

Save the redacted logs as `restart.log` on the source and `restore.log` on the
destination, in each host’s private `qualification_dir`. For restore, transfer
the original `console.json` there and re-establish the shell variables and
functions using the restored state and recorded candidate. Pass `--port` if the
reviewed loopback target uses a port other than 58000.

```sh
test "$(api_image_id)" = "$platform_image_id"
restart_log_sha=$(sha256sum "$qualification_dir/restart.log" | cut -d ' ' -f 1)
qualification_probe after-restart --baseline "$qualification_dir/console.json" \
  --operator-evidence-sha256 "$restart_log_sha" \
  --receipt "$qualification_dir/after-restart.json"
```

```sh
platform_image_id=$(api_image_id)
restore_log_sha=$(sha256sum "$qualification_dir/restore.log" | cut -d ' ' -f 1)
qualification_probe after-restore --baseline "$qualification_dir/console.json" \
  --operator-evidence-sha256 "$restore_log_sha" \
  --receipt "$qualification_dir/after-restore.json"
```

Receipts cover the sampled approved-image fixture. They include synthetic IDs,
candidate identifiers, timestamps, results and content hashes. Keep them
private, and share redacted evidence. A failed probe exits nonzero and retains
its completed checks and known IDs. Read its receipt before retrying a mutating
API phase and use a new receipt path for each attempt.

## Qualify an authored agent and reopen its saved run

Follow [the LangGraph authoring guide](../../platform/examples/langgraph-agent/README.md)
through offline checking, committing the multiplication edit in the copied
project, building and pushing the image, and starting the worker. Keep the
candidate platform commit and the edited starter commit separate in the
evidence. Set `image` to the pushed manifest digest reference. Use a dedicated
installation and the exact same `start_worker` function on both starts. The
console can inspect custom runs with the built-in sample unconfigured.

Reuse the setup from **Fresh boot and provenance** beginning at
`compose_project=$(...)` to capture the API image ID and bootstrap the second
workspace. Use the authoring guide's existing `state`, `dock`, and
`install_dxscale` definitions. From the candidate platform checkout, set:

```sh
qualification_dir=$work
source_sha=$(git rev-parse HEAD)
fixture_source_sha=$(git -C "$project" rev-parse HEAD)
```

Define `qualification_probe` as above. To qualify the approved-image API and
record the saved run UUID, run:

```sh
qualification_probe api --case custom-multiply --receipt "$qualification_dir/custom-api.json"
custom_run_id=$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["ids"]["run"])' \
  "$qualification_dir/custom-api.json")
```

If you already used the guide's CLI to deploy and invoke the custom image, you
can use that run's UUID as `custom_run_id` and begin with the console readback.
Use the same `{"a": 2, "b": 40}` task, the approved digest, and a fresh session
with one run. The `api` phase additionally exercises policy denials and replay.

1. In the browser, open `http://127.0.0.1:58000/console/#runs/<custom_run_id>`
   and connect using the owner tenant API key. Confirm **Run details** shows
   the same UUID, **Completed** and cost `$0`. In **Output**, check the nested
   `result` object for `{"tool":"multiply_numbers","value":80}`.
2. In **Events**, check the `tool.completed` row for payload
   `{"tool":"multiply_numbers","call_id":"multiply-1"}`. Record the
   observed UUID, output and event without recording the key. The API probe
   also checks the event key `langgraph:multiply-1` and the managed
   `report.json` contents.
3. Record the browser observations and capture a baseline from the same run.

```sh
qualification_probe console --case custom-multiply --run-id "$custom_run_id" \
  --receipt "$qualification_dir/custom-console.json"
```

Drain runs, then run `install_dxscale down`, `start_worker` and
`install_dxscale probe`. Open the same run URL in a fresh browser context and
repeat the owner check for UUID, cost, output and tool event. Record source and
restarted container and volume identities and the browser observations in
`$qualification_dir/restart.log`. A restart readback retrieves the existing
run, including its version, event history and report bytes.

```sh
test "$(api_image_id)" = "$platform_image_id"
restart_log_sha=$(sha256sum "$qualification_dir/restart.log" | cut -d ' ' -f 1)
qualification_probe after-restart --case custom-multiply \
  --baseline "$qualification_dir/custom-console.json" \
  --operator-evidence-sha256 "$restart_log_sha" \
  --receipt "$qualification_dir/custom-after-restart.json"
```

## Offline harness checks

```sh
python3 -B -m unittest discover -s tools/qualification -v
```

## Headless engine release qualification

Use the release harness on a disposable Linux Docker host or hosted Linux CI
runner with Docker Engine 28+, Compose 2.24.4+ and Python 3.12+. Reserve TCP
ports 58000, 59000 and 55000 on loopback. The source checkout must contain both
reviewed commits, with the baseline an ancestor of the candidate. Supply the
headless engine image references by manifest digest, their recorded Alembic
heads and the source commits matching the images' OCI revision labels. The
host daemon must be able to pull both engine digests. When using a throwaway
registry to hand off the release artifacts, use a separate port and preserve
the archive manifest digests in the registry.

```sh
umask 077
evidence=$(mktemp -d)
python3 -B tools/qualification/release.py --confirm-disposable \
  --baseline-source "$baseline_source" --baseline-image "$baseline_image" \
  --baseline-migration "$baseline_migration" \
  --candidate-source "$candidate_source" --candidate-image "$candidate_image" \
  --candidate-migration "$candidate_migration" \
  --receipt "$evidence/release.json"
```

The harness uses each commit's installer Compose definition, overriding the
engine services with the supplied digests and disabling image builds in
Compose. It builds the baseline commit's approved provider-free LangGraph
fixture, registers it in the loopback registry and runs it in a synthetic
workspace. An upgrade pass requires the candidate's migration to complete,
its recorded Alembic head to match, the original volumes to stay mounted and
the original workspace, run, Temporal history, events and report bytes to
remain readable. It also runs the same fixture after the upgrade and checks
second-workspace isolation.

The stopped candidate is backed up and restored into a newly named Compose
project with distinct database, Temporal, object and registry volumes and
worker paths. The harness checks archive hashes, restores private synthetic
credentials, and verifies both saved runs on the candidate digest. It tears
down its own projects and deletes scratch backups. The owner-only receipt
contains exact source, image and schema identifiers, archive hashes, fixture
evidence and cleanup status. Keep the receipt private except for approved
redacted evidence.

For the first release, a headless image built from the reviewed prior public
commit may serve as an unreleased control. An equal Alembic head checks that
the migration step can run against existing data. A pair whose heads differ
provides evidence that the specific migration chain ran against the fixture.
For later releases, use the actual supported prior release digest and metadata.
The hosted check uses separate storage on one Docker daemon. The standalone
probe above describes clean-host recovery and signed-in browser qualification.
