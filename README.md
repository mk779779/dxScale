# dxScale source snapshot

This publicly viewable snapshot includes the managed-agent API, CLI, browser console, database migration, dispatcher, Docker worker and a synthetic LangGraph example. The dxScale project source has no separate project license. [Third-party attribution](THIRD_PARTY_NOTICES.md) covers the retained browser notices and records the dependency review still needed for distribution.

## Local Docker installation

On a dedicated Linux Docker host, check out the reviewed public commit you intend to run. From the checkout root:

```sh
python3 tools/install.py up
python3 tools/install.py probe
```

Open [the local console](http://127.0.0.1:58000/console/) and enter the API key from the private operator file printed by the installer. For an API/CLI-only build, use `up --headless` and `probe --headless`. See the [operator guide](docs/local-install.md) for host requirements, the first workspace, trusted execution, backup, restore and teardown.

## Provider-free example

The [one-tool LangGraph fixture](platform/examples/langgraph-agent/README.md) exercises the managed execution contract. It adds two integers to produce 42 and emits a tool event without model credentials. The fixture guide shows how to package, approve and run it through the local platform.

## Engine API

Use the [v1 engine contract](platform/docs/engine-api-v1.md) to register an approved image, submit a run and reopen saved activity from a console or headless client. A running engine serves the OpenAPI document at `/openapi.json`.

## Source checks

GitHub Actions runs platform tests and validates the console with type checks, tests and a build for pull requests to `main` and pushes to `main`. Build output stays on the runner.

Run the platform Python tests with `cd platform && uv run --frozen pytest -q`. Run console checks with `cd platform/console && npm ci --ignore-scripts && npm run typecheck && npm test && npm run build` in a Node 22 environment. Only the exact committed entries in [the build context manifest](tools/build-contexts.json) are staged for image builds.
