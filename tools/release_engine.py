"""Build, verify or load the reproducible headless dxScale engine OCI bundle."""

import argparse
from datetime import UTC, datetime
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import re
from shutil import which
import subprocess
import tarfile
from tempfile import TemporaryDirectory
import tomllib
from uuid import uuid4

from stage_context import git, head, stage

BUILD_KIT = (
    "docker.io/moby/buildkit:v0.35.2@"
    "sha256:806a47f64ca083ba5729962932a9a5221cce2caf09948e20e671161835091f0c"
)
SOURCE_URL = "https://github.com/mk779779/dxScale"
PLATFORM = "linux/amd64"
TARGET = "headless_release"
ARCHIVE = "engine.oci.tar"
MANIFEST = "application/vnd.oci.image.manifest.v1+json"
CONFIG = "application/vnd.oci.image.config.v1+json"
METADATA = ("openapi.json", "migrations.json", "manifest-v1.schema.json")
NOTICES = ("LICENSE", "THIRD_PARTY_NOTICES.md")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
VERSION = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
LOCAL_TAG = re.compile(r"[a-z0-9]+(?:[._-][a-z0-9]+)*:[\w][\w.-]{0,127}", re.ASCII)


def hash_file(path):
    with path.open("rb") as stream:
        return "sha256:" + file_digest(stream, "sha256").hexdigest()


def write_json(path, value):
    path.write_text(json.dumps(value, sort_keys=True, indent=2) + "\n", encoding="utf-8")


def read_json(path):
    return json.loads(path.read_bytes())


def tar_entry(bundle, name):
    entry = bundle.getmember(name)
    if not entry.isfile():
        raise ValueError(f"Expected a regular OCI archive member {name}.")
    return entry


def read_tar_json(bundle, entry):
    if entry.size > 8 * 1024 * 1024:
        raise ValueError(f"Unexpectedly large OCI JSON member {entry.name}.")
    with bundle.extractfile(entry) as stream:
        return json.load(stream)


def verify_blob(bundle, descriptor):
    digest = descriptor["digest"]
    if not DIGEST.fullmatch(digest):
        raise ValueError("Expected an OCI sha256 descriptor.")
    entry = tar_entry(bundle, "blobs/sha256/" + digest.removeprefix("sha256:"))
    with bundle.extractfile(entry) as stream:
        actual = "sha256:" + file_digest(stream, "sha256").hexdigest()
    if entry.size != descriptor["size"] or actual != digest:
        raise ValueError(f"Invalid OCI blob {digest}.")
    return entry


def inspect_archive(path):
    with tarfile.open(path, "r:") as bundle:
        layout = read_tar_json(bundle, tar_entry(bundle, "oci-layout"))
        index = read_tar_json(bundle, tar_entry(bundle, "index.json"))
        images = index["manifests"]
        if layout["imageLayoutVersion"] != "1.0.0" or index["schemaVersion"] != 2:
            raise ValueError("Unexpected OCI layout or index version.")
        if len(images) != 1 or images[0]["mediaType"] != MANIFEST:
            raise ValueError("Expected a single OCI image manifest in the archive.")

        image = images[0]
        manifest = read_tar_json(bundle, verify_blob(bundle, image))
        if manifest["schemaVersion"] != 2 or manifest["config"]["mediaType"] != CONFIG:
            raise ValueError("Unexpected OCI image manifest or config type.")
        config = read_tar_json(bundle, verify_blob(bundle, manifest["config"]))
        platform = f"{config['os']}/{config['architecture']}"
        if platform != PLATFORM:
            raise ValueError(f"Expected {PLATFORM}, found {platform}.")
        for layer in manifest["layers"]:
            verify_blob(bundle, layer)

    return {
        "archive": ARCHIVE,
        "archive_sha256": hash_file(path),
        "config_digest": manifest["config"]["digest"],
        "digest": image["digest"],
        "media_type": MANIFEST,
        "platform": platform,
        "target": TARGET,
    }, config


def validate_source(config, version, revision, epoch):
    labels = config["config"]["Labels"]
    expected = {
        "org.opencontainers.image.source": SOURCE_URL,
        "org.opencontainers.image.revision": revision,
        "org.opencontainers.image.version": version,
    }
    if any(labels.get(name) != value for name, value in expected.items()):
        raise ValueError("OCI source, revision or version label differs from release metadata.")
    created = datetime.fromisoformat(config["created"])
    if created != datetime.fromtimestamp(epoch, UTC):
        raise ValueError("OCI creation timestamp differs from the source commit timestamp.")


def verify_release(directory, expected_digest=None):
    release = read_json(directory / "release.json")
    if release["schema_version"] != 1 or not VERSION.fullmatch(release["version"]):
        raise ValueError("Unsupported release metadata version.")
    image, config = inspect_archive(directory / ARCHIVE)
    if image != release["image"] or image["digest"] != release["reproducibility"]["second_digest"]:
        raise ValueError("OCI image differs from the recorded release.")
    if expected_digest is not None and image["digest"] != expected_digest:
        raise ValueError(f"OCI image does not match expected digest {expected_digest}.")
    source = release["source"]
    if source["repository"] != SOURCE_URL or not re.fullmatch("[0-9a-f]{40}", source["revision"]):
        raise ValueError("Unexpected source reference in release metadata.")
    validate_source(config, release["version"], source["revision"], source["date_epoch"])
    for name in METADATA:
        if hash_file(directory / name) != release["metadata"][name]:
            raise ValueError(f"Metadata checksum differs for {name}.")
    return image


def docker(*args, **options):
    return subprocess.run(["docker", *args], check=True, **options)


def stage_release_context(context, revision, epoch):
    stage("platform", context, revision=revision)
    notices = context / "release-licenses"
    notices.mkdir()
    notices.chmod(0o755)
    for name in NOTICES:
        entry = git("ls-tree", revision, "--", name).decode().strip()
        if not entry or entry.split()[0] != "100644":
            raise ValueError(f"Release requires a regular committed {name} file.")
        path = notices / name
        with path.open("xb") as file:
            file.write(git("cat-file", "blob", f"{revision}:{name}"))
        path.chmod(0o644)
    # Normalize checkout-independent timestamps for every Docker input.
    for path in (*context.rglob("*"), context):
        os.utime(path, (epoch, epoch))
    return {name: hash_file(notices / name) for name in NOTICES}


def run_clean_build(context, archive, version, revision, epoch):
    builder = f"dxscale-release-{uuid4().hex}"
    docker("buildx", "create", "--name", builder, "--driver", "docker-container",
           "--driver-opt", f"image={BUILD_KIT}")
    try:
        docker(
            "buildx", "build", "--builder", builder, "--progress", "plain", "--pull", "--no-cache",
            "--platform", PLATFORM, "--target", TARGET, "--provenance=false", "--sbom=false",
            "--build-arg", f"SOURCE_DATE_EPOCH={epoch}",
            "--label", f"org.opencontainers.image.source={SOURCE_URL}",
            "--label", f"org.opencontainers.image.revision={revision}",
            "--label", f"org.opencontainers.image.version={version}",
            "--output",
            f"type=oci,dest={archive},oci-mediatypes=true,compression=gzip,rewrite-timestamp=true",
            str(context),
        )
    finally:
        docker("buildx", "rm", builder)


def docker_image_id(tag):
    return docker(
        "image", "ls", "--quiet", "--no-trunc", "--filter", f"reference={tag}",
        capture_output=True, text=True,
    ).stdout.strip()


def load_image(directory, image, tag):
    if not LOCAL_TAG.fullmatch(tag):
        raise ValueError("Use a local image name and explicit tag such as dxscale-engine:test.")
    current = docker_image_id(tag)
    if current and current != image["config_digest"]:
        raise ValueError(f"Local tag {tag} already references a different image.")
    if not current:
        # Docker uses the config digest as its image ID. Preserve the original OCI
        # manifest in the release archive for registry publication.
        daemon = os.environ.get("DOCKER_HOST") if not os.environ.get("DOCKER_CONTEXT") else None
        if not daemon:
            daemon = docker("context", "inspect", "--format", "{{.Endpoints.docker.Host}}",
                            capture_output=True, text=True).stdout.strip()
        subprocess.run(
            ["skopeo", "copy", "--dest-daemon-host", daemon,
             f"oci-archive:{directory / ARCHIVE}", f"docker-daemon:{tag}"],
            check=True,
        )
    if docker_image_id(tag) != image["config_digest"]:
        raise ValueError("The Docker image ID differs from the verified OCI config digest.")


def extract_image_metadata(directory, image, extractor):
    tag = f"dxscale-engine-release:{uuid4().hex}"
    try:
        load_image(directory, image, tag)
        result = docker(
            "run", "--rm", "--pull=never", "--network", "none", "--read-only", "-i",
            "--env", "PYTHONHASHSEED=0", "--entrypoint", "python", image["config_digest"], "-",
            input=extractor, stdout=subprocess.PIPE,
        )
    finally:
        if docker_image_id(tag) == image["config_digest"]:
            docker("image", "rm", tag)
    return json.loads(result.stdout)


def build_release(destination, version):
    if not VERSION.fullmatch(version):
        raise ValueError("Expected an engine MAJOR.MINOR.PATCH version without a leading v.")
    if destination.exists():
        raise ValueError("Release output directory already exists.")
    revision = head()
    epoch = int(git("show", "-s", "--format=%ct", revision))
    project = tomllib.loads(git("show", f"{revision}:platform/pyproject.toml").decode())
    if version != project["project"]["version"]:
        raise ValueError("The release version must match platform/pyproject.toml at HEAD.")
    for command in ("docker", "skopeo"):
        if which(command) is None:
            raise ValueError(f"Install {command} before building a release bundle.")

    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".dxscale-release-", dir=destination.parent) as temp:
        work = Path(temp)
        draft = work / "bundle"
        draft.mkdir()
        results = []
        for number in (1, 2):
            context = work / f"context-{number}"
            archive = (draft if number == 1 else work) / ARCHIVE
            notices = stage_release_context(context, revision, epoch)
            run_clean_build(context, archive, version, revision, epoch)
            image, config = inspect_archive(archive)
            validate_source(config, version, revision, epoch)
            results.append(image)

        first, second = results
        if first["digest"] != second["digest"]:
            raise ValueError(
                f"Clean builds produced different digests: "
                f"{first['digest']} and {second['digest']}."
            )
        extractor = git("show", f"{revision}:tools/release_engine_metadata.py")
        metadata = extract_image_metadata(draft, first, extractor)
        if metadata["notices"] != notices:
            raise ValueError("Image license and notices differ from the committed source files.")
        write_json(draft / "openapi.json", metadata["openapi"])
        write_json(draft / "migrations.json", metadata["migrations"])
        schema = git("show", f"{revision}:platform/schemas/manifest-v1.schema.json")
        (draft / "manifest-v1.schema.json").write_bytes(schema)
        release = {
            "schema_version": 1,
            "version": version,
            "source": {"repository": SOURCE_URL, "revision": revision, "date_epoch": epoch},
            "image": first,
            "metadata": {name: hash_file(draft / name) for name in METADATA},
            "reproducibility": {"builder": BUILD_KIT, "second_digest": second["digest"]},
        }
        write_json(draft / "release.json", release)
        if destination.exists():
            raise ValueError("Release output directory already exists.")
        draft.rename(destination)
    print(f"Built engine {version} ({first['digest']}) from {revision}.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("build", help="run two clean builds and write a new bundle")
    build.add_argument("--version", required=True)
    build.add_argument("--platform", choices=(PLATFORM,), default=PLATFORM)
    build.add_argument("--output", type=Path, required=True)
    verify = commands.add_parser("verify", help="verify a bundle without a Docker daemon")
    load = commands.add_parser("load", help="verify and import into the local Docker daemon")
    for command in (verify, load):
        command.add_argument("directory", type=Path)
        command.add_argument("--digest", help="expected OCI manifest digest")
    load.add_argument("--tag", required=True, help="local name and explicit tag")
    args = parser.parse_args()

    try:
        if args.command == "build":
            build_release(args.output.absolute(), args.version)
        else:
            directory = args.directory.absolute()
            image = verify_release(directory, args.digest)
            if args.command == "load":
                load_image(directory, image, args.tag)
            print(f"Verified engine {image['digest']}.")
    except (KeyError, OSError, TypeError, ValueError, tarfile.TarError,
            subprocess.CalledProcessError) as error:
        parser.exit(1, f"Engine release failed: {error}\n")


if __name__ == "__main__":
    main()
