"""Exercise installer packaging and sample selection without a Docker daemon."""

import importlib
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

IMAGE = "127.0.0.1:55000/dxscale/langgraph@sha256:" + "a" * 64
OTHER = "127.0.0.1:55000/dxscale/other@sha256:" + "b" * 64
SAMPLE_ENV = "DXSCALE_CONSOLE_SAMPLE_IMAGE"
SOURCE_BUILDS_ENV = "DXSCALE_APPROVED_SOURCE_BUILDS"


@pytest.mark.parametrize(("name", "files"), [
    ("platform", (
        "src/dxscale/db/session.py", "src/dxscale/contracts/source_provenance.py",
        "migrations/env.py", "console/src/main.tsx",
    )),
    ("langgraph", ("agent.py", "requirements.txt")),
])
def test_staged_context_modes_with_private_umask(monkeypatch, tmp_path, name, files):
    tools = Path(__file__).resolve().parents[2] / "tools"
    monkeypatch.syspath_prepend(str(tools))
    stage_context = importlib.import_module("stage_context")
    destination = tmp_path / "context"

    prior_umask = os.umask(0o077)
    try:
        stage_context.stage(name, destination)
    finally:
        os.umask(prior_umask)

    assert stat.S_IMODE(destination.stat().st_mode) == 0o700
    for directory in destination.rglob("*"):
        if directory.is_dir():
            assert stat.S_IMODE(directory.stat().st_mode) == 0o755, directory
    for file in files:
        assert stat.S_IMODE((destination / file).stat().st_mode) == 0o644, file

    # The staging manifest and Docker's deny-by-default context must agree.
    # Docker reads .dockerignore even when the build excludes it from COPY.
    default_rule, *exceptions = (destination / ".dockerignore").read_text().splitlines()
    assert default_rule in {"*", "**"}
    assert all(pattern.startswith("!") for pattern in exceptions)
    docker_files = {pattern[1:] for pattern in exceptions} - {".dockerignore"}
    staged_files = {
        path.relative_to(destination).as_posix()
        for path in destination.rglob("*")
        if path.is_file()
    } - {".dockerignore"}
    # The headless release builder stages its notices after the local context.
    release_only = (
        {"release-licenses/LICENSE", "release-licenses/THIRD_PARTY_NOTICES.md"}
        if name == "platform"
        else set()
    )
    assert docker_files == staged_files | release_only
    if name == "platform":
        source_migrations = {
            path.removeprefix("platform/")
            for path in stage_context.git(
                "ls-tree", "-r", "--name-only", stage_context.head(), "platform/migrations/versions",
            ).decode().splitlines()
            if path.endswith(".py")
        }
        assert source_migrations <= staged_files


@pytest.fixture
def run_installer(monkeypatch, tmp_path):
    tools = Path(__file__).resolve().parents[2] / "tools"
    monkeypatch.syspath_prepend(str(tools))
    install = importlib.import_module("install")
    calls = []

    def capture(_command, *, env, **_):
        calls.append((
            env[SAMPLE_ENV], env["DXSCALE_PLATFORM_TARGET"],
            json.loads(env["DXSCALE_APPROVED_AGENT_IMAGES"]),
            json.loads(env[SOURCE_BUILDS_ENV]),
        ))

    monkeypatch.setattr(install, "subprocess", SimpleNamespace(
        run=capture, CalledProcessError=subprocess.CalledProcessError,
    ))
    monkeypatch.setattr(install, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(install, "shutil", SimpleNamespace(which=lambda _: "/usr/bin/docker"))
    monkeypatch.setattr(install, "head", lambda: "c" * 40)
    monkeypatch.setattr(install, "stage_bundle", lambda *_: None)
    monkeypatch.setattr(install, "check_docker", lambda: None)
    monkeypatch.setattr(install, "probe", lambda *_: None)
    monkeypatch.setattr(install, "wait_for_sample_registry", lambda: None)
    monkeypatch.setenv(SAMPLE_ENV, OTHER)
    monkeypatch.setenv("DXSCALE_APPROVED_AGENT_IMAGES", json.dumps([IMAGE]))
    monkeypatch.delenv(SOURCE_BUILDS_ENV, raising=False)

    def run(*arguments):
        state = tmp_path / "state"
        monkeypatch.setattr(sys, "argv", ["install.py", "--state-dir", str(state), *arguments])
        calls.clear()
        prior_umask = os.umask(0o077)
        try:
            install.main()
        finally:
            os.umask(prior_umask)
        return list(calls)

    return run


@pytest.mark.parametrize(("profile_flags", "selection"), [
    (["--trusted-worker", "--approved-image", IMAGE], IMAGE),
    (["--sample-registry"], IMAGE),
    (["--sample-registry", "--trusted-worker", "--approved-image", IMAGE], OTHER),
    (["--sample-registry", "--trusted-worker", "--approved-image", IMAGE],
     IMAGE.split("@", 1)[0] + ":local"),
    (["--sample-registry", "--trusted-worker", "--approved-image", IMAGE],
     IMAGE.replace("/langgraph@", "/alias@")),
    (["--sample-registry", "--trusted-worker", "--approved-image", IMAGE], ""),
])
def test_sample_requires_both_profiles_and_exact_approved_digest(
    run_installer, capsys, profile_flags, selection,
):
    with pytest.raises(SystemExit) as exit_info:
        run_installer("up", *profile_flags, "--sample-image", selection)
    assert exit_info.value.code == 2
    assert "--sample-image requires" in capsys.readouterr().err


def test_sample_image_selection_is_explicit_per_startup(run_installer):
    approvals = [
        "--sample-registry", "--trusted-worker", "--approved-image", OTHER,
        "--approved-image", IMAGE,
    ]
    for flags, expected, target, approved_images in [
        (("up",), "", "with_console", []),
        (("up", "--sample-registry"), "", "with_console", []),
        (("up", *approvals), "", "with_console", [OTHER, IMAGE]),
        (("up", "--headless", *approvals, "--sample-image", IMAGE), IMAGE, "headless", [OTHER, IMAGE]),
        (("up", *approvals, "--sample-image", OTHER), OTHER, "with_console", [OTHER, IMAGE]),
        (("up", "--sample-registry"), "", "with_console", []),
        (("down",), "", "with_console", []),
        (("up",), "", "with_console", []),
    ]:
        calls = run_installer(*flags)
        assert calls
        for call in calls:
            assert call == (expected, target, approved_images, [])


def test_source_build_bindings_are_supplied_on_each_startup(run_installer, monkeypatch):
    bindings = [{
        "workspace_id": "workspace-fixture",
        "image": IMAGE,
        "source_build": {
            "repository_id": "repo-fixture",
            "commit_sha": "ab" * 20,
            "build_id": "build-fixture",
            "image_digest": "sha256:" + "a" * 64,
        },
    }]
    monkeypatch.setenv(SOURCE_BUILDS_ENV, json.dumps(bindings, indent=2))
    approvals = ("up", "--trusted-worker", "--approved-image", IMAGE)
    for flags, images, expected in ((approvals, [IMAGE], bindings), (("down",), [], [])):
        calls = run_installer(*flags)
        assert calls
        assert all(call == ("", "with_console", images, expected) for call in calls)

    monkeypatch.delenv(SOURCE_BUILDS_ENV)
    calls = run_installer(*approvals)
    assert calls
    assert all(call == ("", "with_console", [IMAGE], []) for call in calls)


@pytest.mark.parametrize("raw", ["{", "{}"])
def test_source_build_bindings_require_a_json_array(run_installer, monkeypatch, capsys, raw):
    monkeypatch.setenv(SOURCE_BUILDS_ENV, raw)
    with pytest.raises(SystemExit) as exit_info:
        run_installer("up")
    assert exit_info.value.code == 1
    assert f"{SOURCE_BUILDS_ENV} must be a JSON array" in capsys.readouterr().err
