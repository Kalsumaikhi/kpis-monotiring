// Mirrors the response dicts built in backend/app/api/routes_*.py.
// Decimals are strings, datetimes are ISO strings, KpiRow.last_changed is a date string (YYYY-MM-DD).

export type RunStatus =
  | 'queued' | 'running' | 'ok' | 'baseline' | 'no_change' | 'failed'
  | 'suspect_pending' | 'approve_queued' | 'rejected' | 'superseded' | 'blocked'
export type RunTrigger = 'schedule' | 'manual' | 'upload' | string
export type ChangeType = 'added' | 'altered' | 'removed'
export type Access = 'api' | 'manual' | 'watch' | string

export interface Paged<T> {
  items: T[]
  total: number
}

// GET /api/sources
export interface SourceLastRun {
  id: number
  status: RunStatus
  finished_at: string | null
  added: number
  altered: number
  removed: number
}
export interface Source {
  slug: string
  name: string
  area: string
  access: Access
  enabled: boolean
  cron: string | null
  last_run: SourceLastRun | null
  last_change_at: string | null
  rows_tracked: number
  changes_30d: number
  failing_streak: number
  attribution: string | null
  incomplete: boolean
  noisy_targets: number
  logins_needed: number
  last_success_at: string | null
  credential_id: number | null
  credential_name: string | null
  credential_supported: boolean
  // Curated portals: the tracked series ids (series/default_series are null otherwise)
  // The last run failed only because no key is picked (not a fetch failure)
  needs_key?: boolean
  // Disabled, and it runs only under the user's own licence or permission (SIPRI, WHR)
  needs_licence?: boolean
  supports_series?: boolean
  series?: string[] | null
  default_series?: string[] | null
  // Sources with a dataset version (UCDP GED): the version in use and the default (null otherwise)
  version?: string | null
  default_version?: string | null
}
// PATCH /api/sources/{slug}
export interface SourcePatchResult { slug: string; enabled: boolean; cron: string | null; credential_id?: number | null; series?: string[]; version?: string }
// series: null resets to the connector's defaults
// version: null resets to the default
export interface SourcePatch { enabled?: boolean; cron?: string; credential_id?: number | null; series?: string[] | null; version?: string | null }
// POST /api/sources/{slug}/run (202)
export interface RunNowResult { run_id: number }

// GET /api/runs, /api/runs/{id}
export interface Run {
  id: number
  source: string
  status: RunStatus
  trigger: RunTrigger
  started_at: string | null
  finished_at: string | null
  vintage: string | null
  rows_total: number | null
  added: number
  altered: number
  removed: number
  error: string | null
  notify_error: string | null
}
export interface RunDetail extends Run {
  top_indicators: { indicator: string; count: number }[]
}
export type RunList = Paged<Run>

// GET /api/runs/{id}/changes
export interface PageExcerpt {
  added: string[] // up to 5 lines, 200 chars each
  removed: string[]
}
export interface ChangeItem {
  change_type: ChangeType
  dataset: string
  indicator: string
  country: string
  period: string
  dims: Record<string, unknown> | null
  old: string | null
  new: string | null
  excerpt?: PageExcerpt
}
export interface RunChanges extends Paged<ChangeItem> {
  pending?: true
}
// POST /api/runs/{id}/approve (202), POST /api/runs/{id}/reject
export interface RunStatusResult { run_id: number; status: RunStatus }
export interface RejectResult { id: number; status: RunStatus }

// GET /api/kpis
export type KpiSort = 'changes_30d' | 'changes_12m' | 'last_changed' | 'typical_interval'
export interface KpiRow {
  source: string
  indicator: string
  name: string
  unit: string | null
  changes_30d: number
  changes_12m: number
  changes_all: number
  first_seen: string | null
  last_changed: string | null
  typical_interval_days: number | null
  sparkline: number[] // 12 monthly counts, oldest first
}

// GET /api/sources/{slug}/indicators
export interface IndicatorRow { code: string; name: string | null; unit: string | null; points: number }
// GET /api/sources/{slug}/indicators/{code}/countries
export interface CountryRow { country: string; points: number; last_changed: string | null }
// GET /api/sources/{slug}/series
export interface SeriesPoint { period: string; dims: Record<string, unknown> | null; value: string | null }
export interface SeriesHistory {
  run_id: number
  created_at: string | null
  change_type: ChangeType
  period: string
  dims: Record<string, unknown> | null
  old: string | null
  new: string | null
}
export interface Series {
  points: SeriesPoint[]
  history: SeriesHistory[]
  attribution: string | null
}

// GET /api/uploads, POST /api/uploads (202)
export interface UploadRow {
  id: number
  source: string
  who: string
  filename: string
  created_at: string | null
  run_id: number | null
  run_status: RunStatus | null
}
export interface UploadResult { run_id: number }

// Custom (watch) sources
export type WatchKind = 'auto' | 'page' | 'api'
// watch_targets.last_status: 'never' until checked, then the last fetch outcome
export type WatchStatus = 'ok' | 'blocked' | 'error' | 'never' | 'key_rejected' | 'login_needed'
export interface WatchTarget {
  id: number
  kpi_name: string
  url: string
  kind: WatchKind
  selector: string | null
  use_browser: boolean
  enabled: boolean
  last_status: WatchStatus
  last_checked_at: string | null
  last_error: string | null
  noisy: boolean
  credential_id: number | null
  credential_name: string | null
}
export interface CustomSource {
  slug: string
  name: string
  enabled: boolean
  cron: string | null
  targets: WatchTarget[]
}
export interface TargetIn {
  source_name: string
  kpi_name: string
  url: string
  kind?: WatchKind
  selector?: string | null
  use_browser?: boolean
  credential_id?: number | null
}
export interface TargetPatch {
  kpi_name?: string
  url?: string
  kind?: WatchKind
  selector?: string | null
  use_browser?: boolean
  enabled?: boolean
  credential_id?: number | null
}
export interface TestLinkIn { url: string; kind?: WatchKind; selector?: string | null; use_browser?: boolean; credential_id?: number | null }
export interface TestLinkResult {
  status: string
  kind: string
  error?: string | null
  json_preview?: { path: string; value: unknown }[]
  text_preview?: string
}

// Import (Excel/CSV)
export type ImportRowStatus = 'invalid' | 'duplicate' | 'new_source' | 'existing_source'
export interface ImportRow {
  row: number
  source_name: string
  kpi_name: string
  url: string
  key_name?: string | null
  status: ImportRowStatus
  error?: string
}
export interface ImportPreview { token: string; rows: ImportRow[] }
export interface ImportSkippedRow { row: number | null; source_name: string; kpi_name: string; reason: string }
export interface ImportConfirmResult {
  created_sources: number
  created_targets: number
  skipped: number
  // Rows that could not be imported because something changed since the preview, with the reason.
  skipped_rows?: ImportSkippedRow[]
}

// Stored keys: GET/POST/PATCH/DELETE /api/credentials. The secret is write-only and never returned.
export type KeyKind = 'header' | 'query' | 'basic' | 'login'
export type LoginStatus = 'ok' | 'login_needed' | 'signing_in' | 'waiting_code' | 'failed'
export interface LoginSelectors { username?: string; password?: string; submit?: string; code?: string }
export type AttemptStatus = 'pending' | 'signing_in' | 'waiting_code' | 'verifying' | 'succeeded' | 'failed' | 'expired' | 'cancelled'
export interface LoginAttempt {
  attempt_id: number
  status: AttemptStatus
  error: string | null
  waiting_since: string | null
  expires_at: string | null
  remaining_seconds: number | null
}
export interface KeyUsedBy {
  targets: { id: number; kpi_name: string; source: string }[]
  sources: string[]
}
export interface StoredKey {
  id: number
  name: string
  kind: KeyKind
  header_name: string | null
  prefix: string | null
  param_name: string | null
  username: string | null
  has_secret: boolean
  readable: boolean
  created_at: string | null
  updated_at: string | null
  last_used_at: string | null
  last_error: string | null
  login_url?: string | null
  selectors?: LoginSelectors | null
  extra_hosts?: string[] | null
  login_status?: LoginStatus
  login_error?: string | null
  used_by: KeyUsedBy
}
export interface KeyIn {
  name: string
  kind: KeyKind
  header_name?: string | null
  prefix?: string | null
  param_name?: string | null
  username?: string | null
  login_url?: string | null
  selectors?: LoginSelectors | null
  extra_hosts?: string[] | null
  secret: string
}
export type KeyPatch = Partial<KeyIn>

// Claude assistant settings: GET/PUT /api/assistant (backend/app/api/routes_assist.py)
// reason: why the assistant is not ready (null when ready)
export type AssistantReason = 'no_key' | 'key_missing' | 'bad_key_kind'
export interface AssistantSettings {
  ready: boolean
  reason: AssistantReason | string | null
  credential_id: number | null
  key_name: string | null
  model: string
  models: string[]
  web_search: boolean
  monthly_cap_usd: number // 0 = no cap
  month_spend_usd: number
  month_input_tokens: number
  month_output_tokens: number
  // set when Anthropic refused the web search tool for this key/org; cleared by a later search
  web_search_unavailable_at: string | null
}
export interface AssistantPut { credential_id?: number | null; model?: string; web_search?: boolean; monthly_cap_usd?: number }

// Add KPIs with Claude: /api/assist/...
export interface AssistInputRow { kpi_name: string; source_name: string; notes: string | null }
// POST /api/assist/parse; line is the pasted line or the sheet row (header = 1)
export interface AssistParseResult {
  rows: AssistInputRow[]
  invalid: { line: number; reason: string }[]
  merged_duplicates: number
}
// POST /api/assist/batches (201): a draft batch, nothing runs until start
export interface AssistDraft { id: number; rows: number; estimate_usd: number; minutes: number }
export type AssistBatchStatus = 'draft' | 'queued' | 'running' | 'done' | 'stopped' | 'failed'
export type AssistRowStatus = 'queued' | 'checking' | 'ready' | 'attention' | 'not_found' | 'covered' | 'error' | 'skipped_budget'
export type AssistProposalKind = 'builtin' | 'covered' | 'custom' | 'none'
export type AssistPageKind = 'auto' | 'page' | 'api'
// The propose tool's fields; PATCH /api/assist/rows/{id} accepts exactly these (extra keys are refused)
export interface AssistProposalBase {
  kind: AssistProposalKind
  source_slug?: string | null
  series_id?: string | null
  indicator?: string | null
  url?: string | null
  page_kind?: AssistPageKind
  selector?: string | null
  kpi_name?: string
  confidence?: 'high' | 'medium' | 'low'
  needs_key?: boolean
  needs_licence?: boolean
  notes?: string
}
export interface AssistProposal extends AssistProposalBase { alternatives?: AssistProposalBase[] }
// The app's own check of the proposal; fields depend on test.kind
export interface AssistTest {
  kind?: string
  ok?: boolean
  // builtin
  name?: string | null
  latest_period?: string | null
  latest_value?: string | number | null
  fetched?: boolean
  // custom (the Test link result)
  status?: string
  error?: string | null
  text_preview?: string
  json_preview?: { path: string; value: unknown }[]
  // covered
  covered?: { code: string; name: string | null; unit: string | null }[]
  in_catalogue_only?: boolean
  source_name?: string | null
  requires_key?: boolean
  requires_licence?: boolean
  key_set?: boolean
  source_enabled?: boolean
  attention?: string[]
}
export interface AssistRow {
  id: number
  batch_id: number
  position: number
  kpi_name: string
  source_name: string
  notes: string | null
  status: AssistRowStatus
  proposal: AssistProposal | null
  test: AssistTest | null
  advice: string | null
  confidence: string | null
  error: string | null
  cost_usd: number
  /** The KPI name a custom row will be saved under (the proposal's, else the row's); null otherwise. */
  kpi_name_to_save: string | null
  added_at: string | null
  addable: boolean
  not_addable_reason: string | null
}
export interface AssistBatch {
  id: number
  status: AssistBatchStatus
  error: string | null
  created_at: string | null
  started_at: string | null
  finished_at: string | null
  estimate_usd: number | null
  budget_usd: number | null
  cost_usd: number
  input_tokens: number
  output_tokens: number
  search_requests: number
  total: number
  counts: Partial<Record<AssistRowStatus, number>>
  added: number
}
// GET /api/assist/batches/{id}
export interface AssistBatchDetail extends AssistBatch { rows: AssistRow[] }
// POST /api/assist/batches/{id}/add
export interface AssistAddResult { added: number[]; skipped: { id: number; reason: string }[] }

// POST /api/sources/{slug}/advice (Ask Claude)
export type AdviceSeverity = 'info' | 'warning' | 'problem'
export type AdviceWhere = 'keys' | 'series_editor' | 'schedule' | 'enable_toggle' | 'custom_kpi' | 'run_detail' | 'none'
export interface AdviceFinding { severity: AdviceSeverity; finding: string; action: string; where: AdviceWhere }
export interface Advice {
  slug: string
  source_name: string
  summary: string
  findings: AdviceFinding[]
  model: string
  cost_usd: number
}
