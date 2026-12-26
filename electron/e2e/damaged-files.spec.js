const fs = require('fs/promises')
const os = require('os')
const path = require('path')
const { test, expect, _electron: electron } = require('@playwright/test')
const { createMockChronicleBackend } = require('./helpers/mockBackend')
const { firstLoadedWindow, getElectronLaunchArgs } = require('./helpers/electronLaunch')

async function withProfile(run) {
  const profile = await fs.mkdtemp(path.join(os.tmpdir(), 'stellaris-damaged-'))
  let app
  const launch = async env => {
    app = await electron.launch({
      args: getElectronLaunchArgs(path.resolve(__dirname, '../main.js')),
      env: { ...process.env, NODE_ENV: 'test', E2E: '1', E2E_ONBOARDING_COMPLETE: '1', E2E_BACKEND_CONFIGURED: '1', E2E_FAKE_SECURE_STORAGE: '1', E2E_HEALTH_CHECK_INTERVAL_MS: '200', E2E_USER_DATA_DIR: profile, STELLARIS_API_TOKEN: 'damaged-test', ...env },
    })
    return app
  }
  try {
    await run(profile, launch)
  } finally {
    if (app) await app.close()
    await fs.rm(profile, { recursive: true, force: true })
  }
}

async function withMock(run) {
  const backend = createMockChronicleBackend()
  const port = await backend.start()
  try {
    await withProfile((profile, launch) => run(profile, () => launch({ E2E_SKIP_BACKEND_AUTOSTART: '1', STELLARIS_API_PORT: String(port) }), backend))
  } finally {
    await backend.stop()
  }
}

test('a cut-off settings file does not stop the app opening', async () => {
  await withMock(async (profile, launch) => {
    const damaged = '{"hasCompletedOnboarding":true,"language":'
    await fs.writeFile(path.join(profile, 'settings.json'), damaged)
    const page = await firstLoadedWindow(await launch())
    await expect(page.locator('#page-chat textarea')).toBeEnabled()
    const kept = (await fs.readdir(profile)).filter(name => name.startsWith('settings.json.damaged-'))
    expect(kept).toHaveLength(1)
    expect(await fs.readFile(path.join(profile, kept[0]), 'utf8')).toBe(damaged)
  })
})

test('the window comes back after its page crashes', async () => {
  await withMock(async (_profile, launch) => {
    const app = await launch()
    const page = await firstLoadedWindow(app)
    await expect(page.locator('#page-chat textarea')).toBeEnabled()
    // Playwright cannot use a page again after a crash, so ask the app itself.
    const textareas = () => app.evaluate(({ BrowserWindow }) => Promise.race([
      BrowserWindow.getAllWindows()[0].webContents.executeJavaScript("document.querySelectorAll('#page-chat textarea:enabled').length"),
      new Promise(resolve => setTimeout(() => resolve(0), 500)),
    ])).catch(() => 0)
    await app.evaluate(({ BrowserWindow }) => { BrowserWindow.getAllWindows()[0].webContents.forcefullyCrashRenderer() })
    await expect.poll(textareas).toBe(1)
  })
})

test('language and quota choices apply while the system key storage is slow', async () => {
  await withMock(async (profile, launch) => {
    await fs.writeFile(path.join(profile, 'settings.json'), JSON.stringify({ hasCompletedOnboarding: true, language: 'de', chronicleRefreshMode: 'manual', modelRoutingMode: 'conserve' }))
    const app = await launch()
    const page = await firstLoadedWindow(app)
    // For example macOS asking for permission to use the keychain.
    await app.evaluate(({ safeStorage }) => { safeStorage.isAsyncEncryptionAvailable = () => new Promise(() => {}) })
    await page.reload()
    await expect(page.locator('html')).toHaveAttribute('lang', 'de', { timeout: 3000 })
    await expect(page.locator('#page-chat textarea')).toBeEnabled()
  })
})

test('a damaged history can be set aside for a new one', async () => {
  await withProfile(async (profile, launch) => {
    const history = path.join(profile, 'stellaris_history.db')
    await fs.writeFile(history, 'not a database'.repeat(500))
    const app = await launch({ STELLARIS_SAVE_DIR: profile })
    await app.evaluate(({ dialog }) => {
      global.shown = []
      dialog.showMessageBox = async (...args) => { global.shown.push(args.at(-1).message); return { response: 1 } }
    })
    await firstLoadedWindow(app)
    const files = async () => (await fs.readdir(profile)).filter(name => name.startsWith('stellaris_history.db.damaged-') && !/-(wal|shm)$/.test(name))
    await expect.poll(files, { timeout: 20_000 }).toHaveLength(1)
    expect(await fs.readFile(path.join(profile, (await files())[0]), 'utf8')).toContain('not a database')
    await expect.poll(async () => (await fs.readFile(history).catch(() => Buffer.alloc(0))).subarray(0, 15).toString(), { timeout: 20_000 }).toBe('SQLite format 3')
    expect(await app.evaluate(() => global.shown)).toEqual(['The file that holds your campaigns, chats and Chronicles is damaged.'])
  })
})
