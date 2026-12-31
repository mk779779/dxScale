"""Probe the approved-image LangGraph preview on a disposable loopback install."""

import argparse
import hashlib
import http.client
import json
import os
import re
import signal
import stat
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

SHA = r"[0-9a-f]{40}"
DIGEST = r"sha256:[0-9a-f]{64}"
FIXTURE_IMAGE = r"[a-zA-Z0-9][a-zA-Z0-9._:/-]*@" + DIGEST
TASK = {"a": 2, "b": 40}
ENTRYPOINT = ["python", "/opt/agent/agent.py"]
LIMITS = {"timeout_seconds": 120, "memory_mb": 512, "max_cost_usd": 0.01}
MAX_BODY = 1024 * 1024
TERMINAL = {"completed", "failed", "cancelled"}
KNOWN_ERRORS = {
    "admission_deadline_exceeded", "budget_limit", "concurrency_limit",
    "artifact_unavailable", "execution_protocol_error", "invalid_task", "not_found",
    "process_exit_mismatch", "recovery_required", "tool_execution_failed", "tool_policy",
    "unapproved_image", "version_limit",
}


@dataclass(frozen=True)
class FixtureCase:
    tool: str
    value: int
    call_id: str

    @property
    def result(self):
        return {"tool": self.tool, "value": self.value}


DEFAULT_CASE = "sample"
CASES = {
    DEFAULT_CASE: FixtureCase("add_numbers", 42, "add-1"),
    "custom-multiply": FixtureCase("multiply_numbers", 80, "multiply-1"),
}


class ProbeError(Exception):
    pass


def require(condition, message):
    if not condition:
        raise ProbeError(message)


def fingerprint(value):
    document = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(document.encode()).hexdigest()


def identifier(value):
    try:
        canonical = str(UUID(value))
    except (ValueError, AttributeError, TypeError):
        return None
    return canonical if canonical == value else None


def checked_id(value, label):
    require(identifier(value) is not None, f"Expected a canonical {label} UUID")
    return value


def parse_json(data, label):
    try:
        return json.loads(data)
    except (ValueError, RecursionError):
        raise ProbeError(f"Invalid JSON from {label}") from None


def private_json(path, label):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as file:
            info = os.fstat(file.fileno())
            require(
                stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                and info.st_mode & 0o077 == 0,
                f"{label} must be an owner-only regular file",
            )
            data = file.read(65537)
    except OSError:
        raise ProbeError(f"Cannot open {label} as a private file") from None
    require(len(data) <= 65536, f"{label} exceeds 64 KiB")
    value = parse_json(data, label)
    require(isinstance(value, dict), f"Expected an object in {label}")
    return value


def credentials(path, label):
    doc = private_json(path, label)
    token = doc.get("api_key")
    require(
        isinstance(token, str) and re.fullmatch(r"dxs_[a-zA-Z0-9_-]{32,128}", token),
        f"Expected a bootstrap key in {label}",
    )
    return checked_id(doc.get("tenant_id"), "tenant"), token


class API:
    def __init__(self, port, token=None):
        self.port = port
        self.token = token

    def request(self, method, path, expected, *, body=None, headers=None, timeout=5):
        require(path.startswith("/") and not path.startswith("//"), "Invalid probe path")
        sent = {"Accept": "application/json", **(headers or {})}
        if self.token:
            sent["Authorization"] = f"Bearer {self.token}"
        encoded = None
        if body is not None:
            encoded = json.dumps(body).encode()
            sent["Content-Type"] = "application/json"
        # A numeric IPv4 loopback address, direct socket, and no redirects.
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        label = f"{method} {path}"

        def expire(_signal, _frame):
            raise ProbeError(f"{label} exceeded its request deadline")

        # The CLI runs on the main thread in the Linux VM. Bound the whole
        # exchange, including HTTP headers and repeated successful socket reads.
        previous_handler = signal.signal(signal.SIGALRM, expire)
        try:
            signal.setitimer(signal.ITIMER_REAL, timeout)
            connection.request(method, path, encoded, sent)
            with connection.getresponse() as response:
                content_type = response.getheader("Content-Type", "").split(";", 1)[0]
                data = response.read(MAX_BODY + 1)
                require(len(data) <= MAX_BODY, f"{label} exceeded 1 MiB")
                if response.status != expected:
                    code = None
                    if content_type == "application/json":
                        try:
                            code = json.loads(data)["error"]["code"]
                        except (ValueError, RecursionError, KeyError, TypeError):
                            pass
                    detail = f" ({code})" if isinstance(code, str) and code in KNOWN_ERRORS else ""
                    raise ProbeError(f"{label}: HTTP {response.status}{detail}, expected {expected}")
                return content_type, data
        except (OSError, http.client.HTTPException):
            raise ProbeError(f"{label}: loopback request did not complete") from None
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous_handler)
            connection.close()

    def json(self, method, path, expected=200, **kwargs):
        content_type, body = self.request(method, path, expected, **kwargs)
        require(content_type == "application/json", f"{method} {path}: expected JSON")
        value = parse_json(body, f"{method} {path}")
        require(isinstance(value, (dict, list)), f"{method} {path}: expected JSON object or list")
        return value


def check_environment(owner, other, owner_id, other_id, receipt, *, headless=False):
    public = API(owner.port)
    require(public.json("GET", "/healthz") == {"status": "ok"}, "Liveness did not return ok")
    if headless:
        unavailable = public.json("GET", "/console/", 503)
        require(unavailable["error"]["code"] == "console_not_built", "Expected headless console status")
    else:
        content_type, _ = public.request("GET", "/console/", 200, headers={"Accept": "text/html"})
        require(content_type == "text/html", "Console entry point did not return HTML")
    require(owner.json("GET", "/readyz") == {
        "status": "ready",
        "dependencies": {name: "healthy" for name in ("database", "temporal", "object_store")},
    }, "Dependency readiness did not report database, Temporal and object storage healthy")
    for api, tenant_id in ((owner, owner_id), (other, other_id)):
        tenant = api.json("GET", "/v1/console/overview")["tenant"]
        require(
            tenant["id"] == tenant_id and "admin" in tenant["roles"],
            "Bootstrap credential must match its workspace and have the admin role",
        )
    receipt["checks"].extend([
        "liveness", "headless_console_status" if headless else "console_html",
        "dependency_readiness", "two_workspace_credentials",
    ])


def launch(owner, image, receipt):
    ids = receipt["ids"]
    name = f"qualification-{uuid4()}"
    agent = owner.json("POST", "/v1/agents", 201, body={"name": name})
    ids["agent"] = checked_id(agent["id"], "agent")
    versions_path = f"/v1/agents/{ids['agent']}/versions"
    release = {"image": image, "entrypoint": ENTRYPOINT, "limits": LIMITS}
    mutable_image = "registry.test/dxscale/qualification-fixture:" + "candidate-" + "0" * 32
    invalid = owner.json(
        "POST", versions_path, 422, body={**release, "image": mutable_image},
    )
    require(
        any(
            error["loc"] == ["body", "image"] and error["type"] == "string_pattern_mismatch"
            for error in invalid["detail"]
        ),
        "Expected validation to reject a mutable image",
    )
    repository = image.rsplit("@", 1)[0]
    unapproved_image = f"{repository}@sha256:{uuid4().hex}{uuid4().hex}"
    blocked = owner.json("POST", versions_path, 422, body={**release, "image": unapproved_image})
    require(blocked["error"]["code"] == "unapproved_image", "Expected image allowlist denial")
    receipt["checks"].extend(["mutable_image_denial", "unapproved_image_denial"])
    version = owner.json("POST", versions_path, 201, body=release)
    ids["version"] = checked_id(version["id"], "version")
    receipt["checks"].append("api_approved_image_deploy")
    session = owner.json("POST", "/v1/sessions", 201, body={})
    ids["session"] = checked_id(session["id"], "session")
    idempotency_key = str(uuid4())
    receipt["idempotency_key"] = idempotency_key
    path = f"/v1/sessions/{ids['session']}/runs"
    body = {"agent_version_id": ids["version"], "task": json.dumps(TASK), "limits": LIMITS}
    headers = {"Idempotency-Key": idempotency_key}
    run = owner.json("POST", path, 202, body=body, headers=headers)
    ids["run"] = checked_id(run["id"], "run")
    receipt["checks"].append("api_task_submitted")
    repeat = owner.json("POST", path, 202, body=body, headers=headers)
    require(repeat["id"] == ids["run"], "Idempotent submission did not retain the same run ID")
    receipt["checks"].append("api_idempotent_run_identity")
    changed = {**body, "task": json.dumps({"a": 2, "b": 41})}
    conflict = owner.json("POST", path, 409, body=changed, headers=headers)
    require(conflict["error"]["code"] == "idempotency_conflict", "Expected changed task denial")
    receipt["checks"].append("api_idempotency_conflict")


def wait_for_result(owner, run_id, wait_seconds):
    deadline = time.monotonic() + wait_seconds
    while deadline > time.monotonic():
        budget = min(5, deadline - time.monotonic())
        if budget <= 0:
            break
        run = owner.json("GET", f"/v1/runs/{run_id}", timeout=budget)
        status = run["status"]
        if status == "completed":
            return run
        if status in TERMINAL:
            result = run.get("result")
            code = result.get("error_code") if isinstance(result, dict) else None
            detail = f" ({code})" if isinstance(code, str) and code in KNOWN_ERRORS else ""
            raise ProbeError(f"Fixture run became {status}{detail}")
        require(status in {"queued", "running"}, "Unexpected run status")
        time.sleep(max(0, min(1, deadline - time.monotonic())))
    raise ProbeError("Fixture did not reach a terminal result within --wait-seconds")


def event_stream(owner, run_id, case):
    content_type, data = owner.request(
        "GET", f"/v1/runs/{run_id}/events", 200, headers={"Accept": "text/event-stream"},
    )
    require(content_type == "text/event-stream", "Expected execution events as text/event-stream")
    events = []
    for frame in data.split(b"\n\n"):
        lines = frame.splitlines()
        fields = dict(line.split(b": ", 1) for line in lines if b": " in line)
        if frame and not frame.startswith(b":"):
            value = parse_json(fields.get(b"data", b""), "execution event")
            require(
                fields.get(b"event") == b"execution" and isinstance(value, dict)
                and fields.get(b"id") == str(value.get("sequence")).encode(),
                "Unexpected execution event envelope",
            )
            events.append(value)
    types = [event["type"] for event in events]
    require(
        len(types) >= 3 and types[0] == "run.queued" and types[-1] == "run.completed"
        and types.count("run.completed") == 1 and types.count("tool.completed") == 1
        and [event["sequence"] for event in events] == list(range(1, len(events) + 1)),
        "Expected ordered queued, tool and completed event history",
    )
    tool = events[types.index("tool.completed")]
    require(
        tool["schema_version"] == 1 and tool["event_key"] == f"langgraph:{case.call_id}"
        and tool["payload"] == {"tool": case.tool, "call_id": case.call_id},
        f"Expected the LangGraph {case.tool} tool event",
    )
    return events, tool


def saved_report(owner, run_id, case):
    artifacts = owner.json("GET", f"/v1/runs/{run_id}/artifacts")
    reports = [artifact for artifact in artifacts if artifact["filename"] == "report.json"]
    require(len(reports) == 1, "Expected exactly one managed fixture report")
    report = reports[0]
    artifact_id = checked_id(report["id"], "artifact")
    path = f"/v1/console/runs/{run_id}/artifacts/{artifact_id}/download"
    content_type, data = owner.request("GET", path, 200, timeout=15)
    require(
        content_type == "application/octet-stream" and report["media_type"] == "application/json"
        and len(data) == report["size_bytes"]
        and parse_json(data, "managed fixture report")
        == {"schema_version": 1, "result": case.result},
        "Managed fixture report bytes did not match the saved result",
    )
    return {"id": artifact_id, "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}


def saved_fixture(owner, receipt, wait_seconds, case=CASES[DEFAULT_CASE]):
    ids = receipt["ids"]
    run_id = ids["run"]
    run = wait_for_result(owner, run_id, wait_seconds)
    detail_path = f"/v1/console/runs/{run_id}"
    detail = owner.json("GET", detail_path)
    result = run["result"]
    require(
        result["status"] == "completed" and result["cost_usd"] == 0
        and result["result"] == case.result,
        f"Expected a completed LangGraph result of {case.value} from {case.tool} at zero cost",
    )
    task = parse_json(detail["task"], "saved fixture task")
    require(task == TASK, "The saved fixture task does not match the synthetic input")
    require(
        run["id"] == detail["id"] == run_id and detail["agent_version_id"] == run["agent_version_id"]
        and detail["session_id"] == run["session_id"] and detail["result"] == result
        and detail["status"] == "completed" and detail["finished_at"],
        "Saved Console run does not match the terminal API run",
    )
    for label, value in (
        ("agent", detail["agent_id"]), ("version", run["agent_version_id"]),
        ("session", run["session_id"]),
    ):
        checked_id(value, label)
        require(ids.get(label, value) == value, f"Saved run changed its {label} binding")
        ids[label] = value
    agent_path = f"/v1/agents/{ids['agent']}"
    session_path = f"/v1/sessions/{ids['session']}"
    agent = owner.json("GET", agent_path)
    session = owner.json("GET", session_path)
    versions = owner.json("GET", f"{agent_path}/versions")
    version = next((row for row in versions["items"] if row["id"] == ids["version"]), None)
    require(
        version is not None and version["agent_id"] == ids["agent"]
        and version["image"] == receipt["candidate"]["fixture_image"]
        and version["entrypoint"] == ENTRYPOINT and version["allowed_tools"] == [],
        "Saved agent version does not match the approved fixture image and entrypoint",
    )
    require(
        agent["id"] == ids["agent"] and session["id"] == ids["session"]
        and session["agent_version_id"] == ids["version"],
        "Saved agent or session is missing its fixture binding",
    )
    require(session["run_count"] == 1, "Expected exactly one run in the fresh fixture session")
    if receipt["phase"] == "api":
        require(
            agent["version_count"] == 1 and len(versions["items"]) == 1
            and versions["next_cursor"] is None,
            "Expected exactly one version for the freshly deployed fixture agent",
        )
    events, tool_event = event_stream(owner, run_id, case)
    receipt["result"] = {**result["result"], "model_cost_usd": result["cost_usd"]}
    if "fixture_case" in receipt:
        receipt["tool_event"] = {key: tool_event[key] for key in (
            "sequence", "schema_version", "type", "event_key", "payload",
        )}
    receipt["snapshot_sha256"] = fingerprint({
        "run": detail, "version": version, "events": events,
    })
    receipt["checks"].extend(["terminal_fixture_result", "saved_run_and_version", "saved_tool_event"])
    receipt["report"] = saved_report(owner, run_id, case)
    receipt["checks"].append("managed_report_download")


def verify_workspace_denial(other, receipt):
    ids = receipt["ids"]
    agent_path = f"/v1/agents/{ids['agent']}"
    run_path = f"/v1/runs/{ids['run']}"
    for path in (
        agent_path, f"{agent_path}/versions", f"/v1/sessions/{ids['session']}",
        run_path, f"{run_path}/events", f"{run_path}/artifacts", f"/v1/console/runs/{ids['run']}",
        f"/v1/console/runs/{ids['run']}/artifacts/{receipt['report']['id']}/download",
    ):
        denied = other.json("GET", path, 404)
        require(denied["error"]["code"] == "not_found", "Expected tenant-scoped absence")
    page = other.json("GET", f"/v1/runs?session_id={ids['session']}")
    require(page["items"] == [], "The second workspace run list exposed a foreign run")
    API(other.port).json("GET", run_path, 401)
    receipt["checks"].append("second_workspace_denial")


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("api", "console", "after-restart", "after-restore"))
    parser.add_argument("--case", choices=tuple(CASES), default=DEFAULT_CASE,
                        help="expected fixture behavior (default: %(default)s)")
    parser.add_argument("--confirm-disposable", action="store_true", required=True,
                        help="confirm this loopback target is a dedicated synthetic installation")
    parser.add_argument("--port", type=int, default=58000)
    parser.add_argument("--owner-key-file", type=Path, required=True)
    parser.add_argument("--other-key-file", type=Path, required=True)
    parser.add_argument("--source-sha", required=True, help="operator-verified deployed public commit")
    parser.add_argument("--fixture-source-sha", required=True)
    parser.add_argument("--platform-image-id", required=True, help="deployed image `sha256:...` ID")
    parser.add_argument("--fixture-image", required=True, help="approved immutable image reference")
    parser.add_argument("--receipt", type=Path, required=True, help="new file in an owner-only directory")
    parser.add_argument("--wait-seconds", type=int, default=150)
    parser.add_argument("--run-id", help="saved fixture run ID inspected in the signed-in console")
    parser.add_argument("--baseline", type=Path, help="passed api or console receipt")
    parser.add_argument("--operator-evidence-sha256", help="SHA-256 of the separate operator recovery log")
    args = parser.parse_args()
    for value, pattern, flag in (
        (args.source_sha, SHA, "--source-sha"),
        (args.fixture_source_sha, SHA, "--fixture-source-sha"),
        (args.platform_image_id, DIGEST, "--platform-image-id"),
        (args.fixture_image, FIXTURE_IMAGE, "--fixture-image"),
    ):
        if not re.fullmatch(pattern, value):
            parser.error(f"{flag} has an invalid format")
    if not 1 <= args.port <= 65535 or not 1 <= args.wait_seconds <= 300:
        parser.error("--port must be 1–65535 and --wait-seconds must be 1–300")
    if (args.phase == "console") != (args.run_id is not None):
        parser.error("provide --run-id only for the console phase")
    if args.run_id is not None and identifier(args.run_id) is None:
        parser.error("--run-id must be a canonical UUID")
    recovery = args.phase in {"after-restart", "after-restore"}
    if recovery != (args.baseline is not None) or recovery != (args.operator_evidence_sha256 is not None):
        parser.error("provide --baseline and --operator-evidence-sha256 only for recovery readback")
    if recovery and not re.fullmatch(r"[0-9a-f]{64}", args.operator_evidence_sha256):
        parser.error("--operator-evidence-sha256 must be 64 lowercase hex characters")
    return args


def open_receipt(path):
    info = path.parent.stat()
    require(
        info.st_uid == os.geteuid() and info.st_mode & 0o077 == 0,
        "Receipt directory must be owner-only",
    )
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    return os.fdopen(fd, "w", encoding="utf-8")


def execute(args, receipt):
    owner_id, owner_token = credentials(args.owner_key_file, "owner bootstrap")
    other_id, other_token = credentials(args.other_key_file, "second bootstrap")
    require(owner_id != other_id and owner_token != other_token, "Supply two distinct fixture workspaces")
    receipt["workspaces"] = {"owner": owner_id, "other": other_id}
    owner, other = API(args.port, owner_token), API(args.port, other_token)
    baseline = None
    if args.baseline:
        baseline = private_json(args.baseline, "baseline receipt")
        require(
            baseline.get("schema_version") == 1 and baseline.get("status") == "passed"
            and baseline.get("phase") in ("api", "console")
            and baseline.get("workspaces") == receipt["workspaces"],
            "Baseline must pass on the same workspace pair",
        )
        require(baseline.get("fixture_case", DEFAULT_CASE) == args.case,
                "Recovery fixture case must match the baseline")
        candidate = receipt["candidate"]
        baseline_candidate = baseline.get("candidate")
        require(
            isinstance(baseline_candidate, dict) and baseline_candidate.keys() == candidate.keys(),
            "Baseline must contain the candidate provenance",
        )
        baseline_image_id = baseline_candidate["platform_image_id"]
        require(
            isinstance(baseline_image_id, str) and re.fullmatch(DIGEST, baseline_image_id),
            "Baseline platform image ID must be a sha256 digest",
        )
        require(
            all(baseline_candidate[key] == candidate[key] for key in (
                "source_sha", "fixture_source_sha", "fixture_image",
            )),
            "Recovery source and fixture image must match the baseline",
        )
        if args.phase == "after-restart":
            require(candidate["platform_image_id"] == baseline_image_id,
                    "Restart platform image ID must match the baseline")
        receipt["ids"].update({
            key: checked_id(baseline["ids"][key], key)
            for key in ("run", "agent", "version", "session")
        })
        receipt["operator_evidence_sha256"] = args.operator_evidence_sha256
    check_environment(owner, other, owner_id, other_id, receipt)
    if args.phase == "api":
        launch(owner, args.fixture_image, receipt)
    elif args.phase == "console":
        receipt["ids"]["run"] = args.run_id
    saved_fixture(owner, receipt, args.wait_seconds, CASES[args.case])
    verify_workspace_denial(other, receipt)
    if baseline is not None:
        require(baseline.get("snapshot_sha256") == receipt["snapshot_sha256"],
                "Recovered public run, version or event history differs from baseline")
        receipt["checks"].append("baseline_snapshot_match")
        require(baseline.get("report") == receipt["report"], "Recovered report differs from baseline")
        receipt["checks"].append("baseline_report_match")


def main():
    args = arguments()
    receipt = {
        "schema_version": 1,
        "phase": args.phase,
        "status": "failed",
        "started_at": datetime.now(UTC).isoformat(),
        "port": args.port,
        "candidate": {key: getattr(args, key) for key in (
            "source_sha", "fixture_source_sha", "platform_image_id", "fixture_image",
        )},
        "checks": [],
        "ids": {},
    }
    if args.case != DEFAULT_CASE:
        receipt["fixture_case"] = args.case
    try:
        with open_receipt(args.receipt) as output:
            try:
                execute(args, receipt)
                receipt["status"] = "passed"
            except ProbeError as exc:
                receipt["failure"] = str(exc)
            except (KeyError, TypeError, ValueError, RecursionError):
                receipt["failure"] = "Unexpected response or receipt structure"
            except KeyboardInterrupt:
                receipt["failure"] = "Interrupted"
            receipt["finished_at"] = datetime.now(UTC).isoformat()
            json.dump(receipt, output, indent=2, sort_keys=True)
            output.write("\n")
    except (OSError, ProbeError):
        print("Could not write a new receipt in the owner-only directory.", file=sys.stderr)
        return 1
    if receipt["status"] != "passed":
        print(f"Probe failed: {receipt['failure']}", file=sys.stderr)
        return 1
    print(f"{args.phase} probe passed. Receipt contains the scoped checks and candidate identifiers.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
