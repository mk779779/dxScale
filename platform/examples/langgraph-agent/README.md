# One-tool LangGraph example

The example runs a deterministic LangGraph planner and executes the local `add_numbers` tool through `ToolNode`. The synthetic request `{"a":2,"b":40}` produces the value 42, emits one `tool.completed` event and reports zero model cost. The fixture uses no model credentials.

## Run the contract tests

Run from the source candidate root with a fresh Python 3.12 or 3.13 environment.

```sh
fixture_env=$(mktemp -d)
python3 -m venv "$fixture_env"
"$fixture_env/bin/python" -m pip install --require-hashes --only-binary=:all: \
  -r platform/examples/langgraph-agent/requirements.txt
PYTHONPATH=platform/src "$fixture_env/bin/python" -B -m unittest discover \
  -s platform/examples/langgraph-agent -v
```

The tests exercise the real tool, validate the managed result and event schemas, reject invalid input without echoing it, and preserve the terminal result on a repeated invocation.

## Image input

Stage the exact committed example inputs with `python3 tools/stage_context.py langgraph DESTINATION`. The Dockerfile requires `PYTHON_IMAGE` to be set to a reviewed digest-pinned Python image. Use an isolated, authorized builder and an operator-approved immutable image digest to test the trusted execution path. The managed runner supplies a request in `/run/dxscale/request.json` and collects `events.jsonl` and `result.json` in its run-specific workspace directory. Signed-in source import and the imported-agent sandbox remain qualification gates.

For a direct build in the disposable VM, the platform's pinned Python base can be supplied as follows.

```sh
fixture_stage=$(mktemp -d)
python3 tools/stage_context.py langgraph "$fixture_stage/context"
docker --context "$preview_context" build \
  --build-arg PYTHON_IMAGE=python:3.12-slim-bookworm@sha256:935c3c5b12357a7e10caa9c1e6ca5692344d97cf229832ef584be2cec9fc03df \
  --tag dxscale-langgraph-review:local "$fixture_stage/context"
```

The local build tag is useful for inspection. The managed worker uses an authorized immutable registry digest.
