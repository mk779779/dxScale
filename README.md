# dxScale

dxScale is a self-hostable platform for building and running AI agents. The goal is to let you install it on your own machine or in your own cloud, create an agent or bring your own code, and deploy, run, and inspect it through the console, API, or CLI. You operate the installation and control where your agents and run data live.

## Self-hosting roadmap

| Capability | Scope |
| --- | --- |
| Local install | Ship a reproducible Docker Compose install with an operator console and a headless option. The first qualification deploys a sample agent, runs it, and reopens the saved result after restart. See [standalone install](https://github.com/mk779779/dxScale/issues/6) and [clean-install qualification](https://github.com/mk779779/dxScale/issues/8). |
| Kubernetes | Install with Helm and operator-managed PostgreSQL, Temporal, and S3-compatible storage. See the [Kubernetes install guide](docs/kubernetes-install.md) and [qualification status](https://github.com/mk779779/dxScale/issues/14). |
| Agent development | Give developers a starter project and a documented runtime contract so they can author, validate, package, deploy, and run their own agents against their dxScale installation. |

The Docker instructions below describe the current preview. Follow the [public roadmap](https://github.com/mk779779/dxScale/issues/1) for supported-install and release progress.

This repository contains the engine, API, CLI, and self-hosted operator console. First-party dxScale source in this repository is licensed under the [Apache License, Version 2.0](LICENSE). Third-party material is available under its own terms. See the [third-party notices](THIRD_PARTY_NOTICES.md) and [contribution terms](CONTRIBUTING.md).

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

See [engine releases](docs/engine-releases.md) for the OCI digest contract, build instructions and upgrade qualification.

## Source checks

GitHub Actions runs platform tests and validates the console with type checks, tests and a build for pull requests to `main` and pushes to `main`. Build output stays on the runner.

Run the platform Python tests with `cd platform && uv run --frozen pytest -q`. Run console checks with `cd platform/console && npm ci --ignore-scripts && npm run typecheck && npm test && npm run build` in a Node 22 environment. Only the exact committed entries in [the build context manifest](tools/build-contexts.json) are staged for image builds.

### Offline LangGraph contract check

From `platform/`, with the CLI dependencies installed, supply a managed LangGraph
source directory with a Python script and hashed `requirements.txt`, and a
separate directory containing your own `request.json`, `result.json`, and
`events.jsonl` execution samples.

```sh
uv run --offline --frozen dxscale check-agent /path/to/project --samples /path/to/samples
```

The command checks the Python entrypoint, hashed requirements, and sample
schemas without making network requests or running the agent. It resolves
script paths under `/app` for the managed layout and `/opt/agent` for the
self-hosted example relative to the source directory. It reports the
requirements digest, event count, and whether `wheels/` contains staged files.
Use `--require-staged-wheels` to require staged files. The check does not install
or validate wheel contents.
