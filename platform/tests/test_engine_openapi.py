"""Compatibility checks for the public v1 lifecycle consumed by CLI and console."""

import pytest
from httpx import ASGITransport, AsyncClient

from dxscale.api.main import app


@pytest.fixture
async def spec():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://engine.test") as client:
        response = await client.get("/openapi.json")
        assert response.status_code == 200
        return response.json()


# Wire operations on public main 8c95956, including the existing 307 redirect.
@pytest.mark.parametrize(("method", "path", "status", "media_type"), [
    ("post", "/v1/agents", 201, "application/json"),
    ("get", "/v1/agents", 200, "application/json"),
    ("get", "/v1/agents/{agent_id}", 200, "application/json"),
    ("post", "/v1/agents/{agent_id}/versions", 201, "application/json"),
    ("get", "/v1/agents/{agent_id}/versions", 200, "application/json"),
    ("post", "/v1/sessions", 201, "application/json"),
    ("get", "/v1/sessions", 200, "application/json"),
    ("get", "/v1/sessions/{session_id}", 200, "application/json"),
    ("post", "/v1/sessions/{session_id}/runs", 202, "application/json"),
    ("get", "/v1/runs", 200, "application/json"),
    ("get", "/v1/runs/{run_id}", 200, "application/json"),
    ("post", "/v1/runs/{run_id}/cancel", 202, "application/json"),
    ("get", "/v1/runs/{run_id}/events", 200, "text/event-stream"),
    ("get", "/v1/runs/{run_id}/artifacts", 200, "application/json"),
    ("get", "/v1/runs/{run_id}/artifacts/{artifact_id}", 307, None),
    ("get", "/v1/console/overview", 200, "application/json"),
    ("get", "/v1/console/samples", 200, "application/json"),
    ("post", "/v1/console/samples/{sample_id}/deploy", 200, "application/json"),
    ("get", "/v1/console/runs/{run_id}", 200, "application/json"),
    ("get", "/v1/console/runs/{run_id}/artifacts/{artifact_id}/download", 200,
     "application/octet-stream"),
])
def test_v1_operations_keep_bearer_and_typed_responses(spec, method, path, status, media_type):
    operation = spec["paths"][path][method]
    assert {"HTTPBearer": []} in operation["security"]
    assert {"type": "http", "scheme": "bearer"}.items() <= (
        spec["components"]["securitySchemes"]["HTTPBearer"].items()
    )
    response = operation["responses"][str(status)]
    if media_type:
        assert response["content"][media_type]["schema"]
    else:
        assert "Location" in response["headers"]
        assert not response.get("content")
    assert "WWW-Authenticate" in operation["responses"]["401"]["headers"]


def component(spec, schema):
    return spec["components"]["schemas"][schema["$ref"].rsplit("/", 1)[-1]]


@pytest.mark.parametrize(("path", "required", "optional"), [
    ("/v1/agents", {"name"}, set()),
    ("/v1/agents/{agent_id}/versions", {"image", "entrypoint"}, {
        "allowed_tools", "manifest", "limits", "source_build",
    }),
    ("/v1/sessions", set(), set()),
    ("/v1/sessions/{session_id}/runs", {"agent_version_id", "task"}, {"limits"}),
])
def test_existing_create_requests_need_no_new_input(spec, path, required, optional):
    body = spec["paths"][path]["post"]["requestBody"]
    assert body["required"]
    schema = component(spec, body["content"]["application/json"]["schema"])
    assert set(schema.get("required", [])) == required
    assert required | optional <= schema["properties"].keys()


def test_source_publication_documents_typed_identity_and_retry_conflict(spec):
    path = spec["paths"]["/v1/agents/{agent_id}/versions"]
    assert "409" in path["post"]["responses"]
    source_build = spec["components"]["schemas"]["SourceBuildIdentity"]
    assert set(source_build["required"]) == {"repository_id", "commit_sha", "build_id", "image_digest"}
    assert source_build["additionalProperties"] is False


def test_run_admission_documents_retry_and_workspace_errors(spec):
    operation = spec["paths"]["/v1/sessions/{session_id}/runs"]["post"]
    header = next(
        p for p in operation["parameters"]
        if p["in"] == "header" and p["name"].lower() == "idempotency-key"
    )
    assert header["required"]
    assert header["schema"]["minLength"] == 1
    assert header["schema"]["maxLength"] == 200
    assert {"401", "403", "404", "409", "422", "429"} <= operation["responses"].keys()
    errors = operation["responses"]["422"]["content"]["application/json"]["schema"]["anyOf"]
    assert {"error", "detail"} == {
        field for schema in errors for field in component(spec, schema)["required"]
    }


@pytest.mark.parametrize(("method", "path", "required"), [
    ("get", "/v1/console/samples", True),
    ("post", "/v1/console/samples/{sample_id}/deploy", True),
    ("post", "/v1/sessions", False),
    ("post", "/v1/sessions/{session_id}/runs", False),
])
def test_expected_workspace_header_is_required_only_for_sample_routes(spec, method, path, required):
    operation = spec["paths"][path][method]
    header = next(
        parameter for parameter in operation["parameters"]
        if parameter["in"] == "header" and parameter["name"] == "X-DxScale-Expected-Workspace"
    )
    assert header["required"] is required
    assert "409" in operation["responses"]


def test_saved_run_keeps_core_fields_and_console_extension(spec):
    core = spec["paths"]["/v1/runs/{run_id}"]["get"]["responses"]["200"]
    detail = spec["paths"]["/v1/console/runs/{run_id}"]["get"]["responses"]["200"]
    core_schema = component(spec, core["content"]["application/json"]["schema"])
    detail_schema = component(spec, detail["content"]["application/json"]["schema"])
    fields = core_schema["properties"]
    assert {
        "id", "run_id", "session_id", "agent_version_id", "status",
        "cancel_requested", "result", "created_at", "events_url",
    } <= fields.keys()
    assert {"type": "null"} in fields["result"]["anyOf"]
    assert {"queued", "running", "completed", "failed", "cancelled"} <= set(fields["status"]["enum"])
    assert fields.keys() | {
        "task", "limits", "finished_at", "agent_id", "agent_name",
    } <= detail_schema["properties"].keys()


def test_loopback_session_documents_cookie_bootstrap(spec):
    operation = spec["paths"]["/v1/console/session"]["post"]
    response = operation["responses"]["200"]
    assert "Set-Cookie" in response["headers"]
    assert response["content"]["application/json"]["schema"]["properties"]["mode"]["const"] == (
        "local_admin"
    )
