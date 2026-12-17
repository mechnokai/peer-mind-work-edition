/**
 * Bounded subprocess client bridging the OpenCode V2 TypeScript plugin to the Python context engine CLI.
 */

import { execFile } from "node:child_process";
import { promisify } from "node:util";
import type {
  EngineAssembleResponse,
  EngineClient,
  EnginePostTurnClient,
  EnginePostTurnResponse,
  PeerContextPluginConfig,
} from "./types.ts";

const execFileAsync = promisify(execFile);

export class SubprocessEngineClient implements EngineClient {
  private readonly config: PeerContextPluginConfig;
  private readonly syncedSessions = new Set<string>();
  readonly postTurn: EnginePostTurnClient;

  constructor(config: PeerContextPluginConfig) {
    this.config = config;
    this.postTurn = {
      process: async (params) => this.runPostTurn(params),
    };
  }

  private async runPostTurn(params: {
    sessionId: string;
    turnId: string;
    userPrompt: string;
    assistantResponse: string;
  }): Promise<EnginePostTurnResponse> {
    const pythonBin = this.config.pythonBin ?? "python3";
    const timeoutMs = this.config.postTurnTimeoutMs ?? 90000;
    const args = [
      "-m", "peermind_runtime.cli", "--require-persistent-index", "post-turn",
      "--memory-dir", this.config.memoryDir,
      "--index-db", this.config.indexDb,
      "--session-id", params.sessionId,
      "--turn-id", params.turnId,
      "--prompt", params.userPrompt,
      "--response", params.assistantResponse,
      "--extractor-base-url", this.config.extractorBaseUrl ?? "https://api.githubcopilot.com",
      "--extractor-model", this.config.extractorModel ?? "gpt-6-luna",
      "--extractor-api-key-env", this.config.extractorApiKeyEnv ?? "GITHUB_COPILOT_TOKEN",
    ];
    if (this.config.gitRemote?.trim()) {
      if (!this.config.gitAuthorName || !this.config.gitAuthorEmail) {
        return {
          ok: false,
          error: "Post-turn git push requires explicit git author identity",
          error_type: "ConfigurationError",
        };
      }
      args.push(
        "--git-remote", this.config.gitRemote,
        "--git-author-name", this.config.gitAuthorName,
        "--git-author-email", this.config.gitAuthorEmail,
      );
    } else if (this.config.syncGit) {
      args.push("--git-local");
      if (this.config.gitAuthorName) {
        args.push("--git-author-name", this.config.gitAuthorName);
      }
      if (this.config.gitAuthorEmail) {
        args.push("--git-author-email", this.config.gitAuthorEmail);
      }
    }

    const env = { ...process.env };
    if (this.config.pythonPath) {
      env.PYTHONPATH = env.PYTHONPATH
        ? `${this.config.pythonPath}:${env.PYTHONPATH}`
        : this.config.pythonPath;
    }

    try {
      const { stdout } = await execFileAsync(pythonBin, args, {
        timeout: timeoutMs,
        maxBuffer: 4 * 1024 * 1024,
        env,
      });
      return JSON.parse(stdout) as EnginePostTurnResponse;
    } catch (err: unknown) {
      const errorObj = err as {
        stdout?: string;
        stderr?: string;
        message?: string;
        killed?: boolean;
      };
      if (errorObj.stdout) {
        try {
          const parsed = JSON.parse(errorObj.stdout) as EnginePostTurnResponse;
          if (parsed && typeof parsed.ok === "boolean") return parsed;
        } catch {
          // Fall through to structured error.
        }
      }
      return {
        ok: false,
        error: errorObj.killed
          ? `Post-turn subprocess timed out after ${timeoutMs}ms`
          : errorObj.stderr?.trim() || errorObj.message || "Unknown post-turn error",
        error_type: errorObj.killed ? "TimeoutError" : "SubprocessError",
      };
    }
  }

  async sync(sessionId: string): Promise<{ ok: boolean; error?: string; error_type?: string }> {
    if (!this.config.syncGit || this.syncedSessions.has(sessionId) || !this.config.gitRemote?.trim()) {
      return { ok: true };
    }
    const timeoutMs = this.config.timeoutMs ?? 8000;
    try {
      await execFileAsync("git", ["-C", this.config.memoryDir, "fetch"], { timeout: timeoutMs });
      await execFileAsync("git", ["-C", this.config.memoryDir, "pull", "--ff-only"], { timeout: timeoutMs });
      this.syncedSessions.add(sessionId);
      return { ok: true };
    } catch (err: unknown) {
      const errorObj = err as { stderr?: string; message?: string };
      return {
        ok: false,
        error: errorObj.stderr?.trim() || errorObj.message || "Git synchronization failed",
        error_type: "GitSyncError",
      };
    }
  }

  async assemble(params: {
    sessionId: string;
    turnId: string;
    prompt: string;
    workingNote?: string;
    totalBudget?: number;
  }): Promise<EngineAssembleResponse> {
    const pythonBin = this.config.pythonBin ?? "python3";
    const timeoutMs = this.config.timeoutMs ?? 5000;
    if (this.config.indexDb === ":memory:") {
      return {
        ok: false,
        error: "Production peer-context requires a persistent indexDb path",
        error_type: "ConfigurationError",
      };
    }
    const args = [
      "-m",
      "peermind_runtime.cli",
      "--require-persistent-index",
      "assemble",
      "--memory-dir",
      this.config.memoryDir,
      "--index-db",
      this.config.indexDb,
      "--session-id",
      params.sessionId,
      "--turn-id",
      params.turnId,
      "--prompt",
      params.prompt,
      "--total-budget",
      String(params.totalBudget ?? this.config.totalBudget ?? 2400),
      "--fixed-core-budget",
      String(this.config.fixedCoreBudget ?? 1500),
      "--retrieved-memories-budget",
      String(this.config.retrievedMemoriesBudget ?? 2500),
      "--reference-cards-budget",
      String(this.config.referenceCardsBudget ?? 350),
      "--max-retrieved-records",
      String(this.config.maxRetrievedRecords ?? 12),
    ];

    if (this.config.referenceDir) {
      args.push("--reference-dir", this.config.referenceDir);
    }
    if (params.workingNote) {
      args.push("--working-note", params.workingNote);
    }

    const env = { ...process.env };
    if (this.config.pythonPath) {
      env.PYTHONPATH = env.PYTHONPATH
        ? `${this.config.pythonPath}:${env.PYTHONPATH}`
        : this.config.pythonPath;
    }

    try {
      const { stdout } = await execFileAsync(pythonBin, args, {
        timeout: timeoutMs,
        maxBuffer: 2 * 1024 * 1024,
        env,
      });
      const parsed = JSON.parse(stdout) as EngineAssembleResponse;
      return parsed;
    } catch (err: unknown) {
      const errorObj = err as {
        stdout?: string;
        stderr?: string;
        message?: string;
        killed?: boolean;
      };
      if (errorObj.stdout) {
        try {
          const parsed = JSON.parse(errorObj.stdout) as EngineAssembleResponse;
          if (parsed && typeof parsed.ok === "boolean") {
            return parsed;
          }
        } catch {
          // Fall through to structured error
        }
      }
      const detail = errorObj.killed
        ? `Engine subprocess timed out after ${timeoutMs}ms`
        : errorObj.stderr?.trim() || errorObj.message || "Unknown engine error";
      return {
        ok: false,
        error: detail,
        error_type: errorObj.killed ? "TimeoutError" : "SubprocessError",
      };
    }
  }
}
