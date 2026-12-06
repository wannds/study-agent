import { createRequire } from "node:module";
import readline from "node:readline";
import { Agent } from "@earendil-works/pi-agent-core";
import {
  contentText,
  createAssistantMessageEventStream,
  getCurrentTools,
} from "@earendil-works/pi-ai";

const require = createRequire(import.meta.url);
const piAgentPkg = require("@earendil-works/pi-agent-core/package.json");
const PI_PACKAGE = piAgentPkg.name || "@earendil-works/pi-agent-core";
const PI_VERSION = piAgentPkg.version || "unknown";

const EMPTY_USAGE = {
  input: 0,
  output: 0,
  cacheRead: 0,
  cacheWrite: 0,
  totalTokens: 0,
  cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 },
};

function send(message) {
  process.stdout.write(JSON.stringify(message) + "\n");
}

function makeAssistantError(model, errorMessage, stopReason = "error") {
  return {
    role: "assistant",
    content: [{ type: "text", text: "" }],
    api: model.api,
    provider: model.provider,
    model: model.id,
    usage: EMPTY_USAGE,
    stopReason,
    errorMessage,
    timestamp: Date.now(),
  };
}

function extractAssistantText(canonicalMessage) {
  if (!canonicalMessage || typeof canonicalMessage !== "object") return "";
  if (typeof canonicalMessage.content === "string") {
    return canonicalMessage.content;
  }
  if (Array.isArray(canonicalMessage.content)) {
    return canonicalMessage.content
      .filter((part) => part && typeof part.text === "string")
      .map((part) => part.text)
      .join("\n");
  }
  return "";
}

function parseToolCalls(canonicalMessage) {
  const rawCalls = Array.isArray(canonicalMessage?.tool_calls)
    ? canonicalMessage.tool_calls
    : [];
  const calls = [];
  for (let i = 0; i < rawCalls.length; i += 1) {
    const raw = rawCalls[i] || {};
    const fn = raw.function || {};
    const id = typeof raw.id === "string" && raw.id.length > 0 ? raw.id : `call-${i + 1}`;
    const name = typeof fn.name === "string" ? fn.name : "";
    let args = {};
    let argumentsError;
    const rawArgs = fn.arguments;
    if (typeof rawArgs === "string") {
      const trimmed = rawArgs.trim();
      if (trimmed.length > 0) {
        try {
          const parsed = JSON.parse(trimmed);
          if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
            args = parsed;
          } else {
            argumentsError = "Tool arguments must be a JSON object";
          }
        } catch (err) {
          argumentsError = err instanceof Error ? err.message : String(err);
        }
      }
    } else if (rawArgs && typeof rawArgs === "object" && !Array.isArray(rawArgs)) {
      args = rawArgs;
    } else if (rawArgs !== undefined && rawArgs !== null) {
      argumentsError = "Tool arguments must be a JSON object";
    }
    const block = {
      type: "toolCall",
      id,
      name,
      arguments: args,
    };
    if (argumentsError) {
      block.argumentsError = argumentsError;
    }
    calls.push(block);
  }
  return calls;
}

function toCanonicalMessages(transcriptMessages, wireMap) {
  const out = [];
  for (const msg of transcriptMessages) {
    if (msg.role === "system") {
      const text = contentText(msg.content);
      if (text.length > 0) {
        out.push({ role: "system", content: text });
      }
      continue;
    }
    if (msg.role === "user") {
      if (typeof msg.content === "string") {
        out.push({ role: "user", content: msg.content });
        continue;
      }
      const parts = Array.isArray(msg.content) ? msg.content : [];
      const hasImages = parts.some((p) => p && p.type === "image");
      if (!hasImages) {
        const text = parts
          .filter((p) => p && p.type === "text" && typeof p.text === "string")
          .map((p) => p.text)
          .join("\n");
        out.push({ role: "user", content: text });
      } else {
        const canonicalParts = [];
        for (const p of parts) {
          if (!p) continue;
          if (p.type === "text" && typeof p.text === "string") {
            canonicalParts.push({ type: "text", text: p.text });
          } else if (p.type === "image" && typeof p.data === "string" && typeof p.mimeType === "string") {
            canonicalParts.push({
              type: "image_url",
              image_url: { url: `data:${p.mimeType};base64,${p.data}` },
            });
          }
        }
        out.push({ role: "user", content: canonicalParts });
      }
      continue;
    }
    if (msg.role === "assistant") {
      const blocks = Array.isArray(msg.content) ? msg.content : [];
      const texts = blocks
        .filter((b) => b && b.type === "text" && typeof b.text === "string" && b.text.length > 0)
        .map((b) => b.text);
      const toolCalls = blocks
        .filter((b) => b && b.type === "toolCall")
        .map((tc) => ({
          id: tc.id,
          type: "function",
          function: {
            name: tc.name,
            arguments: JSON.stringify(tc.arguments ?? {}),
          },
        }));
      const canonical = {
        role: "assistant",
        content: texts.length > 0 ? texts.join("\n") : toolCalls.length > 0 ? null : "",
      };
      if (toolCalls.length > 0) {
        canonical.tool_calls = toolCalls;
      }
      if (msg.responseId && wireMap.has(msg.responseId)) {
        canonical._wire = wireMap.get(msg.responseId);
      }
      out.push(canonical);
      continue;
    }
    if (msg.role === "toolResult") {
      const parts = Array.isArray(msg.content) ? msg.content : [];
      const text = parts
        .filter((p) => p && p.type === "text" && typeof p.text === "string")
        .map((p) => p.text)
        .join("\n");
      out.push({
        role: "tool",
        tool_call_id: msg.toolCallId,
        content: text,
      });
    }
  }
  return out;
}

function toCanonicalTools(transcriptMessages) {
  const tools = getCurrentTools(transcriptMessages);
  if (!tools.length) return null;
  return tools.map((t) => ({
    type: "function",
    function: {
      name: t.name,
      description: t.description,
      parameters: t.parameters,
    },
  }));
}

function toInitialPiMessages(rawMessages, model) {
  const now = Date.now();
  const out = [];
  for (let i = 0; i < (rawMessages || []).length; i += 1) {
    const m = rawMessages[i];
    if (!m || typeof m !== "object") continue;
    if (m.role === "user") {
      out.push({
        role: "user",
        content: m.content,
        timestamp: now + i,
      });
    } else if (m.role === "assistant") {
      const text = typeof m.content === "string" ? m.content : "";
      out.push({
        role: "assistant",
        content: [{ type: "text", text }],
        api: model.api,
        provider: model.provider,
        model: model.id,
        usage: EMPTY_USAGE,
        stopReason: "stop",
        timestamp: now + i,
      });
    }
  }
  return out;
}

class RpcBridge {
  constructor() {
    this.nextId = 1;
    this.pending = new Map();
    this.aborted = false;
    this.onAbort = null;
  }

  handleMessage(msg) {
    if (!msg || typeof msg !== "object") return;
    if (msg.type === "abort") {
      this.aborted = true;
      for (const [id, entry] of this.pending.entries()) {
        this.pending.delete(id);
        entry.reject(new Error("任务已取消，可手动重试"));
      }
      if (this.onAbort) this.onAbort();
      return;
    }
    if ((msg.type === "llm_response" || msg.type === "tool_response") && typeof msg.id === "string") {
      const entry = this.pending.get(msg.id);
      if (entry) {
        this.pending.delete(msg.id);
        entry.resolve(msg);
      }
    }
  }

  request(type, payload, signal) {
    if (this.aborted || signal?.aborted) {
      return Promise.reject(new Error("任务已取消，可手动重试"));
    }
    const id = `${type}-${this.nextId++}`;
    return new Promise((resolve, reject) => {
      const onAbortSignal = () => {
        if (this.pending.has(id)) {
          this.pending.delete(id);
          reject(new Error("任务已取消，可手动重试"));
        }
      };
      if (signal) {
        signal.addEventListener("abort", onAbortSignal, { once: true });
      }
      this.pending.set(id, {
        resolve: (value) => {
          if (signal) signal.removeEventListener("abort", onAbortSignal);
          resolve(value);
        },
        reject: (err) => {
          if (signal) signal.removeEventListener("abort", onAbortSignal);
          reject(err);
        },
      });
      send({ type, id, ...payload });
    });
  }

  failAll(reason) {
    for (const [id, entry] of this.pending.entries()) {
      this.pending.delete(id);
      entry.reject(new Error(reason));
    }
  }
}

async function runSession(startMsg, rpc) {
  const maxModelCalls = Math.max(1, Number(startMsg.limits?.max_model_calls ?? 4));
  const maxToolCallsPerTurn = Math.max(1, Number(startMsg.limits?.max_tool_calls_per_turn ?? 6));

  const model = {
    id: String(startMsg.model?.id || "study-model"),
    name: String(startMsg.model?.id || "study-model"),
    api: String(startMsg.model?.protocol || "chat_completions"),
    provider: "study-agent-rust-transport",
    baseUrl: "",
    reasoning: false,
    input: startMsg.model?.supports_images === false ? ["text"] : ["text", "image"],
    cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
    contextWindow: 128000,
    maxTokens: 4096,
  };

  const wireMap = new Map();
  const pendingFrameMessages = [];
  const lifecycleEvents = [];
  let modelCalls = 0;
  let toolExecutionCount = 0;
  let limitError = null;
  let lastAssistantFromRun = null;

  const tools = (startMsg.tools || []).map((def) => ({
    name: def.name,
    label: def.label || def.name,
    description: def.description || "",
    parameters: def.parameters || { type: "object", properties: {} },
    executionMode: "sequential",
    execute: async (toolCallId, params, signal) => {
      const resp = await rpc.request(
        "tool_request",
        {
          tool_call_id: toolCallId,
          name: def.name,
          arguments: params ?? {},
        },
        signal,
      );
      if (resp.followup_message && typeof resp.followup_message === "object") {
        pendingFrameMessages.push({
          role: "user",
          content: resp.followup_message.content,
          timestamp: Date.now(),
        });
      }
      const payload = resp.ok ? resp.result : { error: resp.error || "工具执行失败" };
      const text = typeof payload === "string" ? payload : JSON.stringify(payload);
      return {
        content: [{ type: "text", text }],
        details: payload,
        isError: !resp.ok || resp.is_error === true,
      };
    },
  }));

  const streamFn = (currentModel, transcriptContext, options) => {
    const stream = createAssistantMessageEventStream();
    (async () => {
      try {
        if (options?.signal?.aborted || rpc.aborted) {
          const abortedMsg = makeAssistantError(currentModel, "任务已取消，可手动重试", "aborted");
          stream.push({ type: "error", reason: "aborted", error: abortedMsg });
          stream.end();
          return;
        }
        if (modelCalls >= maxModelCalls) {
          limitError = "达到本次工具调用轮次上限，请缩小问题范围后重试";
          const errMsg = makeAssistantError(currentModel, limitError, "error");
          stream.push({ type: "error", reason: "error", error: errMsg });
          stream.end();
          return;
        }
        modelCalls += 1;
        const canonicalMessages = toCanonicalMessages(transcriptContext.messages, wireMap);
        const canonicalTools = toCanonicalTools(transcriptContext.messages);
        const resp = await rpc.request(
          "llm_request",
          {
            turn: modelCalls,
            messages: canonicalMessages,
            tools: canonicalTools,
          },
          options?.signal,
        );
        if (!resp.ok) {
          const errMsg = makeAssistantError(currentModel, resp.error || "模型请求失败", "error");
          stream.push({ type: "error", reason: "error", error: errMsg });
          stream.end();
          return;
        }
        const canonicalMsg = resp.message || {};
        const text = extractAssistantText(canonicalMsg);
        const toolCalls = parseToolCalls(canonicalMsg);
        if (toolCalls.length > maxToolCallsPerTurn) {
          limitError = "单轮工具调用过多，请缩小问题范围";
          const errMsg = makeAssistantError(currentModel, limitError, "error");
          stream.push({ type: "error", reason: "error", error: errMsg });
          stream.end();
          return;
        }
        const responseId = `study-turn-${modelCalls}`;
        if (canonicalMsg._wire) {
          wireMap.set(responseId, canonicalMsg._wire);
        }
        const contentBlocks = [];
        if (text.length > 0) {
          contentBlocks.push({ type: "text", text });
        }
        for (const tc of toolCalls) {
          contentBlocks.push(tc);
        }
        const stopReason = toolCalls.length > 0 ? "toolUse" : "stop";
        const assistantMessage = {
          role: "assistant",
          content: contentBlocks,
          api: currentModel.api,
          provider: currentModel.provider,
          model: currentModel.id,
          responseId,
          usage: EMPTY_USAGE,
          stopReason,
          timestamp: Date.now(),
        };
        stream.push({ type: "start", partial: { ...assistantMessage, content: [] } });
        stream.push({ type: "done", reason: stopReason, message: assistantMessage });
        stream.end();
      } catch (err) {
        const isAborted = options?.signal?.aborted || rpc.aborted;
        const message = isAborted
          ? "任务已取消，可手动重试"
          : err instanceof Error
            ? err.message
            : String(err);
        const errMsg = makeAssistantError(
          currentModel,
          message,
          isAborted ? "aborted" : "error",
        );
        stream.push({
          type: "error",
          reason: isAborted ? "aborted" : "error",
          error: errMsg,
        });
        stream.end();
      }
    })();
    return stream;
  };

  const agent = new Agent({
    initialState: {
      systemPrompt: String(startMsg.system_prompt || ""),
      model,
      tools,
      messages: toInitialPiMessages(startMsg.initial_messages, model),
    },
    streamFn,
    toolExecution: "sequential",
    beforeToolCall: async ({ assistantMessage }) => {
      const count = (assistantMessage.content || []).filter((c) => c.type === "toolCall").length;
      if (count > maxToolCallsPerTurn) {
        limitError = "单轮工具调用过多，请缩小问题范围";
        return {
          block: true,
          terminate: true,
          reason: limitError,
        };
      }
      return undefined;
    },
    finishTurn: async (turn) => {
      if (turn.toolResults.length > 0 && modelCalls >= maxModelCalls) {
        limitError = "达到本次工具调用轮次上限，请缩小问题范围后重试";
        return { action: "end" };
      }
      return undefined;
    },
    prepareNextTurn: async () => {
      if (pendingFrameMessages.length > 0) {
        const frames = pendingFrameMessages.splice(0, pendingFrameMessages.length);
        return { messages: frames };
      }
      return undefined;
    },
  });

  rpc.onAbort = () => {
    agent.abort();
  };

  agent.subscribe((event) => {
    if (
      event.type === "agent_start" ||
      event.type === "turn_start" ||
      event.type === "tool_execution_start" ||
      event.type === "tool_execution_end" ||
      event.type === "turn_end" ||
      event.type === "agent_end"
    ) {
      if (lifecycleEvents.length < 64) {
        lifecycleEvents.push(event.type);
      }
    }
    if (event.type === "tool_execution_end") {
      toolExecutionCount += 1;
    }
    if (event.type === "turn_end" && event.message && event.message.role === "assistant") {
      lastAssistantFromRun = event.message;
    }
  });

  await agent.prompt(String(startMsg.prompt || ""));
  await agent.waitForIdle();

  const meta = {
    engine: "pi",
    package: PI_PACKAGE,
    version: PI_VERSION,
    turns: modelCalls,
    tool_calls: toolExecutionCount,
    events: lifecycleEvents,
  };

  if (limitError) {
    send({ type: "error", error: limitError, meta });
    return;
  }

  const finalAssistant = lastAssistantFromRun;

  if (!finalAssistant) {
    send({
      type: "error",
      error: "模型未返回文字内容，请检查模型配置后重试",
      meta,
    });
    return;
  }

  if (finalAssistant.stopReason === "aborted" || rpc.aborted) {
    send({
      type: "error",
      error: finalAssistant.errorMessage || "任务已取消，可手动重试",
      aborted: true,
      meta,
    });
    return;
  }

  if (finalAssistant.stopReason === "error") {
    send({
      type: "error",
      error: finalAssistant.errorMessage || "模型请求失败",
      meta,
    });
    return;
  }

  const text = (finalAssistant.content || [])
    .filter((b) => b && b.type === "text" && typeof b.text === "string")
    .map((b) => b.text)
    .join("\n");

  if (!text.trim()) {
    send({
      type: "error",
      error: "模型未返回文字内容，请检查模型配置后重试",
      meta,
    });
    return;
  }

  send({ type: "done", text, meta });
}

const rpc = new RpcBridge();
let started = false;

const rl = readline.createInterface({
  input: process.stdin,
  crlfDelay: Infinity,
});

rl.on("line", (line) => {
  const trimmed = line.trim();
  if (!trimmed) return;
  let msg;
  try {
    msg = JSON.parse(trimmed);
  } catch (err) {
    send({
      type: "error",
      error: `Pi worker 收到无效 JSON：${err instanceof Error ? err.message : String(err)}`,
    });
    process.exitCode = 1;
    rl.close();
    return;
  }
  if (msg.type === "start") {
    if (started) return;
    started = true;
    runSession(msg, rpc)
      .catch((err) => {
        send({
          type: "error",
          error: err instanceof Error ? err.message : String(err),
        });
        process.exitCode = 1;
      })
      .finally(() => {
        rl.close();
      });
    return;
  }
  rpc.handleMessage(msg);
});

rl.on("close", () => {
  rpc.failAll("Pi worker 输入通道已关闭");
});
