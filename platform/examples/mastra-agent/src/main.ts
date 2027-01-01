import { createHash } from 'node:crypto';
import { lstat, readFile, rename, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { z } from 'zod';
import { CALL_ID, TOOL_NAME, runReverseText, taskSchema } from './reverse-text.js';

const requestPath = process.env.DXSCALE_EXAMPLE_REQUEST ?? '/run/dxscale/request.json';
const workspacePath = process.env.DXSCALE_EXAMPLE_WORKSPACE ?? '/workspace';
const requestSchema = z.object({ run_id: z.string().min(1), task: z.unknown() });
const newFile = { flag: 'wx', flush: true, mode: 0o600 } as const;

type FailureCode = 'invalid_task' | 'tool_execution_failed';
type TerminalResult = { cost_usd: 0 } & (
  { status: 'failed'; error_code: FailureCode } |
  { status: 'completed'; result: { text: string; tool: typeof TOOL_NAME } }
);

function jsonOrUndefined(text: string): unknown {
  try {
    return JSON.parse(text);
  } catch {
    return undefined;
  }
}

function isFileError(error: unknown, code: string): boolean {
  return error instanceof Error && 'code' in error && error.code === code;
}

async function published(path: string): Promise<boolean> {
  try {
    await lstat(path);
    return true;
  } catch (error) {
    if (isFileError(error, 'ENOENT')) return false;
    throw error;
  }
}

async function publishResult(directory: string, result: TerminalResult) {
  const pending = join(directory, 'mastra-result.tmp');
  await writeFile(pending, JSON.stringify(result) + '\n', newFile);
  await rename(pending, join(directory, 'result.json'));
}

async function main(): Promise<number> {
  const request = requestSchema.safeParse(jsonOrUndefined(await readFile(requestPath, 'utf8')));
  if (!request.success) return 2;

  const runHash = createHash('sha256').update(request.data.run_id).digest('hex');
  const runDirectory = join(workspacePath, '.dxscale', 'runs', runHash);
  if (await published(join(runDirectory, 'result.json'))) return 2;

  // The runner creates the run directory. Claim it before invoking the tool.
  try {
    await writeFile(join(runDirectory, 'mastra.started'), '', newFile);
  } catch (error) {
    if (isFileError(error, 'EEXIST')) return 2;
    throw error;
  }

  const task = taskSchema.safeParse(
    typeof request.data.task === 'string' ? jsonOrUndefined(request.data.task) : undefined,
  );
  if (!task.success) {
    await publishResult(runDirectory, { status: 'failed', cost_usd: 0, error_code: 'invalid_task' });
    return 1;
  }

  let output;
  try {
    output = await runReverseText(task.data);
  } catch {
    await publishResult(runDirectory, {
      status: 'failed', cost_usd: 0, error_code: 'tool_execution_failed',
    });
    return 1;
  }

  const event = {
    schema_version: 1,
    event_key: `mastra:${CALL_ID}`,
    type: 'tool.completed',
    payload: { tool: TOOL_NAME, call_id: CALL_ID },
  };
  await writeFile(join(runDirectory, 'events.jsonl'), JSON.stringify(event) + '\n', newFile);
  await publishResult(runDirectory, {
    status: 'completed',
    cost_usd: 0,
    result: { text: output.text, tool: TOOL_NAME },
  });
  return 0;
}

try {
  process.exitCode = await main();
} catch {
  process.exitCode = 2;
}
