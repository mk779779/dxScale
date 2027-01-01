# Offline Mastra agent

Run a Mastra agent with a deterministic in-process AI SDK model. The model
asks Mastra to execute the local `reverse_text` tool once. The sample sends
`violet` and produces `teloiv`, one `tool.completed` event and zero model cost.
The model uses no provider account or credentials.

## Validate the example

From the dxScale checkout root, check the source entrypoint, Node pin, lock and
saved execution samples. The checker reads those files without running the
agent. Expect `status: passed`, `framework: mastra` and `events_checked: 1`.

```sh
project=platform/examples/mastra-agent
uv run --project platform --locked dxscale check-agent "$project" --samples "$project/samples"
```

Use Node 24.24.0 as pinned in [`.node-version`](.node-version). Seed a dedicated
npm cache from the public registry once. The lock records exact versions,
registry tarball URLs and integrity hashes.

```sh
cd "$project"
test "$(node --version)" = "v$(cat .node-version)"
npm_cache=$(mktemp -d)
npm ci --cache "$npm_cache" --registry https://registry.npmjs.org/ \
  --engine-strict --ignore-scripts --no-audit --no-fund
```

With the cache populated, install, compile and test using the locked packages
offline. The tests start the actual compiled entrypoint in temporary
workspaces with a clean environment. They block TCP connections and fetch
calls in the child process and compare its saved output with the samples.

```sh
npm ci --offline --cache "$npm_cache" --registry https://registry.npmjs.org/ \
  --engine-strict --ignore-scripts --no-audit --no-fund
npm run build
npm test
```

## Run contract

The container entrypoint in [the manifest example](dxscale.yaml.example) and
[sample request](samples/request.json) is
`["node", "/opt/agent/dist/main.js"]`. A packaged image would build
[`src/main.ts`](src/main.ts) with the pinned Node version and place the compiled
`dist/`, `package.json` and production npm dependencies under `/opt/agent`.
The `type: module` setting in `package.json` enables Node's ESM mode. Replace
the synthetic image digest with an operator-approved immutable image
reference when packaging the example for deployment.

dxScale mounts the request at `/run/dxscale/request.json` and creates
`/workspace/.dxscale/runs/<SHA-256 of the UTF-8 run ID>/`. For a direct local
invocation, set `DXSCALE_EXAMPLE_REQUEST` and `DXSCALE_EXAMPLE_WORKSPACE` to
override the two paths and create the run directory first.

The request's `task` string holds the [task JSON](task.json). The task accepts
one `text` field of 1–256 UTF-16 code units. The tool reverses the string's
Unicode code points. A valid run writes a newline-terminated
[tool event](samples/events.jsonl) and atomically publishes a terminal
[result](samples/result.json). Invalid tasks produce `failed` with
`error_code: invalid_task` and omit the event. A repeated invocation of the
same run leaves the published files intact.

The example uses the public Mastra Agent and tool APIs and the AI SDK language
model interface. [Mastra Agent](https://mastra.ai/reference/agents/agent) ·
[Mastra createTool](https://mastra.ai/reference/tools/create-tool) ·
[AI SDK testing guide](https://ai-sdk.dev/docs/ai-sdk-core/testing)
