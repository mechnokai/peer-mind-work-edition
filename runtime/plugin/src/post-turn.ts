import type {
  EnginePostTurnResponse,
  OpenCodePluginContext,
  PeerContextPluginConfig,
  PluginLogger,
  SessionRequestMessage,
} from "./types.ts";

interface PostTurnCoordinator {
  notePeerSession(sessionId: string): void;
  register(ctx: OpenCodePluginContext): Promise<void>;
  processSession(sessionId: string): Promise<void>;
  close(): void;
}

function textFromMessage(message: SessionRequestMessage): string {
  const candidate = message as any;
  if (typeof candidate.text === "string") return candidate.text.trim();
  if (typeof candidate.content === "string") return candidate.content.trim();
  const parts = candidate.parts ?? candidate.content;
  if (!Array.isArray(parts)) return "";
  return parts
    .filter((part: any) => (part?.type ?? "text") === "text")
    .map((part: any) => typeof part === "string" ? part : typeof part?.text === "string" ? part.text : "")
    .filter(Boolean)
    .join("\n")
    .trim();
}

function messageRole(message: SessionRequestMessage): string {
  const candidate = message as any;
  return String(candidate?.role ?? candidate?.info?.role ?? candidate?.type ?? candidate?.info?.type ?? "");
}

function messageId(message: SessionRequestMessage, index: number): string {
  const candidate = message as any;
  return String(candidate?.id ?? candidate?.info?.id ?? `message-${index}`);
}

function eventSessionId(event: any): string {
  return String(event?.sessionID ?? event?.properties?.sessionID ?? event?.data?.sessionID ?? "");
}

const consoleLogger: PluginLogger = {
  info: (message, meta) => console.info(message, meta ?? {}),
  warn: (message, meta) => console.warn(message, meta ?? {}),
  error: (message, meta) => console.error(message, meta ?? {}),
};

export function createPostTurnCoordinator(
  config: PeerContextPluginConfig,
): PostTurnCoordinator {
  const logger = config.logger ?? consoleLogger;
  const peerSessions = new Set<string>();
  const queues = new Map<string, Promise<void>>();
  const abortController = new AbortController();

  async function processOnce(ctx: OpenCodePluginContext, sessionId: string): Promise<void> {
    const rawInfo = await ctx.session.get({ sessionID: sessionId });
    const info = (rawInfo as any)?.data ?? rawInfo;
    if (info?.parentID) {
      logger.info("peer-context post-turn skip subagent", { sessionId });
      return;
    }

    const messages = (await ctx.session.context({ sessionID: sessionId })) as unknown as SessionRequestMessage[];
    let assistantIndex = -1;
    let assistantText = "";
    let assistantId = "";
    for (let i = messages.length - 1; i >= 0; i--) {
      if (messageRole(messages[i]) !== "assistant") continue;
      const text = textFromMessage(messages[i]);
      if (!text) continue;
      assistantIndex = i;
      assistantText = text;
      assistantId = messageId(messages[i], i);
      break;
    }
    if (assistantIndex < 0) return;

    const processed = await ctx.storage.get(`post-turn/${sessionId}`) as any;
    if (processed?.assistantId === assistantId) return;

    let userText = "";
    for (let i = assistantIndex - 1; i >= 0; i--) {
      if (messageRole(messages[i]) !== "user") continue;
      userText = textFromMessage(messages[i]);
      if (userText) break;
    }
    if (!userText) return;

    const response = await config.postTurn!.process({
      sessionId,
      turnId: assistantId,
      userPrompt: userText,
      assistantResponse: assistantText,
    }) as EnginePostTurnResponse;
    if (!response.ok) {
      logger.error("peer-context post-turn extraction failed", {
        sessionId,
        turnId: assistantId,
        error: response.error ?? "Unknown post-turn error",
        errorType: response.error_type ?? "PostTurnError",
      });
      return;
    }

    await ctx.storage.set(`post-turn/${sessionId}`, {
      assistantId,
      candidateCount: response.candidate_count ?? 0,
      writeCount: response.write_count ?? 0,
      processedAt: new Date().toISOString(),
    });
    logger.info("peer-context post-turn processed", {
      sessionId,
      turnId: assistantId,
      candidateCount: response.candidate_count ?? 0,
      writeCount: response.write_count ?? 0,
    });
  }

  async function processSession(sessionId: string): Promise<void> {
    if (!config.postTurn || !peerSessions.has(sessionId)) return;
    const previous = queues.get(sessionId) ?? Promise.resolve();
    const run = previous.catch(() => undefined).then(() => processOnce(ctxForRun, sessionId));
    queues.set(sessionId, run);
    try {
      await run;
    } finally {
      if (queues.get(sessionId) === run) queues.delete(sessionId);
    }
  }

  let ctxForRun: OpenCodePluginContext;

  async function register(ctx: OpenCodePluginContext): Promise<void> {
    if (!config.postTurn) return;
    ctxForRun = ctx;
    void (async () => {
      try {
        for await (const event of ctx.event.subscribe({ signal: abortController.signal })) {
          const type = String((event as any)?.type ?? "");
          if (type !== "session.idle" && type !== "session.execution.succeeded" && !type.endsWith(".idle")) continue;
          const sessionId = eventSessionId(event);
          if (sessionId) await processSession(sessionId);
        }
      } catch (error) {
        if (!abortController.signal.aborted) {
          logger.error("peer-context post-turn event watcher stopped", { error: String(error) });
        }
      }
    })();
  }

  return {
    notePeerSession(sessionId: string): void {
      peerSessions.add(sessionId);
    },
    register,
    processSession,
    close(): void {
      abortController.abort();
      peerSessions.clear();
      queues.clear();
    },
  };
}
