import json
import socket
import subprocess
from hashlib import sha256
from pathlib import Path

import pytest
from typer.testing import CliRunner

from dxscale.cli.main import app
from dxscale.contracts.execution import MAX_EVENT_LINE_BYTES
from dxscale.contracts.source_build import MAX_PYTHON_REQUIREMENTS_BYTES


@pytest.fixture
def project(tmp_path):
    (tmp_path / "agent.py").write_text("pass\n")
    (tmp_path / "requirements.txt").write_text("example==1.0 --hash=sha256:" + "a" * 64 + "\n")
    samples = tmp_path / "samples"
    samples.mkdir()
    request = {
        "tenant_id": "synthetic-tenant",
        "run_id": "synthetic-run",
        "session_id": "synthetic-session",
        "agent_version_id": "synthetic-version",
        "image": "example.invalid/agent:fixture",
        "entrypoint": ["python", "/app/agent.py"],
        "task": "Return a sample value",
        "workspace_key": "synthetic-workspace",
    }
    (samples / "request.json").write_text(json.dumps(request))
    (samples / "result.json").write_text('{"status":"completed","result":{"value":42}}')
    (samples / "events.jsonl").write_text('{"event_key":"event-1","type":"tool.completed"}\n')
    return tmp_path


def check(project: Path, *options: str, samples: Path | None = None):
    return CliRunner().invoke(app, [
        "check-agent", str(project), "--samples", str(samples if samples is not None else project / "samples"), *options,
    ])


def test_synthetic_inputs_pass_offline(project, monkeypatch):
    def unexpected_call(*_args, **_kwargs):
        pytest.fail("contract check must not use network or launch a process")

    monkeypatch.setattr(socket.socket, "connect", unexpected_call)
    monkeypatch.setattr(socket.socket, "connect_ex", unexpected_call)
    monkeypatch.setattr(subprocess, "Popen", unexpected_call)
    monkeypatch.delenv("DXSCALE_API_KEY", raising=False)
    result = check(project)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {
        "status": "passed",
        "framework": "langgraph",
        "wheelhouse_staged": False,
        "events_checked": 1,
        "lock_digest": "sha256:" + sha256((project / "requirements.txt").read_bytes()).hexdigest(),
    }


def test_self_hosted_example_accepts_its_documented_entrypoint(project):
    example = Path(__file__).resolve().parents[2] / "examples" / "langgraph-agent"
    samples = project / "samples"
    request_path = samples / "request.json"
    request = json.loads(request_path.read_bytes())
    request["entrypoint"] = ["python", "/opt/agent/agent.py"]
    request_path.write_text(json.dumps(request))

    result = check(example, samples=samples)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["lock_digest"] == (
        "sha256:" + sha256((example / "requirements.txt").read_bytes()).hexdigest()
    )


@pytest.mark.parametrize(("entrypoint", "message"), [
    (["sh", "/app/agent.py"], "python or python3"),
    (["python", "agent.py"], "under /app"),
    (["python", "/app/../agent.py"], "under /app"),
    (["python", "/opt/agent/../agent/agent.py"], "under /app or /opt/agent"),
    (["python", "/opt/agent-other/agent.py"], "under /app or /opt/agent"),
    (["python", "/app/missing.py"], "entrypoint (missing.py) is missing"),
])
def test_bad_source_entrypoint_has_actionable_error(project, entrypoint, message):
    sample = project / "samples" / "request.json"
    request = json.loads(sample.read_bytes())
    request["entrypoint"] = entrypoint
    sample.write_text(json.dumps(request))
    result = check(project)
    assert result.exit_code == 2
    assert message in result.stderr


@pytest.mark.parametrize(("content", "message"), [
    (None, "is missing"),
    ("example\n", "exact version and SHA-256 hash"),
    ("Example_Pkg==1.0 --hash=sha256:" + "a" * 64 + "\n"
     "example.pkg==2.0 --hash=sha256:" + "b" * 64, "repeats a normalized package name"),
    ("#" * (MAX_PYTHON_REQUIREMENTS_BYTES + 1), f"exceeds {MAX_PYTHON_REQUIREMENTS_BYTES} bytes"),
])
def test_unusable_requirements_have_actionable_errors(project, content, message):
    requirements = project / "requirements.txt"
    if content is None:
        requirements.unlink()
    else:
        requirements.write_text(content)
    result = check(project)
    assert result.exit_code == 2
    assert "requirements.txt" in result.stderr
    assert message in result.stderr


@pytest.mark.parametrize(("name", "content", "message"), [
    ("request.json", b'{}', "request.json field tenant_id"),
    ("result.json", b'invalid synthetic content', "result.json must contain valid JSON"),
    ("result.json", b'{"status":"invalid synthetic content"}', "result.json field status"),
    ("result.json", b'{"status":"completed","cost_usd":1e9999}', "cost_usd must be finite"),
    ("result.json", b'{"status":"completed","result":{"n":NaN}}', "finite numbers"),
    ("events.jsonl", b'{"event_key":"e","type":"t","schema_version":2}\n', "schema_version must be 1"),
    ("events.jsonl", b'{"event_key":"e","type":"t"}', "must end with a newline"),
    ("events.jsonl", b' ' * MAX_EVENT_LINE_BYTES + b'\n', "events.jsonl line 1 exceeds"),
    ("events.jsonl", b'{"event_key":"e","type":"t","payload":{"n":1,"n":2}}\n', "unique keys"),
])
def test_bad_samples_report_location_without_echoing_input(project, name, content, message):
    (project / "samples" / name).write_bytes(content)
    result = check(project)
    assert result.exit_code == 2
    assert message in result.stderr
    assert "invalid synthetic content" not in result.stderr


def test_required_staged_wheels_are_checked_without_opening_a_wheel(project):
    result = check(project, "--require-staged-wheels")
    assert result.exit_code == 2
    assert "stage the target-compatible wheels in wheels/" in result.stderr
    wheels = project / "wheels"
    wheels.mkdir()
    (wheels / "example-1.0-py3-none-any.whl").write_bytes(b"synthetic wheel stub")
    result = check(project, "--require-staged-wheels")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["wheelhouse_staged"] is True


def test_symlinked_project_file_is_not_read(project, tmp_path):
    lockfile = project / "requirements.txt"
    target = tmp_path / "lock-target"
    lockfile.rename(target)
    lockfile.symlink_to(target)
    result = check(project)
    assert result.exit_code == 2
    assert "requirements.txt must be a regular file without symlinks" in result.stderr


def test_empty_event_stream_is_valid(project):
    (project / "samples" / "events.jsonl").write_bytes(b"")
    result = check(project)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["events_checked"] == 0
