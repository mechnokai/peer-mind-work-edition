import type {
  SessionContext,
  SessionRequestMessage,
  SessionTitle,
} from "@opencode/plugin/promise/session";
import type { Context as OpenCodePluginContext } from "@opencode/plugin/promise/plugin";

export type {
  SessionContext,
  SessionRequestMessage,
  SessionTitle,
  OpenCodePluginContext,
};

export interface PluginLogger {
  info(message: string, meta?: Record<string, unknown>): void;
  warn(message: string, meta?: Record<string, unknown>): void;
  error(message: string, meta?: Record<string, unknown>): void;
}

export interface EngineSnapshot {
  snapshot_id: string;
  session_id: string;
  turn_id: string;
  total_budget: number;
  total_tokens: number;
  section_tokens: Record<string, number>;
  selected_records: Array<Record<string, unknown>>;
  excluded_records: Array<Record<string, unknown>>;
  gate_decisions: Array<Record<string, unknown>>;
  compiled_context_text: string;
  static_context_text?: string;
  dynamic_context_text?: string;
  prefill_used: boolean;
}

export interface EngineAssembleResponse {
  ok: boolean;
  snapshot?: EngineSnapshot;
  error?: string;
  error_type?: string;
}

export interface EnginePostTurnResponse {
  ok: boolean;
  candidate_count?: number;
  write_count?: number;
  error?: string;
  error_type?: string;
}

export interface EnginePostTurnClient {
  process(params: {
    sessionId: string;
    turnId: string;
    userPrompt: string;
    assistantResponse: string;
  }): Promise<EnginePostTurnResponse>;
}

export interface PeerContextPluginConfig {
  memoryDir: string;
  indexDb: string;
  referenceDir?: string;
  pythonBin?: string;
  pythonPath?: string;
  totalBudget?: number;
  fixedCoreBudget?: number;
  retrievedMemoriesBudget?: number;
  referenceCardsBudget?: number;
  maxRetrievedRecords?: number;
  timeoutMs?: number;
  failClosed?: boolean;
  maxTitleLength?: number;
  agent?: string;
  agents?: string[];
  postTurnAgents?: string[];
  syncGit?: boolean;
  enablePostTurn?: boolean;
  gitRemote?: string;
  gitAuthorName?: string;
  gitAuthorEmail?: string;
  /** Post-turn extractor API base URL (default: "https://api.githubcopilot.com"). */
  extractorBaseUrl?: string;
  /** Post-turn extractor model (default: "gpt-6-luna"). */
  extractorModel?: string;
  /** Environment variable holding the extractor API token (default: "GITHUB_COPILOT_TOKEN"). */
  extractorApiKeyEnv?: string;
  postTurnTimeoutMs?: number;
  postTurn?: EnginePostTurnClient;
  logger?: PluginLogger;
}

export interface EngineSyncResponse {
  ok: boolean;
  error?: string;
  error_type?: string;
}

export interface EngineClient {
  postTurn?: EnginePostTurnClient;
  sync?(sessionId: string): Promise<EngineSyncResponse>;
  assemble(params: {
    sessionId: string;
    turnId: string;
    prompt: string;
    workingNote?: string;
    totalBudget?: number;
  }): Promise<EngineAssembleResponse>;
}

export interface DiagnosticRecord {
  timestamp: string;
  sessionId: string;
  turnId: string;
  status: "ok" | "cached" | "fail_closed_error";
  snapshotId?: string;
  error?: string;
  selectedCount?: number;
  totalTokens?: number;
}
