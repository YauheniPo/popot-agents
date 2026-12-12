import { writeSync } from "node:fs";
import { createInterface } from "node:readline";
import { runAgentLoop } from "@earendil-works/pi-agent-core";
import { createAssistantMessageEventStream } from "@earendil-works/pi-ai";

// Only the Python worker can request completions or execute a tool. Pi owns
// sequencing and continuation while the worker keeps the exact provider
// payload, role allowlist, receipts, and checkpoint format.
const input = createInterface({ input: process.stdin, crlfDelay: Infinity });
const replies = input[Symbol.asyncIterator]();
let stopped = false;

async function exchange(action) {
  writeSync(1, JSON.stringify(action) + "\n");
  const { value, done } = await replies.next();
  if (done) throw new Error("Worker closed the Pi bridge");
  const reply = JSON.parse(value);
  stopped = reply.done === true;
  return reply;
}

const relay = {
  name: "ax_tool",
  label: "AX tool",
  description: "Dispatch the next tool in the worker's approved round",
  parameters: { type: "object", properties: {} },
  async execute() {
    if (stopped) return { content: [], details: null, terminate: true };
    const reply = await exchange("tool");
    if (stopped) return { content: [], details: null, terminate: true };
    return { content: [{ type: "text", text: reply.output }], details: null };
  },
};

const model = { api: "openai-completions", provider: "ax", id: "ax" };
try {
  await exchange("round");
  await runAgentLoop(
    [{ role: "user", content: "", timestamp: Date.now() }],
    { messages: [], tools: [relay] },
    {
      model,
      convertToLlm: () => [], // The worker already assembled the provider context.
      toolExecution: "sequential",
      async finishTurn() {
        if (!stopped) await exchange("round");
        return { action: stopped ? "end" : "continue" };
      },
    },
    () => {},
    undefined,
    async () => {
      const { toolCount = 0 } = await exchange("model");
      const stream = createAssistantMessageEventStream();
      const reason = toolCount ? "toolUse" : "stop";
      const content = Array.from({ length: toolCount }, (_, index) => ({
        type: "toolCall", id: String(index), name: relay.name, arguments: {},
      }));
      const usage = {
        input: 0, output: 0, cacheRead: 0, cacheWrite: 0, totalTokens: 0,
        cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 },
      };
      stream.push({
        type: "done", reason,
        message: { ...model, role: "assistant", model: model.id, content, usage, stopReason: reason, timestamp: Date.now() },
      });
      stream.end();
      return stream;
    },
  );
} finally {
  input.close();
  process.stdin.destroy();
}
