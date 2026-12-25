// IPC wrapper for API calls - uses window.electronAPI.backend.* internally
// Implements UI-006: useBackend hook with loading states and error handling

import { useCallback, useMemo } from 'react'
import type { ChronicleRefreshMode, ModelRoutingMode } from './useSettings'

// ============================================
// API Response Types (match backend/api/server.py)
// ============================================

function getErrorReference(details: unknown): string | null {
  if (!details || typeof details !== 'object') return null
  const reference = (details as { reference?: unknown }).reference
  return typeof reference === 'string' && reference.trim() ? reference.slice(0, 160) : null
}

export type BackendIpcResponse<T> =
  | { ok: true; data: T }
  | {
      ok: false
      error: string
      code?: string
      retry_after_ms?: number
      http_status?: number
      details?: unknown
    }

export type EmpireType = 'machine' | 'hive_mind' | 'standard'

export interface LiveSituationSummary {
  game_phase?: string | null
  year?: number | null
  at_war?: boolean
  war_count?: number
  deficit_resources?: string[]
  crisis_active?: boolean
  crisis_type?: string | null
  khan_active?: boolean
  subject_count?: number
  overlord_count?: number
  is_nomadic?: boolean
}

export interface GameKnowledgeStatus {
  version: string
  status: 'exact' | 'partial' | 'unsupported_newer' | 'unavailable'
  loaded_through?: string | null
  notes_only?: boolean
}

export interface HealthResponse {
  status: string
  save_loaded: boolean
  save_id?: string | null
  empire_name: string | null
  game_date: string | null
  precompute_ready: boolean
  snapshot_count?: number | null
  advisor_provider?: string | null
  advisor_configured?: boolean
  advisor_model?: string | null
  advisor_model_display?: string | null
  chronicle_provider?: string | null
  chronicle_configured?: boolean
  live_situation?: LiveSituationSummary | null
  game_knowledge?: GameKnowledgeStatus | null
  empire_type?: EmpireType
  empire_ethics?: string[]
  empire_civics?: string[]
  empire_authority?: string
  empire_origin?: string
  ingestion?: {
    stage?: string
    stage_detail?: string | null
    updated_at?: number
    last_error?: string | null
    current_save_path?: string | null
    pending_save_path?: string | null
    worker_pid?: number | null
    worker_tier?: string | null
    t2_game_date?: string | null
    t2_updated_at?: number | null
    t2_last_duration_ms?: number | null
    snapshot_count?: number | null
    cancel_count?: number
  }
}

export type BackendStatusEvent = HealthResponse & {
  connected?: boolean
  backend_configured?: boolean
  error?: string
}

export interface ChronicleEventReference {
  save_id: string
  chapter_number: number
  chapter_id?: string | null
  summary: string
  game_date: string
  language: string
}

export interface ChronicleEventDraft {
  event: ChronicleEventReference
  empire: string
  text: string
}

export interface ChatContinuity {
  chronicle_event?: ChronicleEventReference
  save_id?: string
  conversation_id?: string
  request_id: string
}

export interface ChatStreamEvent {
  stream_id: string
  type: 'delta' | 'reset'
  delta?: string
}

export interface AdvisorConversation {
  id: string
  save_id: string
  title: string
  created_at: number
  updated_at: number
  turn_count: number
  last_game_date: string | null
}

export interface AdvisorTurn extends Omit<ChatResponse, 'text'> {
  id: string
  conversation_id: string
  request_id: string
  question: string
  answer: string
  language: string
  created_at: number
}

export interface ConversationsResponse { conversations: AdvisorConversation[] }

export interface StoryPart {
  save_id: string
  empire_name: string
  game_date: string
  chronicle: string
  discussions: Array<{ question: string; answer: string; game_date: string; language: string }>
}

export interface StoryContinuationResponse {
  save_id: string
  status: 'separate' | 'continued' | 'rewound'
  revision: string
  offer_revision: string
  /** The saved choice for this empire; null until the player decides. */
  decision?: 'continue' | 'separate' | null
  can_decide: boolean
  candidates: Array<{ save_id: string; empire_name: string; game_date: string }>
  parts: StoryPart[]
}
export interface ConversationResponse { conversation: AdvisorConversation; turns: AdvisorTurn[]; has_more: boolean }
export interface CreatedConversationResponse { conversation: AdvisorConversation }

export interface GenerationCompletion {
  status: 'complete' | 'truncated' | 'unknown'
  finish_reason: string | null
  output_limit?: number | null
  usage?: {
    input_tokens: number | null
    output_tokens: number | null
    reasoning_tokens: number | null
    cached_tokens?: number | null
  }
  attempts: number
  recovered: boolean
  returned_text_chars?: number
  recovery_error?: string
}

export interface ResourceEstimate {
  resource: 'energy' | 'minerals' | 'alloys' | 'consumer_goods' | 'food'
  stockpile: number
  net_monthly: number
  months_at_current_rate: number
}

export interface ChatResponse {
  chronicle_event?: ChronicleEventReference | null
  resource_estimates?: ResourceEstimate[] | null
  save_id?: string
  conversation_id?: string
  turn_id?: string | null
  source_hash?: string | null
  snapshot_id?: number | null
  history_saved?: boolean
  text: string
  game_date: string | null
  response_time_ms: number
  model?: string
  model_display?: string
  requested_model?: string
  requested_model_display?: string
  model_routing?: ModelRoutingEvent | null
  provider?: string
  completion?: GenerationCompletion | null
}

export interface ChatRetryResponse {
  error: string
  retry_after_ms: number
}

export interface RetryIngestionResponse {
  ok: boolean
  requeued: boolean
  status?: string
  stage?: string
  message?: string
  error?: string
}

export interface Session {
  id: string
  save_id: string
  empire_name: string
  started_at: number
  ended_at: number | null
  first_game_date: string
  last_game_date: string
  snapshot_count: number
  is_active: boolean
}

export interface SessionsResponse {
  sessions: Session[]
}

export interface Playthrough {
  save_id: string
  empire_name: string | null
  display_name: string
  display_label: string | null
  latest_session_id: string
  first_game_date: string | null
  last_game_date: string | null
  first_seen_at: number
  last_played_at: number
  session_count: number
  snapshot_count: number
  event_count: number
  has_chronicle: boolean
  cached_languages: string[]
  chapter_count: number
  total_chapter_count: number
  has_current_era: boolean
  can_undo_reset: boolean
  is_current: boolean
  is_trashed: boolean
  trashed_at: number | null
}

export interface PlaythroughsResponse {
  playthroughs: Playthrough[]
  current_save_id: string | null
  language: string
}

export interface PlaythroughMutationResponse {
  save_id: string
  display_label?: string | null
  trashed?: boolean
  reset?: boolean
  restored?: boolean
  can_undo?: boolean
  rows_reset?: number
  counts?: Record<string, number>
}

export interface HistoryStorageResponse {
  path: string
  bytes: number | null
  files?: Record<string, number>
}

export interface SessionEvent {
  id: number
  game_date: string
  event_type: string
  summary: string
  data: Record<string, unknown>
}

export interface SessionEventsResponse {
  events: SessionEvent[]
}

export interface CampaignTimelinePoint {
  snapshot_id: number
  game_date: string
  captured_at: number | null
  military_power: number | null
  colony_count: number | null
  wars_count: number | null
  energy_net: number | null
  alloys_net: number | null
  tech_power: number | null
  economy_power: number | null
  total_pops: number | null
  research_total: number | null
  trade_net: number | null
}

/** A word the catalogs may translate, with the name to show when they do not. */
export interface EventTerm {
  term: string
  id: string
  name: string
}

/** An event line as a message in the `events` catalog; null when only its summary is known. */
export interface EventDisplay {
  key: string
  params: Record<string, string | number | EventTerm>
}

export interface CampaignMilestone {
  id: number
  game_date: string
  event_type: string
  summary: string
  display?: EventDisplay | null
}

export interface CampaignTimelineResponse {
  save_id: string
  total_snapshots: number
  point_count: number
  downsampled: boolean
  first_date: string | null
  last_date: string | null
  points: CampaignTimelinePoint[]
  milestones: CampaignMilestone[]
  total_milestones?: number
  milestones_truncated?: boolean
}

export interface CampaignCatchupMetrics {
  military_power: number | null
  colony_count: number | null
  wars_count: number | null
  energy_net: number | null
  alloys_net: number | null
  tech_power: number | null
  economy_power: number | null
  total_pops: number | null
  research_total: number | null
  trade_net: number | null
}

export interface CampaignCatchupResponse {
  save_id: string
  empire_name: string
  has_history: boolean
  comparison_basis: 'since_previous_session' | 'previous_session' | 'within_session' | 'single_snapshot' | 'no_snapshots'
  session_count: number
  snapshot_count: number
  from_date: string | null
  to_date: string | null
  years_elapsed: number | null
  current: CampaignCatchupMetrics | null
  previous: CampaignCatchupMetrics | null
  deltas: CampaignCatchupMetrics | null
  recent_events: CampaignMilestone[]
  latest_chapter: {
    number: number
    title: string
    start_date: string | null
    end_date: string | null
    summary: string
    excerpt: string
  } | null
  current_era_excerpt: string | null
}

export interface ChapterSourceEvent {
  id: number | null
  game_date: string | null
  event_type: string | null
  summary: string
  display?: EventDisplay | null
}

export interface ChapterSourceEventsResponse {
  save_id: string
  chapter_number: number
  chapter_id?: string | null
  title: string
  start_date: string | null
  end_date: string | null
  source: 'recorded_bundle' | 'history_range'
  total_event_count: number
  partial_coverage: boolean
  events: ChapterSourceEvent[]
}

export interface RecapResponse {
  recap: string
  events_summarized: number
  date_range: string
  style?: string
  provider?: string
  model?: string
  model_routing?: ModelRoutingSummary | null
}

export interface NarrativeSection {
  type: 'prose' | 'quote' | 'declaration'
  text: string
  attribution?: string
}

export interface ChronicleChapter {
  id?: string
  can_undo?: boolean
  manual_edit_locked?: boolean
  coverage_date?: string | null
  number: number
  title: string
  start_date: string
  end_date: string
  narrative: string
  summary: string
  is_finalized: boolean
  context_stale: boolean
  can_regenerate: boolean
  epigraph?: string
  sections?: NarrativeSection[] | null
  provider?: string | null
  model?: string | null
}

export interface CurrentEra {
  context_stale?: boolean
  manual_edit_locked?: boolean
  coverage_date?: string | null
  start_date: string
  narrative: string
  events_covered: number
  sections?: NarrativeSection[] | null
  provider?: string | null
  model?: string | null
}

/** A chapter, or the current era when it has no number, that is still being written. */
export interface ChronicleDraft {
  number: number | null
  /** New text for a chapter that is already saved. */
  rewrite?: boolean
  start_date: string | null
  end_date: string | null
  title: string
  epigraph: string
  sections: NarrativeSection[]
}

export interface ChronicleResponse {
  story_reset_required?: boolean
  chronicle_revision?: string
  coverage_date?: string | null
  // New structured format
  chapters: ChronicleChapter[]
  current_era: CurrentEra | null
  pending_chapters: number
  drafts?: ChronicleDraft[]
  /** New events are waiting: a passive refresh rewrites the current era after this delay. */
  era_refresh_after_ms?: number
  message: string | null
  // Backward compatible
  chronicle: string
  cached: boolean
  event_count: number
  generated_at: string
  model_routing?: ModelRoutingSummary | null
  cache_warning?: string
  language?: string
}

export interface ModelRoutingEvent {
  requested_model?: string
  requested_model_display?: string
  attempted_model?: string
  attempted_model_display?: string
  final_model?: string
  final_model_display?: string
  fallback?: boolean
  reason?: string | null
  notice?: string | null
  error?: string | null
}

export interface ModelRoutingSummary {
  mode?: string
  provider?: string
  provider_display?: string
  model?: string | null
  model_display?: string | null
  fallback?: boolean
  notice?: string | null
  events?: ModelRoutingEvent[]
}

export interface RegenerateChapterResponse {
  chapter: ChronicleChapter
  regenerated: boolean
  stale_chapters: number[]
  model_routing?: ModelRoutingSummary | null
  error?: string
  confirm_required?: boolean
}

export interface EndSessionResponse {
  session_id: string
  ended_at: number
  snapshot_count: number
}

export interface ErrorResponse {
  error: string
  code?: string
  details?: Record<string, unknown>
}

export interface DiagnosticsResponse {
  stellarisVersion: string | null
  dlcs: string[]
  mods?: string[]
  empireType: string | null
  empireName: string | null
  empireEthics: string[]
  empireCivics: string[]
  empireOrigin: string | null
  gameYear: string | null
  saveFileSizeMb: number | null
  galaxySize: string | null
  ingestionStage: string | null
  ingestionStageDetail: string | null
  ingestionLastError: string | null
  precomputeReady: boolean | null
  t2Ready: boolean | null
  warDiagnostics: WarDiagnostics | null
}

export interface WarBattleDiagnosticRecord {
  local_attacker_country_ids: string[]
  local_defender_country_ids: string[]
  raw_attacker_victory: unknown
  raw_attacker_losses: number
  raw_defender_losses: number
  battle_type: string
  system_id: string | null
  computed_result: 'our_side_victory' | 'opposing_side_victory' | 'unknown'
  computed_our_side_losses: number
  computed_opposing_side_losses: number
}

export interface WarDiagnostic {
  war_id: string
  our_side: 'attacker' | 'defender'
  attacker_country_ids: string[]
  defender_country_ids: string[]
  direct_battle_count: number
  battle_records: WarBattleDiagnosticRecord[]
  truncated: boolean
}

export interface WarDiagnostics {
  schema_version: number
  player_id: string
  result_orientation: 'parent_war_side'
  loss_orientation: 'parent_war_side'
  wars: WarDiagnostic[]
  included_battles: number
  truncated: boolean
}

// ============================================
// Global Window Type Declaration
// ============================================

// Discord connection types (DISC-015)
export interface DiscordStatus {
  connected: boolean
  needsRefresh?: boolean
  userId?: string
  username?: string
}

export interface DiscordRelayStatus {
  state: 'disconnected' | 'connecting' | 'connected' | 'reconnecting' | 'error' // DISC-016: Added 'error' state
  userId?: string
  retryCount?: number
  lastConnectedAt?: number // DISC-016: Timestamp for 'Last connected: X ago' display
  error?: string // DISC-016: Error message for error state
}

export interface DiscordConnectResult {
  success: boolean
  error?: string
  userId?: string
  username?: string
}

export interface AdvisorCustomResponse {
  custom_instructions: string | null
  persisted: boolean
  error?: string
}

export interface ChronicleCustomResponse {
  custom_instructions: string | null
  persisted: boolean
  error?: string
}

// Announcement types
export interface Announcement {
  id: string
  severity: 'info' | 'warning' | 'known_issue' | 'update' | 'tip'
  title: string
  body: string
  publishedAt: string
  expiresAt?: string | null
  minVersion?: string | null
  maxVersion?: string | null
  link?: { label: string; url: string } | null
}

// ============================================
// Hook Result Type
// ============================================

export interface UseBackendResult<T> {
  data: T | null
  loading: boolean
  error: string | null
  errorCode?: string | null
  /** Privacy-safe fingerprint of a local backend failure, safe to show and report. */
  errorReference?: string | null
  retryAfterMs?: number | null
  httpStatus?: number | null
}

// ============================================
// Main Hook
// ============================================

/**
 * useBackend - Hook for making backend API calls
 *
 * Returns methods for all backend API calls. Each method wraps the underlying
 * IPC call with consistent loading state and error handling.
 *
 * Usage:
 *   const backend = useBackend()
 *   const result = await backend.health()
 *   if (result.error) { handle error }
 *   else { use result.data }
 */
export function useBackend() {
  /**
   * Generic wrapper for API calls with consistent error handling
   */
  const callApi = useCallback(async <T>(
    apiCall: () => Promise<BackendIpcResponse<T>>
  ): Promise<UseBackendResult<T>> => {
    // Check if electronAPI is available
    if (!window.electronAPI?.backend) {
      return {
        data: null,
        loading: false,
        error: 'Backend API not available (not running in Electron)',
      }
    }

    try {
      const response = await apiCall()

      if (!response.ok) {
        return {
          data: null,
          loading: false,
          error: response.error,
          errorCode: response.code ?? null,
          errorReference: getErrorReference(response.details),
          retryAfterMs: response.retry_after_ms ?? null,
          httpStatus: response.http_status ?? null,
        }
      }

      return {
        data: response.data as T,
        loading: false,
        error: null,
      }
    } catch (err) {
      const errorMessage = err instanceof Error ? err.message : 'Unknown error occurred'
      return {
        data: null,
        loading: false,
        error: errorMessage,
      }
    }
  }, [])

  // ============================================
  // API Methods
  // ============================================

  /**
   * Check backend health status
   */
  const health = useCallback(async (): Promise<UseBackendResult<HealthResponse>> => {
    return callApi<HealthResponse>(() =>
      window.electronAPI!.backend.health()
    )
  }, [callApi])

  /**
   * Send a chat message and get a response
   *
   * Retry/backoff details are returned via UseBackendResult fields
   * (retryAfterMs/errorCode/httpStatus).
   */
  const chat = useCallback(async (
    message: string,
    sessionKey?: string,
    model?: string,
    modelRoutingMode?: ModelRoutingMode,
    continuity?: ChatContinuity,
  ): Promise<UseBackendResult<ChatResponse>> => {
    return callApi<ChatResponse>(() =>
      window.electronAPI!.backend.chat(message, sessionKey, model, modelRoutingMode, continuity)
    )
  }, [callApi])

  const chatStream = useCallback(async (
    streamId: string,
    message: string,
    sessionKey?: string,
    model?: string,
    modelRoutingMode?: ModelRoutingMode,
    continuity?: ChatContinuity,
  ): Promise<UseBackendResult<ChatResponse>> => {
    return callApi<ChatResponse>(() => {
      const api = window.electronAPI!.backend
      if (typeof api.chatStream === 'function') {
        return api.chatStream(streamId, message, sessionKey, model, modelRoutingMode, continuity)
      }
      return api.chat(message, sessionKey, model, modelRoutingMode, continuity)
    })
  }, [callApi])

  const cancelChatStream = useCallback(async (
    streamId?: string,
  ): Promise<UseBackendResult<{ cancelled: boolean }>> => {
    return callApi<{ cancelled: boolean }>(() => {
      const api = window.electronAPI!.backend
      if (typeof api.cancelChatStream === 'function') {
        return api.cancelChatStream(streamId)
      }
      return Promise.resolve({ ok: true, data: { cancelled: false } })
    })
  }, [callApi])

  /**
   * Retry Tier-2 save ingestion
   */
  const retryIngestion = useCallback(async (): Promise<UseBackendResult<RetryIngestionResponse>> => {
    return callApi<RetryIngestionResponse>(() =>
      window.electronAPI!.backend.retryIngestion()
    )
  }, [callApi])

  /**
   * Manually restart the local Python backend service
   */
  const restart = useCallback(async (): Promise<UseBackendResult<{ restarted: boolean }>> => {
    return callApi<{ restarted: boolean }>(() =>
      window.electronAPI!.backend.restart()
    )
  }, [callApi])

  /**
   * Get all sessions
   */
  const sessions = useCallback(async (): Promise<UseBackendResult<SessionsResponse>> => {
    return callApi<SessionsResponse>(() =>
      window.electronAPI!.backend.sessions()
    )
  }, [callApi])

  const playthroughs = useCallback(async (
    includeTrashed = true,
  ): Promise<UseBackendResult<PlaythroughsResponse>> => {
    return callApi<PlaythroughsResponse>(() =>
      window.electronAPI!.backend.playthroughs(includeTrashed)
    )
  }, [callApi])

  const conversations = useCallback((saveId: string) => callApi<ConversationsResponse>(() => window.electronAPI!.backend.conversations(saveId)), [callApi])
  const story = useCallback((saveId: string) => callApi<StoryContinuationResponse>(() => window.electronAPI!.backend.story(saveId)), [callApi])
  const setStory = useCallback((saveId: string, predecessorSaveId: string | null, expectedRevision: string) => callApi<StoryContinuationResponse>(() => window.electronAPI!.backend.setStory(saveId, predecessorSaveId, expectedRevision)), [callApi])
  const createConversation = useCallback((saveId: string) => callApi<CreatedConversationResponse>(() => window.electronAPI!.backend.createConversation(saveId)), [callApi])
  const conversation = useCallback((saveId: string, conversationId: string, beforeTurnId?: string) => callApi<ConversationResponse>(() => window.electronAPI!.backend.conversation(saveId, conversationId, beforeTurnId)), [callApi])
  const editChapter = useCallback((saveId: string, chapterNumber: number, expectedRevision: string, title: string, narrative: string) => callApi<ChronicleResponse>(() => window.electronAPI!.backend.editChapter(saveId, chapterNumber, expectedRevision, title, narrative)), [callApi])
  const undoChapter = useCallback((saveId: string, chapterNumber: number, expectedRevision: string) => callApi<ChronicleResponse>(() => window.electronAPI!.backend.undoChapter(saveId, chapterNumber, expectedRevision)), [callApi])

  const cachedChronicle = useCallback(async (
    saveId: string,
  ): Promise<UseBackendResult<ChronicleResponse>> => {
    return callApi<ChronicleResponse>(() =>
      window.electronAPI!.backend.cachedChronicle(saveId)
    )
  }, [callApi])

  const chapterEvents = useCallback(async (
    saveId: string,
    chapterNumber: number,
    expectedChapterId?: string,
  ): Promise<UseBackendResult<ChapterSourceEventsResponse>> => {
    return callApi<ChapterSourceEventsResponse>(() =>
      window.electronAPI!.backend.chapterEvents(saveId, chapterNumber, expectedChapterId)
    )
  }, [callApi])

  const campaignTimeline = useCallback(async (
    saveId: string,
    maxPoints?: number,
  ): Promise<UseBackendResult<CampaignTimelineResponse>> => {
    return callApi<CampaignTimelineResponse>(() =>
      window.electronAPI!.backend.campaignTimeline(saveId, maxPoints)
    )
  }, [callApi])

  const campaignCatchup = useCallback(async (
    saveId: string,
  ): Promise<UseBackendResult<CampaignCatchupResponse>> => {
    return callApi<CampaignCatchupResponse>(() =>
      window.electronAPI!.backend.campaignCatchup(saveId)
    )
  }, [callApi])

  const setPlaythroughLabel = useCallback(async (
    saveId: string,
    displayLabel: string | null,
  ): Promise<UseBackendResult<PlaythroughMutationResponse>> => {
    return callApi<PlaythroughMutationResponse>(() =>
      window.electronAPI!.backend.setPlaythroughLabel(saveId, displayLabel)
    )
  }, [callApi])

  const trashPlaythrough = useCallback(async (
    saveId: string,
  ): Promise<UseBackendResult<PlaythroughMutationResponse>> => {
    return callApi<PlaythroughMutationResponse>(() =>
      window.electronAPI!.backend.trashPlaythrough(saveId)
    )
  }, [callApi])

  const restorePlaythrough = useCallback(async (
    saveId: string,
  ): Promise<UseBackendResult<PlaythroughMutationResponse>> => {
    return callApi<PlaythroughMutationResponse>(() =>
      window.electronAPI!.backend.restorePlaythrough(saveId)
    )
  }, [callApi])

  const resetChronicle = useCallback(async (
    saveId: string,
    expectedRevision?: string,
  ): Promise<UseBackendResult<PlaythroughMutationResponse>> => {
    return callApi<PlaythroughMutationResponse>(() =>
      window.electronAPI!.backend.resetChronicle(saveId, expectedRevision)
    )
  }, [callApi])

  const undoChronicleReset = useCallback(async (
    saveId: string,
  ): Promise<UseBackendResult<PlaythroughMutationResponse>> => {
    return callApi<PlaythroughMutationResponse>(() =>
      window.electronAPI!.backend.undoChronicleReset(saveId)
    )
  }, [callApi])

  const deletePlaythrough = useCallback(async (
    saveId: string,
  ): Promise<UseBackendResult<PlaythroughMutationResponse>> => {
    return callApi<PlaythroughMutationResponse>(() =>
      window.electronAPI!.backend.deletePlaythrough(saveId)
    )
  }, [callApi])

  const historyStorage = useCallback(async (): Promise<UseBackendResult<HistoryStorageResponse>> => {
    return callApi<HistoryStorageResponse>(() =>
      window.electronAPI!.backend.historyStorage()
    )
  }, [callApi])

  /**
   * Get events for a specific session
   */
  const sessionEvents = useCallback(async (
    sessionId: string,
    limit?: number
  ): Promise<UseBackendResult<SessionEventsResponse>> => {
    return callApi<SessionEventsResponse>(() =>
      window.electronAPI!.backend.sessionEvents(sessionId, limit)
    )
  }, [callApi])

  /**
   * Generate a recap for a session
   * @param style - "summary" (deterministic) or "dramatic" (LLM-powered)
   */
  const recap = useCallback(async (
    sessionId: string,
    style?: string,
    modelRoutingMode?: ModelRoutingMode,
  ): Promise<UseBackendResult<RecapResponse>> => {
    return callApi<RecapResponse>(() =>
      window.electronAPI!.backend.recap(sessionId, style, modelRoutingMode)
    )
  }, [callApi])

  /**
   * Generate a full chronicle for a session
   * @param forceRefresh - If true, regenerate even if cached
   * @param chapterOnly - If true, finalize pending chapters without regenerating current era
   */
  const chronicle = useCallback(async (
    sessionId: string,
    forceRefresh?: boolean,
    chapterOnly?: boolean,
    refreshMode?: ChronicleRefreshMode | 'passive',
    modelRoutingMode?: ModelRoutingMode,
  ): Promise<UseBackendResult<ChronicleResponse>> => {
    return callApi<ChronicleResponse>(() =>
      window.electronAPI!.backend.chronicle(
        sessionId,
        forceRefresh,
        chapterOnly,
        refreshMode,
        modelRoutingMode,
      )
    )
  }, [callApi])

  /**
   * Regenerate a specific chapter of the chronicle
   * @param chapterNumber - The chapter number to regenerate
   * @param confirm - Must be true to proceed (safety check)
   */
  const regenerateChapter = useCallback(async (
    sessionId: string,
    chapterNumber: number,
    confirm?: boolean,
    regenerationInstructions?: string,
    modelRoutingMode?: ModelRoutingMode,
    expectedRevision?: string,
  ): Promise<UseBackendResult<RegenerateChapterResponse>> => {
    return callApi<RegenerateChapterResponse>(() =>
      window.electronAPI!.backend.regenerateChapter(
        sessionId,
        chapterNumber,
        confirm,
        regenerationInstructions,
        modelRoutingMode,
        expectedRevision,
      )
    )
  }, [callApi])

  /**
   * End the current active session
   */
  const endSession = useCallback(async (): Promise<UseBackendResult<EndSessionResponse>> => {
    return callApi<EndSessionResponse>(() =>
      window.electronAPI!.backend.endSession()
    )
  }, [callApi])

  /**
   * Get chronicle custom instructions for a playthrough
   */
  const getChronicleCustom = useCallback(async (
    saveId?: string | null,
  ): Promise<UseBackendResult<ChronicleCustomResponse>> => {
    return callApi<ChronicleCustomResponse>(() =>
      window.electronAPI!.backend.getChronicleCustom(saveId)
    )
  }, [callApi])

  /**
   * Set chronicle custom instructions for a playthrough
   */
  const setChronicleCustom = useCallback(async (
    customInstructions: string,
    saveId?: string | null,
  ): Promise<UseBackendResult<ChronicleCustomResponse>> => {
    return callApi<ChronicleCustomResponse>(() =>
      window.electronAPI!.backend.setChronicleCustom(customInstructions, saveId)
    )
  }, [callApi])

  // ============================================
  // Return API (memoized to prevent infinite re-renders)
  // ============================================

  return useMemo(() => ({
    // Methods
    health,
    chat,
    chatStream,
    cancelChatStream,
    retryIngestion,
    restart,
    sessions,
    playthroughs,
    cachedChronicle,
    chapterEvents,
    campaignTimeline,
    campaignCatchup,
    conversations, createConversation, conversation, editChapter, undoChapter,
    story, setStory,
    setPlaythroughLabel,
    trashPlaythrough,
    restorePlaythrough,
    resetChronicle,
    undoChronicleReset,
    deletePlaythrough,
    historyStorage,
    sessionEvents,
    recap,
    chronicle,
    regenerateChapter,
    endSession,
    getChronicleCustom,
    setChronicleCustom,
  }), [health, chat, chatStream, cancelChatStream, retryIngestion, restart, sessions, playthroughs, cachedChronicle, chapterEvents, campaignTimeline, campaignCatchup, conversations, story, setStory, createConversation, conversation, editChapter, undoChapter, setPlaythroughLabel, trashPlaythrough, restorePlaythrough, resetChronicle, undoChronicleReset, deletePlaythrough, historyStorage, sessionEvents, recap, chronicle, regenerateChapter, endSession, getChronicleCustom, setChronicleCustom])
}

export default useBackend
