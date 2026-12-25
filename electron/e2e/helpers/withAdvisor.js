const fs = require('node:fs/promises')
const os = require('node:os')
const path = require('node:path')
const { expect, _electron: electron } = require('@playwright/test')
const { createMockChronicleBackend } = require('./mockBackend')
const { firstLoadedWindow, getElectronLaunchArgs } = require('./electronLaunch')
async function withAdvisor(run, options = {}, settings = {}, { native = false, display } = {}) {
  const backend = createMockChronicleBackend({
    onChatStream(res) {
      res.writeHead(200, { 'Content-Type': 'text/event-stream' })
      res.write('event: delta\ndata: {"delta":"Checking monthly income."}\n\n')
      return true
    },
    ...options,
  })
  const profile = await fs.mkdtemp(path.join(os.tmpdir(), 'ask-advisor-'))
  const port = await backend.start()
  let app
  try {
    await fs.writeFile(path.join(profile, 'settings.json'), JSON.stringify({ language: 'en', chronicleRefreshMode: 'manual', ...settings }))
    app = await electron.launch({
      args: [...(display ? ['--force-device-scale-factor=' + display] : []),
        ...getElectronLaunchArgs(path.resolve(__dirname, '../../main.js'))],
      env: {
        ...process.env, NODE_ENV: 'test', E2E: '1', E2E_ENABLE_TRAY: '1',
        E2E_USER_DATA_DIR: profile, E2E_BACKEND_CONFIGURED: '1', E2E_ONBOARDING_COMPLETE: '1',
        E2E_SKIP_BACKEND_AUTOSTART: '1', E2E_HEALTH_CHECK_INTERVAL_MS: '200',
        E2E_ANNOUNCEMENTS_FIXTURE: JSON.stringify({ version: 1, announcements: [] }),
        STELLARIS_API_PORT: String(port), STELLARIS_API_TOKEN: 'synthetic-ask-advisor',
      },
    })
    const page = await firstLoadedWindow(app)
    const input = page.locator('#page-chat textarea')
    await expect(input).toBeEnabled()
    // Invoke the real menu and hotkey callbacks without reserving OS shortcuts.
    if (!native) await app.evaluate(({ globalShortcut, Menu }) => {
      const registered = new Map()
      globalThis.shortcuts = registered
      globalShortcut.isRegistered = key => registered.has(key)
      globalShortcut.register = (key, invoke) => { registered.set(key, invoke); return true }
      globalShortcut.unregister = key => registered.delete(key)
      const build = Menu.buildFromTemplate.bind(Menu)
      Menu.buildFromTemplate = items => {
        const action = items.find(item => ['Ask Advisor', 'Berater fragen'].includes(item.label))
        if (action) globalThis.askFromTray = action.click
        return build(items)
      }
    })
    await page.evaluate(async () => {
      await window.electronAPI.windowControls.setAlwaysOnTop(true)
      await window.electronAPI.windowControls.setAlwaysOnTop(false)
    })
    const ask = () => app.evaluate(() => globalThis.askFromTray())
    const tab = name => page.locator(`button[aria-controls="page-${name}"]`).click()
    await run({ app, page, input, backend, ask, tab, profile })
  } finally {
    await app?.close()
    await backend.stop()
    await fs.rm(profile, { recursive: true, force: true })
  }
}

module.exports = { withAdvisor }
