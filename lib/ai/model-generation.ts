export const MAX_AI_CHAT_SECONDS = 1_000_000;
// The owning Django request applies the saved model deadline; the relay must
// not impose a second, smaller ceiling. Cancellation still propagates.
export const AI_CHAT_RELAY_TIMEOUT_MS = null;
export const MAX_AI_REPLY_CHARACTERS = 524288;
export const MAX_AI_STREAM_BYTES = 32 * 1024 * 1024;
// B2: optional per-model unit price, CNY per million tokens. Omitted or null
// means "not priced" -- leaving this out of a save must not change the
// backend's stored generation options or its capability-probe fingerprint
// (see model_capabilities.py's options()/validate()).
export type AiModelPricing = {
  currency: "CNY";
  inputPerMillion: number;
  outputPerMillion: number;
  cachedInputPerMillion: number | null;
  // Anthropic-only cache-write rate (cache_creation_input_tokens). Null means
  // "use inputPerMillion for this component" -- see cost_exact_cents().
  cacheWritePerMillion: number | null;
};
export type AiGenerationOptions = {
  openaiApiMode?: "chat_completions" | "responses";
  structuredOutputSupport?: "none" | "json_schema";
  contextWindowTokens: number; taskTimeoutMs: number;
  outputTokenParameter: "max_tokens" | "max_completion_tokens";
  temperatureMode: "default" | "custom";
  reasoningFormat: "default" | "thinking" | "reasoning_effort" | "anthropic_budget" | "anthropic_adaptive";
  reasoningEffort: "default" | "none" | "minimal" | "low" | "medium" | "high" | "xhigh" | "max";
  thinkingBudgetTokens: number; includeStreamUsage: boolean; systemPrompt: string;
  pricing?: AiModelPricing | null;
  retryMaxAttempts?: number;
  fallbackModelId?: string;
};
export const DEFAULT_AI_GENERATION: AiGenerationOptions = {
  contextWindowTokens: 128000, taskTimeoutMs: MAX_AI_CHAT_SECONDS * 1000, outputTokenParameter: "max_tokens",
  temperatureMode: "custom", reasoningFormat: "default", reasoningEffort: "default",
  thinkingBudgetTokens: 4096, includeStreamUsage: false, systemPrompt: "",
};
export type AiMessageAttachmentInfo = {
  kind?: "image" | "document";
  name: string;
  mimeType: string;
  sizeBytes: number;
  sha256: string;
  summary?: string;
};
export type AiToolStepInfo = {
  id?: string;
  name: string;
  title: string;
  status: "running" | "succeeded" | "failed";
  ok: boolean;
  durationMs?: number;
  summary?: string;
  rowCount?: number;
  truncated?: boolean;
};
export type AiStageTimings = {
  admitMs?: number;
  contextMs?: number;
  providerMs?: number;
  firstTokenMs?: number | null;
  toolMs?: number;
};
export type AiClarificationOption = {
  label: string;
  description?: string;
  recommended?: boolean;
};
export type AiClarification = {
  question: string;
  options: AiClarificationOption[];
  allowFreeform?: boolean;
};

export interface AiComposerMentionItem {
  id: string;
  kind: "shop" | "product" | "project" | "file";
  label: string;
  insertText: string;
  subtitle: string;
  platform?: string;
  storeId?: string;
  version?: string;
  refId?: string;
}

export interface AiMentionSearchResponse {
  items: AiComposerMentionItem[];
  scoped: boolean;
}

export interface AiEvidenceMetric {
  label: string;
  value: string;
  unit?: string;
  numeratorLabel?: string;
  numeratorValue?: string;
  denominatorLabel?: string;
  denominatorValue?: string;
  formulaNote?: string;
  isCostSensitive?: boolean;
}

export interface AiEvidenceItemSummary {
  evidenceId: string;
  toolName: string;
  sourceLabel: string;
  sourceDomain: string;
  dataCutoffDate?: string;
  period?: { startDate?: string; endDate?: string; days?: number };
}

export interface AiEvidenceItem extends AiEvidenceItemSummary {
  sourceRevision?: string;
  filtersApplied: Record<string, string>;
  metrics: AiEvidenceMetric[];
  columns: string[];
  sampleRows: Array<Record<string, string | number | null>>;
  costRedacted?: boolean;
}

export interface AiMessageEvidenceResponse {
  messageId: string;
  conversationId: string;
  canViewCost: boolean;
  costRedacted: boolean;
  redactionNotice?: string;
  items: AiEvidenceItem[];
}

export interface AiDataFreshnessPreflight {
  executed: boolean;
  domains: string[];
  salesCutoffDate?: string | null;
  inventoryCutoffDate?: string | null;
  boundaryNote: string;
}

export interface AiEphemeralInfo {
  enabled: boolean;
  expiresAt?: string | null;
}

export interface AiProjectScopeSummary {
  projectId: string;
  projectName: string;
  hasInstructions: boolean;
  instructionsChars: number;
  fileCount: number;
  fileNames: string[];
  noteCount: number;
}

export interface AiStagedAttachmentSummary {
  attachmentId: string;
  fileName: string;
  version: number;
  docKind: string;
  totalSheets?: number;
  totalRows?: number;
  totalCols?: number;
  truncatedRows?: number;
  formulaCellCount?: number;
  uncachedFormulaCount?: number;
  pageCount?: number;
  scannedOrChartPages?: number[];
  expiresAt: string;
}

export type AiExecutionInfo = {
  attachments?: AiMessageAttachmentInfo[];
  toolSteps?: AiToolStepInfo[];
  progressNotes?: string[];
  incompleteConclusion?: boolean;
  stageTimings?: AiStageTimings;
  clarification?: AiClarification;
  evidenceItems?: AiEvidenceItemSummary[];
  dataFreshnessPreflight?: AiDataFreshnessPreflight;
  ephemeral?: AiEphemeralInfo;
  projectScopeSummary?: AiProjectScopeSummary | null;
  stagedAttachments?: AiStagedAttachmentSummary[];
  inputTokens?: number | null; outputTokens?: number | null; reasoningTokens?: number | null;
  cachedInputTokens?: number | null; cacheWriteTokens?: number | null;
  durationMs?: number; providerCalls?: number; usageReportedCalls?: number; toolCalls?: number;
  stopReason?: string; outputTruncated?: boolean;
  transientRetries?: number; fallbackModelId?: string; fallbackModelName?: string;
  // B2: whole CNY cents for this turn's priced provider calls, or null when
  // the model has no configured price (or no call reported usable usage).
  costCents?: number | null; priceVersion?: string;
  // execution_json is capped at 16384 bytes by ai_execution_bound
  // (ai_assistant/migrations/0009_model_generation_capabilities.py:10). When the
  // citations do not fit, prompt_settings.fit_evidence() first drops each rule's
  // unread `source` (ruleSourcesOmitted) and only then whole rules from the tail
  // (rulesOmitted) -- the names are rendered to the user, so a shortened list
  // must be labelled as partial.
  guidance?: { version: number; digest: string; rules: { id: string; name: string; source?: string }[]; ruleSourcesOmitted?: boolean; rulesOmitted?: number };
  skills?: { version: number; digest: string; skills: { id: string; name: string }[] };
  context?: { estimatedInputTokens?: number; contextWindowTokens?: number; droppedMessages?: number; tokenCountMethod?: string };
  promotionReport?: { shopName: string; startDate: string; endDate: string; sourceRevision: string };
  promotionEvidence?: {
    mode: "table" | "relations"; shopName: string; startDate: string; endDate: string; sourceRevision: string; tableKey?: string; title?: string;
    totalRows?: number; page?: number; hasMore?: boolean;
    rows?: Array<Record<string, string | number | null>>;
    relationCoverage?: "current_source" | "previous_only_not_queried";
    target?: { tableKey: string; groupKey: string };
    targetEvidence?: Record<string, string | number | null>;
    relations?: Array<{ label: string; tableKey: string; totalRows: number; rows: Array<Record<string, string | number | null>> }>;
  };
  // B3: present only when the model called propose_agent_handoff this turn.
  // The tool itself performs no action; this is only data for the frontend's
  // "hand off to Agent" card. Dropped whole (not truncated) by chat.py's
  // _agent_handoff/_fit_execution when it would not fit in execution_json.
  agentHandoff?: { task: string; reason: string };
  // Per-message web Chat settings (chat.py's settings_applicable branch only;
  // absent for DingTalk/scheduled turns). thinkingLevel is the client's raw
  // request ("" / null means Auto); effectiveThinkingLevel is the level
  // actually used for this reply -- equal to thinkingLevel whenever a request
  // was accepted (chat.py rejects an unsupported level outright rather than
  // silently clamping it), or the model's own static default when the
  // request was Auto.
  conversationSettings?: { thinkingLevel: string | null; effectiveThinkingLevel: string | null; promptPreset: string; extraInstructions: boolean; autoThinkingSelected?: boolean };
};

export type ModelGenerationMeta = AiExecutionInfo;
