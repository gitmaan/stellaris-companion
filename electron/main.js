// Main process entry point
// Implements ELEC-002: Python subprocess management
// Implements ELEC-004: Settings IPC handlers (safeStorage + electron-store)
//
// Bundled Resources (see electron-builder.yml extraResources):
// - python-backend/: PyInstaller-bundled Python backend (stellaris-backend executable)
// - rust-parser/: Rust CLI parser binary (stellaris-parser) used by stellaris_companion/rust_bridge.py
//   The Rust parser handles Clausewitz save file parsing with proper edge case handling.

const { app, BrowserWindow, ipcMain, dialog, Tray, Menu, nativeImage, shell, safeStorage, screen, globalShortcut, powerMonitor, autoUpdater: nativeAutoUpdater } = require('electron')
const { clipboard } = require('electron')
const fs = require('fs')
const path = require('path')
const { spawn } = require('child_process')
const crypto = require('crypto')
const { pathToFileURL, fileURLToPath } = require('url')
const { createSettingsStore, normalizeModelRoutingMode, DEFAULT_MODEL_ROUTING_MODE } = require('./main/settingsStore')
const net = require('net')
const { autoUpdater } = require('electron-updater')

const { createBackendClient } = require('./main/backendClient')
const { createReportSaveService, registerReportSaveIpc } = require('./main/reportSaves')
const { createSaveDonationService, registerSaveDonationIpc } = require('./main/saveDonations')
const { createAnnouncementsService } = require('./main/announcements')
const { createHealthCheckManager } = require('./main/healthcheck')
const {
  buildHistoryUpgradeFailureDialog,
  extractHistoryUpgradeError,
  isHistoryDamaged,
  setAsideDamagedHistory,
} = require('./main/historyUpgrade')
const {
  getSaveDirCandidates: resolvePlatformSaveDirCandidates,
  selectDefaultSaveDir,
} = require('./main/savePaths')
const { DEFAULT_WINDOW_BOUNDS, sanitizeWindowBounds, recoverWindowBounds } = require('./main/windowBounds')
const {
  normalizeAlwaysOnTop,
  validateGlobalShortcutAccelerator,
  createGlobalHotkeyManager,
  formatTrayCampaignLabel,
  formatTrayTooltip,
} = require('./main/windowErgonomics')
const {
  createBackendReadyWatcher,
  createCrashRecoveryScheduler,
  createRestartSerializer,
  createSettingsApplier,
  differsOnlyInModel,
  terminateChildProcess,
  validateBackendHealthResponse,
  waitForQuitCleanup,
} = require('./main/backendLifecycle')
const { createSecretStorage } = require('./main/secureStorage')
const { createChatGPTService } = require('./main/chatgpt')
const { createChatGPTBridge } = require('./main/chatgptBridge')
const { registerChatGPTIpcHandlers } = require('./main/ipc/chatgpt')
const {
  applyUpdateChannel,
  normalizeUpdateChannel,
  registerUpdateIpcHandlers,
  setupAutoUpdater,
  wireAutoUpdaterEvents,
} = require('./main/updates')
const { registerCompactAdvisor } = require('./main/compactAdvisor')
const { registerBackendIpcHandlers } = require('./main/ipc/backend')
const { registerSettingsIpcHandlers } = require('./main/ipc/settings')
const { createOpenRouterOAuth } = require('./main/openRouterOAuth')
const { registerExportIpcHandlers } = require('./main/ipc/export')
const { nativeText } = require('./main/nativeI18n')
const { DEFAULT_LANGUAGE, normalizeLanguage, resolveLanguage: resolveLanguageForLocale, changesBackendConfiguration, trayCacheKey } = require('./main/language')
const {
  createChroniclePublishingService,
  registerChroniclePublishingIpcHandlers,
} = require('./main/ipc/chroniclePublishing')
const { registerAnnouncementsIpcHandlers } = require('./main/ipc/announcements')
const { registerMcpRelayIpcHandlers } = require('./main/ipc/mcpRelay')
const { createMcpRelayService } = require('./main/mcpRelay')
const { createDiscordOAuth } = require('./main/discord/oauth')
const { createDiscordRelay } = require('./main/discord/relay')
const { registerDiscordIpcHandlers } = require('./main/ipc/discord')
const {
  computeCustomApiKeyUpdate,
  DEFAULT_ADVISOR_PROVIDER,
  discoverAdvisorModels,
  getAdvisorProviderBaseUrl,
  getProviderUrlOrigin,
  isFixedPresetProvider,
  normalizeAdvisorProvider,
  normalizeProviderBaseUrl,
  parseStoredCustomApiKey,
  resolveBoundCustomApiKey,
  serializeBoundCustomApiKey,
  testAdvisorModel,
} = require('./main/advisorProviders')

const IS_DEV = process.env.NODE_ENV === 'development'
const IS_E2E = process.env.E2E === '1'
// Playwright's debugger can read this lazy global while fetch is loading, which breaks fetch for good.
if (IS_E2E) void globalThis.performance
// Local journeys must not steal the desktop. Opt in to visible windows for
// interactive debugging or for CI running inside its own virtual display.
const E2E_HIDDEN = IS_E2E && process.env.E2E_SHOW_WINDOWS !== '1'
if (E2E_HIDDEN && process.platform === 'darwin') app.setActivationPolicy('accessory')

function tNative(key, values) {
  let locale = 'en'
  try { locale = getResolvedLanguageSetting() } catch { /* store may not exist during a crash */ }
  return nativeText(locale, key, values)
}

function parsePositiveIntEnv(name, fallback) {
  const raw = process.env[name]
  if (!raw) return fallback
  const parsed = Number.parseInt(raw, 10)
  return Number.isFinite(parsed) && parsed > 0 ? parsed : fallback
}

const E2E_USER_DATA_DIR = IS_E2E && process.env.E2E_USER_DATA_DIR
  ? path.resolve(process.env.E2E_USER_DATA_DIR)
  : null
const E2E_SKIP_BACKEND_AUTOSTART = IS_E2E && process.env.E2E_SKIP_BACKEND_AUTOSTART === '1'
const E2E_BACKEND_CONFIGURED = IS_E2E && process.env.E2E_BACKEND_CONFIGURED === '1'
const E2E_ONBOARDING_COMPLETE = IS_E2E && process.env.E2E_ONBOARDING_COMPLETE === '1'

if (E2E_USER_DATA_DIR) {
  try {
    fs.mkdirSync(E2E_USER_DATA_DIR, { recursive: true })
    app.setPath('userData', E2E_USER_DATA_DIR)
  } catch (e) {
    console.error('Failed to configure E2E userData path:', e)
  }
}

// Global process error handlers (ELEC-xxx: diagnostics)
// Prevent silent failures in production builds.
let hasShownFatalErrorDialog = false
process.on('uncaughtException', async (err) => {
  console.error('Uncaught exception in main process:', err)
  if (!E2E_HIDDEN && !hasShownFatalErrorDialog && app?.isReady?.()) {
    hasShownFatalErrorDialog = true
    try {
      await dialog.showMessageBox({
        type: 'error',
        title: tNative('crash.title'),
        message: tNative('crash.message'),
        detail: err?.stack || String(err),
      })
    } catch (e) {
      // Ignore dialog errors
    }
  }
  try {
    app.quit()
  } catch (e) {
    // ignore
  }
})

process.on('unhandledRejection', (reason) => {
  console.error('Unhandled promise rejection in main process:', reason)
})

// Single-instance lock to prevent multiple Electron shells fighting over ports / subprocesses.
// In development, skip this to avoid focusing a hidden production instance (tray mode),
// which makes it look like code/CSS changes aren't taking effect.
if (!IS_DEV && !IS_E2E) {
  const gotSingleInstanceLock = app.requestSingleInstanceLock()
  if (!gotSingleInstanceLock) {
    app.quit()
    return
  }
}

// Secrets use Electron safeStorage when the selected OS backend protects data
// at rest. Environments without protected storage keep secrets in memory only.
const SECRET_STORE_KEYS = {
  googleApiKey: 'secrets.google-api-key',
  openRouterApiKey: 'secrets.openrouter-api-key',
  deepSeekApiKey: 'secrets.deepseek-api-key',
  customProviderApiKey: 'secrets.custom-provider-api-key',
  discordToken: 'secrets.discord-token',
  discordAccessToken: 'secrets.discord-access-token',
  discordRefreshToken: 'secrets.discord-refresh-token',
  chroniclePublisherSecret: 'secrets.chronicle-publisher-secret',
}

// Initialize electron-store for non-secret settings
let damagedSettingsFile = null
const store = createSettingsStore({
  cwd: app.getPath('userData'),
  onDamaged: (file) => {
    damagedSettingsFile = file
    console.error('Settings could not be read. The damaged file was kept as', file)
  },
  defaults: {
    // Save directory (folder) containing Stellaris "save games".
    // NOTE: Legacy key was `savePath` (directory), which is migrated on startup.
    saveDir: '',
    lastSaveFilePath: '',
    // Deprecated legacy key (kept only to avoid surprising defaults during migration).
    savePath: '',
    // Anonymous ID for rate-limiting and de-duping reports (no personal data).
    installId: '',
    // Accountless Chronicle publishing identity and save-to-publication receipts.
    chroniclePublisherId: '',
    chroniclePublications: [],
    discordEnabled: false,
    alwaysOnTop: false,
    toggleHotkey: '',
    askAdvisorHotkey: '',
    uiScale: 1,
    uiTheme: 'stellaris-cyan',
    chronicleRefreshMode: 'balanced',
    language: 'system',
    resolvedLanguage: 'en',
    hasCompletedOnboarding: false,
    // Window state persistence
    windowState: {
      width: 1000,
      height: 700,
      x: undefined,
      y: undefined,
    },
    // Announcements
    announcementsDismissed: [],
    announcementsCache: null,
    announcementsLastRead: 0,
  },
})

const secretStorage = createSecretStorage({
  safeStorage,
  store,
  // Without it, published Chronicles can no longer be changed or removed.
  irreplaceableKeys: [SECRET_STORE_KEYS.chroniclePublisherSecret],
})
const getSecret = key => secretStorage.getSecret(key)
const setSecret = (key, value, options) => secretStorage.setSecret(key, value, options)

const chatgptService = createChatGPTService({
  store, getSecret, setSecret, openExternal: url => shell.openExternal(url),
  onChange: status => { if (mainWindow && !mainWindow.isDestroyed()) mainWindow.webContents.send('chatgpt:changed', status) },
  // Test fixtures are unreachable from packaged applications.
  ...(IS_E2E && !app.isPackaged && process.env.NODE_ENV === 'test' && process.env.E2E_CHATGPT_MOCK === '1'
    ? require('./e2e/helpers/chatgptFixture').createChatGPTFixture() : {}),
})
const chatgptBridge = createChatGPTBridge(chatgptService)

const announcementsService = createAnnouncementsService({ app, store })

function migrateLegacySavePathToSaveDir() {
  const saveDir = store.get('saveDir', '')
  const legacySavePath = store.get('savePath', '')

  if ((!saveDir || saveDir.trim() === '') && legacySavePath && legacySavePath.trim() !== '') {
    store.set('saveDir', legacySavePath)
  }

  // Drop the legacy key so future code doesn't accidentally rely on it.
  if (legacySavePath && legacySavePath.trim() !== '') {
    store.delete('savePath')
  }
}

migrateLegacySavePathToSaveDir()

function ensureInstallId() {
  const current = store.get('installId', '')
  if (typeof current === 'string' && current.trim() !== '') return current

  let next = ''
  try {
    next = crypto.randomUUID()
  } catch {
    next = crypto.randomBytes(16).toString('hex')
  }
  store.set('installId', next)
  return next
}

ensureInstallId()

// Configuration
const BACKEND_HOST = '127.0.0.1'
const DEFAULT_BACKEND_PORT = (() => {
  const raw = process.env.STELLARIS_API_PORT
  const parsed = raw ? Number.parseInt(raw, 10) : 8742
  return Number.isFinite(parsed) && parsed > 0 && parsed <= 65535 ? parsed : 8742
})()
const HAS_EXPLICIT_BACKEND_PORT = Boolean(process.env.STELLARIS_API_PORT)
const HEALTH_CHECK_INTERVAL = parsePositiveIntEnv('E2E_HEALTH_CHECK_INTERVAL_MS', 5000)
const HEALTH_CHECK_LOADING_INTERVAL = 500
const HEALTH_CHECK_TIMEOUT = parsePositiveIntEnv('E2E_HEALTH_CHECK_TIMEOUT_MS', 30000)
const HEALTH_CHECK_REQUEST_TIMEOUT = parsePositiveIntEnv('E2E_HEALTH_CHECK_REQUEST_TIMEOUT_MS', 4000)
const HEALTH_CHECK_FAIL_THRESHOLD = parsePositiveIntEnv('E2E_HEALTH_CHECK_FAIL_THRESHOLD', 2)
const UI_SCALE_PRESETS = [1, 1.1, 1.25, 1.4]
const DEFAULT_UI_SCALE = 1
const UI_THEME_PRESETS = ['stellaris-cyan', 'tactica-green', 'command-amber']
const DEFAULT_UI_THEME = 'stellaris-cyan'
const CHRONICLE_REFRESH_MODE_PRESETS = ['balanced', 'enhanced', 'manual']
const DEFAULT_CHRONICLE_REFRESH_MODE = 'balanced'

// Discord configuration (DISC-007)
// These are set via environment or will use defaults for development
const DISCORD_CLIENT_ID = process.env.DISCORD_CLIENT_ID || '1460412463282524231'
const DISCORD_RELAY_URL = process.env.DISCORD_RELAY_URL || 'https://relay.galacticfilingcabinet.com'

// State
let mainWindow = null
let pythonProcess = null
// Why the backend last exited unexpectedly: 'crash' or 'history_upgrade_failed'.
let lastBackendExitReason = 'crash'
let authToken = null
let backendPort = E2E_SKIP_BACKEND_AUTOSTART ? DEFAULT_BACKEND_PORT : null
let backendInstanceNonce = null
let backendReadyPromise = null
// The settings the running backend uses, as environment variables.
let backendEnv = null
let isQuitting = false
let isQuittingForUpdate = false
let tray = null
let pendingAdvisorFocus = false
let nativeDialogCount = 0

// Queue a single focus request while a native file picker has control.
async function withNativeDialog(show) {
  nativeDialogCount++
  try {
    return await show()
  } finally {
    nativeDialogCount--
    if (!nativeDialogCount && !isQuitting) deliverAdvisorFocus()
  }
}
let lastTrayStatus = null // Track last status to avoid rebuilding menu unnecessarily
let backendConfigured = E2E_BACKEND_CONFIGURED
let lastBackendConnected = false
let lastBackendStatusPayload = null

/**
 * Generate a random auth token for this session.
 * The token is used to authenticate requests to the Python backend.
 */
function generateAuthToken() {
  return crypto.randomBytes(32).toString('hex')
}

/**
 * Get the path to the Python executable.
 * In development, uses system Python. In production, uses bundled backend.
 */
function getPythonPath() {
  if (app.isPackaged) {
    // In packaged app, use bundled Python backend
    const resourcePath = process.resourcesPath
    if (process.platform === 'win32') {
      return path.join(resourcePath, 'python-backend', 'stellaris-backend.exe')
    } else {
      return path.join(resourcePath, 'python-backend', 'stellaris-backend')
    }
  } else {
    // In development, support both uv's .venv convention and the legacy venv.
    const venvRoots = ['.venv', 'venv'].map(name => path.join(__dirname, '..', name))
    const venvPythonCandidates = venvRoots.flatMap(venvRoot => (
      process.platform === 'win32'
        ? [
          path.join(venvRoot, 'Scripts', 'python.exe'),
          path.join(venvRoot, 'Scripts', 'python'),
        ]
        : [
          path.join(venvRoot, 'bin', 'python3'),
          path.join(venvRoot, 'bin', 'python'),
        ]
    ))

    for (const candidate of venvPythonCandidates) {
      if (fs.existsSync(candidate)) return candidate
    }

    // Use python3 on Unix (python may not exist on macOS)
    return process.platform === 'win32' ? 'python' : 'python3'
  }
}

/**
 * Build environment variables for the Python backend.
 * @param {Object} settings - User settings
 * @returns {Object} Environment variables
 */
function buildBackendEnv(settings, { instanceNonce = null } = {}) {
  const env = {
    ...process.env,
    STELLARIS_API_TOKEN: authToken,
    // DB path uses app data directory for persistence
    STELLARIS_DB_PATH: path.join(app.getPath('userData'), 'stellaris_history.db'),
    // Log path uses app data directory for persistence + rotation
    STELLARIS_LOG_DIR: path.join(app.getPath('userData'), 'logs'),
  }
  delete env.GOOGLE_GEMINI_BASE_URL
  delete env.GEMINI_BASE_URL
  if (instanceNonce) {
    env.STELLARIS_BACKEND_INSTANCE_NONCE = instanceNonce
  } else {
    delete env.STELLARIS_BACKEND_INSTANCE_NONCE
  }

  // Add Google API key if provided
  if (settings.googleApiKey) {
    env.GOOGLE_API_KEY = settings.googleApiKey
  }

  const advisorProvider = normalizeAdvisorProvider(settings.advisorProvider)
  delete env.STELLARIS_ADVISOR_MODEL
  delete env.STELLARIS_ADVISOR_BASE_URL
  delete env.STELLARIS_ADVISOR_API_KEY
  delete env.STELLARIS_CHATGPT_BRIDGE_URL
  delete env.STELLARIS_CHATGPT_BRIDGE_TOKEN
  env.STELLARIS_ADVISOR_PROVIDER = advisorProvider
  if (settings.advisorModel) {
    env.STELLARIS_ADVISOR_MODEL = String(settings.advisorModel).trim()
  }
  let advisorBaseUrl = ''
  try {
    advisorBaseUrl = getAdvisorProviderBaseUrl(advisorProvider, settings.advisorBaseUrl)
  } catch (error) {
    console.warn('Ignoring invalid Advisor provider URL:', error instanceof Error ? error.message : error)
  }
  if (advisorBaseUrl) {
    env.STELLARIS_ADVISOR_BASE_URL = advisorBaseUrl
  }
  const advisorApiKey = advisorProvider === 'openrouter'
    ? settings.openRouterApiKey
    : advisorProvider === 'deepseek'
      ? settings.deepSeekApiKey
      : ['custom', 'ollama', 'lm_studio'].includes(advisorProvider)
        ? resolveBoundCustomApiKey({
          provider: advisorProvider,
          targetBaseUrl: advisorBaseUrl,
          storedApiKey: settings.customProviderApiKey,
        })
        : ''
  if (advisorApiKey) {
    env.STELLARIS_ADVISOR_API_KEY = advisorApiKey
  }
  if (advisorProvider === 'chatgpt' && chatgptService.status().ready) {
    const bridge = chatgptBridge.connection()
    env.STELLARIS_CHATGPT_BRIDGE_URL = bridge.url
    env.STELLARIS_CHATGPT_BRIDGE_TOKEN = bridge.token
    env.STELLARIS_ADVISOR_MODEL = chatgptService.status().model
  }

  env.STELLARIS_MODEL_ROUTING_MODE = normalizeModelRoutingMode(settings.modelRoutingMode)

  // Multiplayer player-empire selection. In MP saves the `player` block lists
  // every human player; without an override the backend defaults to the first
  // entry (often the host). These let the user pin their own empire.
  if (settings.playerName) {
    env.STELLARIS_PLAYER_NAME = String(settings.playerName)
  }
  if (settings.playerCountryId !== undefined && settings.playerCountryId !== null
      && String(settings.playerCountryId).trim() !== '') {
    env.STELLARIS_PLAYER_COUNTRY_ID = String(settings.playerCountryId).trim()
  }

  // Pass STELLARIS_SAVE_DIR only when the user explicitly configured a directory.
  // Otherwise let Python discover and watch all platform save directories (native, Proton, Steam)
  // so switching installs never pins discovery to an older folder.
  delete env.STELLARIS_SAVE_DIR
  const explicitSaveDir = settings?.saveDir || settings?.savePath || ''
  if (explicitSaveDir) {
    env.STELLARIS_SAVE_DIR = explicitSaveDir
  }

  // Provide the last loaded save as a resume hint only; the backend compares it
  // against the newest save in STELLARIS_SAVE_DIR so newer offline saves always win.
  delete env.STELLARIS_LAST_SAVE_PATH
  if (settings.lastSaveFilePath) {
    env.STELLARIS_LAST_SAVE_PATH = settings.lastSaveFilePath
  }

  return env
}

/**
 * Start the Python backend process.
 * @param {Object} settings - User settings containing API keys
 */
function startPythonBackend(settings) {
  if (pythonProcess) {
    console.log('Python backend already running')
    return pythonProcess
  }

  const pythonPath = getPythonPath()
  const nonce = crypto.randomBytes(16).toString('hex')
  backendInstanceNonce = nonce
  const spawnPort = HAS_EXPLICIT_BACKEND_PORT ? DEFAULT_BACKEND_PORT : 0
  backendPort = null
  const env = buildBackendEnv(settings, { instanceNonce: nonce })
  backendEnv = { ...env }

  let args = []
  if (app.isPackaged) {
    // Packaged app runs the bundled executable directly
    args = ['--host', BACKEND_HOST, '--port', String(spawnPort), '--parent-pid', String(process.pid)]
  } else {
    // Development runs the backend as a module so imports resolve naturally.
    // Note: Electron dev runs with cwd = electron/, so we set PYTHONPATH to repo root.
    env.PYTHONPATH = [
      path.join(__dirname, '..'),
      env.PYTHONPATH,
    ]
      .filter(Boolean)
      .join(process.platform === 'win32' ? ';' : ':')

    args = ['-m', 'backend.electron_main', '--host', BACKEND_HOST, '--port', String(spawnPort), '--parent-pid', String(process.pid)]
  }

  console.log(`Starting Python backend: ${pythonPath} ${args.join(' ')}`)

  const child = spawn(pythonPath, args, {
    env,
    stdio: ['ignore', 'pipe', 'pipe'],
    // Hide child console windows on Windows (prevents cmd popups during backend lifecycle).
    windowsHide: true,
    // Detach on Unix so we can kill the whole process group with -pid
    detached: process.platform !== 'win32',
  })
  pythonProcess = child
  backendReadyPromise = createBackendReadyWatcher({
    expectedNonce: nonce,
    timeoutMs: 0,
    child,
    onReady: (ready) => {
      if (pythonProcess === child && ready?.port) {
        backendPort = ready.port
        if (!isQuitting && !isQuittingForUpdate) {
          startHealthCheck()
        }
      }
    },
  }).catch(() => null)

  let startupStderr = ''

  child.stdout.on('data', (data) => {
    console.log(`[Python] ${data.toString().trim()}`)
    if (pythonProcess === child && data.includes('STELLARIS_SAVE_DETECTED')) healthCheckManager.checkNow()
  })

  child.stderr.on('data', (data) => {
    const chunk = data.toString()
    startupStderr = `${startupStderr}${chunk}`.slice(-32768)
    console.error(`[Python Error] ${chunk.trim()}`)
  })

  child.on('error', (err) => {
    console.error('Failed to start Python backend:', err)
    if (pythonProcess === child) {
      healthCheckManager.stop()
      lastBackendConnected = false
      updateTrayMenu()
      pythonProcess = null
      backendInstanceNonce = null
      backendReadyPromise = null
      if (!E2E_SKIP_BACKEND_AUTOSTART) {
        backendPort = null
      }
    }
  })

  child.on('exit', (code, signal) => {
    console.log(`Python backend exited with code ${code}, signal ${signal}`)
    if (pythonProcess !== child) {
      return
    }
    healthCheckManager.stop()
    lastBackendConnected = false
    updateTrayMenu()
    pythonProcess = null
    backendInstanceNonce = null
    backendReadyPromise = null
    if (!E2E_SKIP_BACKEND_AUTOSTART) {
      backendPort = null
    }

    // If not quitting, notify renderer of disconnect and schedule bounded crash recovery.
    if (!isQuitting) {
      const historyUpgradeError = extractHistoryUpgradeError(startupStderr)
      const historyDamaged = !historyUpgradeError && isHistoryDamaged(startupStderr)
      lastBackendExitReason = historyDamaged
        ? 'history_damaged'
        : historyUpgradeError ? 'history_upgrade_failed' : 'crash'
      if (mainWindow && !mainWindow.isDestroyed()) {
        const statusPayload = {
          connected: false,
          backend_configured: backendConfigured,
          ...(historyUpgradeError
            ? { code: 'history_upgrade_failed', error: historyUpgradeError }
            : {}),
        }
        lastBackendStatusPayload = statusPayload
        mainWindow.webContents.send('backend-status', statusPayload)

        if (historyUpgradeError) {
          withNativeDialog(() => dialog.showMessageBox(
            mainWindow,
            buildHistoryUpgradeFailureDialog(historyUpgradeError),
          )).catch((error) => {
            console.error('Failed to show campaign-history upgrade error:', error)
          })
        }
      }

      if (historyDamaged) offerNewHistory()
      if (!historyUpgradeError && !historyDamaged && !E2E_SKIP_BACKEND_AUTOSTART) {
        backendCrashRecovery.handleUnexpectedExit({ reason: 'crash' })
      }
    }
  })

  return child
}

let offeringNewHistory = false

/** The history file cannot be read. Keep it, and start a new one only if the player agrees. */
async function offerNewHistory() {
  if (offeringNewHistory) return
  offeringNewHistory = true
  const dbPath = path.join(app.getPath('userData'), 'stellaris_history.db')
  try {
    const options = {
      type: 'error',
      title: tNative('damaged.historyTitle'),
      message: tNative('damaged.historyMessage'),
      detail: `${tNative('damaged.historyDetail')}\n\n${dbPath}`,
      buttons: [tNative('damaged.notNow'), tNative('damaged.startNew')],
      defaultId: 0,
      cancelId: 0,
    }
    const { response } = await withNativeDialog(() => (
      mainWindow && !mainWindow.isDestroyed()
        ? dialog.showMessageBox(mainWindow, options)
        : dialog.showMessageBox(options)
    ))
    if (response !== 1 || isQuitting) return
    // A restart the player asked for meanwhile may still have the file open.
    await stopPythonBackend()
    console.warn('Damaged campaign history kept as', setAsideDamagedHistory(dbPath))
    backendCrashRecovery.reset()
    await restartPythonBackend(await getSettingsWithSecrets())
  } catch (error) {
    console.error('Could not start a new campaign history:', error)
  } finally {
    offeringNewHistory = false
  }
}

/**
 * Stop the Python backend process.
 */
function stopPythonBackend() {
  if (!pythonProcess) {
    backendInstanceNonce = null
    backendReadyPromise = null
    if (!E2E_SKIP_BACKEND_AUTOSTART) {
      backendPort = null
    }
    return Promise.resolve()
  }

  console.log('Stopping Python backend...')

  healthCheckManager.stop()

  const child = pythonProcess
  pythonProcess = null
  backendInstanceNonce = null
  backendReadyPromise = null
  if (!E2E_SKIP_BACKEND_AUTOSTART) {
    backendPort = null
  }

  return terminateChildProcess(child)
}

const backendRestartSerializer = createRestartSerializer({
  stopBackend: stopPythonBackend,
  startBackend: async (settings) => {
    const child = startPythonBackend(settings)
    const ready = await waitForBackendReady(HEALTH_CHECK_TIMEOUT, child)
    if (!ready) {
      throw new Error('Python backend failed to become ready')
    }
  },
  startHealthCheck: () => {
    if (pythonProcess || E2E_SKIP_BACKEND_AUTOSTART) {
      startHealthCheck()
    }
  },
  isQuitting: () => isQuitting,
  restartDelayMs: 500,
})

const backendCrashRecovery = createCrashRecoveryScheduler({
  restartBackend: (settings) => restartPythonBackend(settings),
  getSettings: () => getSettingsWithSecrets(),
  isQuitting: () => isQuitting,
  isRestartInFlight: () => backendRestartSerializer.isInFlight(),
  onScheduled: ({ attempt, maxAttempts, delayMs }) => {
    console.warn(`Python backend exited unexpectedly; scheduling restart ${attempt}/${maxAttempts} in ${delayMs}ms`)
  },
  onExhausted: ({ attempts }) => {
    console.error(`Python backend crash recovery exhausted after ${attempts} attempts; waiting for manual restart`)
  },
  onRestartError: (error) => {
    console.error('Automatic Python backend restart failed:', error)
  },
})

/**
 * Restart the Python backend with new settings (serialized; latest settings win).
 * @param {Object} settings - New settings
 */
function restartPythonBackend(settings) {
  backendCrashRecovery.cancel()
  return backendRestartSerializer.restart(settings)
}

/**
 * A replacement backend that exits before it is ready is not treated as a crash
 * while its restart is in flight. Once that restart has failed, hand it to crash
 * recovery so it is retried with backoff instead of staying offline.
 */
function retryAfterFailedRestart() {
  if (isQuitting || E2E_SKIP_BACKEND_AUTOSTART || pythonProcess) return
  backendCrashRecovery.handleUnexpectedExit({ reason: lastBackendExitReason })
}

const backendClient = createBackendClient({
  host: BACKEND_HOST,
  getPort: () => backendPort,
  getAuthToken: () => authToken,
})

// Compatibility wrappers (preserve existing call sites + export shape)
async function callBackendApiOrThrow(endpoint, options = {}) {
  return backendClient.callBackendApiOrThrow(endpoint, options)
}

async function callBackendApiEnvelope(endpoint, options = {}) {
  return backendClient.callBackendApiEnvelope(endpoint, options)
}

// =============================================================================
// Discord wiring (DISC-007 / DISC-008 / DISC-011)
// =============================================================================

const discordOAuth = createDiscordOAuth({
  clientId: DISCORD_CLIENT_ID,
  shell,
  store,
  getSecret,
  setSecret,
  secretKeys: {
    accessToken: SECRET_STORE_KEYS.discordAccessToken,
    refreshToken: SECRET_STORE_KEYS.discordRefreshToken,
  },
})

const discordRelay = createDiscordRelay({
  relayUrl: DISCORD_RELAY_URL,
  getMainWindow: () => mainWindow,
  callBackendApiOrThrow,
  getDiscordTokens: () => discordOAuth.getDiscordTokens(),
  ensureValidTokens: (options) => discordOAuth.ensureValidTokens(options),
  getResolvedLanguage: getResolvedLanguageSetting,
  getActiveCampaignMeta: () => {
    if (!lastBackendConnected || !lastBackendStatusPayload?.save_loaded) return null
    return {
      empireName: typeof lastBackendStatusPayload.empire_name === 'string'
        ? lastBackendStatusPayload.empire_name
        : '',
      gameDate: typeof lastBackendStatusPayload.game_date === 'string'
        ? lastBackendStatusPayload.game_date
        : '',
      saveId: typeof lastBackendStatusPayload.save_id === 'string'
        ? lastBackendStatusPayload.save_id
        : '',
    }
  },
})

discordOAuth.setOnConnected(async () => {
  await discordRelay.startDiscordRelayIfConnected()
})

async function checkBackendHealth() {
  const health = await callBackendApiOrThrow('/api/health', { timeoutMs: HEALTH_CHECK_REQUEST_TIMEOUT })
  return validateBackendHealthResponse(health, { expectedNonce: backendInstanceNonce })
}

const healthCheckManager = createHealthCheckManager({
  checkBackendHealth,
  getMainWindow: () => (mainWindow && !mainWindow.isDestroyed() ? mainWindow : null),
  getBackendConfigured: () => backendConfigured,
  onStatusPayload: (payload) => {
    lastBackendConnected = !!payload.connected
    lastBackendStatusPayload = payload
    if (payload.connected) {
      backendCrashRecovery.notifyHealthy()
    }

    // Cache the last successfully loaded save file so future launches can skip directory scans.
    const currentSavePath = payload?.ingestion?.current_save_path
    if (typeof currentSavePath === 'string' && currentSavePath.endsWith('.sav')) {
      const previous = store.get('lastSaveFilePath', '')
      if (currentSavePath && currentSavePath !== previous) {
        try {
          const fs = require('fs')
          if (fs.existsSync(currentSavePath)) {
            store.set('lastSaveFilePath', currentSavePath)
          }
        } catch {
          // Ignore cache write errors
        }
      }
    }
  },
  updateTrayMenu,
  intervalMs: HEALTH_CHECK_INTERVAL,
  loadingIntervalMs: HEALTH_CHECK_LOADING_INTERVAL,
  failThreshold: HEALTH_CHECK_FAIL_THRESHOLD,
})

function listenOnce(port) {
  return new Promise((resolve) => {
    const server = net.createServer()
    server.unref()
    server.once('error', () => resolve(null))
    server.listen({ host: BACKEND_HOST, port }, () => {
      const address = server.address()
      const assignedPort = typeof address === 'object' && address ? address.port : null
      server.close(() => resolve(assignedPort))
    })
  })
}

async function findAvailablePort(preferredPort) {
  const start = Number.isFinite(preferredPort) ? preferredPort : 8742
  const attempts = 20
  for (let offset = 0; offset < attempts; offset++) {
    const candidate = start + offset
    if (candidate > 65535) break
    const bound = await listenOnce(candidate)
    if (bound === candidate) return candidate
  }

  const ephemeral = await listenOnce(0)
  if (!ephemeral) {
    throw new Error('Failed to find an available port for backend')
  }
  return ephemeral
}

/**
 * Wait for the backend to become healthy.
 * @param {number} timeout - Timeout in milliseconds
 * @returns {Promise<boolean>} True if healthy, false if timeout
 */
async function waitForBackendReady(timeout = HEALTH_CHECK_TIMEOUT, expectedChild = null) {
  const startTime = Date.now()
  const checkInterval = 500 // Check every 500ms

  if (backendReadyPromise) {
    const remainingMs = Math.max(0, timeout - (Date.now() - startTime))
    await Promise.race([
      backendReadyPromise,
      new Promise((resolve) => setTimeout(resolve, remainingMs)),
    ])
  }

  while (Date.now() - startTime < timeout) {
    if (expectedChild && (expectedChild.exitCode !== null || expectedChild.signalCode !== null)) {
      console.error('Python backend process exited before becoming ready')
      return false
    }
    try {
      await checkBackendHealth()
      console.log('Backend is ready')
      return true
    } catch (e) {
      // Not ready yet, wait and retry
      await new Promise((resolve) => setTimeout(resolve, checkInterval))
    }
  }

  console.error('Backend health check timed out')
  return false
}

/**
 * Start periodic health checks.
 */
function startHealthCheck() {
  healthCheckManager.start()
}

/**
 * Mask a secret key for display (show first 4 chars and last 4 chars).
 * @param {string} key - The secret key
 * @returns {string} Masked key like "abcd...wxyz" or empty if not set
 */
function maskSecret(key) {
  if (!key) return ''
  if (key.length < 12) return '****...****'
  return `${key.substring(0, 4)}...${key.substring(key.length - 4)}`
}

/**
 * Validate that an IPC event comes from a trusted origin.
 * @param {Electron.IpcMainInvokeEvent} event - The IPC event
 * @throws {Error} If the sender origin is not trusted
 */
function normalizeLocalPath(filePath) {
  const normalized = path.normalize(filePath)
  return process.platform === 'win32' ? normalized.toLowerCase() : normalized
}

function getPackagedRendererEntryPath() {
  return path.join(__dirname, 'renderer', 'dist', 'index.html')
}

const DEV_RENDERER_ORIGIN = 'http://localhost:5173'

function isTrustedRendererUrl(candidateUrl) {
  if (!candidateUrl || typeof candidateUrl !== 'string') return false
  if (IS_DEV) {
    try {
      return new URL(candidateUrl).origin === DEV_RENDERER_ORIGIN
    } catch {
      return false
    }
  }
  try {
    const candidatePath = normalizeLocalPath(fileURLToPath(candidateUrl))
    const trustedPath = normalizeLocalPath(getPackagedRendererEntryPath())
    return candidatePath === trustedPath
  } catch {
    return false
  }
}

function validateSender(event) {
  const senderUrl = event.senderFrame?.url
  if (!senderUrl) {
    throw new Error('IPC sender validation failed: no sender URL')
  }

  if (!isTrustedRendererUrl(senderUrl)) {
    throw new Error(`IPC sender validation failed: untrusted origin ${senderUrl}`)
  }

  if (!mainWindow || mainWindow.isDestroyed()) {
    throw new Error('IPC sender validation failed: main window unavailable')
  }

  if (event.sender !== mainWindow.webContents) {
    throw new Error('IPC sender validation failed: unexpected webContents sender')
  }

  const trustedMainFrame = mainWindow.webContents.mainFrame
  if (trustedMainFrame && event.senderFrame && event.senderFrame.routingId !== trustedMainFrame.routingId) {
    throw new Error('IPC sender validation failed: unexpected frame sender')
  }
}

/**
 * Normalize UI scale to one of the supported presets.
 * @param {unknown} rawValue
 * @returns {number}
 */
function normalizeUiScale(rawValue) {
  const value = Number(rawValue)
  if (!Number.isFinite(value)) return DEFAULT_UI_SCALE

  let nearest = UI_SCALE_PRESETS[0]
  let nearestDelta = Math.abs(value - nearest)

  for (const preset of UI_SCALE_PRESETS) {
    const delta = Math.abs(value - preset)
    if (delta < nearestDelta) {
      nearest = preset
      nearestDelta = delta
    }
  }

  return nearest
}

function getUiScaleSetting() {
  return normalizeUiScale(store.get('uiScale', DEFAULT_UI_SCALE))
}

function normalizeUiTheme(rawValue) {
  if (typeof rawValue !== 'string') return DEFAULT_UI_THEME
  if (rawValue === 'tactica-phosphor') return 'tactica-green'
  return UI_THEME_PRESETS.includes(rawValue) ? rawValue : DEFAULT_UI_THEME
}

function getUiThemeSetting() {
  return normalizeUiTheme(store.get('uiTheme', DEFAULT_UI_THEME))
}

function normalizeChronicleRefreshMode(rawValue) {
  if (typeof rawValue !== 'string') return DEFAULT_CHRONICLE_REFRESH_MODE
  return CHRONICLE_REFRESH_MODE_PRESETS.includes(rawValue)
    ? rawValue
    : DEFAULT_CHRONICLE_REFRESH_MODE
}

function getChronicleRefreshModeSetting() {
  return normalizeChronicleRefreshMode(
    store.get('chronicleRefreshMode', DEFAULT_CHRONICLE_REFRESH_MODE),
  )
}

function getModelRoutingModeSetting() {
  return normalizeModelRoutingMode(store.get('modelRoutingMode', DEFAULT_MODEL_ROUTING_MODE))
}

function resolveLanguage(language) {
  let appLocale = ''
  try {
    appLocale = app.getLocale()
  } catch {
    appLocale = ''
  }
  return resolveLanguageForLocale(language, appLocale)
}

function getLanguageSetting() {
  return normalizeLanguage(store.get('language', DEFAULT_LANGUAGE))
}

function getResolvedLanguageSetting() {
  const resolved = resolveLanguage(getLanguageSetting())
  if (store.get('resolvedLanguage') !== resolved) store.set('resolvedLanguage', resolved)
  return resolved
}

function getUpdateChannelSetting() {
  return normalizeUpdateChannel(store.get('updateChannel'), app.getVersion())
}

function getAlwaysOnTopSetting() {
  return normalizeAlwaysOnTop(store.get('alwaysOnTop', false))
}

function getToggleHotkeySetting() {
  const validated = validateGlobalShortcutAccelerator(store.get('toggleHotkey', ''))
  return validated.valid ? validated.accelerator : ''
}

function applyAlwaysOnTopToWindow(targetWindow = mainWindow) {
  if (E2E_HIDDEN || !targetWindow || targetWindow.isDestroyed()) return
  targetWindow.setAlwaysOnTop(getAlwaysOnTopSetting())
}

function setAlwaysOnTopSetting(enabled) {
  const normalized = normalizeAlwaysOnTop(enabled)
  store.set('alwaysOnTop', normalized)
  applyAlwaysOnTopToWindow(mainWindow)
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.webContents.send('window-always-on-top-changed', normalized)
  }
  updateTrayMenu()
  return normalized
}

const globalHotkeyManager = createGlobalHotkeyManager({
  globalShortcut,
  otherAccelerator: () => askAdvisorHotkey.getStatus().accelerator,
  onTrigger: () => toggleMainWindowVisibility(),
  isAvailable: () => !E2E_HIDDEN && Boolean(app?.isReady?.()),
})

const askAdvisorHotkey = createGlobalHotkeyManager({
  globalShortcut,
  otherAccelerator: () => globalHotkeyManager.getStatus().accelerator,
  onTrigger: askAdvisor,
  isAvailable: () => !E2E_HIDDEN && Boolean(app?.isReady?.()),
})

setupAutoUpdater({
  autoUpdater,
  app,
  isDev: IS_DEV,
  updateChannel: getUpdateChannelSetting(),
})

function applyUiScaleToWindow(targetWindow = mainWindow) {
  if (!targetWindow || targetWindow.isDestroyed()) return
  targetWindow.webContents.setZoomFactor(getUiScaleSetting())
  compactAdvisor.layout()
}

function stepUiScale(direction) {
  const current = getUiScaleSetting()
  const currentIndex = UI_SCALE_PRESETS.findIndex((preset) => Math.abs(preset - current) < 0.0001)
  const safeCurrentIndex = currentIndex === -1 ? 0 : currentIndex
  const nextIndex = Math.max(0, Math.min(UI_SCALE_PRESETS.length - 1, safeCurrentIndex + direction))
  const nextScale = UI_SCALE_PRESETS[nextIndex]
  setUiScaleFromShortcut(nextScale)
  return nextScale
}

// Settings stays open while a shortcut changes the text size, so tell it.
function setUiScaleFromShortcut(scale) {
  store.set('uiScale', scale)
  applyUiScaleToWindow()
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.webContents.send('window-ui-scale-changed', scale)
  }
}

/** What the window needs before it opens. None of it waits for the system's key storage. */
function getPreferences() {
  return {
    uiTheme: getUiThemeSetting(),
    chronicleRefreshMode: getChronicleRefreshModeSetting(),
    modelRoutingMode: getModelRoutingModeSetting(),
    language: getLanguageSetting(),
    resolvedLanguage: getResolvedLanguageSetting(),
  }
}

/**
 * Get settings from storage.
 * Uses safeStorage-encrypted electron-store for secrets (returns masked),
 * plain electron-store for non-secrets.
 * @returns {Object} Settings with masked secrets
 */
async function getSettings() {
  await secretStorage.refresh()
  const googleApiKey = getSecret(SECRET_STORE_KEYS.googleApiKey)
  const openRouterApiKey = getSecret(SECRET_STORE_KEYS.openRouterApiKey)
  const deepSeekApiKey = getSecret(SECRET_STORE_KEYS.deepSeekApiKey)
  const customProviderApiKey = getSecret(SECRET_STORE_KEYS.customProviderApiKey)
  const discordToken = getSecret(SECRET_STORE_KEYS.discordToken)
  const secretStorageStatus = secretStorage.getStatus()
  // Preserve masked fields during an ordinary settings save if a key is locked.
  const maskedStoredSecret = (key, value) => maskSecret(value) || (store.get(key) ? '...' : '')

  const saveDir = store.get('saveDir', '')
  const playerName = store.get('playerName', '')
  const playerCountryId = store.get('playerCountryId', '')
  const discordEnabled = store.get('discordEnabled', false)
  const uiScale = getUiScaleSetting()
  const uiTheme = getUiThemeSetting()
  const chronicleRefreshMode = getChronicleRefreshModeSetting()
  const modelRoutingMode = getModelRoutingModeSetting()
  const language = getLanguageSetting()
  const resolvedLanguage = getResolvedLanguageSetting()
  const advisorProvider = normalizeAdvisorProvider(
    store.get('advisorProvider', DEFAULT_ADVISOR_PROVIDER),
  )
  const advisorModel = String(store.get('advisorModel', '') || '')
  const advisorBaseUrl = String(store.get('advisorBaseUrl', '') || '')
  let effectiveCustomSecret = customProviderApiKey
  let parsedCustomKey = parseStoredCustomApiKey(effectiveCustomSecret)
  const isOriginBoundProvider = ['custom', 'ollama', 'lm_studio'].includes(advisorProvider)
  let currentCustomOrigin = ''
  if (isOriginBoundProvider) {
    try {
      currentCustomOrigin = getProviderUrlOrigin(
        getAdvisorProviderBaseUrl(advisorProvider, advisorBaseUrl),
      )
    } catch {
      currentCustomOrigin = ''
    }
  }
  // Auto-bind a v1.1.3 plain-string custom key to the active custom origin so upgrades
  // stay connected, while keeping Ollama/LM Studio fail-closed against leftover remote keys.
  if (
    parsedCustomKey.state === 'legacy_unbound'
    && advisorProvider === 'custom'
    && currentCustomOrigin
    && typeof effectiveCustomSecret === 'string'
    && effectiveCustomSecret.trim()
    && !effectiveCustomSecret.trim().startsWith('{')
  ) {
    const migrated = serializeBoundCustomApiKey(effectiveCustomSecret.trim(), currentCustomOrigin, 'custom')
    if (migrated) {
      setSecret(SECRET_STORE_KEYS.customProviderApiKey, migrated)
      effectiveCustomSecret = migrated
      parsedCustomKey = parseStoredCustomApiKey(migrated)
    }
  }
  const boundCustomKeyMatches = parsedCustomKey.state === 'bound'
    && isOriginBoundProvider
    && parsedCustomKey.provider === advisorProvider
    && Boolean(currentCustomOrigin)
    && parsedCustomKey.origin === currentCustomOrigin
  const customApiKeyNeedsReentry = parsedCustomKey.state === 'legacy_unbound'
  const customApiKeyDetached = parsedCustomKey.state === 'bound' && !boundCustomKeyMatches
  const updateChannel = getUpdateChannelSetting()

  return {
    googleApiKey: maskedStoredSecret(SECRET_STORE_KEYS.googleApiKey, googleApiKey),
    googleApiKeySet: !!(googleApiKey || store.get(SECRET_STORE_KEYS.googleApiKey)),
    openRouterApiKey: maskedStoredSecret(SECRET_STORE_KEYS.openRouterApiKey, openRouterApiKey),
    openRouterApiKeySet: !!(openRouterApiKey || store.get(SECRET_STORE_KEYS.openRouterApiKey)),
    deepSeekApiKey: maskedStoredSecret(SECRET_STORE_KEYS.deepSeekApiKey, deepSeekApiKey),
    deepSeekApiKeySet: !!(deepSeekApiKey || store.get(SECRET_STORE_KEYS.deepSeekApiKey)),
    customProviderApiKey: boundCustomKeyMatches
      ? maskSecret(parsedCustomKey.apiKey)
      : (!customProviderApiKey && store.get(SECRET_STORE_KEYS.customProviderApiKey) ? '...' : ''),
    customProviderApiKeySet: boundCustomKeyMatches,
    customApiKeyNeedsReentry,
    customApiKeyDetached,
    secretStorageAvailable: secretStorageStatus.persistentEncryptionAvailable,
    secretStorageReadFailed: secretStorageStatus.decryptionFailed,
    secretStorageBackend: secretStorageStatus.backend,
    advisorProvider,
    advisorModel,
    advisorBaseUrl,
    discordToken: maskedStoredSecret(SECRET_STORE_KEYS.discordToken, discordToken),
    discordTokenSet: !!(discordToken || store.get(SECRET_STORE_KEYS.discordToken)),
    saveDir,
    // Backwards-compat: older renderer builds expect `savePath`.
    savePath: saveDir,
    playerName,
    playerCountryId,
    discordEnabled,
    alwaysOnTop: getAlwaysOnTopSetting(),
    toggleHotkey: getToggleHotkeySetting(),
    uiScale,
    uiTheme,
    chronicleRefreshMode,
    pausedChronicleMode: chronicleRefreshMode === 'manual'
      ? store.get('pausedChronicleMode', null) : null,
    modelRoutingMode,
    language,
    resolvedLanguage,
    updateChannel,
  }
}

/**
 * Get the actual (unmasked) secrets for internal use.
 * @returns {Object} Settings with actual secret values
 */
async function getSettingsWithSecrets() {
  await secretStorage.refresh()
  const googleApiKey = getSecret(SECRET_STORE_KEYS.googleApiKey) || ''
  const openRouterApiKey = getSecret(SECRET_STORE_KEYS.openRouterApiKey) || ''
  const deepSeekApiKey = getSecret(SECRET_STORE_KEYS.deepSeekApiKey) || ''
  const customProviderApiKey = getSecret(SECRET_STORE_KEYS.customProviderApiKey) || ''
  const discordToken = getSecret(SECRET_STORE_KEYS.discordToken) || ''
  const saveDir = store.get('saveDir', '')
  const playerName = store.get('playerName', '')
  const playerCountryId = store.get('playerCountryId', '')
  const lastSaveFilePath = store.get('lastSaveFilePath', '')
  const discordEnabled = store.get('discordEnabled', false)
  const uiScale = getUiScaleSetting()
  const uiTheme = getUiThemeSetting()
  const chronicleRefreshMode = getChronicleRefreshModeSetting()
  const modelRoutingMode = getModelRoutingModeSetting()
  const language = getLanguageSetting()
  const resolvedLanguage = getResolvedLanguageSetting()
  const advisorProvider = normalizeAdvisorProvider(
    store.get('advisorProvider', DEFAULT_ADVISOR_PROVIDER),
  )
  const advisorModel = String(store.get('advisorModel', '') || '')
  const advisorBaseUrl = String(store.get('advisorBaseUrl', '') || '')
  let resolvedCustomSecret = customProviderApiKey
  if (
    advisorProvider === 'custom'
    && resolvedCustomSecret
    && parseStoredCustomApiKey(resolvedCustomSecret).state === 'legacy_unbound'
    && !resolvedCustomSecret.trim().startsWith('{')
  ) {
    let origin = ''
    try {
      origin = getProviderUrlOrigin(getAdvisorProviderBaseUrl('custom', advisorBaseUrl))
    } catch {
      origin = ''
    }
    const migrated = origin ? serializeBoundCustomApiKey(resolvedCustomSecret.trim(), origin, 'custom') : ''
    if (migrated) {
      setSecret(SECRET_STORE_KEYS.customProviderApiKey, migrated)
      resolvedCustomSecret = migrated
    }
  }
  const updateChannel = getUpdateChannelSetting()

  return {
    googleApiKey,
    openRouterApiKey,
    deepSeekApiKey,
    customProviderApiKey: resolvedCustomSecret,
    advisorProvider,
    advisorModel,
    advisorBaseUrl,
    discordToken,
    saveDir,
    // Backwards-compat: older renderer builds may still send/expect `savePath`.
    savePath: saveDir,
    playerName,
    playerCountryId,
    lastSaveFilePath,
    discordEnabled,
    alwaysOnTop: getAlwaysOnTopSetting(),
    toggleHotkey: getToggleHotkeySetting(),
    uiScale,
    uiTheme,
    chronicleRefreshMode,
    modelRoutingMode,
    language,
    resolvedLanguage,
    updateChannel,
  }
}

/**
 * Save settings to storage.
 * Secrets are encrypted via safeStorage, non-secrets go to electron-store.
 * @param {Object} settings - Settings to save
 * @returns {Object} Result with success status
 */
async function saveSettings(settings) {
  const prevProvider = normalizeAdvisorProvider(
    store.get('advisorProvider', DEFAULT_ADVISOR_PROVIDER),
  )
  const prevBaseUrl = String(store.get('advisorBaseUrl', '') || '')
  const nextProvider = settings.advisorProvider !== undefined
    ? normalizeAdvisorProvider(settings.advisorProvider)
    : prevProvider

  const normalizedAdvisorBaseUrl = settings.advisorBaseUrl !== undefined
    ? (isFixedPresetProvider(nextProvider) ? '' : normalizeProviderBaseUrl(settings.advisorBaseUrl))
    : null

  const customKeyUpdate = computeCustomApiKeyUpdate({
    settings,
    prevProvider,
    prevBaseUrl,
  })

  if (settings.googleApiKey !== undefined && !settings.googleApiKey.includes('...')) {
    setSecret(SECRET_STORE_KEYS.googleApiKey, settings.googleApiKey || null)
  }

  if (settings.discordToken !== undefined && !settings.discordToken.includes('...')) {
    setSecret(SECRET_STORE_KEYS.discordToken, settings.discordToken || null)
  }

  if (settings.openRouterApiKey !== undefined && !settings.openRouterApiKey.includes('...')) {
    setSecret(SECRET_STORE_KEYS.openRouterApiKey, settings.openRouterApiKey || null)
  }

  if (settings.deepSeekApiKey !== undefined && !settings.deepSeekApiKey.includes('...')) {
    setSecret(SECRET_STORE_KEYS.deepSeekApiKey, settings.deepSeekApiKey || null)
  }

  if (customKeyUpdate.action === 'set') {
    setSecret(
      SECRET_STORE_KEYS.customProviderApiKey,
      serializeBoundCustomApiKey(
        customKeyUpdate.apiKey,
        customKeyUpdate.origin,
        customKeyUpdate.provider,
      ),
    )
    store.delete('customProviderApiKeyOrigin')
  } else if (customKeyUpdate.action === 'clear') {
    setSecret(SECRET_STORE_KEYS.customProviderApiKey, null)
    store.delete('customProviderApiKeyOrigin')
  }

  if (settings.advisorProvider !== undefined) {
    store.set('advisorProvider', nextProvider)
  }

  if (settings.advisorModel !== undefined) {
    store.set('advisorModel', String(settings.advisorModel || '').trim())
  }

  if (settings.advisorBaseUrl !== undefined) {
    store.set('advisorBaseUrl', normalizedAdvisorBaseUrl)
  }

  const nextSaveDir = settings.saveDir !== undefined ? settings.saveDir : settings.savePath
  if (nextSaveDir !== undefined) {
    store.set('saveDir', nextSaveDir)
    // Save path changes invalidate any cached "last save file" selection.
    store.set('lastSaveFilePath', '')
  }

  if (settings.playerName !== undefined) {
    store.set('playerName', String(settings.playerName || '').trim())
  }

  if (settings.playerCountryId !== undefined) {
    store.set('playerCountryId', String(settings.playerCountryId || '').trim())
  }

  if (settings.discordEnabled !== undefined) {
    store.set('discordEnabled', settings.discordEnabled)
  }

  if (settings.alwaysOnTop !== undefined) {
    setAlwaysOnTopSetting(settings.alwaysOnTop)
  }

  if (settings.toggleHotkey !== undefined) {
    const hotkeyResult = globalHotkeyManager.applyInteractive(settings.toggleHotkey)
    if (hotkeyResult.ok) {
      store.set('toggleHotkey', hotkeyResult.accelerator)
    }
  }

  if (settings.uiScale !== undefined) {
    store.set('uiScale', normalizeUiScale(settings.uiScale))
    applyUiScaleToWindow()
  }

  if (settings.uiTheme !== undefined) {
    store.set('uiTheme', normalizeUiTheme(settings.uiTheme))
  }

  if (settings.chronicleRefreshMode !== undefined) {
    const mode = normalizeChronicleRefreshMode(settings.chronicleRefreshMode)
    // Only a provider check can pause automatic updates. A player's explicit
    // mode choice supersedes the previous preference, including Manual.
    if (settings.advisorProvider && mode === 'manual') {
      const previous = getChronicleRefreshModeSetting()
      if (previous !== 'manual') store.set('pausedChronicleMode', previous)
    } else {
      store.delete('pausedChronicleMode')
    }
    store.set('chronicleRefreshMode', mode)
  }

  if (settings.modelRoutingMode !== undefined) {
    store.set('modelRoutingMode', normalizeModelRoutingMode(settings.modelRoutingMode))
  }

  if (settings.language !== undefined) {
    store.set('language', normalizeLanguage(settings.language))
  }

  if (settings.updateChannel !== undefined) {
    const updateChannel = normalizeUpdateChannel(settings.updateChannel, app.getVersion())
    store.set('updateChannel', updateChannel)
    applyUpdateChannel({
      autoUpdater,
      app,
      isDev: IS_DEV,
      updateChannel,
      checkNow: true,
    })
  }

  await secretStorage.flush()
  return { success: true }
}

function getSaveDirCandidates() {
  if (IS_E2E && process.env.E2E_SAVE_DIR) return [path.resolve(process.env.E2E_SAVE_DIR)]
  const os = require('os')

  // Covers Steam (including secondary libraries via libraryfolders.vdf), GOG,
  // Paradox Launcher ("Stellaris Plaza"), Xbox Game Pass, Flatpak, Snap, and Proton.
  const homedir = os.homedir()
  let documentsDir = ''
  if (process.platform !== 'linux') {
    try {
      documentsDir = app.getPath('documents')
    } catch (err) {
      console.warn('Failed to resolve OS documents path, falling back to homedir/Documents:', err)
    }
  }
  return resolvePlatformSaveDirCandidates({
    platform: process.platform,
    homedir,
    documentsDir,
    env: process.env,
  })
}

function deriveSaveDirFromLastSaveFilePath(lastSaveFilePath) {
  if (!lastSaveFilePath || typeof lastSaveFilePath !== 'string' || !lastSaveFilePath.endsWith('.sav')) {
    return ''
  }

  const parent = path.dirname(lastSaveFilePath)
  const grandparent = path.dirname(parent)
  if (path.basename(grandparent).toLowerCase() === 'save games') {
    return grandparent
  }
  return parent
}

function detectDefaultSaveDirFast() {
  return selectDefaultSaveDir(getSaveDirCandidates())
}

function getEffectiveSaveDir(settings) {
  const explicit = settings?.saveDir || settings?.savePath || ''
  if (explicit) return explicit

  const fromLast = deriveSaveDirFromLastSaveFilePath(settings?.lastSaveFilePath)
  if (fromLast) return fromLast

  return detectDefaultSaveDirFast()
}

// System Tray (ELEC-006)

/**
 * Resolve an asset path across dev and packaged layouts.
 * When packaged, files can be in app.asar/assets or Resources/assets.
 * @param {string} filename
 * @returns {string} Resolved absolute path, or empty string if not found
 */
function resolveAssetPath(filename) {
  const fs = require('fs')
  const candidates = [
    path.join(__dirname, 'assets', filename),
    path.join(app.getAppPath(), 'assets', filename),
    path.join(process.resourcesPath, 'app.asar', 'assets', filename),
    path.join(process.resourcesPath, 'assets', filename),
  ]

  for (const candidate of candidates) {
    try {
      if (fs.existsSync(candidate)) return candidate
    } catch {
      // Keep trying other layouts.
    }
  }

  return ''
}

/**
 * Determine whether a PNG file can be used as a macOS template icon.
 * Template icons should include transparency (alpha channel).
 * @param {string} filePath
 * @returns {boolean}
 */
function pngLikelyHasAlpha(filePath) {
  const fs = require('fs')
  if (!filePath) return false

  try {
    const data = fs.readFileSync(filePath)
    if (data.length < 26) return false

    // PNG signature bytes
    if (
      data[0] !== 0x89 ||
      data[1] !== 0x50 ||
      data[2] !== 0x4e ||
      data[3] !== 0x47 ||
      data[4] !== 0x0d ||
      data[5] !== 0x0a ||
      data[6] !== 0x1a ||
      data[7] !== 0x0a
    ) {
      return false
    }

    // IHDR color type byte is at offset 25.
    // 4 = grayscale+alpha, 6 = RGBA, 3 = indexed (may include transparency via tRNS)
    const colorType = data[25]
    return colorType === 4 || colorType === 6 || colorType === 3
  } catch {
    return false
  }
}

/**
 * Build tray icon candidate paths.
 * macOS prefers a template icon and falls back to icon.png if needed.
 * @returns {{ primary: string, fallback: string, useTemplate: boolean }}
 */
function getTrayIconPaths() {
  if (process.platform === 'darwin') {
    const templatePath = resolveAssetPath('trayTemplate.png')
    const colorIconPath = resolveAssetPath('icon.png')
    const templateIsUsable = templatePath && pngLikelyHasAlpha(templatePath)

    if (templatePath && !templateIsUsable) {
      console.warn('macOS trayTemplate.png has no alpha channel; falling back to icon.png')
    }

    return {
      primary: templateIsUsable ? templatePath : colorIconPath,
      fallback: templateIsUsable ? colorIconPath : '',
      useTemplate: Boolean(templateIsUsable),
    }
  }

  return {
    primary: resolveAssetPath('icon.png'),
    fallback: '',
    useTemplate: false,
  }
}

/**
 * Create and configure the system tray.
 * Implements:
 * - Tray icon appears on launch
 * - Context menu with Open, Status, Quit options
 * - Click toggles window visibility
 * - macOS: app stays running when window closed
 */
function createTray() {
  // Create tray icon with robust fallbacks across packaged layouts.
  let trayIcon
  let useTemplateImage = false
  let loadedIconPath = ''
  try {
    const { primary, fallback, useTemplate } = getTrayIconPaths()
    useTemplateImage = useTemplate

    if (primary) {
      loadedIconPath = primary
      trayIcon = nativeImage.createFromPath(primary)
    }

    // If primary icon is missing/invalid, fall back to icon.png
    if ((!trayIcon || trayIcon.isEmpty()) && fallback && fallback !== primary) {
      loadedIconPath = fallback
      trayIcon = nativeImage.createFromPath(fallback)
      useTemplateImage = false
    }

    // Last resort to avoid crashing; this should be rare after path resolution.
    if (!trayIcon || trayIcon.isEmpty()) {
      console.error('Tray icon not found. Tried:', { primary, fallback })
      trayIcon = nativeImage.createEmpty()
      useTemplateImage = false
    }
  } catch (e) {
    console.error('Failed to load tray icon:', e)
    trayIcon = nativeImage.createEmpty()
    useTemplateImage = false
  }

  // For macOS, keep native template image sizing (18x18 + @2x asset) for crisp rendering.
  if (process.platform === 'darwin') {
    if (useTemplateImage && !trayIcon.isEmpty()) {
      trayIcon.setTemplateImage(true)
    }
  }

  tray = new Tray(trayIcon)
  tray.setToolTip('Stellaris Companion')
  if (loadedIconPath) {
    console.log('Tray icon loaded from:', loadedIconPath)
  }

  // Update tray context menu
  updateTrayMenu()

  // Click handler - open/focus the app without hiding it.
  tray.on('click', () => {
    revealMainWindow()
  })
}

/**
 * Update the tray context menu with current status.
 * Called periodically to update status display.
 * Only rebuilds menu when status actually changes to prevent memory leaks.
 */
function updateTrayMenu() {
  if (!tray) return

  const currentStatus = lastBackendConnected ? 'connected' : (backendConfigured ? 'disconnected' : 'notConfigured')
  const locale = getResolvedLanguageSetting()
  const alwaysOnTop = getAlwaysOnTopSetting()
  const empireName = (lastBackendConnected && lastBackendStatusPayload?.save_loaded)
    ? lastBackendStatusPayload.empire_name
    : ''
  const gameDate = (lastBackendConnected && lastBackendStatusPayload?.save_loaded)
    ? lastBackendStatusPayload.game_date
    : ''
  const campaignLabel = formatTrayCampaignLabel(empireName, gameDate)
  const tooltip = formatTrayTooltip(empireName, gameDate)

  // Only rebuild menu if status/campaign/tooltip/pin state changed to avoid Menu object accumulation
  const cacheKey = trayCacheKey(locale, currentStatus, `${alwaysOnTop ? '1' : '0'}|${campaignLabel}|${tooltip}`)
  if (lastTrayStatus === cacheKey) {
    return
  }
  lastTrayStatus = cacheKey

  const template = [
    {
      label: tNative('tray.open'),
      click: () => {
        revealMainWindow()
      },
    },
    {
      label: tNative('tray.askAdvisor'),
      click: askAdvisor,
    },
    ...(campaignLabel
      ? [{
          label: campaignLabel,
          enabled: false,
        }]
      : []),
    {
      label: tNative('tray.status', { status: tNative(`tray.${currentStatus}`) }),
      enabled: false,
    },
    { type: 'separator' },
    {
      label: tNative('tray.alwaysOnTop'),
      type: 'checkbox',
      checked: alwaysOnTop,
      click: (menuItem) => {
        setAlwaysOnTopSetting(Boolean(menuItem.checked))
      },
    },
    { type: 'separator' },
    {
      label: tNative('tray.quit'),
      click: () => {
        isQuitting = true
        app.quit()
      },
    },
  ]

  const contextMenu = Menu.buildFromTemplate(template)

  tray.setToolTip(tooltip)
  tray.setContextMenu(contextMenu)
  if (IS_E2E) globalThis.__e2eTrayLabels = contextMenu.items.map(item => item.label)
}

function recoverOffscreenWindow() {
  if (!mainWindow || mainWindow.isDestroyed() || mainWindow.isMinimized()
      || mainWindow.isMaximized() || mainWindow.isFullScreen()) return
  const bounds = recoverWindowBounds(mainWindow.getBounds(), screen.getAllDisplays(), screen.getPrimaryDisplay())
  if (bounds) mainWindow.setBounds(bounds)
}

function deliverAdvisorFocus() {
  if (!pendingAdvisorFocus || !mainWindow || mainWindow.isDestroyed()
      || mainWindow.webContents.isLoadingMainFrame()) return
  const deferFocus = nativeDialogCount > 0
  pendingAdvisorFocus = deferFocus
  mainWindow.webContents.send('window-ask-advisor', deferFocus)
}

const compactAdvisor = registerCompactAdvisor({
  BrowserWindow, ipcMain, screen, store, validateSender, dev: IS_DEV,
  getMain: () => mainWindow,
  getScale: getUiScaleSetting,
  openFull: openFullAdvisor,
  canOpen: () => !E2E_HIDDEN && !isQuitting && !nativeDialogCount
    && (E2E_ONBOARDING_COMPLETE || store.get('hasCompletedOnboarding', false))
    && mainWindow && !mainWindow.isDestroyed() && !mainWindow.webContents.isLoadingMainFrame(),
})

function askAdvisor() {
  if (compactAdvisor.selected()) return compactAdvisor.open()
  openFullAdvisor()
}

function openFullAdvisor() {
  if (E2E_HIDDEN || isQuitting) return
  pendingAdvisorFocus = true
  // Notify before showing the window, so unread announcements stay in the inbox.
  // A native picker delays only renderer focus. Bring its window back now.
  deliverAdvisorFocus()
  revealMainWindow()
}

function revealMainWindow() {
  if (E2E_HIDDEN) return
  if (!mainWindow || mainWindow.isDestroyed()) {
    createWindow()
    return
  }

  if (mainWindow.isMinimized()) {
    mainWindow.restore()
  }
  recoverOffscreenWindow()

  if (!mainWindow.isVisible()) {
    mainWindow.show()
  }

  if (!mainWindow.isFocused()) {
    mainWindow.focus()
  }
}

function toggleMainWindowVisibility() {
  if (E2E_HIDDEN) return
  if (!mainWindow || mainWindow.isDestroyed()) {
    createWindow()
    return
  }

  if (mainWindow.isVisible() && !mainWindow.isMinimized() && mainWindow.isFocused()) {
    if (tray) {
      mainWindow.hide()
    } else {
      mainWindow.minimize()
    }
    return
  }

  revealMainWindow()
}

// Window Management

function isMainWindowVisible() {
  return !!mainWindow && !mainWindow.isDestroyed() && mainWindow.isVisible() && !mainWindow.isMinimized()
}

function createWindow() {
  // Restore window state from previous session, ensuring restored bounds intersect an active display
  let displays = []
  try {
    displays = screen.getAllDisplays()
  } catch {
    displays = []
  }
  const windowState = sanitizeWindowBounds(
    store.get('windowState', { width: 1000, height: 700 }),
    displays,
  )

  mainWindow = new BrowserWindow({
    show: !E2E_HIDDEN,
    focusable: !E2E_HIDDEN,
    width: windowState.width,
    height: windowState.height,
    x: windowState.x,
    y: windowState.y,
    minWidth: DEFAULT_WINDOW_BOUNDS.minWidth,
    minHeight: DEFAULT_WINDOW_BOUNDS.minHeight,
    titleBarStyle: 'hiddenInset',
    autoHideMenuBar: true,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      nodeIntegration: false,
      contextIsolation: true,
      sandbox: true,
      webviewTag: false,
      // Keep layout, animation frames and screenshots working while hidden.
      backgroundThrottling: !E2E_HIDDEN,
    },
  })

  // Native visibility is authoritative when the window is hidden in the tray.
  const window = mainWindow
  const publishWindowVisibility = (visible) => {
    if (!window.isDestroyed()) {
      window.webContents.send('window-visibility-changed', visible)
    }
  }
  for (const event of ['show', 'restore']) {
    window.on(event, () => publishWindowVisibility(true))
  }
  for (const event of ['hide', 'minimize']) {
    window.on(event, () => {
      pendingAdvisorFocus = false
      publishWindowVisibility(false)
    })
  }

  // Remove default menu bar on Windows/Linux (macOS uses system menu bar)
  if (process.platform !== 'darwin') {
    mainWindow.removeMenu()
  }

  // Apply persisted UI scale and pin preference immediately.
  applyUiScaleToWindow(mainWindow)
  applyAlwaysOnTopToWindow(mainWindow)

  // Save window state on resize/move (debounced to avoid excessive writes)
  let saveStateTimeout = null
  const saveWindowState = () => {
    if (saveStateTimeout) clearTimeout(saveStateTimeout)
    saveStateTimeout = setTimeout(() => {
      if (mainWindow && !mainWindow.isDestroyed() && !mainWindow.isMinimized()) {
        try {
          store.set('windowState', mainWindow.getBounds())
        } catch (error) {
          // A full disk must not close the app.
          console.error('Could not save the window position:', error)
        }
      }
    }, 500)
  }
  let pageCrashTimes = []
  mainWindow.on('resize', saveWindowState)
  mainWindow.on('move', saveWindowState)

  // Navigation lockdown - prevent opening new windows, open external URLs in system browser
  mainWindow.webContents.setWindowOpenHandler(({ url }) => {
    // Open external URLs in system browser
    if (url.startsWith('http://') || url.startsWith('https://')) {
      shell.openExternal(url)
    }
    // Deny all new window creation
    return { action: 'deny' }
  })

  // Block navigation away from app origin
  mainWindow.webContents.on('will-navigate', (event, url) => {
    const isAllowed = isTrustedRendererUrl(url)
    if (!isAllowed) {
      event.preventDefault()
      // Open external URLs in system browser instead
      if (url.startsWith('http://') || url.startsWith('https://')) {
        shell.openExternal(url)
      }
      console.warn(`Blocked navigation to untrusted URL: ${url}`)
    }
  })

  // Global zoom shortcuts for accessibility:
  // Cmd/Ctrl +, Cmd/Ctrl -, Cmd/Ctrl 0
  mainWindow.webContents.on('before-input-event', (event, input) => {
    if (input.type !== 'keyDown') return

    const commandOrControl = process.platform === 'darwin' ? input.meta : input.control
    if (!commandOrControl) return

    const key = input.key
    if (key === '+' || key === '=' || key === 'Add') {
      event.preventDefault()
      stepUiScale(1)
      return
    }

    if (key === '-' || key === '_' || key === 'Subtract') {
      event.preventDefault()
      stepUiScale(-1)
      return
    }

    if (key === '0') {
      event.preventDefault()
      setUiScaleFromShortcut(DEFAULT_UI_SCALE)
    }
  })

  // In development, load from Vite dev server
  if (IS_DEV) {
    mainWindow.loadURL('http://localhost:5173')
    // Keep the app layout stable in dev by not auto-docking DevTools.
    // Opt-in via env so normal runs match production visuals.
    if (process.env.OPEN_DEVTOOLS === '1') {
      mainWindow.webContents.openDevTools({ mode: 'detach' })
    }
  } else {
    // In production, load the built renderer
    mainWindow.loadURL(pathToFileURL(getPackagedRendererEntryPath()).toString())
  }

  // Minimize to tray on close (instead of quitting).
  // NOTE: In development, allow the window to close so hot-reload/restarts are reliable.
  mainWindow.on('close', (event) => {
    if (IS_DEV || IS_E2E) return
    if (!isQuitting) {
      event.preventDefault()
      mainWindow.hide()
    }
  })

  mainWindow.webContents.on('did-start-navigation', (_event, _url, inPlace, mainFrame) => {
    if (mainFrame && !inPlace) compactAdvisor.destroy()
  })
  mainWindow.webContents.on('render-process-gone', (_event, details) => {
    compactAdvisor.destroy()
    if (isQuitting || !mainWindow || mainWindow.isDestroyed() || details?.reason === 'clean-exit') return
    console.error('The app window stopped working:', details?.reason, details?.exitCode)
    // A page that keeps crashing stays down rather than reloading forever.
    const now = Date.now()
    pageCrashTimes = [...pageCrashTimes.filter(time => now - time < 60_000), now]
    if (pageCrashTimes.length > 3) return
    // Chromium is still clearing up the old page inside this event.
    setTimeout(() => {
      if (!isQuitting && mainWindow && !mainWindow.isDestroyed()) mainWindow.webContents.reload()
    }, 250)
  })
  mainWindow.on('closed', () => {
    compactAdvisor.destroy()
    mainWindow = null
  })

  // Includes a reload started between a native invocation and renderer startup.
  mainWindow.webContents.on('did-stop-loading', deliverAdvisorFocus)

  // Ensure the renderer always receives at least one status event.
  mainWindow.webContents.on('did-finish-load', () => {
    if (!mainWindow) return
    applyUiScaleToWindow(mainWindow)
    deliverAdvisorFocus()
    if (lastBackendStatusPayload) {
      mainWindow.webContents.send('backend-status', lastBackendStatusPayload)
    } else {
      mainWindow.webContents.send('backend-status', {
        connected: false,
        backend_configured: backendConfigured,
      })
    }
    // Push cached announcements so renderer has data immediately
    announcementsService.fetchAnnouncements().then((announcements) => {
      if (mainWindow && !mainWindow.isDestroyed()) {
        mainWindow.webContents.send('announcements-updated', announcements)
      }
    }).catch(() => {})
  })
}

registerBackendIpcHandlers({
  ipcMain,
  requestStatusReplay: healthCheckManager.requestStatusReplay,
  validateSender,
  callBackendApiEnvelope,
  streamBackendSse: (endpoint, options = {}) => backendClient.streamBackendSse(endpoint, options),
  getResolvedLanguage: getResolvedLanguageSetting,
  restartBackend: async () => {
    if (isQuitting) {
      throw new Error('App is shutting down')
    }
    if (E2E_SKIP_BACKEND_AUTOSTART) {
      throw new Error('Backend auto-start is disabled')
    }
    backendCrashRecovery.reset()
    const settings = await getSettingsWithSecrets()
    await restartPythonBackend(settings)
    if (!pythonProcess) {
      throw new Error('Python backend did not stay running')
    }
  },
})

// =============================================================================
// Feedback reporting handlers
// =============================================================================

const reportSaveService = createReportSaveService({
  directory: path.join(app.getPath('userData'), 'report-save-staging'),
  store, getSecret, setSecret,
  describeSave: () => callBackendApiOrThrow('/api/report-save', { timeoutMs: 10000 }),
  notify: progress => {
    if (mainWindow && !mainWindow.isDestroyed()) mainWindow.webContents.send('report-saves:progress', progress)
  },
})
registerReportSaveIpc({ ipcMain, validateSender, service: reportSaveService })
app.whenReady().then(() => reportSaveService.list()).catch(() => {})
const reportSaveCleanup = setInterval(() => { void reportSaveService.list().catch(() => {}) }, 15 * 60 * 1000)
reportSaveCleanup.unref()

const saveDonationService = createSaveDonationService({
  directory: path.join(app.getPath('userData'), 'save-donation-staging'),
  store, getSecret, setSecret,
  appVersion: app.getVersion(),
  suppressPrompt: IS_E2E && process.env.E2E_DONATION_PROMPT !== '1',
  listCandidates: () => callBackendApiOrThrow('/api/save-donations/candidates', { timeoutMs: 30000 }),
  prepare: input => callBackendApiOrThrow('/api/save-donations/prepare', { method: 'POST', body: JSON.stringify(input), timeoutMs: 120000 }),
  notify: progress => {
    if (mainWindow && !mainWindow.isDestroyed()) mainWindow.webContents.send('save-donations:progress', progress)
  },
})
registerSaveDonationIpc({ ipcMain, validateSender, service: saveDonationService })
app.whenReady().then(() => saveDonationService.list()).catch(() => {})

// Screenshot capture for feedback reports
ipcMain.handle('feedback:get-display', async (event) => {
  validateSender(event)
  if (!mainWindow || mainWindow.isDestroyed()) return null
  const [windowWidth, windowHeight] = mainWindow.getContentSize()
  return {
    windowWidth,
    windowHeight,
    zoomFactor: mainWindow.webContents.getZoomFactor(),
    displayScaleFactor: screen.getDisplayMatching(mainWindow.getBounds()).scaleFactor,
  }
})

ipcMain.handle('capture-screenshot', async (event) => {
  validateSender(event)
  try {
    if (!mainWindow || mainWindow.isDestroyed()) {
      return null
    }
    const image = await mainWindow.webContents.capturePage()
    return image.toDataURL()
  } catch (e) {
    console.error('Failed to capture screenshot:', e)
    return null
  }
})

// Native window visibility for renderer announcements.
ipcMain.handle('window:get-visible', async (event) => {
  validateSender(event)
  return isMainWindowVisible()
})

ipcMain.handle('window:get-always-on-top', async (event) => {
  validateSender(event)
  return getAlwaysOnTopSetting()
})

ipcMain.handle('window:set-always-on-top', async (event, payload = {}) => {
  validateSender(event)
  const enabled = setAlwaysOnTopSetting(Boolean(payload?.enabled))
  return { ok: true, enabled }
})

ipcMain.handle('window:get-hotkey-status', async (event, action) => {
  validateSender(event)
  return (action === 'ask' ? askAdvisorHotkey : globalHotkeyManager).getStatus()
})

ipcMain.handle('window:set-toggle-hotkey', async (event, payload = {}) => {
  validateSender(event)
  const result = globalHotkeyManager.applyInteractive(payload?.accelerator)
  if (result.ok) {
    store.set('toggleHotkey', result.accelerator)
  }
  return result
})

ipcMain.handle('window:set-ask-advisor-hotkey', async (event, payload = {}) => {
  validateSender(event)
  const result = askAdvisorHotkey.applyInteractive(payload?.accelerator)
  if (result.ok) store.set('askAdvisorHotkey', result.accelerator)
  return result
})

// App version for feedback reports
ipcMain.handle('get-app-version', async (event) => {
  validateSender(event)
  return app.getVersion()
})

ipcMain.handle('get-install-id', async (event) => {
  validateSender(event)
  return ensureInstallId()
})

ipcMain.handle('copy-to-clipboard', async (event, { text }) => {
  validateSender(event)
  if (typeof text !== 'string') return { success: false }
  await clipboard.writeText(text)
  return { success: true }
})

ipcMain.handle('open-external', async (event, { url }) => {
  validateSender(event)
  if (typeof url !== 'string' || !/^https?:\/\//.test(url)) return { success: false }
  await shell.openExternal(url)
  return { success: true }
})

ipcMain.handle('get-backend-log-tail', async (event, { maxBytes } = {}) => {
  validateSender(event)
  const fs = require('fs')
  const logPath = path.join(app.getPath('userData'), 'logs', 'stellaris-companion-backend.log')
  const bytes = Number.isFinite(maxBytes) ? Math.max(0, Math.min(Number(maxBytes), 1024 * 256)) : 32 * 1024
  try {
    const stat = fs.statSync(logPath)
    const start = Math.max(0, stat.size - bytes)
    const fd = fs.openSync(logPath, 'r')
    try {
      const buf = Buffer.alloc(stat.size - start)
      fs.readSync(fd, buf, 0, buf.length, start)
      return { ok: true, data: buf.toString('utf8') }
    } finally {
      fs.closeSync(fd)
    }
  } catch (e) {
    return { ok: false, error: e instanceof Error ? e.message : 'Failed to read backend log' }
  }
})

const openRouterOAuth = createOpenRouterOAuth({ openExternal: url => shell.openExternal(url) })
app.on('before-quit', () => openRouterOAuth.cancel())
// Resolves to false when the running backend cannot take these settings.
async function applyModelInPlace(settings) {
  const child = pythonProcess
  if (!child || !backendPort || backendRestartSerializer.isInFlight()) return false
  // ChatGPT accounts live in this process, so a changed account does not show in the environment.
  if (normalizeAdvisorProvider(settings.advisorProvider) === 'chatgpt') return false
  return applyModel(settings)
}

async function applyModel(settings) {
  const child = pythonProcess
  if (!child || !backendPort || backendRestartSerializer.isInFlight()) return false
  const env = buildBackendEnv(settings)
  if (!differsOnlyInModel(backendEnv, env)) return false
  await callBackendApiOrThrow('/api/advisor-model', {
    method: 'POST',
    timeoutMs: 3000,
    body: JSON.stringify({
      model: env.STELLARIS_ADVISOR_MODEL || '',
      model_routing_mode: env.STELLARIS_MODEL_ROUTING_MODE,
    }),
  })
  if (pythonProcess !== child) return false
  backendEnv = env
  startHealthCheck()
  return true
}

const applyBackendSettings = createSettingsApplier({
  applyInPlace: applyModelInPlace,
  // Restart in the background: the settings are already persisted, and a cold
  // backend start can take up to HEALTH_CHECK_TIMEOUT on slow or AV-scanned
  // machines. Progress and failures reach the renderer through the usual
  // backend-status / health-check updates; the serializer keeps the latest settings.
  restart: (settings) => {
    restartPythonBackend(settings).catch((error) => {
      console.error('Failed to restart Python backend after saving settings:', error)
      retryAfterFailedRestart()
    })
  },
})

async function applySavedSettings(fullSettings, changedSettings = {}) {
  const backendRelevantSettingsChanged = changesBackendConfiguration(changedSettings)
  if (backendRelevantSettingsChanged) backendConfigured = true
  if (changedSettings.language !== undefined) updateTrayMenu()
  if (backendRelevantSettingsChanged && !E2E_SKIP_BACKEND_AUTOSTART) {
    // Choosing a save folder, even the same one, looks for saves again.
    const forceRestart = changedSettings.saveDir !== undefined || changedSettings.savePath !== undefined
    await applyBackendSettings(fullSettings, { forceRestart })
  }
}

registerChatGPTIpcHandlers({
  ipcMain, validateSender, service: chatgptService,
  activate: async (status, operation) => {
    const modelOnly = operation === 'select-model' && store.get('advisorProvider') === 'chatgpt'
    const settings = { advisorProvider: 'chatgpt', advisorModel: status.model, advisorBaseUrl: '' }
    await saveSettings(settings)
    if (!modelOnly) return applySavedSettings(await getSettingsWithSecrets(), settings)
    // The next answer already uses the new model. This keeps the name on screen right too.
    await applyModel(await getSettingsWithSecrets()).catch(error => {
      console.warn('Could not update the displayed ChatGPT model:', error instanceof Error ? error.message : error)
    })
  },
  changed: async () => {
    if (store.get('advisorProvider') === 'chatgpt') {
      await applySavedSettings(await getSettingsWithSecrets(), { advisorProvider: 'chatgpt' })
    }
  },
})

registerSettingsIpcHandlers({
  openRouterOAuth,
  ipcMain,
  validateSender,
  dialog: { showOpenDialog: (...args) => withNativeDialog(() => dialog.showOpenDialog(...args)) },
  getMainWindow: () => mainWindow,
  getSettings,
  getPreferences,
  saveSettings,
  getSettingsWithSecrets,
  discoverAdvisorModels,
  testAdvisorModel,
  onSettingsSaved: applySavedSettings,
  translate: tNative,
})

registerExportIpcHandlers({
  ipcMain,
  validateSender,
  dialog: { showSaveDialog: (...args) => withNativeDialog(() => dialog.showSaveDialog(...args)) },
  getMainWindow: () => mainWindow,
  app,
  shell,
  callBackendApiEnvelope,
  translate: tNative,
})

// Headless Linux CI has no OS keyring; E2E data is isolated in a temporary profile.
const useFakeE2ESecureStorage = IS_E2E && process.env.E2E_FAKE_SECURE_STORAGE === '1'
const chroniclePublishingService = createChroniclePublishingService({
  store,
  getSecret,
  setSecret: useFakeE2ESecureStorage
    ? async (key, value) => {
      const result = await setSecret(key, value)
      return value ? { ...result, persisted: true } : result
    }
    : setSecret,
  secretStoreKey: SECRET_STORE_KEYS.chroniclePublisherSecret,
  isEncryptionAvailable: () => secretStorage.getStatus().persistentEncryptionAvailable
    || useFakeE2ESecureStorage,
})

registerChroniclePublishingIpcHandlers({
  ipcMain,
  validateSender,
  service: chroniclePublishingService,
})

const mcpRelayService = createMcpRelayService({
  app,
  getPythonPath,
  getResolvedLanguage: getResolvedLanguageSetting,
})

registerMcpRelayIpcHandlers({
  ipcMain,
  validateSender,
  shell,
  mcpRelayService,
})

// =============================================================================
// Auto-Update Handlers (ELEC-006: electron-updater integration)
// =============================================================================
registerUpdateIpcHandlers({
  ipcMain,
  validateSender,
  autoUpdater,
  app,
  isDev: IS_DEV,
  getMainWindow: () => mainWindow,
  prepareForUpdateQuit: async () => {
    isQuittingForUpdate = true
    isQuitting = true
    backendCrashRecovery.cancel()
    healthCheckManager.setIsQuitting(true)
    discordRelay.disconnectFromDiscordRelay()
    discordOAuth.cancel()
    await waitForQuitCleanup({
      stopBackend: stopPythonBackend,
      flushSecrets: () => secretStorage.flush(),
    })
  },
  recoverFromFailedUpdateQuit: async () => {
    isQuittingForUpdate = false
    isQuitting = false
    healthCheckManager.setIsQuitting(false)
    if (!E2E_SKIP_BACKEND_AUTOSTART) {
      const settings = await getSettingsWithSecrets()
      try {
        await restartPythonBackend(settings)
      } catch (error) {
        retryAfterFailedRestart()
        throw error
      }
    } else {
      startHealthCheck()
    }
    discordRelay.startDiscordRelayIfConnected().catch(() => {})
  },
})
wireAutoUpdaterEvents({ autoUpdater, app, getMainWindow: () => mainWindow })

// =============================================================================
// Onboarding IPC Handlers
// =============================================================================

/**
 * Recursively scan a directory for .sav files and summarize results.
 * @param {string} baseDir
 * @returns {Promise<{saveCount: number, latest: {name: string, modified: string} | null}>}
 */
async function scanSaveFilesInDirectory(baseDir) {
  const fs = require('fs')
  const latestSave = { name: null, modifiedMs: -1 }
  let saveCount = 0
  const visited = new Set()

  const walk = async (current) => {
    let canonicalCurrent = current
    try {
      canonicalCurrent = await fs.promises.realpath(current)
    } catch {
      // Keep original path when realpath isn't available.
    }

    if (visited.has(canonicalCurrent)) return
    visited.add(canonicalCurrent)

    let entries
    try {
      entries = await fs.promises.readdir(current, { withFileTypes: true })
    } catch {
      return
    }

    for (const entry of entries) {
      const fullPath = path.join(current, entry.name)
      if (entry.isDirectory()) {
        await walk(fullPath)
        continue
      }
      if (!entry.name.toLowerCase().endsWith('.sav')) continue

      try {
        const stat = await fs.promises.stat(fullPath)
        saveCount += 1
        if (stat.mtimeMs > latestSave.modifiedMs) {
          latestSave.name = entry.name
          latestSave.modifiedMs = stat.mtimeMs
        }
      } catch {
        // Skip inaccessible files
      }
    }
  }

  await walk(baseDir)

  return {
    saveCount,
    latest: latestSave.modifiedMs >= 0
      ? { name: latestSave.name, modified: new Date(latestSave.modifiedMs).toISOString() }
      : null,
  }
}

/**
 * Detect Stellaris save files in platform-default directories.
 * Scans recursively for .sav files without needing the Python backend.
 * @returns {Promise<Object>} Detection result with found, directory, saveCount, latest
 */
async function detectStellarisSaves() {
  const fs = require('fs')
  const candidates = getSaveDirCandidates()
  let firstExistingDir = null

  for (const dir of candidates) {
    try {
      await fs.promises.access(dir, fs.constants.R_OK)
      const stat = await fs.promises.stat(dir)
      if (!stat.isDirectory()) continue
    } catch {
      continue
    }
    if (!firstExistingDir) firstExistingDir = dir

    const result = await scanSaveFilesInDirectory(dir)
    if (result.saveCount > 0) {
      return {
        found: true,
        directory: dir,
        saveCount: result.saveCount,
        latest: result.latest,
      }
    }
  }

  return { found: false, directory: firstExistingDir, saveCount: 0, latest: null }
}

/**
 * Detect save files in a user-selected directory.
 * @param {string} directory
 * @returns {Promise<Object>} Detection result with found, directory, saveCount, latest
 */
async function detectStellarisSavesInDirectory(directory) {
  const fs = require('fs')
  if (!directory || typeof directory !== 'string') {
    return { found: false, directory: null, saveCount: 0, latest: null }
  }

  const resolved = path.resolve(directory)
  try {
    await fs.promises.access(resolved, fs.constants.R_OK)
    const stat = await fs.promises.stat(resolved)
    if (!stat.isDirectory()) {
      return { found: false, directory: resolved, saveCount: 0, latest: null }
    }
  } catch {
    return { found: false, directory: resolved, saveCount: 0, latest: null }
  }

  const result = await scanSaveFilesInDirectory(resolved)
  return {
    found: result.saveCount > 0,
    directory: resolved,
    saveCount: result.saveCount,
    latest: result.latest,
  }
}

ipcMain.handle('onboarding:status', async (event) => {
  validateSender(event)
  if (E2E_ONBOARDING_COMPLETE) return true
  return store.get('hasCompletedOnboarding', false)
})

ipcMain.handle('onboarding:complete', async (event) => {
  validateSender(event)
  store.set('hasCompletedOnboarding', true)
  backendConfigured = true
  updateTrayMenu()
  return { success: true }
})

ipcMain.handle('onboarding:detect-saves', async (event) => {
  validateSender(event)
  return detectStellarisSaves()
})

ipcMain.handle('onboarding:detect-saves-in-dir', async (event, payload) => {
  validateSender(event)
  const directory = typeof payload === 'string' ? payload : payload?.directory
  return detectStellarisSavesInDirectory(directory)
})

// =============================================================================
// Announcements IPC Handlers
// =============================================================================
registerAnnouncementsIpcHandlers({ ipcMain, validateSender, store, announcementsService, isWindowVisible: isMainWindowVisible })

// =============================================================================
// Discord IPC Handlers (DISC-007 / DISC-008)
// =============================================================================
registerDiscordIpcHandlers({ ipcMain, validateSender, discordOAuth, discordRelay })

// App Lifecycle

// Timing helper for startup diagnostics
function logTiming(label, startTime) {
  const elapsed = Date.now() - startTime
  console.log(`[TIMING] ${label}: ${elapsed}ms`)
  return Date.now()
}

app.whenReady().then(async () => {
  const appStartTime = Date.now()
  let phaseStart = appStartTime
  console.log('[TIMING] ═══════════════════════════════════════════')
  console.log('[TIMING] Electron app startup begin')

  // If a second instance is started, focus the existing window instead.
  // (Production only; in dev we skip the single-instance lock entirely.)
  if (!IS_DEV && !IS_E2E) {
    app.on('second-instance', () => {
      if (!mainWindow) return
      if (mainWindow.isMinimized()) mainWindow.restore()
      mainWindow.show()
      mainWindow.focus()
    })
  }

  // Use existing token from env (dev/external mode) or generate new one (production)
  const allowExternalBackend = IS_DEV || Boolean(process.env.STELLARIS_API_TOKEN)
  authToken = process.env.STELLARIS_API_TOKEN || generateAuthToken()
  // Everything below reads saved credentials from the decrypted copy.
  await secretStorage.refresh()
  await chatgptBridge.start()
  phaseStart = logTiming('Auth token configured', phaseStart)

  // Only probe/attach to a pre-existing backend in explicit dev/external mode.
  // Packaged production never sends its freshly generated bearer token to an unowned port.
  let backendAlreadyRunning = false
  if (allowExternalBackend) {
    backendPort = DEFAULT_BACKEND_PORT
    backendInstanceNonce = null
    try {
      await checkBackendHealth()
      backendAlreadyRunning = true
      console.log('Backend already running on default port')
      phaseStart = logTiming('Found existing backend', phaseStart)
    } catch {
      if (!E2E_SKIP_BACKEND_AUTOSTART) {
        backendPort = null
      }
    }
  } else {
    backendPort = null
  }

  // Create window and tray immediately (user sees UI fast)
  createWindow()
  phaseStart = logTiming('Create window', phaseStart)
  if (damagedSettingsFile && !E2E_HIDDEN) {
    void withNativeDialog(() => dialog.showMessageBox(mainWindow, {
      type: 'warning',
      title: tNative('damaged.settingsTitle'),
      message: tNative('damaged.settingsMessage'),
      detail: `${tNative('damaged.settingsDetail')}\n\n${damagedSettingsFile}`,
    })).catch(error => console.error('Could not explain the damaged settings file:', error))
  }

  globalHotkeyManager.applyOnStartup(getToggleHotkeySetting())
  askAdvisorHotkey.applyOnStartup(store.get('askAdvisorHotkey', ''))
  screen.on('display-removed', recoverOffscreenWindow)
  screen.on('display-removed', compactAdvisor.layout)
  screen.on('display-metrics-changed', compactAdvisor.layout)

  if (!IS_E2E || process.env.E2E_ENABLE_TRAY === '1') {
    createTray()
    phaseStart = logTiming('Create tray', phaseStart)
  }

  if (powerMonitor && typeof powerMonitor.on === 'function') {
    powerMonitor.on('resume', () => {
      discordRelay.handleSystemResume().catch((e) => {
        console.error('Failed to resume Discord relay after sleep:', e instanceof Error ? e.message : String(e))
      })
    })
  }

  // Load settings before starting the backend (and before health checks send auth credentials)
  const settings = await getSettingsWithSecrets()
  backendConfigured = E2E_BACKEND_CONFIGURED || store.get('hasCompletedOnboarding', false)
  updateTrayMenu()
  phaseStart = logTiming('Load settings', phaseStart)

  if (backendAlreadyRunning) {
    startHealthCheck()
    phaseStart = logTiming('Start health check', phaseStart)
  } else if (E2E_SKIP_BACKEND_AUTOSTART) {
    backendPort = DEFAULT_BACKEND_PORT
    backendInstanceNonce = null
    console.log('E2E backend autostart disabled')
    startHealthCheck()
    phaseStart = logTiming('Start health check', phaseStart)
  } else {
    const spawnedProcess = startPythonBackend(settings)
    phaseStart = logTiming('Start Python backend (spawn)', phaseStart)

    // Wait for backend ready handshake and health check before starting polling
    const ready = await waitForBackendReady(HEALTH_CHECK_TIMEOUT, spawnedProcess)
    phaseStart = logTiming('Wait for backend ready', phaseStart)
    if (ready) {
      console.log('Backend health check passed')
      startHealthCheck()
      phaseStart = logTiming('Start health check', phaseStart)
    } else if (
      pythonProcess === spawnedProcess
      && spawnedProcess.exitCode === null
      && spawnedProcess.signalCode === null
    ) {
      console.warn('Backend still starting after initial wait; continuing health polling')
      startHealthCheck()
    } else {
      console.error('Backend failed to start')
    }
  }

  console.log('[TIMING] ═══════════════════════════════════════════')
  console.log(`[TIMING] TOTAL Electron startup: ${Date.now() - appStartTime}ms`)
  console.log('[TIMING] ═══════════════════════════════════════════')

  // Start Discord relay connection if user is already connected
  // This ensures relay reconnects on app restart after previous OAuth
  discordRelay.startDiscordRelayIfConnected().catch((e) => {
    console.error('Failed to start Discord relay on startup:', e.message)
  })

  // Announcements: initial fetch + periodic polling
  announcementsService.fetchAnnouncements(true).then((announcements) => {
    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.webContents.send('announcements-updated', announcements)
    }
  }).catch(() => {})

  announcementsService.startPolling({
    onAnnouncements: (announcements) => {
      if (mainWindow && !mainWindow.isDestroyed()) {
        mainWindow.webContents.send('announcements-updated', announcements)
      }
    },
  })

  app.on('activate', () => {
    if (E2E_HIDDEN) return
    // macOS: clicking dock icon should show the window
    if (mainWindow) {
      mainWindow.show()
      mainWindow.focus()
    } else if (BrowserWindow.getAllWindows().length === 0) {
      createWindow()
    }
  })
})

let quitCleanupStarted = false
function disposeAppServices() {
  if (quitCleanupStarted) return
  quitCleanupStarted = true
  clearInterval(reportSaveCleanup)
  globalHotkeyManager.dispose()
  askAdvisorHotkey.dispose()
  isQuitting = true
  backendCrashRecovery.cancel()
  chatgptService.close()
  chatgptBridge.close()
  discordRelay.disconnectFromDiscordRelay()
  discordOAuth.cancel()
  healthCheckManager.setIsQuitting(true)

  announcementsService.stopPolling()
  if (tray) {
    tray.destroy()
    tray = null
  }
}

// An updater restart can be cancelled after before-quit. Keep the tray,
// shortcuts and provider connections usable until the restart is committed.
app.on('will-quit', disposeAppServices)
app.on('before-quit', (event) => {
  compactAdvisor.destroy()
  if (isQuittingForUpdate) {
    stopPythonBackend().catch(() => {})
    return
  }
  event.preventDefault()
  if (quitCleanupStarted) return
  disposeAppServices()

  // Ensure backend shutdown and secret writes complete (esp. on Windows) before the app exits.
  waitForQuitCleanup({
    stopBackend: stopPythonBackend,
    flushSecrets: () => secretStorage.flush(),
  }).finally(() => app.exit(0))
})

app.on('window-all-closed', () => {
  if (process.platform !== 'darwin') {
    app.quit()
  }
})

if (nativeAutoUpdater && typeof nativeAutoUpdater.on === 'function') {
  nativeAutoUpdater.on('before-quit-for-update', () => {
    isQuittingForUpdate = true
    isQuitting = true
    backendCrashRecovery.cancel()
    discordRelay.disconnectFromDiscordRelay()
    discordOAuth.cancel()
    healthCheckManager.setIsQuitting(true)
  })
}

// Export for testing
module.exports = {
  generateAuthToken,
  getPythonPath,
  buildBackendEnv,
  callBackendApiOrThrow,
  callBackendApiEnvelope,
}
