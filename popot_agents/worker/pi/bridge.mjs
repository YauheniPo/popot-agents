import { once } from "node:events";
import { createInterface } from "node:readline";
import { runAgentLoop } from "@earendil-works/pi-agent-core";
import { createAssistantMessageEventStream } from "@earendil-works/pi-ai";

const input = createInterface({ input: process.stdin, crlfDelay: Infinity });
const replies = input[Symbol.asyncIterator]();
const settled = Symbol("checkpoint saved");

async function exchange(action, data = {}) {
  if (!process.stdout.write(JSON.stringify({ action, ...data }) + "\n")) await once(process.stdout, "drain");
  const { value, done } = await replies.next();
  if (done) throw new Error("Worker closed the Pi bridge");
  const reply = JSON.parse(value);
  if (reply.done && action !== "finish") throw settled;
  return reply;
}

function toolCall({ id, function: fn }) {
  const call = { type: "toolCall", id, name: fn.name };
  try {
    return { ...call, arguments: JSON.parse(fn.arguments) };
  } catch {
    return { ...call, arguments: {}, argumentsError: "Invalid JSON" };
  }
}

function assistant(wire, finishReason, usage) {
  const calls = (wire.tool_calls ?? []).map(toolCall);
  const content = wire.content ? [{ type: "text", text: wire.content }, ...calls] : calls;
  const input = usage?.prompt_tokens ?? 0;
  const output = usage?.completion_tokens ?? 0;
  let stopReason = "stop";
  if (finishReason === "length") stopReason = "length";
  else if (calls.length) stopReason = "toolUse";
  return {
    ...model, role: "assistant", content, timestamp: Date.now(),
    stopReason,
    usage: { input, output, totalTokens: usage?.total_tokens ?? input + output,
      cacheRead: 0, cacheWrite: 0, cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 } },
    // Preserve provider-specific fields and original argument strings for replay.
    wire: { ...wire, role: "assistant" },
  };
}

function failedOutput(text) {
  const shell = /^exit_code=(-?\d+)\n/.exec(text);
  if (shell) return Number(shell[1]) !== 0;
  try {
    const output = JSON.parse(text);
    return output?.isError === true || (Number.isInteger(output?.exit_code) && output.exit_code !== 0);
  } catch {
    return false; // Plain text is also a valid tool result.
  }
}

function restore(wire) {
  if (wire.role === "assistant") return assistant(wire);
  if (wire.role === "tool") return { role: "toolResult", toolCallId: wire.tool_call_id,
    toolName: wire.name ?? toolNames.get(wire.tool_call_id) ?? "", isError: failedOutput(wire.content),
    content: [{ type: "text", text: wire.content }], timestamp: Date.now(), wire };
  return { ...wire, timestamp: Date.now(), wire };
}

function serialize(message) {
  if (message.role === "toolResult" && !message.wire) {
    return { role: "tool", tool_call_id: message.toolCallId, content: message.content[0].text };
  }
  const { _ax_progress_receipt, ...wire } = message.wire;
  return wire;
}

function providerMessages(messages) {
  // Pi may insert empty tool-declaration deltas. The HTTP transport sends
  // declarations separately, so only project conversation messages here.
  const history = messages.filter(m => m.wire || m.role === "toolResult").map(serialize);
  if (request.stripReasoning) {
    const boundary = history.findLastIndex(m => m.role === "user");
    for (const message of history.slice(0, Math.max(0, boundary))) {
      if (message.role === "assistant") {
        delete message.reasoning;
        delete message.reasoning_content;
      }
    }
  }
  return history;
}

function tool({ name, description }) {
  return {
    name, label: name, description,
    get executionMode() { return request.parallel ? "parallel" : "sequential"; },
    // AX validates the original arguments against the role and dynamic schema.
    // Avoid Pi coercing a string, null or a large integer before authorization.
    parameters: { type: "object" },
    async execute(id) {
      const { output } = await exchange("tool", { name, id, rejected: false });
      return { content: [{ type: "text", text: output }], details: { dispatched: true } };
    },
  };
}

async function observe(event) {
  const result = event.message;
  if (event.type !== "message_end" || result.role !== "toolResult" || result.details?.dispatched) return;
  // Pi rejects truncated arguments, unknown tools and invalid JSON without
  // executing them. Keep one matching, non-executed receipt in the checkpoint.
  const { output } = await exchange("tool", { name: result.toolName, id: result.toolCallId, rejected: true });
  result.content = [{ type: "text", text: output }];
}

let request;
let prepared;
const steering = [];
const followUps = [];
let model;
const toolNames = new Map();
async function prepare(previous = [], additions = steering) {
  request = await exchange("prepare");
  model = { api: "openai-completions", provider: "ax", id: request.model, model: request.model };
  if (request.history) toolNames.clear();
  const messages = request.history ? [] : [...previous];
  for (const wire of request.history ?? request.append) {
    for (const call of wire.tool_calls ?? []) toolNames.set(call.id, call.function.name);
    (request.history ? messages : additions).push(restore(wire));
  }
  return { model, context: { messages, tools: request.tools.map(tool) } };
}

function transformContext(messages) {
  return [...(request.final ? [] : messages), ...request.guidance.map(restore)];
}

async function streamResponse(_, context) {
  let response = await exchange("model", { messages: providerMessages(context.messages) });
  // Transport fallback to an evidence-only final request, without tool replay.
  if (!response.message && response.final) {
    request = response;
    response = await exchange("model", { messages: providerMessages(transformContext([])) });
  }
  request.parallel = response.parallel;
  const message = assistant(response.message, response.finishReason, response.usage);
  const stream = createAssistantMessageEventStream();
  stream.push({ type: "done", reason: message.stopReason, message });
  stream.end();
  return stream;
}

try {
  const first = await prepare();
  await runAgentLoop([], first.context, {
    model, toolExecution: "parallel",
    getSteeringMessages: () => steering.splice(0),
    getFollowUpMessages: () => followUps.splice(0),
    prepareNextTurn({ context }) {
      const next = prepared;
      prepared = undefined;
      return next ?? prepare(context.messages);
    },
    transformContext,
    convertToLlm: messages => messages,
    async afterToolCall({ result, isError }) {
      return { isError: isError || failedOutput(result.content[0]?.text) };
    },
    async finishTurn({ context, toolResults }) {
      if ((await exchange("finish")).done) return { action: "end" };
      if (!toolResults.length) {
        // Pi polls follow-ups before preparing another turn. A context reset
        // or a format repair can also continue without an appended message.
        prepared = await prepare(context.messages, followUps);
        if (!followUps.length) return { action: "continue" };
      }
    },
  }, observe, undefined, streamResponse);
} catch (error) {
  if (error !== settled) throw error;
} finally {
  input.close();
  process.stdin.destroy();
}
