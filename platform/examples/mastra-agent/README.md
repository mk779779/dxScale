# Offline Mastra agent

Run a Mastra agent with a deterministic in-process AI SDK model. In the default
tool mode, the sample sends `violet` and produces `teloiv` and one
`tool.completed` event. In prompt mode, the agent returns a deterministic reply
to plain text through a fake model broker. Both use the same managed entrypoint
and record zero model cost.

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

## Try a plain-text prompt

After building, run the compiled entrypoint directly from this example
directory. The sample submits `Name a color.` and returns
`Offline reply: Name a color.`, synthetic usage, and run, revision and image
provenance. The `model.completed` event carries only the call ID and usage.

```sh
export DXSCALE_EXAMPLE_REQUEST="$PWD/samples/prompt/request.json"
export DXSCALE_EXAMPLE_WORKSPACE="$(mktemp -d)"
run_dir=$(node --input-type=module <<'JS'
import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';

const request = JSON.parse(readFileSync(process.env.DXSCALE_EXAMPLE_REQUEST, 'utf8'));
const runHash = createHash('sha256').update(request.run_id).digest('hex');
console.log(join(process.env.DXSCALE_EXAMPLE_WORKSPACE, '.dxscale', 'runs', runHash));
JS
)
mkdir -p "$run_dir"
DXSCALE_EXAMPLE_TASK_MODE=prompt node dist/main.js
cat "$run_dir/result.json" "$run_dir/events.jsonl"
```

For a prompt deployment, set `DXSCALE_EXAMPLE_TASK_MODE=prompt` in the image
environment before publishing its immutable revision. Send plain text in the
usual run `task` string, including text that starts with a brace. Choose a new
run ID when simulating a second submission locally. The default `tool` mode
accepts the [original tool task](task.json).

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

In tool mode, the request's `task` string holds a JSON object with one `text`
field of 1–256 UTF-16 code units. The tool reverses the string's Unicode code
points. Prompt mode accepts a nonblank task of at most 4,096 UTF-16 code units.
It requires the mounted tenant, run and agent version IDs and a digest-pinned
image. The local fixture counts one synthetic token per Unicode code point.

A valid run writes one newline-terminated event and atomically publishes a
terminal result. See the [tool event](samples/events.jsonl),
[tool result](samples/result.json), [prompt event](samples/prompt/events.jsonl)
and [prompt result](samples/prompt/result.json). Invalid tasks produce
`invalid_task`. An invalid model reply produces `model_execution_failed`.
A failed task produces no event. A repeated invocation leaves any published
run files intact.

## Broker scope

The in-process broker binds its reply to the tenant, run, revision and call
ID. The adapter permits one retry after an explicit pre-dispatch failure,
using the same request and call ID. An identical duplicate delivery yields one
reply and one usage record. Mismatched bindings and conflicting deliveries
produce a failed result. The example uses zero credentials and requires no
provider network or route selection.

This fixture exercises a local broker interface and the managed result and
event files. Provider dispatch, trusted billing, durable broker settlement,
API submission idempotency and restart recovery belong to the engine.
[Model broker scope](https://github.com/mk779779/dxScale/issues/27) ·
[Stable invocation scope](https://github.com/mk779779/dxScale/issues/28)

The example uses the public Mastra Agent and tool APIs and the AI SDK language
model interface. [Mastra Agent](https://mastra.ai/reference/agents/agent) ·
[Mastra createTool](https://mastra.ai/reference/tools/create-tool) ·
[AI SDK testing guide](https://ai-sdk.dev/docs/ai-sdk-core/testing)
