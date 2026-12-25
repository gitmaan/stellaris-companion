const fs = require('node:fs/promises')
const path = require('node:path')
const { test, expect } = require('@playwright/test')
const { withAdvisor } = require('./helpers/withAdvisor')
const { openChapterNavigation } = require('./helpers/chronicleNavigation')

test.skip(process.env.E2E_SHOW_WINDOWS !== '1', 'Requires a visible native window on the test display')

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
    await app.evaluate(({ BrowserWindow }) => {
      const win = BrowserWindow.getAllWindows()[0]
      win.hide()
      const items = [{ id: 'news', title: 'Unread transmission', severity: 'info', body: 'Synthetic', publishedAt: '2020-01-01T00:00:00Z' }]
      process.env.E2E_ANNOUNCEMENTS_FIXTURE = JSON.stringify({ version: 1, announcements: items })
      win.webContents.send('announcements-updated', items)
    })
    await ask()
    await expect.poll(() => app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows()[0].isVisible())).toBe(true)
    await expect(page.locator('#page-settings')).toHaveAttribute('aria-hidden', 'false')
    await app.evaluate(() => globalThis.dismissPicker())
    await expect(input).toBeFocused()
    await expect(input).toHaveValue('Review the next colony')
    await expect(page.getByRole('heading', { name: 'Unread transmission' })).toHaveCount(0)
    expect(await page.evaluate(() => window.electronAPI.announcements.getReadIds())).toEqual([])
    expect(backend.getChatRequests()).toHaveLength(0)
  })
})

test('Typing a question prepares the Advisor once, and launch does not', async () => {
  await withAdvisor(async ({ input, backend }) => {
    expect(backend.getChatPrepareCount()).toBe(0)
    await input.pressSequentially('Check')
    await expect.poll(() => backend.getChatPrepareCount()).toBe(1)
    await input.pressSequentially(' income')
    await input.press('Enter')
    await expect.poll(() => backend.getChatRequests().length).toBe(1)
    expect(backend.getChatPrepareCount()).toBe(1)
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

test('an empty first attempt and a transient history outage keep the briefing available', async () => {
  await withAdvisor(async ({ page, backend }) => {
    const briefing = page.getByRole('button', { name: 'Get my first briefing' })
    await expect(briefing).toBeVisible()
    await briefing.click()
    await expect(page.getByText('Checking monthly income.')).toBeVisible()
    await page.locator('.composer-stop').click()
    await expect(page.locator('.composer-stop')).toHaveCount(0)
    backend.setHistoryUnavailable(true)
    await page.reload()
    await expect(page.getByText('Chat history unavailable · Retry')).toBeVisible()
    backend.setHistoryUnavailable(false)
    await expect(briefing).toBeVisible()
    expect(backend.getChatRequests()).toHaveLength(1)
  }, { conversations: [{
    id: 'empty', save_id: 'save-1', title: '', turn_count: 0, updated_at: 1, created_at: 1, turns: [],
  }] })
})

test('a stopped answer can only be retried once the backend and save are ready', async () => {
  await withAdvisor(async ({ page, input, backend }) => {
    await input.fill('Check the budget')
    await input.press('Enter')
    await expect(page.getByText('Checking monthly income.')).toBeVisible()
    await page.locator('.composer-stop').click()
    const retry = page.getByRole('button', { name: 'Retry', exact: true })
    await expect(retry).toBeVisible()
    backend.setHealth({ precompute_ready: false, ingestion: { stage: 'extracting' } })
    await expect(input).toBeDisabled()
    await expect(retry).toHaveCount(0)
    backend.setHealth({})
    await expect(retry).toBeVisible()
    expect(backend.getChatRequests()).toHaveLength(1)
  })
})

test('an updater quit keeps shortcuts registered until the restart is committed', async () => {
  await withAdvisor(async ({ app, page }) => {
    await page.evaluate(() => window.electronAPI.windowControls.setAskAdvisorHotkey('Alt+Shift+A'))
    expect(await app.evaluate(({ app, autoUpdater, globalShortcut }) => {
      if (!globalShortcut.isRegistered('Alt+Shift+A')) throw Error('Missing test shortcut')
      autoUpdater.emit('before-quit-for-update')
      app.emit('before-quit', { preventDefault() { throw Error('Update restart blocked') } })
      return globalShortcut.isRegistered('Alt+Shift+A')
    })).toBe(true)
  })
})
