"""Read scoped diagnostics without printing upstream responses or credentials."""

import json
import os
import re
import subprocess

import httpx

from dxscale.contracts.execution import execution_identity

from .client import APIError, Client

RUN_STATES = {"queued", "running", "completed", "failed", "cancelled"}
ROLES = ("api", "dispatcher", "worker")
PULL_FAILURES = {"ErrImagePull", "ImagePullBackOff", "ErrImageNeverPull", "InvalidImageName"}


def finding(check: str, status: str, action: str) -> dict[str, str]:
    return {"check": check, "status": status, "action": action}


def inspect_engine(
    client: Client, expected_workspace: str | None, run_id: str | None,
) -> tuple[list[dict[str, str]], str | None]:
    """Return settings and run findings, plus the verified workspace for Job lookup."""
    check = "engine"
    findings = []
    try:
        overview = client.request("GET", "v1/console/overview")
        tenant_id = overview["tenant"]["id"]
        if not isinstance(tenant_id, str) or not tenant_id:
            raise ValueError("invalid workspace")
        if expected_workspace is not None and tenant_id != expected_workspace:
            return [finding(
                check, "workspace_mismatch", "Select the Engine URL and key for the expected workspace.",
            )], None
        findings.append(finding(check, "ok", "The workspace accepted this key for scoped reads."))
        if not run_id:
            return findings, None
        check = "run"
        run_view = client.request("GET", f"v1/runs/{run_id}")
        status = run_view["status"]
        if run_view["run_id"] != run_id or status not in RUN_STATES:
            raise ValueError("invalid run")
    except APIError as exc:
        if exc.status_code == 401:
            status, action = "unauthenticated", "Check the Engine URL and workspace API key."
        elif exc.status_code == 403:
            status, action = "forbidden", "Use a key with read access to this workspace."
        elif exc.status_code == 404 and check == "run":
            status, action = "not_found", "Verify the run ID and that the key belongs to its workspace."
        elif exc.status_code == 404:
            status, action = "wrong_endpoint", "Set DXSCALE_API_URL to the base URL of the dxScale Engine."
        else:
            status, action = "unavailable", "Check the Engine URL, service health, and ingress."
        return [*findings, finding(check, status, action)], None
    except httpx.HTTPError:
        return [*findings, finding(
            check, "unreachable", "Check the Engine URL, port forward, network, and TLS.",
        )], None
    except (KeyError, ValueError, TypeError):
        return [*findings, finding(
            check, "unexpected_response", "Verify DXSCALE_API_URL points to a compatible dxScale Engine.",
        )], None

    if status == "completed":
        return [*findings, finding(check, "ok", "The run completed. Use dxscale status to see its result.")], None
    if status in {"queued", "running"}:
        findings.append(finding(check, status, "Check Engine workload readiness and the run's sandbox Pod."))
    else:
        findings.append(finding(check, status, "Inspect the saved run with dxscale status or dxscale events."))
    return findings, tenant_id


def kubectl_read(context: str, namespace: str, *resources: str) -> dict | None:
    # Capture output before interpreting it. Object descriptions, kubectl errors
    # and exec credential plugin errors can include credentials or workload data.
    try:
        response = subprocess.run(
            [
                "kubectl", f"--context={context}", f"--namespace={namespace}",
                "--request-timeout=8s", "get", *resources, "--ignore-not-found", "-o", "json",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=12,
            check=True,
            env={k: v for k, v in os.environ.items() if k not in {"DXSCALE_API_KEY", "OPENROUTER_API_KEY"}},
        )
        payload = json.loads(response.stdout) if response.stdout.strip() else {}
    except FileNotFoundError:
        raise  # Report a missing executable once, not for each workload.
    except (subprocess.SubprocessError, OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def inspect_deployments(context: str, namespace: str, release: str) -> list[dict[str, str]]:
    findings = []
    for role in ROLES:
        deployment = kubectl_read(context, namespace, "deployment", f"{release}-{role}")
        check = f"kubernetes_{role}"
        if deployment is None:
            findings.append(finding(
                check, "unavailable", "Verify the context, Engine namespace, and permission to read this deployment.",
            ))
            continue
        if not deployment:
            findings.append(finding(
                check, "not_found", "Confirm the kubeconfig context, Helm release, and engine namespace.",
            ))
            continue
        desired = deployment["spec"].get("replicas", 1)
        status = deployment.get("status", {})
        ready = (
            desired > 0
            and status.get("observedGeneration", 0) >= deployment["metadata"]["generation"]
            and status.get("availableReplicas", 0) >= desired
            and status.get("updatedReplicas", 0) >= desired
            and status.get("replicas", 0) == desired
        )
        findings.append(finding(
            check, "ok" if ready else "not_ready",
            "The Helm workload is available." if ready else
            "Check the deployment rollout and dependency readiness with the cluster operator.",
        ))
    return findings


def inspect_job(context: str, sandbox: str, tenant_id: str, run_id: str) -> dict[str, str]:
    check = "kubernetes_run"
    job_name = execution_identity(tenant_id, run_id)
    job = kubectl_read(context, sandbox, "job", job_name)
    if job is None:
        return finding(check, "unavailable", "Verify permission to read the Job in the selected sandbox namespace.")
    if not job:
        return finding(
            check, "not_observed", "Confirm the sandbox namespace. The Job may not exist yet or may have expired.",
        )

    uid = job["metadata"]["uid"]
    if not isinstance(uid, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,128}", uid):
        raise ValueError("invalid Job identity")
    pods = kubectl_read(context, sandbox, "pods", f"--selector=batch.kubernetes.io/controller-uid={uid}")
    if pods is None:
        return finding(check, "unavailable", "Verify permission to list Pods in the selected sandbox namespace.")
    for pod in pods["items"]:
        if not any(
            ref.get("uid") == uid and ref.get("kind") == "Job" and ref.get("controller") is True
            for ref in pod["metadata"].get("ownerReferences", [])
        ):
            continue
        for container in pod.get("status", {}).get("containerStatuses", []):
            reason = container.get("state", {}).get("waiting", {}).get("reason")
            if reason in PULL_FAILURES:
                return finding(
                    check, "image_pull_failed",
                    "Verify the approved digest exists, the worker architecture matches, and the sandbox has registry access.",
                )
    return finding(check, "no_pull_failure_observed", "No image-pull failure was visible for the current Job.")
