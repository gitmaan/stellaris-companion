const fs = require('node:fs/promises')
const os = require('node:os')
const path = require('node:path')
const { test, expect, _electron: electron } = require('@playwright/test')
const { createMockChronicleBackend } = require('./helpers/mockBackend')
const { firstLoadedWindow, getElectronLaunchOptions } = require('./helpers/electronLaunch')
const en = require('../renderer/i18n/locales/en/common.json')

test('donating saves from Settings: choice, multiplayer warning, consent and receipt', async ({}, testInfo) => {
  test.setTimeout(120_000)
  const backend = createMockChronicleBackend()
  const port = await backend.start()
  const profile = await fs.mkdtemp(path.join(os.tmpdir(), 'save-donation-ui-'))
  let app
  try {
    await fs.writeFile(path.join(profile, 'settings.json'), JSON.stringify({ language: 'en', hasCompletedOnboarding: true }))
    app = await electron.launch({ ...getElectronLaunchOptions(path.resolve(__dirname, '../main.js')), env: {
      ...process.env, NODE_ENV: 'test', E2E: '1', E2E_BACKEND_CONFIGURED: '1', E2E_SKIP_BACKEND_AUTOSTART: '1', E2E_FAKE_SECURE_STORAGE: '1',
      E2E_USER_DATA_DIR: profile, STELLARIS_API_PORT: String(port), STELLARIS_API_TOKEN: 'donation-test',
    } })
    const page = await firstLoadedWindow(app)
    await page.route(/^https?:\/\//, route => route.abort())
    await app.evaluate(async ({ app, ipcMain, BrowserWindow }) => {
      const require = process.mainModule.require.bind(process.mainModule)
      const fs = require('node:fs/promises'), path = require('node:path'), crypto = require('node:crypto')
      const { createSaveDonationService, registerSaveDonationIpc, CONSENT_VERSION } = require(path.join(app.getAppPath(), 'main/saveDonations'))
      const values = new Map(), secrets = new Map()
      globalThis.donationFixture = { registrations: [], uploads: 0 }
      const save = (name, multiplayer) => ({ path: `/synthetic/${name}`, filename: name, sizeBytes: 2_400_000, modifiedAt: 1, empireName: 'Synthetic Union', gameDate: name.replace('.sav', ''), gameVersion: 'Corvus v4.2.4', playerCount: multiplayer ? 3 : 1, multiplayer })
      const service = createSaveDonationService({
        directory: path.join(app.getPath('userData'), 'fixture-donations'),
        store: { get: (key, fallback) => values.get(key) ?? fallback, set: (key, value) => values.set(key, value) },
        getSecret: key => secrets.get(key), setSecret: (key, value) => value ? secrets.set(key, value) : secrets.delete(key),
        listCandidates: async () => ({ campaign: 'synthetic_1', saves: [save('2251.01.01.sav', false), save('2250.07.01.sav', true)] }),
        // The invitation has a button with the same name as the one in Settings.
        suppressPrompt: true,
        prepare: async ({ destination }) => {
          const bytes = Buffer.from('PK\x03\x04prepared synthetic copy')
          await fs.writeFile(destination, bytes)
          return { sha256: crypto.createHash('sha256').update(bytes).digest('hex'), sizeBytes: bytes.length, empireName: 'Synthetic Union', gameDate: '2251.01.01', gameVersion: 'Corvus v4.2.4', playerCount: 1, multiplayer: false }
        },
        notify: event => BrowserWindow.getAllWindows()[0].webContents.send('save-donations:progress', event),
        fetchImpl: async (url, options = {}) => {
          if (url.endsWith('/capabilities')) return Response.json({ enabled: true, consentVersion: CONSENT_VERSION })
          if (options.method === 'POST') {
            const body = JSON.parse(options.body)
            globalThis.donationFixture.registrations.push(body)
            return Response.json({ id: body.id, status: 'pending' }, { status: 201 })
          }
          for await (const _ of options.body) { /* drain */ }
          globalThis.donationFixture.uploads++
          return Response.json({ id: url.split('/').pop(), status: 'ready' }, { status: 201 })
        },
      })
      for (const method of ['candidates', 'donate', 'retry', 'list', 'promptState', 'dismissPrompt']) ipcMain.removeHandler(`save-donations:${method}`)
      registerSaveDonationIpc({ ipcMain, validateSender: () => {}, service })
    })
    await page.getByRole('tab', { name: en.app.tabs.settings }).or(page.getByRole('button', { name: en.app.tabs.settings })).first().click()
    await page.locator('summary', { hasText: en.settings.moreSettings.title }).click()
    await page.getByRole('button', { name: en.donate.open, exact: true }).click()
    const dialog = page.getByRole('dialog')
    await expect(dialog.getByRole('heading', { name: en.donate.title })).toBeVisible()
    const newest = dialog.getByLabel(/2251\.01\.01/)
    const multiplayer = dialog.getByLabel(/2250\.07\.01/)
    await expect(newest).toBeChecked()
    await expect(multiplayer).not.toBeChecked()
    await expect(dialog.getByText(en.donate.multiplayerWarning)).toHaveCount(0)
    await multiplayer.check()
    await expect(dialog.getByText(en.donate.multiplayerWarning)).toBeVisible()
    await multiplayer.uncheck()
    const submit = dialog.getByRole('button', { name: en.donate.submit, exact: true })
    await expect(submit).toBeDisabled()
    await dialog.getByLabel(en.donate.noteLabel).fill('Synthetic late-game note')
    await dialog.getByLabel(en.donate.consent).check()
    await page.screenshot({ path: testInfo.outputPath('donate-consent.png') })
    await submit.click()
    await expect(dialog.getByText(en.donate.thanks, { exact: true })).toBeVisible()
    await expect(dialog.getByText(en.donate.status.ready, { exact: false })).toBeVisible()
    await page.screenshot({ path: testInfo.outputPath('donate-done.png') })
    const fixture = await app.evaluate(() => globalThis.donationFixture)
    expect(fixture.uploads).toBe(1)
    expect(fixture.registrations).toHaveLength(1)
    expect(fixture.registrations[0].note).toBe('Synthetic late-game note')
    expect(JSON.stringify(fixture.registrations[0])).not.toContain('/synthetic/')
  } finally {
    if (app) await app.close().catch(() => {})
    await backend.stop()
    await fs.rm(profile, { recursive: true, force: true })
  }
})

test('the one-time invitation appears for a campaign with saves and stays dismissed', async () => {
  test.setTimeout(120_000)
  const backend = createMockChronicleBackend()
  const port = await backend.start()
  const profile = await fs.mkdtemp(path.join(os.tmpdir(), 'save-donation-prompt-'))
  let app
  try {
    await fs.writeFile(path.join(profile, 'settings.json'), JSON.stringify({ language: 'en', hasCompletedOnboarding: true }))
    app = await electron.launch({ ...getElectronLaunchOptions(path.resolve(__dirname, '../main.js')), env: {
      ...process.env, NODE_ENV: 'test', E2E: '1', E2E_BACKEND_CONFIGURED: '1', E2E_SKIP_BACKEND_AUTOSTART: '1', E2E_FAKE_SECURE_STORAGE: '1',
      E2E_USER_DATA_DIR: profile, STELLARIS_API_PORT: String(port), STELLARIS_API_TOKEN: 'donation-test', E2E_DONATION_PROMPT: '1',
    } })
    const page = await firstLoadedWindow(app)
    await page.route(/^https?:\/\//, route => route.abort())
    const card = page.getByRole('group', { name: en.donate.prompt.title })
    await expect(card).toBeVisible({ timeout: 30_000 })
    await expect(page.getByRole('complementary')).toHaveCount(0)
    await card.getByRole('button', { name: en.donate.prompt.later, exact: true }).click()
    await expect(card).toHaveCount(0)
    await expect.poll(async () => JSON.parse(await fs.readFile(path.join(profile, 'settings.json'), 'utf8')).saveDonationPromptDismissed).toBe(true)
  } finally {
    if (app) await app.close().catch(() => {})
    await backend.stop()
    await fs.rm(profile, { recursive: true, force: true })
  }
})
