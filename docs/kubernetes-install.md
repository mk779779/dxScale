# Install dxScale with Helm

For the CLI path from a local project to a saved run, see [Deploy a local agent to Kubernetes](kubernetes-agent-cli.md).

Use this guide for the self-hosted dxScale engine, dispatcher and
provider-free LangGraph worker. The chart uses operator-managed PostgreSQL,
Temporal and S3-compatible storage. The same engine image can serve the
operator console when built with the `with_console` target, or serve the API
and CLI with the `headless` target.

## Prerequisites

- Kubernetes 1.31 or newer, Helm 3, and a CNI that enforces ingress and
  egress NetworkPolicies. Use a dedicated engine namespace and a dedicated
  sandbox namespace for each installation. Apply the restricted Pod Security
  Standard to the sandbox namespace. Keep unrelated workloads, credentials,
  and reusable service accounts out of the sandbox.
- A persistent volume for the singleton worker's execution journal. Use a
  persistent StorageClass or an existing volume claim. The worker uses this
  journal to reconcile repeated activity delivery.
- A PostgreSQL database dedicated to this installation and a database owner
  for Alembic migrations. Provision role credentials and grants before
  installation. Back up the database before changing engine versions.
- A reachable Temporal endpoint, provisioned namespace and installation-specific
  task queue. Keep the endpoint private. Use a network-restricted Temporal
  endpoint accepted by the engine; authenticated Temporal Cloud and managed
  identity adapters require separate compatibility checks.
- A provisioned S3-compatible bucket with read, write and delete access
  limited to this installation. Enable versioning and select a retention policy
  for managed run artifacts. Use private endpoints and transport security for
  production dependencies where supported by the engine and your network.
- Pull access to the exact reviewed engine and provider-free LangGraph sample
  images. Use immutable OCI references. The chart version and Alembic
  revision are distinct from the OCI manifest digest. Read the release metadata
  to match them before installing an engine build. Configure kubelet pull access
  for the sample separately. The chart image pull Secrets apply to the engine
  Pods, and the sample runs in the sandbox namespace.
- An ingress controller, DNS name and existing TLS Secret if exposing HTTPS.
  Choose the class and controller annotations in values. Keep registry, cloud
  identity and storage settings in deployment-specific values. Make only the
  application endpoint reachable.

The public artifact pipeline and distribution review are tracked in
[#5](https://github.com/mk779779/dxScale/issues/5) and
[#3](https://github.com/mk779779/dxScale/issues/3). For isolated qualification,
build immutable references from reviewed source and push to a disposable local
registry using the tracked build contexts:

```sh
build_dir=$(mktemp -d)
python3 tools/stage_context.py platform "$build_dir/engine"
python3 tools/stage_context.py langgraph "$build_dir/sample"
docker build --target with_console --tag "$ENGINE_TAG" "$build_dir/engine"
docker build --tag "$SAMPLE_TAG" "$build_dir/sample"
docker push "$ENGINE_TAG"
docker push "$SAMPLE_TAG"
```

Use the pushed manifest digests in your values. Record the source commit, target
architecture and build configuration. An operator build does not supply project
release provenance.

## Configure and install

Select a dedicated context for the installation. Create the engine and sandbox
namespaces before installing. If configuring public HTTPS, provision the TLS
Secret in the engine namespace through your certificate controller or Secret
management process. Configure that ingress controller's HTTPS entry point and
HTTP redirect or disable its HTTP listener for this application. Keep the
application Service internal.

Create the existing Secrets referenced in the chart values in the engine
namespace using your Secret management process. Use separate credentials for
migration, API, dispatcher and worker whenever the database roles are managed separately.
Set ingress, worker namespace and storage, Temporal and artifact settings in a
copy of the [portable example values](../platform/deploy/helm/examples/portable.values.yaml).
The launcher receives the Kubernetes API permissions it needs to manage sample
Jobs in the sandbox namespace. Agent Jobs do not receive database, object
store, provider or Kubernetes API credentials. Use synthetic inputs for the reviewed sample. Its
bounded task inputs are visible to principals with access to sandbox Job or Pod
specifications.

```sh
helm upgrade --install "$RELEASE" platform/deploy/helm \
  --kube-context "$CONTEXT" --namespace "$ENGINE_NAMESPACE" \
  --values ./dxscale-install.values.yaml --wait --wait-for-jobs --timeout 10m
kubectl --context "$CONTEXT" -n "$ENGINE_NAMESPACE" get deployments,pods
```

Helm waits for the migration Job before upgrading workloads. Readiness probes
check configured dependencies. Run the sample to prove worker polling, Job
admission and artifact write access. For failures,
inspect the migration Job and serving Pods in the engine namespace and sample
Jobs in the sandbox namespace. Use the
Helm release's events and bounded logs. Keep credentials and user task data out
of shared logs and tickets.

Use an existing operator key or bootstrap a fresh workspace exactly once and
store the resulting key in an owner-only file. Run the bootstrap command as an
authorized operator with access to the engine namespace:

```sh
umask 077
kubectl --context "$CONTEXT" -n "$ENGINE_NAMESPACE" \
  exec "deployment/$RELEASE-api" -- \
  python -m dxscale.services.bootstrap --name "Operator workspace" > operator.json
```

For the console, use the configured HTTPS URL and sign in with the workspace
key. Deploy the approved provider-free LangGraph sample from **Sample agents**,
run its synthetic input, and reopen its saved result, tool event and report.
For headless operation, use the [engine API and CLI](../platform/docs/engine-api-v1.md).

## Upgrade, rollback and recovery

1. Record the chart version, image digest, current migration revision and
   Helm revision. Save database and bucket backups and verify that you can read
   a known run and its artifact.
2. Review migration compatibility for the target and previous images. Upgrade
   with the new immutable values and wait for the migration Job and all
   Deployments. Reopen the same run ID and retrieve the same report.
3. When both chart revisions specify the same Alembic revision, run
   `helm rollback "$RELEASE" "$PREVIOUS_REVISION" --kube-context "$CONTEXT" --namespace "$ENGINE_NAMESPACE" --wait --timeout 10m`.
   Helm restores Kubernetes manifests. For a changed Alembic revision, follow
   the release-specific recovery plan and restore the coordinated
   pre-upgrade data into an isolated environment before switching traffic.
4. For normal restarts, wait for the API, dispatcher and worker rollouts and
   repeat the same readback using the original workspace. Complete active sample
   runs before a planned rollout. A sample interrupted before its result is
   saved can time out or require recovery. Keep the PostgreSQL,
   Temporal, artifact store and worker journal in place.

Uninstall using `helm uninstall` with the explicit context and namespace.
Retain or dispose of backups, persistent storage, credentials and the external
dependencies according to the operator's retention policy. If deleting a
disposable namespace, verify its name and ownership first.

## Qualification

| Environment | Scope |
| --- | --- |
| Docker Compose on Linux arm64 | Provider-free sample, restart and independent restore passed on the Docker installation. See [#8](https://github.com/mk779779/dxScale/issues/8). |
| Disposable local Kubernetes | Track the exact Kubernetes, Helm, engine and sample versions and dated execution evidence in [#14](https://github.com/mk779779/dxScale/issues/14). |
| GKE | Pending separate authorization and qualification. |

For an additional cluster, verify TLS and sign-in, image pulls by digest,
restricted Job admission, default-deny enforcement, launcher's RBAC, workspace
isolation and durable storage. Install, run the sample through the worker,
restart, and reopen the saved run and artifact. Upgrade and roll back with the
same run history. Record versions, migration state, release revisions and
redacted results. For GKE, include the authorized cluster and operator scope,
private dependency access, workload identity and egress policy, registry
admission, and the allowance for incidental costs.
