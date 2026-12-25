const fs = require('node:fs/promises')
const os = require('node:os')
const path = require('node:path')
const http = require('node:http')
const { test, expect, _electron: electron } = require('@playwright/test')
const { createMockChronicleBackend } = require('./helpers/mockBackend')
const { firstLoadedWindow, getElectronLaunchArgs } = require('./helpers/electronLaunch')
const zhHans = require('../renderer/i18n/locales/zh-Hans/common.json')
const dir = path.resolve(__dirname, '..')
const artifacts = path.resolve(dir, '..', 'artifacts/onboarding-slim-2026-10-02')
async function fixture(options = {}) {
  const backend = createMockChronicleBackend(options.backend)
  const port = await backend.start()
  const profile = await fs.mkdtemp(path.join(os.tmpdir(), 'stellaris-slim-wizard-'))
  const saves = path.join(profile, 'Stellaris/save games')
  await fs.mkdir(saves, { recursive: true })
  for (let i = 0; i < (options.saves || 0); i++) await fs.writeFile(path.join(saves, `fictional-${i}.sav`), 'UI fixture')
  if (options.settings) await fs.writeFile(path.join(profile, 'settings.json'), JSON.stringify({ hasCompletedOnboarding: false, ...options.settings }))
  let app
  try {
    app = await electron.launch({ args: getElectronLaunchArgs(path.join(dir, 'main.js')), env: {
      ...process.env, NODE_ENV: 'test', E2E: '1', E2E_CHATGPT_MOCK: '1', E2E_USER_DATA_DIR: profile, E2E_SAVE_DIR: saves,
      E2E_ONBOARDING_COMPLETE: '0', E2E_SKIP_BACKEND_AUTOSTART: '1', E2E_BACKEND_CONFIGURED: '1',
      STELLARIS_API_PORT: String(port), STELLARIS_API_TOKEN: 'e2e-token', E2E_HEALTH_CHECK_INTERVAL_MS: '200', ...options.env,
    } })
    const page = await firstLoadedWindow(app)
    await app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows()[0].setContentSize(1000, 700))
    return { app, page, saves, profile, backend, close: async () => { await app.close(); await backend.stop(); await fs.rm(profile, { recursive: true, force: true }) } }
  } catch (error) { await app?.close(); await backend.stop(); await fs.rm(profile, { recursive: true, force: true }); throw error }
}
async function shot(page, name) {
  await fs.mkdir(artifacts, { recursive: true })
  await page.evaluate(() => document.fonts.ready)
  await page.waitForFunction(() => {
    const dialog = document.querySelector('[role="dialog"]')
    if (!dialog) return false
    const m = new DOMMatrixReadOnly(getComputedStyle(dialog).transform)
    return Math.abs(m.m41) < 0.2 && Math.abs(m.m42) < 0.2 && Math.abs(m.m11 - 1) < 0.001
  })
  await page.screenshot({ path: path.join(artifacts, name), animations: 'disabled' })
}
async function start(page) { await expect(page.getByRole('heading', { name: 'Connect your advisor' })).toBeVisible() }
async function modelServer(models) {
  const requests = []
  const server = http.createServer(async (req, res) => {
    let body = ''; for await (const chunk of req) body += chunk
    requests.push({ url: req.url, authorization: req.headers.authorization, body: body && JSON.parse(body) })
    res.setHeader('content-type', 'application/json')
    res.end(JSON.stringify(req.url === '/v1/models' ? { data: models.map(id => ({ id })) } : { model: JSON.parse(body).model, choices: [{ message: { content: '{"status":"ok"}' } }] }))
  })
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve))
  return { baseUrl: `http://127.0.0.1:${server.address().port}/v1`, requests, close: () => new Promise(resolve => server.close(resolve)) }
}

test('ChatGPT leads, completes automatically, saves the folder, and shows one brief first-use notice', async () => {
  const f = await fixture({ saves: 3, backend: { advisorProvider: 'chatgpt' } })
  try {
    const { page } = f
    await start(page)
    for (const name of [/Continue with ChatGPT/, /Gemini API key/, /DeepSeek API key/, /OpenRouter Browser sign-in/]) {
      const button = page.getByRole('button', { name })
      await expect(button).toBeInViewport()
      const logo = button.locator('img:visible')
      await expect(logo).toHaveAttribute('alt', '')
      await expect.poll(() => logo.evaluate(img => img.naturalWidth)).toBeGreaterThan(0)
    }
    await expect(page.getByRole('button', { name: /Local models Ollama/ })).toBeVisible()
    await expect(page.getByRole('button', { name: /Connect your AI app/ })).toBeVisible()
    await expect(page.getByRole('button', { name: 'Continue with ChatGPT', exact: true })).toBeFocused()
    await expect(page.getByText('STEP 1 / 2', { exact: true })).toBeVisible()
    await shot(page, '02-choose-advisor.png')
    const language = page.getByTestId('onboarding-language')
    await language.focus(); await page.keyboard.press('Shift+Tab')
    await expect(page.getByRole('button', { name: 'Set up later' })).toBeFocused()
    await page.getByRole('button', { name: 'Continue with ChatGPT', exact: true }).click()
    await expect(page.getByRole('heading', { name: '3 saves found' })).toBeVisible()
    await expect(page.getByRole('button', { name: 'Open Companion' })).toBeFocused()
    await expect(page.getByText('Stellaris / save games')).toBeVisible()
    await expect(page.getByText(f.saves)).toHaveCount(0)
    await expect(page.getByText('ChatGPT connected', { exact: true })).toBeVisible()
    await shot(page, '13-saves-found.png')
    await page.getByRole('button', { name: 'Show full location' }).click()
    await expect(page.locator('[data-onboarding-content] p.break-all')).toHaveText(f.saves)
    await page.getByRole('button', { name: 'Hide full location' }).click()
    await page.getByRole('button', { name: 'Open Companion' }).click()
    const notice = page.getByRole('dialog', { name: 'Using your ChatGPT plan' })
    await expect(notice).toBeVisible()
    await shot(page, '15-chatgpt-first-use.png')
    await notice.getByRole('button', { name: 'Got it' }).click()
    await expect(page.getByRole('dialog')).toHaveCount(0)
    const settings = await page.evaluate(() => window.electronAPI.getSettings())
    expect(settings.advisorProvider).toBe('chatgpt'); expect(settings.saveDir).toBe(f.saves)
    expect((await page.evaluate(() => window.electronAPI.chatgpt.status())).status.welcomePending).toBe(false)
    expect(f.backend.getChatRequests()).toHaveLength(0)
    f.backend.setHealth({ live_situation: { at_war: true } })
    const welcome = page.locator('.chat-welcome')
    const briefing = welcome.getByRole('button', { name: 'Get my first briefing' })
    await expect(briefing).toContainText('United Nations of Earth')
    await expect(welcome.getByRole('button')).toHaveCount(5)
    await expect(page.getByRole('button', { name: 'New Chat', exact: true })).toHaveCount(0)
    await expect(briefing).toHaveAttribute('title', /active wars/)
    await expect(briefing).toBeInViewport()
    await briefing.click()
    await expect(page.getByText('Mock strategic response.', { exact: true })).toBeVisible()
    expect(f.backend.getChatRequests()).toHaveLength(1)
    expect(f.backend.getChatRequests()[0]).toMatchObject({ save_id: 'save-1', message: expect.stringContaining('Rank three priorities') })
    await expect(briefing).toHaveCount(0)
    await expect(page.getByRole('button', { name: 'New Chat', exact: true })).toBeVisible()
  } finally { await f.close() }
})

for (const [language, label, priorities] of [
  ['es', 'Pedir mi primer informe', 'tres prioridades'],
  ['fr', 'Demander mon premier bilan', 'trois priorités'],
]) {
  test(`first briefing button and submitted question stay in ${language}`, async () => {
    const copy = require(`../renderer/i18n/locales/${language}/common.json`)
    const f = await fixture({ saves: 1, settings: { language }, backend: { advisorProvider: 'chatgpt' } })
    try {
      const { page, backend } = f
      await page.getByRole('button', { name: /ChatGPT/ }).click()
      await page.getByRole('button', { name: copy.onboarding.slim.openCompanion }).click()
      await page.getByRole('button', { name: copy.chatgpt.gotIt }).click()
      await page.getByRole('button', { name: label }).click()
      await expect.poll(() => backend.getChatRequests()).toHaveLength(1)
      expect(backend.getChatRequests()[0]).toMatchObject({ language, message: expect.stringContaining(priorities) })
    } finally { await f.close() }
  })
}

test('browser sign-in can reopen, cancellation ignores late work, and skipping keeps prior settings', async () => {
  const f = await fixture({ env: { E2E_CHATGPT_HOLD_SIGNIN: '1', E2E_CHATGPT_HOLD_CHECK: '1' }, settings: { saveDir: '/previous/save games' } })
  try {
    const { page, app } = f
    await page.evaluate(() => window.electronAPI.saveSettings({ googleApiKey: 'fictional-preserved' }))
    await start(page)
    await page.getByRole('button', { name: 'Continue with ChatGPT', exact: true }).click()
    await expect(page.getByText('Finish signing in in your browser', { exact: true })).toBeVisible()
    await shot(page, '03-chatgpt-browser.png')
    await page.getByRole('button', { name: 'Reopen sign-in' }).click()
    expect(await app.evaluate(() => globalThis.__chatgptSignInOpens)).toBe(2)
    await app.evaluate(() => globalThis.__chatgptContinue().then(() => null))
    await expect(page.getByText('Checking your connection…', { exact: true })).toBeVisible()
    await expect.poll(() => app.evaluate(() => typeof globalThis.__chatgptFinishCheck)).toBe('function')
    await shot(page, '04-chatgpt-checking.png')
    await page.getByRole('button', { name: 'Set up later' }).click()
    await app.evaluate(() => globalThis.__chatgptFinishCheck())
    await expect(page.getByRole('heading', { name: 'Find your saves' })).toBeVisible()
    await expect(page.getByText('ChatGPT connected', { exact: true })).toHaveCount(0)
    await expect(page.getByText('No saves found', { exact: true })).toBeVisible()
    await shot(page, '14-saves-missing.png')
    await page.getByRole('button', { name: 'Set up later' }).click()
    await expect(page.getByRole('dialog')).toHaveCount(0)
    const settings = await page.evaluate(() => window.electronAPI.getSettings())
    expect(settings.advisorProvider).toBe('gemini'); expect(settings.googleApiKeySet).toBe(true); expect(settings.saveDir).toBe('/previous/save games')
  } finally { await f.close() }
})

test('an ineligible ChatGPT account can review OpenRouter without starting a second sign-in', async () => {
  const f = await fixture()
  try {
    const { page, app } = f
    await start(page)
    await app.evaluate(({ ipcMain }) => {
      ipcMain.removeHandler('chatgpt:connect')
      ipcMain.handle('chatgpt:connect', () => ({ ok: false, code: 'CHATGPT_INELIGIBLE', status: { ready: false } }))
      globalThis.__routerStarts = 0
      ipcMain.removeHandler('advisor-provider:connect-openrouter')
      ipcMain.handle('advisor-provider:connect-openrouter', () => { globalThis.__routerStarts++; return { ok: false } })
    })
    await page.getByRole('button', { name: 'Continue with ChatGPT' }).click()
    await page.getByRole('button', { name: 'Try a free model with OpenRouter' }).click()
    await expect(page.getByRole('button', { name: 'Sign in and use a free model' })).toBeVisible()
    expect(await app.evaluate(() => globalThis.__routerStarts)).toBe(0)
  } finally { await f.close() }
})

test('cloud key errors recover, drafts survive Back, and failed storage does not advance', async () => {
  const f = await fixture()
  try {
    const { page, app } = f
    await app.evaluate(({ ipcMain }) => {
      globalThis.__cloudRequests = []
      ipcMain.removeHandler('advisor-provider:list-models')
      ipcMain.handle('advisor-provider:list-models', (_event, config) => {
        globalThis.__cloudRequests.push(config)
        return config.apiKey === 'valid-fixture-key' ? { ok: true, models: [{ id: 'fixture-model', name: 'Fixture model', recommended: true }] } : { ok: false, errorCode: 'PROVIDER_AUTH_FAILED' }
      })
      ipcMain.removeHandler('advisor-provider:test-model')
      ipcMain.handle('advisor-provider:test-model', (_event, config) => ({ ok: true, chronicleReady: true, model: config.model }))
    })
    await start(page)
    await page.getByRole('button', { name: /Gemini API key/ }).click()
    await expect(page.getByRole('button', { name: 'Connect Gemini', exact: true })).toBeDisabled()
    await shot(page, '06-gemini-key.png')
    await page.getByLabel('API key', { exact: true }).fill('invalid-fixture-key')
    await page.getByLabel('API key', { exact: true }).press('Enter')
    await expect(page.getByRole('alert')).toContainText('Gemini')
    await expect(page.locator('#onboarding-api-key')).toBeFocused()
    await expect(page.locator('#onboarding-api-key')).toHaveAttribute('aria-invalid', 'true')
    await shot(page, '05-connection-error.png')
    await expect(page.getByRole('button', { name: 'Try again', exact: true })).toHaveCount(0)
    await expect(page.getByRole('button', { name: 'Try a free model with OpenRouter' })).toBeVisible()
    const key = page.getByLabel('API key', { exact: true })
    await expect(key).toHaveValue('invalid-fixture-key')
    await page.keyboard.insertText('replacement-key')
    await expect(key).toHaveValue('replacement-key')
    await expect(page.getByRole('alert')).toHaveCount(0)
    await page.getByRole('button', { name: 'Back', exact: true }).click()
    await expect(page.getByRole('button', { name: 'Continue with ChatGPT' })).toBeFocused()
    await page.getByRole('button', { name: /OpenRouter Browser sign-in/ }).click()
    await expect(page.getByRole('button', { name: 'Use an API key instead' })).toBeVisible()
    await shot(page, '07-openrouter.png')
    await page.getByRole('button', { name: 'Back', exact: true }).click()
    await page.getByRole('button', { name: /Gemini API key/ }).click()
    await expect(key).toHaveValue('replacement-key')
    await page.getByLabel('API key', { exact: true }).fill('valid-fixture-key')
    // Override storage only after language and onboarding have finished loading.
    await app.evaluate(({ ipcMain }) => { ipcMain.removeHandler('save-settings'); ipcMain.handle('save-settings', () => ({ success: false })) })
    await page.getByRole('button', { name: 'Connect Gemini', exact: true }).click()
    await expect(page.getByRole('alert')).toHaveText('Could not save your connection. Try again.')
    await expect(page.locator('[data-onboarding-frame-step="1"]')).toBeVisible()
    await page.getByRole('button', { name: 'Edit connection details' }).click()
    await expect(page.getByLabel('API key', { exact: true })).toHaveValue('valid-fixture-key')
  } finally { await f.close() }
})

test('local models use real discovery and verification; custom endpoints preserve the chosen model and key', async () => {
  const server = await modelServer(['local-small', 'local-large'])
  const f = await fixture()
  try {
    const { page } = f
    await start(page)
    await page.getByRole('button', { name: /Local models Ollama/ }).click()
    await shot(page, '08-local-app.png')
    await page.getByRole('radio', { name: 'LM Studio' }).check()
    await page.getByRole('button', { name: 'Connection details' }).click()
    await expect(page.getByLabel('Server URL')).toHaveValue('http://127.0.0.1:1234/v1')
    await shot(page, '10-local-details.png')
    await page.getByLabel('Server URL').fill(server.baseUrl)
    await page.getByLabel('API key (optional)', { exact: true }).fill('fixture-local-key')
    // Move to the model as soon as it appears. A deferred autofocus must not
    // move the next arrow key back into the search box.
    await page.evaluate(() => {
      const observer = new MutationObserver(() => {
        const selected = document.querySelector('input[name="onboarding-model"]:checked')
        if (!selected) return
        observer.disconnect()
        selected.focus()
      })
      observer.observe(document.body, { childList: true, subtree: true })
    })
    await page.getByRole('button', { name: 'Save & connect' }).click()
    const first = page.getByRole('radio', { name: 'local-small' })
    await expect(first).toBeChecked()
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
    await expect(first).toBeFocused()
    await page.keyboard.press('ArrowRight')
    await expect(page.getByRole('radio', { name: 'local-large' })).toBeChecked()
    await shot(page, '09-local-model.png')
    await page.getByRole('button', { name: 'Use this model' }).click()
    await expect(page.getByRole('heading', { name: 'Find your saves' })).toBeVisible()
    let settings = await page.evaluate(() => window.electronAPI.getSettings())
    expect(settings.advisorProvider).toBe('lm_studio'); expect(settings.advisorModel).toBe('local-large'); expect(settings.advisorBaseUrl).toBe(server.baseUrl)
    expect(server.requests.at(-1).authorization).toBe('Bearer fixture-local-key')
    expect(server.requests.at(-1).body.model).toBe('local-large')
    await page.getByRole('button', { name: 'Back', exact: true }).click()
    await page.getByRole('button', { name: 'Custom endpoint', exact: true }).click()
    await expect(page.getByRole('button', { name: 'Connect', exact: true })).toBeDisabled()
    await shot(page, '11-custom-endpoint.png')
    await page.getByLabel('Server URL').fill(server.baseUrl)
    await page.getByLabel('Model', { exact: true }).fill('custom-model')
    await page.getByLabel('API key (optional)', { exact: true }).fill('fixture-custom-key')
    await page.getByLabel('API key (optional)', { exact: true }).press('Enter')
    await expect(page.getByRole('heading', { name: 'Find your saves' })).toBeVisible()
    settings = await page.evaluate(() => window.electronAPI.getSettings())
    expect(settings.advisorProvider).toBe('custom'); expect(settings.advisorModel).toBe('custom-model')
    expect(server.requests.at(-1).authorization).toBe('Bearer fixture-custom-key')
  } finally { await f.close(); await server.close() }
})

test('direct OpenAI setup discovers Terra by default and retains a later explicit choice', async () => {
  const f = await fixture()
  try {
    const { page, app } = f
    await app.evaluate(() => {
      const originalFetch = globalThis.fetch
      globalThis.__openaiSetupRequests = []
      globalThis.fetch = async (url, options = {}) => {
        if (!String(url).startsWith('https://api.openai.com/v1/')) return originalFetch(url, options)
        if (String(url).endsWith('/models')) return Response.json({ data: [
          { id: 'gpt-6-astra' }, { id: 'gpt-6.1-terra' }, { id: 'gpt-6-luna' },
        ] })
        const body = JSON.parse(options.body)
        globalThis.__openaiSetupRequests.push(body)
        return Response.json({ model: body.model, choices: [{ message: { content: '{"status":"ok"}' }, finish_reason: 'stop' }] })
      }
    })
    await start(page)
    await page.getByRole('button', { name: 'Custom endpoint', exact: true }).click()
    await page.getByLabel('Server URL').fill('https://api.openai.com/v1/')
    await expect(page.getByLabel('Model', { exact: true })).toHaveValue('')
    await page.getByRole('button', { name: 'Connect', exact: true }).click()
    await expect(page.getByRole('radio', { name: 'gpt-6.1-terra', exact: true })).toBeChecked()
    await page.getByRole('button', { name: 'Refresh models', exact: true }).click()
    await expect(page.getByRole('radio', { name: 'gpt-6.1-terra', exact: true })).toBeChecked()
    expect(await app.evaluate(() => globalThis.__openaiSetupRequests.length)).toBe(0)
    await page.getByRole('button', { name: 'Use this model' }).click()
    await expect(page.getByRole('heading', { name: 'Find your saves' })).toBeVisible()
    let settings = await page.evaluate(() => window.electronAPI.getSettings())
    expect(settings.advisorProvider).toBe('custom')
    expect(settings.advisorModel).toBe('gpt-6.1-terra')
    const request = await app.evaluate(() => globalThis.__openaiSetupRequests[0])
    expect(request.reasoning_effort).toBe('low')
    expect(request.max_completion_tokens).toBe(2048)
    expect(request.max_tokens).toBeUndefined()

    await page.getByRole('button', { name: 'Back', exact: true }).click()
    await page.getByRole('button', { name: 'Custom endpoint', exact: true }).click()
    await page.getByLabel('Model', { exact: true }).fill('gpt-6-luna')
    await page.getByRole('button', { name: 'Connect', exact: true }).click()
    await expect(page.getByRole('heading', { name: 'Find your saves' })).toBeVisible()
    settings = await page.evaluate(() => window.electronAPI.getSettings())
    expect(settings.advisorModel).toBe('gpt-6-luna')
    expect(await app.evaluate(() => globalThis.__openaiSetupRequests.at(-1).model)).toBe('gpt-6-luna')
  } finally { await f.close() }
})

test('a late cloud discovery result cannot activate a provider after skipping', async () => {
  const f = await fixture()
  try {
    const { page, app } = f
    await app.evaluate(({ ipcMain }) => {
      ipcMain.removeHandler('advisor-provider:list-models')
      ipcMain.handle('advisor-provider:list-models', () => new Promise(resolve => { globalThis.__finishDiscovery = () => resolve({ ok: true, models: [{ id: 'fixture' }] }) }))
    })
    await start(page)
    await page.getByRole('button', { name: /Gemini API key/ }).click()
    await page.getByLabel('API key', { exact: true }).fill('fixture-key')
    await page.getByRole('button', { name: 'Connect Gemini', exact: true }).click()
    await expect.poll(() => app.evaluate(() => typeof globalThis.__finishDiscovery)).toBe('function')
    await page.getByRole('button', { name: 'Set up later' }).click()
    await app.evaluate(() => globalThis.__finishDiscovery())
    await expect(page.getByRole('heading', { name: 'Find your saves' })).toBeVisible()
    await expect(page.getByText('Gemini connected', { exact: true })).toHaveCount(0)
    expect((await page.evaluate(() => window.electronAPI.getSettings())).googleApiKeySet).toBe(false)
  } finally { await f.close() }
})

test('one local model advances directly; an empty catalog can recover after loading a model', async () => {
  const server = await modelServer([])
  const f = await fixture()
  try {
    const { page, app } = f
    await app.evaluate(({ ipcMain }) => {
      globalThis.__localModels = []
      ipcMain.removeHandler('advisor-provider:list-models')
      ipcMain.handle('advisor-provider:list-models', (_event, config) => ({ ok: true, models: globalThis.__localModels, baseUrl: config.baseUrl }))
    })
    await start(page)
    await page.getByRole('button', { name: /Local models Ollama/ }).click()
    await page.getByRole('button', { name: 'Connection details' }).click()
    await page.getByLabel('Server URL').fill(server.baseUrl)
    await page.getByRole('button', { name: 'Save & connect' }).click()
    await expect(page.getByRole('alert')).toHaveText('No models found. Load a model in your local app, then try again.')
    await app.evaluate(() => { globalThis.__localModels = [{ id: 'one-model', name: 'One model' }] })
    await page.getByRole('button', { name: 'Try again' }).click()
    await expect(page.getByRole('heading', { name: 'Find your saves' })).toBeVisible()
    expect((await page.evaluate(() => window.electronAPI.getSettings())).advisorModel).toBe('one-model')
  } finally { await f.close(); await server.close() }
})

test('save discovery overlaps provider setup without changing focus or saving the folder', async () => {
  const f = await fixture()
  try {
    const { page, app } = f
    await expect(page.getByRole('button', { name: 'Continue with ChatGPT', exact: true })).toBeFocused()
    await app.evaluate(({ ipcMain }) => {
      ipcMain.removeHandler('onboarding:detect-saves')
      globalThis.__scans = 0
      ipcMain.handle('onboarding:detect-saves', () => new Promise(resolve => {
        globalThis.__scans++
        globalThis.__finishScan = () => resolve({ found: true, directory: '/fictional', saveCount: 1, latest: { name: 'test.sav' } })
      }))
    })
    await page.reload()
    await start(page)
    await expect.poll(() => app.evaluate(() => globalThis.__scans)).toBe(1)
    await page.getByRole('button', { name: /Gemini API key/ }).click()
    await expect(page.locator('#onboarding-api-key')).toBeFocused()
    await page.locator('#onboarding-language').focus()
    await app.evaluate(() => globalThis.__finishScan())
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
    await expect(page.locator('#onboarding-language')).toBeFocused()
    await page.getByRole('button', { name: 'Back', exact: true }).click()
    await page.getByRole('button', { name: 'Set up later' }).click()
    await expect(page.getByText('test.sav')).toBeVisible()
    expect(await app.evaluate(() => globalThis.__scans)).toBe(1)
    expect((await page.evaluate(() => window.electronAPI.getSettings())).saveDir).not.toBe('/fictional')
  } finally { await f.close() }
})

test('save scanning can go Back safely, choose a folder, and recover a failed completion', async () => {
  const f = await fixture()
  try {
    const { page, app } = f
    await expect(page.getByRole('button', { name: 'Continue with ChatGPT', exact: true })).toBeFocused()
    await app.evaluate(({ ipcMain }) => {
      ipcMain.removeHandler('onboarding:detect-saves')
      ipcMain.handle('onboarding:detect-saves', () => new Promise(resolve => { globalThis.__finishScan = () => resolve({ found: false, directory: null, saveCount: 0, latest: null }) }))
    })
    await page.reload()
    await start(page); await page.getByRole('button', { name: 'Set up later' }).click()
    await expect(page.getByText('Finding Stellaris saves…', { exact: true })).toBeVisible()
    await shot(page, '12-saves-scanning.png')
    await page.getByRole('button', { name: 'Back', exact: true }).click()
    await app.evaluate(() => globalThis.__finishScan())
    await expect(page.getByRole('heading', { name: 'Connect your advisor' })).toBeVisible()
    const chosen = path.join(f.profile, 'chosen-saves')
    await fs.mkdir(chosen); await fs.writeFile(path.join(chosen, 'fictional.sav'), 'UI fixture')
    await app.evaluate(({ ipcMain, dialog }, directory) => {
      ipcMain.removeHandler('onboarding:detect-saves')
      globalThis.__scanCount = 0
      ipcMain.handle('onboarding:detect-saves', () => { globalThis.__scanCount++; return { found: false, directory: null, saveCount: 0, latest: null } })
      dialog.showOpenDialog = () => new Promise(resolve => { globalThis.__chooseFolder = () => resolve({ canceled: false, filePaths: [directory] }) })
      ipcMain.removeHandler('onboarding:complete')
      let fail = true
      ipcMain.handle('onboarding:complete', () => { const success = !fail; fail = false; return { success } })
    }, chosen)
    await page.getByRole('button', { name: 'Set up later' }).click()
    await page.getByRole('button', { name: 'Choose folder' }).click()
    await expect.poll(() => app.evaluate(() => globalThis.__scanCount)).toBeGreaterThanOrEqual(2)
    await app.evaluate(() => globalThis.__chooseFolder())
    await expect(page.getByText('1 save found', { exact: true })).toBeVisible()
    await page.getByRole('button', { name: 'Open Companion' }).click()
    await expect(page.getByRole('alert')).toHaveText('Could not finish setup. Try again.')
    await page.getByRole('button', { name: 'Open Companion' }).click()
    await expect(page.getByRole('dialog')).toHaveCount(0)
    expect((await page.evaluate(() => window.electronAPI.getSettings())).saveDir).toBe(chosen)
  } finally { await f.close() }
})

test('OpenRouter can recover by choosing another model, and Gemini saves only after a successful key check', async () => {
  const f = await fixture()
  try {
    const { page, app } = f
    await app.evaluate(({ ipcMain }) => {
      ipcMain.removeHandler('advisor-provider:list-models')
      ipcMain.handle('advisor-provider:list-models', (_event, config) => config.apiKey === 'valid-fixture-key'
        ? { ok: true, suggestedModel: 'limited-model', models: [{ id: 'limited-model', name: 'Limited model', recommended: true }, { id: 'compatible-model', name: 'Compatible model' }] }
        : { ok: false, error: 'Invalid key' })
      ipcMain.removeHandler('advisor-provider:test-model')
      ipcMain.handle('advisor-provider:test-model', (_event, config) => ({ ok: true, chronicleReady: config.provider === 'gemini' || config.model === 'compatible-model', model: config.model }))
    })
    await start(page); await page.getByRole('button', { name: /OpenRouter Browser sign-in/ }).click()
    await page.getByRole('button', { name: 'Use an API key instead' }).click()
    await page.getByLabel('API key', { exact: true }).fill('valid-fixture-key')
    await page.getByRole('button', { name: 'Connect OpenRouter', exact: true }).click()
    await expect(page.getByRole('radio', { name: 'Limited model' })).toBeChecked()
    await expect(page.getByRole('radio', { name: 'Compatible model' })).toBeVisible()
    await page.getByRole('button', { name: 'Use this model' }).click()
    await expect(page.getByRole('alert')).toHaveText('This model could not produce the structured response Chronicle needs. Choose another model.')
    await page.getByRole('button', { name: 'Choose a model.', exact: true }).click()
    await expect(page.getByRole('heading', { name: 'Connect OpenRouter' })).toBeVisible()
    await page.getByRole('radio', { name: 'Compatible model' }).check()
    await page.getByRole('button', { name: 'Use this model' }).click()
    await expect(page.getByRole('heading', { name: 'Find your saves' })).toBeVisible()
    let settings = await page.evaluate(() => window.electronAPI.getSettings())
    expect(settings.advisorProvider).toBe('openrouter'); expect(settings.advisorModel).toBe('compatible-model'); expect(settings.openRouterApiKeySet).toBe(true)
    await page.getByRole('button', { name: 'Back', exact: true }).click()
    await page.getByRole('button', { name: /Gemini API key/ }).click()
    await page.getByLabel('API key', { exact: true }).fill('valid-fixture-key')
    await page.getByRole('button', { name: 'Connect Gemini', exact: true }).click()
    await expect(page.getByRole('heading', { name: 'Find your saves' })).toBeVisible()
    settings = await page.evaluate(() => window.electronAPI.getSettings())
    expect(settings.advisorProvider).toBe('gemini'); expect(settings.advisorModel).toBe(''); expect(settings.googleApiKeySet).toBe(true); expect(settings.openRouterApiKeySet).toBe(true)
    await page.getByRole('button', { name: 'Set up later' }).click()
    await expect(page.getByRole('dialog')).toHaveCount(0)
  } finally { await f.close() }
})

test('OpenRouter onboarding preserves an unlisted saved alias through discovery and a resolved-model probe', async () => {
  const f = await fixture({ settings: { advisorProvider: 'openrouter', advisorModel: 'provider/saved-alias' } })
  try {
    const { page, app } = f
    await app.evaluate(({ ipcMain }) => {
      globalThis.__testedModel = null
      ipcMain.removeHandler('advisor-provider:list-models')
      ipcMain.handle('advisor-provider:list-models', () => ({ ok: true, suggestedModel: 'anthropic/claude-sonnet-5.5', models: [
        { id: 'anthropic/claude-sonnet-5.5', name: 'Claude Sonnet 5.5', recommended: true },
        { id: 'provider/new-option', name: 'New available option' },
      ] }))
      ipcMain.removeHandler('advisor-provider:test-model')
      ipcMain.handle('advisor-provider:test-model', (_event, config) => {
        globalThis.__testedModel = config.model
        return { ok: true, chronicleReady: true, model: 'provider/resolved-snapshot' }
      })
    })
    await start(page)
    await page.getByRole('button', { name: /OpenRouter Browser sign-in/ }).click()
    await page.getByRole('button', { name: 'Use an API key instead' }).click()
    await page.getByLabel('API key', { exact: true }).fill('fixture-key')
    await page.getByRole('button', { name: 'Connect OpenRouter', exact: true }).click()
    await expect(page.getByRole('radio', { name: 'provider/saved-alias', exact: true })).toBeChecked()
    await expect(page.getByText(/This model was not returned by the latest catalog/)).toBeVisible()
    await expect(page.getByRole('radio', { name: 'New available option' })).toBeVisible()
    await app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows()[0].setContentSize(800, 600))
    await expect(page.getByRole('button', { name: 'Use this model' })).toBeInViewport()
    await shot(page, '20-model-catalog.png')
    await page.getByLabel('SEARCH MODELS').fill('New available')
    await expect(page.getByRole('radio', { name: 'New available option' })).toBeVisible()
    await expect(page.getByRole('radio', { name: 'Claude Sonnet 5.5' })).toHaveCount(0)
    await expect(page.getByRole('radio', { name: 'provider/saved-alias', exact: true })).toBeChecked()
    await page.getByRole('button', { name: 'Use this model' }).click()
    await expect(page.getByRole('heading', { name: 'Find your saves' })).toBeVisible()
    expect(await app.evaluate(() => globalThis.__testedModel)).toBe('provider/saved-alias')
    expect((await page.evaluate(() => window.electronAPI.getSettings())).advisorModel).toBe('provider/saved-alias')
  } finally { await f.close() }
})

for (const bootstrap of ['delayed', 'failed']) {
  test(`onboarding waits for ${bootstrap} saved settings before selecting or testing a model`, async () => {
    const f = await fixture({ settings: { advisorProvider: 'openrouter', advisorModel: 'provider/saved-alias' } })
    try {
      const { page, app } = f
      const savedSettings = await page.evaluate(() => window.electronAPI.getSettings())
      await app.evaluate(({ ipcMain }, { bootstrap, savedSettings }) => {
        let reads = 0
        globalThis.__settingsMode = bootstrap
        globalThis.__pendingSettings = []
        globalThis.__catalogCalls = 0
        globalThis.__testedModels = []
        ipcMain.removeHandler('load-settings')
        ipcMain.handle('load-settings', () => {
          // The first read initializes the app's language. Subsequent reads
          // include the onboarding controller's own persisted connection.
          if (++reads === 1 || globalThis.__settingsMode === 'ready') return savedSettings
          if (globalThis.__settingsMode === 'failed') throw new Error('Synthetic settings read failure')
          return new Promise(resolve => globalThis.__pendingSettings.push(() => resolve(savedSettings)))
        })
        ipcMain.removeHandler('advisor-provider:list-models')
        ipcMain.handle('advisor-provider:list-models', () => {
          globalThis.__catalogCalls++
          return { ok: true, suggestedModel: 'provider/new-default', models: [
            { id: 'provider/new-default', name: 'New default', recommended: true },
          ] }
        })
        ipcMain.removeHandler('advisor-provider:test-model')
        ipcMain.handle('advisor-provider:test-model', (_event, config) => {
          globalThis.__testedModels.push(config.model)
          return { ok: true, chronicleReady: true, model: 'provider/resolved-snapshot' }
        })
      }, { bootstrap, savedSettings })
      await page.reload()
      await start(page)
      if (bootstrap === 'delayed') {
        await expect(page.getByText('Loading your saved connection…', { exact: true })).toBeVisible()
      } else {
        await expect(page.getByRole('alert')).toHaveText('Could not load your saved connection. Try again, or set up later to keep your current settings.')
      }
      await expect(page.getByRole('button', { name: /OpenRouter Browser sign-in/ })).toHaveCount(0)
      expect(await app.evaluate(() => globalThis.__catalogCalls)).toBe(0)
      expect(await app.evaluate(() => globalThis.__testedModels)).toEqual([])
      expect(JSON.parse(await fs.readFile(path.join(f.profile, 'settings.json'), 'utf8')).advisorModel).toBe('provider/saved-alias')
      await app.evaluate(() => {
        globalThis.__settingsMode = 'ready'
        for (const resolve of globalThis.__pendingSettings) resolve()
      })
      if (bootstrap === 'failed') await page.getByRole('button', { name: 'Try again', exact: true }).click()
      await page.getByRole('button', { name: /OpenRouter Browser sign-in/ }).click()
      await page.getByRole('button', { name: 'Use an API key instead' }).click()
      await page.getByLabel('API key', { exact: true }).fill('fixture-key')
      await page.getByRole('button', { name: 'Connect OpenRouter', exact: true }).click()
      await expect(page.getByRole('radio', { name: 'provider/saved-alias', exact: true })).toBeChecked()
      await page.getByRole('button', { name: 'Use this model' }).click()
      await expect(page.getByRole('heading', { name: 'Find your saves' })).toBeVisible()
      expect(await app.evaluate(() => globalThis.__testedModels)).toEqual(['provider/saved-alias'])
      expect(JSON.parse(await fs.readFile(path.join(f.profile, 'settings.json'), 'utf8')).advisorModel).toBe('provider/saved-alias')
    } finally { await f.close() }
  })
}

test('OpenRouter browser cancellation, timeout and failure leave sign-in and key entry available', async () => {
  const f = await fixture()
  try {
    const { app, page } = f
    await app.evaluate(({ ipcMain }) => {
      const failures = ['CONNECTION_CANCELLED', 'CONNECTION_TIMEOUT', 'CONNECTION_FAILED']
      ipcMain.removeHandler('advisor-provider:connect-openrouter')
      ipcMain.handle('advisor-provider:connect-openrouter', () => ({ ok: false, errorCode: failures.shift() }))
    })
    await start(page)
    await page.getByRole('button', { name: /OpenRouter Browser sign-in/ }).click()
    const free = page.getByRole('button', { name: 'Sign in and use a free model' })
    await free.click()
    await expect(free).toBeFocused()
    await expect(page.getByRole('alert')).toHaveCount(0)
    await page.getByRole('button', { name: 'Sign in with OpenRouter', exact: true }).click()
    await expect(page.getByRole('alert')).toContainText('Sign-in timed out')
    await free.click()
    await expect(page.getByRole('alert')).toContainText('Could not complete sign-in')
    await page.getByRole('button', { name: 'Use an API key instead' }).click()
    await expect(page.locator('#onboarding-api-key')).toBeFocused()
    await expect(page.getByRole('alert')).toHaveCount(0)
    expect((await page.evaluate(() => window.electronAPI.getSettings())).openRouterApiKeySet).toBe(false)
  } finally { await f.close() }
})

test('OpenRouter free sign-in ignores paid defaults and retries without ever probing a paid model', async () => {
  const f = await fixture({ saves: 1, settings: { advisorProvider: 'openrouter', advisorModel: 'fixture/paid' } })
  try {
    const { app, page } = f
    await app.evaluate(({ ipcMain }) => {
      const free = {
        id: 'fixture/text:free', name: 'Free text', contextLength: 32768, outputModalities: ['text'],
        pricing: { inputPerMillion: 0, outputPerMillion: 0 },
      }
      let attempts = 0
      globalThis.__probes = []
      globalThis.__saved = []
      const handlers = {
        'advisor-provider:connect-openrouter': () => ({ ok: true, credentialId: 'opaque-id' }),
        'advisor-provider:list-models': () => ({
          ok: true, suggestedModel: 'fixture/paid', models: [
            { ...free, id: 'fixture/paid', recommended: true },
            { ...free, id: 'fixture/unknown:free', pricing: undefined },
            { ...free, id: 'fixture/small:free', contextLength: 8192 },
            { ...free, id: 'fixture/image:free', outputModalities: ['image'] },
            { ...free, id: 'fixture/costly:free', pricing: { inputPerMillion: 0, outputPerMillion: 1 } },
            ...(attempts++ ? [free] : []),
          ],
        }),
        'advisor-provider:test-model': (_event, config) => {
          globalThis.__probes.push(config)
          return { ok: true, chronicleReady: true, model: 'fixture/resolved' }
        },
        'save-settings': (_event, settings) => { globalThis.__saved.push(settings); return { success: true } },
      }
      for (const [channel, handler] of Object.entries(handlers)) {
        ipcMain.removeHandler(channel)
        ipcMain.handle(channel, handler)
      }
    })
    await start(page)
    await page.getByRole('button', { name: /OpenRouter Browser sign-in/ }).click()
    await page.getByRole('button', { name: 'Sign in and use a free model' }).click()
    await expect(page.getByRole('alert')).toContainText('No free text model')
    expect(await app.evaluate(() => [globalThis.__probes, globalThis.__saved])).toEqual([[], []])
    await page.getByRole('button', { name: 'Try again', exact: true }).click()
    await expect(page.getByText('OpenRouter connected', { exact: true })).toBeVisible()
    const [probes, saved] = await app.evaluate(() => [globalThis.__probes, globalThis.__saved])
    expect(probes).toHaveLength(1)
    expect(probes[0]).toMatchObject({ credentialId: 'opaque-id', model: 'fixture/text:free' })
    expect(saved).toHaveLength(1)
    expect(saved[0]).toMatchObject({ advisorProvider: 'openrouter', advisorModel: 'fixture/text:free',
      openRouterCredentialId: 'opaque-id', chronicleRefreshMode: 'manual' })
  } finally { await f.close() }
})

test('OpenRouter browser credentials stay opaque and late sign-in cannot save after cancellation', async () => {
  const f = await fixture()
  try {
    const { page, app } = f
    await app.evaluate(({ ipcMain }) => {
      globalThis.__browserSaves = []
      globalThis.__browserConfigs = []
      globalThis.__browserCancelled = 0
      ipcMain.removeHandler('advisor-provider:connect-openrouter')
      ipcMain.handle('advisor-provider:connect-openrouter', () => globalThis.__holdRouterSignIn
        ? new Promise(resolve => { globalThis.__finishRouterSignIn = () => resolve({ ok: true, credentialId: 'late-fixture-id' }) })
        : { ok: true, credentialId: 'opaque-fixture-id' })
      ipcMain.removeHandler('advisor-provider:cancel-openrouter')
      ipcMain.handle('advisor-provider:cancel-openrouter', () => { globalThis.__browserCancelled++; return { ok: true } })
      for (const channel of ['advisor-provider:list-models', 'advisor-provider:test-model']) {
        ipcMain.removeHandler(channel)
        ipcMain.handle(channel, (_event, config) => {
          globalThis.__browserConfigs.push(config)
          return { ok: true, models: [{ id: 'browser-model', name: 'Browser model', pricing: { inputPerMillion: 1, outputPerMillion: 3 } }], chronicleReady: true, model: 'browser-model' }
        })
      }
      ipcMain.removeHandler('save-settings')
      ipcMain.handle('save-settings', (_event, values) => { globalThis.__browserSaves.push(values); return { success: true } })
    })
    await start(page)
    await page.getByRole('button', { name: /OpenRouter Browser sign-in/ }).click()
    await page.getByRole('button', { name: 'Sign in with OpenRouter', exact: true }).click()
    await expect(page.getByText(/Per million tokens/)).toBeVisible()
    expect(await app.evaluate(() => globalThis.__browserConfigs.length)).toBe(1)
    await page.getByRole('button', { name: 'Use this model' }).click()
    await expect(page.getByRole('heading', { name: 'Find your saves' })).toBeVisible()
    const first = await app.evaluate(() => ({ saved: globalThis.__browserSaves, requests: globalThis.__browserConfigs }))
    expect(first.saved).toHaveLength(1)
    expect(first.saved[0]).toMatchObject({ advisorProvider: 'openrouter', advisorModel: 'browser-model', openRouterCredentialId: 'opaque-fixture-id' })
    expect(first.saved[0]).not.toHaveProperty('openRouterApiKey')
    expect(first.requests).toHaveLength(2)
    for (const request of first.requests) expect(request).toMatchObject({ provider: 'openrouter', credentialId: 'opaque-fixture-id' })
    await page.getByRole('button', { name: 'Back', exact: true }).click()
    await page.getByRole('button', { name: /OpenRouter Browser sign-in/ }).click()
    await app.evaluate(() => { globalThis.__holdRouterSignIn = true })
    await page.getByRole('button', { name: 'Sign in with OpenRouter', exact: true }).click()
    await expect(page.getByText('Finish signing in in your browser', { exact: true })).toBeVisible()
    await page.getByRole('button', { name: 'Set up later', exact: true }).click()
    await app.evaluate(() => globalThis.__finishRouterSignIn())
    await expect(page.getByRole('heading', { name: 'Find your saves' })).toBeVisible()
    expect(await app.evaluate(() => globalThis.__browserCancelled)).toBe(1)
    expect(await app.evaluate(() => globalThis.__browserSaves.length)).toBe(1)
  } finally { await f.close() }
})

test('DeepSeek onboarding prioritizes zh-Hans card order, supports Back from model picker, and saves the chosen model and key', async () => {
  const f = await fixture()
  try {
    const { page, app } = f
    await app.evaluate(() => {
      const originalFetch = globalThis.fetch
      globalThis.__deepSeekOnboardingRequests = []
      globalThis.fetch = async (url, options = {}) => {
        const href = String(url)
        if (!href.startsWith('https://api.deepseek.com/')) return originalFetch(url, options)
        const headers = options.headers || {}
        const auth = typeof headers.get === 'function'
          ? headers.get('authorization')
          : headers.Authorization || headers.authorization || ''
        if (href.endsWith('/models')) {
          return Response.json({
            data: [
              { id: 'deepseek-flash' },
              { id: 'deepseek-v4-pro' },
            ],
          })
        }
        const body = JSON.parse(options.body)
        globalThis.__deepSeekOnboardingRequests.push({ url: href, auth, body })
        return Response.json({
          model: body.model,
          choices: [{ message: { content: '{"status":"ok"}' }, finish_reason: 'stop' }],
        })
      }
    })

    await start(page)
    const cards = page.locator('[data-onboarding-content] .grid button')
    await expect(cards).toHaveCount(4)
    await expect(cards.nth(0)).toContainText('Gemini')
    await expect(cards.nth(1)).toContainText('DeepSeek')
    await expect(cards.nth(2)).toContainText('OpenRouter')
    await expect(cards.nth(3)).toContainText('Local models')

    await page.getByTestId('onboarding-language').selectOption('zh-Hans')
    await expect(page.locator('html')).toHaveAttribute('lang', 'zh-Hans')
    await expect(cards.nth(0)).toContainText('DeepSeek')
    await expect(cards.nth(1)).toContainText('Gemini')
    await expect(cards.nth(2)).toContainText('OpenRouter')
    await expect(cards.nth(3)).toContainText(zhHans.onboarding.slim.localModels)

    await cards.nth(0).click()
    const connectDeepSeek = page.getByRole('button', {
      name: zhHans.onboarding.slim.connectProvider.replace('{{provider}}', 'DeepSeek'),
      exact: true,
    })
    await expect(connectDeepSeek).toBeDisabled()
    await page.locator('#onboarding-api-key').fill('sk-deepseek-onboarding')
    await page.getByRole('button', { name: zhHans.onboarding.ai.chooseModel, exact: true }).click()

    await expect(page.getByRole('radio', { name: 'deepseek-flash', exact: true })).toBeChecked()
    await expect(page.getByRole('radio', { name: 'deepseek-v4-pro', exact: true })).toBeVisible()

    // Back from the DeepSeek model picker must return to DeepSeek key entry with the draft intact.
    await page.getByRole('button', { name: zhHans.onboarding.actions.back, exact: true }).click()
    await expect(page.locator('#onboarding-api-key')).toHaveValue('sk-deepseek-onboarding')
    await page.getByRole('button', { name: zhHans.onboarding.ai.chooseModel, exact: true }).click()

    await expect(page.getByRole('radio', { name: 'deepseek-flash', exact: true })).toBeChecked()
    await page.getByRole('button', { name: zhHans.onboarding.slim.refreshModels, exact: true }).click()
    await expect(page.getByRole('radio', { name: 'deepseek-flash', exact: true })).toBeChecked()
    expect(await app.evaluate(() => globalThis.__deepSeekOnboardingRequests.length)).toBe(0)

    await page.getByRole('radio', { name: 'deepseek-v4-pro', exact: true }).check()
    await page.getByRole('button', { name: zhHans.onboarding.slim.useModel, exact: true }).click()
    await expect(page.getByRole('heading', { name: zhHans.onboarding.slim.findSaves })).toBeVisible()
    await expect(page.getByText(
      zhHans.onboarding.slim.providerConnected.replace('{{provider}}', 'DeepSeek'),
      { exact: true },
    )).toBeVisible()

    let settings = await page.evaluate(() => window.electronAPI.getSettings())
    expect(settings.advisorProvider).toBe('deepseek')
    expect(settings.advisorModel).toBe('deepseek-v4-pro')
    expect(settings.deepSeekApiKeySet).toBe(true)
    expect(settings.deepSeekApiKey).not.toContain('sk-deepseek-onboarding')

    const firstProbe = await app.evaluate(() => globalThis.__deepSeekOnboardingRequests[0])
    expect(firstProbe.auth).toBe('Bearer sk-deepseek-onboarding')
    expect(firstProbe.body.model).toBe('deepseek-v4-pro')
    expect(firstProbe.body.response_format).toEqual({ type: 'json_object' })
    expect(firstProbe.body.reasoning_effort).toBe('none')

    // Re-entering DeepSeek preserves the entered key and allows switching to deepseek-flash.
    await page.getByRole('button', { name: zhHans.onboarding.actions.back, exact: true }).click()
    await cards.nth(0).click()
    await expect(page.locator('#onboarding-api-key')).toHaveValue('sk-deepseek-onboarding')
    await connectDeepSeek.click()
    await expect(page.getByRole('radio', { name: 'deepseek-v4-pro', exact: true })).toBeChecked()
    await page.getByRole('radio', { name: 'deepseek-flash', exact: true }).check()
    await page.getByRole('button', { name: zhHans.onboarding.slim.useModel, exact: true }).click()
    await expect(page.getByRole('heading', { name: zhHans.onboarding.slim.findSaves })).toBeVisible()

    settings = await page.evaluate(() => window.electronAPI.getSettings())
    expect(settings.advisorProvider).toBe('deepseek')
    expect(settings.advisorModel).toBe('deepseek-flash')
    expect(settings.deepSeekApiKeySet).toBe(true)
  } finally { await f.close() }
})

test('DeepSeek quick connect checks only the advertised default and asks before using an alternative', async () => {
  const f = await fixture()
  try {
    const { app, page } = f
    await app.evaluate(({ ipcMain }) => {
      globalThis.__deepProbes = []
      let count = 0
      ipcMain.removeHandler('advisor-provider:list-models')
      ipcMain.handle('advisor-provider:list-models', () => {
        const other = { id: 'deepseek-v4-pro', name: 'Pro' }
        return count++ ? { ok: true, suggestedModel: 'deepseek-flash', models: [other, { id: 'deepseek-flash', name: 'Flash' }] }
          : { ok: true, suggestedModel: other.id, models: [other] }
      })
      ipcMain.removeHandler('advisor-provider:test-model')
      ipcMain.handle('advisor-provider:test-model', (_event, config) => {
        globalThis.__deepProbes.push(config.model)
        return { ok: true, chronicleReady: true }
      })
    })
    await start(page)
    await page.getByRole('button', { name: /DeepSeek API key/ }).click()
    await page.locator('#onboarding-api-key').fill('fixture')
    await page.getByRole('button', { name: 'Connect DeepSeek' }).click()
    await expect(page.getByRole('radio', { name: 'Pro' })).toBeVisible()
    expect(await app.evaluate(() => globalThis.__deepProbes)).toEqual([])
    await page.getByRole('button', { name: 'Back', exact: true }).click()
    await page.reload()
    await page.getByRole('button', { name: /DeepSeek API key/ }).click()
    await page.locator('#onboarding-api-key').fill('fixture')
    await page.getByRole('button', { name: 'Connect DeepSeek' }).click()
    await expect(page.getByText('DeepSeek connected', { exact: true })).toBeVisible()
    expect(await app.evaluate(() => globalThis.__deepProbes)).toEqual(['deepseek-flash'])
    expect((await page.evaluate(() => window.electronAPI.getSettings())).advisorModel).toBe('deepseek-flash')
  } finally { await f.close() }
})

test('Gemini requires consent to switch away from Lite and resume a paused Chronicle', async () => {
  const f = await fixture({ saves: 1, settings: {
    modelRoutingMode: 'conserve', chronicleRefreshMode: 'manual', pausedChronicleMode: 'enhanced',
  }, env: { E2E_FAKE_SECURE_STORAGE: '1' } })
  try {
    const { app, page } = f
    await app.evaluate(({ ipcMain }) => {
      ipcMain.removeHandler('advisor-provider:list-models')
      ipcMain.handle('advisor-provider:list-models', () => ({ ok: true }))
      ipcMain.removeHandler('advisor-provider:test-model')
      ipcMain.handle('advisor-provider:test-model', (_, config) => config.modelRoutingMode === 'quality_first'
        ? { ok: true, advisorReady: true, chronicleReady: true, routingMode: 'quality_first' }
        : { ok: false, errorCode: 'PROVIDER_MODEL_NOT_FOUND', routingMode: 'conserve', alternateRoutingMode: 'quality_first' })
    })
    const settings = () => page.evaluate(() => window.electronAPI.getSettings())
    await start(page)
    await page.getByRole('button', { name: /Gemini API key/ }).click()
    await page.getByLabel('API key', { exact: true }).fill('synthetic-key')
    await page.getByRole('button', { name: 'Connect Gemini', exact: true }).click()
    await expect(page.getByText(/no access to Flash-Lite/)).toBeVisible()
    expect((await settings()).modelRoutingMode).toBe('conserve')
    await page.getByRole('button', { name: 'Set Gemini model preference to Flash', exact: true }).click()
    const resume = page.getByRole('button', { name: /Resume automatic updates for Chronicle/ })
    await expect(resume).toBeVisible()
    expect(await settings()).toMatchObject({ modelRoutingMode: 'quality_first', chronicleRefreshMode: 'manual' })
    await resume.click()
    await expect(resume).toHaveCount(0)
    await page.getByRole('button', { name: 'Open Companion' }).click()
    expect(await settings()).toMatchObject({ chronicleRefreshMode: 'enhanced', pausedChronicleMode: null })
  } finally { await f.close() }
})

test('returning to ChatGPT in onboarding offers to resume only a provider pause', async () => {
  const f = await fixture({ saves: 1, settings: { chronicleRefreshMode: 'manual', pausedChronicleMode: 'balanced' } })
  try {
    const { page } = f
    await start(page)
    await page.getByRole('button', { name: 'Continue with ChatGPT', exact: true }).click()
    await expect(page.getByText('ChatGPT connected', { exact: true })).toBeVisible()
    await page.getByRole('button', { name: /Resume automatic updates for Chronicle/ }).click()
    await expect.poll(() => page.evaluate(() => window.electronAPI.getSettings())).toMatchObject({
      chronicleRefreshMode: 'balanced', pausedChronicleMode: null,
    })
  } finally { await f.close() }
})
