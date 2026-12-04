const assert = require('node:assert/strict')
const { EventEmitter } = require('node:events')
const test = require('node:test')

const {
  applyUpdateChannel,
  canUseAutoUpdater,
  configureUpdateChannel,
  getUpdateState,
  inferUpdateChannelFromVersion,
  isVersionAllowedForChannel,
  isNewerVersion,
  normalizeUpdateChannel,
  registerUpdateIpcHandlers,
  resetCachedUpdate,
  resetUpdaterStateForTests,
  wireAutoUpdaterEvents,
} = require('../main/updates')

test('infers update preferences from stable and beta app versions', () => {
  assert.equal(inferUpdateChannelFromVersion('0.8.5'), 'stable')
  assert.equal(inferUpdateChannelFromVersion('0.9.0-beta.1'), 'beta')
  assert.equal(inferUpdateChannelFromVersion('0.9.0-alpha.1'), 'stable')
  assert.equal(inferUpdateChannelFromVersion('invalid'), 'stable')
  assert.equal(normalizeUpdateChannel('beta', '0.8.5'), 'beta')
  assert.equal(normalizeUpdateChannel('invalid', '0.9.0-beta.2'), 'beta')
})

test('configures updater feeds without permitting downgrades', () => {
  const autoUpdater = {}

  assert.equal(configureUpdateChannel({
    autoUpdater,
    updateChannel: 'beta',
    appVersion: '0.8.5',
  }), 'beta')
  assert.equal(autoUpdater.channel, 'beta')
  assert.equal(autoUpdater.allowPrerelease, true)
  assert.equal(autoUpdater.allowDowngrade, false)

  assert.equal(configureUpdateChannel({
    autoUpdater,
    updateChannel: 'stable',
    appVersion: '0.9.0-beta.1',
  }), 'stable')
  assert.equal(autoUpdater.channel, 'latest')
  assert.equal(autoUpdater.allowPrerelease, false)
  assert.equal(autoUpdater.allowDowngrade, false)
})

test('checks immediately after a real packaged app changes channel', async () => {
  let checks = 0
  const autoUpdater = {
    checkForUpdates: async () => {
      checks += 1
    },
  }

  applyUpdateChannel({
    autoUpdater,
    app: { isPackaged: true, getVersion: () => '0.8.5' },
    isDev: false,
    updateChannel: 'beta',
    checkNow: true,
  })
  await new Promise(resolve => setImmediate(resolve))

  assert.equal(checks, 1)
  assert.equal(autoUpdater.channel, 'beta')
})

test('disables updater access in unsupported runtime contexts', () => {
  const packagedApp = { isPackaged: true }
  assert.equal(canUseAutoUpdater({ app: packagedApp, isDev: true }), false)
  assert.equal(canUseAutoUpdater({ app: packagedApp, isDev: false, isE2E: true }), false)
  assert.equal(canUseAutoUpdater({
    app: packagedApp,
    isDev: false,
    isE2E: false,
    windowsStore: true,
  }), false)
  assert.equal(canUseAutoUpdater({
    app: packagedApp,
    isDev: false,
    isE2E: false,
    platform: 'darwin',
    execPath: '/Volumes/Stellaris Companion/Stellaris Companion.app',
  }), false)
})

test('compares update versions semantically', () => {
  assert.equal(isNewerVersion('0.9.1', '0.9.0'), true)
  assert.equal(isNewerVersion('0.10.0', '0.9.9'), true)
  assert.equal(isNewerVersion('0.8.4', '0.9.0'), false)
  assert.equal(isNewerVersion('0.9.0', '0.9.0'), false)
  assert.equal(isNewerVersion('not-a-version', '0.9.0'), false)
})

test('allows only releases appropriate for the selected channel', () => {
  assert.equal(isVersionAllowedForChannel('0.8.6', 'stable'), true)
  assert.equal(isVersionAllowedForChannel('0.9.0-beta.1', 'stable'), false)
  assert.equal(isVersionAllowedForChannel('0.8.6', 'beta'), true)
  assert.equal(isVersionAllowedForChannel('0.9.0-beta.1', 'beta'), true)
  assert.equal(isVersionAllowedForChannel('0.9.0-alpha.1', 'beta'), false)
})

test('drops a late beta download after switching back to Stable', () => {
  const autoUpdater = new EventEmitter()
  const sent = []
  const mainWindow = {
    isDestroyed: () => false,
    webContents: {
      send: (channel, payload) => sent.push({ channel, payload }),
    },
  }

  wireAutoUpdaterEvents({
    autoUpdater,
    app: { getVersion: () => '0.8.5' },
    getMainWindow: () => mainWindow,
  })
  configureUpdateChannel({
    autoUpdater,
    updateChannel: 'stable',
    appVersion: '0.8.5',
  })
  autoUpdater.emit('update-downloaded', { version: '0.9.0-beta.1' })

  assert.deepEqual(sent, [])
})

test('ignores stale updater events and forwards a newer download', () => {
  const autoUpdater = new EventEmitter()
  const sent = []
  const mainWindow = {
    isDestroyed: () => false,
    webContents: {
      send: (channel, payload) => sent.push({ channel, payload }),
    },
  }

  wireAutoUpdaterEvents({
    autoUpdater,
    app: { isPackaged: true, getVersion: () => '0.8.5' },
    getMainWindow: () => mainWindow,
  })

  autoUpdater.emit('update-available', { version: '0.8.4' })
  autoUpdater.emit('update-downloaded', { version: '0.8.4' })
  assert.deepEqual(sent, [])

  autoUpdater.emit('update-downloaded', {
    version: '0.8.6',
    releaseNotes: '- Safer updates.',
  })
  assert.deepEqual(sent, [{
    channel: 'update-downloaded',
    payload: {
      version: '0.8.6',
      releaseName: undefined,
      releaseNotes: '- Safer updates.',
    },
  }])
})

test('manual checks do not offer an older published release', async () => {
  const handlers = new Map()
  const ipcMain = {
    handle: (channel, handler) => handlers.set(channel, handler),
  }
  const autoUpdater = {
    checkForUpdates: async () => ({
      updateInfo: {
        version: '0.8.4',
        releaseNotes: '- Older release.',
      },
    }),
  }

  registerUpdateIpcHandlers({
    ipcMain,
    validateSender: (event) => {
      if (event !== 'trusted') throw new Error('Untrusted sender')
    },
    autoUpdater,
    app: { isPackaged: true, getVersion: () => '0.8.5' },
    isDev: false,
    getMainWindow: () => null,
    prepareForUpdateQuit: () => {},
  })

  const result = await handlers.get('check-for-update')('trusted')
  assert.deepEqual(result, { updateAvailable: false })
})

test('update IPC enforces validateSender and get-update-state returns cached state without checking', async () => {
  resetCachedUpdate()
  const handlers = new Map()
  const autoUpdater = new EventEmitter()
  let checkCalls = 0
  let quitOrder = []
  autoUpdater.checkForUpdates = async () => {
    checkCalls += 1
    return { updateInfo: { version: '0.9.0' } }
  }
  autoUpdater.quitAndInstall = () => {
    quitOrder.push('quitAndInstall')
  }

  const app = { isPackaged: true, getVersion: () => '0.8.5' }
  wireAutoUpdaterEvents({
    autoUpdater,
    app,
    getMainWindow: () => null,
  })
  configureUpdateChannel({
    autoUpdater,
    updateChannel: 'stable',
    appVersion: '0.8.5',
  })

  registerUpdateIpcHandlers({
    ipcMain: { handle: (channel, handler) => handlers.set(channel, handler) },
    validateSender: (event) => {
      if (event !== 'trusted') throw new Error('Untrusted sender')
    },
    autoUpdater,
    app,
    isDev: false,
    getMainWindow: () => null,
    prepareForUpdateQuit: async () => {
      await new Promise((resolve) => setTimeout(resolve, 15))
      quitOrder.push('prepareForUpdateQuit')
    },
  })

  for (const channel of ['get-update-state', 'check-for-update', 'install-update']) {
    await assert.rejects(handlers.get(channel)('untrusted'), /Untrusted sender/)
  }

  assert.equal(checkCalls, 0)
  assert.deepEqual(await handlers.get('get-update-state')('trusted'), {
    updateAvailable: false,
    downloaded: false,
    checking: false,
    downloading: false,
    installing: false,
    progress: 0,
  })

  autoUpdater.emit('update-available', { version: '0.9.0', releaseNotes: '- Faster startup' })
  autoUpdater.emit('download-progress', { percent: 62.4 })
  assert.deepEqual(await handlers.get('get-update-state')('trusted'), {
    updateAvailable: true,
    downloaded: false,
    checking: false,
    downloading: true,
    installing: false,
    progress: 62,
    version: '0.9.0',
    releaseName: undefined,
    releaseNotes: '- Faster startup',
  })

  autoUpdater.emit('update-downloaded', { version: '0.9.0', releaseNotes: '- Faster startup' })
  assert.deepEqual(await handlers.get('get-update-state')('trusted'), {
    updateAvailable: true,
    downloaded: true,
    checking: false,
    downloading: false,
    installing: false,
    progress: 100,
    version: '0.9.0',
    releaseName: undefined,
    releaseNotes: '- Faster startup',
  })
  assert.equal(checkCalls, 0)
  assert.equal(getUpdateState(app).downloaded, true)

  // install-update must await async prepareForUpdateQuit before quitAndInstall
  const installResult = await handlers.get('install-update')('trusted')
  assert.deepEqual(installResult, { success: true })
  assert.deepEqual(quitOrder, ['prepareForUpdateQuit', 'quitAndInstall'])
  resetCachedUpdate()
})

test('install-update recovers backend and relay when quitAndInstall throws after prepareForUpdateQuit', async () => {
  resetCachedUpdate()
  const handlers = new Map()
  const autoUpdater = new EventEmitter()
  let recoveredCount = 0
  let downloadShouldThrow = false
  autoUpdater.downloadUpdate = async () => {
    if (downloadShouldThrow) throw new Error('download failure')
  }
  autoUpdater.quitAndInstall = () => {
    throw new Error('installer failed to launch')
  }

  const app = { isPackaged: true, getVersion: () => '0.8.5' }
  wireAutoUpdaterEvents({
    autoUpdater,
    app,
    getMainWindow: () => null,
  })
  registerUpdateIpcHandlers({
    ipcMain: { handle: (channel, handler) => handlers.set(channel, handler) },
    validateSender: () => {},
    autoUpdater,
    app,
    isDev: false,
    getMainWindow: () => null,
    prepareForUpdateQuit: async () => {},
    recoverFromFailedUpdateQuit: async () => {
      recoveredCount += 1
    },
  })

  // Download failure before prepareForUpdateQuit must NOT invoke recovery
  autoUpdater.emit('update-available', { version: '0.9.0' })
  downloadShouldThrow = true
  const prePrepareFailure = await handlers.get('install-update')()
  assert.equal(prePrepareFailure.success, false)
  assert.equal(recoveredCount, 0)

  // quitAndInstall throw after prepareForUpdateQuit MUST invoke recovery
  downloadShouldThrow = false
  autoUpdater.emit('update-downloaded', { version: '0.9.0' })
  const postPrepareFailure = await handlers.get('install-update')()
  assert.equal(postPrepareFailure.success, false)
  assert.match(postPrepareFailure.error, /installer failed to launch/)
  assert.equal(recoveredCount, 1)
  resetUpdaterStateForTests()
})

test('async updater error and install timeout each recover once after quitAndInstall returns', async () => {
  resetUpdaterStateForTests()
  const handlers = new Map()
  const autoUpdater = new EventEmitter()
  let recoveredCount = 0
  autoUpdater.downloadUpdate = async () => {}
  autoUpdater.quitAndInstall = () => {}

  const app = { isPackaged: true, getVersion: () => '0.8.5', once: () => {} }
  wireAutoUpdaterEvents({
    autoUpdater,
    app,
    getMainWindow: () => null,
  })
  registerUpdateIpcHandlers({
    ipcMain: { handle: (channel, handler) => handlers.set(channel, handler) },
    validateSender: () => {},
    autoUpdater,
    app,
    isDev: false,
    getMainWindow: () => null,
    prepareForUpdateQuit: async () => {},
    recoverFromFailedUpdateQuit: async () => {
      recoveredCount += 1
    },
    installTimeoutMs: 30,
  })

  // 1. Async autoUpdater 'error' after quitAndInstall returns must trigger recovery once.
  autoUpdater.emit('update-downloaded', { version: '0.9.1' })
  assert.deepEqual(await handlers.get('install-update')(), { success: true })
  autoUpdater.emit('error', new Error('Squirrel async failure'))
  await new Promise((r) => setTimeout(r, 45))
  assert.equal(recoveredCount, 1)

  // 2. Hung installer hitting installTimeout triggers recovery once (and later error does not double-run).
  resetUpdaterStateForTests()
  recoveredCount = 0
  registerUpdateIpcHandlers({
    ipcMain: { handle: (channel, handler) => handlers.set(channel, handler) },
    validateSender: () => {},
    autoUpdater,
    app,
    isDev: false,
    getMainWindow: () => null,
    prepareForUpdateQuit: async () => {},
    recoverFromFailedUpdateQuit: async () => {
      recoveredCount += 1
    },
    installTimeoutMs: 25,
  })
  autoUpdater.emit('update-downloaded', { version: '0.9.2' })
  assert.deepEqual(await handlers.get('install-update')(), { success: true })
  await new Promise((r) => setTimeout(r, 50))
  autoUpdater.emit('error', new Error('late error after timeout'))
  await new Promise((r) => setImmediate(r))
  assert.equal(recoveredCount, 1)
  resetUpdaterStateForTests()
})

test('install-update arms watchdog only after download and keeps it armed through update-downloaded', async () => {
  resetUpdaterStateForTests()
  const handlers = new Map()
  const autoUpdater = new EventEmitter()
  let recoveredCount = 0
  let prepareCount = 0
  let quitCount = 0
  autoUpdater.downloadUpdate = async () => {
    // Download takes longer than installTimeoutMs and emits update-downloaded before resolving.
    await new Promise((r) => setTimeout(r, 45))
    autoUpdater.emit('update-downloaded', { version: '0.9.5' })
  }
  autoUpdater.quitAndInstall = () => {
    quitCount += 1
  }

  const app = { isPackaged: true, getVersion: () => '0.8.5', once: () => {} }
  wireAutoUpdaterEvents({ autoUpdater, app, getMainWindow: () => null })
  registerUpdateIpcHandlers({
    ipcMain: { handle: (channel, handler) => handlers.set(channel, handler) },
    validateSender: () => {},
    autoUpdater,
    app,
    isDev: false,
    getMainWindow: () => null,
    prepareForUpdateQuit: async () => {
      prepareCount += 1
    },
    recoverFromFailedUpdateQuit: async () => {
      recoveredCount += 1
    },
    installTimeoutMs: 25,
  })

  autoUpdater.emit('update-available', { version: '0.9.5' })
  const result = await handlers.get('install-update')()
  assert.deepEqual(result, { success: true })
  assert.equal(prepareCount, 1)
  assert.equal(quitCount, 1)
  // Watchdog must not have fired during download, and must fire now that quitAndInstall hung.
  assert.equal(recoveredCount, 0)
  await new Promise((r) => setTimeout(r, 45))
  assert.equal(recoveredCount, 1)
  resetUpdaterStateForTests()
})

test('update-not-available during an install keeps the install watchdog and its recovery', async () => {
  resetUpdaterStateForTests()
  const handlers = new Map()
  const autoUpdater = new EventEmitter()
  let recoveredCount = 0
  const sentEvents = []
  autoUpdater.downloadUpdate = async () => {}
  autoUpdater.quitAndInstall = () => {}

  const app = { isPackaged: true, getVersion: () => '0.8.5', once: () => {} }
  const mainWindow = {
    isDestroyed: () => false,
    webContents: { send: (channel, payload) => sentEvents.push({ channel, payload }) },
  }
  wireAutoUpdaterEvents({ autoUpdater, app, getMainWindow: () => mainWindow })
  registerUpdateIpcHandlers({
    ipcMain: { handle: (channel, handler) => handlers.set(channel, handler) },
    validateSender: () => {},
    autoUpdater,
    app,
    isDev: false,
    getMainWindow: () => mainWindow,
    prepareForUpdateQuit: async () => {},
    recoverFromFailedUpdateQuit: async () => {
      recoveredCount += 1
    },
    installTimeoutMs: 25,
  })

  autoUpdater.emit('update-downloaded', { version: '0.9.6' })
  assert.deepEqual(await handlers.get('install-update')(), { success: true })
  // A background check answers while the app is (failing to) quit for the install.
  autoUpdater.emit('update-not-available', { version: '0.8.5' })
  assert.equal(getUpdateState(app).installing, true)
  await new Promise((r) => setTimeout(r, 50))
  assert.equal(recoveredCount, 1)
  assert.equal(getUpdateState(app).installing, false)
  assert.equal(sentEvents.some((event) => event.channel === 'update-error'), true)
  resetUpdaterStateForTests()
})
