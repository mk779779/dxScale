"""Offline wire-contract and evidence checks for the standalone qualification probe."""

import json
import re
import signal
import sys
import time
import unittest
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import probe

OWNER, OTHER, AGENT, VERSION, SESSION, RUN, ARTIFACT = (
    f"00000000-0000-4000-8000-{index:012d}" for index in range(1, 8)
)
OWNER_TOKEN = "dxs_" + "a" * 43
OTHER_TOKEN = "dxs_" + "b" * 43
IMAGE = "registry.test/fixture@sha256:" + "c" * 64
REBUILT_PLATFORM_IMAGE_ID = "sha256:" + "0" * 64
RUN_PATH = f"/v1/runs/{RUN}"
DETAIL_PATH = f"/v1/console/runs/{RUN}"
AGENT_PATH = f"/v1/agents/{AGENT}"
SESSION_PATH = f"/v1/sessions/{SESSION}"
REPORT_PATH = f"{DETAIL_PATH}/artifacts/{ARTIFACT}/download"
FIXTURE_RESULT = {"tool": "add_numbers", "value": 42}
CUSTOM_RESULT = {"tool": "multiply_numbers", "value": 80}


def events(tool="add_numbers", call_id="add-1"):
    records = [
        ("platform:queued", "run.queued", {}),
        ("platform:running", "run.running", {}),
        (f"langgraph:{call_id}", "tool.completed", {"tool": tool, "call_id": call_id}),
        ("platform:terminal", "run.completed", {"cost_usd": 0, "error_code": None}),
    ]
    data = []
    for seq, (key, event_type, payload) in enumerate(records, 1):
        obj = {"sequence": seq, "event_key": key, "schema_version": 1, "type": event_type,
               "payload": payload, "created_at": "2026-12-31T01:00:00+00:00"}
        data.append(f"id: {seq}\nevent: execution\ndata: {json.dumps(obj)}\n\n")
    return "".join(data).encode()


class ProbeTest(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.owner_file = self.bootstrap("owner", OWNER, OWNER_TOKEN)
        self.other_file = self.bootstrap("other", OTHER, OTHER_TOKEN)
        self.mutations = []
        self.result = FIXTURE_RESULT
        self.events = events()
        self.report = json.dumps({"schema_version": 1, "result": FIXTURE_RESULT}).encode()
        self.leak = False
        self.run_count = 1

    def bootstrap(self, name, tenant, token):
        path = self.root / f"{name}.json"
        path.touch(mode=0o600)
        path.write_text(json.dumps({"api_key": token, "tenant_id": tenant}))
        return path

    def request(self, api, method, path, expected, **kwargs):
        status = 200
        run = {"id": RUN, "session_id": SESSION, "agent_version_id": VERSION, "status": "completed",
               "result": {"status": "completed", "cost_usd": 0, "result": self.result}}
        result = None
        if path == "/healthz" and api.token is None:
            result = {"status": "ok"}
        elif path == "/console/" and api.token is None:
            if expected == 200:
                return "text/html", b"<html></html>"
            status, result = 503, {"error": {"code": "console_not_built"}}
        elif path == RUN_PATH and api.token is None:
            status, result = 401, {"error": {"code": "unauthorized"}}
        elif path == "/readyz" and api.token == OWNER_TOKEN:
            result = {"status": "ready", "dependencies": {
                "database": "healthy", "temporal": "healthy", "object_store": "healthy",
            }}
        elif path == "/v1/console/overview" and api.token in {OWNER_TOKEN, OTHER_TOKEN}:
            result = {"tenant": {"id": OWNER if api.token == OWNER_TOKEN else OTHER, "roles": ["admin"]}}
        elif method == "POST" and api.token == OWNER_TOKEN:
            self.mutations.append((path, kwargs))
            if path == "/v1/agents":
                status, result = 201, {"id": AGENT}
            elif path == f"{AGENT_PATH}/versions":
                ref = kwargs["body"]["image"]
                if ref == IMAGE:
                    status, result = 201, {"id": VERSION}
                elif re.fullmatch(probe.FIXTURE_IMAGE, ref):
                    status, result = 422, {"error": {"code": "unapproved_image"}}
                else:
                    self.assertGreaterEqual(len(ref), 72)
                    self.assertRegex(ref, r"^registry\.test/.+:[a-zA-Z0-9_-]+$")
                    status, result = 422, {
                        "detail": [{"loc": ["body", "image"], "type": "string_pattern_mismatch"}],
                    }
            elif path == "/v1/sessions":
                status, result = 201, {"id": SESSION}
            elif path == f"{SESSION_PATH}/runs":
                if json.loads(kwargs["body"]["task"]) == {"a": 2, "b": 41}:
                    status, result = 409, {"error": {"code": "idempotency_conflict"}}
                else:
                    status, result = 202, {"id": RUN}
        elif api.token == OTHER_TOKEN:
            if path == f"/v1/runs?session_id={SESSION}":
                result = {"items": [], "next_cursor": None}
            elif path in {AGENT_PATH, f"{AGENT_PATH}/versions", SESSION_PATH, RUN_PATH,
                          f"{RUN_PATH}/events", f"{RUN_PATH}/artifacts", DETAIL_PATH, REPORT_PATH}:
                status, result = 404, {"error": {"code": "not_found"}}
                if self.leak and path == DETAIL_PATH:
                    raise probe.ProbeError(f"GET {path}: HTTP 200, expected 404")
        elif api.token == OWNER_TOKEN:
            if path == RUN_PATH:
                result = run
            elif path == DETAIL_PATH:
                result = {**run, "agent_id": AGENT, "task": '{"a":2,"b":40}',
                          "finished_at": "2026-12-31T01:00:00+00:00"}
            elif path == AGENT_PATH:
                result = {"id": AGENT, "version_count": 1}
            elif path == SESSION_PATH:
                result = {"id": SESSION, "run_count": self.run_count, "agent_version_id": VERSION}
            elif path == f"{AGENT_PATH}/versions":
                result = {"items": [{"id": VERSION, "agent_id": AGENT, "image": IMAGE,
                                     "entrypoint": probe.ENTRYPOINT, "allowed_tools": []}],
                          "next_cursor": None}
            elif path == f"{RUN_PATH}/events":
                self.assertEqual(expected, 200)
                return "text/event-stream", self.events
            elif path == f"{RUN_PATH}/artifacts":
                result = [{"id": ARTIFACT, "filename": "report.json", "media_type": "application/json",
                           "size_bytes": len(self.report)}]
            elif path == REPORT_PATH:
                self.assertEqual(expected, 200)
                return "application/octet-stream", self.report
        self.assertIsNotNone(result, f"Unrecognized mock request {method} {path}")
        self.assertEqual(status, expected)
        return "application/json", json.dumps(result).encode()

    def cli(self, name, phase, *extra):
        receipt_path = self.root / f"{name}.json"
        argv = [
            "probe.py", phase, "--confirm-disposable", "--owner-key-file", str(self.owner_file),
            "--other-key-file", str(self.other_file), "--source-sha", "d" * 40,
            "--fixture-source-sha", "e" * 40, "--platform-image-id", "sha256:" + "f" * 64,
            "--fixture-image", IMAGE, "--receipt", str(receipt_path), *extra,
        ]
        output = StringIO()

        def request(api, *args, **kwargs):
            return self.request(api, *args, **kwargs)

        with (
            patch.object(sys, "argv", argv),
            patch.object(probe.API, "request", request),
            redirect_stdout(output),
            redirect_stderr(output),
        ):
            status = probe.main()
        document = receipt_path.read_text()
        for token in (OWNER_TOKEN, OTHER_TOKEN):
            self.assertNotIn(token, output.getvalue())
            self.assertNotIn(token, document)
        self.assertEqual(receipt_path.stat().st_mode & 0o777, 0o600)
        return status, json.loads(document)

    def test_api_deploy_submission_and_saved_fixture(self):
        status, receipt = self.cli("api", "api")
        self.assertEqual(status, 0, receipt)
        self.assertEqual(receipt["ids"], {"agent": AGENT, "version": VERSION, "session": SESSION, "run": RUN})
        self.assertEqual(receipt["report"]["id"], ARTIFACT)
        self.assertNotIn("fixture_case", receipt)
        self.assertIn("second_workspace_denial", receipt["checks"])
        self.assertIn("mutable_image_denial", receipt["checks"])
        self.assertIn("unapproved_image_denial", receipt["checks"])
        self.assertIn("api_idempotency_conflict", receipt["checks"])
        self.assertEqual(len(self.mutations), 8)
        self.assertEqual(self.mutations[3][1]["body"]["image"], IMAGE)
        self.assertEqual(self.mutations[-3], self.mutations[-2])
        self.assertEqual(self.mutations[-2][1]["headers"], self.mutations[-1][1]["headers"])
        self.assertEqual(json.loads(self.mutations[-2][1]["body"]["task"]), {"a": 2, "b": 40})

    def test_headless_release_reuses_default_sample_witness(self):
        from release import witness

        self.bootstrap("operator", OWNER, OWNER_TOKEN)
        history_sha = "a" * 64
        stack = Mock(records=self.root, other_file=self.other_file)
        stack.compose.return_value = history_sha
        baseline, readback = {}, {}

        def request(api, *args, **kwargs):
            return self.request(api, *args, **kwargs)

        with patch.object(probe.API, "request", request):
            witness(stack, IMAGE, baseline)
            self.mutations.clear()
            witness(stack, IMAGE, readback, baseline)

        self.assertEqual(baseline["result"], {**FIXTURE_RESULT, "model_cost_usd": 0})
        self.assertEqual(readback["ids"]["run"], RUN)
        self.assertEqual(readback["temporal_history_sha256"], history_sha)
        self.assertIn("headless_console_status", readback["checks"])
        self.assertIn("preserved_history_and_artifact", readback["checks"])
        self.assertEqual(self.mutations, [])

    def test_custom_case_reopens_same_tool_result_and_run_after_restart(self):
        self.result = CUSTOM_RESULT
        self.events = events("multiply_numbers", "multiply-1")
        self.report = json.dumps({"schema_version": 1, "result": CUSTOM_RESULT}).encode()
        case = ("--case", "custom-multiply")
        status, api = self.cli("custom-api", "api", *case)
        self.assertEqual(status, 0, api)
        self.assertEqual(api["ids"]["run"], RUN)
        self.assertEqual(api["fixture_case"], "custom-multiply")
        self.assertEqual(api["result"], {**CUSTOM_RESULT, "model_cost_usd": 0})
        self.assertEqual(api["tool_event"], {
            "type": "tool.completed", "schema_version": 1, "sequence": 3,
            "event_key": "langgraph:multiply-1",
            "payload": {"tool": "multiply_numbers", "call_id": "multiply-1"},
        })
        self.mutations.clear()
        status, console = self.cli("custom-console", "console", *case, "--run-id", api["ids"]["run"])
        self.assertEqual(status, 0, console)
        recovery = ("--baseline", str(self.root / "custom-console.json"),
                    "--operator-evidence-sha256", "a" * 64)
        status, later = self.cli("custom-restart", "after-restart", *case, *recovery)
        self.assertEqual(status, 0, later)
        for key in ("ids", "result", "tool_event", "report", "snapshot_sha256"):
            self.assertEqual(later[key], console[key])
        self.assertEqual(api["snapshot_sha256"], later["snapshot_sha256"])
        self.assertEqual(self.mutations, [])
        with patch.object(self, "request", side_effect=AssertionError("request unexpectedly made")):
            status, wrong_case = self.cli("wrong-case", "after-restart", *recovery)
        self.assertEqual(status, 1, wrong_case)
        self.assertIn("Recovery fixture case", wrong_case["failure"])

    def test_custom_case_requires_changed_nested_event_and_report(self):
        self.result = CUSTOM_RESULT
        case = ("--case", "custom-multiply", "--run-id", RUN)
        self.events = events("multiply_numbers", "multiply-1").replace(
            b'"payload": {"tool": "multiply_numbers", "call_id": "multiply-1"}',
            b'"tool": "multiply_numbers", "call_id": "multiply-1", "payload": {}',
        )
        status, event = self.cli("wrong-event", "console", *case)
        self.assertEqual(status, 1, event)
        self.assertIn("Expected the LangGraph multiply_numbers tool event", event["failure"])
        self.events = events("multiply_numbers", "multiply-1")
        status, report = self.cli("wrong-report", "console", *case)
        self.assertEqual(status, 1, report)
        self.assertIn("Managed fixture report bytes did not match", report["failure"])

    def test_console_and_recovery_readbacks_detect_report_byte_changes(self):
        status, before = self.cli("console", "console", "--run-id", RUN)
        self.assertEqual(status, 0, before)
        flags = ("--baseline", str(self.root / "console.json"), "--operator-evidence-sha256", "a" * 64)
        for phase in ("after-restart", "after-restore"):
            status, receipt = self.cli(phase, phase, *flags)
            self.assertEqual(status, 0, receipt)
            self.assertEqual(receipt["snapshot_sha256"], before["snapshot_sha256"])
            self.assertEqual(receipt["report"], before["report"])
            self.assertIn("baseline_report_match", receipt["checks"])
        self.report += b"\n"
        status, receipt = self.cli(
            "bad-restore", "after-restore", *flags, "--platform-image-id", REBUILT_PLATFORM_IMAGE_ID,
        )
        self.assertEqual(status, 1, receipt)
        self.assertIn("Recovered report differs", receipt["failure"])
        self.assertEqual(self.mutations, [])

    def test_restore_accepts_rebuilt_platform_image_and_records_destination_id(self):
        status, before = self.cli("console", "console", "--run-id", RUN)
        self.assertEqual(status, 0, before)
        status, receipt = self.cli(
            "restored", "after-restore", "--baseline", str(self.root / "console.json"),
            "--operator-evidence-sha256", "a" * 64, "--platform-image-id", REBUILT_PLATFORM_IMAGE_ID,
        )
        self.assertEqual(status, 0, receipt)
        self.assertNotEqual(before["candidate"]["platform_image_id"], REBUILT_PLATFORM_IMAGE_ID)
        self.assertEqual(
            receipt["candidate"], {**before["candidate"], "platform_image_id": REBUILT_PLATFORM_IMAGE_ID},
        )
        for key in ("ids", "workspaces", "snapshot_sha256", "report"):
            self.assertEqual(receipt[key], before[key])
        self.assertIn("baseline_snapshot_match", receipt["checks"])
        self.assertIn("baseline_report_match", receipt["checks"])
        self.assertEqual(self.mutations, [])

    def test_recovery_rejects_changed_source_fixture_or_restart_image(self):
        status, before = self.cli("console", "console", "--run-id", RUN)
        self.assertEqual(status, 0, before)
        flags = ("--baseline", str(self.root / "console.json"), "--operator-evidence-sha256", "a" * 64)
        cases = (
            ("after-restore", "--source-sha", "1" * 40, "Recovery source and fixture image"),
            ("after-restore", "--fixture-source-sha", "2" * 40, "Recovery source and fixture image"),
            ("after-restore", "--fixture-image", "registry.test/fixture@sha256:" + "3" * 64,
             "Recovery source and fixture image"),
            ("after-restart", "--platform-image-id", REBUILT_PLATFORM_IMAGE_ID, "Restart platform image ID"),
        )
        for phase, flag, value, failure in cases:
            with (
                self.subTest(phase=phase, flag=flag),
                patch.object(self, "request", side_effect=AssertionError("request unexpectedly made")),
            ):
                status, receipt = self.cli(f"bad-{flag[2:]}", phase, *flags, flag, value)
                self.assertEqual(status, 1, receipt)
                self.assertIn(failure, receipt["failure"])

    def test_restore_rejects_malformed_baseline_image_id(self):
        status, before = self.cli("console", "console", "--run-id", RUN)
        self.assertEqual(status, 0, before)
        baseline_path = self.root / "console.json"
        for index, invalid in enumerate((None, "sha256:abc", "f" * 64)):
            before["candidate"]["platform_image_id"] = invalid
            baseline_path.write_text(json.dumps(before))
            with (
                self.subTest(invalid=invalid),
                patch.object(self, "request", side_effect=AssertionError("request unexpectedly made")),
            ):
                status, receipt = self.cli(
                    f"bad-baseline-{index}", "after-restore", "--baseline", str(baseline_path),
                    "--operator-evidence-sha256", "a" * 64, "--platform-image-id", REBUILT_PLATFORM_IMAGE_ID,
                )
                self.assertEqual(status, 1, receipt)
                self.assertIn("Baseline platform image ID must be a sha256 digest", receipt["failure"])

    def test_cross_workspace_leak_blocks_pass(self):
        self.leak = True
        status, receipt = self.cli("leaking", "console", "--run-id", RUN)
        self.assertEqual(status, 1, receipt)
        self.assertIn("expected 404", receipt["failure"])
        self.assertNotIn("second_workspace_denial", receipt["checks"])

    def test_duplicate_run_in_fixture_session_blocks_pass(self):
        self.run_count = 2
        status, receipt = self.cli("duplicate", "api")
        self.assertEqual(status, 1, receipt)
        self.assertIn("Expected exactly one run", receipt["failure"])

    def test_open_bootstrap_permissions_fail_before_requests(self):
        self.owner_file.chmod(0o644)
        with patch.object(self, "request", side_effect=AssertionError("request unexpectedly made")):
            status, receipt = self.cli("unsafe-key", "api")
        self.assertEqual(status, 1, receipt)
        self.assertIn("owner-only regular file", receipt["failure"])

    def test_transport_never_follows_redirect_or_shows_body(self):
        response = Mock(status=307)
        response.getheader.return_value = "application/json"
        response.read.side_effect = BytesIO(json.dumps({"error": {"code": OWNER_TOKEN}}).encode()).read
        connection = Mock()
        connection.getresponse.return_value = nullcontext(response)
        with (
            patch.object(probe.http.client, "HTTPConnection", return_value=connection) as connect,
            self.assertRaisesRegex(probe.ProbeError, r"^GET /v1/runs: HTTP 307, expected 200$"),
        ):
            probe.API(58000, OWNER_TOKEN).json("GET", "/v1/runs")
        connect.assert_called_once_with("127.0.0.1", 58000, timeout=5)
        connection.request.assert_called_once()
        connection.close.assert_called_once()

    def test_transport_request_deadline_includes_response_headers(self):
        original_handler = signal.getsignal(signal.SIGALRM)
        connection = Mock()
        connection.getresponse.side_effect = lambda: time.sleep(2)
        with (
            patch.object(probe.http.client, "HTTPConnection", return_value=connection),
            self.assertRaisesRegex(probe.ProbeError, "exceeded its request deadline"),
        ):
            probe.API(58000).json("GET", "/healthz", timeout=0.02)
        connection.close.assert_called_once()
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0.0, 0.0))
        self.assertIs(signal.getsignal(signal.SIGALRM), original_handler)


if __name__ == "__main__":
    unittest.main()
