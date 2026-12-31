"""Build a trusted local project's committed source into a deploy manifest."""

import json
import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated

import typer
import yaml

from dxscale.contracts.source_build import PYTHON_SOURCE_EXECUTABLES, valid_source_entrypoint_args

from .manifest import Manifest

REPOSITORY = re.compile(r"(?:[a-z0-9.-]+(?::[0-9]+)?/)?[a-z0-9]+(?:[._-]+[a-z0-9]+)*(?:/[a-z0-9]+(?:[._-]+[a-z0-9]+)*)+")


def git(project: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(project), *args], text=True).strip()


def build(
    project: Annotated[Path, typer.Argument(exists=True, file_okay=False, resolve_path=True)],
    repository: Annotated[str, typer.Option(help="Writable OCI repository without a tag or digest")],
    platform: Annotated[str | None, typer.Option(help="Target such as linux/amd64 or linux/arm64")] = None,
    build_ca: Annotated[Path | None, typer.Option(
        exists=True, dir_okay=False, resolve_path=True, help="CA bundle for Dockerfiles that mount dxscale_build_ca",
    )] = None,
):
    """Build and push a local Python agent's committed source, then print its deploy manifest."""
    if not REPOSITORY.fullmatch(repository) or len(repository) > 440:
        raise typer.BadParameter("Use an OCI repository such as ghcr.io/owner/agent", param_hint="--repository")
    try:
        commit = git(project, "rev-parse", "--verify", "HEAD^{commit}")
        root = git(project, "rev-parse", "--show-toplevel")
        prefix = git(project, "rev-parse", "--show-prefix").rstrip("/")
        if git(project, "status", "--porcelain", "--", "."):
            raise ValueError("Commit the selected project's changes before building")
        tree = f"{commit}:{prefix}" if prefix else commit
        if git(project, "cat-file", "-t", f"{commit}:{prefix + '/' if prefix else ''}Dockerfile") != "blob":
            raise ValueError("The selected project needs a committed Dockerfile")
        manifest = yaml.safe_load(git(project, "show", f"{commit}:{prefix + '/' if prefix else ''}dxscale.yaml"))
        if not isinstance(manifest, dict) or "entrypoint" not in manifest:
            raise ValueError("dxscale.yaml must declare a Python entrypoint")
        entrypoint = manifest["entrypoint"]
        if not valid_source_entrypoint_args(entrypoint) or entrypoint[0] not in PYTHON_SOURCE_EXECUTABLES:
            raise ValueError("The entrypoint must start with python or python3 and use bounded arguments")
        # Validate deployment inputs before an expensive build. The output digest
        # always comes from the push, including when the template has an image.
        Manifest.model_validate({**manifest, "image": f"{repository}@sha256:{'0' * 64}"})
        if manifest.get("allowed_tools") or manifest.get("capabilities"):
            raise ValueError("Kubernetes source builds use self-contained tools and stateless runs")
        with TemporaryDirectory(prefix="dxscale-build-") as directory:
            metadata = Path(directory, "metadata.json")
            archive = Path(directory, "source.tar")
            with archive.open("w+b") as stream:
                subprocess.run(["git", "-C", root, "archive", tree], stdout=stream, check=True)
                stream.seek(0)
                command = [
                    "docker", "buildx", "build", "--push", "--metadata-file", str(metadata),
                    "--tag", f"{repository}:{commit}", "--label", f"org.opencontainers.image.revision={commit}",
                ]
                if platform:
                    command.extend(["--platform", platform])
                if build_ca is not None:
                    command.extend(["--secret", f"id=dxscale_build_ca,src={build_ca}"])
                subprocess.run([*command, "-"], stdin=stream, stdout=2, check=True)
            digest = json.loads(metadata.read_text())["containerimage.digest"]
        package = Manifest.model_validate({**manifest, "image": f"{repository}@{digest}"})
    except FileNotFoundError as exc:
        typer.echo(f"Missing required tool or build metadata ({exc.filename})", err=True)
        raise typer.Exit(1) from None
    except subprocess.CalledProcessError:
        typer.echo("Source build failed. Check the Git, Docker Buildx, and registry output above.", err=True)
        raise typer.Exit(1) from None
    except (ValueError, OSError, yaml.YAMLError, KeyError, TypeError) as exc:
        # Validation and parser exceptions may contain manifest input values.
        typer.echo(str(exc) if type(exc) is ValueError else f"Invalid source build input ({type(exc).__name__})", err=True)
        raise typer.Exit(2) from None
    typer.echo(package.model_dump_json(indent=2))
