import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';

const sample = (file) => readFileSync(new URL(`../samples/${file}`, import.meta.url), 'utf8');
const sampleRequest = JSON.parse(sample('request.json'));
const entrypoint = fileURLToPath(new URL('../dist/main.js', import.meta.url));
const networkGuard = fileURLToPath(new URL('./deny-network.mjs', import.meta.url));
const suiteGate = fileURLToPath(new URL('./run-suite.mjs', import.meta.url));

function temporaryDirectory(t) {
  const directory = mkdtempSync(join(tmpdir(), 'dxscale-mastra-'));
  t.after(() => rmSync(directory, { recursive: true, force: true }));
  return directory;
}

function isolateRun(t, request) {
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
        },
        timeout: 15_000,
      });
      assert.ifError(result.error);
      assert.equal(result.signal, null);
      assert.equal(result.stdout, '');
      assert.equal(result.stderr, '');
      return result.status;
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
