# One-tool LangGraph example

This fixture runs a deterministic LangGraph planner and calls its embedded
`add_numbers` tool. The synthetic [task](task.json) yields
`{"value":42,"tool":"add_numbers"}`, emits a `tool.completed` event and reports
zero model cost. It requires no provider credentials.

## Build and approve the image locally

Use the same dedicated Linux Docker host as the [standalone install](../../../README.md).
The local registry is reachable through the host's loopback address. Start it
before building the sample. Run the commands from the committed source checkout,
using the same local Docker Engine as the installer.

```sh
python3 tools/install.py up --sample-registry
umask 077
sample=$(mktemp -d)
example=platform/examples/langgraph-agent
python3 tools/stage_context.py langgraph "$sample/context"
repository=127.0.0.1:55000/dxscale/langgraph
tag="$repository:$(git rev-parse HEAD)"
sample_docker() {
  env -u DOCKER_CONTEXT -u DOCKER_HOST docker --host unix:///var/run/docker.sock "$@"
}
sample_docker build --tag "$tag" "$sample/context"
sample_docker push "$tag"
```

Copy the `sha256:…` manifest digest printed by the push. Set `digest` to
that value in the following commands. The server approval and deploy manifest
must use the same immutable reference.

```sh
: "${digest:?Set digest to the sha256 manifest digest from docker push}"
image="$repository@$digest"
sample_docker pull "$image"
sed "s|SAMPLE_IMAGE_DIGEST|$image|" "$example/dxscale.yaml.example" > "$sample/dxscale.yaml"
python3 tools/install.py up --sample-registry --trusted-worker \
  --approved-image "$image" --sample-image "$image"
```

For a headless install, include `--headless` in both `up` commands. If you set a
custom install state directory, use it throughout. Add the other approved
references to the same `up` command when authorizing multiple images. The `--sample-image`
flag selects which of those exact approved references the console sample uses.

## Run the sample

In the console, use **Deploy sample** to deploy the configured fixture. To
deploy manually, use the name `langgraph-add-numbers`, the
approved image reference and entrypoint `["python", "/opt/agent/agent.py"]`.
Choose that agent and version in **Launch run**, leave the session field empty to
create a session and submit the contents of [task.json](task.json) as the task
text. Open the saved run to inspect the result and event.

Through the CLI, deploy the generated manifest and create a session.

```sh
python3 tools/install.py cli deploy "$sample/dxscale.yaml"
python3 tools/install.py cli session
```

Set `version_id` and `session_id` from the two responses. Submit the task and set
`run_id` from the returned run before reading events and the final result.

```sh
python3 tools/install.py cli run "$session_id" "$version_id" --task "$(cat "$example/task.json")"
python3 tools/install.py cli events "$run_id"
python3 tools/install.py cli status "$run_id"
```

The event stream ends when the run reaches a terminal state. A successful sample
shows status `completed`, the result value `42` and a `tool.completed` event for
`add_numbers`.

## Run the contract tests without Docker

From the source root, use Python 3.12 or 3.13 and a fresh virtual environment.

```sh
fixture_env=$(mktemp -d)
python3 -m venv "$fixture_env"
"$fixture_env/bin/python" -m pip install --require-hashes --only-binary=:all: \
  -r platform/examples/langgraph-agent/requirements.txt
PYTHONPATH=platform/src "$fixture_env/bin/python" -B -m unittest discover \
  -s platform/examples/langgraph-agent -v
```

These fixture tests exercise the real tool, verify the managed result and event
schemas, reject invalid input without echoing it and preserve a terminal result
on repeated invocation.
