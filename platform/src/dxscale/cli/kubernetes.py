"""Operator commands for explicitly selected Kubernetes installations."""

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Annotated

import typer
import yaml

cluster = typer.Typer(no_args_is_help=True, help="Create or access a Kubernetes installation.")
NAME = re.compile(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?")
Context = Annotated[str, typer.Option("--context", help="Explicit kubeconfig context")]
Namespace = Annotated[str, typer.Option("--namespace", "-n", help="Engine release namespace")]
Release = Annotated[str, typer.Option("--release", help="dxScale Helm release name")]


def name(value: str) -> str:
    if not NAME.fullmatch(value):
        raise typer.BadParameter("Use a Kubernetes DNS label")
    return value


def invoke(args: list[str], **options):
    try:
        return subprocess.run(args, check=True, **options)
    except FileNotFoundError:
        typer.echo(f"Install {args[0]} on the machine running the dxScale CLI.", err=True)
        raise typer.Exit(1) from None
    except subprocess.CalledProcessError as exc:
        typer.echo(f"{args[0]} exited with status {exc.returncode}.", err=True)
        raise typer.Exit(1) from None


@cluster.command()
def create(
    cluster_name: Annotated[str, typer.Argument(callback=name)],
    kubeconfig: Annotated[Path, typer.Option(help="New private kubeconfig path")],
    api_port: Annotated[int, typer.Option(min=1024, max=65535)] = 6443,
    native_snapshotter: Annotated[bool, typer.Option(help="Use native container storage when nested overlay is unavailable")] = False,
):
    """Create a local single-node k3d cluster with a loopback Kubernetes API."""
    if kubeconfig.exists() or kubeconfig.is_symlink() or not kubeconfig.parent.is_dir():
        raise typer.BadParameter("Choose a new kubeconfig in an existing directory", param_hint="--kubeconfig")
    args = [
        "k3d", "cluster", "create", cluster_name, "--api-port", f"127.0.0.1:{api_port}",
        "--no-lb", "--kubeconfig-update-default=false", "--kubeconfig-switch-context=false",
        "--k3s-arg=--disable=traefik@server:0", "--wait", "--timeout", "180s",
    ]
    if native_snapshotter:
        args.append("--k3s-arg=--snapshotter=native@server:0")
    invoke(args)
    config = invoke(["k3d", "kubeconfig", "get", cluster_name], stdout=subprocess.PIPE).stdout
    try:
        with os.fdopen(os.open(kubeconfig, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
            stream.write(config)
    except OSError:
        typer.echo("Cluster started, but the private kubeconfig could not be written. Use k3d kubeconfig get.", err=True)
        raise typer.Exit(1) from None
    typer.echo(json.dumps({"context": f"k3d-{cluster_name}", "kubeconfig": str(kubeconfig)}))


@cluster.command()
def install(
    context: Context,
    chart: Annotated[Path, typer.Option(exists=True, resolve_path=True)],
    values: Annotated[list[Path], typer.Option("--values", "-f", exists=True, dir_okay=False)],
    namespace: Namespace = "dxscale",
    release: Release = "dxscale",
    create_sandbox: Annotated[str | None, typer.Option(help="Create a new restricted sandbox namespace")] = None,
):
    """Install or update dxScale where its PostgreSQL, Temporal and object storage are available."""
    namespace, release = name(namespace), name(release)
    # Render before creating a namespace, so an invalid deployment has no effects.
    options = ["--namespace", namespace, *(item for path in values for item in ("-f", str(path)))]
    if create_sandbox is not None:
        sandbox = name(create_sandbox)
        if sandbox == namespace or sandbox == "default" or sandbox.startswith("kube-"):
            raise typer.BadParameter("Choose a dedicated sandbox namespace", param_hint="--create-sandbox")
        rendered = invoke(["helm", "template", release, str(chart), *options], stdout=subprocess.PIPE).stdout
        role_namespaces = {
            document["metadata"]["namespace"] for document in yaml.safe_load_all(rendered)
            if document and document.get("kind") == "Role"
        }
        if role_namespaces != {sandbox}:
            raise typer.BadParameter("Use the sandbox namespace configured in the chart values", param_hint="--create-sandbox")
        resource = {
            "apiVersion": "v1", "kind": "Namespace",
            "metadata": {"name": sandbox, "labels": {"pod-security.kubernetes.io/enforce": "restricted"}},
        }
        invoke(["kubectl", "--context", context, "create", "-f", "-"], input=json.dumps(resource).encode())
    invoke([
        "helm", "upgrade", "--install", release, str(chart), "--kube-context", context,
        *options, "--create-namespace", "--wait", "--wait-for-jobs", "--timeout", "10m",
    ])


@cluster.command()
def forward(
    context: Context,
    namespace: Namespace = "dxscale",
    release: Release = "dxscale",
    port: Annotated[int, typer.Option(min=1024, max=65535)] = 58000,
):
    """Forward the engine API and console to this machine until interrupted."""
    invoke([
        "kubectl", "--context", context, "--namespace", name(namespace),
        "port-forward", "--address", "127.0.0.1", f"service/{name(release)}-api", f"{port}:80",
    ])


@cluster.command("openrouter-secret")
def openrouter_secret(
    context: Context,
    sandbox: Annotated[str, typer.Option(help="Dedicated sandbox namespace in the Helm values")],
    secret_name: Annotated[str, typer.Option(help="Secret name in the Helm values")] = "dxscale-openrouter",
):
    """Create the optional sandbox Secret from OPENROUTER_API_KEY or a hidden prompt."""
    sandbox, secret_name = name(sandbox), name(secret_name)
    if sandbox == "default" or sandbox.startswith("kube-"):
        raise typer.BadParameter("Choose a dedicated sandbox namespace", param_hint="--sandbox")
    key = os.environ.get("OPENROUTER_API_KEY") or typer.prompt("OpenRouter API key", hide_input=True)
    if not re.fullmatch(r"[!-~]{16,256}", key):
        raise typer.BadParameter("Expected an OpenRouter API key without whitespace")
    resource = {
        "apiVersion": "v1", "kind": "Secret", "type": "Opaque",
        "metadata": {"name": secret_name, "namespace": sandbox},
        "stringData": {"api-key": key},
    }
    # A create can fail on an existing Secret. Never print a kubectl response
    # that could echo submitted Secret data.
    invoke(
        ["kubectl", "--context", context, "--namespace", sandbox, "create", "-f", "-"],
        input=json.dumps(resource).encode(), stderr=subprocess.DEVNULL,
        env={key: value for key, value in os.environ.items() if key != "OPENROUTER_API_KEY"},
    )
