import { homedir } from "node:os";
import * as path from "node:path";
import { Plugin } from "@opencode/plugin";
import { SubprocessEngineClient } from "./engine-client.ts";
import { createPostTurnCoordinator } from "./post-turn.ts";
import { generateDeterministicTitle } from "./title.ts";
import type {
  DiagnosticRecord,
  EngineClient,
  EngineSnapshot,
  OpenCodePluginContext,
  PeerContextPluginConfig,
  PluginLogger,
  SessionRequestMessage,
} from "./types.ts";

interface SessionCacheEntry {
  turnKey: string;
  epoch: number;
  staticContext: string;
  dynamicContext: string;
  snapshot: EngineSnapshot;
}

const DYNAMIC_TAG_START = "<peer_context_turn>";
const DYNAMIC_TAG_END = "</peer_context_turn>";
const DYNAMIC_TAG_RE = /<peer_context_turn>[\s\S]*?<\/peer_context_turn>/g;

interface UserTurn {
  id: string;
  prompt: string;
}

export interface PeerContextPluginHandle {
  register(ctx: OpenCodePluginContext): Promise<void>;
  invalidateSession(sessionId: string): void;
  getDiagnostics(sessionId?: string): DiagnosticRecord[];
  close(): void;
}

const consoleLogger: PluginLogger = {
  info: (message, meta) => console.info(message, meta ?? {}),
  warn: (message, meta) => console.warn(message, meta ?? {}),
  error: (message, meta) => console.error(message, meta ?? {}),
};

function matchesAgentList(agentName: string, agents?: string[], singleAgent?: string): boolean {
  if (Array.isArray(agents) && agents.length > 0) {
    return agents.includes("*") || agents.includes(agentName);
  }
  if (singleAgent) {
    return singleAgent === "*" || agentName === singleAgent;
  }
  return true;
}

function messageText(message: SessionRequestMessage): string {
  const candidate = message as any;
  if (typeof candidate.content === "string") {
    return candidate.content.replace(DYNAMIC_TAG_RE, "").trim();
  }
  const parts = candidate.parts ?? candidate.content;
  if (!Array.isArray(parts)) return "";
  return parts
    .map((part: any) => typeof part === "string" ? part : typeof part?.text === "string" ? part.text : "")
    .filter((text: string) => Boolean(text) && !text.includes(DYNAMIC_TAG_START))
    .join("\n")
    .trim();
}

function splitCompiledContext(snapshot: EngineSnapshot): { staticContext: string; dynamicContext: string } {
  if (snapshot.static_context_text !== undefined || snapshot.dynamic_context_text !== undefined) {
    return {
      staticContext: snapshot.static_context_text ?? "",
      dynamicContext: snapshot.dynamic_context_text ?? "",
    };
  }
  return {
    staticContext: snapshot.compiled_context_text ?? "",
    dynamicContext: "",
  };
}

function injectCompiledContext(event: any, staticContext: string, dynamicContext: string): void {
  if (staticContext) {
    if (!event.system.some((part: any) => part?.type === "text" && part?.text === staticContext)) {
      event.system.push({ type: "text", text: staticContext });
    }
  }
  if (!dynamicContext) return;

  const wrapped = `${DYNAMIC_TAG_START}\n${dynamicContext}\n${DYNAMIC_TAG_END}`;
  const messages = Array.isArray(event.messages) ? event.messages : [];
  for (let i = messages.length - 1; i >= 0; i--) {
    const msg = messages[i] as any;
    const role = msg?.role ?? msg?.info?.role;
    if (role !== "user") continue;

    if (Array.isArray(msg.content)) {
      if (!msg.content.some((part: any) => part?.type === "text" && typeof part?.text === "string" && part.text.includes(DYNAMIC_TAG_START))) {
        msg.content.push({ type: "text", text: wrapped });
      }
      return;
    }
    if (Array.isArray(msg.parts)) {
      if (!msg.parts.some((part: any) => part?.type === "text" && typeof part?.text === "string" && part.text.includes(DYNAMIC_TAG_START))) {
        msg.parts.push({ type: "text", text: wrapped });
      }
      return;
    }
    if (typeof msg.content === "string") {
      if (!msg.content.includes(DYNAMIC_TAG_START)) {
        msg.content = `${msg.content}\n\n${wrapped}`;
      }
      return;
    }
  }

  if (!event.system.some((part: any) => part?.type === "text" && part?.text === dynamicContext)) {
    event.system.push({ type: "text", text: dynamicContext });
  }
}

function recentUserTurn(messages: SessionRequestMessage[]): UserTurn | null {
  const prompts: string[] = [];
  let latest: { id: string; text: string } | null = null;
  for (let i = messages.length - 1; i >= 0; i--) {
    const message = messages[i] as any;
    const role = message?.role ?? message?.info?.role;
    if (role !== "user") continue;
    const text = messageText(message).trim();
    if (!text) continue;
    if (!latest) {
      latest = {
        id: String(message.id ?? message.info?.id ?? `user-${i}`),
        text,
      };
    }
    prompts.unshift(text);
    if (prompts.length === 2) break;
  }
  return latest ? { id: latest.id, prompt: prompts.join("\n") } : null;
}

function originalTitlePrompt(messages: SessionRequestMessage[]): string | null {
  const turn = recentUserTurn(messages);
  if (!turn) return null;
  if (turn.prompt.startsWith("Here is the first message of the conversation:")) {
    const match = turn.prompt.match(/<message>([\s\S]*?)<\/message>/);
    if (match?.[1]) return match[1].trim();
  }
  return turn.prompt;
}

export function createPeerContextPlugin(
  config: PeerContextPluginConfig,
  clientOverride?: EngineClient,
): PeerContextPluginHandle {
  const client = clientOverride ?? new SubprocessEngineClient(config);
  const postTurnClient = config.postTurn ?? ("postTurn" in client ? (client as EngineClient).postTurn : undefined);
  const postTurnCoordinator = createPostTurnCoordinator({
    ...config,
    postTurn: config.enablePostTurn ? postTurnClient : undefined,
  });
  const failClosed = config.failClosed ?? true;
  const maxTitleLength = config.maxTitleLength ?? 56;
  const logger = config.logger ?? consoleLogger;
  const sessionCache = new Map<string, SessionCacheEntry>();
  const sessionEpochs = new Map<string, number>();
  const diagnostics: DiagnosticRecord[] = [];

  function recordDiagnostic(entry: DiagnosticRecord): void {
    diagnostics.push(entry);
    if (diagnostics.length > 200) diagnostics.shift();
  }

  function invalidateSession(sessionId: string): void {
    sessionCache.delete(sessionId);
    sessionEpochs.set(sessionId, (sessionEpochs.get(sessionId) ?? 0) + 1);
  }

  async function register(ctx: OpenCodePluginContext): Promise<void> {
    await ctx.session.hook("context", async (event) => {
      const agentName = String(event.agent ?? "");
      if (!matchesAgentList(agentName, config.agents, config.agent)) return;
      const turn = recentUserTurn(event.messages);
      if (!turn) return;

      const sessionId = String(event.sessionID);
      if (
        config.postTurnAgents === undefined ||
        config.postTurnAgents.includes("*") ||
        config.postTurnAgents.includes(agentName)
      ) {
        postTurnCoordinator.notePeerSession(sessionId);
      }
      const epoch = sessionEpochs.get(sessionId) ?? 0;
      const turnKey = `${turn.id}::${turn.prompt}`;
      const cached = sessionCache.get(sessionId);
      if (cached && cached.epoch === epoch && cached.turnKey === turnKey) {
        injectCompiledContext(event, cached.staticContext, cached.dynamicContext);
        recordDiagnostic({
          timestamp: new Date().toISOString(),
          sessionId,
          turnId: turn.id,
          status: "cached",
          snapshotId: cached.snapshot.snapshot_id,
          selectedCount: cached.snapshot.selected_records.length,
          totalTokens: cached.snapshot.total_tokens,
        });
        return;
      }

      if (client.sync) {
        const syncResult = await client.sync(sessionId);
        if (!syncResult.ok) {
          const error = syncResult.error ?? "Memory synchronization failed";
          logger.error("peer-context fail-closed error", {
            sessionId,
            turnId: turn.id,
            error,
            errorType: syncResult.error_type ?? "GitSyncError",
            failClosed,
          });
          recordDiagnostic({
            timestamp: new Date().toISOString(),
            sessionId,
            turnId: turn.id,
            status: "fail_closed_error",
            error,
          });
          return;
        }
      }

      const response = await client.assemble({
        sessionId,
        turnId: turn.id,
        prompt: turn.prompt,
        totalBudget: config.totalBudget,
      });

      if (!response.ok || !response.snapshot) {
        const error = response.error ?? "Private store assembly failed";
        logger.error("peer-context fail-closed error", {
          sessionId,
          turnId: turn.id,
          error,
          errorType: response.error_type ?? "EngineError",
          failClosed,
        });
        recordDiagnostic({
          timestamp: new Date().toISOString(),
          sessionId,
          turnId: turn.id,
          status: "fail_closed_error",
          error,
        });
        return;
      }

      const { staticContext, dynamicContext } = splitCompiledContext(response.snapshot);
      sessionCache.set(sessionId, {
        turnKey,
        epoch,
        staticContext,
        dynamicContext,
        snapshot: response.snapshot,
      });
      injectCompiledContext(event, staticContext, dynamicContext);
      recordDiagnostic({
        timestamp: new Date().toISOString(),
        sessionId,
        turnId: turn.id,
        status: "ok",
        snapshotId: response.snapshot.snapshot_id,
        selectedCount: response.snapshot.selected_records.length,
        totalTokens: response.snapshot.total_tokens,
      });
      logger.info("peer-context assembled", {
        sessionId,
        turnId: turn.id,
        snapshotId: response.snapshot.snapshot_id,
        totalTokens: response.snapshot.total_tokens,
      });
    });

    await ctx.session.hook("title", (event) => {
      const prompt = originalTitlePrompt(event.messages);
      if (prompt) event.result = generateDeterministicTitle(prompt, maxTitleLength);
    });

    await postTurnCoordinator.register(ctx);
  }

  return {
    register,
    invalidateSession,
    getDiagnostics(sessionId?: string): DiagnosticRecord[] {
      return sessionId ? diagnostics.filter((entry) => entry.sessionId === sessionId) : [...diagnostics];
    },
    close(): void {
      postTurnCoordinator.close();
    },
  };
}

export function resolvePeerContextConfig(options: Record<string, any>): PeerContextPluginConfig {
  const home = homedir();
  const runtimeRoot = options.runtimeRoot ?? path.join(home, "peer-mind-work-edition", "runtime");
  return {
    memoryDir: options.memoryDir ?? path.join(home, "peer-mind"),
    indexDb: options.indexDb ?? path.join(runtimeRoot, ".cache", "peer-mind.sqlite"),
    referenceDir: options.referenceDir,
    pythonBin: options.pythonBin ?? path.join(runtimeRoot, ".venv", "bin", "python"),
    pythonPath: options.pythonPath ?? runtimeRoot,
    totalBudget: options.totalBudget ?? 6000,
    fixedCoreBudget: options.fixedCoreBudget ?? 2000,
    retrievedMemoriesBudget: options.retrievedMemoriesBudget ?? 2500,
    referenceCardsBudget: options.referenceCardsBudget ?? 350,
    maxRetrievedRecords: options.maxRetrievedRecords ?? 12,
    timeoutMs: options.timeoutMs ?? 8000,
    failClosed: options.failClosed ?? true,
    maxTitleLength: options.maxTitleLength ?? 56,
    agent: options.agent ?? "peer",
    agents: options.agents,
    postTurnAgents: options.postTurnAgents,
    syncGit: options.syncGit ?? true,
    enablePostTurn: options.enablePostTurn ?? false,
    gitRemote: options.gitRemote,
    gitAuthorName: options.gitAuthorName ?? process.env.PEERMIND_GIT_AUTHOR_NAME ?? "",
    gitAuthorEmail: options.gitAuthorEmail ?? process.env.PEERMIND_GIT_AUTHOR_EMAIL ?? "",
    extractorBaseUrl: options.extractorBaseUrl ?? "https://api.githubcopilot.com",
    extractorModel: options.extractorModel ?? "gpt-6-luna",
    extractorApiKeyEnv: options.extractorApiKeyEnv ?? "GITHUB_COPILOT_TOKEN",
    postTurnTimeoutMs: options.postTurnTimeoutMs ?? 90000,
  };
}

export default Plugin.define({
  id: "peer-context",
  async setup(ctx) {
    const plugin = createPeerContextPlugin(resolvePeerContextConfig(ctx.options));
    await plugin.register(ctx);
    return () => plugin.close();
  },
});

export { generateDeterministicTitle } from "./title.ts";
export { SubprocessEngineClient } from "./engine-client.ts";
export type * from "./types.ts";
