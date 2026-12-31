# dxScale source snapshot

This publicly viewable snapshot includes the managed-agent API, CLI, browser console, database migration, dispatcher, Docker worker and a synthetic LangGraph example. The dxScale project source has no separate project license. [Third-party attribution](THIRD_PARTY_NOTICES.md) covers the retained browser notices and records the dependency review still needed for distribution.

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

## Engine API

Use the [v1 engine contract](platform/docs/engine-api-v1.md) to register an approved image, submit a run and reopen saved activity from a console or headless client. A running engine serves the OpenAPI document at `/openapi.json`.

## Source checks

GitHub Actions runs platform tests and validates the console with type checks, tests and a build for pull requests to `main` and pushes to `main`. Build output stays on the runner.

Run the platform Python tests with `cd platform && uv run --frozen pytest -q`. Run console checks with `cd platform/console && npm ci && npm run typecheck && npm test && npm run build` in a Node 22 environment. Use a fresh checkout or scratch directory and keep all generated dependencies and output outside image contexts. Only the exact committed entries in `tools/build-contexts.json` are staged for image builds.
