"""Qualify a headless engine digest upgrade and backup/restore on disposable Linux."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from functools import partial
from uuid import uuid4

from probe import (
    API, DIGEST, FIXTURE_IMAGE, SHA, ProbeError, check_environment, credentials,
    launch, open_receipt, require, saved_fixture, verify_workspace_denial,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from install import DOCKER, PASSWORDS, InstallError, check_docker, create_records, docker_env
from install import read_record, wait_for_sample_registry, write_record
from stage_context import git, stage

OVERLAY = Path(__file__).with_name("release-compose.yaml").resolve()
HELPER = "python:3.12-slim-bookworm@sha256:935c3c5b12357a7e10caa9c1e6ca5692344d97cf229832ef584be2cec9fc03df"
REGISTRY = "127.0.0.1:55000/dxscale/qualification-langgraph"
PORT = 58000
PARTS = ("metadata", "temporal-data", "objects", "samples")
LONG_LIVED = ("api", "dispatcher", "worker")
ONE_SHOTS = ("migrate", "bucket-init")
HISTORY = """
import asyncio
import hashlib
import sys
from temporalio.client import Client, WorkflowExecutionStatus

async def main():
    client = await Client.connect("temporal:7233")
    handle = client.get_workflow_handle("run/" + sys.argv[1])
    async with asyncio.timeout(45):
        while (await handle.describe()).status == WorkflowExecutionStatus.RUNNING:
            await asyncio.sleep(1)
        assert (await handle.describe()).status == WorkflowExecutionStatus.COMPLETED
        history = await handle.fetch_history()
    assert history.events
    print(hashlib.sha256(b"".join(
        event.SerializeToString(deterministic=True) for event in history.events
    )).hexdigest())

asyncio.run(main())
"""


def docker(label, *args, env=None, stdin=None, data=None, stdout=subprocess.PIPE, timeout=120):
    try:
        result = subprocess.run(
            [*DOCKER, *args], env=env or docker_env(), stdout=stdout,
            stderr=subprocess.DEVNULL, stdin=stdin, input=data, timeout=timeout, check=True,
        )
    except subprocess.CalledProcessError as exc:
        raise ProbeError(f"{label} exited with status {exc.returncode}") from None
    except subprocess.TimeoutExpired:
        raise ProbeError(f"{label} exceeded {timeout} seconds") from None
    return result.stdout.decode().strip() if result.stdout is not None else None


def pull_engine(source, image):
    docker("Pull immutable engine", "pull", image, timeout=300)
    metadata = json.loads(docker("Inspect engine image", "image", "inspect", image))[0]
    require(image in metadata["RepoDigests"], "Pulled engine does not expose the requested repo digest")
    require(metadata["Config"]["Labels"].get("org.opencontainers.image.revision") == source,
            "Pulled engine OCI revision differs from the expected committed source")
    require(re.fullmatch(DIGEST, metadata["Id"]), "Pulled engine image config is missing a digest")
    return metadata["Id"]


class Stack:
    def __init__(self, directory):
        self.directory = directory
        self.records = directory / "credentials"
        self.compose_file = directory / "compose.yaml"
        self.other_file = self.records / "other.json"
        self.fixture_tag = None

    def configure(self, source, image, fixture=""):
        self.compose_file.write_bytes(git("show", f"{source}:platform/compose.yaml"))
        self.record = read_record(self.records / "installation.json")
        self.project = self.record["project"]
        self.record["revision"] = source
        pending = self.records / "installation.next.json"
        write_record(pending, self.record)
        pending.replace(self.records / "installation.json")
        self.env = {
            **docker_env(),
            **{key: self.record["passwords"][key] for key in PASSWORDS},
            "COMPOSE_PROJECT_NAME": self.project,
            "DXSCALE_PLATFORM_CONTEXT": str(self.directory),
            "DXSCALE_PLATFORM_TARGET": "headless",
            "DXSCALE_WORKSPACE_ROOT": str(self.directory / "workspaces"),
            "DXSCALE_EXECUTION_STATE_ROOT": str(self.directory / "execution"),
            "DXSCALE_APPROVED_AGENT_IMAGES": json.dumps([fixture] if fixture else []),
            "DXSCALE_QUALIFICATION_ENGINE": image,
        }
        for directory in ("workspaces", "execution"):
            (self.directory / directory).mkdir(mode=0o700, exist_ok=True)

    def compose(self, label, *args, **kwargs):
        return docker(
            label, "compose", "--env-file", os.devnull, "--project-name", self.project,
            "--file", str(self.compose_file), "--file", str(OVERLAY), "--profile",
            "trusted-worker", "--profile", "sample-registry", *args, env=self.env, **kwargs,
        )

    def start(self, image, config_digest, migration, receipt):
        cfg = json.loads(self.compose("Resolve release Compose", "config", "--format", "json"))
        for service in (*LONG_LIVED, *ONE_SHOTS):
            settings = cfg["services"][service]
            require(settings["image"] == image and not settings.get("build"),
                    f"{service} must use the selected digest without a build")
        self.compose("Start engine services", "up", "--detach", "--no-build", "--wait",
                     "--wait-timeout", "480", timeout=510)
        for service in (*LONG_LIVED, *ONE_SHOTS):
            container = self.container(service)
            image_ref, image_id, state, exit_code = docker(
                f"Inspect {service} container", "inspect", "--format",
                "{{.Config.Image}} {{.Image}} {{.State.Status}} {{.State.ExitCode}}", container,
            ).split()
            require((image_ref, image_id) == (image, config_digest),
                    f"{service} did not run the selected immutable engine")
            require((state, exit_code) == ("exited" if service in ONE_SHOTS else "running", "0"),
                    f"{service} did not reach its expected successful state")
        receipt["checks"].append("engine_services_use_selected_digest")
        actual = self.compose(
            "Read migration revision", "exec", "-T", "postgres", "psql", "-XAt",
            "-v", "ON_ERROR_STOP=1", "-U", "dxscale", "-d", "dxscale",
            "-c", "SELECT version_num FROM alembic_version ORDER BY version_num",
        )
        require(actual == migration, "Database Alembic head differs from expected release metadata")
        receipt["migration_head"] = actual
        receipt["checks"].append("database_migration_revision")

    def container(self, service):
        items = self.compose("Find Compose container", "ps", "--all", "--quiet", service).splitlines()
        require(len(items) == 1, f"Expected one {service} container for this qualification project")
        return items[0]

    def storage(self):
        volumes = {}
        for service, part in zip(
            ("postgres", "temporal-postgres", "minio", "sample-registry"), PARTS, strict=True,
        ):
            mounts = json.loads(docker("Inspect data mounts", "inspect", "--format",
                                       "{{json .Mounts}}", self.container(service)))
            volume_names = {mount["Name"] for mount in mounts if mount["Type"] == "volume"}
            volume = self.volume(part)
            require(volume in volume_names, f"{service} is missing its isolated {part} volume")
            metadata = json.loads(docker("Inspect data volume", "volume", "inspect", volume))[0]
            volumes[part] = {"name": volume, "created_at": metadata["CreatedAt"]}
        worker_mounts = json.loads(docker("Inspect worker mounts", "inspect", "--format",
                                         "{{json .Mounts}}", self.container("worker")))
        for directory in ("workspaces", "execution"):
            path = str(self.directory / directory)
            require(any(m["Type"] == "bind" and m["Source"] == m["Destination"] == path
                        for m in worker_mounts), f"Worker is missing its isolated {directory} mount")
        return volumes

    def volume(self, part):
        return f"{self.project}_{part}"

    def stop(self, *, volumes=False):
        agents = docker(
            "Find qualification agent containers", "ps", "--all", "--quiet",
            "--filter", f"network={self.project}-agent", "--filter", "label=dxscale.identity",
        ).splitlines()
        if agents:
            docker("Remove qualification agent containers", "rm", "--force", *agents)
        self.compose("Stop Compose project", "down", *(["--volumes"] if volumes else []),
                     timeout=150)

    def seed(self):
        operator = read_record(self.records / "operator.json")
        self.compose("Bootstrap owner", "exec", "-T", "api", "python", "/app/local_operator.py",
                     "bootstrap", data=json.dumps(operator).encode())
        other = self.compose("Bootstrap second workspace", "exec", "-T", "api", "python", "-m",
                             "dxscale.services.bootstrap", "--name", "Qualification witness")
        write_record(self.other_file, json.loads(other))

    def helper(self, label, mount, *args, **kwargs):
        return docker(label, "run", "--rm", "-i", "--network", "none", "--mount", mount,
                      HELPER, *args, **kwargs)

    def worker_files(self):
        return f"type=bind,src={self.directory},dst=/data"

    def remove_worker_files(self):
        self.helper("Remove qualification worker scratch", self.worker_files(),
                    "rm", "-rf", "/data/workspaces", "/data/execution")

    def remove_fixture_tag(self):
        if self.fixture_tag and docker("Find qualification fixture tag", "image", "ls", "--quiet",
                                       "--filter", f"reference={self.fixture_tag}"):
            docker("Remove qualification fixture tag", "image", "rm", self.fixture_tag)

    def service_status(self):
        status = docker("List qualification services", "ps", "--all", "--format",
                        '{{.Label "com.docker.compose.service"}}: {{.Status}}',
                        "--filter", f"label=com.docker.compose.project={self.project}")
        return status.splitlines()


def build_fixture(stack, source, scratch):
    stack.compose("Start private fixture registry", "up", "--detach", "--no-build",
                  "sample-registry")
    wait_for_sample_registry()
    stack.fixture_tag = f"{REGISTRY}:{stack.project}"
    context = scratch / "fixture-context"
    stage("langgraph", context, revision=source)
    docker("Build provider-free fixture", "build", "--tag", stack.fixture_tag, str(context), timeout=420)
    output = docker("Push provider-free fixture to loopback", "push", stack.fixture_tag, timeout=180)
    matches = re.findall(r"digest: (" + DIGEST + r")", output)
    require(len(matches) == 1, "Fixture registry push did not report a single manifest digest")
    image = f"{REGISTRY}@{matches[0]}"
    docker("Pull immutable fixture", "pull", image, timeout=180)
    return image


def witness(stack, fixture, receipt, prior=None):
    owner_id, owner_token = credentials(stack.records / "operator.json", "owner bootstrap")
    other_id, other_token = credentials(stack.other_file, "second workspace bootstrap")
    require(owner_id != other_id, "Qualification requires distinct workspaces")
    owner, other = API(PORT, owner_token), API(PORT, other_token)
    receipt.update(candidate={"fixture_image": fixture}, checks=[], ids={},
                   workspaces={"owner": owner_id, "other": other_id})
    receipt["phase"] = "api" if prior is None else "readback"
    check_environment(owner, other, owner_id, other_id, receipt, headless=True)
    if prior is None:
        launch(owner, fixture, receipt)
    else:
        receipt["ids"].update(prior["ids"])
    saved_fixture(owner, receipt, 150)
    verify_workspace_denial(other, receipt)
    history = stack.compose("Read completed Temporal workflow history", "exec", "-T", "api",
                            "python", "-c", HISTORY, receipt["ids"]["run"], timeout=60)
    require(re.fullmatch(r"[0-9a-f]{64}", history), "Temporal history did not report a digest")
    receipt["temporal_history_sha256"] = history
    if prior is not None:
        for key in ("workspaces", "ids", "snapshot_sha256", "report", "temporal_history_sha256"):
            require(receipt[key] == prior[key], f"Saved fixture {key} changed from the baseline")
        receipt["checks"].append("preserved_history_and_artifact")


def archive_sha(path):
    with path.open("rb") as archive:
        return hashlib.file_digest(archive, "sha256").hexdigest()


def backup(stack, directory):
    directory.mkdir(mode=0o700)
    shutil.copytree(stack.records, directory / "credentials")
    for part in PARTS:
        docker("Confirm stopped data volume exists", "volume", "inspect", stack.volume(part))
        mount = f"type=volume,src={stack.volume(part)},dst=/data,readonly"
        with (directory / f"{part}.tar").open("xb") as archive:
            stack.helper(f"Back up {part}", mount, "tar", "-C", "/data", "-cpf", "-",
                         ".", stdout=archive)
    with (directory / "worker-state.tar").open("xb") as archive:
        stack.helper("Back up worker files", stack.worker_files() + ",readonly", "tar",
                     "-C", "/data", "-cpf", "-", "workspaces", "execution", stdout=archive)
    return {path.name: archive_sha(path) for path in sorted(directory.glob("*.tar"))}


def restore(stack, directory, hashes):
    all_volumes = set(docker("List volumes before restore", "volume", "ls", "--quiet").splitlines())
    require(all(stack.volume(part) not in all_volumes for part in PARTS),
            "Restore target volumes already exist")
    for filename, expected in hashes.items():
        require(archive_sha(directory / filename) == expected, f"Backup hash changed for {filename}")
    for part in PARTS:
        docker("Create independent restore volume", "volume", "create",
               "--label", f"com.docker.compose.project={stack.project}",
               "--label", f"com.docker.compose.volume={part}", stack.volume(part))
        mount = f"type=volume,src={stack.volume(part)},dst=/data"
        with (directory / f"{part}.tar").open("rb") as archive:
            stack.helper(f"Restore {part}", mount, "tar", "--numeric-owner", "-C", "/data",
                         "-xpf", "-", stdin=archive)
    with (directory / "worker-state.tar").open("rb") as archive:
        stack.helper("Restore worker files", stack.worker_files(), "tar", "--numeric-owner",
                     "-C", "/data", "-xpf", "-", stdin=archive)


def qualify(args, receipt, scratch, stacks):
    require(sys.platform == "linux", "Qualification requires a disposable Linux Docker host")
    check_docker()
    docker("Check Compose", "compose", "version", "--short")
    require(subprocess.run(["git", "merge-base", "--is-ancestor", args.baseline_source,
                            args.candidate_source], cwd=Path(__file__).resolve().parents[2],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0,
            "Baseline source must be an ancestor of the candidate source in the reviewed checkout")
    baseline, candidate = receipt["baseline"], receipt["candidate"]
    for version in (baseline, candidate):
        version["image_config_digest"] = pull_engine(version["source"], version["image"])
    docker("Pull pinned archive helper", "pull", HELPER, timeout=180)

    original = Stack(scratch / "original")
    original.directory.mkdir(mode=0o700)
    create_records(original.records)
    original.configure(baseline["source"], baseline["image"])
    stacks.append(original)
    fixture = build_fixture(original, baseline["source"], scratch)
    receipt["fixture"] = {"source": baseline["source"], "image": fixture}
    original.configure(baseline["source"], baseline["image"], fixture)
    original.start(baseline["image"], baseline["image_config_digest"], args.baseline_migration, baseline)
    baseline["storage"] = original.storage()
    original.seed()
    witness(original, fixture, baseline.setdefault("witness", {}))

    original.stop()
    original.configure(candidate["source"], candidate["image"], fixture)
    original.start(candidate["image"], candidate["image_config_digest"], args.candidate_migration, candidate)
    candidate["storage"] = original.storage()
    require(candidate["storage"] == baseline["storage"], "Upgrade changed the persistent volume identities")
    candidate["checks"].append("reused_baseline_volumes")
    witness(original, fixture, candidate.setdefault("baseline_readback", {}), baseline["witness"])
    witness(original, fixture, candidate.setdefault("new_run", {}))
    original.stop()

    backup_dir = scratch / "backup"
    receipt["backup_archives_sha256"] = backup(original, backup_dir)
    target = Stack(scratch / "restored")
    target.directory.mkdir(mode=0o700)
    shutil.copytree(backup_dir / "credentials", target.records)
    install_data = read_record(target.records / "installation.json")
    install_data["project"] = "dxscale-" + uuid4().hex[:10]
    (target.records / "installation.json").unlink()
    write_record(target.records / "installation.json", install_data)
    target.configure(candidate["source"], candidate["image"], fixture)
    stacks.append(target)
    restored = receipt["restore"]
    restore(target, backup_dir, receipt["backup_archives_sha256"])
    restored["checks"].append("independent_volumes_restored_from_verified_archives")
    target.start(candidate["image"], candidate["image_config_digest"], args.candidate_migration, restored)
    restored["storage"] = target.storage()
    require({part["name"] for part in restored["storage"].values()}.isdisjoint(
        part["name"] for part in candidate["storage"].values()
    ), "Restore must use volumes distinct from the source project")
    witness(target, fixture, restored.setdefault("baseline_readback", {}), baseline["witness"])
    witness(target, fixture, restored.setdefault("candidate_readback", {}), candidate["new_run"])


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirm-disposable", action="store_true", required=True)
    for name in ("baseline", "candidate"):
        parser.add_argument(f"--{name}-source", required=True)
        parser.add_argument(f"--{name}-image", required=True)
        parser.add_argument(f"--{name}-migration", required=True)
    parser.add_argument("--receipt", type=Path, required=True,
                        help="new path in an existing owner-only directory")
    args = parser.parse_args()
    for name in ("baseline", "candidate"):
        for field, pattern in (("source", SHA), ("image", FIXTURE_IMAGE), ("migration", r"[a-zA-Z0-9_-]{1,32}")):
            if not re.fullmatch(pattern, getattr(args, f"{name}_{field}")):
                parser.error(f"--{name}-{field} has an invalid format")
    if args.baseline_source == args.candidate_source or (
        args.baseline_image.rsplit("@", 1)[1] == args.candidate_image.rsplit("@", 1)[1]
    ):
        parser.error("Use distinct committed sources and immutable image digests")
    return args


def main():
    os.umask(0o077)
    args = arguments()
    receipt = {"schema_version": 1, "phase": "upgrade-and-restore", "status": "failed",
               "started_at": datetime.now(UTC).isoformat(), "restore": {"checks": []}}
    for name in ("baseline", "candidate"):
        receipt[name] = {"source": getattr(args, f"{name}_source"),
                         "image": getattr(args, f"{name}_image"),
                         "expected_migration_head": getattr(args, f"{name}_migration"), "checks": []}
    try:
        with open_receipt(args.receipt) as output:
            try:
                with tempfile.TemporaryDirectory(prefix="dxscale-release-") as directory:
                    stacks = []
                    try:
                        qualify(args, receipt, Path(directory), stacks)
                    except Exception:
                        for stack in stacks:
                            try:
                                receipt.setdefault("service_status_on_failure", {})[stack.project] = (
                                    stack.service_status()
                                )
                            except ProbeError:
                                pass
                        raise
                    finally:
                        errors = []
                        for stack in reversed(stacks):
                            for operation in (partial(stack.stop, volumes=True),
                                              stack.remove_worker_files, stack.remove_fixture_tag):
                                try:
                                    operation()
                                except ProbeError as exc:
                                    errors.append(str(exc))
                        if errors:
                            receipt["cleanup_errors"] = errors
                require("cleanup_errors" not in receipt, "Qualification teardown failed")
                receipt["status"] = "passed"
            except (ProbeError, InstallError) as exc:
                receipt["failure"] = str(exc)
            except (KeyError, TypeError, ValueError, OSError, subprocess.CalledProcessError) as exc:
                receipt["failure"] = f"Qualification setup or response failed ({type(exc).__name__})"
            except KeyboardInterrupt:
                receipt["failure"] = "Interrupted"
            receipt["finished_at"] = datetime.now(UTC).isoformat()
            json.dump(receipt, output, indent=2, sort_keys=True)
            output.write("\n")
    except (OSError, ProbeError):
        print("Could not write a new receipt in the owner-only directory.", file=sys.stderr)
        return 1
    if receipt["status"] != "passed":
        print(f"Release qualification failed: {receipt['failure']}", file=sys.stderr)
        return 1
    print("Engine digest upgrade and independent storage restore passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
