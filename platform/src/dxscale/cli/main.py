"""dxScale's command line interface."""
import json
import subprocess
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated
from uuid import uuid4

import httpx
import typer
import yaml
from pydantic import ValidationError

from .agent_check import check_agent
from .client import APIError, Client
from .diagnostics import finding, inspect_deployments, inspect_engine, inspect_job
from .kubernetes import cluster
from .kubernetes import name as kubernetes_name
from .manifest import Manifest
from .source import build

app = typer.Typer(no_args_is_help=True, help="Deploy and operate approved dxScale agents.")
app.command(name="check-agent")(check_agent)
app.command()(build)
app.add_typer(cluster, name="cluster")


@app.callback()
def configure(
    ctx: typer.Context,
    api_url: Annotated[str, typer.Option(envvar="DXSCALE_API_URL")] = "http://localhost:58000",
    api_key: Annotated[str, typer.Option(envvar="DXSCALE_API_KEY", show_default=False)] = "",
):
    ctx.obj = {"base_url": api_url, "api_key": api_key}


@contextmanager
def connection(ctx: typer.Context):
    try:
        with Client(**ctx.obj) as client:
            yield client
    except (APIError, httpx.HTTPError) as exc:
        # HTTPError text can include URLs; never include auth headers or response bodies.
        message = str(exc) if isinstance(exc, APIError) else type(exc).__name__
        typer.echo(f"Error: {message}", err=True)
        raise typer.Exit(1) from exc


def emit(value):
    typer.echo(json.dumps(value, ensure_ascii=False, default=str))


def resource_id(value: str) -> str:
    if not value or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for c in value):
        raise typer.BadParameter("resource ID must contain only letters, digits, hyphens or underscores")
    return value


@app.command()
def deploy(
    ctx: typer.Context,
    manifest: Annotated[Path, typer.Argument(help="Manifest file or directory containing dxscale.yaml")],
    agent_id: Annotated[str | None, typer.Option(help="Publish to an existing agent")] = None,
):
    """Register an immutable approved image; approval is enforced by the API."""
    try:
        package = Manifest.load(manifest)
    except (OSError, ValueError, ValidationError, yaml.YAMLError) as exc:
        # Validation errors can contain manifest values; do not dump the supplied input.
        typer.echo(f"Invalid manifest ({type(exc).__name__})", err=True)
        raise typer.Exit(2) from exc
    with connection(ctx) as client:
        if agent_id is None:
            agent = client.request("POST", "v1/agents", body={
                "name": package.name,
            })
            agent_id = agent.get("id") or agent.get("agent_id")
            if not agent_id:
                raise APIError("create-agent response omitted agent ID")
            typer.echo(f"Created agent {agent_id}; reuse --agent-id if version publication fails.", err=True)
        result = client.request(
            "POST", f"v1/agents/{resource_id(agent_id)}/versions", body=package.version_payload(),
        )
        emit(result)


@app.command()
def session(ctx: typer.Context):
    """Create a tenant-scoped conversation session."""
    with connection(ctx) as client:
        emit(client.request("POST", "v1/sessions", body={}))


@app.command()
def agents(ctx: typer.Context, query: Annotated[str | None, typer.Option("--query", "-q")] = None):
    """List this workspace's deployed agents."""
    with connection(ctx) as client:
        params = {"q": query} if query is not None else None
        while True:
            page = client.request("GET", "v1/agents", params=params)
            for agent in page["items"]:
                emit(agent)
            if not page.get("next_cursor"):
                break
            params = {**(params or {}), "after": page["next_cursor"]}


@app.command()
def agent(ctx: typer.Context, agent_id: str):
    """Read a deployed agent in this workspace."""
    with connection(ctx) as client:
        emit(client.request("GET", f"v1/agents/{resource_id(agent_id)}"))


@app.command()
def rename_agent(ctx: typer.Context, agent_id: str, name: str):
    """Rename an agent while keeping its deployed versions."""
    with connection(ctx) as client:
        emit(client.request("PATCH", f"v1/agents/{resource_id(agent_id)}", body={"name": name}))


@app.command()
def delete_agent(ctx: typer.Context, agent_id: str):
    """Archive an agent and preserve its existing run history."""
    agent_id = resource_id(agent_id)
    with connection(ctx) as client:
        client.request("DELETE", f"v1/agents/{agent_id}")
    emit({"id": agent_id, "archived": True})


@app.command()
def run(
    ctx: typer.Context,
    session_id: str,
    agent_version_id: str,
    task: Annotated[str, typer.Option(help="Task text")],
    idempotency_key: Annotated[str | None, typer.Option(help="Reuse this key when retrying this task")] = None,
    timeout_seconds: Annotated[int, typer.Option(min=1, max=86400)] = 3600,
    memory_mb: Annotated[int, typer.Option(min=128, max=32768)] = 2048,
    max_cost_usd: Annotated[float, typer.Option(min=0.01, max=10000)] = 5,
):
    """Accept a run; successful submission does not mean completion."""
    key = idempotency_key or str(uuid4())
    # Print before submitting so a lost response remains safely retryable.
    typer.echo(f"Idempotency-Key: {key}", err=True)
    with connection(ctx) as client:
        emit(client.request("POST", f"v1/sessions/{resource_id(session_id)}/runs", body={
            "agent_version_id": resource_id(agent_version_id), "task": task,
            "limits": {"timeout_seconds": timeout_seconds, "memory_mb": memory_mb,
                       "max_cost_usd": max_cost_usd},
        }, idempotency_key=key))


@app.command()
def status(ctx: typer.Context, run_id: str):
    """Read current run state and terminal result."""
    with connection(ctx) as client:
        emit(client.request("GET", f"v1/runs/{resource_id(run_id)}"))


@app.command()
def diagnose(
    ctx: typer.Context,
    run_id: Annotated[str | None, typer.Option(help="Inspect an existing run in this workspace")] = None,
    expected_workspace: Annotated[str | None, typer.Option(help="Expected workspace ID from the console")] = None,
    context: Annotated[str | None, typer.Option(help="Explicit kubeconfig context for Kubernetes checks")] = None,
    namespace: Annotated[str | None, typer.Option(help="Engine namespace, defaults to dxscale")] = None,
    release: Annotated[str | None, typer.Option(help="Helm release, defaults to dxscale")] = None,
    sandbox: Annotated[str | None, typer.Option(help="Sandbox namespace for the selected run's Job")] = None,
):
    """Check the Engine and optionally a run and Helm workloads using read-only requests."""
    if context is not None and not context.strip():
        raise typer.BadParameter("Choose a nonempty kubeconfig context")
    if context is None and any(value is not None for value in (namespace, release, sandbox)):
        raise typer.BadParameter("Kubernetes checks require an explicit --context")
    if sandbox is not None and run_id is None:
        raise typer.BadParameter("Sandbox checks require --run-id")
    namespace = kubernetes_name(namespace if namespace is not None else "dxscale")
    release = kubernetes_name(release if release is not None else "dxscale")
    sandbox = kubernetes_name(sandbox) if sandbox is not None else None
    run_id = resource_id(run_id) if run_id is not None else None
    expected_workspace = resource_id(expected_workspace) if expected_workspace is not None else None

    tenant_id = None
    try:
        with Client(**ctx.obj, timeout=8) as client:
            checks, tenant_id = inspect_engine(client, expected_workspace, run_id)
    except (APIError, ValueError, httpx.InvalidURL):
        checks = [finding("engine", "invalid_configuration", "Set a valid Engine URL and workspace API key.")]
    if context is not None:
        try:
            checks.extend(inspect_deployments(context, namespace, release))
            if sandbox is not None and tenant_id is not None and run_id is not None:
                checks.append(inspect_job(context, sandbox, tenant_id, run_id))
        except FileNotFoundError:
            checks.append(finding("kubernetes", "unavailable", "Install kubectl to check the selected cluster."))
        except (subprocess.SubprocessError, OSError, KeyError, ValueError, TypeError):
            checks.append(finding(
                "kubernetes", "unavailable", "Verify the context, namespace, and read permissions with your operator.",
            ))
    emit({"checks": checks})
    normal = {"ok", "queued", "running", "no_pull_failure_observed", "not_observed"}
    if any(check["status"] not in normal for check in checks):
        raise typer.Exit(1)


@app.command()
def events(ctx: typer.Context, run_id: str, after: Annotated[str | None, typer.Option()] = None):
    """Stream SSE as JSON lines; reconnect with --after using the last emitted id."""
    with connection(ctx) as client:
        for event in client.events(resource_id(run_id), after):
            emit(event)


@app.command()
def cancel(ctx: typer.Context, run_id: str):
    """Request cooperative cancellation and read its acknowledged state."""
    with connection(ctx) as client:
        emit(client.request("POST", f"v1/runs/{resource_id(run_id)}/cancel", body={}))


@app.command()
def artifacts(ctx: typer.Context, run_id: str):
    """List tenant-authorized artifacts and retrieval links."""
    with connection(ctx) as client:
        emit(client.request("GET", f"v1/runs/{resource_id(run_id)}/artifacts"))


if __name__ == "__main__":
    app()
