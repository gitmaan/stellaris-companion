const { openChapterNavigation } = require('./helpers/chronicleNavigation')
const fs = require('fs/promises')
const os = require('os')
const path = require('path')

const { test, expect, _electron: electron } = require('@playwright/test')

const { createMockChronicleBackend } = require('./helpers/mockBackend')
const { getElectronLaunchArgs } = require('./helpers/electronLaunch')

const electronDir = path.resolve(__dirname, '..')

async function launchApp(backendPort, userDataDir) {
  return electron.launch({
    args: getElectronLaunchArgs(path.join(electronDir, 'main.js')),
    env: {
      ...process.env,
      NODE_ENV: 'test',
      E2E: '1',
      E2E_ONBOARDING_COMPLETE: '1',
      E2E_BACKEND_CONFIGURED: '1',
      E2E_FAKE_SECURE_STORAGE: '1',
      E2E_SKIP_BACKEND_AUTOSTART: '1',
      E2E_USER_DATA_DIR: userDataDir,
      STELLARIS_API_PORT: String(backendPort),
      STELLARIS_API_TOKEN: 'e2e-token',
      STELLARIS_CHRONICLE_PUBLISHING_API_URL: `http://127.0.0.1:${backendPort}/api/chronicles`,
    },
  })
}

// Only management IDs, revisions and the protocol version travel separately.
function publicFields({ schema_version, client_publication_id, expected_revision, ...story }) {
  return story
}

async function readPreview(page, title) {
  const preview = page.locator('[data-publication-preview]')
  await expect(preview).toContainText(title)
  if (!(await preview.evaluate(el => el.open))) await preview.locator('summary').first().click()
  await expect(preview.getByRole('heading', { name: title, exact: true })).toBeVisible()
  return JSON.parse(await preview.getByTestId('publication-json').textContent())
}

test('publishes, updates, and removes a Chronicle without sending save data', async () => {
  const backend = createMockChronicleBackend()
  const backendPort = await backend.start()
  const userDataDir = await fs.mkdtemp(path.join(os.tmpdir(), 'stellaris-companion-publish-e2e-'))
  const app = await launchApp(backendPort, userDataDir)

  try {
    const page = await app.firstWindow()
    await page.waitForLoadState('domcontentloaded')

    await page.getByRole('button', { name: /Chronicle/i }).click()
    await expect(page.getByText('Old teaser.')).toBeVisible()

    await (await openChapterNavigation(page)).getByRole('button', { name: 'Share Chronicle' }).click()
    await expect(page.getByRole('dialog', { name: 'Share Chronicle' })).toBeVisible()
    await expect(page.getByText(/public story link/)).toBeVisible()
    await expect(page.getByText(/Never your save file, save path, API key, prompts, or AI provider details/)).toBeVisible()
    await expect(page.getByRole('radio')).toHaveCount(0)
    await expect(page.getByText('Anyone with the link', { exact: true })).toHaveCount(0)
    await expect(page.getByText('Request public discovery', { exact: true })).toHaveCount(0)
    await expect(page.getByText(/random management key/)).not.toBeVisible()
    await page.getByText('How updates and removal work', { exact: true }).click()
    await expect(page.getByText(/random management key/)).toBeVisible()
    expect(backend.getPublicationRequests().filter(request => request.method === 'POST')).toHaveLength(0)

    const storyTitle = page.getByLabel('Story title')
    await storyTitle.fill('The UNE Chronicle')
    await expect(page.getByText('17/120')).toHaveCount(0)
    const include = page.getByRole('checkbox', { name: 'Include the unfinished current era' })
    await include.uncheck()
    await expect(page.getByRole('button', { name: 'Publish publicly' })).toBeDisabled()
    await expect(page.getByText('Include this era or wait for a completed chapter.')).toBeVisible()
    await include.check()
    const preview = await readPreview(page, 'The UNE Chronicle')
    expect(backend.getPublicationRequests()).toHaveLength(0)
    await page.getByRole('button', { name: 'Publish publicly' }).click()

    await expect(page.getByText('Chronicle published')).toBeVisible()
    await expect(page.getByText('Your public link works now. Archive and search discovery are pending review, so the story remains noindex.')).toBeVisible()
    await expect(page.getByRole('button', { name: 'Copy link' })).toBeVisible()

    const createRequest = await backend.waitForPublicationRequest((request) => request.method === 'POST')
    expect(publicFields(createRequest.body)).toEqual(preview)
    expect(createRequest.headers.authorization).toMatch(/^Bearer [A-Za-z0-9_-]{43}$/)
    expect(createRequest.headers['x-publisher-id']).toMatch(/^[0-9a-f-]{36}$/)
    expect(createRequest.body.title).toBe('The UNE Chronicle')
    expect(createRequest.body.empire_name).toBe('United Nations of Earth')
    expect(createRequest.body.visibility).toBe('discoverable')
    expect(createRequest.body.client_publication_id).toMatch(/^[0-9a-f-]{36}$/)
    expect(createRequest.body.document.current_era.narrative).toBe('Old teaser.')
    expect(createRequest.body.document.current_era.sections[0]).toEqual({
      type: 'prose',
      text: 'Old teaser.',
    })
    expect(JSON.stringify(createRequest.body)).not.toContain('save-1')
    expect(JSON.stringify(createRequest.body)).not.toContain('mock\\\\save.sav')

    await storyTitle.fill('The UNE Chronicle, Revised')
    await page.getByRole('dialog', { name: 'Share Chronicle' }).getByRole('button', { name: 'Update story' }).click()
    await expect(page.getByText('Your public link works now. Archive and search discovery are pending review, so the story remains noindex.')).toBeVisible()

    const updateRequest = await backend.waitForPublicationRequest((request) => request.method === 'PUT')
    expect(updateRequest.body.expected_revision).toBe(1)
    expect(updateRequest.body.visibility).toBe('discoverable')
    expect(updateRequest.body.title).toBe('The UNE Chronicle, Revised')

    await page.getByText('Manage publication', { exact: true }).click()
    await page.getByRole('button', { name: 'Remove published story' }).click()
    await page.getByRole('button', { name: 'Confirm permanent removal' }).click()
    await expect(page.getByText('Chronicle published')).not.toBeVisible()

    const deleteRequest = await backend.waitForPublicationRequest((request) => request.method === 'DELETE')
    expect(deleteRequest.body.expected_revision).toBe(2)
  } finally {
    await app.close()
    await backend.stop()
    await fs.rm(userDataDir, { recursive: true, force: true })
  }
})

test('updating an existing unlisted Chronicle preserves its visibility', async () => {
  const backend = createMockChronicleBackend()
  const backendPort = await backend.start()
  const userDataDir = await fs.mkdtemp(path.join(os.tmpdir(), 'stellaris-companion-unlisted-e2e-'))
  const app = await launchApp(backendPort, userDataDir)

  try {
    const page = await app.firstWindow()
    await page.waitForLoadState('domcontentloaded')
    await page.getByRole('button', { name: /Chronicle/i }).click()
    await expect(page.getByText('Old teaser.')).toBeVisible()

    // Seed a publication from the previous UI through the real IPC against the local mock.
    const seeded = await page.evaluate(() => window.electronAPI.chroniclePublishing.publish({
      saveId: 'save-1',
      title: 'Existing unlisted story',
      empireName: 'United Nations of Earth',
      language: 'en',
      visibility: 'unlisted',
      document: {
        chapters: [],
        current_era: {
          start_date: '2200.01.01',
          events_covered: 2,
          narrative: 'Old teaser.',
          sections: [{ type: 'prose', text: 'Old teaser.' }],
        },
      },
    }))
    expect(seeded.ok, JSON.stringify(seeded)).toBe(true)

    await (await openChapterNavigation(page)).getByRole('button', { name: 'Share Chronicle' }).click()
    await expect(page.getByText('This story is private-by-link and excluded from search discovery.')).toBeVisible()
    await expect(page.getByText(/Anyone with the link can read this story/)).toBeVisible()
    await page.getByLabel('Story title').fill('Updated unlisted story')
    const preview = await readPreview(page, 'Updated unlisted story')
    // The seeded publication is the only request, even for an existing story.
    expect(backend.getPublicationRequests().map(r => r.method)).toEqual(['POST'])
    await page.getByRole('dialog', { name: 'Share Chronicle' }).getByRole('button', { name: 'Update story' }).click()

    const request = await backend.waitForPublicationRequest(request => request.method === 'PUT')
    expect(publicFields(request.body)).toEqual(preview)
    expect(request.body.visibility).toBe('unlisted')
    expect(request.body.title).toBe('Updated unlisted story')
    await expect(page.getByText('This story is private-by-link and excluded from search discovery.')).toBeVisible()
  } finally {
    await app.close()
    await backend.stop()
    await fs.rm(userDataDir, { recursive: true, force: true })
  }
})

test('edited chapters preview the exact public fields and can omit the unfinished era', async () => {
  const backend = createMockChronicleBackend({
    initialNarrative: 'Do not include this unfinished sentence.',
    currentEra: { context_stale: true },
    chapters: [{
      id: 'chapter-id-private', number: 1, title: 'A revised chapter',
      start_date: '2200.01.01', end_date: '2201.02.02',
      narrative: 'The new story.', summary: '', manual_edit_locked: true,
      provider: 'provider-private', model: 'model-private', can_undo: true,
      is_finalized: true, context_stale: false, can_regenerate: false,
    }],
  })
  const port = await backend.start()
  const profile = await fs.mkdtemp(path.join(os.tmpdir(), 'stellaris-companion-preview-'))
  const app = await launchApp(port, profile)
  try {
    const page = await app.firstWindow()
    await page.getByRole('button', { name: /Chronicle/i }).click()
    await expect(page.locator('#current-era')).toContainText('unfinished sentence')
    await (await openChapterNavigation(page)).getByRole('button', { name: 'Share Chronicle' }).click()
    const include = page.getByRole('checkbox', { name: 'Include the unfinished current era' })
    await expect(include).not.toBeChecked()
    await include.check()
    const title = page.getByLabel('Story title')
    await title.fill('  The first draft  ')
    const first = await readPreview(page, 'The first draft')
    expect(first.document.current_era.narrative).toContain('unfinished sentence')
    await include.uncheck()
    await title.fill('   ')
    await expect(page.getByRole('button', { name: 'Publish publicly' })).toBeDisabled()
    await expect(page.locator('[data-publication-preview]')).toHaveCount(0)
    await title.fill('  The final story  ')
    const preview = await readPreview(page, 'The final story')
    expect(preview.document).not.toHaveProperty('current_era')
    expect(preview.document.chapters[0].summary).toBe('A revised chapter')
    expect(JSON.stringify(preview)).not.toMatch(/unfinished|private|save-1|manual_edit_locked|can_undo/)
    expect(backend.getPublicationRequests()).toHaveLength(0)
    await page.getByRole('button', { name: 'Publish publicly' }).click()
    const request = await backend.waitForPublicationRequest(r => r.method === 'POST')
    expect(publicFields(request.body)).toEqual(preview)
  } finally {
    await app.close()
    await backend.stop()
    await fs.rm(profile, { recursive: true, force: true })
  }
})

test('a revision conflict refreshes the preview once and a late status cannot replace a reopened draft', async () => {
  const backend = createMockChronicleBackend()
  const port = await backend.start()
  const profile = await fs.mkdtemp(path.join(os.tmpdir(), 'stellaris-publication-conflict-'))
  const app = await launchApp(port, profile)
  try {
    await app.evaluate(({ ipcMain }) => {
      const status = title => ({ ok: true, data: { receipt: {
        title, visibility: 'unlisted', publicUrl: 'https://example.invalid/story', revision: 2,
      } } })
      globalThis.statusRequests = []
      globalThis.publishAttempts = []
      ipcMain.removeHandler('chronicle-publishing:status')
      ipcMain.handle('chronicle-publishing:status', (_event, { localOnly }) => {
        globalThis.statusRequests.push(localOnly)
        if (localOnly) return status('Saved story')
        if (globalThis.statusRequests.length === 2) return status('Newer story')
        return new Promise(resolve => {
          globalThis.finishOldCheck = () => resolve(status('Late status'))
        })
      })
      ipcMain.removeHandler('chronicle-publishing:publish')
      ipcMain.handle('chronicle-publishing:publish', (_event, story) => {
        globalThis.publishAttempts.push(story.title)
        return { ok: false, error: { code: 'revision_conflict', message: 'A newer revision exists.' } }
      })
    })
    const page = await app.firstWindow()
    await page.locator('button[aria-controls="page-chronicle"]').click()
    await expect(page.getByText('Old teaser.')).toBeVisible()
    const open = async () => (await openChapterNavigation(page)).getByRole('button', { name: 'Share Chronicle' }).click()
    const dialog = page.getByRole('dialog', { name: 'Share Chronicle' })
    const title = page.getByLabel('Story title')
    await open()
    await expect(title).toHaveValue('Saved story')
    await title.fill('My draft')
    await readPreview(page, 'My draft')
    await dialog.getByRole('button', { name: 'Update story' }).click()
    await expect(dialog.getByRole('alert')).toContainText('This story was changed since it was last loaded.')
    expect((await readPreview(page, 'Newer story')).visibility).toBe('unlisted')
    await dialog.getByText('Manage publication').click()
    await dialog.getByRole('button', { name: 'Check online status' }).click()
    await expect.poll(() => app.evaluate(() => typeof globalThis.finishOldCheck)).toBe('function')
    await expect(page.locator('[data-publication-preview]')).toHaveCount(0)
    await page.keyboard.press('Escape')
    await expect(dialog).toHaveCount(0)
    await open()
    await expect(title).toHaveValue('Saved story')
    await title.fill('A different draft')
    await app.evaluate(() => globalThis.finishOldCheck())
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
    await expect(title).toHaveValue('A different draft')
    await readPreview(page, 'A different draft')
    expect(await app.evaluate(() => globalThis.statusRequests)).toEqual([true, false, false, true])
    expect(await app.evaluate(() => globalThis.publishAttempts)).toEqual(['My draft'])
    expect(backend.getPublicationRequests()).toHaveLength(0)
  } finally {
    await app.close()
    await backend.stop()
    await fs.rm(profile, { recursive: true, force: true })
  }
})

test('a long local chapter is preserved with specific sharing guidance', async () => {
  const backend = createMockChronicleBackend({
    initialNarrative: 'The current era.',
    chapters: [{
      number: 3, title: 'A'.repeat(161), narrative: 'The story.', summary: ' ',
      start_date: '2200.01.01', end_date: '2201.02.02', manual_edit_locked: true,
      is_finalized: true, context_stale: false, can_regenerate: false,
    }],
  })
  const port = await backend.start()
  const profile = await fs.mkdtemp(path.join(os.tmpdir(), 'stellaris-companion-preview-'))
  const app = await launchApp(port, profile)
  try {
    const page = await app.firstWindow()
    await page.getByRole('button', { name: /Chronicle/i }).click()
    await expect(page.locator('#current-era')).toContainText('The current era.')
    await (await openChapterNavigation(page)).getByRole('button', { name: 'Share Chronicle' }).click()
    await expect(page.getByText('To share chapter 3, shorten “Chapter title” to 160 characters or fewer.')).toBeVisible()
    await expect(page.getByRole('button', { name: 'Publish publicly' })).toBeDisabled()
    expect(backend.getPublicationRequests()).toHaveLength(0)
  } finally {
    await app.close()
    await backend.stop()
    await fs.rm(profile, { recursive: true, force: true })
  }
})
