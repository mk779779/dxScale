# Build your first custom LangGraph agent

The starter calls one LangGraph tool without a model provider. The task in
[task.json](task.json) passes two integers to `add_numbers`, which returns 42 and
emits a `tool.completed` event. This guide changes the tool to multiplication,
deploys the changed image and reopens the saved run after an installation restart.

Use a reviewed dxScale source checkout, Git, uv and Python 3.12 or 3.13.
For the deployment steps, use a dedicated Linux Docker host and follow the host
requirements in the [local install guide](https://github.com/mk779779/dxScale/blob/main/docs/local-install.md).
The walkthrough uses the local operator workspace and loopback registry. A
provider account, hosted dxScale account and GitHub App are unnecessary.

## Copy and edit the starter

Run from the dxScale checkout root. The copy is a separate project. You can also
copy the directory into an existing agent repository and use its Git workflow.

```sh
umask 077
work=$(mktemp -d)
project="$work/langgraph-agent"
cp -R platform/examples/langgraph-agent "$project"
git -C "$project" init
```

In your copy, make these changes.

1. In `agent.py`, rename `add_numbers` to `multiply_numbers` throughout the file,
   change the return expression from `a + b` to `a * b`, update the tool docstring
   to describe the product and set `TOOL_CALL_ID` to `"multiply-1"`.
2. In `dxscale.yaml.example`, set the name to `langgraph-multiply-numbers` and
   update the description to say that the agent multiplies two integers.
3. In `samples/result.json`, set the result to
   `{"value":80,"tool":"multiply_numbers"}`. In `samples/events.jsonl`, change
   `event_key` to `langgraph:multiply-1` and the payload to
   `{"tool":"multiply_numbers","call_id":"multiply-1"}`. The input stays
   `{"a":2,"b":40}`.

## Validate before building

Check the project and the synthetic execution samples from the dxScale checkout.

```sh
uv run --project platform --locked dxscale check-agent "$project" --samples "$project/samples"
```

The checker reads the entrypoint, dependency lock and execution samples without
starting an engine or running the agent. The sample request's digest is
synthetic. Set the actual digest in the deployment manifest after publishing.
The first `uv run` may download the locked CLI dependencies. A pass reports
`"status":"passed"` and `"events_checked":1`. For example, an event with schema
version 2 produces `events.jsonl line 1 schema_version must be 1`. Correct
the indicated field and rerun the checker. The checker also supports managed
LangGraph projects with entrypoints under `/app`. For projects that bundle a
wheelhouse, add `--require-staged-wheels` to check for a nonempty `wheels/`
directory of wheel files.

Exercise the real tool in a separate Python environment. These tests compare the
emitted result and event against the samples, validate the example task, check
the error path and verify that a repeated invocation preserves the saved files.

```sh
uv venv --python 3.12 "$work/agent-env"
uv pip install --python "$work/agent-env/bin/python" \
  --require-hashes --only-binary=:all: -r "$project/requirements.txt"
"$work/agent-env/bin/python" -B -m unittest discover -s "$project" -v
git -C "$project" add .
git -C "$project" commit -m "Multiply two integers with LangGraph"
```

## Build and admit the immutable image

On the Linux host, from the dxScale checkout root, use a private installation
state directory and the same system Docker daemon as the installer. The
`--sample-registry` name refers to the installer's optional loopback registry,
which can also hold your custom image.

```sh
state="$work/install"
install_dxscale() { python3 tools/install.py --state-dir "$state" "$@"; }
dock() { env -u DOCKER_CONTEXT -u DOCKER_HOST docker --host unix:///var/run/docker.sock "$@"; }

install_dxscale up --sample-registry
repository=127.0.0.1:55000/dxscale/langgraph-multiply-numbers
tag="$repository:$(git -C "$project" rev-parse HEAD)"
git -C "$project" archive HEAD Dockerfile agent.py requirements.txt | dock build --tag "$tag" -
dock push "$tag"
```

The build context contains the three committed runtime files.
Set `digest` to the manifest digest printed by `docker push`, including its
`sha256:` prefix. Pull the reviewed digest into the worker's Docker daemon and
use its exact reference in the approval and deploy manifest.

```sh
image="$repository@${digest:?Set digest from docker push}"
dock pull "$image"
sed "s|SAMPLE_IMAGE_DIGEST|$image|" "$project/dxscale.yaml.example" > "$work/dxscale.yaml"

start_worker() {
  install_dxscale up --sample-registry --trusted-worker --approved-image "$image"
}
start_worker
install_dxscale probe
```

The operator reviews and approves the image. Include one `--approved-image`
for each permitted image when starting the worker. If you use an existing
installation, use its state directory and include its approved references.
The [local install guide](https://github.com/mk779779/dxScale/blob/main/docs/local-install.md#run-approved-images)
covers trusted-worker access and how to configure the built-in sample.

## Deploy, run and reopen

```sh
json_id() { python3 -c 'import json, sys; print(json.load(sys.stdin)["id"])'; }
version_id=$(install_dxscale cli deploy "$work/dxscale.yaml" | json_id)
session_id=$(install_dxscale cli session | json_id)
run_id=$(install_dxscale cli run "$session_id" "$version_id" \
  --task "$(cat "$project/task.json")" --timeout-seconds 120 --memory-mb 512 --max-cost-usd 0.01 \
  | json_id)
install_dxscale cli events "$run_id"
install_dxscale cli status "$run_id"
```

The events command reads through completion. Expect status `completed`, zero
model cost, a result of `{"value":80,"tool":"multiply_numbers"}` and a
`tool.completed` event for `multiply_numbers` with call ID `multiply-1`.
With the [engine API](https://github.com/mk779779/dxScale/blob/main/platform/docs/engine-api-v1.md#register-and-run-an-approved-image),
publish the same image and entrypoint, then create a session and submit the task.
Create a new session when invoking a different version.

Sign in to the [local console](http://127.0.0.1:58000/console/) using the
installation's operator key. Open **Runs** and select the run with the returned
ID. Check **Output** and **Events**, then save the run page URL. After it
completes and any other work drains, restart with the same installation state.

```sh
install_dxscale down
start_worker
install_dxscale probe
```

Reopen the saved URL, signing in with the same workspace key if prompted.
Verify the original run ID, result and tool event in the console.

## Managed execution contract v1

| Surface | Starter behavior |
| --- | --- |
| Entrypoint | The operator deploys `["python", "/opt/agent/agent.py"]`. The manifest, Dockerfile and sample request use the same command. The offline checker supports this starter layout. |
| Request | dxScale mounts the read-only `/run/dxscale/request.json`. The starter reads `run_id` and `task`. The latter is a string containing a JSON object with exactly `a` and `b`, both integers in the inclusive range −1,000,000 to 1,000,000. |
| Output | The worker creates `/workspace/.dxscale/runs/<SHA-256 of the UTF-8 run ID>/`. The agent atomically publishes one `result.json` there with terminal `status`, nonnegative `cost_usd` and the output object in `result`. Malformed tasks produce `failed` with `error_code: invalid_task` and zero cost. |
| Tool event | Append one newline-terminated JSON object per event to `events.jsonl` in the run directory. Each record includes `schema_version: 1`, a stable `event_key` unique within the run, a `type` and an object `payload`. See [the sample event](samples/events.jsonl). The embedded LangGraph tool is Python code packaged in the image. Engine-governed tools have a separate allowlist in the manifest. |
| Dependencies | `requirements.in` lists the requested packages and `requirements.txt` pins them with SHA-256 hashes. After editing dependencies, regenerate the lock on Python 3.12 with `uv pip compile --python-version 3.12 --generate-hashes requirements.in -o requirements.txt` from the project directory. The Dockerfile pins its Python base image and installs only hashed binary wheels. |
| Secrets | Keep provider credentials out of the image, manifest, task, samples, source, output and events. Provider-backed runs require a separate operator-managed grant. This walkthrough uses zero provider credentials. |
