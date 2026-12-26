const { test, expect } = require('@playwright/test')
const { withAdvisor } = require('./helpers/withAdvisor')
const fs = require('node:fs/promises')
const path = require('node:path')

test.skip(process.env.E2E_SHOW_WINDOWS !== '1', 'Requires a visible native window on the test display')

async function capture(app, page, name) {
  if (!process.env.COMPACT_PROOF) return
  await page.evaluate(async () => {
    await document.fonts.ready
    // The chat and settings tabs briefly overlap during their crossfade.
    const transitions = document.getAnimations().filter(animation => {
      const timing = animation.effect?.getComputedTiming()
      return timing && timing.endTime < 1500 && animation.playState === 'running'
    })
    await Promise.allSettled(transitions.map(animation => animation.finished))
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))
  })
  const win = await app.browserWindow(page)
  const png = await win.evaluate(async w => (await w.webContents.capturePage()).toPNG().toString('base64'))
  await fs.mkdir(process.env.COMPACT_PROOF, { recursive: true })
  await fs.writeFile(path.join(process.env.COMPACT_PROOF, name + '.png'), Buffer.from(png, 'base64'))
}

async function openPanel({ app, page, ask }, { hideMain = false } = {}) {
  // Configure the preference while the renderer is visible. Once in the
  // tray, the shortcut runs entirely in the main process.
  await page.evaluate(() => window.electronAPI.compact.preference(true))
  if (hideMain) await (await app.browserWindow(page)).evaluate(w => w.hide())
  const [panel] = await Promise.all([app.waitForEvent('window', { timeout: 7000 }), ask()])
  await expect(panel.locator('main')).toBeVisible()
  return panel
}

test('compact Ask and full chat share a draft and one hidden stream through Stop and Retry', async () => {
  await withAdvisor(async context => {
    const { app, page, input, backend, tab, ask } = context
    await input.fill('What should I change before expanding my fleet?')
    const main = await app.browserWindow(page)
    const original = await main.evaluate(w => w.getBounds())
    await tab('settings')
    await page.locator('.settings-sections select').selectOption('window-controls')
    await expect(page.getByRole('button', { name: 'Try compact window' })).toBeVisible()
    await capture(app, page, 'shortcuts')
    const panel = await openPanel(context, { hideMain: true })
    const compact = panel.locator('textarea')
    const win = await app.browserWindow(panel)
    await expect.poll(() => win.evaluate(w => w.isVisible())).toBe(true)
    expect(await main.evaluate(w => w.webContents.backgroundThrottling)).toBe(false)
    expect(await page.evaluate(() => window.electronAPI.isWindowHidden())).toBe(true)
    await expect(compact).toBeFocused()
    await expect(compact).toHaveValue('What should I change before expanding my fleet?')
    await capture(app, panel, 'draft')
    expect(await panel.evaluate(() => [typeof window.electronAPI, typeof window.require])).toEqual(['undefined', 'undefined'])
    expect(backend.getChatRequests()).toHaveLength(0)
    await compact.fill('Why am I losing energy?')
    await compact.press('Shift+Enter')
    await compact.pressSequentially('Check upkeep.')
    await compact.press('Enter')
    await expect(panel.locator('article')).toContainText('Checking monthly income.')
    await expect.poll(() => backend.getChatRequests().length).toBe(1)
    await capture(app, panel, 'streaming')
    const first = backend.getChatRequests()[0]
    expect(first.message).toBe('Why am I losing energy?\nCheck upkeep.')
    await compact.fill('Keep this follow-up')
    await compact.press('Escape')
    await expect.poll(() => win.evaluate(w => w.isVisible())).toBe(false)
    expect(await main.evaluate(w => w.isVisible())).toBe(false)
    expect(await main.evaluate(w => w.webContents.backgroundThrottling)).toBe(true)
    await ask()
    await expect(compact).toBeFocused()
    await expect(compact).toHaveValue('Keep this follow-up')
    await panel.getByRole('button', { name: 'Stop' }).click()
    await expect(panel.getByRole('button', { name: 'Retry' })).toBeVisible()
    await expect(panel.locator('article')).toContainText('Checking monthly income.')
    await capture(app, panel, 'stopped')
    await panel.getByRole('button', { name: 'Retry' }).click()
    await expect.poll(() => backend.getChatRequests().length).toBe(2)
    expect(backend.getChatRequests()[1].request_id).toBe(first.request_id)
    await panel.getByRole('button', { name: 'Open full chat' }).click()
    await expect(input).toBeFocused()
    expect(await page.evaluate(() => window.electronAPI.isWindowHidden())).toBe(false)
    await expect(input).toHaveValue('Keep this follow-up')
    await expect(page.locator('.composer-stop')).toBeVisible()
    await capture(app, page, 'return')
    await page.locator('.composer-stop').click()
    expect(await main.evaluate(w => w.getBounds())).toEqual(original)
    expect(backend.getChatRequests()).toHaveLength(2)
  })
})

test('preview is temporary, pin survives blur, and campaign changes invalidate old drafts', async () => {
  await withAdvisor(async ({ page, app, input, tab, backend, ask }) => {
    await input.fill('First empire')
    await tab('settings')
    await page.locator('.settings-sections select').selectOption('window-controls')
    const destination = page.getByRole('combobox', { name: 'Ask Advisor opens' })
    await expect(destination).toHaveValue('full')
    const pending = app.waitForEvent('window')
    await page.getByRole('button', { name: 'Try compact window' }).click()
    const panel = await pending
    const win = await app.browserWindow(panel)
    const field = panel.locator('textarea')
    await expect(field).toHaveValue('First empire')
    await win.evaluate(w => w.emit('blur'))
    await expect.poll(() => win.evaluate(w => w.isVisible())).toBe(false)
    await expect(destination).toHaveValue('full')
    await destination.selectOption('compact')
    await expect(destination).toHaveValue('compact')
    await ask()
    const pin = panel.locator('[aria-pressed]')
    await pin.click()
    await expect(pin).toHaveAttribute('aria-pressed', 'true')
    await win.evaluate(w => w.emit('blur'))
    expect(await win.evaluate(w => w.isVisible())).toBe(true)
    backend.setHealth({ save_id: 'another-campaign', empire_name: 'Second empire' })
    await expect(field).toHaveValue('')
    await field.fill('Second draft')
    await field.press('Escape')
    await expect.poll(() => win.evaluate(w => w.isVisible())).toBe(false)
    await ask()
    await expect(pin).toHaveAttribute('aria-pressed', 'false')
    await expect(field).toHaveValue('Second draft')
    backend.setHealth({})
    await expect(field).toHaveValue('First empire')
    backend.setHealth({ advisor_configured: false })
    await expect(panel.locator('.blocked')).toBeVisible()
    await expect(field).toHaveCount(0)
    await capture(app, panel, 'setup')
    expect(backend.getChatRequests()).toHaveLength(0)
  })
})

test('one completed turn survives dismissal, with a localized, scaled panel', async () => {
  let finish
  const result = new Promise(resolve => { finish = resolve })
  const answer = 'Prüfe zuerst den Unterhalt deiner Flotte. Warte mit dem Ausbau, bis deine monatliche Energiebilanz wieder positiv ist.'
  await withAdvisor(async context => {
    const { app, page, backend, ask } = context
    const panel = await openPanel(context)
    const win = await app.browserWindow(panel)
    const field = panel.locator('textarea')
    await expect(panel.locator('html')).toHaveAttribute('lang', 'de')
    await field.fill('Warum verliere ich Energie?')
    await field.press('Enter')
    await expect.poll(() => backend.getChatRequests().length).toBe(1)
    await field.press('Escape')
    await expect.poll(() => win.evaluate(w => w.isVisible())).toBe(false)
    finish(answer)
    await expect(page.locator('.markdown-content')).toContainText(answer)
    expect(await win.evaluate(w => w.isVisible())).toBe(false)
    await ask()
    await expect(panel.locator('article')).toContainText(answer)
    await expect.poll(() => panel.evaluate(() => document.querySelector('main').scrollWidth <= innerWidth)).toBe(true)
    await capture(app, panel, 'answer-de')
    expect(backend.getChatRequests()).toHaveLength(1)
  }, { onChatStream: null, onChat: () => result }, { language: 'de', uiScale: 1.4 })
})

test('compact formats replies and shows only the current turn’s localized reserves', async () => {
  const estimate = { resource: 'energy', stockpile: 1500, net_monthly: -150, months_at_current_rate: 10 }
  let finish
  await withAdvisor(async context => {
    const { page, backend } = context
    const panel = await openPanel(context)
    const reserves = panel.getByTestId('resource-estimate')
    await expect(panel.locator('article strong')).toHaveText('Flotte')
    await expect(reserves).toHaveText('Energie bei gleichem Verbrauch · 1.500 ÷ 150/Monat ≈ 10 Monate')
    expect(backend.getChatRequests()).toHaveLength(0)

    const field = panel.locator('textarea')
    await field.fill('Und jetzt?')
    await field.press('Enter')
    await expect(panel.locator('article strong')).toHaveText('Unterhalt')
    await expect(reserves).toHaveCount(0)
    finish()
    await expect(panel.locator('article li strong')).toHaveText('Schiffe')
    await expect(panel.locator('article')).toContainText('Details')
    await expect(panel.locator('article a, article img, article iframe')).toHaveCount(0)
    await expect(panel.locator('article')).not.toContainText('**')
    await expect(reserves).toHaveCount(2)
    const fullReserves = page.locator('.resource-estimates').last().getByTestId('resource-estimate')
    await expect(fullReserves).toHaveCount(2)
    await expect(reserves).toHaveText(await fullReserves.allTextContents())
    await expect(reserves.last()).toBeInViewport()
    await expect(field).toBeFocused()
  }, {
    conversations: [{
      id: 'budget', save_id: 'save-1', title: 'Budget', created_at: 1, updated_at: 2, turn_count: 1,
      turns: [{ id: 't1', request_id: 't1', game_date: '2205.01.01', created_at: 1, language: 'de',
        question: 'Energie?', answer: 'Prüfe die **Flotte**.', resource_estimates: [estimate] }],
    }],
    onChatStream(res) {
      res.writeHead(200, { 'Content-Type': 'text/event-stream' })
      res.write('event: delta\ndata: {"delta":"**Unterhalt**"}\n\n')
      const result = {
        text: '- **Schiffe** [Details](https://example.invalid) ![Bild](data:image/png;base64,AA==) <iframe></iframe>',
        resource_estimates: [{ ...estimate, stockpile: 750, months_at_current_rate: 5 }, { ...estimate, resource: 'food' }],
      }
      finish = () => res.end('event: done\ndata: ' + JSON.stringify(result) + '\n\n')
      return true
    },
  }, { language: 'de' })
})

test('tables in a reply are shown as tables in the full chat and in Compact', async () => {
  const answer = [
    'Expect ~5 fleets and ~10 planets.',
    '',
    '| Planet | Job | Alloys per month | Energy per month | Recommendation |',
    '| --- | --- | ---: | ---: | --- |',
    '| Earth | Metallurgist | 42 | -18 | Add another forge district here |',
    '| Mars | Technician | 0 | 31 | Keep |',
  ].join('\n')
  await withAdvisor(async context => {
    const { app, page } = context
    const panel = await openPanel(context)
    for (const [view, name] of [[page, 'chat'], [panel, 'compact']]) {
      const table = view.locator('.markdown-table')
      await expect(table.getByRole('columnheader')).toHaveCount(5)
      await expect(table.getByRole('cell', { name: 'Metallurgist', exact: true })).toBeVisible()
      await expect(view.locator('.markdown-content, .answer').first()).not.toContainText('| ---')
      await expect(view.locator('del')).toHaveCount(0)
      await expect(table.getByRole('columnheader').first()).toHaveCSS('border-top-width', '1px')
      // A wide table scrolls by itself instead of widening the page.
      expect(await view.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
      await capture(app, view, 'table-' + name)
    }
  }, {
    conversations: [{
      id: 'table', save_id: 'save-1', title: 'Table', created_at: 1, updated_at: 2, turn_count: 1,
      turns: [{ id: 't1', request_id: 't1', game_date: '2205.01.01', created_at: 1, language: 'en', question: 'Compare?', answer }],
    }],
  })
})

test('a new panel opens on the latest answer and cannot send stale actions', async () => {
  await withAdvisor(async context => {
    const { app, input, page, backend } = context
    await input.fill('Can I afford more ships?')
    await input.press('Enter')
    await expect(page.locator('.markdown-content')).toContainText('Ship upkeep')
    const panel = await openPanel(context)
    await expect(panel.locator('article')).toContainText('Ship upkeep')
    await panel.evaluate(() => window.compactAdvisor.action({ type: 'send', text: 'invalid', revision: 'expired', seq: 1 }))
    await panel.locator('[aria-pressed]').click()
    await expect(panel.locator('[aria-pressed]')).toHaveAttribute('aria-pressed', 'true')
    await capture(app, panel, 'answer')
    expect(backend.getChatRequests()).toHaveLength(1)
  }, { onChatStream: null, chatResponse: 'Wait until your energy income recovers. Ship upkeep is your biggest expense. Check your starbases for unused modules before expanding the fleet.' })
})

for (const display of [1, 1.25, 1.5, 2]) for (const uiScale of [1, 1.4]) {
  test('reopening preserves pixels and accessible controls at display ' + display + ' and app scale ' + uiScale, async () => {
    await withAdvisor(async context => {
      const { app, ask, input } = context
      await input.fill('Review the next colony')
      const panel = await openPanel(context)
      const win = await app.browserWindow(panel)
      await panel.addStyleTag({ content: 'textarea { caret-color: transparent !important }' })
      const shot = async () => {
        await expect(panel.locator('textarea')).toBeFocused()
        await panel.evaluate(async () => {
          await document.fonts.ready
          await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))
        })
        const geometry = await panel.evaluate(() => ({
          width: innerWidth, height: innerHeight,
          clipped: [...document.querySelectorAll('main,header,button,textarea')].filter(el => {
            const r = el.getBoundingClientRect()
            return r.right > innerWidth + 1 || r.bottom > innerHeight + 1 || r.left < 0 ||
              el.scrollWidth > el.clientWidth + 1 || el.scrollHeight > el.clientHeight + 1
          }).map(el => el.tagName),
        }))
        expect(geometry.clipped).toEqual([])
        await expect(panel.getByRole('button', { name: 'Pin window on top' })).toBeVisible()
        await expect(panel.getByRole('button', { name: 'Open full chat' })).toBeVisible()
        return win.evaluate(async w => (await w.webContents.capturePage()).toPNG().toString('base64'))
      }
      await expect.poll(() => panel.evaluate(() => devicePixelRatio)).toBeCloseTo(uiScale * display, 2)
      const before = await shot()
      await capture(app, panel, 'scale-' + display + '-' + uiScale)
      await panel.keyboard.press('Escape')
      await expect.poll(() => win.evaluate(w => w.isVisible())).toBe(false)
      await ask()
      await expect.poll(() => win.evaluate(w => w.isVisible())).toBe(true)
      const after = await shot()
      const change = await app.evaluate(({ nativeImage }, images) => {
        const [a, b] = images.map(data => nativeImage.createFromBuffer(Buffer.from(data, 'base64')))
        if (a.getSize().width !== b.getSize().width || a.getSize().height !== b.getSize().height) return 1
        const left = a.toBitmap(), right = b.toBitmap()
        let count = 0
        for (let i = 0; i < left.length; i++) if (Math.abs(left[i] - right[i]) > 12) count++
        return count / left.length
      }, [before, after])
      expect(change).toBeLessThan(0.001)
    }, {}, { uiScale }, { display })
  })
}

test('compact keeps a dated event separate from the ordinary draft and sends its source once', async () => {
  const event = { id: 12, game_date: '2200.03.20', summary: 'Recorded first contact.' }
  await withAdvisor(async context => {
    const { page, input, tab, backend, app } = context
    await input.fill('Ordinary question')
    await tab('chronicle')
    const chapter = page.locator('#chapter-1')
    await chapter.locator('button[aria-expanded]').last().click()
    await chapter.locator('[data-ask-event]').click()
    await expect(input).toHaveValue(/Recorded first contact/)
    const panel = await openPanel(context)
    await expect(panel.locator('.event')).toContainText('2200.03.20')
    await expect(panel.locator('textarea')).toHaveValue(/Recorded first contact/)
    await panel.locator('textarea').fill('What did we know?')
    await capture(app, panel, 'event')
    await panel.locator('textarea').press('Enter')
    await expect(panel.locator('article')).toContainText('Using only this event')
    await expect(panel.locator('textarea')).toHaveValue('Ordinary question')
    const requests = backend.getChatRequests()
    expect(requests).toHaveLength(1)
    expect(requests[0].chronicle_event).toMatchObject({ game_date: event.game_date, summary: event.summary })
  }, {
    chapters: [{ id: 'chapter-1', number: 1, title: 'First contact', narrative: 'The crew returned to Sol.',
      start_date: '2200.01.01', end_date: '2201.01.01', summary: '', is_finalized: true }],
    chapterEvents: [event], onChatStream: null,
  })
})

test('campaign switch during a stream preserves the pending question with its original empire', async () => {
  await withAdvisor(async ({ input, page, backend }) => {
    const question = 'Where did my minerals go?'
    await input.fill(question)
    await input.press('Enter')
    await expect(page.getByText('Checking monthly income.', { exact: true })).toBeVisible()
    backend.setHealth({ save_id: 'save-2', empire_name: 'Second nation' })
    await expect(page.locator('.composer-stop')).toHaveCount(0)
    await expect(input).toBeEnabled()
    await input.fill('Other campaign')
    backend.setHealth({})
    await expect(input).not.toHaveValue('Other campaign')
    await expect(input).toBeEnabled()
    await expect.poll(async () => (await input.inputValue()) === question ||
      (await page.locator('#page-chat').innerText()).includes(question), {
      message: 'Return to the first campaign should recover the cancelled question', timeout: 2000,
    }).toBe(true)
    expect(backend.getChatRequests()).toHaveLength(1)
  })
})

test('delayed final response snapshot preserves typing in the compact composer', async () => {
  let finish
  await withAdvisor(async context => {
    const { app, page, input, backend } = context
    const panel = await openPanel(context)
    const field = panel.locator('textarea')
    await field.fill('First question')
    await expect(input).toHaveValue('First question')
    await field.press('Enter')
    await expect(panel.locator('article')).toContainText('Working...')
    const win = await app.browserWindow(panel)
    await win.evaluate(w => {
      const send = w.webContents.send.bind(w.webContents)
      const held = []
      w.webContents.send = (topic, ...args) => {
        if (topic === 'compact:view' && !args[0].loading) held.push([topic, ...args])
        else send(topic, ...args)
      }
      w.releaseViews = () => {
        w.webContents.send = send
        for (const args of held) send(...args)
      }
    })
    finish()
    await expect(page.locator('#page-chat .markdown-content')).toContainText('Complete')
    await field.fill('Next question')
    await expect(field).toHaveValue('Next question')
    await win.evaluate(w => w.releaseViews())
    await expect(panel.locator('article')).toContainText('Complete')
    await expect(input).toHaveValue('Next question', { timeout: 2000 })
    await expect(field).toHaveValue('Next question')
    expect(backend.getChatRequests()).toHaveLength(1)
  }, { onChatStream(res) {
    res.writeHead(200, { 'Content-Type': 'text/event-stream' })
    res.write('event: delta\ndata: {"delta":"Working..."}\n\n')
    finish = () => res.end('event: done\ndata: {"text":"Complete","history_saved":false}\n\n')
    return true
  } })
})

test('re-summoning a pinned panel preserves edits and blocks unintended reload or quit shortcuts', async () => {
  await withAdvisor(async context => {
    const { app, page, input, ask, backend } = context
    const main = await app.browserWindow(page)
    const panel = await openPanel(context, { hideMain: true })
    const win = await app.browserWindow(panel)
    const field = panel.locator('textarea')
    const pin = panel.locator('[aria-pressed]')
    await pin.click()
    await expect(pin).toHaveAttribute('aria-pressed', 'true')
    await win.evaluate(w => w.emit('blur'))
    expect(await win.evaluate(w => w.isVisible())).toBe(true)

    await ask()
    await expect(field).toBeFocused()
    await field.fill('Keep editing')
    await ask()
    await field.pressSequentially(' safely')
    await expect(pin).toHaveAttribute('aria-pressed', 'true')
    await expect(field).toHaveValue('Keep editing safely')
    await expect(input).toHaveValue('Keep editing safely')

    if (process.platform !== 'darwin') {
      await field.press('Control+r')
      await field.press('Control+q')
      expect(await win.evaluate(w => !w.isDestroyed() && w.isVisible())).toBe(true)
      expect(await main.evaluate(w => w.isVisible())).toBe(false)
      await field.press('Control+a')
      await field.pressSequentially('Replaced')
      await expect(field).toHaveValue('Replaced')
      await expect(input).toHaveValue('Replaced')
    }
    expect(backend.getChatRequests()).toHaveLength(0)
  })
})

test('an event with no earlier draft can be cancelled after changing campaigns', async () => {
  await withAdvisor(async context => {
    const { page, tab, backend } = context
    await tab('chronicle')
    const chapter = page.locator('#chapter-1')
    await chapter.locator('button[aria-expanded]').last().click()
    await chapter.locator('[data-ask-event]').click()
    const panel = await openPanel(context)
    const event = panel.locator('.event')
    await expect(event).toContainText('Using only this event')
    backend.setHealth({ save_id: 'another-campaign', empire_name: 'Second empire' })
    await expect(event).toContainText('Return to this campaign')
    await expect(event).not.toContainText('Using only this event')
    await expect(panel.locator('textarea')).toHaveCount(0)
    await event.getByRole('button', { name: 'Cancel' }).click()
    await expect(panel.locator('textarea')).toHaveValue('')
    expect(backend.getChatRequests()).toHaveLength(0)
  }, {
    chapters: [{ id: 'chapter-1', number: 1, title: 'First contact', narrative: 'First contact.',
      start_date: '2200.01.01', end_date: '2201.01.01', summary: '', is_finalized: true }],
    chapterEvents: [{ id: 12, game_date: '2200.03.20', summary: 'Recorded first contact.' }],
  })
})

test('returning to an already saved reply clears its recovered question without resending', async () => {
  await withAdvisor(async ({ input, page, backend }) => {
    await input.fill('Check this shipment')
    await input.press('Enter')
    await expect(page.getByText('Shipment recorded.', { exact: true })).toBeVisible()
    backend.setHealth({ save_id: 'save-2', empire_name: 'Second nation' })
    await expect(page.locator('.composer-stop')).toHaveCount(0)
    await expect(input).toBeEnabled()
    await input.fill('Second empire draft')
    backend.setHealth({})
    await expect(page.getByText('Shipment recorded.', { exact: true })).toBeVisible()
    await expect(input).toHaveValue('')
    expect(backend.getChatRequests()).toHaveLength(1)
  }, {
    chatResponse: 'Shipment recorded.',
    onChatStream(res) {
      // Persist the turn and deliver its text, but withhold the terminal frame.
      const write = res.write.bind(res)
      res.write = chunk => String(chunk).startsWith('event: done') || write(chunk)
      res.end = () => res
      return false
    },
  })
})

test('a hidden owner streams intermediate text even when its timers are throttled', async () => {
  let delta
  await withAdvisor(async context => {
    const { page } = context
    await page.evaluate(() => {
      Object.defineProperty(document, 'hidden', { configurable: true, value: true })
      const schedule = window.setTimeout
      window.setTimeout = (callback, ms, ...args) => schedule(callback, ms === 32 ? 5000 : ms, ...args)
    })
    const panel = await openPanel(context, { hideMain: true })
    const field = panel.locator('textarea')
    await field.fill('Review energy')
    await field.press('Enter')
    await expect(panel.locator('article')).toContainText('Surveying', { timeout: 2000 })
    delta(' the budget')
    await expect(panel.locator('article')).toContainText('Surveying the budget', { timeout: 2000 })
    await panel.locator('.stop').click()
  }, { onChatStream(res) {
    res.writeHead(200, { 'Content-Type': 'text/event-stream' })
    delta = text => res.write(`event: delta\ndata: ${JSON.stringify({ delta: text })}\n\n`)
    delta('Surveying')
    return true
  } })
})

test('a responsive hidden owner keeps Chronicle in chapter-only mode', async () => {
  await withAdvisor(async context => {
    const { app, page, tab, backend } = context
    await tab('chronicle')
    await backend.waitForChronicleRequest(request => !request.chapter_only)
    await expect(page.locator('#current-era')).toBeVisible()
    const main = await app.browserWindow(page)
    const panel = await openPanel(context, { hideMain: true })
    expect(await main.evaluate(w => w.webContents.backgroundThrottling)).toBe(false)
    const before = backend.getChronicleRequests().length
    backend.advanceCampaign()
    await backend.waitForChronicleRequest((_, requests) => requests.length > before)
    const updates = backend.getChronicleRequests().slice(before)
    expect(updates.every(request => request.chapter_only && !request.force_refresh)).toBe(true)
    const win = await app.browserWindow(panel)
    await panel.keyboard.press('Escape')
    await expect.poll(() => win.evaluate(w => w.isVisible())).toBe(false)
    expect(await main.evaluate(w => w.webContents.backgroundThrottling)).toBe(true)
  }, {}, { chronicleRefreshMode: 'balanced' })
})
