import hashlib
import json
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent import run

PROJECT = Path(__file__).resolve().parent
SAMPLES = PROJECT / "samples"


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def read_events(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


class ManagedRunContractTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name)
        self.request_data = read_json(SAMPLES / "request.json")
        run_key = hashlib.sha256(self.request_data["run_id"].encode()).hexdigest()
        self.directory = self.workspace / ".dxscale" / "runs" / run_key
        self.directory.mkdir(parents=True)
        self.request = self.workspace / "request.json"
        self.result = self.directory / "result.json"
        self.events = self.directory / "events.jsonl"

    def submit(self, task: str) -> int:
        request = {**self.request_data, "task": task}
        self.request.write_text(json.dumps(request), encoding="utf-8")
        with patch.object(
            socket.socket, "connect", side_effect=AssertionError("unexpected egress")
        ):
            return run(self.request, self.workspace)

    def test_real_tool_matches_saved_result_and_events(self):
        self.assertEqual(json.loads(self.request_data["task"]), read_json(PROJECT / "task.json"))
        self.assertEqual(self.submit(self.request_data["task"]), 0)
        self.assertEqual(read_json(self.result), read_json(SAMPLES / "result.json"))
        self.assertEqual(read_events(self.events), read_events(SAMPLES / "events.jsonl"))

    def test_invalid_task_returns_fixed_error_without_output_or_event(self):
        self.assertEqual(self.submit('{"a":true,"b":1,"private":"never printed"}'), 1)
        self.assertEqual(
            read_json(self.result), {"status": "failed", "error_code": "invalid_task", "cost_usd": 0}
        )
        self.assertFalse(self.events.exists())

    def test_repeat_invocation_preserves_previous_result(self):
        self.assertEqual(self.submit(self.request_data["task"]), 0)
        self.assertEqual(self.submit('{"a":1,"b":0}'), 2)
        self.assertEqual(read_json(self.result), read_json(SAMPLES / "result.json"))
        self.assertEqual(read_events(self.events), read_events(SAMPLES / "events.jsonl"))


if __name__ == "__main__":
    unittest.main()
