import test from "node:test";
import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { fileURLToPath } from "node:url";
import {
  createPeerContextPlugin,
  resolvePeerContextConfig,
} from "../src/index.ts";
import { createPostTurnCoordinator } from "../src/post-turn.ts";
import type {
  EngineAssembleResponse,
  EngineClient,
  OpenCodePluginContext,
  PeerContextPluginConfig,
  PluginLogger,
} from "../src/types.ts";

const TEST_DIR = path.dirname(fileURLToPath(import.meta.url));
const PROJECT_ROOT = path.resolve(TEST_DIR, "../..");
const FIXTURES_MEMORY = path.join(PROJECT_ROOT, "fixtures", "memory");
const FIXTURES_REFERENCE = path.join(PROJECT_ROOT, "fixtures", "reference");

function createHarness() {
  const handlers = new Map<string, (event: any) => any>();
  const logs: Array<{ level: string; message: string; meta?: Record<string, unknown> }> = [];
  const storage = new Map<string, any>();
  const messagesBySession = new Map<string, any[]>();
  const infoBySession = new Map<string, any>();
  const logger: PluginLogger = {
    info: (message, meta) => logs.push({ level: "info", message, meta }),
    warn: (message, meta) => logs.push({ level: "warn", message, meta }),
    error: (message, meta) => logs.push({ level: "error", message, meta }),
  };
  const ctx = {
    session: {
      hook: async (name: string, handler: (event: any) => any) => {
        handlers.set(name, handler);
        return { dispose: async () => undefined };
      },
      get: async ({ sessionID }: { sessionID: string }) => infoBySession.get(sessionID) ?? { id: sessionID, parentID: null },
      context: async ({ sessionID }: { sessionID: string }) => messagesBySession.get(sessionID) ?? [],
    },
    storage: {
      get: async (key: string) => storage.get(key),
      set: async (key: string, value: any) => { storage.set(key, value); },
    },
    event: {
      subscribe: async function* () {
        // No events by default. Tests call processSession directly after marking a Peer session.
      },
    },
  } as unknown as OpenCodePluginContext;
  return {
    ctx,
    logs,
    logger,
    storage,
    setMessages: (sessionID: string, messages: any[]) => messagesBySession.set(sessionID, messages),
    setInfo: (sessionID: string, info: any) => infoBySession.set(sessionID, info),
    getContextHook: () => handlers.get("context")!,
    getTitleHook: () => handlers.get("title")!,
  };
}

function userMessage(id: string, text: string): any {
  return { id, role: "user", content: text };
}

function contextEvent(sessionID: string, messages: any[]): any {
  return {
    sessionID,
    agent: "peer",
    model: { providerID: "local-vllm", id: "inkling2" },
    system: [{ type: "text", text: "base" }],
    messages,
    options: {},
    tools: {},
  };
}

function titleEvent(sessionID: string, messages: any[]): any {
  return {
    sessionID,
    model: { providerID: "local-vllm", id: "inkling2" },
    system: [],
    messages,
    options: {},
  };
}

function baseConfig(overrides: Partial<PeerContextPluginConfig> = {}): PeerContextPluginConfig {
  const venvPython = path.join(PROJECT_ROOT, ".venv", "bin", "python");
  return {
    memoryDir: FIXTURES_MEMORY,
    referenceDir: FIXTURES_REFERENCE,
    indexDb: ":memory:",
    pythonBin: fs.existsSync(venvPython) ? venvPython : "python3",
    pythonPath: PROJECT_ROOT,
    agent: "peer",
    ...overrides,
  };
}

function fakeSnapshot(text = "compiled"): any {
  return {
    snapshot_id: "snap-1",
    session_id: "s-1",
    turn_id: "turn-1",
    total_budget: 2400,
    total_tokens: 10,
    section_tokens: {},
    selected_records: [],
    excluded_records: [],
    gate_decisions: [],
    compiled_context_text: text,
    prefill_used: false,
  };
}

test("title hook sets event.result without inference", async () => {
  const harness = createHarness();
  const plugin = createPeerContextPlugin(baseConfig({ logger: harness.logger }));
  await plugin.register(harness.ctx);
  const event = titleEvent("s-title", [userMessage("turn-1", "hey, can we talk about memory budgets?")]);
  await harness.getTitleHook()(event);
  assert.equal(event.result, "Memory budgets");
});

test("title hook unwraps the live OpenCode synthetic title prompt", async () => {
  const harness = createHarness();
  const plugin = createPeerContextPlugin(baseConfig({ logger: harness.logger }));
  await plugin.register(harness.ctx);
  const wrapped = "Here is the first message of the conversation:\n\n<message>\nCan we talk about memory budgets?\n</message>\n\nReply with only the title.";
  const event = titleEvent("s-title-wrapped", [userMessage("turn-1", wrapped)]);
  await harness.getTitleHook()(event);
  assert.equal(event.result, "Memory budgets");
});

test("context hook caches duplicate/tool-continuation turns and injects into event.system", async () => {
  const harness = createHarness();
  let calls = 0;
  let syncs = 0;
  const client: EngineClient = {
    async sync() {
      syncs += 1;
      return { ok: true };
    },
    async assemble() {
      calls += 1;
      return { ok: true, snapshot: fakeSnapshot() } satisfies EngineAssembleResponse;
    },
  };
  const plugin = createPeerContextPlugin(baseConfig({ logger: harness.logger }), client);
  await plugin.register(harness.ctx);
  const contextHook = harness.getContextHook();
  const first = contextEvent("s-1", [userMessage("turn-1", "hello")]);
  await contextHook(first);
  assert.equal(first.system[1].text, "compiled");
  const continuation = contextEvent("s-1", [userMessage("turn-1", "hello")]);
  await contextHook(continuation);
  assert.equal(calls, 1);
  assert.equal(syncs, 1);
  assert.equal(continuation.system[1].text, "compiled");
  assert.equal(plugin.getDiagnostics("s-1").at(-1)?.status, "cached");
});

test("git sync failure blocks assembly and private injection", async () => {
  const harness = createHarness();
  let calls = 0;
  const client: EngineClient = {
    async sync() {
      return { ok: false, error: "pull conflict", error_type: "GitSyncError" };
    },
    async assemble() {
      calls += 1;
      return { ok: true, snapshot: fakeSnapshot() };
    },
  };
  const plugin = createPeerContextPlugin(baseConfig({ logger: harness.logger }), client);
  await plugin.register(harness.ctx);
  const event = contextEvent("s-sync-err", [userMessage("turn-sync-err", "hello")]);
  await harness.getContextHook()(event);
  assert.deepEqual(event.system, [{ type: "text", text: "base" }]);
  assert.equal(calls, 0);
  assert.equal(plugin.getDiagnostics("s-sync-err")[0].status, "fail_closed_error");
});

test("fail-closed behavior leaves private memory out of event.system and logs visibly", async () => {
  const harness = createHarness();
  const client: EngineClient = {
    async assemble() {
      return { ok: false, error: "private store unavailable", error_type: "StoreError" };
    },
  };
  const plugin = createPeerContextPlugin(baseConfig({ logger: harness.logger }), client);
  await plugin.register(harness.ctx);
  const event = contextEvent("s-err", [userMessage("turn-err", "hello")]);
  await harness.getContextHook()(event);
  assert.deepEqual(event.system, [{ type: "text", text: "base" }]);
  assert.equal(harness.logs.some((entry) => entry.level === "error" && entry.message.includes("fail-closed")), true);
  assert.equal(plugin.getDiagnostics("s-err")[0].status, "fail_closed_error");
});

test("end-to-end real V2 event integration with Python engine CLI", async () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "peermind-plugin-e2e-"));
  const indexDb = path.join(tmpDir, "plugin-e2e.sqlite");
  try {
    const harness = createHarness();
    const plugin = createPeerContextPlugin(baseConfig({
      indexDb,
      logger: harness.logger,
      timeoutMs: 8000,
    }));
    await plugin.register(harness.ctx);
    const contextHook = harness.getContextHook();

    const t1 = contextEvent("e2e-sess", [userMessage("turn-1", "Which deployment strategy did I choose for Project Falcon?")]);
    await contextHook(t1);
    const sys1 = t1.system.map((part: any) => part.text).join("\n");
    const msg1 = String(t1.messages[0].content);
    assert.match(sys1, /\[core: Working Style/);
    assert.doesNotMatch(sys1, /## Session Working State/);
    assert.match(msg1, /<peer_context_turn>/);
    assert.match(msg1, /\[decisions: Use Green Deployments for Falcon/);
    assert.doesNotMatch(msg1, /\[decisions: Use Blue Deployments for Falcon/);

    const t3 = contextEvent("e2e-sess", [
      userMessage("turn-1", "Which deployment strategy did I choose for Project Falcon?"),
      userMessage("turn-3", "Can we talk about my reflective writing notebook?"),
    ]);
    await contextHook(t3);
    const sys3 = t3.system.map((part: any) => part.text).join("\n");
    const msg3 = String(t3.messages[1].content);
    assert.equal(sys3, sys1);
    assert.match(msg3, /Private Journal Topic/);

    const t4 = contextEvent("e2e-sess", [
      userMessage("turn-3", "Can we talk about my reflective writing notebook?"),
      userMessage("turn-4", "Why does that matter to me?"),
    ]);
    await contextHook(t4);
    const sys4 = t4.system.map((part: any) => part.text).join("\n");
    const msg4 = String(t4.messages[1].content);
    assert.equal(sys4, sys1);
    assert.match(msg4, /Private Journal Topic/);
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test("split static and dynamic context keeps event.system identical across turns and attaches dynamic block to array user parts", async () => {
  const harness = createHarness();
  let turnNum = 0;
  const client: EngineClient = {
    async assemble(params) {
      turnNum += 1;
      return {
        ok: true,
        snapshot: {
          ...fakeSnapshot(`## Fixed Core Context\nidentity\n\n## Session Working State\nturn ${turnNum}`),
          turn_id: params.turnId,
          static_context_text: "## Fixed Core Context\nidentity",
          dynamic_context_text: `## Session Working State\nturn ${turnNum}`,
        },
      };
    },
  };
  const plugin = createPeerContextPlugin(baseConfig({ logger: harness.logger }), client);
  await plugin.register(harness.ctx);
  const contextHook = harness.getContextHook();

  const ev1 = contextEvent("s-split", [
    { id: "t1", role: "user", content: [{ type: "text", text: "first turn" }] },
  ]);
  await contextHook(ev1);

  const ev2 = contextEvent("s-split", [
    { id: "t1", role: "user", content: [{ type: "text", text: "first turn" }] },
    { id: "a1", role: "assistant", content: [{ type: "text", text: "reply" }] },
    { id: "t2", role: "user", content: [{ type: "text", text: "second turn" }] },
  ]);
  await contextHook(ev2);

  assert.deepEqual(ev1.system, ev2.system);
  assert.equal(ev2.messages[0].content.length, 1);
  assert.equal(ev2.messages[2].content.length, 2);
  assert.match(ev2.messages[2].content[1].text, /turn 2/);
});

test("ephemeral production index fails closed without spawning a process", async () => {
  const { SubprocessEngineClient } = await import("../src/engine-client.ts");
  const client = new SubprocessEngineClient(baseConfig({ indexDb: ":memory:" }));
  const result = await client.assemble({ sessionId: "s", turnId: "t", prompt: "hello" });
  assert.equal(result.ok, false);
  assert.equal(result.error_type, "ConfigurationError");
});

test("post-turn coordinator deduplicates assistant messages and skips subagents", async () => {
  const harness = createHarness();
  let calls = 0;
  const coordinator = createPostTurnCoordinator(baseConfig({
    logger: harness.logger,
    postTurn: {
      process: async () => {
        calls += 1;
        return { ok: true, candidate_count: 0, write_count: 0 };
      },
    },
  }));
  await coordinator.register(harness.ctx);
  harness.setMessages("s-post", [
    { id: "u-1", type: "user", text: "remember this durable fact" },
    { id: "a-1", type: "assistant", content: "durable fact acknowledged" },
  ]);
  coordinator.notePeerSession("s-post");
  await coordinator.processSession("s-post");
  await coordinator.processSession("s-post");
  assert.equal(calls, 1);
  assert.equal(harness.storage.get("post-turn/s-post").assistantId, "a-1");

  harness.setInfo("s-child", { id: "s-child", parentID: "s-parent" });
  harness.setMessages("s-child", [
    userMessage("u-2", "child fact"),
    { id: "a-2", role: "assistant", content: "child response" },
  ]);
  coordinator.notePeerSession("s-child");
  await coordinator.processSession("s-child");
  assert.equal(calls, 1);
  coordinator.close();
});

test("post-turn failure is retryable and success advances the cursor", async () => {
  const harness = createHarness();
  let calls = 0;
  const coordinator = createPostTurnCoordinator(baseConfig({
    logger: harness.logger,
    postTurn: {
      process: async () => {
        calls += 1;
        if (calls === 1) return { ok: false, error: "worker unavailable", error_type: "TimeoutError" };
        return { ok: true, candidate_count: 1, write_count: 1 };
      },
    },
  }));
  await coordinator.register(harness.ctx);
  harness.setMessages("s-retry", [
    userMessage("u-1", "new durable decision"),
    { id: "a-1", role: "assistant", content: "decision recorded" },
  ]);
  coordinator.notePeerSession("s-retry");
  await coordinator.processSession("s-retry");
  assert.equal(harness.storage.has("post-turn/s-retry"), false);
  await coordinator.processSession("s-retry");
  assert.equal(calls, 2);
  assert.equal(harness.storage.get("post-turn/s-retry").writeCount, 1);
  coordinator.close();
});

test("production config always uses a persistent index and scoped default paths", () => {
  const config = resolvePeerContextConfig({ runtimeRoot: "/runtime" });
  assert.equal(config.memoryDir.endsWith("/peer-mind"), true);
  assert.equal(config.indexDb, "/runtime/.cache/peer-mind.sqlite");
  assert.notEqual(config.indexDb, ":memory:");
  assert.equal(config.agent, "peer");
});

test("agents array and wildcard matching controls context hook activation and config passthrough", async () => {
  const resolved = resolvePeerContextConfig({
    runtimeRoot: "/runtime",
    agents: ["peer", "analyst"],
    postTurnAgents: ["peer"],
  });
  assert.deepEqual(resolved.agents, ["peer", "analyst"]);
  assert.deepEqual(resolved.postTurnAgents, ["peer"]);
  assert.equal(resolved.agent, "peer");

  const harness = createHarness();
  let assembleCalls = 0;
  const client: EngineClient = {
    async assemble(params) {
      assembleCalls += 1;
      return { ok: true, snapshot: fakeSnapshot(`compiled:${params.sessionId}`) };
    },
  };
  const plugin = createPeerContextPlugin(
    baseConfig({ agents: ["peer", "analyst"], logger: harness.logger }),
    client,
  );
  await plugin.register(harness.ctx);
  const contextHook = harness.getContextHook();

  const evPeer = { ...contextEvent("s-peer", [userMessage("u1", "hello")]), agent: "peer" };
  await contextHook(evPeer);
  assert.equal(assembleCalls, 1);
  assert.equal(evPeer.system.length, 2);

  const evAnalyst = { ...contextEvent("s-analyst", [userMessage("u2", "hello")]), agent: "analyst" };
  await contextHook(evAnalyst);
  assert.equal(assembleCalls, 2);
  assert.equal(evAnalyst.system.length, 2);

  const evOther = { ...contextEvent("s-other", [userMessage("u3", "hello")]), agent: "other" };
  await contextHook(evOther);
  assert.equal(assembleCalls, 2);
  assert.equal(evOther.system.length, 1);

  const wildcardHarness = createHarness();
  let wildcardCalls = 0;
  const wildcardPlugin = createPeerContextPlugin(
    baseConfig({ agents: ["*"], logger: wildcardHarness.logger }),
    {
      async assemble(params) {
        wildcardCalls += 1;
        return { ok: true, snapshot: fakeSnapshot(`wild:${params.sessionId}`) };
      },
    },
  );
  await wildcardPlugin.register(wildcardHarness.ctx);
  const evAny = { ...contextEvent("s-wild", [userMessage("u4", "hi")]), agent: "arbitrary-agent" };
  await wildcardHarness.getContextHook()(evAny);
  assert.equal(wildcardCalls, 1);
  assert.equal(evAny.system.length, 2);
});

test("postTurnAgents filters which matched agents trigger post-turn session tracking", async () => {
  const harness = createHarness();
  const postTurnSessions: string[] = [];
  const events: Array<{ type: string; sessionID: string }> = [];
  let releaseSubscribe!: () => void;
  const subscribeReady = new Promise<void>((resolve) => {
    releaseSubscribe = resolve;
  });

  const ctx = {
    ...harness.ctx,
    event: {
      subscribe: async function* () {
        await subscribeReady;
        for (const ev of events) {
          yield ev;
        }
      },
    },
  } as unknown as OpenCodePluginContext;

  const client: EngineClient = {
    async assemble(params) {
      return { ok: true, snapshot: fakeSnapshot(`ctx:${params.sessionId}`) };
    },
  };
  const plugin = createPeerContextPlugin(
    baseConfig({
      agents: ["peer", "helper"],
      postTurnAgents: ["peer"],
      enablePostTurn: true,
      logger: harness.logger,
      postTurn: {
        process: async ({ sessionId }) => {
          postTurnSessions.push(sessionId);
          return { ok: true, candidate_count: 0, write_count: 0 };
        },
      },
    }),
    client,
  );

  harness.setMessages("s-peer", [
    userMessage("u1", "remember decision"),
    { id: "a1", role: "assistant", content: "noted" },
  ]);
  harness.setMessages("s-helper", [
    userMessage("u2", "helper task"),
    { id: "a2", role: "assistant", content: "done" },
  ]);

  await plugin.register(ctx);
  const contextHook = harness.getContextHook();
  await contextHook({ ...contextEvent("s-peer", [userMessage("u1", "remember decision")]), agent: "peer" });
  await contextHook({ ...contextEvent("s-helper", [userMessage("u2", "helper task")]), agent: "helper" });

  events.push({ type: "session.idle", sessionID: "s-helper" });
  events.push({ type: "session.idle", sessionID: "s-peer" });
  releaseSubscribe();
  await new Promise((resolve) => setTimeout(resolve, 30));

  assert.deepEqual(postTurnSessions, ["s-peer"]);
  plugin.close();
});

test("referenceCardsBudget defaults to 350 and forwards custom budget to CLI for large reference cards", async () => {
  assert.equal(resolvePeerContextConfig({ runtimeRoot: "/runtime" }).referenceCardsBudget, 350);
  assert.equal(
    resolvePeerContextConfig({ runtimeRoot: "/runtime", referenceCardsBudget: 1200 }).referenceCardsBudget,
    1200,
  );

  const { SubprocessEngineClient } = await import("../src/engine-client.ts");
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "peermind-ref-budget-"));
  const refDir = path.join(tmpDir, "reference");
  fs.mkdirSync(refDir, { recursive: true });
  const largeBullets = Array.from(
    { length: 25 },
    (_, i) => `- Quantum Nebula Protocol verification step ${i + 1}: validate telemetry checksum and quorum state before cutover.`,
  ).join("\n");
  fs.writeFileSync(
    path.join(refDir, "nebula-protocol.md"),
    `# Reference Cards\n\n## Quantum Nebula Protocol Checklist\n\n${largeBullets}\n`,
    "utf8",
  );

  try {
    const defaultClient = new SubprocessEngineClient(
      baseConfig({
        referenceDir: refDir,
        indexDb: path.join(tmpDir, "default.sqlite"),
        totalBudget: 6000,
        timeoutMs: 8000,
      }),
    );
    const defaultRes = await defaultClient.assemble({
      sessionId: "s-ref-default",
      turnId: "t1",
      prompt: "What is the Quantum Nebula Protocol verification checklist?",
    });
    assert.equal(defaultRes.ok, true);
    assert.ok(defaultRes.snapshot);
    assert.equal(
      defaultRes.snapshot.selected_records.some((r) => r.title === "Quantum Nebula Protocol Checklist"),
      false,
    );

    const expandedClient = new SubprocessEngineClient(
      baseConfig({
        referenceDir: refDir,
        indexDb: path.join(tmpDir, "expanded.sqlite"),
        totalBudget: 6000,
        referenceCardsBudget: 1200,
        timeoutMs: 8000,
      }),
    );
    const expandedRes = await expandedClient.assemble({
      sessionId: "s-ref-expanded",
      turnId: "t1",
      prompt: "What is the Quantum Nebula Protocol verification checklist?",
    });
    assert.equal(expandedRes.ok, true);
    assert.ok(expandedRes.snapshot);
    assert.equal(
      expandedRes.snapshot.selected_records.some((r) => r.title === "Quantum Nebula Protocol Checklist"),
      true,
    );
    assert.ok((expandedRes.snapshot.section_tokens.reference_cards ?? 0) > 350);
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test("local-only git mode skips fetch/pull in sync() and passes --git-local in postTurn()", async () => {
  const { execFileSync } = await import("node:child_process");
  const { SubprocessEngineClient } = await import("../src/engine-client.ts");
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "peermind-local-git-"));
  const memDir = path.join(tmpDir, "memory");
  fs.mkdirSync(memDir, { recursive: true });
  execFileSync("git", ["init", "-b", "main"], { cwd: memDir });

  try {
    const clientNoRemote = new SubprocessEngineClient(
      baseConfig({
        memoryDir: memDir,
        indexDb: path.join(tmpDir, "index.sqlite"),
        syncGit: true,
        gitRemote: undefined,
      }),
    );
    const syncRes1 = await clientNoRemote.sync("s-local-1");
    assert.deepEqual(syncRes1, { ok: true });

    const clientEmptyRemote = new SubprocessEngineClient(
      baseConfig({
        memoryDir: memDir,
        indexDb: path.join(tmpDir, "index.sqlite"),
        syncGit: true,
        gitRemote: "",
      }),
    );
    const syncRes2 = await clientEmptyRemote.sync("s-local-2");
    assert.deepEqual(syncRes2, { ok: true });

    const fakePython = path.join(tmpDir, "fake_python.py");
    const argsOut = path.join(tmpDir, "argv.json");
    fs.writeFileSync(
      fakePython,
      `#!/usr/bin/env python3\nimport json, sys\nwith open(${JSON.stringify(argsOut)}, "w") as f:\n    json.dump(sys.argv[1:], f)\nprint(json.dumps({"ok": True, "candidate_count": 0, "write_count": 0}))\n`,
      "utf8",
    );
    fs.chmodSync(fakePython, 0o755);

    const postClient = new SubprocessEngineClient(
      baseConfig({
        memoryDir: memDir,
        indexDb: path.join(tmpDir, "index.sqlite"),
        pythonBin: fakePython,
        syncGit: true,
        gitRemote: undefined,
      }),
    );
    const postRes = await postClient.postTurn.process({
      sessionId: "s-local-1",
      turnId: "t-1",
      userPrompt: "hello",
      assistantResponse: "world",
    });
    assert.equal(postRes.ok, true);
    const passedArgs = JSON.parse(fs.readFileSync(argsOut, "utf8")) as string[];
    assert.equal(passedArgs.includes("--git-local"), true);
    assert.equal(passedArgs.includes("--git-remote"), false);
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test("resolvePeerContextConfig and SubprocessEngineClient default to GitHub Copilot extractor settings", async () => {
  const { SubprocessEngineClient } = await import("../src/engine-client.ts");
  const resolved = resolvePeerContextConfig({});
  assert.equal(resolved.extractorBaseUrl, "https://api.githubcopilot.com");
  assert.equal(resolved.extractorModel, "gpt-6-luna");
  assert.equal(resolved.extractorApiKeyEnv, "GITHUB_COPILOT_TOKEN");

  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "peermind-copilot-defaults-"));
  try {
    const fakePython = path.join(tmpDir, "fake_python.py");
    const argsOut = path.join(tmpDir, "argv.json");
    fs.writeFileSync(
      fakePython,
      `#!/usr/bin/env python3\nimport json, sys\nwith open(${JSON.stringify(argsOut)}, "w") as f:\n    json.dump(sys.argv[1:], f)\nprint(json.dumps({"ok": True, "candidate_count": 0, "write_count": 0}))\n`,
      "utf8",
    );
    fs.chmodSync(fakePython, 0o755);

    const client = new SubprocessEngineClient(
      baseConfig({
        pythonBin: fakePython,
        syncGit: false,
      }),
    );
    const res = await client.postTurn.process({
      sessionId: "s-defaults",
      turnId: "t-1",
      userPrompt: "hello",
      assistantResponse: "world",
    });
    assert.equal(res.ok, true);
    const passedArgs = JSON.parse(fs.readFileSync(argsOut, "utf8")) as string[];
    assert.equal(passedArgs[passedArgs.indexOf("--extractor-base-url") + 1], "https://api.githubcopilot.com");
    assert.equal(passedArgs[passedArgs.indexOf("--extractor-model") + 1], "gpt-6-luna");
    assert.equal(passedArgs[passedArgs.indexOf("--extractor-api-key-env") + 1], "GITHUB_COPILOT_TOKEN");
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});
