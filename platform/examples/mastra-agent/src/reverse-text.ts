import type {
  LanguageModelV4,
  LanguageModelV4GenerateResult,
  LanguageModelV4StreamPart,
  LanguageModelV4ToolCall,
} from '@ai-sdk/provider';
import { Agent } from '@mastra/core/agent';
import { createTool } from '@mastra/core/tools';
import { z } from 'zod';

export const TOOL_NAME = 'reverse_text';
export const CALL_ID = 'reverse-1';
export const taskSchema = z.strictObject({ text: z.string().min(1).max(256) });
const outputSchema = z.strictObject({ text: z.string() });

const reverseTextTool = createTool({
  id: TOOL_NAME,
  description: 'Reverse the Unicode code points in the supplied text.',
  inputSchema: taskSchema,
  outputSchema,
  execute: async ({ text }) => ({ text: Array.from(text).reverse().join('') }),
});

function localModel(task: z.infer<typeof taskSchema>): LanguageModelV4 {
  const toolCall: LanguageModelV4ToolCall = {
    type: 'tool-call',
    toolCallId: CALL_ID,
    toolName: TOOL_NAME,
    input: JSON.stringify(task),
  };
  const plannedCall: LanguageModelV4GenerateResult = {
    content: [toolCall],
    finishReason: { unified: 'tool-calls', raw: undefined },
    usage: {
      inputTokens: { total: 0, noCache: 0, cacheRead: 0, cacheWrite: 0 },
      outputTokens: { total: 0, text: 0, reasoning: 0 },
    },
    warnings: [],
  };

  return {
    specificationVersion: 'v4',
    provider: 'local',
    modelId: 'reverse-text-plan',
    supportedUrls: {},
    async doGenerate() {
      return plannedCall;
    },
    async doStream() {
      return {
        stream: new ReadableStream<LanguageModelV4StreamPart>({
          start(controller) {
            controller.enqueue({ type: 'stream-start', warnings: [] });
            controller.enqueue(toolCall);
            controller.enqueue({
              type: 'finish',
              finishReason: plannedCall.finishReason,
              usage: plannedCall.usage,
            });
            controller.close();
          },
        }),
      };
    },
  };
}

export async function runReverseText(task: z.infer<typeof taskSchema>) {
  const agent = new Agent({
    id: 'reverse-text-example',
    name: 'Reverse text example',
    instructions: 'Call the reverse_text tool with the supplied text once.',
    model: localModel(task),
    tools: { [TOOL_NAME]: reverseTextTool },
  });
  const response = await agent.generate(JSON.stringify(task), { maxSteps: 1 });
  const [call, ...extraCalls] = response.toolResults;
  if (!call || extraCalls.length || call.payload.isError ||
      call.payload.toolCallId !== CALL_ID || call.payload.toolName !== TOOL_NAME) {
    throw new Error('Unexpected reverse_text tool result.');
  }

  return outputSchema.parse(call.payload.result);
}
