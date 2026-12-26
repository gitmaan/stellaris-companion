const fs = require('node:fs/promises')
const { test, expect, _electron: electron } = require('@playwright/test')
const { execFileSync } = require('node:child_process')
const path = require('node:path')
const { withAdvisor } = require('./helpers/withAdvisor')
const { firstLoadedWindow, getElectronLaunchArgs } = require('./helpers/electronLaunch')

const windows = process.platform === 'win32'
const enabled = process.env.COMPACT_NATIVE_TEST === '1' && process.env.E2E_SHOW_WINDOWS === '1' &&
  (windows ? process.env.RUNNER_ENVIRONMENT === 'github-hosted'
    : process.platform === 'linux' && process.env.DISPLAY && process.env.PRIVATE_XVFB_FOR_TEST === process.env.DISPLAY)
const run = (cmd, ...args) => execFileSync(cmd, args, { encoding: 'utf8', windowsHide: true, timeout: 30000 }).trim()
const ps = (...args) => run('powershell.exe', '-NoProfile', '-NonInteractive', '-File',
  path.join(__dirname, 'helpers/foreground.ps1'), ...args)
const active = () => windows ? Number(ps('read')) : Number(run('xprop', '-root', '_NET_ACTIVE_WINDOW').split(' ').pop())
function press(action, id) {
  if (windows) return ps(action, String(id))
  expect(active()).toBe(id)
  run('python3', path.join(__dirname, 'helpers/foreground.py'), action)
}
const idOf = win => win.evaluate(w => {
  const handle = w.getNativeWindowHandle()
  if (process.platform !== 'win32') return handle.readUInt32LE()
  return handle.length === 8 ? Number(handle.readBigInt64LE()) : handle.readInt32LE()
})

test('native Ask takes input from another process and returns focus on Escape', async ({}, info) => {
  if (windows && process.env.COMPACT_NATIVE_TEST === '1' && process.env.CI && !enabled) {
    throw Error('Foreground handoff requires the isolated Windows job with visible windows.')
  }
  test.skip(!enabled, 'Requires an isolated interactive desktop')
  test.setTimeout(300000)
  const trace = []
  await withAdvisor(async ({ app, page, profile, backend }) => {
    await app.evaluate(({ app, ipcMain, screen }) => {
      const events = globalThis.trialEvents = []
      const record = (event, fields = {}) => events.push({ event, time: Date.now(), ...fields })
      record('start', { platform: process.platform, electron: process.versions.electron,
        scales: screen.getAllDisplays().map(display => display.scaleFactor) })
      ipcMain.on('compact:action', (_, action) => {
        if (['ready', 'presented', 'dismiss', 'pin'].includes(action.type)) record(action.type)
      })
      ipcMain.on('compact:snapshot', (_, snapshot) => record(snapshot.state ? 'snapshot' : 'fallback'))
      app.on('browser-window-created', (_, win) => {
        record('created')
        for (const name of ['show', 'focus', 'blur', 'hide']) win.on(name, () => record(name, { bounds: win.getBounds() }))
        win.webContents.on('render-process-gone', (_, info) => record('renderer-gone', { reason: info.reason }))
        win.webContents.on('did-fail-load', (_, code) => record('load-failed', { code }))
      })
    })
    await page.evaluate(async () => {
      await window.electronAPI.compact.preference(true)
      await window.electronAPI.windowControls.setAskAdvisorHotkey('CommandOrControl+Shift+A')
    })
    expect(await app.evaluate(({ globalShortcut }) => globalShortcut.isRegistered('CommandOrControl+Shift+A'))).toBe(true)
    await (await app.browserWindow(page)).evaluate(w => w.hide())
    const other = await electron.launch({ args: getElectronLaunchArgs(require.resolve('./helpers/foreground.cjs')),
      env: { ...process.env, FIXTURE_PROFILE: path.join(profile, 'foreground') } })
    try {
      const fixture = await firstLoadedWindow(other)
      const background = await other.browserWindow(fixture)
      const target = await idOf(background)
      await background.evaluate(w => { w.show(); w.focus() })
      if (windows && !active()) throw Error('Foreground handoff unverified. No interactive Windows desktop.')
      await expect.poll(active).toBe(target)
      let panel, panelId
      for (let i = 1; i <= 20; i++) {
        const opened = panel || app.waitForEvent('window')
        const start = Date.now()
        press('ask', target)
        panel = await opened
        panelId ||= await idOf(await app.browserWindow(panel))
        await expect.poll(active, { intervals: [10, 20, 50] }).toBe(panelId)
        const focused = Date.now()
        press('type', panelId)
        await expect(panel.locator('textarea')).toHaveValue('x'.repeat(i))
        const typed = Date.now()
        press('dismiss', panelId)
        await expect.poll(active, { intervals: [10, 20, 50] }).toBe(target)
        await expect(fixture.locator('input')).toHaveValue('')
        trace.push({ iteration: i, start, toForegroundMs: focused - start, toTextMs: typed - start,
          toReturnMs: Date.now() - start, foreground: [target, panelId, target] })
      }
      // Exercise pin separately. Foreground ownership and visual stacking
      // are independent, especially under a fullscreen compositor.
      press('ask', target)
      await expect.poll(active).toBe(panelId)
      const pin = panel.locator('button[aria-pressed]')
      await pin.click()
      await expect(pin).toHaveAttribute('aria-pressed', 'true')
      // Windows can deny focus requests from a background process. Exercise
      // the user's click back into the other app on the isolated desktop.
      if (windows) ps('clickFixture', String(panelId), String(target))
      else await background.evaluate(w => w.focus())
      await expect.poll(active).toBe(target)
      const win = await app.browserWindow(panel)
      expect(await win.evaluate(w => w.isVisible() && w.isAlwaysOnTop())).toBe(true)
      if (!windows) {
        const order = run('xprop', '-root', '_NET_CLIENT_LIST_STACKING').split('# ').pop().split(', ').map(Number)
        expect(order).toContain(target)
        expect(order.indexOf(panelId)).toBeGreaterThan(order.indexOf(target))
      }
      press('ask', target)
      await expect.poll(active).toBe(panelId)
      press('type', panelId)
      await expect(panel.locator('textarea')).toHaveValue('x'.repeat(21))
      // Default Electron accelerators must not reload the panel or exit the app.
      press('reload', panelId)
      press('quit', panelId)
      press('type', panelId)
      await expect(panel.locator('textarea')).toHaveValue('x'.repeat(22))
      press('dismiss', panelId)
      await expect.poll(active).toBe(target)
      expect(backend.getChatRequests()).toHaveLength(0)
    } finally {
      try {
        await fs.mkdir(info.outputDir, { recursive: true })
        const events = await app.evaluate(() => globalThis.trialEvents).catch(() => [])
        const proof = JSON.stringify({ trace, events }, null, 2)
        await info.attach('foreground.json', { contentType: 'application/json', body: proof })
        await fs.writeFile(info.outputPath('foreground.json'), proof)
        console.log('Foreground measurements', JSON.stringify(trace))
      } finally {
        await other.close()
      }
    }
  }, {}, {}, { native: true })
})
