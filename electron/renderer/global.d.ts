import type { CompactSnapshot, OwnerCommand } from './compact/protocol'
import type {
  AdvisorCustomResponse,
  Announcement,
  BackendIpcResponse,
  BackendStatusEvent,
  CampaignCatchupResponse,
  CampaignTimelineResponse,
  ChapterSourceEventsResponse,
  ChatResponse,
  ChatContinuity,
  ChatStreamEvent,
  ConversationsResponse,
  StoryContinuationResponse,
  ConversationResponse,
  CreatedConversationResponse,
  ChronicleCustomResponse,
  ChronicleResponse,
  DiagnosticsResponse,
  DiscordConnectResult,
  DiscordRelayStatus,
  DiscordStatus,
  EndSessionResponse,
  HealthResponse,
  HistoryStorageResponse,
  PlaythroughMutationResponse,
  PlaythroughsResponse,
  RecapResponse,
  RegenerateChapterResponse,
  RetryIngestionResponse,
  SessionEventsResponse,
  SessionsResponse,
} from './hooks/useBackend'
import type { ChronicleRefreshMode, ModelRoutingMode } from './hooks/useSettings'

export interface ChatGPTStatus {
  connected: boolean
  ready: boolean
  connecting: boolean
  welcomePending: boolean
  account: { id: string; email: string; name: string; model: string; modelName?: string } | null
  accounts: Array<{ id: string; email: string; name: string; model: string }>
  model: string
  recommendedModel?: string
  models: Array<{ id: string; name: string; contextLength?: number; lowerUsage?: boolean }>
  revocationConfirmed?: boolean
}
export interface ChatGPTResult { ok: boolean; status: ChatGPTStatus; code?: string }

export interface McpRelayHealthResult {
  ok: boolean
  serverHealthy?: boolean
  campaignReady?: boolean
  message: string
  durationMs?: number
  toolCount?: number
  toolNames?: string[]
  stderr?: string
  protocolVersion?: string | null
  serverVersion?: string | null
  campaign?: {
    save_loaded?: boolean
    campaign_ref?: string
    empire_name?: string
    game_date?: string
    snapshot_count?: number
    freshness?: { state?: string; seconds?: number; message?: string }
  }
}

export interface McpRelayClientStatus {
  available?: boolean
  executable?: string | null
  configPath?: string
  configExists?: boolean
  configured: boolean
  current?: boolean
  serverName?: string | null
  serverNames?: string[]
  error?: string | null
}

export interface McpRelayStatus {
  serverName: string
  dbPath: string
  settingsPath: string
  databaseExists: boolean
  logDir: string
  logPath: string
  mcpbPath?: string | null
  language: string
  command: string
  args: string[]
  env: Record<string, string>
  snippets: {
    claudeDesktop: string
    claudeCode: string
    codex: string
    genericJson: string
  }
  claudeDesktop: McpRelayClientStatus & {
    mcpb?: {
      settingsDir: string
      configPath: string | null
      configExists: boolean
      configured: boolean
      current?: boolean
      enabled?: boolean
      appPath?: string | null
      error?: string | null
    }
  }
  codex: McpRelayClientStatus
  cursor: McpRelayClientStatus
  clients: {
    claude: McpRelayClientStatus
    codex: McpRelayClientStatus
    cursor: McpRelayClientStatus
  }
}

export interface McpRelayInstallResult {
  success: boolean
  configPath?: string
  serverName?: string
  error?: string
  warning?: string
  status?: McpRelayStatus
}

export type ChroniclePublicationVisibility = 'unlisted' | 'discoverable'
export type ChronicleModerationStatus = 'not_required' | 'pending' | 'approved' | 'rejected'

export interface ChroniclePublicationReceipt {
  clientPublicationId: string
  storyId: string
  publicUrl: string
  title: string
  revision: number
  visibility: ChroniclePublicationVisibility
  moderationStatus: ChronicleModerationStatus
  publishedAt: string
  updatedAt: string
}

export interface ChroniclePublicationStatus {
  state: 'unpublished' | 'published'
  receipt?: ChroniclePublicationReceipt
  syncWarning?: string
  syncWarningCode?: string
}

export interface ChroniclePublicationError {
  chapterLimit?: { number: number; field: 'title' | 'narrative'; limit: number }
  code: string
  message: string
  status?: number
  currentRevision?: number
}

export type ChroniclePublicationResult<T> =
  | { ok: true; data: T }
  | { ok: false; error: ChroniclePublicationError }

export interface ChroniclePublicationPayload {
  saveId: string
  title: string
  empireName: string
  language: string
  visibility: ChroniclePublicationVisibility
  document: {
    chapters: ChronicleResponse['chapters']
    current_era?: NonNullable<ChronicleResponse['current_era']>
  }
}

export interface ChroniclePublicStory extends Omit<ChroniclePublicationPayload, 'saveId' | 'empireName'> {
  empire_name: string
}

export interface ChroniclePublicationSummary {
  saveId: string
  state: 'unpublished' | 'publishing' | 'published' | 'failed'
  title: string
  publicUrl: string | null
}

declare global {
  type ReportSaveResult<T> = { ok: true; data: T } | { ok: false; error: string; attachmentId?: string }
  interface SaveDonationCandidate {
    selectionId: string
    filename: string
    sizeBytes: number
    modifiedAt: number
    empireName: string
    gameDate: string
    gameVersion: string
    playerCount: number
    multiplayer: boolean
  }
  interface SaveDonationCandidates {
    campaign: string
    consentVersion: string
    maxSaves: number
    saves: SaveDonationCandidate[]
  }
  interface SaveDonationRecord {
    id: string
    empireName: string
    gameDate: string
    gameVersion: string
    sizeBytes: number
    multiplayer: boolean
    createdAt: number
    status: 'pending' | 'failed' | 'ready' | 'duplicate' | 'expired'
    error?: string
  }
  type SaveDonationOutcome = { ok: true; data: SaveDonationRecord } | { ok: false; id?: string; error: string }
  interface ReportSavePreview {
    selectionId: string
    consentVersion: string
    filename: string
    empireName: string
    gameDate: string
    gameVersion: string
    sizeBytes: number
  }
  interface ReportSaveReceipt {
    id: string
    filename: string
    issueUrl: string | null
    status: 'pending' | 'ready' | 'expired'
    expiresAt: number
  }
  interface Window {
    electronAPI?: {
      backend: {
        health: () => Promise<BackendIpcResponse<HealthResponse>>
        diagnostics: () => Promise<BackendIpcResponse<DiagnosticsResponse>>
        prepareChat?: () => Promise<BackendIpcResponse<{ ok: boolean }>>
        chat: (
          message: string,
          sessionKey?: string,
          model?: string,
          modelRoutingMode?: ModelRoutingMode,
          continuity?: ChatContinuity,
        ) => Promise<BackendIpcResponse<ChatResponse>>
        chatStream?: (
          streamId: string,
          message: string,
          sessionKey?: string,
          model?: string,
          modelRoutingMode?: ModelRoutingMode,
          continuity?: ChatContinuity,
        ) => Promise<BackendIpcResponse<ChatResponse>>
        cancelChatStream?: (streamId?: string) => Promise<BackendIpcResponse<{ cancelled: boolean }>>
        onChatStream?: (callback: (event: ChatStreamEvent) => void) => () => void
        retryIngestion: () => Promise<BackendIpcResponse<RetryIngestionResponse>>
        restart: () => Promise<BackendIpcResponse<{ restarted: boolean }>>
        sessions: () => Promise<BackendIpcResponse<SessionsResponse>>
        playthroughs: (includeTrashed?: boolean) => Promise<BackendIpcResponse<PlaythroughsResponse>>
        conversations: (saveId: string) => Promise<BackendIpcResponse<ConversationsResponse>>
        story: (saveId: string) => Promise<BackendIpcResponse<StoryContinuationResponse>>
        setStory: (saveId: string, predecessorSaveId: string | null, expectedRevision: string) => Promise<BackendIpcResponse<StoryContinuationResponse>>
        createConversation: (saveId: string) => Promise<BackendIpcResponse<CreatedConversationResponse>>
        conversation: (saveId: string, conversationId: string, beforeTurnId?: string) => Promise<BackendIpcResponse<ConversationResponse>>
        editChapter: (saveId: string, chapterNumber: number, expectedRevision: string, title: string, narrative: string) => Promise<BackendIpcResponse<ChronicleResponse>>
        undoChapter: (saveId: string, chapterNumber: number, expectedRevision: string) => Promise<BackendIpcResponse<ChronicleResponse>>
        cachedChronicle: (saveId: string) => Promise<BackendIpcResponse<ChronicleResponse>>
        chapterEvents: (
          saveId: string,
          chapterNumber: number,
          expectedChapterId?: string,
        ) => Promise<BackendIpcResponse<ChapterSourceEventsResponse>>
        campaignTimeline: (saveId: string, maxPoints?: number) => Promise<BackendIpcResponse<CampaignTimelineResponse>>
        campaignCatchup: (saveId: string) => Promise<BackendIpcResponse<CampaignCatchupResponse>>
        setPlaythroughLabel: (saveId: string, displayLabel: string | null) => Promise<BackendIpcResponse<PlaythroughMutationResponse>>
        trashPlaythrough: (saveId: string) => Promise<BackendIpcResponse<PlaythroughMutationResponse>>
        restorePlaythrough: (saveId: string) => Promise<BackendIpcResponse<PlaythroughMutationResponse>>
        resetChronicle: (saveId: string, expectedRevision?: string) => Promise<BackendIpcResponse<PlaythroughMutationResponse>>
        undoChronicleReset: (saveId: string) => Promise<BackendIpcResponse<PlaythroughMutationResponse>>
        deletePlaythrough: (saveId: string) => Promise<BackendIpcResponse<PlaythroughMutationResponse>>
        historyStorage: () => Promise<BackendIpcResponse<HistoryStorageResponse>>
        sessionEvents: (sessionId: string, limit?: number) => Promise<BackendIpcResponse<SessionEventsResponse>>
        recap: (
          sessionId: string,
          style?: string,
          modelRoutingMode?: ModelRoutingMode,
        ) => Promise<BackendIpcResponse<RecapResponse>>
        chronicle: (
          sessionId: string,
          forceRefresh?: boolean,
          chapterOnly?: boolean,
          refreshMode?: ChronicleRefreshMode,
          modelRoutingMode?: ModelRoutingMode,
        ) => Promise<BackendIpcResponse<ChronicleResponse>>
        regenerateChapter: (
          sessionId: string,
          chapterNumber: number,
          confirm?: boolean,
          regenerationInstructions?: string,
          modelRoutingMode?: ModelRoutingMode,
          expectedRevision?: string,
        ) => Promise<BackendIpcResponse<RegenerateChapterResponse>>
        endSession: () => Promise<BackendIpcResponse<EndSessionResponse>>
        getChronicleCustom: (saveId?: string | null) => Promise<BackendIpcResponse<ChronicleCustomResponse>>
        setChronicleCustom: (customInstructions: string, saveId?: string | null) => Promise<BackendIpcResponse<ChronicleCustomResponse>>
        getSessionAdvisorCustom: () => Promise<BackendIpcResponse<AdvisorCustomResponse>>
        setSessionAdvisorCustom: (customInstructions: string, saveId?: string | null) => Promise<BackendIpcResponse<AdvisorCustomResponse>>
      }
      // Settings
      chatgpt: {
        status: () => Promise<ChatGPTResult>
        connect: (options?: { profileId?: string; newAccount?: boolean }) => Promise<ChatGPTResult>
        cancel: () => Promise<ChatGPTResult>
        reopen: () => Promise<ChatGPTResult>
        selectAccount: (id: string) => Promise<ChatGPTResult>
        selectModel: (model: string) => Promise<ChatGPTResult>
        disconnect: () => Promise<ChatGPTResult>
        check: (options?: { activate?: boolean }) => Promise<ChatGPTResult>
        models: () => Promise<ChatGPTResult>
        acknowledgeWelcome: () => Promise<ChatGPTResult>
        onChanged: (callback: (status: ChatGPTStatus) => void) => () => void
      }
      getSettings: () => Promise<unknown>
      saveSettings: (settings: unknown) => Promise<{ success: boolean; language?: string; resolvedLanguage?: string }>
      showFolderDialog: () => Promise<string | null>
      advisorProviders: {
        connectOpenRouter: () => Promise<{ ok: boolean; credentialId?: string; errorCode?: string }>
        cancelOpenRouter: () => Promise<{ ok: boolean }>
        listModels: (config: {
          provider: string
          modelRoutingMode?: ModelRoutingMode
          baseUrl?: string
          apiKey?: string
          credentialId?: string
        }) => Promise<{
          ok: boolean
          models?: Array<{
            id: string
            name: string
            contextLength?: number
            supportedParameters?: string[]
            outputModalities?: string[]
            recommended?: boolean
            updatePolicy?: 'latest_stable'
            resolvedModel?: string
            resolvedName?: string
            pricing?: { inputPerMillion: number; outputPerMillion: number }
          }>
          routingMode?: ModelRoutingMode
          alternateRoutingMode?: ModelRoutingMode
          candidates?: string[]
          suggestedModel?: string
          baseUrl?: string
          provider?: string
          error?: string
          errorCode?: string
          status?: number
        }>
        testModel: (config: {
          provider: string
          modelRoutingMode?: ModelRoutingMode
          baseUrl?: string
          apiKey?: string
          credentialId?: string
          model: string
        }) => Promise<{
          ok: boolean
          model?: string
          baseUrl?: string
          provider?: string
          routingMode?: ModelRoutingMode
          alternateRoutingMode?: ModelRoutingMode
          structuredOutput?: boolean
          advisorReady?: boolean
          chronicleReady?: boolean
          errorCode?: string
          status?: number
          error?: string
        }>
      }
      // Feedback reporting
      reportSaves: {
        select: () => Promise<ReportSaveResult<ReportSavePreview>>
        submit: (input: { selectionId: string; consent: true; consentVersion: string; report: unknown }) => Promise<ReportSaveResult<ReportSaveReceipt>>
        retry: (id: string) => Promise<ReportSaveResult<ReportSaveReceipt>>
        list: () => Promise<ReportSaveResult<ReportSaveReceipt[]>>
        remove: (id: string) => Promise<ReportSaveResult<void>>
        onProgress: (callback: (progress: { id: string; stage: string; percent: number }) => void) => () => void
      }
      saveDonations: {
        candidates: () => Promise<ReportSaveResult<SaveDonationCandidates>>
        donate: (input: { selectionIds: string[]; consent: true; consentVersion: string; note: string }) => Promise<ReportSaveResult<SaveDonationOutcome[]>>
        retry: (id: string) => Promise<ReportSaveResult<SaveDonationRecord>>
        list: () => Promise<ReportSaveResult<SaveDonationRecord[]>>
        promptState: () => Promise<ReportSaveResult<{ show: boolean }>>
        dismissPrompt: () => Promise<ReportSaveResult<void>>
        onProgress: (callback: (progress: { id: string; stage: string; percent: number }) => void) => () => void
      }
      getPlatformInfo: () => { platform: string; arch: string }
      captureScreenshot: () => Promise<string | null>
      getFeedbackDisplay: () => Promise<{ windowWidth: number; windowHeight: number; zoomFactor: number; displayScaleFactor: number } | null>
      getAppVersion: () => Promise<string>
      getInstallId: () => Promise<string>
      copyToClipboard: (text: string) => Promise<{ success: boolean }>
      openExternal: (url: string) => Promise<{ success: boolean }>
      exportChronicle: (
        content: string,
        defaultFilename: string,
        format?: 'html' | 'markdown',
      ) => Promise<{ success: boolean; filePath?: string; error?: string } | null>
      revealHistoryData: () => Promise<{ success: boolean; path?: string; error?: string }>
      backupHistory: () => Promise<BackendIpcResponse<{ path: string; bytes: number }> | null>
      chroniclePublishing: {
        preview: (publication: ChroniclePublicationPayload) => Promise<ChroniclePublicationResult<ChroniclePublicStory>>
        publish: (publication: ChroniclePublicationPayload) => Promise<ChroniclePublicationResult<ChroniclePublicationReceipt>>
        status: (saveId: string, localOnly?: boolean) => Promise<ChroniclePublicationResult<ChroniclePublicationStatus>>
        delete: (saveId: string) => Promise<ChroniclePublicationResult<{ removed: true }>>
        list: () => Promise<ChroniclePublicationResult<ChroniclePublicationSummary[]>>
      }
      getBackendLogTail: (opts?: { maxBytes?: number }) => Promise<{ ok: true; data: string } | { ok: false; error: string }>
      mcpRelay: {
        status: () => Promise<McpRelayStatus>
        healthCheck: () => Promise<McpRelayHealthResult>
        installClaudeDesktop: () => Promise<McpRelayInstallResult>
        connectClient: (client: 'claude' | 'codex' | 'cursor') => Promise<McpRelayInstallResult>
        disconnectClient: (client: 'claude' | 'codex' | 'cursor') => Promise<McpRelayInstallResult>
        openClaudeExtension: () => Promise<{ success: boolean; error?: string }>
        revealPath: (filePath: string) => Promise<{ success: boolean }>
        openClaudeConfigFolder: () => Promise<{ success: boolean }>
      }
      // Backend status events
      onBackendStatus: (callback: (status: BackendStatusEvent) => void) => () => void
      // Updates
      getUpdateState: () => Promise<{
        updateAvailable?: boolean
        downloaded?: boolean
        downloading?: boolean
        installing?: boolean
        checking?: boolean
        version?: string | null
        releaseName?: string | null
        releaseNotes?: string | null
        progress?: number | null
        error?: string | null
      }>
      checkForUpdate: () => Promise<{
        updateAvailable: boolean
        downloaded?: boolean
        version?: string
        releaseName?: string
        releaseNotes?: string
        error?: string
      }>
      installUpdate: () => Promise<{ success: boolean; alreadyInProgress?: boolean; error?: string }>
      onUpdateAvailable: (callback: (payload: {
        version?: string
        releaseName?: string
        releaseNotes?: string
      }) => void) => () => void
      onUpdateDownloaded: (callback: (payload: {
        version?: string
        releaseName?: string
        releaseNotes?: string
      }) => void) => () => void
      onUpdateDownloadProgress: (callback: (progress: number) => void) => () => void
      onUpdateInstalling: (callback: (payload: {
        version?: string
        releaseName?: string
        releaseNotes?: string
      }) => void) => () => void
      onUpdateError: (callback: (message: string) => void) => () => void
      // Onboarding
      onboarding: {
        getStatus: () => Promise<boolean>
        complete: () => Promise<{ success: boolean }>
        detectSaves: () => Promise<{
          found: boolean
          directory: string | null
          saveCount: number
          latest: { name: string; modified: string } | null
        }>
        detectSavesInDir: (directory: string) => Promise<{
          found: boolean
          directory: string | null
          saveCount: number
          latest: { name: string; modified: string } | null
        }>
      }
      // Discord OAuth (DISC-015)
      discord: {
        connect: () => Promise<DiscordConnectResult>
        cancelConnect: () => Promise<{ success: boolean }>
        disconnect: () => Promise<{ success: boolean }>
        status: () => Promise<DiscordStatus>
        relayConnect: () => Promise<{ success: boolean; error?: string }>
        relayDisconnect: () => Promise<{ success: boolean }>
        relayStatus: () => Promise<DiscordRelayStatus>
      }
      onDiscordRelayStatus: (callback: (status: DiscordRelayStatus) => void) => () => void
      onDiscordAuthRequired: (callback: (data: { reason: string }) => void) => () => void
      // Native window visibility & ergonomics
      getWindowVisible: () => Promise<boolean>
      isWindowHidden: () => boolean
      onWindowVisibilityChanged: (callback: (visible: boolean) => void) => () => void
      compact: {
        preference: (enabled?: boolean) => Promise<boolean>
        preview: () => Promise<void>
        onCommand: (receive: (command: OwnerCommand) => void) => () => void
        snapshot: (focus: number, state: CompactSnapshot | null) => void
      }
      windowControls: {
        getAlwaysOnTop: () => Promise<boolean>
        setAlwaysOnTop: (enabled: boolean) => Promise<{ ok: boolean; enabled: boolean }>
        onUiScaleChanged: (callback: (scale: number) => void) => () => void
        onAlwaysOnTopChanged: (callback: (enabled: boolean) => void) => () => void
        onAskAdvisor: (callback: (deferFocus: boolean) => void) => () => void
        getHotkeyStatus: (action?: 'toggle' | 'ask') => Promise<{
          accelerator: string
          registered: boolean
          errorCode: string | null
        }>
        setAskAdvisorHotkey: (accelerator: string) => Promise<{
          ok: boolean
          accelerator: string
          registered: boolean
          errorCode: string | null
        }>
        setToggleHotkey: (accelerator: string) => Promise<{
          ok: boolean
          accelerator: string
          registered: boolean
          errorCode: string | null
        }>
      }
      // Announcements
      announcements: {
        fetch: (forceRefresh?: boolean) => Promise<Announcement[]>
        dismiss: (id: string) => Promise<{ success: boolean }>
        dismissMany: (ids: string[]) => Promise<{ success: boolean; dismissed?: string[]; error?: string }>
        undismiss: (id: string) => Promise<{ success: boolean; error?: string }>
        resetDismissed: () => Promise<{ success: boolean }>
        getDismissed: () => Promise<string[]>
        getReadIds: () => Promise<string[]>
        markRead: (ids: string[]) => Promise<{ success: boolean; readIds: string[] }>
        getLastRead: () => Promise<number>
      }
      onAnnouncementsUpdated: (callback: (announcements: Announcement[]) => void) => () => void
    }
  }
}

export {}
