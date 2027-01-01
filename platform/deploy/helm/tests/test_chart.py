"""Static chart checks for the operator contract and sandbox boundary."""

import json
import os
import subprocess
import unittest
from pathlib import Path

import yaml

CHART = Path(__file__).resolve().parents[1]
EXAMPLE = CHART / "examples" / "portable.values.yaml"
HELM = os.environ.get("HELM", "helm")
ENGINE_DIGEST = f"sha256:{'1' * 64}"
SAMPLE_IMAGE = f"registry.example.com/dxscale/sample@sha256:{'2' * 64}"
ENGINE_NAMESPACE = "engine"
SANDBOX_NAMESPACE = "dxscale-sandbox"
REVISION = "b147d451a524"


def helm(subcommand, *overrides, kube_version="1.31.0", namespace=ENGINE_NAMESPACE):
    args = [HELM, subcommand]
    args += ["test-release"] if subcommand == "template" else ["--strict"]
    args += [
        str(CHART), "--kube-version", kube_version, "--namespace", namespace, "-f", str(EXAMPLE),
        "--set-string", f"image.digest={ENGINE_DIGEST}",
        "--set-string", f"execution.sampleImage={SAMPLE_IMAGE}",
    ]
    return subprocess.run([*args, *overrides], text=True, capture_output=True, check=False)


def env_by_name(container):
    return {item["name"]: item for item in container["env"]}


class ChartTest(unittest.TestCase):
    def render(self, *args):
        rendered = helm("template", *args)
        self.assertEqual(rendered.returncode, 0, rendered.stderr)
        docs = (doc for doc in yaml.safe_load_all(rendered.stdout) if doc)
        return {(doc["kind"], doc["metadata"]["name"]): doc for doc in docs}

    def test_lint(self):
        linted = helm("lint")
        self.assertEqual(linted.returncode, 0, linted.stdout + linted.stderr)

    def test_validation_rejects_bad_releases(self):
        for field, value in (
            ("image.digest", "latest"),
            ("image.repository", "registry.example.com/engine:latest"),
            ("execution.sampleImage", "registry.example.com/sample:latest"),
            ("migration.revision", "another-revision"),
            ("database.worker.secretRef.name", ""),
            ("artifactStore.endpointUrl", "http://access:secret@store"),
            ("ingress.tlsSecretName", ""),
            ("ingress.host", ""),
            ("worker.namespace", ENGINE_NAMESPACE),
            ("worker.namespace", "default"),
            ("worker.namespace", "kube-system"),
        ):
            with self.subTest(field=field, value=value):
                rendered = helm("template", "--set-string", f"{field}={value}")
                self.assertNotEqual(rendered.returncode, 0)
                self.assertIn(field.rsplit(".", 1)[-1], rendered.stderr)
        unsupported = helm("template", kube_version="1.30.0")
        self.assertNotEqual(unsupported.returncode, 0)
        self.assertIn("kubeVersion", unsupported.stderr)

    def test_image_pin_migration_and_runtime_dependencies(self):
        manifest = self.render()
        self.assertFalse(any(kind == "Secret" for kind, _ in manifest))
        migration = manifest["Job", "test-release-migration"]
        self.assertEqual(
            migration["metadata"]["annotations"]["helm.sh/hook"], "pre-install,pre-upgrade"
        )
        self.assertEqual(migration["spec"]["activeDeadlineSeconds"], 180)
        self.assertEqual(migration["spec"]["backoffLimit"], 0)

        workloads = {"migration": migration}
        workloads.update({
            role: manifest["Deployment", f"test-release-{role}"]
            for role in ("api", "dispatcher", "worker")
        })
        for role, workload in workloads.items():
            with self.subTest(role=role):
                pod = workload["spec"]["template"]["spec"]
                container, = pod["containers"]
                self.assertEqual(pod["automountServiceAccountToken"], role == "worker")
                self.assertTrue(pod["securityContext"]["runAsNonRoot"])
                self.assertFalse(container["securityContext"]["allowPrivilegeEscalation"])
                self.assertEqual(
                    container["image"], f"registry.example.com/dxscale/engine@{ENGINE_DIGEST}"
                )
                self.assertEqual(set(container["resources"]), {"requests", "limits"})
                env = env_by_name(container)
                self.assertEqual(env["DXSCALE_CHART_SCHEMA_REVISION"]["value"], REVISION)
                database_secret = env["DXSCALE_DATABASE_URL"]["valueFrom"]["secretKeyRef"]
                secret_role = "migration" if role == "migration" else "runtime"
                self.assertEqual(
                    database_secret, {"name": f"dxscale-database-{secret_role}", "key": "url"}
                )
                self.assertEqual("DXSCALE_TEMPORAL_ADDRESS" in env, role != "migration")
                self.assertEqual("DXSCALE_S3_ACCESS_KEY_ID" in env, role in {"api", "worker"})
                if role != "migration":
                    self.assertIn("exec", container["readinessProbe"])
                if role in {"api", "worker"}:
                    self.assertEqual(
                        json.loads(env["DXSCALE_APPROVED_AGENT_IMAGES"]["value"]), [SAMPLE_IMAGE]
                    )
                    self.assertEqual(env["DXSCALE_CONSOLE_SAMPLE_IMAGE"]["value"], SAMPLE_IMAGE)

    def test_worker_authority_and_persistent_state(self):
        manifest = self.render()
        role = manifest["Role", "test-release-worker"]
        binding = manifest["RoleBinding", "test-release-worker"]
        policy = manifest["NetworkPolicy", "test-release-sandbox"]
        self.assertFalse(any(kind.startswith("ClusterRole") for kind, _ in manifest))
        for resource in [role, binding, policy]:
            self.assertEqual(resource["metadata"]["namespace"], SANDBOX_NAMESPACE)
        self.assertEqual(role["rules"], [
            {"apiGroups": ["batch"], "resources": ["jobs"], "verbs": ["create", "get", "delete"]},
            {"apiGroups": [""], "resources": ["pods"], "verbs": ["list"]},
        ])
        self.assertEqual(binding["subjects"], [
            {"kind": "ServiceAccount", "namespace": ENGINE_NAMESPACE, "name": "test-release-worker"}
        ])
        self.assertEqual(policy["spec"], {
            "podSelector": {}, "policyTypes": ["Ingress", "Egress"], "ingress": [], "egress": [],
        })
        claim = manifest["PersistentVolumeClaim", "test-release-worker-state"]
        self.assertEqual(claim["metadata"]["annotations"]["helm.sh/resource-policy"], "keep")
        self.assertEqual(claim["spec"]["accessModes"], ["ReadWriteOnce"])
        self.assertNotIn("storageClassName", claim["spec"])

        manifest = self.render("--set-string", "worker.state.existingClaim=operator-claim")
        self.assertFalse(any(kind == "PersistentVolumeClaim" for kind, _ in manifest))
        worker = manifest["Deployment", "test-release-worker"]["spec"]
        self.assertEqual(worker["replicas"], 1)
        self.assertEqual(worker["strategy"]["type"], "Recreate")
        pod = worker["template"]["spec"]
        self.assertEqual(pod["serviceAccountName"], "test-release-worker")
        self.assertTrue(pod["automountServiceAccountToken"])
        self.assertFalse(any("hostPath" in volume for volume in pod["volumes"]))
        claim_mount = next(
            volume for volume in pod["volumes"] if volume["name"] == "execution-state"
        )
        self.assertEqual(claim_mount["persistentVolumeClaim"]["claimName"], "operator-claim")
        env = env_by_name(pod["containers"][0])
        self.assertEqual(env["DXSCALE_EXECUTION_BACKEND"]["value"], "kubernetes")
        self.assertEqual(env["DXSCALE_KUBERNETES_NAMESPACE"]["value"], SANDBOX_NAMESPACE)
        self.assertEqual(env["DXSCALE_KUBERNETES_MAX_TIMEOUT_SECONDS"]["value"], "120")
        self.assertEqual(env["DXSCALE_EXECUTION_STATE_ROOT"]["value"], "/var/lib/dxscale/execution")

    def test_worker_timeout_is_bounded_and_configurable(self):
        for value, expected in (("600", "600"), ("null", "120")):
            docs = self.render("--set-json", f"execution.maxTimeoutSeconds={value}")
            worker = docs["Deployment", "test-release-worker"]
            env = env_by_name(worker["spec"]["template"]["spec"]["containers"][0])
            self.assertEqual(env["DXSCALE_KUBERNETES_MAX_TIMEOUT_SECONDS"]["value"], expected)
        for value in (0, 3601):
            self.assertNotEqual(helm("template", "--set", f"execution.maxTimeoutSeconds={value}").returncode, 0)

    def test_custom_images_and_openrouter_reference(self):
        image = "registry.example.com/agent@sha256:" + "3" * 64
        grant = {
            "image": image, "tenant_id": "workspace", "entrypoint": ["python", "/app/agent.py"],
            "secret_name": "openrouter", "model": "vendor/model:free",
        }
        docs = self.render(
            "--set-string", "execution.sampleImage=", "--set-json", f"execution.approvedImages={json.dumps([image])}",
            "--set-json", f"execution.openRouter={json.dumps(grant)}",
        )
        for role in ("api", "worker"):
            container, = docs["Deployment", f"test-release-{role}"]["spec"]["template"]["spec"]["containers"]
            env = env_by_name(container)
            self.assertEqual(json.loads(env["DXSCALE_APPROVED_AGENT_IMAGES"]["value"]), [image])
            self.assertEqual(env["DXSCALE_CONSOLE_SAMPLE_IMAGE"]["value"], "")
            if role == "worker":
                self.assertEqual(json.loads(env["DXSCALE_KUBERNETES_OPENROUTER"]["value"]), grant)
            else:
                self.assertNotIn("DXSCALE_KUBERNETES_OPENROUTER", env)
        self.assertNotEqual(helm("template", "--set-json", f"execution.openRouter={json.dumps(grant)}").returncode, 0)

    def test_ingress_targets_service_with_tls(self):
        manifest = self.render()
        ingress = manifest["Ingress", "test-release-api"]["spec"]
        self.assertEqual(ingress["ingressClassName"], "ingress-controller")
        self.assertEqual(ingress["tls"], [
            {"hosts": ["dxscale.example.com"], "secretName": "dxscale-ingress-tls"},
        ])
        path, = ingress["rules"][0]["http"]["paths"]
        self.assertEqual(
            path["backend"]["service"], {"name": "test-release-api", "port": {"name": "http"}}
        )
        service = manifest["Service", "test-release-api"]["spec"]
        self.assertEqual(service["type"], "ClusterIP")
        self.assertEqual(service["ports"], [{"name": "http", "port": 80, "targetPort": "http"}])
        self.assertFalse(
            any(kind == "Ingress" for kind, _ in self.render("--set", "ingress.enabled=false"))
        )
