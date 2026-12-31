# Standalone qualification probe

Run the probe inside the dedicated disposable Linux VM used for the [local platform preview](../../README.md). Use the public source candidate, the synthetic LangGraph example from the reviewed fixture commit, and two fresh synthetic workspaces. The probe uses Python 3.12+ and talks directly to IPv4 loopback. It uses the normal public API and console projections. Keep provider credentials out of the VM and verify the approved fixture can execute under the reviewed worker egress policy.

This probe covers the trusted, approved immutable image path present at baseline `8c95956f7e5dd16a3cb6b6f7175abd58382bcb18`. Review and qualify the installer, recovery, console and API heads before combining evidence for this milestone. Signed-in source import and imported-agent sandboxing require follow-on qualification. [Installer and recovery #6](https://github.com/mk779779/dxscale-source/issues/6), [operator console #7](https://github.com/mk779779/dxscale-source/issues/7), [engine API #4](https://github.com/mk779779/dxscale-source/issues/4).

## Fresh boot and provenance

1. Use the reviewed installer procedure from a clean VM. For baseline preview work, use the root README and the reviewed immutable digest of the [LangGraph example image](../../platform/examples/langgraph-agent/README.md). Add that specific reference to `DXSCALE_APPROVED_AGENT_IMAGES` and enable the operator-controlled `trusted-worker` profile only in the isolated preview VM. Record image and worker readiness and confirm only the expected ports bind to loopback.
2. Record UTC time, VM OS and architecture, Docker and Compose versions, installed public commit, fixture source commit, platform image ID, fixture image digest, and resolved service image digests. Record the commands, exit codes and redacted diagnostic lines in a separate operator log. Collect selected image ID or digest fields from Docker inspections and avoid storing rendered configuration or full inspect output, which can contain credentials.
3. Provision the workspaces with the reviewed installer procedure. In the current preview, use the `preview` function and private `preview_dir` from the root README to capture each bootstrap JSON directly in a private file.

   ```sh
   umask 077
   qualification_dir=$(mktemp -d "$preview_dir/qualification.XXXXXX")
   preview exec -T api python -m dxscale.services.bootstrap --name qualification-owner \
     > "$qualification_dir/owner.json"
   preview exec -T api python -m dxscale.services.bootstrap --name qualification-other \
     > "$qualification_dir/other.json"
   ```

## API and signed-in browser

Set `qualification_source`, `qualification_fixture_source`, `qualification_platform_id`, and `qualification_fixture_image` to the exact observed identifiers. The platform ID is the running container's `sha256:…` image ID. The fixture image is the repository-qualified `image@sha256:…` registered for execution. Run these commands from the public checkout.

```sh
qualification_probe() {
  qualification_phase=$1
  shift
  python3 -B tools/qualification/probe.py "$qualification_phase" --confirm-disposable \
    --owner-key-file "$qualification_dir/owner.json" \
    --other-key-file "$qualification_dir/other.json" \
    --source-sha "$qualification_source" --fixture-source-sha "$qualification_fixture_source" \
    --platform-image-id "$qualification_platform_id" --fixture-image "$qualification_fixture_image" \
    "$@"
}
qualification_probe api --receipt "$qualification_dir/api.json"
```

Use `--port` for an alternate install port bound to `127.0.0.1`. The API phase verifies that deployment rejects mutable and unapproved image references, registers the approved fixture version and launches one run. It verifies that the same submission with the same idempotency key retains its run ID and that a changed task with the same key is rejected. It checks the saved result, release digest, session/agent bindings, tool event, and managed `report.json` download. It validates both bootstrap credentials against distinct tenant IDs and checks that the second credential cannot read the first workspace's agent, version list, session, run, event stream, or report.

For browser evidence, sign into `http://127.0.0.1:58000/console/` from inside the VM as the owner workspace through the configured sign-in path. With the baseline console, open **Deploy an agent**, use a new agent name and the approved fixture image, enter `["python","/opt/agent/agent.py"]` as the entrypoint, and leave allowed tools empty. The fixture uses a local LangGraph tool. Set the deployment and run limits compatibly. The API probe uses a 120-second timeout, 512 MiB memory and a $0.01 budget ceiling. Choose **Launch a run**, select the saved version, create a new session, and submit `{"a":2,"b":40}` as the task. Observe the completed result of 42, one tool event and zero cost, then reopen the run from **Runs**. Sign in separately as the second workspace and attempt to open the same run URL. Record what the browser showed without capturing credentials. Copy the owner run UUID from the browser into `qualification_console_run_id` and cross-check it:

```sh
qualification_probe console --run-id "$qualification_console_run_id" \
  --receipt "$qualification_dir/console.json"
```

The `console` phase reads the supplied run and proves its server state. The signed-in browser actions, including where the run originated, belong in the operator log. For a later source-import candidate, follow the reviewed signed-in import and builder procedure and record the imported source/ref, built digest and isolated runtime evidence.

## Restart and backup/restore readback

Use the same pre-restart or pre-backup `api.json` or `console.json` baseline for both readbacks. Use the console baseline as well when qualifying the browser path.

1. Restart the reviewed installation while retaining its persistent volumes. For the current preview the operator can use `preview --profile trusted-worker down` followed by `preview --profile trusted-worker up --detach --wait` in its authorized VM. Record the old/new container identities and volume continuity. Reopen the same run in the signed-in browser. Capture the exact commands, exit codes and browser observations in the restart log.
2. Run the reviewed backup procedure against the synthetic install and restore to an independently initialized disposable VM or project with fresh storage. Record the source and destination storage identities, exact backup/restore commands and artifact checksums, covered stores and observed recovery time. Point the readback at that destination's local port and use the restored bootstrap identities. Confirm that it is serving the restored state from destination storage. Keep the source and destination evidence distinct.
3. Set each evidence SHA variable below to the SHA-256 of its corresponding redacted operator log. These digests link operator evidence. The probe compares the saved run, release, events and downloaded report bytes against the baseline and repeats access checks.

```sh
qualification_probe after-restart --baseline "$qualification_dir/console.json" \
  --operator-evidence-sha256 "$qualification_restart_log_sha" \
  --receipt "$qualification_dir/after-restart.json"
qualification_probe after-restore --baseline "$qualification_dir/console.json" \
  --operator-evidence-sha256 "$qualification_restore_log_sha" \
  --receipt "$qualification_dir/after-restore.json"
```

If the reviewed backup/restore procedure or a fresh destination is pending, leave the restore result pending. A report match establishes readback for the sampled fixture only. Record broader backup coverage, including Temporal and workspace/execution state, from the reviewed operator procedure.

Receipts contain scoped check names, operator-supplied candidate identifiers, synthetic workspace/fixture IDs, timestamps, deterministic result, and content hashes. Keep them with the private bootstrap files and operator logs. The script never follows redirects and the report comes from the same-origin authenticated console download. A failed probe exits nonzero and retains its completed checks and any known IDs in its new receipt. Read the receipt before retrying a mutating API phase. Use a new receipt for each attempt. The probe bounds each HTTP request and waits at most 150 seconds for a terminal run by default.

## Offline harness checks

```sh
python3 -B -m unittest discover -s tools/qualification -v
```
