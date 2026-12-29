import hashlib
import json
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent import run

from dxscale.contracts.execution import ExecutionEvent, ExecutionResult


class ManagedRunContractTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name)
        self.run_id = "test-run"
        self.directory = (
            self.workspace / ".dxscale" / "runs" / hashlib.sha256(self.run_id.encode()).hexdigest()
        )
        self.directory.mkdir(parents=True)
        self.request = self.workspace / "request.json"

    def submit(self, task: str) -> int:
        self.request.write_text(json.dumps({"run_id": self.run_id, "task": task}))
        with patch.object(
            socket.socket, "connect", side_effect=AssertionError("unexpected egress")
        ):
            return run(self.request, self.workspace)

    def result(self) -> ExecutionResult:
        return ExecutionResult.model_validate_json((self.directory / "result.json").read_bytes())

    def test_real_tool_uses_managed_result_and_event_schema(self):
        self.assertEqual(self.submit('{"a":2,"b":40}'), 0)
        result = self.result()
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.result, {"value": 42, "tool": "add_numbers"})
        self.assertEqual(result.cost_usd, 0)
        events = (self.directory / "events.jsonl").read_text().splitlines()
        self.assertEqual(len(events), 1)
        event = ExecutionEvent.model_validate_json(events[0])
        self.assertEqual(event.type, "tool.completed")
        self.assertEqual(event.payload, {"tool": "add_numbers", "call_id": "add-1"})

    def test_invalid_task_returns_fixed_error_without_output_or_event(self):
        self.assertEqual(self.submit('{"a":true,"b":1,"private":"never printed"}'), 1)
        result = self.result()
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.error_code, "invalid_task")
        self.assertEqual(result.result, {})
        self.assertFalse((self.directory / "events.jsonl").exists())

    def test_repeat_invocation_preserves_previous_result(self):
        self.assertEqual(self.submit('{"a":2,"b":40}'), 0)
        self.assertEqual(self.submit('{"a":1,"b":0}'), 2)
        self.assertEqual(self.result().result["value"], 42)
        self.assertEqual(len((self.directory / "events.jsonl").read_text().splitlines()), 1)


if __name__ == "__main__":
    unittest.main()
