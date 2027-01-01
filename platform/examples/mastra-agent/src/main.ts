import { createHash } from 'node:crypto';
import { lstat, readFile, rename, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { z } from 'zod';
import { PROMPT_CALL_ID, promptRequestSchema, runPrompt, type BrokerTransport } from './prompt.js';
import { CALL_ID, TOOL_NAME, runReverseText, taskSchema } from './reverse-text.js';

const requestSchema = z.object({
  tenant_id: z.unknown(),
  run_id: z.string().min(1),
  task: z.unknown(),
  agent_version_id: z.unknown(),
  image: z.unknown(),
});
const newFile = { flag: 'wx', flush: true, mode: 0o600 } as const;

type FailureCode = 'invalid_task' | 'tool_execution_failed' | 'model_execution_failed';
type WorkloadResult = { text: string; tool: typeof TOOL_NAME } | Awaited<ReturnType<typeof runPrompt>>;
type TerminalResult = { cost_usd: 0 } & (
  { status: 'failed'; error_code: FailureCode } |
  { status: 'completed'; result: WorkloadResult }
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

async function fail(directory: string, error_code: FailureCode) {
  await publishResult(directory, { status: 'failed', cost_usd: 0, error_code });
  return 1;
}

async function complete(
  directory: string,
  eventKey: string,
  type: 'tool.completed' | 'model.completed',
  payload: Record<string, unknown>,
  result: WorkloadResult,
) {
  const event = { schema_version: 1, event_key: eventKey, type, payload };
  await writeFile(join(directory, 'events.jsonl'), JSON.stringify(event) + '\n', newFile);
  await publishResult(directory, { status: 'completed', cost_usd: 0, result });
  return 0;
}

async function executeToolTask(directory: string, input: unknown) {
  const task = taskSchema.safeParse(typeof input === 'string' ? jsonOrUndefined(input) : undefined);
  if (!task.success) return fail(directory, 'invalid_task');

  let output;
  try {
    output = await runReverseText(task.data);
  } catch {
    return fail(directory, 'tool_execution_failed');
  }
  return complete(directory, `mastra:${CALL_ID}`, 'tool.completed',
    { tool: TOOL_NAME, call_id: CALL_ID },
    { text: output.text, tool: TOOL_NAME },
  );
}

async function executePromptTask(directory: string, input: unknown, transport?: BrokerTransport) {
  const request = promptRequestSchema.safeParse(input);
  if (!request.success) return fail(directory, 'invalid_task');

  let output;
  try {
    output = await runPrompt(request.data, transport);
  } catch {
    return fail(directory, 'model_execution_failed');
  }
  return complete(directory, `mastra:${PROMPT_CALL_ID}`, 'model.completed',
    { call_id: PROMPT_CALL_ID, usage: output.usage },
    output,
  );
}

export async function runManaged(
  requestPath: string,
  workspacePath: string,
  taskMode: string,
  transport?: BrokerTransport,
): Promise<number> {
  if (taskMode !== 'tool' && taskMode !== 'prompt') return 2;
  const request = requestSchema.safeParse(jsonOrUndefined(await readFile(requestPath, 'utf8')));
  if (!request.success) return 2;

  const runHash = createHash('sha256').update(request.data.run_id).digest('hex');
  const runDirectory = join(workspacePath, '.dxscale', 'runs', runHash);
  if (await published(join(runDirectory, 'result.json'))) return 2;

  // The runner creates the run directory. Claim it before invoking the agent.
  try {
    await writeFile(join(runDirectory, 'mastra.started'), '', newFile);
  } catch (error) {
    if (isFileError(error, 'EEXIST')) return 2;
    throw error;
  }

  return taskMode === 'prompt'
    ? executePromptTask(runDirectory, request.data, transport)
    : executeToolTask(runDirectory, request.data.task);
}

if (import.meta.main) {
  try {
    process.exitCode = await runManaged(
      process.env.DXSCALE_EXAMPLE_REQUEST ?? '/run/dxscale/request.json',
      process.env.DXSCALE_EXAMPLE_WORKSPACE ?? '/workspace',
      process.env.DXSCALE_EXAMPLE_TASK_MODE ?? 'tool',
    );
  } catch {
    process.exitCode = 2;
  }
}
