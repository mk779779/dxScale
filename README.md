# dxScale

dxScale is a self-hostable platform for building and running AI agents. The goal is to let you install it on your own machine or in your own cloud, create an agent or bring your own code, and deploy, run, and inspect it through the console, API, or CLI. You operate the installation and control where your agents and run data live.

## Self-hosting roadmap

| Capability | Scope |
| --- | --- |
| Local install | Ship a reproducible Docker Compose install with an operator console and a headless option. The first qualification deploys a sample agent, runs it, and reopens the saved result after restart. See [standalone install](https://github.com/mk779779/dxScale/issues/6) and [clean-install qualification](https://github.com/mk779779/dxScale/issues/8). |
| Cloud deployment | Package the platform for Kubernetes and qualify install, upgrade, and recovery on a reference cloud first. Additional environments earn support through the same tests. |
| Agent development | Give developers a starter project and a documented runtime contract so they can author, validate, package, deploy, and run their own agents against their dxScale installation. |

The Docker instructions below describe the current preview. Follow the [public roadmap](https://github.com/mk779779/dxScale/issues/1) for supported-install and release progress.

This repository contains the engine, API, CLI, and self-hosted operator console. The dxScale project source has no separate project license yet. See the [license decision](https://github.com/mk779779/dxScale/issues/3) and [third-party notices](THIRD_PARTY_NOTICES.md).

## Local platform preview

Use a dedicated disposable Linux VM with Docker Engine, Compose v2 or newer, Git and Python 3.12 or 3.13. Run the commands inside that VM. The platform Dockerfile names digest-pinned Node, Python, uv and Docker CLI base images. The application dependencies use frozen Python and npm locks. PostgreSQL, Temporal and MinIO use version tags. Confirm helper image availability and record their resolved digests before qualifying a supported installation. If the listed MinIO tag is unavailable, set `DXSCALE_MINIO_IMAGE` to an independently acquired, reviewed compatible digest in the private preview environment file. The image build also resolves Debian system packages. Package and base image downloads need access to their upstream registries.

From a clean candidate checkout, create a private preview directory and stage the exact committed image inputs. Set an explicit Docker context for the disposable VM and choose a distinct Compose project name.

```sh
umask 077
preview_dir=$(mktemp -d)
python3 tools/stage_context.py platform "$preview_dir/platform-context"
python3 - "$preview_dir" <<'PY'
import pathlib
import secrets
import sys

root = pathlib.Path(sys.argv[1])
values = {
    "DXSCALE_PLATFORM_CONTEXT": str(root / "platform-context"),
    "DXSCALE_WORKSPACE_ROOT": str(root / "workspaces"),
    "DXSCALE_EXECUTION_STATE_ROOT": str(root / "execution"),
    "POSTGRES_PASSWORD": secrets.token_hex(24),
    "TEMPORAL_POSTGRES_PASSWORD": secrets.token_hex(24),
    "MINIO_ROOT_PASSWORD": secrets.token_hex(24),
}
with (root / "preview.env").open("x", encoding="utf-8") as env:
    env.writelines(f"{name}={value}\n" for name, value in values.items())
PY

: "${preview_context:?Set the reviewed disposable Docker context}"
: "${preview_project:?Set a distinct disposable Compose project name}"
preview() {
  docker --context "$preview_context" compose --project-name "$preview_project" \
    --env-file "$preview_dir/preview.env" -f platform/compose.yaml "$@"
}
preview config --quiet
preview up --build --detach --wait
curl --fail --silent http://127.0.0.1:58000/healthz
```

The console is at `http://127.0.0.1:58000/console/` inside the VM. An operator can create a fixture workspace and capture the one-time API credential in a private file using `preview exec -T api python -m dxscale.services.bootstrap --name review > "$preview_dir/workspace.json"`. Keep that file in the VM and out of shell logs, source control and build inputs.

The `trusted-worker` Compose profile is a separate opt-in for approved immutable images. It grants the worker the isolated VM's Docker socket and assumes that the workspace and execution bind directories exist on the same VM. Keep this profile restricted to vetted images in the disposable VM. The supported self-host image set, host resource floor, upgrade path, backup and restore rehearsal, signed-in GitHub import and imported-agent isolation require runtime qualification before release.

Stop the preview with `preview down`. This preserves its named volumes. Use `preview down --volumes` only when you intend to delete that disposable project's data.

## Provider-free example

The [one-tool LangGraph fixture](platform/examples/langgraph-agent/README.md) exercises the managed execution contract from a fresh Python environment. Its local test has the tool add two integers to produce 42 and checks the terminal result and tool event. The signed-in repo-to-run acceptance also needs the separately qualified source import, builder and sandbox.

## Source checks

GitHub Actions runs platform tests and validates the console with type checks, tests and a build for pull requests to `main` and pushes to `main`. Build output stays on the runner.

Run the platform Python tests with `cd platform && uv run --frozen pytest -q`. Run console checks with `cd platform/console && npm ci && npm run typecheck && npm test && npm run build` in a Node 22 environment. Use a fresh checkout or scratch directory and keep all generated dependencies and output outside image contexts. Only the exact committed entries in `tools/build-contexts.json` are staged for image builds.
