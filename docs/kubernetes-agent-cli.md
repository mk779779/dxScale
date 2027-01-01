# Deploy a local agent to Kubernetes

The dxScale CLI deploys a compatible Python agent from your local Git checkout. The build uses the selected directory at its current commit. An operator approves the resulting image digest on the cluster. The engine registers an immutable version under your workspace and the worker launches a restricted Job for each run. You can inspect the deployed agent, its result, and tool events through the same Engine API and console as the rest of dxScale. [Feature #41](https://github.com/mk779779/dxScale/issues/41)

## Install the CLI

Use Python 3.12–3.14 and [uv](https://docs.astral.sh/uv/). The standalone wheel contains the CLI and its shared API contracts. `uv tool install` keeps it in its own environment. It works with dxScale Engine API v1 on an Engine revision that includes [#41](https://github.com/mk779779/dxScale/issues/41).

Get the exact versioned wheel and `SHA256SUMS` from a successful [CLI candidate run](https://github.com/mk779779/dxScale/actions/workflows/cli-candidate.yml) on the intended `main` commit. [Build and verify a candidate](engine-releases.md#standalone-cli-candidates)

```sh
shasum -a 256 -c SHA256SUMS
uv tool install --python 3.13 "$PWD/dxscale_cli-0.1.0-py3-none-any.whl"
dxscale --help
```

Use the published filename for the version you intend to install. If `dxscale` is missing from your PATH, run `uv tool update-shell` and reopen the terminal. Install Git and Docker with Buildx on the build machine. `kubectl` and Helm 3 are needed only for the cluster operations below.

You can also keep using the CLI from a reviewed dxScale checkout. Run this from that checkout's root:

```sh
dxscale_checkout="$PWD"
dxscale() { uv run --project "$dxscale_checkout/platform" --frozen dxscale "$@"; }
```

## Choose a cluster

If you already have the Engine's HTTPS endpoint and a workspace key, skip to [Build, approve, and deploy](#build-approve-and-deploy). To operate an existing cluster locally, use its kubeconfig and set `context` to the intended context. For a disposable local cluster, install k3d 5.9+ and create a separate kubeconfig. The command leaves your default context in place.

```sh
dxscale cluster create agent-dev --kubeconfig "$PWD/agent-dev.kubeconfig"
export KUBECONFIG="$PWD/agent-dev.kubeconfig"
context=k3d-agent-dev
kubectl --context "$context" get nodes
```

The cluster needs Kubernetes 1.31+ with a CNI that enforces NetworkPolicy. The engine uses PostgreSQL, Temporal, and S3-compatible storage supplied by the operator. A created k3d cluster supplies Kubernetes. Follow the [Helm install guide](kubernetes-install.md) to prepare those services and their Secrets, a dedicated engine and sandbox namespace, and an engine image built with the `with_console` target. The build machine and cluster nodes both need access to the chosen OCI registry. Configure `execution.imagePullSecrets` for agent images from a private registry using pull Secret names in the sandbox namespace.

## Build, approve, and deploy

Start from the [LangGraph example](../platform/examples/langgraph-agent/). Copy the project, rename `dxscale.yaml.example` to `dxscale.yaml`, and commit it with the Dockerfile and agent source. A LangChain project can use the same file protocol. The manifest's entrypoint starts with `python` or `python3`. The agent reads `run_id` and `task` from `/run/dxscale/request.json` and writes the standard result and events under `/workspace`. The bundled example makes a tool call locally and works without a model key. [Runtime contract](../platform/examples/langgraph-agent/README.md#managed-execution-contract-v1)

```sh
project=/absolute/path/to/agent-project
repository=registry.example.com/your-team/my-agent
deployment=$(mktemp)
dxscale build "$project" --repository "$repository" --platform linux/amd64 > "$deployment"
python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["image"])' "$deployment"
```

Use the worker's architecture for `--platform`. The CLI accepts a Git repo or a project within one. Commit the selected project's changes first. The build receives the committed snapshot, so keep secrets outside version control and review your Dockerfile and build inputs. The JSON output is a deployable manifest and includes the registry's immutable digest. The image records the source commit in its OCI revision label. If dependency downloads use a private CA, pass `--build-ca /path/to/ca-bundle.pem`. The starter mounts this bundle only for the dependency-install step.

Add the reviewed reference to `execution.approvedImages` in your Helm values. Keep the approved digests needed for existing versions. Omit `sampleImage` for an installation dedicated to custom agents. The operator can install or update the engine against the explicit context. Point `--chart` at the installed version's local Helm chart or at `platform/deploy/helm` in the matching source checkout:

```sh
dxscale cluster install --context "$context" --namespace dxscale --release dxscale \
  --chart platform/deploy/helm --values ./dxscale-install.values.yaml
```

For a first install, add `--create-sandbox dxscale-sandbox` to create the restricted namespace if it is absent and the values select it. For an existing installation, ask its operator to approve the digest and give you a workspace key with deploy and run access. For a fresh engine, use the [workspace bootstrap command](kubernetes-install.md#configure-and-install) to provision your key.

Open a local port forward in a separate terminal, or use the installation's HTTPS endpoint.

```sh
dxscale cluster forward --context "$context" --namespace dxscale --release dxscale
```

Set `DXSCALE_API_KEY` in your shell using your workspace key. In Bash or Zsh, paste the key at this hidden prompt and press Enter:

```sh
printf 'dxScale workspace key: '
IFS= read -rs DXSCALE_API_KEY
printf '\n'
export DXSCALE_API_KEY
```

The default API endpoint is `http://localhost:58000` through the port forward. For a remote Engine, `export DXSCALE_API_URL=https://your-engine.example.com` using its HTTPS endpoint. Run the starter and inspect its saved output:

```sh
resource_id() { python3 -c 'import json, sys; print(json.load(sys.stdin)["id"])'; }
version_id=$(dxscale deploy "$deployment" | resource_id)
session_id=$(dxscale session | resource_id)
run_id=$(dxscale run "$session_id" "$version_id" --task '{"a":2,"b":40}' \
  --timeout-seconds 120 --memory-mb 512 --max-cost-usd 0.01 \
  | python3 -c 'import json, sys; print(json.load(sys.stdin)["run_id"])')
dxscale events "$run_id"
dxscale status "$run_id"
dxscale agents
```

For new versions of the same agent, use `dxscale deploy --agent-id AGENT_ID` with the new manifest and start a new session. In the console at `/console/`, sign in with the same workspace key and look for the agent under **Agents** and the saved run under **Runs**. The starter returns `42` and `tool.completed` on a successful provider-free run.

## Manage a deployed agent

Get the agent ID from `dxscale agents` or the `agent_id` in the deployment output. Use a deployer or admin workspace key for changes.

```sh
dxscale agent "$agent_id"
dxscale rename-agent "$agent_id" my-agent-v2
dxscale deploy ./updated-agent.json --agent-id "$agent_id"
dxscale delete-agent "$agent_id"
```

The agent details page also offers **Rename agent**, **Deploy version**, and **Delete agent**. Deleting archives the agent, removes it from the agent list, and prevents new runs and versions. Its name stays reserved in the workspace. Previously accepted runs and their reports remain accessible under **Runs**.

This preview runs reviewed, self-contained Python agents. Tasks are capped at 8 KiB, the Kubernetes termination message holds up to 4 KiB of results and events, and each Job gets at most one CPU and 512 MiB. The operator's Helm value `execution.maxTimeoutSeconds` sets the Job ceiling. It defaults to 120 seconds and accepts values from 1 through 3600. For a longer run, publish a version with a sufficient `limits.timeout_seconds`, request that time with `--timeout-seconds`, and set the cluster ceiling accordingly. Queue time still counts against the run deadline. Inputs and the bounded result are visible to principals with sandbox Job and Pod read access. Use synthetic data for qualification. Engine-granted tools, session history, and general provider access require separate execution support.

## Diagnose a deployment or run

Use a workspace key with read access. Start with an Engine-only check, or supply the expected workspace ID from the console to verify the target. If `dxscale deploy` reports an unapproved image, ask the operator to approve the exact digest printed by `dxscale build`.

```sh
dxscale diagnose --expected-workspace "$workspace_id"
dxscale diagnose --expected-workspace "$workspace_id" --run-id "$run_id"
```

An operator can add an explicit Kubernetes context to check the API, dispatcher, and worker deployments. A sandbox namespace adds image-pull diagnostics for the selected run. Confirm the context and workspace are for the same installation. For these checks, the kubeconfig principal needs read access to the named Engine deployments, and `get` on Jobs and `list` on Pods in the sandbox. The command uses no Kubernetes credentials unless you pass `--context`. It never reads Secret objects or container logs.

```sh
dxscale diagnose --expected-workspace "$workspace_id" --run-id "$run_id" \
  --context "$context" --namespace dxscale --release dxscale --sandbox dxscale-sandbox
```

The JSON contains each check's status and suggested action. A detected failure exits with status 1. Queued and running runs can be healthy. `not_observed` means the Job is absent from the selected sandbox and may not have started yet or may have expired. Use `dxscale status` and `dxscale events` for saved run history.

## Test with OpenRouter

Use an OpenRouter key you control and an explicit `vendor/model:free` model available to that key. Create a Secret in the dedicated sandbox after its namespace exists. The command reads `OPENROUTER_API_KEY` if present or prompts without echoing the key.

```sh
dxscale cluster openrouter-secret --context "$context" --sandbox dxscale-sandbox
```

Add the following reference to your values and run `dxscale cluster install` again. Use the `tenant_id` from workspace bootstrap and the exact custom image and entrypoint. The Secret key stays in Kubernetes. The worker binds it to this workspace and workload and gives the Job a Secret reference.

```yaml
execution:
  approvedImages:
    - registry.example.com/your-team/my-agent@sha256:<digest>
  openRouter:
    image: registry.example.com/your-team/my-agent@sha256:<digest>
    tenant_id: <workspace-id>
    entrypoint: [python, /opt/agent/agent.py]
    secret_name: dxscale-openrouter
    model: vendor/model:free
```

The chart denies sandbox egress by default. Use the cluster's DNS and FQDN-aware network policy to allow DNS and HTTPS to `openrouter.ai` only for Pods with `dxscale.io/openrouter: enabled`. Keep the general sandbox deny policy active. For example, with Cilium and CoreDNS using the `k8s-app: kube-dns` label, apply a namespaced `CiliumNetworkPolicy` in the sandbox:

```yaml
apiVersion: cilium.io/v2
kind: CiliumNetworkPolicy
metadata:
  name: dxscale-openrouter-egress
  namespace: dxscale-sandbox
spec:
  endpointSelector:
    matchLabels:
      dxscale.io/openrouter: enabled
  egress:
    - toEndpoints:
        - matchLabels:
            k8s:io.kubernetes.pod.namespace: kube-system
            k8s:k8s-app: kube-dns
      toPorts:
        - ports: [{port: "53", protocol: ANY}]
          rules:
            dns: [{matchName: openrouter.ai}]
    - toFQDNs: [{matchName: openrouter.ai}]
      toPorts:
        - ports: [{port: "443", protocol: TCP}]
```

Verify the cluster's actual DNS labels and enforcement before using a live key. Run the same starter task again. For this configuration, the starter sends a fixed synthetic prompt, requires a reply and verified zero model cost, and includes the model and response in the saved result. The provider-free path remains available with an approved image outside the OpenRouter binding. Use reviewed code for all credentialed Jobs.
