import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';
import { runManaged } from '../dist/main.js';

const sample = (file) => readFileSync(new URL(`../samples/${file}`, import.meta.url), 'utf8');
const sampleRequest = JSON.parse(sample('request.json'));
const promptRequest = JSON.parse(sample('prompt/request.json'));
const entrypoint = fileURLToPath(new URL('../dist/main.js', import.meta.url));
const networkGuard = fileURLToPath(new URL('./deny-network.mjs', import.meta.url));
const suiteGate = fileURLToPath(new URL('./run-suite.mjs', import.meta.url));

function temporaryDirectory(t) {
  const directory = mkdtempSync(join(tmpdir(), 'dxscale-mastra-'));
  t.after(() => rmSync(directory, { recursive: true, force: true }));
  return directory;
}

function isolateRun(t, request, taskMode) {
  const cwd = temporaryDirectory(t);
  const requestPath = join(cwd, 'request.json');
  const workspacePath = join(cwd, 'workspace');
  const runHash = createHash('sha256').update(request.run_id).digest('hex');
  const runDirectory = join(workspacePath, '.dxscale', 'runs', runHash);
  mkdirSync(runDirectory, { recursive: true });
  writeFileSync(requestPath, JSON.stringify(request), { mode: 0o400 });
  return {
    run() {
      const result = spawnSync(process.execPath, ['--import', networkGuard, entrypoint], {
        cwd,
        encoding: 'utf8',
        env: {
          HOME: workspacePath,
          DXSCALE_EXAMPLE_REQUEST: requestPath,
          DXSCALE_EXAMPLE_WORKSPACE: workspacePath,
          ...(taskMode && { DXSCALE_EXAMPLE_TASK_MODE: taskMode }),
        },
        timeout: 15_000,
      });
      assert.ifError(result.error);
      assert.equal(result.signal, null);
      assert.equal(result.stdout, '');
      assert.equal(result.stderr, '');
      return result.status;
    },
    runWithBroker(transport) {
      return runManaged(requestPath, workspacePath, taskMode, transport);
    },
    read(file) {
      return readFileSync(join(runDirectory, file), 'utf8');
    },
    files() {
      return readdirSync(runDirectory).sort();
    },
  };
}

test('compiled Mastra agent reproduces the managed result and tool event', (t) => {
  const app = isolateRun(t, sampleRequest);
  assert.equal(app.run(), 0);
  assert.deepEqual(JSON.parse(app.read('result.json')), JSON.parse(sample('result.json')));
  assert.equal(app.read('events.jsonl'), sample('events.jsonl'));
  assert.deepEqual(app.files(), ['events.jsonl', 'mastra.started', 'result.json']);
});

test('tool reverses Unicode code points and uses the supplied text', (t) => {
  const app = isolateRun(t, {
    ...sampleRequest,
    run_id: '../examples/🌿',
    task: JSON.stringify({ text: 'a🪻b' }),
  });
  assert.equal(app.run(), 0);
  assert.deepEqual(JSON.parse(app.read('result.json')).result, { text: 'b🪻a', tool: 'reverse_text' });
  assert.equal(app.read('events.jsonl'), sample('events.jsonl'));
});

test('invalid tasks return the same failure without echoing the input', (t) => {
  for (const task of [
    'synthetic marker is not JSON',
    { text: 'outer task must be a string' },
    '{"text":5}',
    '{"text":""}',
    JSON.stringify({ text: 'a'.repeat(257) }),
    '{"text":"violet","unsupported":"synthetic marker"}',
  ]) {
    const app = isolateRun(t, { ...sampleRequest, task });
    assert.equal(app.run(), 1);
    assert.deepEqual(JSON.parse(app.read('result.json')), {
      status: 'failed', cost_usd: 0, error_code: 'invalid_task',
    });
    assert.deepEqual(app.files(), ['mastra.started', 'result.json']);
  }
});

test('invalid run ID leaves the workspace untouched', (t) => {
  const app = isolateRun(t, { ...sampleRequest, run_id: '' });
  assert.equal(app.run(), 2);
  assert.deepEqual(app.files(), []);
});

test('a repeated invocation preserves the published result and single event', (t) => {
  const app = isolateRun(t, sampleRequest);
  assert.equal(app.run(), 0);
  const result = app.read('result.json');
  const event = app.read('events.jsonl');
  assert.equal(app.run(), 2);
  assert.equal(app.read('result.json'), result);
  assert.equal(app.read('events.jsonl'), event);
});

test('the test gate rejects skipped tests and empty files alongside passing tests', (t) => {
  const cwd = temporaryDirectory(t);
  writeFileSync(join(cwd, 'good.test.mjs'), "import test from 'node:test'; test('works', () => {});");
  for (const source of ["import test from 'node:test'; test.skip('skipped', () => {});", 'export {};']) {
    writeFileSync(join(cwd, 'bad.test.mjs'), source);
    const run = spawnSync(process.execPath, [suiteGate, 'good.test.mjs', 'bad.test.mjs'], {
      cwd,
      encoding: 'utf8',
      env: { HOME: cwd },
      timeout: 15_000,
    });
    assert.ifError(run.error);
    assert.equal(run.status, 1, run.stderr);
    assert.equal(JSON.parse(run.stdout).executedPasses, 1);
  }
});

test('the same prompt revision runs distinct plain text tasks and preserves saved results', (t) => {
  const firstRun = isolateRun(t, promptRequest, 'prompt');
  assert.equal(firstRun.run(), 0);
  const result = firstRun.read('result.json');
  const event = firstRun.read('events.jsonl');
  assert.deepEqual(JSON.parse(result), JSON.parse(sample('prompt/result.json')));
  assert.equal(event, sample('prompt/events.jsonl'));
  assert.equal(firstRun.run(), 2);
  assert.equal(firstRun.read('result.json'), result);
  assert.equal(firstRun.read('events.jsonl'), event);

  const secondRequest = {
    ...promptRequest,
    run_id: 'example-second-prompt-run',
    task: '{This is plain text}\nTry another color. 🪻',
  };
  const secondRun = isolateRun(t, secondRequest, 'prompt');
  assert.equal(secondRun.run(), 0);
  const secondResult = JSON.parse(secondRun.read('result.json'));
  assert.deepEqual(secondResult.result, {
    text: `Offline reply: ${secondRequest.task}`,
    usage: { input_tokens: 41, output_tokens: 56 },
    provenance: {
      run_id: secondRequest.run_id,
      agent_version_id: promptRequest.agent_version_id,
      call_id: 'prompt-1',
      image: promptRequest.image,
    },
  });
  const records = secondRun.read('events.jsonl').trimEnd().split('\n').map(JSON.parse);
  assert.deepEqual(records, [{
    schema_version: 1, event_key: 'mastra:prompt-1', type: 'model.completed',
    payload: { call_id: 'prompt-1', usage: secondResult.result.usage },
  }]);
});

test('prompt mode rejects malformed input and missing revision provenance', (t) => {
  for (const update of [
    { task: '' },
    { task: ' \n\t' },
    { task: { text: 'must be a string' } },
    { task: 'a'.repeat(4097) },
    { agent_version_id: null },
    { image: 'example.invalid/mastra-offline-prompt:latest' },
  ]) {
    const app = isolateRun(t, { ...promptRequest, ...update }, 'prompt');
    assert.equal(app.run(), 1);
    assert.deepEqual(JSON.parse(app.read('result.json')), {
      status: 'failed', cost_usd: 0, error_code: 'invalid_task',
    });
    assert.deepEqual(app.files(), ['mastra.started', 'result.json']);
  }
});

const promptBinding = {
  tenant_id: promptRequest.tenant_id,
  run_id: promptRequest.run_id,
  agent_version_id: promptRequest.agent_version_id,
  call_id: 'prompt-1',
};
const successfulDelivery = {
  status: 'completed',
  binding: promptBinding,
  text: 'Violet.',
  usage: { input_tokens: 13, output_tokens: 7 },
};

test('broker retries reuse the request and duplicate replies yield one usage record and event', async (t) => {
  const app = isolateRun(t, promptRequest, 'prompt');
  const attempts = [];

  assert.equal(await app.runWithBroker(async (request) => {
    attempts.push(request);
    if (attempts.length === 1) {
      return [{ status: 'failed', binding: promptBinding, code: 'pre_dispatch_unavailable' }];
    }
    return [successfulDelivery, structuredClone(successfulDelivery)];
  }), 0);
  assert.equal(attempts.length, 2);
  assert.equal(attempts[0], attempts[1]);
  assert.deepEqual(attempts[0], { binding: promptBinding, prompt: promptRequest.task });

  const result = JSON.parse(app.read('result.json'));
  assert.deepEqual(result, {
    status: 'completed',
    cost_usd: 0,
    result: {
      text: successfulDelivery.text,
      usage: successfulDelivery.usage,
      provenance: {
        run_id: promptBinding.run_id,
        agent_version_id: promptBinding.agent_version_id,
        call_id: promptBinding.call_id,
        image: promptRequest.image,
      },
    },
  });
  const records = app.read('events.jsonl').trimEnd().split('\n').map(JSON.parse);
  assert.deepEqual(records, [{
    schema_version: 1, event_key: 'mastra:prompt-1', type: 'model.completed',
    payload: { call_id: 'prompt-1', usage: successfulDelivery.usage },
  }]);
});

test('malformed or conflicting broker replies leave a sanitized failure and no event', async (t) => {
  for (const deliveries of [
    [],
    [{ ...successfulDelivery, usage: null }],
    [{ ...successfulDelivery, usage: { input_tokens: -1, output_tokens: 7 } }],
    [{ ...successfulDelivery, binding: { ...promptBinding, tenant_id: 'different-tenant' } }],
    [{ ...successfulDelivery, binding: { ...promptBinding, run_id: 'different-run' } }],
    [{ ...successfulDelivery, binding: { ...promptBinding, agent_version_id: 'different-version' } }],
    [{ ...successfulDelivery, binding: { ...promptBinding, call_id: 'different-call' } }],
    [successfulDelivery, { ...successfulDelivery, text: 'conflicting response' }],
  ]) {
    const app = isolateRun(t, promptRequest, 'prompt');
    let attempts = 0;
    assert.equal(await app.runWithBroker(async () => {
      attempts += 1;
      return deliveries;
    }), 1);
    assert.equal(attempts, 1);
    assert.deepEqual(JSON.parse(app.read('result.json')), {
      status: 'failed', cost_usd: 0, error_code: 'model_execution_failed',
    });
    assert.deepEqual(app.files(), ['mastra.started', 'result.json']);
  }
});

test('the broker only retries explicit pre-dispatch failures, once', async (t) => {
  for (const [code, expectedAttempts] of [
    ['pre_dispatch_unavailable', 2],
    ['denied', 1],
    ['unavailable', 1],
    ['uncertain_dispatch', 1],
  ]) {
    const app = isolateRun(t, promptRequest, 'prompt');
    let attempts = 0;
    assert.equal(await app.runWithBroker(async () => {
      attempts += 1;
      return [{ status: 'failed', binding: promptBinding, code }];
    }), 1);
    assert.equal(attempts, expectedAttempts);
    assert.deepEqual(JSON.parse(app.read('result.json')), {
      status: 'failed', cost_usd: 0, error_code: 'model_execution_failed',
    });
    assert.deepEqual(app.files(), ['mastra.started', 'result.json']);
  }
});
