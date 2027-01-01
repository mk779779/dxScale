"""Exercise the installed CLI executable outside the source tree and Engine environment."""

import json
import os
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread


WORKSPACE_KEY = "synthetic-cli-wheel-smoke-key"
IMAGE = "registry.example.invalid/dxscale/starter@sha256:" + "1" * 64
REQUESTS = {
    ("GET", "/v1/console/overview"): {"tenant": {"id": "wheel-smoke-workspace"}},
    ("POST", "/v1/agents"): {"id": "agent-1"},
    ("POST", "/v1/agents/agent-1/versions"): {"id": "version-1", "agent_id": "agent-1"},
    ("POST", "/v1/sessions"): {"id": "session-1"},
    ("POST", "/v1/sessions/session-1/runs"): {"run_id": "run-1"},
    ("GET", "/v1/runs/run-1"): {"run_id": "run-1", "status": "completed", "result": {"value": 42}},
}


class EngineFixture(BaseHTTPRequestHandler):
    def respond(self) -> None:
        if self.headers.get("Authorization") != f"Bearer {WORKSPACE_KEY}":
            self.send_error(401)
            return
        response = REQUESTS.get((self.command, self.path))
        if response is None:
            self.send_error(404)
            return
        request = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if self.path.endswith("/versions") and json.loads(request).get("image") != IMAGE:
            self.send_error(422)
            return
        if self.path.endswith("/runs") and json.loads(request).get("agent_version_id") != "version-1":
            self.send_error(422)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(response).encode())

    do_GET = respond
    do_POST = respond


def smoke(executable: Path) -> None:
    with TemporaryDirectory(prefix="dxscale-cli-smoke-") as directory, \
            HTTPServer(("127.0.0.1", 0), EngineFixture) as server:
        runner = Thread(target=server.serve_forever, daemon=True)
        runner.start()
        try:
            env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
            env.update(
                DXSCALE_API_URL=f"http://127.0.0.1:{server.server_port}",
                DXSCALE_API_KEY=WORKSPACE_KEY, NO_PROXY="127.0.0.1",
            )
            manifest = Path(directory) / "dxscale.yaml"
            manifest.write_text(
                f"schema_version: 1\nname: starter\nimage: {IMAGE}\nentrypoint: [python, agent.py]\n",
                encoding="utf-8",
            )

            def cli(*args: str) -> str:
                return subprocess.check_output(
                    [executable, *args], cwd=directory, env=env, timeout=15, text=True,
                )

            for command in ("build", "check-agent", "cluster"):
                cli(command, "--help")
            version = json.loads(cli("deploy", str(manifest)))
            session = json.loads(cli("session"))
            run = json.loads(cli("run", session["id"], version["id"], "--task", '{"a":2,"b":40}'))
            result = json.loads(cli("status", run["run_id"]))
            assert result == {"run_id": "run-1", "status": "completed", "result": {"value": 42}}, result
            diagnostic = json.loads(cli(
                "diagnose", "--run-id", run["run_id"], "--expected-workspace", "wheel-smoke-workspace",
            ))
            assert [(check["check"], check["status"]) for check in diagnostic["checks"]] == [
                ("engine", "ok"), ("run", "ok"),
            ], diagnostic
        finally:
            server.shutdown()
            runner.join()


if __name__ == "__main__":
    smoke(Path(sys.argv[1]).resolve())
