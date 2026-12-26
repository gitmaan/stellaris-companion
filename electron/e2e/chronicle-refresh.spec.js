const fs = require('fs/promises')
const os = require('os')
const path = require('path')

const { test, expect, _electron: electron } = require('@playwright/test')

const { openChapterNavigation } = require('./helpers/chronicleNavigation')
const { createMockChronicleBackend } = require('./helpers/mockBackend')
const { firstLoadedWindow, getElectronLaunchArgs } = require('./helpers/electronLaunch')

const electronDir = path.resolve(__dirname, '..')

async function installVisibilityShim(page) {
  await page.evaluate(() => {
    if (window.__e2eVisibilityShimInstalled) return

    let visibilityState = 'visible'
    Object.defineProperty(document, 'visibilityState', {
      configurable: true,
      get: () => visibilityState,
    })
    Object.defineProperty(document, 'hidden', {
      configurable: true,
      get: () => visibilityState !== 'visible',
    })

    window.__setE2EVisibilityState = (nextState) => {
      visibilityState = nextState
      document.dispatchEvent(new Event('visibilitychange'))
      window.dispatchEvent(new Event(nextState === 'visible' ? 'focus' : 'blur'))
    }

    window.__e2eVisibilityShimInstalled = true
  })
}

async function setVisibilityState(page, nextState) {
  await page.evaluate((state) => {
    window.__setE2EVisibilityState(state)
  }, nextState)
}

async function launchApp(backendPort, userDataDir) {
  return electron.launch({
    args: getElectronLaunchArgs(path.join(electronDir, 'main.js')),
    env: {
      ...process.env,
      NODE_ENV: 'test',
      E2E: '1',
      E2E_ONBOARDING_COMPLETE: '1',
      E2E_BACKEND_CONFIGURED: '1',
      E2E_SKIP_BACKEND_AUTOSTART: '1',
      E2E_HEALTH_CHECK_INTERVAL_MS: '200',
      E2E_HEALTH_CHECK_REQUEST_TIMEOUT_MS: '750',
      E2E_HEALTH_CHECK_TIMEOUT_MS: '3000',
      E2E_USER_DATA_DIR: userDataDir,
      STELLARIS_API_PORT: String(backendPort),
      STELLARIS_API_TOKEN: 'e2e-token',
    },
  })
}

test('provider failure preserves the story and pauses automatic requests until Retry', async () => {
  const backend = createMockChronicleBackend()
  const backendPort = await backend.start()
  const userDataDir = await fs.mkdtemp(path.join(os.tmpdir(), 'stellaris-companion-e2e-'))
  const app = await launchApp(backendPort, userDataDir)
  try {
    const page = await firstLoadedWindow(app)
    await installVisibilityShim(page)
    await page.getByRole('button', { name: /Chronicle/i }).click()
    await expect(page.getByText('Old teaser.')).toBeVisible()
    await backend.waitForChronicleRequest(() => true)

    backend.setChronicleError({ code: 'PROVIDER_INVALID_RESPONSE' })
    backend.advanceCampaign()
    await expect(page.getByRole('status').filter({ hasText: 'Automatic updates are paused' })).toBeVisible()
    await expect(page.getByText('Old teaser.')).toBeVisible()
    const countAfterFailure = backend.getChronicleRequests().length

    // Let the normal ingestion, visibility and focus triggers fire again.
    backend.advanceCampaign()
    await setVisibilityState(page, 'hidden')
    await setVisibilityState(page, 'visible')
    await page.waitForTimeout(5000)
    expect(backend.getChronicleRequests()).toHaveLength(countAfterFailure)
    await expect(page.getByText('Old teaser.')).toBeVisible()

    backend.setChronicleError(null)
    await page.getByRole('button', { name: 'Retry', exact: true }).click()
    await expect(page.getByText('Updated after visible refresh.')).toBeVisible()
    await expect(page.getByRole('status').filter({ hasText: 'Automatic updates are paused' })).toHaveCount(0)
    expect(backend.getChronicleRequests()).toHaveLength(countAfterFailure + 1)
  } finally {
    await app.close()
    await backend.stop()
    await fs.rm(userDataDir, { recursive: true, force: true })
  }
})

test('chapters finished before a provider failure appear with the error', async () => {
  const backend = createMockChronicleBackend()
  const backendPort = await backend.start()
  const userDataDir = await fs.mkdtemp(path.join(os.tmpdir(), 'stellaris-companion-e2e-'))
  const app = await launchApp(backendPort, userDataDir)
  try {
    const page = await firstLoadedWindow(app)
    await page.getByRole('button', { name: /Chronicle/i }).click()
    await expect(page.getByText('Old teaser.')).toBeVisible()
    await backend.waitForChronicleRequest(() => true)

    backend.setChronicleError({
      code: 'PROVIDER_INVALID_RESPONSE',
      beforeFailure: () => backend.changeArchive(chapters => chapters.push({
        id: 'kept', number: 1, title: 'A kept chapter', start_date: '2200.01.01', end_date: '2204.01.01',
        narrative: 'Written before the failure.', summary: '', sections: null, is_finalized: true, context_stale: false,
      })),
    })
    backend.advanceCampaign()
    await expect(page.getByRole('status').filter({ hasText: 'Automatic updates are paused' })).toBeVisible()
    await expect(page.getByText('Written before the failure.')).toBeVisible()
  } finally {
    await app.close()
    await backend.stop()
    await fs.rm(userDataDir, { recursive: true, force: true })
  }
})

const words = (count, seed) => Array.from({ length: count }, (_, index) => `${seed}${index}`).join(' ')

// A first chapter that is written piece by piece, saved, and followed by the current era.
function writtenStory() {
  const chapterText = [words(260, 'alpha'), words(260, 'beta')]
  const eraText = words(80, 'gamma')
  const prose = text => ({ type: 'prose', text, attribution: '' })
  const chapter = {
    id: 'first', number: 1, title: 'First light', epigraph: 'So it began.', start_date: '2200.01.01', end_date: '2203.01.01',
    narrative: chapterText.join('\n\n'), sections: chapterText.map(prose), summary: 'A summary.', is_finalized: true, context_stale: false, can_regenerate: true,
  }
  const archive = { chapters: [], language: 'en', current_era: null, pending_chapters: 0, message: null, chronicle: '', cached: false, event_count: 0, generated_at: '', drafts: [] }
  const about = { number: 1, start_date: '2200.01.01', end_date: '2203.01.01', title: chapter.title, epigraph: chapter.epigraph }
  let finish
  const live = {
    reads: 0,
    archive,
    chapterText,
    eraText,
    read: () => { live.reads += 1; return live.archive },
    write: () => new Promise(resolve => { finish = resolve }),
    release: answer => finish(answer),
    draftChapter: sections => { live.archive = { ...archive, drafts: [{ ...about, sections: sections.map(prose) }] } },
    saveChapter: (drafts = []) => {
      live.archive = { ...archive, cached: true, chronicle_revision: 'saved-1', coverage_date: '2203.01.01', chronicle: 'x', chapters: [chapter], drafts }
    },
    draftEra: text => live.saveChapter([{ number: null, start_date: '2203.01.01', end_date: '2205.01.01', title: '', epigraph: '', sections: [prose(text)] }]),
    finish: () => {
      const era = { start_date: '2203.01.01', coverage_date: '2205.01.01', narrative: eraText, sections: [prose(eraText)], events_covered: 3 }
      live.archive = { ...archive, cached: true, chronicle_revision: 'saved-2', coverage_date: '2205.01.01', chronicle: 'x', chapters: [chapter], current_era: era }
      const { drafts, ...body } = live.archive
      finish({ body })
    },
    fail: () => {
      live.saveChapter()
      finish({ status: 502, body: { detail: { error: 'Provider request failed', code: 'PROVIDER_UNAVAILABLE' } } })
    },
  }
  return live
}

test('text appears while it is written and stays in place when it is saved', async () => {
  const live = writtenStory()
  const backend = createMockChronicleBackend({ liveChronicle: live })
  const backendPort = await backend.start()
  const userDataDir = await fs.mkdtemp(path.join(os.tmpdir(), 'stellaris-companion-e2e-'))
  const app = await launchApp(backendPort, userDataDir)
  try {
    const page = await firstLoadedWindow(app)
    await page.getByRole('button', { name: /Chronicle/i }).click()
    await backend.waitForChronicleRequest(() => true)
    const draft = page.locator('[data-chronicle-draft]')
    const scroller = page.locator('[data-chronicle-scroll]')
    await expect(page.locator('#page-chronicle').getByText('Retrieving Chronicle...')).toBeVisible()

    live.draftChapter(['alpha0 alpha1'])
    await expect(draft.getByText('alpha0 alpha1', { exact: true })).toBeVisible()
    live.draftChapter(live.chapterText)
    await expect(draft.getByText('beta259')).toBeVisible()
    await expect(draft.getByRole('heading', { name: 'First light' })).toBeVisible()
    // Unfinished text offers no actions and is not announced piece by piece.
    await expect(draft.locator('button, summary, [aria-live], [role="status"]')).toHaveCount(0)
    expect(await draft.evaluate(node => Boolean(node.closest('[aria-live], [role="status"], [role="log"]')))).toBe(false)

    // Read on, then let the chapter be saved: the same line stays where it is.
    const line = page.locator('#page-chronicle').getByText('beta259')
    await scroller.evaluate(node => { node.scrollTop = 260 })
    const before = await line.boundingBox()
    live.draftEra('gamma0 gamma1')
    await expect(page.locator('#chapter-1')).toBeVisible()
    await expect(draft.getByText('gamma0 gamma1')).toBeAttached()
    expect((await line.boundingBox()).y).toBeCloseTo(before.y, 0)
    expect(await scroller.evaluate(node => node.scrollTop)).toBe(260)

    live.finish()
    await expect(page.locator('#current-era')).toContainText(live.eraText)
    await expect(draft).toHaveCount(0)
    await expect(page.locator('#chapter-1')).toContainText(live.chapterText[1])
    expect((await line.boundingBox()).y).toBeCloseTo(before.y, 0)
    expect(await scroller.evaluate(node => node.scrollTop)).toBe(260)
    expect(backend.getChronicleRequests()).toHaveLength(1)

    // Nothing is being written any more, so nothing is read.
    const reads = live.reads
    await page.waitForTimeout(1500)
    expect(live.reads).toBe(reads)
  } finally {
    await app.close()
    await backend.stop()
    await fs.rm(userDataDir, { recursive: true, force: true })
  }
})

test('unfinished text disappears after a failure and saved chapters remain', async () => {
  const live = writtenStory()
  const backend = createMockChronicleBackend({ liveChronicle: live })
  const backendPort = await backend.start()
  const userDataDir = await fs.mkdtemp(path.join(os.tmpdir(), 'stellaris-companion-e2e-'))
  const app = await launchApp(backendPort, userDataDir)
  try {
    const page = await firstLoadedWindow(app)
    await page.getByRole('button', { name: /Chronicle/i }).click()
    await backend.waitForChronicleRequest(() => true)
    live.draftEra('gamma0 gamma1')
    await expect(page.getByText('gamma0 gamma1')).toBeAttached()

    live.fail()
    await expect(page.getByRole('status').filter({ hasText: 'Automatic updates are paused' })).toBeVisible()
    await expect(page.locator('[data-chronicle-draft]')).toHaveCount(0)
    await expect(page.getByText('gamma0 gamma1')).toHaveCount(0)
    await expect(page.locator('#chapter-1')).toContainText(live.chapterText[1])
  } finally {
    await app.close()
    await backend.stop()
    await fs.rm(userDataDir, { recursive: true, force: true })
  }
})

test('unfinished text is not read while hidden and never follows a campaign switch', async () => {
  const live = writtenStory()
  const empty = live.archive
  const read = live.read
  live.read = saveId => (saveId === 'save-1' ? read() : empty)
  const campaign = { empireName: 'United Nations', lastGameDate: '2205.01.01', snapshotCount: 4, eventCount: 6 }
  const backend = createMockChronicleBackend({
    liveChronicle: live,
    campaigns: [
      { ...campaign, saveId: 'save-1', sessionId: 'session-1', displayLabel: 'First realm', current: true, hasChronicle: false },
      { ...campaign, saveId: 'save-2', sessionId: 'session-2', displayLabel: 'Second realm', current: false, hasChronicle: false },
    ],
  })
  const backendPort = await backend.start()
  const userDataDir = await fs.mkdtemp(path.join(os.tmpdir(), 'stellaris-companion-e2e-'))
  const app = await launchApp(backendPort, userDataDir)
  try {
    const page = await firstLoadedWindow(app)
    await installVisibilityShim(page)
    await page.getByRole('button', { name: /Chronicle/i }).click()
    await backend.waitForChronicleRequest(() => true)
    live.draftChapter(['alpha0 alpha1'])
    const draft = page.locator('[data-chronicle-draft]')
    await expect(draft).toContainText('alpha0 alpha1')

    await setVisibilityState(page, 'hidden')
    await page.waitForTimeout(700)
    const reads = live.reads
    live.draftChapter(['alpha0 alpha1 alpha2'])
    await page.waitForTimeout(1500)
    expect(live.reads).toBe(reads)
    await setVisibilityState(page, 'visible')
    await expect(draft).toContainText('alpha0 alpha1 alpha2')

    const sidebar = await openChapterNavigation(page)
    await sidebar.getByRole('button', { name: 'Choose a campaign' }).click()
    await sidebar.getByRole('option', { name: /Second realm/ }).click()
    await expect(draft).toHaveCount(0)
    live.finish()
    await page.waitForTimeout(1000)
    await expect(page.locator('#chapter-1')).toHaveCount(0)
    await expect(draft).toHaveCount(0)
  } finally {
    await app.close()
    await backend.stop()
    await fs.rm(userDataDir, { recursive: true, force: true })
  }
})

test('a rewritten chapter appears while it is written and the old text returns after a failure', async () => {
  const live = writtenStory()
  live.saveChapter()
  const saved = live.archive
  const other = { ...saved.chapters[0], id: 'second', number: 2, title: 'Second light', start_date: '2203.01.01', end_date: '2205.01.01' }
  const era = { start_date: '2205.01.01', coverage_date: '2206.01.01', narrative: live.eraText, sections: [], events_covered: 1 }
  const archive = { ...saved, chapters: [saved.chapters[0], other], current_era: era }
  const rewriting = text => ({
    ...archive,
    drafts: [{ number: 1, rewrite: true, start_date: '2200.01.01', end_date: '2203.01.01', title: 'New light', epigraph: '', sections: [{ type: 'prose', text, attribution: '' }] }],
  })
  live.archive = archive
  const backend = createMockChronicleBackend({ liveChronicle: live })
  const backendPort = await backend.start()
  const userDataDir = await fs.mkdtemp(path.join(os.tmpdir(), 'stellaris-companion-e2e-'))
  const app = await launchApp(backendPort, userDataDir)
  try {
    const page = await firstLoadedWindow(app)
    await page.getByRole('button', { name: /Chronicle/i }).click()
    await backend.waitForChronicleRequest(() => true)
    const { drafts, ...opened } = archive
    live.release({ body: opened })
    const first = page.locator('#chapter-1')
    const scroller = page.locator('[data-chronicle-scroll]')
    const oldText = first.getByText('beta259')
    const regenerate = async () => {
      await first.getByText('Chapter actions').click()
      await first.getByRole('button', { name: 'Regenerate Chapter' }).click()
      await first.getByRole('button', { name: 'Confirm Regenerate', exact: true }).click()
      await expect(first.getByText('Rewriting history')).toBeVisible()
    }

    await regenerate()
    live.archive = rewriting('delta0 delta1')
    await expect(first.locator('[data-chronicle-draft]')).toBeInViewport()
    await expect(first.getByText('delta0 delta1')).toBeInViewport()
    await expect(oldText).toHaveCount(0)
    await expect(first.locator('button')).toHaveCount(0)
    await expect(page.locator('[data-chronicle-draft]')).toHaveCount(1)
    // The reading position still belongs to this chapter.
    await scroller.evaluate(node => { node.scrollTop += 20 })
    await expect.poll(() => page.evaluate(() => {
      const key = Object.keys(localStorage).find(name => name.startsWith('chronicle-reading:'))
      return key && JSON.parse(localStorage.getItem(key))
    })).toMatchObject({ id: 'first', anchor: 'chapter-1' })
    live.archive = archive
    live.release({ status: 502, body: { detail: { error: 'Provider request failed', code: 'PROVIDER_UNAVAILABLE' } } })
    await expect(oldText).toBeAttached()
    await expect(page.locator('[data-chronicle-draft]')).toHaveCount(0)

    // A reader who has moved on to another chapter is not pulled back.
    await regenerate()
    const reading = page.locator('#current-era')
    await scroller.evaluate(node => { node.scrollTop = node.scrollHeight })
    await expect(first).not.toBeInViewport()
    const before = await reading.boundingBox()
    live.archive = rewriting('delta0 delta1 delta2')
    await expect(first.getByText('delta0 delta1 delta2')).toBeAttached()
    await page.waitForTimeout(300)
    await expect(first).not.toBeInViewport()
    expect(Math.abs((await reading.boundingBox()).y - before.y)).toBeLessThanOrEqual(2)

    live.archive = { ...archive, chronicle_revision: 'saved-2', chapters: [{ ...saved.chapters[0], title: 'New light', narrative: 'delta all', sections: [] }, other] }
    live.release({ body: { chapter: live.archive.chapters[0], stale_chapters: [2], regenerated: true } })
    await expect(first.getByText('delta all')).toBeAttached()
    await expect(page.locator('[data-chronicle-draft]')).toHaveCount(0)
  } finally {
    await app.close()
    await backend.stop()
    await fs.rm(userDataDir, { recursive: true, force: true })
  }
})

test('chronicle auto-refreshes with a visible full refresh after live progress advances', async () => {
  const backend = createMockChronicleBackend()
  const backendPort = await backend.start()
  const userDataDir = await fs.mkdtemp(path.join(os.tmpdir(), 'stellaris-companion-e2e-'))

  const app = await launchApp(backendPort, userDataDir)

  try {
    const page = await firstLoadedWindow(app)
    await installVisibilityShim(page)

    await page.getByRole('button', { name: /Chronicle/i }).click()
    await expect(page.getByText('Old teaser.')).toBeVisible()
    await expect(page.getByText('2 events in this era')).toBeVisible()

    await backend.waitForChronicleRequest((request) => request.chapter_only === false)

    backend.advanceCampaign()

    await expect(page.getByText('Updated after visible refresh.')).toBeVisible()
    await expect(page.getByText('5 events in this era')).toBeVisible()

    await backend.waitForChronicleRequest((_request, requests) => (
      requests.length >= 2 && requests[requests.length - 1].chapter_only === false
    ))

    const chronicleRequests = backend.getChronicleRequests()
    expect(chronicleRequests.length).toBeGreaterThanOrEqual(2)
    expect(chronicleRequests.at(-1).chapter_only).toBe(false)
    expect(chronicleRequests.at(-1).refresh_mode).toBe('passive')
  } finally {
    await app.close()
    await backend.stop()
    await fs.rm(userDataDir, { recursive: true, force: true })
  }
})

test('chronicle waits until the tab is active before spending current-era calls', async () => {
  const backend = createMockChronicleBackend()
  const backendPort = await backend.start()
  const userDataDir = await fs.mkdtemp(path.join(os.tmpdir(), 'stellaris-companion-e2e-'))

  const app = await launchApp(backendPort, userDataDir)

  try {
    const page = await firstLoadedWindow(app)
    await installVisibilityShim(page)

    backend.advanceCampaign()

    await page.waitForTimeout(1200)
    expect(backend.getChronicleRequests()).toHaveLength(0)

    await page.getByRole('button', { name: /Chronicle/i }).click()
    await expect(page.getByText('Updated after visible refresh.')).toBeVisible()
    await expect(page.getByText('5 events in this era')).toBeVisible()

    await backend.waitForChronicleRequest(
      (request) => request.chapter_only === false && request.refresh_mode === 'balanced',
    )
  } finally {
    await app.close()
    await backend.stop()
    await fs.rm(userDataDir, { recursive: true, force: true })
  }
})

test('chronicle defers teaser refresh while hidden and catches up after the window returns', async () => {
  const backend = createMockChronicleBackend()
  const backendPort = await backend.start()
  const userDataDir = await fs.mkdtemp(path.join(os.tmpdir(), 'stellaris-companion-e2e-'))

  const app = await launchApp(backendPort, userDataDir)

  try {
    const page = await firstLoadedWindow(app)
    await installVisibilityShim(page)

    await page.getByRole('button', { name: /Chronicle/i }).click()
    await expect(page.getByText('Old teaser.')).toBeVisible()
    await backend.waitForChronicleRequest((request) => request.chapter_only === false)

    await setVisibilityState(page, 'hidden')
    await expect.poll(async () => page.evaluate(() => document.visibilityState)).toBe('hidden')

    backend.advanceCampaign()

    await backend.waitForChronicleRequest((_request, requests) => (
      requests.length >= 2 && requests[requests.length - 1].chapter_only === true
    ))

    await expect(page.getByText('Old teaser.')).toBeVisible()

    await setVisibilityState(page, 'visible')
    await expect.poll(async () => page.evaluate(() => document.visibilityState)).toBe('visible')

    await expect(page.getByText('Updated after visible refresh.')).toBeVisible()
    await expect(page.getByText('5 events in this era')).toBeVisible()

    await backend.waitForChronicleRequest((_request, requests) => (
      requests.length >= 3 && requests[requests.length - 1].chapter_only === false
    ))

    const chronicleRequests = backend.getChronicleRequests()
    expect(chronicleRequests.length).toBeGreaterThanOrEqual(3)
    const hiddenTeaserRequest = chronicleRequests
      .slice(1, -1)
      .find((request) => request.chapter_only === true)
    expect(hiddenTeaserRequest).toBeDefined()
    expect(chronicleRequests.at(-1).chapter_only).toBe(false)
    expect(hiddenTeaserRequest.refresh_mode).toBe('balanced')
    expect(chronicleRequests.at(-1).refresh_mode).toBe('balanced')
  } finally {
    await app.close()
    await backend.stop()
    await fs.rm(userDataDir, { recursive: true, force: true })
  }
})

test('enhanced mode refreshes current era sooner while Chronicle is open', async () => {
  const backend = createMockChronicleBackend({
    advancedEventsCovered: 3,
    updatedNarrative: 'Enhanced update.',
  })
  const backendPort = await backend.start()
  const userDataDir = await fs.mkdtemp(path.join(os.tmpdir(), 'stellaris-companion-e2e-'))

  const app = await launchApp(backendPort, userDataDir)

  try {
    const page = await firstLoadedWindow(app)
    await installVisibilityShim(page)

    await page.getByRole('button', { name: /Config/i }).click()
    const enhancedToggle = page.getByRole('button', { name: /Set refresh mode to Sooner/i })
    await expect(enhancedToggle).toHaveAttribute('aria-pressed', 'false')
    await enhancedToggle.click()
    await expect(enhancedToggle).toHaveAttribute('aria-pressed', 'true')

    await page.getByRole('button', { name: /Chronicle/i }).click()
    await expect(page.getByText('Old teaser.')).toBeVisible()
    await expect(page.getByText('2 events in this era')).toBeVisible()

    await backend.waitForChronicleRequest(
      (request) => request.chapter_only === false && request.refresh_mode === 'enhanced',
    )

    backend.advanceCampaign()

    await expect(page.getByText('Enhanced update.')).toBeVisible()
    await expect(page.getByText('3 events in this era')).toBeVisible()

    await backend.waitForChronicleRequest((_request, requests) => (
      requests.length >= 2
        && requests[requests.length - 1].chapter_only === false
        && requests[requests.length - 1].refresh_mode === 'enhanced'
    ))

    const chronicleRequests = backend.getChronicleRequests()
    expect(chronicleRequests.length).toBeGreaterThanOrEqual(2)
    expect(chronicleRequests.at(-1).refresh_mode).toBe('enhanced')
  } finally {
    await app.close()
    await backend.stop()
    await fs.rm(userDataDir, { recursive: true, force: true })
  }
})

test.describe('current era waiting for its next passive rewrite', () => {
  const WAIT_MS = 10 * 60 * 1000
  let backend
  let userDataDir
  let app
  let page

  const eraRequests = () => backend.getChronicleRequests().filter(request => !request.chapter_only)
  const modes = () => eraRequests().map(request => request.refresh_mode)
  const chronicleTab = () => page.locator('button[aria-controls="page-chronicle"]')

  test.beforeEach(async () => {
    backend = createMockChronicleBackend({
      campaigns: [
        { saveId: 'save-1', empireName: 'United Nations of Earth', current: true, hasChronicle: true, snapshotCount: 3 },
        { saveId: 'save-2', empireName: 'Tzynn Empire', hasChronicle: true, snapshotCount: 3, narrative: 'Another empire.' },
      ],
    })
    const backendPort = await backend.start()
    userDataDir = await fs.mkdtemp(path.join(os.tmpdir(), 'stellaris-companion-e2e-'))
    app = await launchApp(backendPort, userDataDir)
    page = await firstLoadedWindow(app)
    await installVisibilityShim(page)
    await page.clock.install()
  })

  test.afterEach(async () => {
    await app.close()
    await backend.stop()
    await fs.rm(userDataDir, { recursive: true, force: true })
  })

  async function openReader() {
    await chronicleTab().click()
    await expect(page.getByText('Old teaser.')).toBeVisible()
    await expect.poll(modes).toEqual(['balanced'])
  }

  // Leaves the new save's events waiting, and returns the modes requested since then.
  async function holdEra() {
    await openReader()
    backend.setEraWait(WAIT_MS)
    backend.advanceCampaign()
    await expect.poll(modes).toContain('passive')
    // One save can announce itself more than once; let those requests finish.
    await page.clock.fastForward(5_000)
    await page.waitForTimeout(1_000)
    await expect(page.getByText('Old teaser.')).toBeVisible()
    expect(modes().filter(mode => mode === 'balanced')).toHaveLength(1)
    backend.setEraWait(0)
    const seen = eraRequests().length
    return () => modes().slice(seen)
  }

  async function skipTime(ms) {
    await page.clock.fastForward(ms)
    await page.waitForTimeout(500)
  }

  async function chooseCampaign(name) {
    const sidebar = await openChapterNavigation(page)
    await sidebar.getByRole('button', { name: 'Choose a campaign' }).click()
    await sidebar.getByRole('option', { name }).click()
  }

  test('catches up exactly once after the wait without another save', async () => {
    const requested = await holdEra()
    await skipTime(WAIT_MS - 60_000)
    expect(requested()).toEqual([])

    await page.clock.fastForward(60_000)
    await expect(page.getByText('Updated after visible refresh.')).toBeVisible()
    await skipTime(WAIT_MS * 2)
    expect(requested()).toEqual(['passive'])
  })

  test('refreshes in full when the player returns to the tab, but not while away', async () => {
    const requested = await holdEra()
    await page.getByRole('button', { name: /Config/i }).click()
    await skipTime(WAIT_MS * 2)
    expect(requested()).toEqual([])

    await chronicleTab().click()
    await expect(page.getByText('Updated after visible refresh.')).toBeVisible()
    expect(requested()[0]).toBe('balanced')
  })

  test('refreshes in full when the window returns, but not while hidden', async () => {
    const requested = await holdEra()
    await setVisibilityState(page, 'hidden')
    await skipTime(WAIT_MS * 2)
    expect(requested()).toEqual([])

    await setVisibilityState(page, 'visible')
    await expect(page.getByText('Updated after visible refresh.')).toBeVisible()
    expect(requested()[0]).toBe('balanced')
  })

  test('drops the catch-up when another campaign is selected', async () => {
    const requested = await holdEra()
    await chooseCampaign(/Tzynn Empire/)
    await expect(page.getByText('Another empire.')).toBeVisible()
    await skipTime(WAIT_MS * 2)
    expect(requested()).toEqual([])

    await chooseCampaign(/United Nations of Earth/)
    await expect(page.getByText('Updated after visible refresh.')).toBeVisible()
    expect(requested()[0]).toBe('balanced')
  })

  test('waits for the connection before catching up', async () => {
    const requested = await holdEra()
    await page.context().setOffline(true)
    expect(await page.evaluate(() => navigator.onLine)).toBe(false)
    await skipTime(WAIT_MS)
    expect(requested()).toEqual([])

    await page.context().setOffline(false)
    await page.clock.fastForward(60_000)
    await expect(page.getByText('Updated after visible refresh.')).toBeVisible()
    expect(requested()).toEqual(['passive'])
  })

  test('a busy backend does not turn an opening refresh into a passive one', async () => {
    backend.setChronicleError({ status: 409, code: 'CHRONICLE_IN_PROGRESS', retryAfterMs: 60_000 })
    await chronicleTab().click()
    await expect.poll(modes).toEqual(['balanced'])
    // A save arrives during the retry delay and replaces the pending retry.
    backend.setEraWait(WAIT_MS)
    backend.advanceCampaign()
    await expect.poll(modes).toEqual(['balanced', 'balanced'])

    backend.setChronicleError(null)
    await page.clock.fastForward(60_000)
    await expect(page.getByText('Updated after visible refresh.')).toBeVisible()
    expect(modes()).toEqual(['balanced', 'balanced', 'balanced'])
  })

  test('a busy backend keeps a passive refresh passive on retry', async () => {
    await openReader()
    backend.setChronicleError({ status: 409, code: 'CHRONICLE_IN_PROGRESS', retryAfterMs: 60_000 })
    backend.advanceCampaign()
    await expect.poll(modes).toEqual(['balanced', 'passive'])
    backend.setChronicleError(null)
    await page.clock.fastForward(60_000)
    await expect(page.getByText('Updated after visible refresh.')).toBeVisible()
    expect(modes()).toEqual(['balanced', 'passive', 'passive'])
  })
})
