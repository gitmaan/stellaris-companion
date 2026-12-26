const fs = require('node:fs/promises')
const os = require('node:os')
const path = require('node:path')
const { test, expect, _electron: electron } = require('@playwright/test')
const { createMockChronicleBackend } = require('./helpers/mockBackend')
const { firstLoadedWindow, getElectronLaunchOptions, assertPackagedApp } = require('./helpers/electronLaunch')
const releaseFeed = require('../../announcements.json')

const electronDir = path.resolve(__dirname, '..')

// These journeys verify real native visibility, including read acknowledgments
// while hidden. Linux CI runs them in Xvfb; local hidden runs must stay hidden.
test.skip(process.env.E2E_SHOW_WINDOWS !== '1', 'Native window visibility is exercised in visible-window CI')

function announcement(id) {
  return { id, severity: 'info', title: `Fictional transmission: ${id}`, body: 'A local test announcement.', publishedAt: '2020-01-01T00:00:00Z' }
}

async function setup(settings) {
  const backend = createMockChronicleBackend()
  const port = await backend.start()
  const profile = await fs.mkdtemp(path.join(os.tmpdir(), 'stellaris-transmissions-e2e-'))
  const saves = path.join(profile, 'fictional-saves')
  await fs.mkdir(saves)
  await fs.writeFile(path.join(profile, 'settings.json'), JSON.stringify({ language: 'en', ...settings }))
  let app
  return {
    async launch(items) {
      if (app) await app.close()
      app = await electron.launch({
        ...getElectronLaunchOptions(path.join(electronDir, 'main.js')),
        env: {
          ...process.env,
          NODE_ENV: 'test', E2E: '1', E2E_SKIP_BACKEND_AUTOSTART: '1',
          E2E_USER_DATA_DIR: profile, E2E_SAVE_DIR: saves,
          E2E_ANNOUNCEMENTS_FIXTURE: JSON.stringify({ version: 1, announcements: items }),
          STELLARIS_API_PORT: String(port), STELLARIS_API_TOKEN: 'fictional-transmissions-token',
        },
      })
      await assertPackagedApp(app)
      // Exercise the real window-open handler without launching a browser or sending feedback.
      await app.evaluate(({ shell }) => {
        globalThis.announcementExternalUrls = []
        shell.openExternal = async (url) => { globalThis.announcementExternalUrls.push(url) }
      })
      return firstLoadedWindow(app)
    },
    async externalUrls() {
      return app.evaluate(() => globalThis.announcementExternalUrls)
    },
    async isVisible() {
      return app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows()[0].isVisible())
    },
    async storedReadIds() {
      const settings = JSON.parse(await fs.readFile(path.join(profile, 'settings.json'), 'utf8'))
      return settings.announcementsReadIds || []
    },
    async hide() {
      await app.evaluate(async ({ BrowserWindow }) => {
        const window = BrowserWindow.getAllWindows()[0]
        await new Promise((resolve) => {
          window.once('hide', () => resolve())
          window.hide()
        })
      })
    },
    async show() {
      await app.evaluate(async ({ BrowserWindow }) => {
        const window = BrowserWindow.getAllWindows()[0]
        await new Promise((resolve) => {
          window.once('show', () => resolve())
          window.show()
        })
        window.focus()
      })
    },
    async updateFeed(items, push = false) {
      await app.evaluate(({ BrowserWindow }, { items, push }) => {
        process.env.E2E_ANNOUNCEMENTS_FIXTURE = JSON.stringify({ version: 1, announcements: items })
        if (push) BrowserWindow.getAllWindows()[0].webContents.send('announcements-updated', items)
      }, { items, push })
    },
    async dispose() {
      if (app) await app.close().catch(() => {})
      await backend.stop()
      await fs.rm(profile, { recursive: true, force: true })
    },
  }
}

async function readIds(page) {
  return page.evaluate(() => window.electronAPI.announcements.getReadIds())
}

test('the illustrated release announcement opens once and remains available from Config', async ({}, info) => {
  const version = require('../package.json').version
  // Betas and small releases have no illustrated announcement of their own. Use the
  // latest one in the feed then, so the journey still runs for every release.
  const own = releaseFeed.announcements.find(item => item.id === 'whats-new-' + version)
  const release = own || releaseFeed.announcements.find(item => item.id.startsWith('whats-new-'))
  test.skip(!release, 'No illustrated announcement is in the feed')
  // Electron launched from source reports its runtime version. The service
  // tests check version eligibility separately.
  const item = { ...release, publishedAt: '2020-01-01T00:00:00Z', minVersion: undefined, maxVersion: undefined }
  const fixture = await setup({ hasCompletedOnboarding: true })
  try {
    let page = await fixture.launch([item])
    const card = page.getByRole('dialog', { name: 'Transmissions' })
    await expect(card.getByRole('heading', { name: item.title })).toBeVisible()
    await expect.poll(() => readIds(page)).toContain(item.id)
    await page.screenshot({ path: info.outputPath('transmission.png'), animations: 'disabled' })
    await card.getByRole('link', { name: item.link.label }).click()
    await expect.poll(() => fixture.externalUrls()).toEqual([item.link.url])
    page = await fixture.launch([item])
    await page.locator('button[aria-controls="page-settings"]').click()
    await page.locator('.settings-sections select').selectOption('updates')
    const link = page.locator('#updates').getByRole('link', { name: item.link.label })
    // Config always links to the notes of the version that is running.
    const notesUrl = own ? item.link.url : 'https://github.com/gitmaan/stellaris-companion/releases/tag/v' + version
    await expect(link).toHaveAttribute('href', notesUrl)
    await link.click()
    await expect.poll(() => fixture.externalUrls()).toEqual([notesUrl])
    await expect(page.getByRole('dialog', { name: 'Transmissions' })).toHaveCount(0)
    await page.screenshot({ path: info.outputPath('config.png'), animations: 'disabled' })
  } finally {
    await fixture.dispose()
  }
})

test('the release feedback invitation opens once after a legacy campaign was dismissed and opens its link', async ({}, testInfo) => {
  test.setTimeout(90_000)
  const campaign = releaseFeed.announcements.find((item) => item.link?.url.startsWith('https://galacticfilingcabinet.com/feedback?'))
  test.skip(!campaign, 'No feedback campaign is configured')
  // Use the shipping copy, ID, and destination. Isolate scheduling/version rules
  // from this native UI journey so it remains useful after the campaign expires.
  // The service tests cover eligibility; release preparation validates the live window.
  const item = { ...campaign, publishedAt: '2020-01-01T00:00:00Z', expiresAt: undefined, minVersion: undefined, maxVersion: undefined }
  const previousId = 'feedback-help-shape-what-comes-next-2026-10'
  expect(item.id).not.toBe(previousId)
  const fixture = await setup({
    hasCompletedOnboarding: true,
    announcementsDismissed: [previousId],
    // Stable 1.1.0 stored a timestamp, not a read-ID list. Exercise its real migration.
    announcementsLastRead: Date.now(),
    announcementsCache: { fetchedAt: Date.now() - 1000, data: { version: 1, announcements: [announcement(previousId)] } },
  })
  try {
    let page = await fixture.launch([item])
    await expect(page.getByRole('dialog', { name: 'Transmissions', exact: true })).toBeVisible()
    await expect(page.getByRole('heading', { name: item.title, exact: true })).toBeVisible()
    await expect.poll(() => readIds(page)).toEqual([previousId, item.id])
    expect(await page.evaluate(() => window.electronAPI.announcements.getDismissed())).toEqual([previousId])
    const link = page.getByRole('link', { name: item.link.label, exact: false })
    await expect(link).toHaveAttribute('href', item.link.url)
    await link.click()
    await expect.poll(() => fixture.externalUrls()).toEqual([item.link.url])
    await page.screenshot({ path: testInfo.outputPath('release-feedback-invitation.png'), animations: 'disabled' })
    await testInfo.attach('release-feedback-campaign', { body: JSON.stringify(campaign, null, 2), contentType: 'application/json' })
    await page.keyboard.press('Escape')

    page = await fixture.launch([item])
    await expect(page.getByTitle('Transmissions', { exact: true })).toBeVisible()
    await expect.poll(() => readIds(page)).toEqual([previousId, item.id])
    await page.waitForTimeout(500)
    await expect(page.getByRole('heading', { name: item.title, exact: true })).toHaveCount(0)
    await page.getByTitle('Transmissions', { exact: true }).click()
    await expect(page.getByRole('heading', { name: item.title, exact: true })).toBeVisible()
  } finally {
    await fixture.dispose()
  }
})

test('a transmission opens once across launches, and a delayed new ID still opens', async ({}, testInfo) => {
  test.setTimeout(90_000)
  const first = announcement('first')
  const delayed = announcement('delayed')
  const dismissed = announcement('dismissed')
  const fixture = await setup({ hasCompletedOnboarding: true, announcementsDismissed: [dismissed.id] })
  try {
    let page = await fixture.launch([first, dismissed])
    await expect(page.getByRole('heading', { name: first.title })).toBeVisible()
    await expect(page.getByRole('heading', { name: dismissed.title })).toHaveCount(0)
    await expect.poll(() => readIds(page)).toEqual([first.id])
    await page.screenshot({ path: testInfo.outputPath('transmission-opened.png'), animations: 'disabled' })
    await page.keyboard.press('Escape')
    await expect(page.getByRole('heading', { name: first.title })).toHaveCount(0)

    page = await fixture.launch([first, dismissed])
    await expect(page.getByTitle('Transmissions', { exact: true })).toBeVisible()
    await expect.poll(() => readIds(page)).toEqual([first.id])
    // Observe longer than the panel's entrance animation to catch a repeat auto-open.
    await page.waitForTimeout(500)
    await expect(page.getByRole('heading', { name: first.title })).toHaveCount(0)
    await page.getByTitle('Transmissions', { exact: true }).click()
    await expect(page.getByRole('heading', { name: first.title })).toBeVisible()

    page = await fixture.launch([first, delayed, dismissed])
    await expect(page.getByRole('heading', { name: delayed.title })).toBeVisible()
    await expect.poll(() => readIds(page)).toEqual([first.id, delayed.id])
    await expect(page.getByRole('heading', { name: dismissed.title })).toHaveCount(0)
    await page.getByRole('button', { name: 'Dismiss', exact: true }).last().click()
    await page.getByRole('button', { name: 'Dismiss', exact: true }).click()
    await expect(page.getByTitle('Transmissions', { exact: true })).toHaveCount(0)

    page = await fixture.launch([first, delayed, dismissed])
    await expect(page.getByRole('button', { name: /Config/ })).toBeVisible()
    await expect(page.getByRole('heading', { name: delayed.title })).toHaveCount(0)
    expect((await page.evaluate(() => window.electronAPI.announcements.getDismissed())).sort()).toEqual(['delayed', 'dismissed', 'first'])
  } finally {
    await fixture.dispose()
  }
})

test('first-run onboarding finishes before transmissions are opened or marked read', async () => {
  test.setTimeout(60_000)
  const item = announcement('after-onboarding')
  const fixture = await setup({ hasCompletedOnboarding: false })
  try {
    const page = await fixture.launch([item])
    await expect(page.getByRole('dialog')).toBeVisible()
    // The status-bar entry proves the feed has arrived while onboarding is open.
    await expect(page.getByRole('button', { name: /Transmissions/ })).toBeAttached()
    await expect(page.getByRole('heading', { name: item.title })).toHaveCount(0)
    expect(await readIds(page)).toEqual([])
    await page.getByRole('button', { name: 'Set up later', exact: true }).click()
    await page.getByRole('heading', { name: 'Find your saves', exact: true }).waitFor()
    expect(await readIds(page)).toEqual([])
    await page.getByRole('button', { name: 'Set up later', exact: true }).click()
    await expect(page.getByRole('dialog', { name: 'Find your saves', exact: true })).toHaveCount(0)
    await expect(page.getByRole('dialog', { name: 'Transmissions', exact: true })).toBeVisible()
    await expect(page.getByRole('heading', { name: item.title })).toBeVisible()
    await expect.poll(() => readIds(page)).toEqual([item.id])
  } finally {
    await fixture.dispose()
  }
})

test('reopening from the tray refreshes the feed and does not lose hidden transmissions', async () => {
  test.setTimeout(60_000)
  const first = announcement('first')
  const hidden = announcement('received-while-hidden')
  const fresh = announcement('fresh-on-reopen')
  const fixture = await setup({ hasCompletedOnboarding: true })
  try {
    const page = await fixture.launch([first])
    await expect(page.getByRole('heading', { name: first.title })).toBeVisible()
    await expect.poll(() => readIds(page)).toEqual([first.id])
    await page.keyboard.press('Escape')
    await expect(page.getByRole('heading', { name: first.title })).toHaveCount(0)

    await fixture.hide()
    expect(await fixture.isVisible()).toBe(false)
    await fixture.updateFeed([first, hidden], true)
    // A hidden renderer may defer all work, including Playwright evaluation.
    // Inspect persisted state here; exercise rendered content after reopening.
    expect(await fixture.storedReadIds()).toEqual([first.id])

    await fixture.show()
    await expect(page.getByRole('heading', { name: hidden.title })).toBeVisible()
    await expect.poll(() => readIds(page)).toEqual([first.id, hidden.id])
    await page.keyboard.press('Escape')
    await expect(page.getByRole('heading', { name: hidden.title })).toHaveCount(0)

    await fixture.hide()
    expect(await fixture.isVisible()).toBe(false)
    // No push: visibility alone must refresh a feed that changed in the tray.
    await fixture.updateFeed([first, hidden, fresh])
    await fixture.show()
    await expect(page.getByRole('heading', { name: fresh.title })).toBeVisible()
    await expect.poll(() => readIds(page)).toEqual([first.id, hidden.id, fresh.id])
  } finally {
    await fixture.dispose()
  }
})
