import { isDeepStrictEqual } from 'node:util';
import type {
  LanguageModelV4,
  LanguageModelV4CallOptions,
  LanguageModelV4GenerateResult,
  LanguageModelV4StreamPart,
} from '@ai-sdk/provider';
import { Agent } from '@mastra/core/agent';
import { z } from 'zod';

export const PROMPT_CALL_ID = 'prompt-1';
const MODEL_ID = 'offline-prompt';
const MAX_PROMPT_LENGTH = 4096;
const MAX_OUTPUT_LENGTH = MAX_PROMPT_LENGTH + 'Offline reply: '.length;
const publicId = z.string().regex(/^[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}$/);
const bindingSchema = z.strictObject({
  tenant_id: publicId,
  run_id: publicId,
  agent_version_id: publicId,
  call_id: z.literal(PROMPT_CALL_ID),
});

export const promptRequestSchema = z.object({
  tenant_id: publicId,
  run_id: publicId,
  agent_version_id: publicId,
  image: z.string().max(512).regex(/^[a-zA-Z0-9][a-zA-Z0-9._:/-]*@sha256:[a-f0-9]{64}$/),
  task: z.string().max(MAX_PROMPT_LENGTH).refine((text) => text.trim().length > 0),
});

const usageSchema = z.strictObject({
  input_tokens: z.int().min(0).max(MAX_PROMPT_LENGTH),
  output_tokens: z.int().min(0).max(MAX_OUTPUT_LENGTH),
});
const successSchema = z.strictObject({
  status: z.literal('completed'),
  binding: bindingSchema,
  text: z.string().min(1).max(MAX_OUTPUT_LENGTH),
  usage: usageSchema,
});
const deliveriesSchema = z.array(z.discriminatedUnion('status', [
  successSchema,
  z.strictObject({
    status: z.literal('failed'),
    binding: bindingSchema,
    code: z.enum(['pre_dispatch_unavailable', 'denied', 'unavailable', 'uncertain_dispatch']),
  }),
])).min(1).max(2);

type PromptRequest = z.infer<typeof promptRequestSchema>;
type Binding = z.infer<typeof bindingSchema>;
type Reply = z.infer<typeof successSchema>;
type BrokerRequest = Readonly<{ binding: Readonly<Binding>; prompt: string }>;
export type BrokerTransport = (request: BrokerRequest) => Promise<unknown>;

async function offlineBroker({ binding, prompt }: BrokerRequest): Promise<Reply[]> {
  const text = `Offline reply: ${prompt}`;
  return [{
    status: 'completed',
    binding,
    text,
    usage: { input_tokens: Array.from(prompt).length, output_tokens: Array.from(text).length },
  }];
}

async function exchangePrompt(
  { tenant_id, run_id, agent_version_id, task }: PromptRequest,
  transport: BrokerTransport = offlineBroker,
): Promise<Reply | undefined> {
  const binding = Object.freeze({ tenant_id, run_id, agent_version_id, call_id: PROMPT_CALL_ID });
  const request = Object.freeze({ binding, prompt: task });

  for (let attempt = 0; attempt < 2; attempt += 1) {
    let delivered: unknown;
    try {
      delivered = await transport(request);
    } catch {
      return;
    }
    const deliveries = deliveriesSchema.safeParse(delivered);
    if (!deliveries.success) return;
    const [delivery, duplicate] = deliveries.data;
    if (!isDeepStrictEqual(delivery.binding, binding) ||
        (duplicate && !isDeepStrictEqual(duplicate, delivery))) {
      return;
    }
    if (delivery.status === 'completed') return delivery;
    // Only an explicit pre-dispatch failure permits the same call to be retried.
    if (delivery.code !== 'pre_dispatch_unavailable') break;
  }
}

function generatedReply(reply: Reply | undefined): LanguageModelV4GenerateResult {
  const inputTokens = reply?.usage.input_tokens ?? 0;
  const outputTokens = reply?.usage.output_tokens ?? 0;
  return {
    content: reply ? [{ type: 'text', text: reply.text }] : [],
    finishReason: { unified: 'stop', raw: undefined },
    usage: {
      inputTokens: { total: inputTokens, noCache: inputTokens, cacheRead: 0, cacheWrite: 0 },
      outputTokens: { total: outputTokens, text: outputTokens, reasoning: 0 },
    },
    warnings: [],
  };
}

export async function runPrompt(input: PromptRequest, transport?: BrokerTransport) {
  let completion: Promise<Reply | undefined> | undefined;
  async function getReply({ prompt }: LanguageModelV4CallOptions) {
    const lastUser = prompt.findLast((message) => message.role === 'user');
    const parts = lastUser?.content;
    const part = parts?.[0];
    if (parts?.length !== 1 || part?.type !== 'text' || part.text !== input.task) {
      return;
    }
    completion ??= exchangePrompt(input, transport);
    return completion;
  }

  const model: LanguageModelV4 = {
    specificationVersion: 'v4',
    provider: 'local',
    modelId: MODEL_ID,
    supportedUrls: {},
    async doGenerate(options) {
      return generatedReply(await getReply(options));
    },
    async doStream(options) {
      const reply = await getReply(options);
      const { finishReason, usage } = generatedReply(reply);
      return {
        stream: new ReadableStream<LanguageModelV4StreamPart>({
          start(controller) {
            controller.enqueue({ type: 'stream-start', warnings: [] });
            if (reply) {
              controller.enqueue({ type: 'text-start', id: PROMPT_CALL_ID });
              controller.enqueue({ type: 'text-delta', id: PROMPT_CALL_ID, delta: reply.text });
              controller.enqueue({ type: 'text-end', id: PROMPT_CALL_ID });
            }
            controller.enqueue({ type: 'finish', finishReason, usage });
            controller.close();
          },
        }),
      };
    },
  };

  const agent = new Agent({
    id: 'offline-prompt-example',
    name: 'Offline prompt example',
    instructions: 'Return the offline reply.',
    model: [{ model, maxRetries: 0 }],
  });
  const response = await agent.generate(input.task, { maxSteps: 1 });
  const reply = await completion;
  if (!reply || response.text !== reply.text) throw new Error('Missing Mastra prompt reply.');

  return {
    text: response.text,
    usage: reply.usage,
    provenance: {
      run_id: reply.binding.run_id,
      agent_version_id: reply.binding.agent_version_id,
      call_id: reply.binding.call_id,
      image: input.image,
    },
  };
}
