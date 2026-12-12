const fs = require('node:fs/promises')
const os = require('node:os')
const path = require('node:path')
const { test, expect, _electron: electron } = require('@playwright/test')
const { createMockChronicleBackend } = require('./helpers/mockBackend')
const { getElectronLaunchArgs } = require('./helpers/electronLaunch')
const { openChapterNavigation } = require('./helpers/chronicleNavigation')

test.skip(process.env.E2E_SHOW_WINDOWS !== '1', 'Requires a visible native window on the test display')

async function withAdvisor(run) {
  const backend = createMockChronicleBackend({
    onChatStream(res) {
      res.writeHead(200, { 'Content-Type': 'text/event-stream' })
      res.write('event: delta\ndata: {"delta":"Checking monthly income."}\n\n')
      return true
    },
  })
  const profile = await fs.mkdtemp(path.join(os.tmpdir(), 'ask-advisor-'))
  const port = await backend.start()
  let app
  try {
    await fs.writeFile(path.join(profile, 'settings.json'), JSON.stringify({ language: 'en', chronicleRefreshMode: 'manual' }))
    app = await electron.launch({
      args: getElectronLaunchArgs(path.resolve(__dirname, '../main.js')),
      env: {
        ...process.env, NODE_ENV: 'test', E2E: '1', E2E_ENABLE_TRAY: '1',
        E2E_USER_DATA_DIR: profile, E2E_BACKEND_CONFIGURED: '1', E2E_ONBOARDING_COMPLETE: '1',
        E2E_SKIP_BACKEND_AUTOSTART: '1', E2E_HEALTH_CHECK_INTERVAL_MS: '200',
        E2E_ANNOUNCEMENTS_FIXTURE: JSON.stringify({ version: 1, announcements: [] }),
        STELLARIS_API_PORT: String(port), STELLARIS_API_TOKEN: 'synthetic-ask-advisor',
      },
    })
    const page = await app.firstWindow()
    const input = page.locator('#page-chat textarea')
    await expect(input).toBeEnabled()
    // Invoke the real menu and hotkey callbacks without reserving OS shortcuts.
    await app.evaluate(({ globalShortcut, Menu }) => {
      const registered = new Map()
      globalThis.shortcuts = registered
      globalShortcut.isRegistered = key => registered.has(key)
      globalShortcut.register = (key, invoke) => { registered.set(key, invoke); return true }
      globalShortcut.unregister = key => registered.delete(key)
      const build = Menu.buildFromTemplate.bind(Menu)
      Menu.buildFromTemplate = items => {
        const action = items.find(item => item.label === 'Ask Advisor')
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

test('tray returns to a hidden draft without opening announcements, changing bounds or sending', async () => {
  await withAdvisor(async ({ app, page, input, backend, ask, tab }) => {
    await input.fill('Leave this unsent')
    await tab('settings')
    const before = await app.evaluate(({ BrowserWindow }) => {
      const win = BrowserWindow.getAllWindows()[0]
      win.hide()
      const items = [{ id: 'news', title: 'Unread transmission', severity: 'info', body: 'Synthetic', publishedAt: '2020-01-01T00:00:00Z' }]
      process.env.E2E_ANNOUNCEMENTS_FIXTURE = JSON.stringify({ version: 1, announcements: items })
      win.webContents.send('announcements-updated', items)
      return { id: win.id, bounds: win.getBounds() }
    })
    await ask()
    await expect(input).toBeFocused()
    await expect(input).toHaveValue('Leave this unsent')
    expect(await app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows().map(win => ({
      id: win.id, bounds: win.getBounds(), visible: win.isVisible(),
    })))).toEqual([{ ...before, visible: true }])
    await expect(page.getByRole('heading', { name: 'Unread transmission' })).toHaveCount(0)
    expect(await page.evaluate(() => window.electronAPI.announcements.getReadIds())).toEqual([])
    expect(backend.getChatRequests()).toHaveLength(0)
    await input.press('Enter')
    await expect(page.getByText('Checking monthly income.')).toBeVisible()
    await input.fill('Follow up later')
    await tab('settings')
    await ask()
    await expect(input).toBeFocused()
    await expect(input).toHaveValue('Follow up later')
    await expect(page.locator('.composer-stop')).toBeVisible()
    await page.locator('.composer-stop').click()
    expect(backend.getChatRequests()).toHaveLength(1)
  })
})

test('Ask shortcut is optional, survives conflict and waits for renderer and native dialogs', async () => {
  await withAdvisor(async ({ app, page, input, backend, ask, tab, profile }) => {
    await input.fill('Review the next colony')
    await tab('settings')
    await page.locator('.settings-sections select').selectOption('window-controls')
    const shortcut = page.locator('[data-shortcut=ask]')
    const toggle = page.locator('[data-shortcut=toggle] select')
    await expect(shortcut.locator('select')).toHaveValue('')
    await expect(toggle).toHaveValue('')
    await toggle.selectOption('Alt+Shift+S')
    await shortcut.locator('select').selectOption('Alt+Shift+A')
    await expect(shortcut).toContainText('Active shortcut: Alt+Shift+A')
    await shortcut.locator('select').selectOption('custom')
    await shortcut.locator('input').fill('Alt+Shift+S')
    await shortcut.getByRole('button', { name: 'Apply' }).click()
    await expect(shortcut.getByRole('alert')).toContainText('already assigned in Companion')
    expect(JSON.parse(await fs.readFile(path.join(profile, 'settings.json'), 'utf8'))).toMatchObject({
      askAdvisorHotkey: 'Alt+Shift+A', toggleHotkey: 'Alt+Shift+S',
    })
    await app.evaluate(() => globalThis.shortcuts.get('Alt+Shift+S')())
    await app.evaluate(() => globalThis.shortcuts.get('Alt+Shift+A')())
    await expect(input).toBeFocused()
    await page.getByRole('button', { name: 'Advisor info' }).click()
    const dialog = page.getByRole('dialog')
    await expect(dialog).toBeVisible()
    await ask()
    await expect.poll(() => dialog.evaluate(el => el.contains(document.activeElement))).toBe(true)
    await page.keyboard.press('Escape')
    await expect(dialog).toHaveCount(0)
    await expect(input).toBeFocused()
    await tab('settings')
    await app.evaluate(({ dialog }) => {
      dialog.showOpenDialog = () => new Promise(resolve => {
        globalThis.dismissPicker = () => resolve({ canceled: true, filePaths: [] })
      })
    })
    await page.getByRole('button', { name: 'Change folder' }).click()
    await expect.poll(() => app.evaluate(() => typeof globalThis.dismissPicker)).toBe('function')
    await app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows()[0].hide())
    await ask()
    await expect.poll(() => app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows()[0].isVisible())).toBe(true)
    await expect(page.locator('#page-settings')).toHaveAttribute('aria-hidden', 'false')
    await app.evaluate(() => globalThis.dismissPicker())
    await expect(input).toBeFocused()
    await expect(input).toHaveValue('Review the next colony')
    expect(backend.getChatRequests()).toHaveLength(0)
  })
})

test('Ask during analysis allows navigation and never steals focus after recovery', async () => {
  await withAdvisor(async ({ page, input, backend, ask, tab }) => {
    backend.setHealth({ precompute_ready: false, ingestion: { stage: 'extracting' } })
    await expect(input).toBeDisabled()
    await tab('settings')
    await ask()
    await expect(page.locator('#page-chat')).toHaveAttribute('aria-hidden', 'false')
    await tab('settings')
    backend.setHealth({ precompute_ready: true })
    await expect(input).toBeEnabled()
    await expect(page.locator('#page-settings')).toHaveAttribute('aria-hidden', 'false')
    await expect(input).not.toBeFocused()
    expect(backend.getChatRequests()).toHaveLength(0)
  })
})

test('Ask focuses Retry with an existing conversation when analysis fails', async () => {
  await withAdvisor(async ({ page, input, backend, ask, tab }) => {
    await input.fill('Check the budget')
    await input.press('Enter')
    await expect(page.getByText('Checking monthly income.')).toBeVisible()
    await page.locator('.composer-stop').click()
    backend.setHealth({ precompute_ready: false, ingestion: { stage: 'error' } })
    await expect(input).toBeDisabled()
    const retry = page.locator('#page-chat [role=alert]').getByRole('button', { name: 'Retry', exact: true })
    await expect(retry).toBeVisible()
    await tab('settings')
    await ask()
    await expect(retry).toBeFocused()
    expect(backend.getChatRequests()).toHaveLength(1)
  })
})

test('Ask focuses Restart Service with an offline transcript and leaves Config accessible', async () => {
  await withAdvisor(async ({ page, input, backend, ask, tab }) => {
    await input.fill('Check income')
    await input.press('Enter')
    await expect(page.getByText('Checking monthly income.')).toBeVisible()
    await page.locator('.composer-stop').click()
    await expect(page.locator('.composer-stop')).toHaveCount(0)
    backend.setHealth({ connected: false, status: 'offline', precompute_ready: false })
    const restart = page.getByRole('button', { name: 'Restart Service', exact: true })
    await expect(restart).toBeVisible()
    await tab('settings')
    await ask()
    await expect(restart).toBeFocused()
    await page.keyboard.press(process.platform === 'darwin' ? 'Meta+3' : 'Control+3')
    await expect(page.locator('#page-settings')).toHaveAttribute('aria-hidden', 'false')
    expect(backend.getChatRequests()).toHaveLength(1)
  })
})

test('Ask opens the draft without submitting an earlier queued Campaign Brief', async () => {
  await withAdvisor(async ({ page, input, backend, ask, tab }) => {
    await input.fill('My own question')
    backend.setHealth({ precompute_ready: false, ingestion: { stage: 'extracting' } })
    await expect(input).toBeDisabled()
    await tab('chronicle')
    await expect(page.locator('button[aria-controls="chronicle-navigation"]')).toBeVisible()
    await (await openChapterNavigation(page)).getByRole('button', { name: 'Campaign Brief' }).click()
    await page.getByRole('button', { name: 'Ask Advisor to Brief Me' }).click()
    await expect(page.locator('#page-chat')).toHaveAttribute('aria-hidden', 'false')
    await tab('settings')
    backend.setHealth({ precompute_ready: true })
    await expect(input).toBeEnabled()
    await ask()
    await expect(input).toBeFocused()
    await expect(input).toHaveValue('My own question')
    expect(backend.getChatRequests()).toHaveLength(0)
    await input.press('Enter')
    await expect(page.getByText('Checking monthly income.')).toBeVisible()
    expect(backend.getChatRequests().map(request => request.message)).toEqual(['My own question'])
  })
})

test('Ask does not silence new transmissions on a visible window', async () => {
  await withAdvisor(async ({ app, input, page, ask, tab }) => {
    await tab('settings')
    await ask()
    await expect(input).toBeFocused()
    await app.evaluate(({ BrowserWindow }) => {
      const item = { id: 'later', title: 'Later transmission', severity: 'info', body: 'Synthetic', publishedAt: '2020-01-01T00:00:00Z' }
      BrowserWindow.getAllWindows()[0].webContents.send('announcements-updated', [item])
    })
    await expect(page.getByRole('heading', { name: 'Later transmission' })).toBeVisible()
  })
})

test('Ask recovers from a removed monitor and focuses setup when AI is disconnected', async () => {
  await withAdvisor(async ({ app, page, backend, ask, tab }) => {
    backend.setHealth({ advisor_configured: false })
    await expect(page.locator('#page-chat [data-advisor-recovery]')).toBeVisible()
    await tab('settings')
    const result = await app.evaluate(({ BrowserWindow, screen }) => {
      const win = BrowserWindow.getAllWindows()[0]
      const original = win.getBounds.bind(win)
      win.getBounds = () => ({ ...original(), x: -50000 })
      const placed = []
      const apply = win.setBounds.bind(win)
      win.setBounds = bounds => { placed.push(bounds); apply(bounds) }
      screen.emit('display-removed', {}, { id: 9999 })
      win.getBounds = original
      win.setBounds = apply
      return { placed, display: screen.getPrimaryDisplay().workArea }
    })
    expect(result.placed).toHaveLength(1)
    expect(result.placed[0].x).toBeGreaterThanOrEqual(result.display.x)
    expect(result.placed[0].x + result.placed[0].width).toBeLessThanOrEqual(result.display.x + result.display.width)
    await ask()
    await expect(page.locator('#page-chat [data-advisor-recovery]')).toBeFocused()
    expect(backend.getChatRequests()).toHaveLength(0)
  })
})

test('Discord connection and Advisor availability change independently', async () => {
  await withAdvisor(async ({ page, app, backend, tab }) => {
    await app.evaluate(({ ipcMain }) => {
      ipcMain.removeHandler('discord:status')
      ipcMain.handle('discord:status', () => ({ connected: true, username: 'Commander' }))
      ipcMain.removeHandler('discord:relay-status')
      ipcMain.handle('discord:relay-status', () => ({ state: 'connected' }))
    })
    backend.setHealth({ advisor_configured: false })
    await tab('settings')
    await page.locator('.settings-sections select').selectOption('communications')
    const section = page.locator('#communications')
    await expect(section).toContainText('Discord connected')
    await expect(section).toContainText('Connect an AI provider')
    await section.getByRole('button', { name: 'AI setup' }).click()
    await expect(page.locator('#ai-setup')).toBeFocused()
    backend.setHealth({ advisor_configured: true })
    await expect(section).toContainText('Campaign ready')
    await app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows()[0].webContents.send('discord-relay-status', { state: 'disconnected' }))
    await expect(section.getByRole('button', { name: 'Retry' })).toBeVisible()
    await expect(section).toContainText('Campaign ready')
    expect(backend.getChatRequests()).toHaveLength(0)
  })
})
