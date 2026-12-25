// Preload script - IPC bridge (contextBridge)
// Implements ELEC-003: Expose window.electronAPI with IPC methods
// Security: contextIsolation enabled in main.js, renderer never sees auth token

const { contextBridge, ipcRenderer } = require('electron')

// Track active listeners to prevent accumulation
// Each channel can have multiple callbacks, but only one IPC listener
const listenerRegistry = new Map()

/**
 * Create a managed event listener that prevents accumulation.
 * Uses a single IPC listener per channel that dispatches to registered callbacks.
 * @param {string} channel - The IPC channel name
 * @param {Function} callback - The callback to register
 * @returns {Function} Cleanup function to unregister the callback
 */
function createManagedListener(channel, callback) {
  if (!listenerRegistry.has(channel)) {
    // First listener for this channel - create the IPC listener
    const callbacks = new Set()
    const ipcHandler = (event, ...args) => {
      callbacks.forEach(cb => cb(...args))
    }
    ipcRenderer.on(channel, ipcHandler)
    listenerRegistry.set(channel, { callbacks, ipcHandler })
  }

  const { callbacks } = listenerRegistry.get(channel)
  callbacks.add(callback)

  // Return cleanup function
  return () => {
    callbacks.delete(callback)
    // If no more callbacks, remove the IPC listener entirely
    if (callbacks.size === 0) {
      const { ipcHandler } = listenerRegistry.get(channel)
      ipcRenderer.removeListener(channel, ipcHandler)
      listenerRegistry.delete(channel)
    }
  }
}

// did-finish-load can deliver the first health result before React finishes
// loading settings or a language catalog. Keep one listener for this preload's
// lifetime so newly mounted views do not wait for the next health poll.
let latestBackendStatus
createManagedListener('backend-status', (status) => {
  latestBackendStatus = status
})

// A hidden owner can report a visible document while Compact Advisor keeps
// its renderer awake. Remember native hides even before Chronicle mounts.
let hiddenByWindow = false
createManagedListener('window-visibility-changed', visible => { hiddenByWindow = !visible })

// A newly created window can receive the tray command before React subscribes.
let pendingAdvisorFocus
let focusAdvisor
ipcRenderer.on('window-ask-advisor', (_event, deferFocus = false) => {
  if (focusAdvisor) focusAdvisor(deferFocus)
  else pendingAdvisorFocus = deferFocus
})

contextBridge.exposeInMainWorld('electronAPI', {
  // Settings
  getSettings: () => ipcRenderer.invoke('load-settings'),
  saveSettings: (settings) => ipcRenderer.invoke('save-settings', settings),
  showFolderDialog: () => ipcRenderer.invoke('select-folder'),
  advisorProviders: {
    connectOpenRouter: () => ipcRenderer.invoke('advisor-provider:connect-openrouter'),
    cancelOpenRouter: () => ipcRenderer.invoke('advisor-provider:cancel-openrouter'),
    listModels: (config) => ipcRenderer.invoke('advisor-provider:list-models', config),
    testModel: (config) => ipcRenderer.invoke('advisor-provider:test-model', config),
  },
  chatgpt: {
    status: () => ipcRenderer.invoke('chatgpt:status'),
    connect: options => ipcRenderer.invoke('chatgpt:connect', options),
    cancel: () => ipcRenderer.invoke('chatgpt:cancel'),
    reopen: () => ipcRenderer.invoke('chatgpt:reopen'),
    selectAccount: id => ipcRenderer.invoke('chatgpt:select-account', id),
    selectModel: model => ipcRenderer.invoke('chatgpt:select-model', model),
    disconnect: () => ipcRenderer.invoke('chatgpt:disconnect'),
    check: options => ipcRenderer.invoke('chatgpt:check', options),
    models: () => ipcRenderer.invoke('chatgpt:models'),
    acknowledgeWelcome: () => ipcRenderer.invoke('chatgpt:acknowledge-welcome'),
    onChanged: callback => createManagedListener('chatgpt:changed', callback),
  },

  // Feedback reporting
  reportSaves: {
    select: () => ipcRenderer.invoke('report-saves:select'),
    submit: input => ipcRenderer.invoke('report-saves:submit', input),
    retry: id => ipcRenderer.invoke('report-saves:retry', id),
    list: () => ipcRenderer.invoke('report-saves:list'),
    remove: id => ipcRenderer.invoke('report-saves:remove', id),
    onProgress: callback => createManagedListener('report-saves:progress', callback),
  },
  saveDonations: {
    candidates: () => ipcRenderer.invoke('save-donations:candidates'),
    donate: input => ipcRenderer.invoke('save-donations:donate', input),
    retry: id => ipcRenderer.invoke('save-donations:retry', id),
    list: () => ipcRenderer.invoke('save-donations:list'),
    promptState: () => ipcRenderer.invoke('save-donations:promptState'),
    dismissPrompt: () => ipcRenderer.invoke('save-donations:dismissPrompt'),
    onProgress: callback => createManagedListener('save-donations:progress', callback),
  },
  getPlatformInfo: () => ({ platform: process.platform, arch: process.arch }),
  captureScreenshot: () => ipcRenderer.invoke('capture-screenshot'),
  getFeedbackDisplay: () => ipcRenderer.invoke('feedback:get-display'),
  getAppVersion: () => ipcRenderer.invoke('get-app-version'),
  getInstallId: () => ipcRenderer.invoke('get-install-id'),
  copyToClipboard: (text) => ipcRenderer.invoke('copy-to-clipboard', { text }),
  openExternal: (url) => ipcRenderer.invoke('open-external', { url }),
  exportChronicle: (content, defaultFilename, format = 'html') =>
    ipcRenderer.invoke('export-chronicle', { content, defaultFilename, format }),
  revealHistoryData: () => ipcRenderer.invoke('history:reveal-data'),
  backupHistory: () => ipcRenderer.invoke('history:backup'),
  chroniclePublishing: {
    preview: (publication) => ipcRenderer.invoke('chronicle-publishing:preview', publication),
    publish: (publication) => ipcRenderer.invoke('chronicle-publishing:publish', publication),
    status: (saveId, localOnly = false) => ipcRenderer.invoke('chronicle-publishing:status', { saveId, localOnly }),
    delete: (saveId) => ipcRenderer.invoke('chronicle-publishing:delete', { saveId }),
    list: () => ipcRenderer.invoke('chronicle-publishing:list'),
  },
  getBackendLogTail: (opts) => ipcRenderer.invoke('get-backend-log-tail', opts || {}),
  mcpRelay: {
    status: () => ipcRenderer.invoke('mcp-relay:status'),
    healthCheck: () => ipcRenderer.invoke('mcp-relay:health-check'),
    installClaudeDesktop: () => ipcRenderer.invoke('mcp-relay:install-claude-desktop'),
    connectClient: (client) => ipcRenderer.invoke('mcp-relay:connect-client', { client }),
    disconnectClient: (client) => ipcRenderer.invoke('mcp-relay:disconnect-client', { client }),
    openClaudeExtension: () => ipcRenderer.invoke('mcp-relay:open-claude-extension'),
    revealPath: (filePath) => ipcRenderer.invoke('mcp-relay:reveal-path', { path: filePath }),
    openClaudeConfigFolder: () => ipcRenderer.invoke('mcp-relay:open-claude-config-folder'),
  },

  // Backend (proxied through main process which adds auth header)
  backend: {
    health: () => ipcRenderer.invoke('backend:health'),
    diagnostics: () => ipcRenderer.invoke('backend:diagnostics'),
    prepareChat: () => ipcRenderer.invoke('backend:chat-prepare'),
    chat: (message, sessionKey, model, modelRoutingMode, continuity = {}) =>
      ipcRenderer.invoke('backend:chat', {
        ...continuity,
        message,
        session_key: sessionKey,
        model,
        model_routing_mode: modelRoutingMode,
      }),
    chatStream: (streamId, message, sessionKey, model, modelRoutingMode, continuity = {}) =>
      ipcRenderer.invoke('backend:chat-stream', {
        ...continuity,
        stream_id: streamId,
        message,
        session_key: sessionKey,
        model,
        model_routing_mode: modelRoutingMode,
      }),
    cancelChatStream: (streamId) =>
      ipcRenderer.invoke('backend:chat-cancel', {
        stream_id: streamId,
      }),
    onChatStream: (callback) => createManagedListener('backend-chat-stream', callback),
    sessions: () => ipcRenderer.invoke('backend:sessions'),
    retryIngestion: () => ipcRenderer.invoke('backend:retry-ingestion'),
    restart: () => ipcRenderer.invoke('backend:restart'),
    playthroughs: (includeTrashed = true) => ipcRenderer.invoke('backend:playthroughs', {
      include_trashed: includeTrashed,
    }),
    conversations: (saveId) => ipcRenderer.invoke('backend:conversations', { save_id: saveId }),
    story: (saveId) => ipcRenderer.invoke('backend:story', { save_id: saveId }),
    setStory: (saveId, predecessorSaveId, expectedRevision) => ipcRenderer.invoke('backend:set-story', {
      save_id: saveId, predecessor_save_id: predecessorSaveId, expected_revision: expectedRevision,
    }),
    createConversation: (saveId) => ipcRenderer.invoke('backend:create-conversation', { save_id: saveId }),
    conversation: (saveId, conversationId, beforeTurnId) => ipcRenderer.invoke('backend:conversation', { save_id: saveId, conversation_id: conversationId, before_turn_id: beforeTurnId }),
    editChapter: (saveId, chapterNumber, expectedRevision, title, narrative) => ipcRenderer.invoke('backend:edit-chapter', {
      save_id: saveId, chapter_number: chapterNumber, expected_revision: expectedRevision, title, narrative,
    }),
    undoChapter: (saveId, chapterNumber, expectedRevision) => ipcRenderer.invoke('backend:undo-chapter', {
      save_id: saveId, chapter_number: chapterNumber, expected_revision: expectedRevision,
    }),
    cachedChronicle: (saveId) => ipcRenderer.invoke('backend:cached-chronicle', {
      save_id: saveId,
    }),
    chapterEvents: (saveId, chapterNumber, expectedChapterId) => ipcRenderer.invoke('backend:chapter-events', {
      save_id: saveId,
      chapter_number: chapterNumber,
      ...(expectedChapterId ? { expected_chapter_id: expectedChapterId } : {}),
    }),
    campaignTimeline: (saveId, maxPoints) => ipcRenderer.invoke('backend:campaign-timeline', {
      save_id: saveId,
      max_points: maxPoints,
    }),
    campaignCatchup: (saveId) => ipcRenderer.invoke('backend:campaign-catchup', {
      save_id: saveId,
    }),
    setPlaythroughLabel: (saveId, displayLabel) => ipcRenderer.invoke('backend:set-playthrough-label', {
      save_id: saveId,
      display_label: displayLabel,
    }),
    trashPlaythrough: (saveId) => ipcRenderer.invoke('backend:trash-playthrough', {
      save_id: saveId,
    }),
    restorePlaythrough: (saveId) => ipcRenderer.invoke('backend:restore-playthrough', {
      save_id: saveId,
    }),
    resetChronicle: (saveId, expectedRevision) => ipcRenderer.invoke('backend:reset-chronicle', {
      save_id: saveId,
      expected_revision: expectedRevision,
    }),
    undoChronicleReset: (saveId) => ipcRenderer.invoke('backend:undo-chronicle-reset', {
      save_id: saveId,
    }),
    deletePlaythrough: (saveId) => ipcRenderer.invoke('backend:delete-playthrough', {
      save_id: saveId,
    }),
    historyStorage: () => ipcRenderer.invoke('backend:history-storage'),
    sessionEvents: (sessionId, limit) =>
      ipcRenderer.invoke('backend:session-events', {
        session_id: sessionId,
        limit,
      }),
    recap: (sessionId, style, modelRoutingMode) =>
      ipcRenderer.invoke('backend:recap', {
        session_id: sessionId,
        style: style || 'summary',
        model_routing_mode: modelRoutingMode,
      }),
    chronicle: (sessionId, forceRefresh, chapterOnly, refreshMode, modelRoutingMode) =>
      ipcRenderer.invoke('backend:chronicle', {
        session_id: sessionId,
        force_refresh: forceRefresh || false,
        chapter_only: chapterOnly || false,
        refresh_mode: refreshMode || 'balanced',
        model_routing_mode: modelRoutingMode,
      }),
    regenerateChapter: (sessionId, chapterNumber, confirm, regenerationInstructions, modelRoutingMode, expectedRevision) =>
      ipcRenderer.invoke('backend:regenerate-chapter', {
        session_id: sessionId,
        chapter_number: chapterNumber,
        expected_revision: expectedRevision,
        confirm: confirm || false,
        regeneration_instructions: regenerationInstructions || null,
        model_routing_mode: modelRoutingMode,
      }),
    endSession: () => ipcRenderer.invoke('backend:end-session'),
    getChronicleCustom: (saveId) =>
      ipcRenderer.invoke('backend:get-chronicle-custom', saveId ? { save_id: saveId } : {}),
    setChronicleCustom: (customInstructions, saveId) =>
      ipcRenderer.invoke('backend:set-chronicle-custom', {
        custom_instructions: customInstructions,
        ...(saveId ? { save_id: saveId } : {}),
      }),
    getSessionAdvisorCustom: () => ipcRenderer.invoke('backend:get-session-advisor-custom'),
    setSessionAdvisorCustom: (customInstructions, saveId) =>
      ipcRenderer.invoke('backend:set-session-advisor-custom', {
        custom_instructions: customInstructions,
        ...(saveId ? { save_id: saveId } : {}),
      }),
  },

  // Backend status events (sent from main process health checks)
  // Uses managed listener to prevent accumulation
  onBackendStatus: (callback) => {
    const cleanup = createManagedListener('backend-status', callback)
    try {
      if (latestBackendStatus !== undefined) callback(latestBackendStatus)
    } catch (error) {
      cleanup()
      throw error
    }
    return cleanup
  },

  // Updates
  getUpdateState: () => ipcRenderer.invoke('get-update-state'),
  checkForUpdate: () => ipcRenderer.invoke('check-for-update'),
  installUpdate: () => ipcRenderer.invoke('install-update'),
  // Uses managed listener to prevent accumulation
  onUpdateAvailable: (callback) => {
    return createManagedListener('update-available', callback)
  },
  onUpdateDownloaded: (callback) => {
    return createManagedListener('update-downloaded', callback)
  },
  onUpdateDownloadProgress: (callback) => {
    return createManagedListener('update-download-progress', callback)
  },
  onUpdateInstalling: (callback) => {
    return createManagedListener('update-installing', callback)
  },
  onUpdateError: (callback) => {
    return createManagedListener('update-error', callback)
  },

  // Discord OAuth (DISC-015: Settings UI for Discord integration)
  discord: {
    // Start OAuth PKCE flow - opens browser for user authorization
    connect: () => ipcRenderer.invoke('discord:connect'),
    // Stop waiting for the browser sign-in
    cancelConnect: () => ipcRenderer.invoke('discord:cancel-connect'),
    // Disconnect from Discord - clears tokens and relay connection
    disconnect: () => ipcRenderer.invoke('discord:disconnect'),
    // Get current Discord connection status (connected, username, etc.)
    status: () => ipcRenderer.invoke('discord:status'),
    // Relay connection management
    relayConnect: () => ipcRenderer.invoke('discord:relay-connect'),
    relayDisconnect: () => ipcRenderer.invoke('discord:relay-disconnect'),
    relayStatus: () => ipcRenderer.invoke('discord:relay-status'),
  },
  // Discord relay status events (WebSocket connection state changes)
  onDiscordRelayStatus: (callback) => {
    return createManagedListener('discord-relay-status', callback)
  },
  // Discord auth required event (when token expires and re-auth needed)
  onDiscordAuthRequired: (callback) => {
    return createManagedListener('discord-auth-required', callback)
  },

  // Onboarding
  onboarding: {
    getStatus: () => ipcRenderer.invoke('onboarding:status'),
    complete: () => ipcRenderer.invoke('onboarding:complete'),
    detectSaves: () => ipcRenderer.invoke('onboarding:detect-saves'),
    detectSavesInDir: (directory) => ipcRenderer.invoke('onboarding:detect-saves-in-dir', { directory }),
  },

  // Native window visibility & ergonomics
  getWindowVisible: () => ipcRenderer.invoke('window:get-visible'),
  isWindowHidden: () => hiddenByWindow,
  onWindowVisibilityChanged: (callback) => createManagedListener('window-visibility-changed', callback),
  compact: {
    preference: value => ipcRenderer.invoke('compact:preference', value),
    preview: () => ipcRenderer.invoke('compact:preview'),
    onCommand: callback => createManagedListener('compact:owner', callback),
    snapshot: (focus, state) => ipcRenderer.send('compact:snapshot', { focus, state }),
  },
  windowControls: {
    getAlwaysOnTop: () => ipcRenderer.invoke('window:get-always-on-top'),
    setAlwaysOnTop: (enabled) => ipcRenderer.invoke('window:set-always-on-top', { enabled: Boolean(enabled) }),
    onUiScaleChanged: (callback) => createManagedListener('window-ui-scale-changed', callback),
    onAlwaysOnTopChanged: (callback) => createManagedListener('window-always-on-top-changed', callback),
    getHotkeyStatus: action => ipcRenderer.invoke('window:get-hotkey-status', action),
    setAskAdvisorHotkey: accelerator => ipcRenderer.invoke('window:set-ask-advisor-hotkey', { accelerator }),
    onAskAdvisor: callback => {
      focusAdvisor = callback
      if (pendingAdvisorFocus !== undefined) {
        const deferFocus = pendingAdvisorFocus
        pendingAdvisorFocus = undefined
        callback(deferFocus)
      }
      return () => { if (focusAdvisor === callback) focusAdvisor = undefined }
    },
    setToggleHotkey: (accelerator) => ipcRenderer.invoke('window:set-toggle-hotkey', { accelerator }),
  },

  // Announcements
  announcements: {
    fetch: (forceRefresh = false) => ipcRenderer.invoke('announcements:fetch', { forceRefresh }),
    dismiss: (id) => ipcRenderer.invoke('announcements:dismiss', { id }),
    dismissMany: (ids) => ipcRenderer.invoke('announcements:dismiss-many', { ids }),
    undismiss: (id) => ipcRenderer.invoke('announcements:undismiss', { id }),
    resetDismissed: () => ipcRenderer.invoke('announcements:reset-dismissed'),
    getDismissed: () => ipcRenderer.invoke('announcements:get-dismissed'),
    getReadIds: () => ipcRenderer.invoke('announcements:get-read-ids'),
    markRead: (ids) => ipcRenderer.invoke('announcements:mark-read', { ids }),
    getLastRead: () => ipcRenderer.invoke('announcements:get-last-read'),
  },
  onAnnouncementsUpdated: (callback) => {
    return createManagedListener('announcements-updated', callback)
  },
})
