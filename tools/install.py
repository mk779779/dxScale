"""Install and operate dxScale from a reviewed Git commit on a dedicated Linux Docker host."""

import argparse
import fcntl
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import uuid4

from stage_context import ROOT, git, head, stage

DOCKER = ["docker", "--host", "unix:///var/run/docker.sock"]
API_URL = "http://127.0.0.1:58000"
SAMPLE_REGISTRY_URL = "http://127.0.0.1:55000/v2/"
PASSWORDS = ("POSTGRES_PASSWORD", "TEMPORAL_POSTGRES_PASSWORD", "MINIO_ROOT_PASSWORD")
IMMUTABLE_IMAGE = re.compile(r"[a-z0-9][A-Za-z0-9._:/-]*@sha256:[0-9a-f]{64}")
SOURCE_BUILDS_ENV = "DXSCALE_APPROVED_SOURCE_BUILDS"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


HTTP = build_opener(ProxyHandler({}), NoRedirect())


class InstallError(Exception):
    pass


def private(path, metadata, kind, mode):
    if not kind(metadata.st_mode) or metadata.st_uid != os.getuid() or stat.S_IMODE(
        metadata.st_mode
    ) != mode:
        raise InstallError(f"{path} must be owned by the installing user and use mode {mode:o}.")


@contextmanager
def state_lock(path, create):
    if path.is_symlink():
        raise InstallError("Choose a real state directory.")
    if create:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    private(path, path.lstat(), stat.S_ISDIR, 0o700)
    lock = path / ".lock"
    fd = os.open(lock, os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR, 0o600)
    with os.fdopen(fd, "w") as file:
        private(lock, os.fstat(file.fileno()), stat.S_ISREG, 0o600)
        fcntl.flock(file, fcntl.LOCK_EX)
        yield


def read_record(path):
    fd = os.open(path, os.O_NOFOLLOW | os.O_RDONLY)
    with os.fdopen(fd, encoding="utf-8") as file:
        private(path, os.fstat(file.fileno()), stat.S_ISREG, 0o600)
        return json.load(file)


def write_record(path, record):
    with path.open("x", encoding="utf-8") as file:
        json.dump(record, file, indent=2)
        file.write("\n")
        file.flush()
        os.fsync(file.fileno())


def sync_directory(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def create_records(records):
    with tempfile.TemporaryDirectory(dir=records.parent, prefix=".credentials-") as directory:
        pending = Path(directory) / "credentials"
        pending.mkdir(mode=0o700)
        write_record(pending / "operator.json", {
            "tenant_id": str(uuid4()),
            "key_id": str(uuid4()),
            "api_key": "dxs_" + secrets.token_urlsafe(32),
        })
        write_record(pending / "installation.json", {
            "project": "dxscale-" + secrets.token_hex(5),
            "revision": head(),
            "passwords": {name: secrets.token_hex(24) for name in PASSWORDS},
        })
        sync_directory(pending)
        pending.rename(records)
        sync_directory(records.parent)


def docker_env():
    return {
        key: value for key, value in os.environ.items()
        if not key.startswith(("COMPOSE_", "DOCKER_", "DXSCALE_"))
    }


def check_docker():
    version = subprocess.check_output(
        [*DOCKER, "version", "--format", "{{.Server.Version}}"], env=docker_env(), text=True
    ).strip()
    match = re.match(r"([0-9]+)\.", version)
    if match is None or int(match[1]) < 28:
        raise InstallError("Use Docker Engine 28 or newer for loopback-only published ports.")


def stage_bundle(bundle, revision):
    if bundle.exists():
        return
    with tempfile.TemporaryDirectory(dir=bundle.parent, prefix=".stage-") as directory:
        pending = Path(directory) / "source"
        pending.mkdir(mode=0o700)
        stage("platform", pending / "context", revision=revision)
        (pending / "compose.yaml").write_bytes(git("show", f"{revision}:platform/compose.yaml"))
        pending.rename(bundle)


class Installation:
    def __init__(self, path, *, create=False):
        self.path = path
        records = path / "credentials"
        if create and not records.exists():
            create_records(records)
        private(records, records.lstat(), stat.S_ISDIR, 0o700)
        self.record = read_record(records / "installation.json")
        self.operator_file = records / "operator.json"
        self.operator = read_record(self.operator_file)
        self.project = self.record["project"]
        self.revision = self.record["revision"]
        if not re.fullmatch(r"dxscale-[a-f0-9]{10}", self.project) or not re.fullmatch(
            r"[a-f0-9]{40}", self.revision
        ):
            raise InstallError("Invalid project or source revision in installation.json.")
        self.bundle = path / f"source-{self.revision}"
        self.target = "with_console"
        self.images = []
        self.source_builds = []
        self.sample_image = ""

    def compose(self, *args, data=None):
        subprocess.run(
            [
                *DOCKER, "compose", "--env-file", os.devnull,
                "--project-name", self.project,
                "--file", str(self.bundle / "compose.yaml"), *args,
            ],
            input=json.dumps(data) if data is not None else None,
            text=True, check=True,
            env={
                **docker_env(),
                **{name: self.record["passwords"][name] for name in PASSWORDS},
                "COMPOSE_PROJECT_NAME": self.project,
                "DXSCALE_PLATFORM_CONTEXT": str(self.bundle / "context"),
                "DXSCALE_PLATFORM_TARGET": self.target,
                "DXSCALE_WORKSPACE_ROOT": str(self.path / "workspaces"),
                "DXSCALE_EXECUTION_STATE_ROOT": str(self.path / "execution"),
                "DXSCALE_APPROVED_AGENT_IMAGES": json.dumps(self.images),
                SOURCE_BUILDS_ENV: json.dumps(self.source_builds),
                "DXSCALE_CONSOLE_SAMPLE_IMAGE": self.sample_image,
            },
        )

    def up(self, args):
        try:
            self.source_builds = json.loads(os.environ.get(SOURCE_BUILDS_ENV) or "[]")
        except json.JSONDecodeError:
            raise InstallError(f"{SOURCE_BUILDS_ENV} must be a JSON array.") from None
        if not isinstance(self.source_builds, list):
            raise InstallError(f"{SOURCE_BUILDS_ENV} must be a JSON array.")
        check_docker()
        self.target = "headless" if args.headless else "with_console"
        self.images = args.approved_image
        self.sample_image = args.sample_image or ""
        stage_bundle(self.bundle, self.revision)
        for directory in ("workspaces", "execution"):
            (self.path / directory).mkdir(mode=0o700, exist_ok=True)
        profiles = []
        for profile, enabled in [
            ("trusted-worker", args.trusted_worker),
            ("sample-registry", args.sample_registry),
        ]:
            if enabled:
                profiles.extend(["--profile", profile])
        self.compose(*profiles, "config", "--quiet")
        if not args.trusted_worker:
            self.compose("--profile", "trusted-worker", "stop", "worker")
        if not args.sample_registry:
            self.compose("--profile", "sample-registry", "stop", "sample-registry")
        self.compose("build", "api")
        self.compose(*profiles, "up", "--detach", "--no-build", "--wait", "--wait-timeout", "480")
        self.compose("exec", "-T", "api", "python", "/app/local_operator.py", "bootstrap",
                     data=self.operator)
        probe(self.operator, args.headless)
        if args.sample_registry:
            wait_for_sample_registry()
        print(f"Operator credential file: {self.operator_file}")
        if not args.headless:
            print(f"Console: {API_URL}/console/")

    def cli(self, args):
        if not args or args[0].startswith("-"):
            raise InstallError("Supply a dxscale command, for example: cli session")
        payload = {"api_key": self.operator["api_key"]}
        if args[0] == "deploy" and len(args) >= 2 and not args[1].startswith("-"):
            manifest = Path(args[1]).expanduser()
            if manifest.is_dir():
                manifest /= "dxscale.yaml"
            payload["manifest"] = manifest.read_text(encoding="utf-8")
            args[1] = "dxscale.yaml"
        self.compose("exec", "-T", "api", "python", "/app/local_operator.py", "cli", *args,
                     data=payload)


class ConsoleAssets(HTMLParser):
    def __init__(self):
        super().__init__()
        self.scripts = []
        self.styles = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "script" and attrs.get("src"):
            self.scripts.append(attrs["src"])
        if tag == "link" and attrs.get("rel") == "stylesheet" and attrs.get("href"):
            self.styles.append(attrs["href"])


def fetch(path, token=None):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    with HTTP.open(Request(API_URL + path, headers=headers), timeout=10) as response:
        return response.read()


def wait_for_sample_registry():
    deadline = time.monotonic() + 30
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            with HTTP.open(SAMPLE_REGISTRY_URL, timeout=min(2, remaining)) as response:
                if response.status == 200:
                    print("Sample registry readiness passed.")
                    return
        except OSError:
            pass
        time.sleep(min(0.5, max(0, deadline - time.monotonic())))
    raise InstallError("Sample registry did not return HTTP 200 on its loopback /v2/ endpoint.")


def probe(operator, headless):
    if json.loads(fetch("/healthz")).get("status") != "ok":
        raise InstallError("API health probe did not return ok.")
    ready = json.loads(fetch("/readyz", operator["api_key"]))
    if ready.get("status") != "ready":
        raise InstallError("Authenticated dependency readiness probe failed.")
    overview = json.loads(fetch("/v1/console/overview", operator["api_key"]))
    if overview.get("tenant", {}).get("id") != operator["tenant_id"]:
        raise InstallError("Operator key resolved to an unexpected workspace.")
    print("API health, dependency readiness and authenticated workspace access passed.")
    try:
        console = fetch("/console/")
    except HTTPError as exc:
        if headless and exc.code in (404, 503):
            print("Headless console route returned the expected unavailable status.")
            return
        raise
    if headless:
        raise InstallError("Console assets were served by the headless installation.")
    assets = ConsoleAssets()
    assets.feed(console.decode())
    if not assets.scripts:
        raise InstallError("Console HTML did not reference a JavaScript bundle.")
    for asset in assets.scripts + assets.styles:
        if not asset.startswith("/console/") or not fetch(asset):
            raise InstallError("A packaged console asset could not be verified.")
    print("Console HTML and referenced JavaScript/CSS passed.")


def main():
    os.umask(0o077)
    default_state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "dxscale"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, default=default_state)
    commands = parser.add_subparsers(dest="command", required=True)
    up = commands.add_parser("up", help="stage and start the local installation")
    up.add_argument("--headless", action="store_true")
    up.add_argument("--trusted-worker", action="store_true")
    up.add_argument("--approved-image", action="append", default=[], metavar="IMAGE@sha256:DIGEST")
    up.add_argument("--sample-registry", action="store_true")
    up.add_argument("--sample-image", metavar="IMAGE@sha256:DIGEST",
                    help="select an approved immutable image for the console sample")
    down = commands.add_parser("down", help="stop the installation and preserve volumes by default")
    down.add_argument("--volumes", action="store_true", help="delete the installation's named volumes")
    commands.add_parser("ps", help="show all installation services")
    commands.add_parser("info", help="show the state path, Compose project and source revision")
    check = commands.add_parser("probe", help="check API readiness and console assets")
    check.add_argument("--headless", action="store_true")
    cli = commands.add_parser("cli", help="run the packaged dxscale CLI as the local operator")
    cli.add_argument("cli_args", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if args.command == "up":
        if args.trusted_worker != bool(args.approved_image) or any(
            not IMMUTABLE_IMAGE.fullmatch(image) for image in args.approved_image
        ):
            parser.error("--trusted-worker requires one or more digest-pinned --approved-image values")
        if args.sample_image is not None and (
            not args.sample_registry or not args.trusted_worker
            or args.sample_image not in args.approved_image
        ):
            parser.error(
                "--sample-image requires --sample-registry, --trusted-worker and an exact "
                "digest-pinned --approved-image match"
            )
    path = args.state_dir.expanduser()
    try:
        if sys.platform != "linux":
            raise InstallError("Run this installer on the dedicated Linux Docker host.")
        resolved = path.resolve()
        if resolved.is_relative_to(ROOT) or any(char in str(resolved) for char in ",\n"):
            raise InstallError("Choose a state directory outside the checkout without commas or newlines.")
        if args.command not in ("probe", "info") and not shutil.which("docker"):
            raise InstallError("Docker Engine and its Compose plugin must be installed on this host.")
        with state_lock(path, args.command == "up"):
            install = Installation(resolved, create=args.command == "up")
            if args.command == "up":
                install.up(args)
            elif args.command == "down":
                remove_volumes = ["--volumes"] if args.volumes else []
                install.compose("--profile", "*", "down", *remove_volumes)
            elif args.command == "ps":
                install.compose("--profile", "*", "ps", "--all")
            elif args.command == "info":
                print(f"State: {install.path}\nProject: {install.project}\nRevision: {install.revision}")
            elif args.command == "probe":
                probe(install.operator, args.headless)
        if args.command == "cli":
            install.cli(args.cli_args)
    except InstallError as exc:
        parser.exit(1, f"{exc}\n")
    except HTTPError as exc:
        parser.exit(1, f"Installation probe failed with HTTP {exc.code}.\n")
    except subprocess.CalledProcessError as exc:
        parser.exit(exc.returncode, f"Installation subprocess exited with status {exc.returncode}.\n")
    except (OSError, ValueError, KeyError) as exc:
        parser.exit(1, f"Unable to complete the installation command ({type(exc).__name__}).\n")


if __name__ == "__main__":
    main()
