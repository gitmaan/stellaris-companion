const fs = require('fs/promises')
const os = require('os')
const path = require('path')
const { test, expect, _electron: electron } = require('@playwright/test')
const { createMockChronicleBackend } = require('./helpers/mockBackend')
const { firstLoadedWindow, getElectronLaunchArgs } = require('./helpers/electronLaunch')
const { openChapterNavigation } = require('./helpers/chronicleNavigation')
const en = require('../renderer/i18n/locales/en/common.json')
const de = require('../renderer/i18n/locales/de/common.json')

const chapter = {
  id: 'chapter-1', number: 1, title: 'The Long War', start_date: '2200.01.01', end_date: '2210.01.01', summary: '',
  is_finalized: true, context_stale: false, can_regenerate: true,
  narrative: 'The fleets gathered.\n\n=== THE WAR IS OVER ===\n\n> "We won\'t kneel."\n> — Admiral Kira',
}

async function withApp(backend, run) {
  const port = await backend.start()
  const profile = await fs.mkdtemp(path.join(os.tmpdir(), 'stellaris-interface-'))
  let app
  try {
    app = await electron.launch({
      args: getElectronLaunchArgs(path.resolve(__dirname, '../main.js')),
      env: { ...process.env, NODE_ENV: 'test', E2E: '1', E2E_ONBOARDING_COMPLETE: '1', E2E_BACKEND_CONFIGURED: '1', E2E_SKIP_BACKEND_AUTOSTART: '1', E2E_FAKE_SECURE_STORAGE: '1', E2E_HEALTH_CHECK_INTERVAL_MS: '200', E2E_USER_DATA_DIR: profile, STELLARIS_API_PORT: String(port), STELLARIS_API_TOKEN: 'interface-test' },
    })
    const page = await firstLoadedWindow(app)
    await page.evaluate(() => window.electronAPI.saveSettings({ chronicleRefreshMode: 'manual' }))
    await page.reload()
    await expect(page.locator('#page-chat textarea')).toBeEnabled()
    await run(page, app)
  } finally {
    if (app) await app.close()
    await backend.stop()
    await fs.rm(profile, { recursive: true, force: true })
  }
}

const open = (page, tab) => page.locator(`button[aria-controls="page-${tab}"]`).click()
const send = (app, channel, payload) => app.evaluate(({ BrowserWindow }, [channel, payload]) => {
  BrowserWindow.getAllWindows()[0].webContents.send(channel, payload)
}, [channel, payload])

test('Chronicle keeps the open story and a chapter draft while the archive changes', async () => {
  const backend = createMockChronicleBackend({
    chapters: [chapter],
    campaigns: [
      { saveId: 'save-1', empireName: 'United Nations of Earth', current: true, hasChronicle: true, snapshotCount: 3, eventCount: 2 },
      { saveId: 'save-2', empireName: 'Tzynn Empire', current: false, hasChronicle: false, snapshotCount: 1, eventCount: 0 },
    ],
  })
  await withApp(backend, async page => {
    await open(page, 'chronicle')
    const block = page.locator('#chapter-1')
    await expect(block).toBeVisible()

    // Choosing the campaign that is already open must not blank the story.
    await openChapterNavigation(page)
    await page.locator('[aria-haspopup="listbox"]').click()
    await page.getByRole('option', { name: /United Nations of Earth/ }).click()
    await expect(block).toBeVisible()

    // Another part of the archive changes during an edit. The save still works.
    const text = page.getByRole('textbox', { name: en.continuity.chapterText, exact: true })
    const save = page.getByRole('button', { name: en.continuity.saveChanges, exact: true })
    const edit = async () => {
      await block.locator('summary').click()
      await block.getByRole('button', { name: en.continuity.editText, exact: true }).click()
    }
    const reload = async () => {
      const loaded = page.waitForFunction(() => window.electronAPI.backend.cachedChronicle('save-1', 'en').then(() => true))
      await page.evaluate(() => window.dispatchEvent(new Event('focus')))
      await loaded
    }
    await edit()
    await text.fill(`Edited opening.\n\n${chapter.narrative}`)
    backend.changeArchive()
    await page.waitForTimeout(2100) // Focus refreshes are limited to one every two seconds.
    await reload()
    await save.click()
    await expect(block.getByText('Edited opening.')).toBeVisible()

    // Quotes and declarations keep their formatting once a chapter is plain text.
    await expect(block.locator('.chronicle-declaration')).toHaveText('THE WAR IS OVER')
    await expect(block.locator('.chronicle-quote')).toContainText("We won't kneel.")
    await expect(block.locator('.chronicle-quote footer')).toHaveText('— Admiral Kira')
    await expect(block.locator('.chronicle-narrative')).not.toContainText('===')

    // A change to this chapter is still a conflict, and the draft stays.
    await edit()
    await text.fill('My draft.')
    backend.changeArchive(chapters => { chapters[0].narrative = 'Changed elsewhere.' })
    await page.waitForTimeout(2100)
    await reload()
    await save.click()
    await expect(page.getByText(en.continuity.editConflict)).toBeVisible()
    await expect(text).toHaveValue('My draft.')
  })
})

test('Story style cannot overwrite instructions that failed to load', async () => {
  const backend = createMockChronicleBackend({ chapters: [chapter], chronicleCustomInstructions: { 'save-1': 'Dry and formal' } })
  backend.setChronicleCustomError(true)
  await withApp(backend, async page => {
    await open(page, 'chronicle')
    await expect(page.locator('#chapter-1')).toBeVisible()
    const navigation = await openChapterNavigation(page)
    await navigation.getByRole('button', { name: en.chronicle.sidebar.storyStyle }).click()
    const panel = page.getByRole('dialog', { name: en.chronicle.narrator.title })
    await expect(panel.getByText(en.chronicle.narrator.loadError)).toBeVisible()
    await expect(panel.getByRole('button', { name: en.chronicle.narrator.apply, exact: true })).toBeDisabled()
    backend.setChronicleCustomError(false)
    await panel.getByRole('button', { name: en.common.retry, exact: true }).click()
    await expect(panel.getByRole('textbox')).toHaveValue('Dry and formal')
    await expect(panel.getByRole('button', { name: en.chronicle.narrator.apply, exact: true })).toBeEnabled()
  })
})

test('Advisor style cannot overwrite instructions that failed to load', async () => {
  const backend = createMockChronicleBackend({ chapters: [chapter] })
  await withApp(backend, async page => {
    const openPanel = page.getByRole('button', { name: en.chat.input.advisorInfo, exact: true })
    const panel = page.getByRole('dialog', { name: en.advisorPanel.title })
    const style = panel.getByRole('textbox')
    const save = panel.getByRole('button', { name: en.advisorPanel.saveStyle, exact: true })
    await openPanel.click()
    await style.fill('Dry and formal')
    await save.click()
    await expect(panel.getByText(en.advisorPanel.saved)).toBeVisible()
    await panel.getByRole('button', { name: en.advisorPanel.close }).click()
    await expect(panel).toHaveCount(0)

    backend.setAdvisorCustomError(true)
    await openPanel.click()
    await expect(panel.getByRole('alert')).toContainText(en.chronicle.narrator.loadError)
    await expect(save).toBeDisabled()
    backend.setAdvisorCustomError(false)
    await panel.getByRole('button', { name: en.common.retry, exact: true }).click()
    await expect(style).toHaveValue('Dry and formal')
    await expect(save).toBeEnabled()

    // The button's tooltip must not come back when a click closes the panel.
    await panel.getByRole('button', { name: en.advisorPanel.close }).click()
    await expect(panel).toHaveCount(0)
    await page.waitForTimeout(400)
    await expect(page.getByRole('tooltip')).toHaveCount(0)
  })
})

test('Publishing an edited chapter sends its quotes and declarations as sections', async () => {
  const edited = { ...chapter, narrative: 'The fleets gathered.\n\n=== THE WAR\n\nIS OVER ===\n\n> "We won\'t kneel.\n\nNot today."\n> — Admiral Kira' }
  await withApp(createMockChronicleBackend({ chapters: [edited] }), async page => {
    await open(page, 'chronicle')
    await expect(page.locator('#chapter-1 .chronicle-quote footer')).toHaveText('— Admiral Kira')
    await expect(page.locator('#chapter-1 .chronicle-narrative')).not.toContainText(/===|>/)
    const navigation = await openChapterNavigation(page)
    await navigation.getByRole('button', { name: 'Share Chronicle' }).click()
    await expect(page.getByTestId('publication-json')).toBeAttached()
    const story = JSON.parse(await page.getByTestId('publication-json').textContent())
    expect(story.document.chapters[0].sections).toEqual([
      { type: 'prose', text: 'The fleets gathered.' },
      { type: 'declaration', text: 'THE WAR\n\nIS OVER' },
      { type: 'quote', text: "We won't kneel.\n\nNot today.", attribution: 'Admiral Kira' },
    ])
  })
})

test('Campaign Insights translates the monthly unit', async () => {
  await withApp(createMockChronicleBackend({ chapters: [chapter] }), async page => {
    await page.evaluate(() => window.electronAPI.saveSettings({ language: 'de' }))
    await page.reload()
    await open(page, 'chronicle')
    await expect(page.locator('#chapter-1')).toBeVisible()
    const navigation = await openChapterNavigation(page)
    await navigation.getByRole('button', { name: de.insights.openButton }).click()
    await expect(page.getByRole('dialog').getByText(de.insights.perMonth, { exact: true }).first()).toBeVisible()
  })
})

test('event lines follow the app language and keep the recorded event as the reference', async () => {
  const events = [
    { id: 1, game_date: '2200.02.01', event_type: 'subject_gained', summary: 'New preset_vassal: Vhel Union',
      display: { key: 'subject_gained', params: { subjectType: { term: 'subjectType', id: 'vassal', name: 'vassal' }, empire: 'Vhel Union' } } },
    { id: 2, game_date: '2200.03.01', event_type: 'energy_net_change', summary: 'Energy net: +1250.0 → -10.5 (-1260.5)',
      display: { key: 'energy_net_change', params: { before: 1250, after: -10.5, delta: -1260.5 } } },
    { id: 3, game_date: '2200.04.01', event_type: 'systems_gained', summary: 'Gained 1 system (10 → 11)',
      display: { key: 'systemsGained', params: { count: 1, before: 10, after: 11 } } },
    { id: 4, game_date: '2200.05.01', event_type: 'subject_lost', summary: 'Lost preset_custom: Blorg',
      display: { key: 'subject_lost', params: { subjectType: { term: 'subjectType', id: 'custom', name: 'custom' }, empire: 'Blorg' } } },
    { id: 5, game_date: '2200.06.01', event_type: 'war_started', summary: 'War started: Old War', display: null },
    { id: 6, game_date: '2200.07.01', event_type: 'later', summary: 'From a newer version', display: { key: 'later', params: {} } },
  ]
  const backend = createMockChronicleBackend({ chapters: [chapter], chapterEvents: events, recentEvents: events })
  await withApp(backend, async page => {
    await page.evaluate(() => window.electronAPI.saveSettings({ language: 'de' }))
    await page.reload()
    await open(page, 'chronicle')
    const lines = [
      'Neuer Untertan (Vasall): Vhel Union',
      /^Energie netto: \+1\.250,0 → [-−]10,5 \([-−]1\.260,5\)$/,
      '1 System gewonnen (10 → 11)',
      'Untertan verloren (custom): Blorg',
      'War started: Old War',
      'From a newer version',
    ]
    const block = page.locator('#chapter-1')
    await block.locator('button[aria-expanded]').last().click()
    for (const line of lines) await expect(block.getByText(line)).toBeVisible()

    const navigation = await openChapterNavigation(page)
    await navigation.getByRole('button', { name: de.insights.openButton }).click()
    const dialog = page.getByRole('dialog')
    for (const line of lines) await expect(dialog.getByText(line)).toBeVisible()
    await page.keyboard.press('Escape')
    await expect(dialog).toHaveCount(0)

    await block.locator('[data-ask-event]').first().click()
    const input = page.locator('#page-chat textarea')
    await expect(input).toHaveValue(/Neuer Untertan \(Vasall\): Vhel Union/)
    await input.press('Enter')
    await expect.poll(() => backend.getChatRequests().length).toBe(1)
    expect(backend.getChatRequests()[0].chronicle_event).toMatchObject({ game_date: events[0].game_date, summary: events[0].summary })
  })
})

test('Later hides an update until it is ready, and a failed check keeps Install', async () => {
  await withApp(createMockChronicleBackend(), async (page, app) => {
    const dialog = page.getByRole('dialog', { name: en.update.title })
    const later = dialog.getByRole('button', { name: en.common.later, exact: true })
    await send(app, 'update-available', { version: '9.9.9' })
    await later.click()
    await send(app, 'update-download-progress', 40)
    await page.waitForTimeout(400)
    await expect(dialog).toHaveCount(0)

    await send(app, 'update-downloaded', { version: '9.9.9' })
    await expect(dialog).toBeVisible()
    await send(app, 'update-error', 'net::ERR_INTERNET_DISCONNECTED')
    await page.waitForTimeout(400)
    await expect(dialog.getByRole('button', { name: en.update.installRestart })).toBeEnabled()
    await expect(dialog).not.toContainText('ERR_INTERNET')

    // The hourly check reports the same version again.
    await later.click()
    await send(app, 'update-available', { version: '9.9.9' })
    await send(app, 'update-downloaded', { version: '9.9.9' })
    await page.waitForTimeout(400)
    await expect(dialog).toHaveCount(0)
    await send(app, 'update-available', { version: '9.9.10' })
    await expect(dialog).toBeVisible()
  })
})

test('Settings follows zoom shortcuts, cancels Discord sign-in and keeps an unsent report', async () => {
  await withApp(createMockChronicleBackend(), async (page, app) => {
    await open(page, 'settings')
    const textSize = page.getByLabel(en.settings.textSize, { exact: true })
    await expect(textSize).toHaveValue('1')
    await app.evaluate(({ BrowserWindow, shell }) => {
      shell.openExternal = async () => {}
      BrowserWindow.getAllWindows()[0].webContents.emit('before-input-event', { preventDefault() {} }, { type: 'keyDown', key: '=', control: true, meta: true })
    })
    await expect(textSize).toHaveValue('1.1')

    await page.locator('#page-settings details summary').filter({ hasText: en.settings.moreSettings.title }).click()
    const discord = page.locator('#communications')
    await discord.getByRole('button', { name: en.settings.discord.connect, exact: true }).click()
    await expect(discord.getByRole('button', { name: en.common.cancel, exact: true })).toBeVisible()
    await discord.getByRole('button', { name: en.common.cancel, exact: true }).click()
    await expect(discord.getByRole('button', { name: en.settings.discord.connect, exact: true })).toBeEnabled()

    const report = page.locator('#diagnostics').getByRole('button', { name: en.common.reportIssue, exact: true })
    await report.click()
    const description = page.getByPlaceholder(en.report.descriptionPlaceholder)
    await description.fill('The fleet total looks wrong.')
    await page.keyboard.press('Escape')
    await expect(page.getByRole('dialog')).toHaveCount(0)
    await report.click()
    await expect(description).toHaveValue('The fleet total looks wrong.')
  })
})

const twoCampaigns = [
  { saveId: 'save-1', empireName: 'United Nations of Earth', current: true, hasChronicle: true, snapshotCount: 3, eventCount: 2 },
  { saveId: 'save-2', empireName: 'Tzynn Empire', current: false, hasChronicle: false, snapshotCount: 1, eventCount: 0 },
]

test('unsaved chapter text survives a look at another campaign', async () => {
  await withApp(createMockChronicleBackend({ chapters: [chapter], campaigns: twoCampaigns }), async page => {
    const choose = async name => {
      await openChapterNavigation(page)
      await page.locator('[aria-haspopup="listbox"]').click()
      await page.getByRole('option', { name }).click()
    }
    await open(page, 'chronicle')
    const block = page.locator('#chapter-1')
    await block.locator('summary').click()
    await block.getByRole('button', { name: en.continuity.editText, exact: true }).click()
    const text = page.getByRole('textbox', { name: en.continuity.chapterText, exact: true })
    await text.fill('Three careful paragraphs.')
    await choose(/Tzynn Empire/)
    await expect(text).toHaveCount(0)
    await choose(/United Nations of Earth/)
    await expect(text).toHaveValue('Three careful paragraphs.')

    // Cancel still throws the text away.
    await block.getByRole('button', { name: en.chronicle.content.cancel, exact: true }).click()
    await choose(/Tzynn Empire/)
    await choose(/United Nations of Earth/)
    await expect(block).toBeVisible()
    await expect(text).toHaveCount(0)
  })
})

test('a question cut off by a campaign change is kept with its follow-up', async () => {
  const backend = createMockChronicleBackend({ onChat: () => new Promise(() => {}) })
  await withApp(backend, async page => {
    const input = page.locator('#page-chat textarea')
    await input.fill('Which war should I fight first?')
    await input.press('Enter')
    await expect.poll(() => backend.getChatRequests().length).toBe(1)
    await input.fill('And with which fleet?')
    backend.setHealth({ save_id: 'save-2', empire_name: 'Second nation' })
    await expect(input).toHaveValue('')
    backend.setHealth({ save_id: 'save-1', empire_name: 'United Nations of Earth' })
    await expect(input).toHaveValue('Which war should I fight first?\n\nAnd with which fleet?')
  })
})

test('a new message in a long chat keeps every earlier message reachable', async () => {
  const turns = Array.from({ length: 160 }, (_, i) => ({ id: `turn-${i}`, question: `Question ${i}.`, answer: `Answer ${i}.`, game_date: '2205.01.01', created_at: 1000 + i }))
  const conversations = [{ id: 'long', save_id: 'save-1', title: 'Long chat', created_at: 1000, updated_at: 2000, turns }]
  await withApp(createMockChronicleBackend({ conversations }), async page => {
    const input = page.locator('#page-chat textarea')
    await expect(page.getByText('Answer 159.', { exact: true })).toBeVisible()
    await input.fill('One more')
    await input.press('Enter')
    await expect(page.getByText('Mock strategic response.')).toBeVisible()
    await page.getByRole('button', { name: en.continuity.earlierMessages, exact: true }).click()
    // Question 10 was the first one pushed out of view.
    await expect(page.getByText('Question 10.', { exact: true })).toBeVisible()
  })
})

test('campaigns can be reached in the smallest window with large text', async () => {
  await withApp(createMockChronicleBackend({ chapters: [chapter], campaigns: twoCampaigns }), async (page, app) => {
    await app.evaluate(({ BrowserWindow }) => {
      const window = BrowserWindow.getAllWindows()[0]
      window.setSize(420, 500)
      window.webContents.setZoomFactor(1.4)
    })
    await open(page, 'chronicle')
    await expect(page.locator('button[aria-controls="chronicle-navigation"]')).toBeVisible()
    await openChapterNavigation(page)
    await page.getByRole('button', { name: en.chronicle.sidebar.manageCampaigns }).click()
    const row = page.getByRole('dialog', { name: en.chronicle.history.title }).getByText('Tzynn Empire')
    await row.scrollIntoViewIfNeeded()
    await expect(row).toBeInViewport()
  })
})
