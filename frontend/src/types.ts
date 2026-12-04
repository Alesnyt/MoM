import type { CalendarContext } from "./calendar-types";

export type MeetingStatus =
  | "queued"
  | "extracting"
  | "transcribing"
  | "analyzing"
  | "review"
  | "done"
  | "error";

export type Tab = "overview" | "actions" | "mom" | "transcript";
export type AdminTab = "monitoring" | "prompts" | "summary-quality" | "context" | "llm" | "asr" | "queue" | "smtp" | "ldap" | "theme" | "users" | "audit" | "exchange";

export type AuditEvent = {
  id: number;
  at: string;
  actor: string;
  action: string;
  target: string;
  label?: string;
  detail: string;
};

export type ActionItem = {
  task: string;
  assignee: string | null;
  due: string | null;
  priority: "high" | "medium" | "low";
  source_turns?: number[];
};

export type AgendaItem = {
  topic: string;
  discussion: string;
  outcome: string;
};

export type MeetingResult = {
  edited_manually?: boolean;
  title: string;
  language?: string;
  participants: string[];
  date_hint: string | null;
  summary: string;
  summary_format?: "plain" | "markdown";
  key_points: string[];
  decisions: string[];
  decision_sources?: { decision: string; turns: number[] }[];
  action_items: ActionItem[];
  mom: {
    agenda: AgendaItem[];
    next_meeting: string | null;
  };
};

export type SummaryQualityItem = {
  id: number;
  created_at: string;
  title: string;
  source_type: "audio" | "text";
  duration_seconds: number | null;
  model: string;
  app_version: string;
  prompt_version: number;
  context_tokens: number;
  output_tokens: number;
  summary_preview: string;
  recording?: {
    available: boolean;
    filename: string | null;
    size_bytes: number | null;
  };
};

export type SummaryQualityList = { limit: 30; items: SummaryQualityItem[] };
export type SummaryQualitySnapshot = SummaryQualityItem & { result: MeetingResult };

export type Speaker = {
  id: string;
  name: string;
  email?: string;
  job_title?: string;
  send_protocol?: boolean;
};


export type NameReview = {
  status: "done" | "error" | "skipped" | "stale";
  message: string;
  mentions: { segment_index: number; original: string; replacement: string | null;
    decision: "correct" | "confirmed" | "external" | "uncertain"; reason: string }[];
};

export type TranscriptSegment = {
  original_text?: string;
  context_original_text?: string;
  start: number | null;
  end: number | null;
  speaker: string;
  text: string;
};

export type Meeting = {
  id: string;
  title: string;
  filename: string;
  source_type?: "audio" | "text";
  calendar_context?: CalendarContext | null;
  status: MeetingStatus;
  status_message: string;
  created_at: string;
  duration_seconds: number | null;
  language: string | null;
  transcript: string | null;
  speakers?: Speaker[] | null;
  segments?: TranscriptSegment[] | null;
  diarization_note?: string | null;
  name_review?: NameReview | null;
  result: MeetingResult | null;
  result_revision?: string | null;
  error: string | null;
  progress?: number;
  queue_ahead?: number;
  mail_pending?: boolean;
};

export type OpenAIStatus = {
  configured: boolean;
  connected: boolean;
  hint: string | null;
  auth_rejected?: boolean;
  rate_limited?: boolean;
  model_unavailable?: boolean;
  denied_models?: string[];
  message: string;
  checked_at: string | null;
  provider?: string;
  provider_label?: string;
  base_url?: string | null;
  chat_model?: string | null;
  asr_model?: string | null;
};

export type QueueStatus = {
  active: number;
  waiting: number;
  limit: number;
};

export type MonitoringSnapshot = {
  sampled_at: string;
  queue: QueueStatus & {
    review: number;
    oldest_wait_seconds?: number | null;
    jobs: { id: string; status: "extracting" | "transcribing" | "analyzing"; progress: number }[];
  };
  resources: { cpu_percent: number | null; rss_bytes: number | null; process_count: number | null };
  disk: Required<DiskStatus>;
  performance?: {
    stages: Record<string, { samples: number; median_seconds: number; p95_seconds: number }>;
    finished: number;
    errors: number;
  };
};

export type DiagnosticsPeriod = 1 | 7 | 14;

export type LlmDiagnosticIssue = {
  phase?: string;
  event?: string;
  error_kind?: string;
  failure_reason?: string;
  failure_origin?: string;
  limit_side?: string;
  validation_code?: string;
  call_seq?: number | null;
  http_status?: number | null;
  prompt_tokens?: number | null;
  completion_tokens?: number | null;
  max_tokens?: number | null;
  configured_context_tokens?: number | null;
  estimated_input_tokens?: number | null;
  provider_input_tokens?: number | null;
  provider_context_tokens?: number | null;
  provider_requested_output_tokens?: number | null;
  provider_max_output_tokens?: number | null;
};

export type DiagnosticsSummary = {
  available: boolean;
  days: number;
  retention_days: number;
  runs: number;
  completed: number;
  interrupted: number;
  errors: number;
  active: number;
  stages: Record<string, { samples: number; median_seconds: number; p95_seconds: number }>;
  recent_runs: {
    run: string;
    meeting: string;
    phase: "audio" | "protocol" | "upload" | "proofread" | "term_discovery";
    status: string;
    started_at: string;
    elapsed_seconds: number | null;
    audio_seconds: number | null;
    asr_rtf: number | null;
    llm_calls: number;
    peak_rss_bytes: number | null;
    error_code?: string | null;
    error_stage?: string | null;
    last_llm_failure?: LlmDiagnosticIssue | null;
    last_llm_event_failure?: LlmDiagnosticIssue | null;
  }[];
  error?: "storage_unavailable";
};

export type SmtpStatus = {
  configured: boolean;
  host?: string | null;
  port?: number;
  user?: string | null;
  from_addr?: string | null;
  starttls?: boolean;
  has_password?: boolean;
  public_url?: string | null;
};

export type LdapStatus = {
  enabled: boolean;
  configured: boolean;
  url?: string | null;
  bind_dn?: string | null;
  has_password?: boolean;
  base_dn?: string | null;
  user_filter?: string;
  starttls?: boolean;
  tls_verify?: boolean;
  email_attr?: string;
};

export type DiskStatus = {
  ok: boolean;
  free_bytes?: number;
  total_bytes?: number;
  recordings_bytes?: number;
  min_free_bytes?: number;
};

export type ProtocolLimits = {
  profile_id: string;
  model: string;
  context_override: number | null;
  output_override: number | null;
  context_tokens: number;
  output_tokens: number;
  default_context_tokens: number;
  default_output_tokens: number;
  tokenizer_configured: boolean;
};

export type Health = {
  ok: boolean;
  max_upload_bytes?: number;
  ffmpeg: boolean;
  ui?: boolean;
  theme?: "classic" | "t2";
  openai: OpenAIStatus;
  transcription?: { ready: boolean; message: string };
  protocol_limits?: ProtocolLimits;
  asr?: { engine: string; base_url: string; model: string; key_set: boolean };
  queue?: QueueStatus;
  smtp?: SmtpStatus;
  ldap?: LdapStatus;
  disk?: DiskStatus;
};

export type AuthStatus = {
  configured: boolean;
  authenticated: boolean;
  username?: string | null;
  setup_token_required?: boolean;
};

export type UserSession = {
  authenticated: boolean;
  id?: string | null;
  email?: string | null;
  archive_limit?: number | null;
  meeting_count?: number | null;
};

export type PlatformUser = {
  id: string;
  email: string;
  archive_limit: number;
  auth_mode?: "local" | "ldap";
  created_at: string;
  meeting_count?: number;
};
