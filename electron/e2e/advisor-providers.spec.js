const fs = require('fs/promises')
const http = require('http')
const os = require('os')
const path = require('path')

const { test, expect, _electron: electron } = require('@playwright/test')

const { createMockChronicleBackend } = require('./helpers/mockBackend')
const { getElectronLaunchArgs } = require('./helpers/electronLaunch')
const zhHans = require('../renderer/i18n/locales/zh-Hans/common.json')

const electronDir = path.resolve(__dirname, '..')

function startProviderServer() {
  let server
  let lastAuthorization = ''
  let lastCompletionModel = ''
  const authorizations = []
  return new Promise((resolve, reject) => {
    server = http.createServer((req, res) => {
      authorizations.push(req.headers.authorization || '')
      if (req.method === 'GET' && req.url === '/v1/models') {
        lastAuthorization = req.headers.authorization || ''
        res.writeHead(200, { 'Content-Type': 'application/json' })
        res.end(JSON.stringify({
          data: [
            {
              id: 'local/strategist-small',
              name: 'Strategist Small',
              context_length: 8192,
            },
            {
              id: 'local/strategist-large',
              name: 'Strategist Large',
              context_length: 65536,
            },
          ],
        }))
        return
      }
      if (req.method === 'POST' && req.url === '/v1/chat/completions') {
        lastAuthorization = req.headers.authorization || ''
        const chunks = []
        req.on('data', (chunk) => chunks.push(chunk))
        req.on('end', () => {
          const body = JSON.parse(Buffer.concat(chunks).toString('utf8'))
          lastCompletionModel = body.model
          res.writeHead(200, { 'Content-Type': 'application/json' })
          res.end(JSON.stringify({
            model: body.model,
            choices: [{ message: { content: '{"status":"ok"}' } }],
          }))
        })
        return
      }
      res.writeHead(404, { 'Content-Type': 'application/json' })
      res.end(JSON.stringify({ error: 'Not found' }))
    })
    server.once('error', reject)
    server.listen(0, '127.0.0.1', () => {
      const address = server.address()
      resolve({
        port: address.port,
        authorizations,
        getLastAuthorization: () => lastAuthorization,
        getLastCompletionModel: () => lastCompletionModel,
        stop: () => new Promise((done) => server.close(done)),
      })
    })
  })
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
      E2E_USER_DATA_DIR: userDataDir,
      STELLARIS_API_PORT: String(backendPort),
      STELLARIS_API_TOKEN: 'e2e-token',
    },
  })
}

test('keeps response diagnostics optional and humanizes Advisor style details', async () => {
  const backend = createMockChronicleBackend({
    chatResponse: 'Fortify the northern choke point before expanding again.',
    chatModel: 'Mock Advisor Model',
  })
  const backendPort = await backend.start()
  const userDataDir = await fs.mkdtemp(path.join(os.tmpdir(), 'stellaris-advisor-surface-e2e-'))
  const app = await launchApp(backendPort, userDataDir)

  try {
    const page = await app.firstWindow()
    await page.waitForLoadState('domcontentloaded')

    const chatInput = page.getByPlaceholder('HOW CAN WE HELP?')
    await chatInput.fill('What should I do next?')
    await page.getByRole('button', { name: 'SEND' }).click()
    await expect(page.getByText('Fortify the northern choke point before expanding again.')).toBeVisible()

    const responseDetails = page.getByText('Response details', { exact: true })
    await expect(responseDetails).toBeVisible()
    await expect(page.getByText('MODEL: Mock Advisor Model')).toBeHidden()
    await responseDetails.click()
    await expect(page.getByText('MODEL: Mock Advisor Model')).toBeVisible()
    await expect(page.getByText('Response time: 0.01s')).toBeVisible()
    await expect(page.getByRole('button', { name: 'REPORT' })).toBeVisible()

    await page.getByRole('button', { name: 'Advisor Info' }).click()
    const styleDialog = page.getByRole('dialog', { name: 'Advisor style' })
    await expect(styleDialog).toBeVisible()
    await expect(styleDialog.getByText('Idealistic Foundation')).toBeVisible()
    await expect(styleDialog.getByText('Prosperous Unification')).toBeVisible()
    await expect(styleDialog.getByText('idealistic_foundation')).toHaveCount(0)
    await expect(styleDialog.getByLabel('Advisor personality instructions')).toBeVisible()
  } finally {
    await app.close()
    await backend.stop()
    await fs.rm(userDataDir, { recursive: true, force: true })
  }
})

test('configures a compatible Advisor provider and discovers its models', async () => {
  const backend = createMockChronicleBackend()
  const backendPort = await backend.start()
  const provider = await startProviderServer()
  const userDataDir = await fs.mkdtemp(path.join(os.tmpdir(), 'stellaris-provider-e2e-'))
  let app = await launchApp(backendPort, userDataDir)

  try {
    const page = await app.firstWindow()
    await page.waitForLoadState('domcontentloaded')
    await page.getByRole('button', { name: /Config/i }).click()

    await expect(page.getByRole('button', { name: /Gemini.*API key/i })).toHaveAttribute('aria-pressed', 'true')
    await page.getByRole('button', { name: /Online provider/i }).click()
    const providerSelect = page.getByLabel('PROVIDER')
    await expect(providerSelect).toHaveValue('openrouter')
    await providerSelect.selectOption('custom')
    await expect(page.getByText('Questions and relevant campaign context are sent to this provider. Advisor and Chronicle do not upload raw save files.', { exact: true })).toBeVisible()

    await page.getByPlaceholder('https://provider.example/v1').fill(
      `http://127.0.0.1:${provider.port}/v1`,
    )
    await page.getByLabel('API KEY', { exact: true }).fill('tiny-key')
    await page.getByRole('button', { name: 'Find models', exact: true }).click()
    await expect(page.getByText('Models found. Choose one, then check and save.')).toBeVisible()
    await expect(page.getByText('READY', { exact: true })).toHaveCount(0)

    const modelSelect = page.getByLabel('MODEL', { exact: true })
    await modelSelect.selectOption('local/strategist-small')
    await expect(page.getByText(/may be too small for your campaign/i)).toBeVisible()
    await modelSelect.selectOption('local/strategist-large')
    await page.getByRole('button', { name: /Sooner/i }).click()
    await expect(modelSelect).toHaveValue('local/strategist-large')
    await page.getByRole('button', { name: 'Check and save', exact: true }).click()
    await expect(page.getByText('AI setup saved. Connection verified.')).toBeVisible()
    expect(provider.getLastCompletionModel()).toBe('local/strategist-large')

    // Failed checks must not replace a working provider.
    await page.evaluate(() => window.electronAPI.saveSettings({ deepSeekApiKey: 'unrelated-test-key' }))
    const beforeFailure = await page.evaluate(() => window.electronAPI.getSettings())
    await page.getByPlaceholder('https://provider.example/v1').fill(`http://127.0.0.1:${provider.port}/unavailable`)
    await page.getByRole('button', { name: 'Check and save', exact: true }).click()
    await expect(page.getByRole('alert')).toContainText('model is unavailable')
    const saved = await page.evaluate(() => window.electronAPI.getSettings())
    expect(saved).toEqual(beforeFailure)
    expect(saved.advisorBaseUrl).toBe(`http://127.0.0.1:${provider.port}/v1`)
    expect(saved.advisorModel).toBe('local/strategist-large')

    await app.close()
    app = await launchApp(backendPort, userDataDir)
    const reloadedPage = await app.firstWindow()
    await reloadedPage.waitForLoadState('domcontentloaded')
    await reloadedPage.getByRole('button', { name: /Config/i }).click()
    await reloadedPage.getByTestId('provider-summary').getByRole('button', { name: /^(Change|Reconnect)$/ }).click()
    await expect(reloadedPage.getByLabel('PROVIDER')).toHaveValue('custom')
    const sessionOnlyStorage = await reloadedPage.getByText(/cannot securely save API keys right now/i).isVisible()
    await expect(reloadedPage.getByLabel('API KEY', { exact: true })).toHaveValue(sessionOnlyStorage ? '' : '****...****')
    await reloadedPage.getByText('Advanced settings', { exact: true }).click()
    await reloadedPage.getByLabel('Model ID', { exact: true }).fill('local/after-reload')
    await reloadedPage.getByRole('button', { name: 'Check and save', exact: true }).click()
    await expect(reloadedPage.getByText('AI setup saved. Connection verified.')).toBeVisible()
    expect(provider.getLastCompletionModel()).toBe('local/after-reload')
    expect(provider.getLastAuthorization()).toBe(sessionOnlyStorage ? '' : 'Bearer tiny-key')

  } finally {
    await app?.close()
    await provider.stop()
    await backend.stop()
    await fs.rm(userDataDir, { recursive: true, force: true })
  }
})

test('shows a reportable reference for unexpected local Advisor failures', async () => {
  const backend = createMockChronicleBackend({
    advisorProvider: 'chatgpt',
    chatError: {
      status: 500,
      code: 'ADVISOR_INTERNAL_ERROR',
      error: 'The Advisor hit an unexpected internal error. Please try again.',
      reference: 'FileNotFoundError errno=2 @ advisor_providers.py:870 generate',
    },
  })
  const backendPort = await backend.start()
  const userDataDir = await fs.mkdtemp(path.join(os.tmpdir(), 'stellaris-internal-error-e2e-'))
  const app = await launchApp(backendPort, userDataDir)

  try {
    const page = await app.firstWindow()
    await page.waitForLoadState('domcontentloaded')

    const chatInput = page.getByPlaceholder('HOW CAN WE HELP?')
    await expect(chatInput).toBeEnabled()
    await chatInput.fill('Continue the story with our new empire.')
    await page.getByRole('button', { name: 'SEND' }).click()

    await expect(page.getByText(/unexpected internal error/i)).toBeVisible()
    await expect(page.getByText('Reference: FileNotFoundError errno=2 @ advisor_providers.py:870 generate')).toBeVisible()
    await expect(page.getByText(/No such file or directory/i)).toHaveCount(0)
    // #86 was diagnosable only because the raw error was reportable; keep that path.
    await expect(page.getByRole('button', { name: 'REPORT', exact: true })).toBeVisible()
  } finally {
    await app.close()
    await backend.stop()
    await fs.rm(userDataDir, { recursive: true, force: true })
  }
})

test('turns provider failures into actionable Chat recovery', async () => {
  const backend = createMockChronicleBackend({
    advisorProvider: 'ollama',
    chatError: {
      status: 503,
      code: 'PROVIDER_UNAVAILABLE',
      error: 'connect ECONNREFUSED 127.0.0.1:11434',
    },
  })
  const backendPort = await backend.start()
  const userDataDir = await fs.mkdtemp(path.join(os.tmpdir(), 'stellaris-provider-error-e2e-'))
  const app = await launchApp(backendPort, userDataDir)

  try {
    const page = await app.firstWindow()
    await page.waitForLoadState('domcontentloaded')

    const chatInput = page.getByPlaceholder('HOW CAN WE HELP?')
    await expect(chatInput).toBeEnabled()
    await chatInput.fill('Could we win a war right now?')
    await page.getByRole('button', { name: 'SEND' }).click()

    await expect(page.getByText(/Could not reach Ollama/i)).toBeVisible()
    await expect(page.getByText(/ECONNREFUSED/i)).toHaveCount(0)

    await page.getByRole('button', { name: 'AI SETUP', exact: true }).click()
    await expect(page.getByText('WHERE SHOULD AI RUN?')).toBeVisible()
  } finally {
    await app.close()
    await backend.stop()
    await fs.rm(userDataDir, { recursive: true, force: true })
  }
})

test('guides an unconfigured Advisor directly to provider settings', async () => {
  const backend = createMockChronicleBackend({
    advisorProvider: 'ollama',
    advisorConfigured: false,
  })
  const backendPort = await backend.start()
  const userDataDir = await fs.mkdtemp(path.join(os.tmpdir(), 'stellaris-provider-setup-e2e-'))
  const app = await launchApp(backendPort, userDataDir)

  try {
    const page = await app.firstWindow()
    await page.waitForLoadState('domcontentloaded')

    await expect(page.getByText('ADVISOR CONNECTION REQUIRED')).toBeVisible()
    await expect(page.getByText(/Ollama is selected but not ready/i)).toBeVisible()

    await page.getByRole('button', { name: 'AI SETUP', exact: true }).click()
    await expect(page.getByText('WHERE SHOULD AI RUN?')).toBeVisible()
  } finally {
    await app.close()
    await backend.stop()
    await fs.rm(userDataDir, { recursive: true, force: true })
  }
})

test('keeps existing Chronicle readable while guiding provider setup', async () => {
  const backend = createMockChronicleBackend({
    advisorProvider: 'lm_studio',
    chronicleConfigured: false,
  })
  const backendPort = await backend.start()
  const userDataDir = await fs.mkdtemp(path.join(os.tmpdir(), 'stellaris-chronicle-key-e2e-'))
  const app = await launchApp(backendPort, userDataDir)

  try {
    const page = await app.firstWindow()
    await page.waitForLoadState('domcontentloaded')
    await page.getByRole('button', { name: /Chronicle/i }).click()

    await expect(page.getByText('Old teaser.')).toBeVisible()
    await expect(
      page.getByText('AI PROVIDER CONNECTION REQUIRED'),
    ).toBeVisible()

    await page.getByRole('button', { name: 'AI SETUP', exact: true }).click()
    await expect(page.getByText('WHERE SHOULD AI RUN?')).toBeVisible()
  } finally {
    await app.close()
    await backend.stop()
    await fs.rm(userDataDir, { recursive: true, force: true })
  }
})

test('keeps cached Chronicle readable when its provider goes offline', async () => {
  const backend = createMockChronicleBackend({
    advisorProvider: 'lm_studio',
  })
  const backendPort = await backend.start()
  const userDataDir = await fs.mkdtemp(path.join(os.tmpdir(), 'stellaris-chronicle-error-e2e-'))
  const app = await launchApp(backendPort, userDataDir)

  try {
    const page = await app.firstWindow()
    await page.waitForLoadState('domcontentloaded')
    await page.getByRole('button', { name: /Chronicle/i }).click()
    await expect(page.getByText('Old teaser.')).toBeVisible()
    await backend.waitForChronicleRequest((request) => request.chapter_only === false)

    backend.setChronicleError({
      status: 503,
      code: 'PROVIDER_UNAVAILABLE',
      error: 'connect ECONNREFUSED 127.0.0.1:1234',
    })
    backend.advanceCampaign()

    await expect(page.getByText(/Could not reach LM Studio/i)).toBeVisible()
    await expect(page.getByText('Old teaser.')).toBeVisible()
    await expect(page.getByText(/ECONNREFUSED/i)).toHaveCount(0)
    await expect(page.getByRole('button', { name: 'AI SETUP', exact: true })).toBeVisible()
  } finally {
    await app.close()
    await backend.stop()
    await fs.rm(userDataDir, { recursive: true, force: true })
  }
})

test('cancels browser sign-in and shows model costs before saving OpenRouter', async () => {
  const backend = createMockChronicleBackend()
  const backendPort = await backend.start()
  const profile = await fs.mkdtemp(path.join(os.tmpdir(), 'stellaris-router-e2e-'))
  const app = await launchApp(backendPort, profile)
  try {
    await app.evaluate(({ shell }) => {
      // Browser approval is covered by the loopback authorization tests.
      shell.openExternal = async () => {}
      const realFetch = globalThis.fetch
      globalThis.fetch = async (url, options) => {
        if (!String(url).startsWith('https://openrouter.ai/api/v1/')) return realFetch(url, options)
        const payload = String(url).includes('/models') ? { data: [
          { id: 'google/gemini-3.1-flash-lite', name: 'Gemini Flash Lite', pricing: { prompt: '0.00000025', completion: '0.0000015' } },
          { id: 'anthropic/claude-sonnet-5', name: 'Claude Sonnet', pricing: { prompt: '0.000002', completion: '0.00001' } },
        ] } : { choices: [{ message: { content: '{"status":"ok"}' } }] }
        return new Response(JSON.stringify(payload), { status: 200 })
      }
    })
    const page = await app.firstWindow()
    await page.getByRole('button', { name: /Config/i }).click()
    await page.getByRole('button', { name: /Online provider/i }).click()
    await page.evaluate(() => window.electronAPI.saveSettings({ deepSeekApiKey: 'preserve-through-cancel' }))
    const beforeCancel = await page.evaluate(() => window.electronAPI.getSettings())
    await page.getByRole('button', { name: 'Connect OpenRouter', exact: true }).click()
    await expect(page.getByText('Finish connecting in your browser, then return here.')).toBeVisible()
    await page.getByRole('button', { name: /^Cancel$/i }).click()
    await expect(page.getByText('Connection cancelled. Your saved setup is unchanged.')).toBeVisible()
    expect(await page.evaluate(() => window.electronAPI.getSettings())).toEqual(beforeCancel)
    // An expired approval cannot replace the working setup. The real model
    // discovery handler must reject the missing handle before making a request.
    await app.evaluate(({ ipcMain }) => {
      ipcMain.removeHandler('advisor-provider:connect-openrouter')
      ipcMain.handle('advisor-provider:connect-openrouter', () => ({ ok: true, credentialId: 'expired' }))
    })
    await page.getByRole('button', { name: 'Connect OpenRouter', exact: true }).click()
    await expect(page.getByRole('alert')).toContainText('Could not complete sign-in')
    await expect(page.getByText(/Account connected/)).toHaveCount(0)
    expect(await page.evaluate(() => window.electronAPI.getSettings())).toEqual(beforeCancel)
    await page.getByText('Use an API key instead', { exact: true }).click()
    await page.getByLabel('OPENROUTER API KEY', { exact: true }).fill('fictional-router-key')
    await expect(page.getByText('Account connected.', { exact: false })).toHaveCount(0)
    await page.getByRole('button', { name: 'Find models', exact: true }).click()
    const model = page.getByLabel('MODEL', { exact: true })
    await expect(model).toHaveValue('stellaris:latest-stable/gemini-flash-lite')
    await expect(page.getByText('Lower-cost model · billed by your provider')).toBeVisible()
    await model.selectOption('anthropic/claude-sonnet-5')
    await expect(page.getByText('Paid model · billed by your provider')).toBeVisible()
    await page.getByRole('button', { name: 'Check and save', exact: true }).click()
    await expect(page.getByText('AI setup saved. Connection verified.')).toBeVisible()
    const settings = await page.evaluate(() => window.electronAPI.getSettings())
    expect(settings.openRouterApiKeySet).toBe(true)
    expect(settings.openRouterApiKey).not.toContain('fictional-router-key')
    await page.getByRole('button', { name: 'Remove saved key', exact: true }).click()
    await expect(page.getByText('Saved key removed.')).toBeVisible()
    expect((await page.evaluate(() => window.electronAPI.getSettings())).openRouterApiKeySet).toBe(false)
    await fs.mkdir(path.resolve(electronDir, '..', 'artifacts', 'ai-setup'), { recursive: true })
    await page.screenshot({ path: path.resolve(electronDir, '..', 'artifacts', 'ai-setup', 'openrouter.png') })
    await page.getByRole('button', { name: /Connect your AI app/ }).click()
    await expect(page.locator('#ai-app-connections')).toBeInViewport()
    await expect(page.locator('#ai-app-connections').getByText(/^Claude Desktop$/i)).toBeVisible()
  } finally {
    await app.close()
    await backend.stop()
    await fs.rm(profile, { recursive: true, force: true })
  }
})

test('latest stable survives reload and resolves new releases without selecting previews', async () => {
  const backend = createMockChronicleBackend()
  const backendPort = await backend.start()
  const profile = await fs.mkdtemp(path.join(os.tmpdir(), 'stellaris-stable-model-e2e-'))
  const app = await launchApp(backendPort, profile)
  try {
    await app.evaluate(() => {
      globalThis.__stableVersion = '5.5'
      const realFetch = globalThis.fetch
      globalThis.fetch = async (url, options) => {
        if (!String(url).startsWith('https://openrouter.ai/api/v1/')) return realFetch(url, options)
        if (String(url).includes('/models')) return Response.json({ data: [
          { id: `anthropic/claude-sonnet-${globalThis.__stableVersion}`, name: `Claude Sonnet ${globalThis.__stableVersion}`, pricing: { prompt: '0.000003', completion: '0.000015' } },
          { id: 'anthropic/claude-sonnet-9-preview', name: 'Claude Sonnet 9 Preview' },
        ] })
        globalThis.__requestedModel = JSON.parse(options.body).model
        return Response.json({ model: globalThis.__requestedModel, choices: [{ message: { content: '{"status":"ok"}' } }] })
      }
    })
    const page = await app.firstWindow()
    await page.evaluate(() => window.electronAPI.saveSettings({ advisorProvider: 'openrouter', advisorModel: '', openRouterApiKey: 'fixture-key' }))
    await page.getByRole('button', { name: /Config/i }).click()
    await page.getByTestId('provider-summary').getByRole('button', { name: /^(Change|Reconnect)$/ }).click()
    await page.getByText('Advanced settings', { exact: true }).click()
    await page.getByRole('button', { name: 'Refresh models', exact: true }).click()
    const selected = page.getByLabel('MODEL', { exact: true })
    await expect(selected).toHaveValue('stellaris:latest-stable/claude-sonnet')
    await expect(page.getByText(/Currently Claude Sonnet 5.5.*pricing can change/)).toBeVisible()
    await page.getByRole('button', { name: 'Check and save', exact: true }).click()
    await expect(page.getByText('AI setup saved. Connection verified.')).toBeVisible()
    expect(await app.evaluate(() => globalThis.__requestedModel)).toBe('anthropic/claude-sonnet-5.5')
    expect((await page.evaluate(() => window.electronAPI.getSettings())).advisorModel).toBe('stellaris:latest-stable/claude-sonnet')
    await app.evaluate(() => { globalThis.__stableVersion = '6' })
    await page.reload()
    await page.getByRole('button', { name: /Config/i }).click()
    await page.getByTestId('provider-summary').getByRole('button', { name: /^(Change|Reconnect)$/ }).click()
    await page.getByText('Advanced settings', { exact: true }).click()
    await page.getByRole('button', { name: 'Refresh models', exact: true }).click()
    await expect(selected).toHaveValue('stellaris:latest-stable/claude-sonnet')
    await expect(page.getByText(/Currently Claude Sonnet 6.*pricing can change/)).toBeVisible()
    await selected.scrollIntoViewIfNeeded()
    const artifacts = path.resolve(electronDir, '..', 'artifacts', 'model-catalog-2026-11-02')
    await fs.mkdir(artifacts, { recursive: true })
    await page.screenshot({ path: path.join(artifacts, 'latest-stable.png') })
    await page.getByRole('button', { name: 'Check and save', exact: true }).click()
    await expect(page.getByText('AI setup saved. Connection verified.')).toBeVisible()
    expect(await app.evaluate(() => globalThis.__requestedModel)).toBe('anthropic/claude-sonnet-6')
  } finally {
    await app.close()
    await backend.stop()
    await fs.rm(profile, { recursive: true, force: true })
  }
})

test('model discovery exposes the full catalog and preserves saved choices across missing entries and failed refreshes', async () => {
  const backend = createMockChronicleBackend()
  const backendPort = await backend.start()
  const profile = await fs.mkdtemp(path.join(os.tmpdir(), 'stellaris-model-catalog-e2e-'))
  const app = await launchApp(backendPort, profile)
  try {
    await app.evaluate(() => {
      globalThis.__catalogMode = 'available'
      globalThis.__requestedModel = null
      const realFetch = globalThis.fetch
      globalThis.fetch = async (url, options) => {
        if (!String(url).startsWith('https://openrouter.ai/api/v1/')) return realFetch(url, options)
        if (String(url).includes('/models')) {
          if (globalThis.__catalogMode === 'failed') return Response.json({ error: { message: 'Catalog temporarily unavailable' } }, { status: 503 })
          if (globalThis.__catalogMode === 'empty') return Response.json({ data: [] })
          return Response.json({ data: [
            { id: 'anthropic/claude-sonnet-5.5', name: 'Claude Sonnet 5.5' },
            { id: 'google/gemini-3.1-flash-lite', name: 'Gemini Flash Lite' },
            ...Array.from({ length: 210 }, (_, i) => ({ id: `provider/model-${i}`, name: `Available model ${i}` })),
            { id: 'provider/new-option', name: 'New available option' },
          ] })
        }
        globalThis.__requestedModel = JSON.parse(options.body).model
        return Response.json({ model: 'provider/resolved-snapshot', choices: [{ message: { content: '{"status":"ok"}' } }] })
      }
    })
    const page = await app.firstWindow()
    await page.evaluate(() => window.electronAPI.saveSettings({ advisorProvider: 'openrouter', advisorModel: 'anthropic/claude-sonnet-5', openRouterApiKey: 'fixture-key' }))
    await page.getByRole('button', { name: /Config/i }).click()
    await page.getByTestId('provider-summary').getByRole('button', { name: /^(Change|Reconnect)$/ }).click()
    await page.getByText('Advanced settings', { exact: true }).click()
    await page.getByRole('button', { name: 'Refresh models', exact: true }).click()
    const selected = page.getByLabel('MODEL', { exact: true })
    const notListed = page.getByText(/This model was not returned by the latest catalog/)
    await expect(selected).toHaveValue('anthropic/claude-sonnet-5')
    await expect(notListed).toBeVisible()
    await expect(selected.locator('option[value="provider/model-0"]')).toHaveCount(1)
    await selected.scrollIntoViewIfNeeded()
    const artifacts = path.resolve(electronDir, '..', 'artifacts', 'model-catalog-2026-11-02')
    await fs.mkdir(artifacts, { recursive: true })
    await page.screenshot({ path: path.join(artifacts, 'settings-catalog.png') })
    const search = page.getByLabel('SEARCH MODELS')
    await search.fill('New available')
    await expect(selected.locator('option[value="provider/new-option"]')).toHaveCount(1)
    await expect(selected).toHaveValue('anthropic/claude-sonnet-5')
    await page.getByRole('button', { name: 'SHOW RECOMMENDED', exact: true }).click()
    await expect(selected.locator('option[value="provider/model-0"]')).toHaveCount(0)
    await expect(selected.locator('option[value="stellaris:latest-stable/claude-sonnet"]')).toHaveCount(1)
    await page.getByRole('button', { name: 'SHOW ALL MODELS', exact: true }).click()

    await app.evaluate(() => { globalThis.__catalogMode = 'failed' })
    await page.getByRole('button', { name: 'Refresh models', exact: true }).click()
    await expect(page.getByText(/Could not refresh the catalog. Your model selection is unchanged/)).toBeVisible()
    await expect(notListed).toHaveCount(0)
    await expect(selected).toHaveValue('anthropic/claude-sonnet-5')

    await app.evaluate(() => { globalThis.__catalogMode = 'empty' })
    await page.getByRole('button', { name: 'Refresh models', exact: true }).click()
    await expect(notListed).toBeVisible()
    await expect(selected).toHaveValue('anthropic/claude-sonnet-5')
    await page.getByRole('button', { name: 'Check and save', exact: true }).click()
    await expect(page.getByText('AI setup saved. Connection verified.')).toBeVisible()
    expect(await app.evaluate(() => globalThis.__requestedModel)).toBe('anthropic/claude-sonnet-5')
    expect((await page.evaluate(() => window.electronAPI.getSettings())).advisorModel).toBe('anthropic/claude-sonnet-5')
  } finally {
    await app.close()
    await backend.stop()
    await fs.rm(profile, { recursive: true, force: true })
  }
})

test('configures DeepSeek in Settings, persists across reload, and shows zh-Hans 402 billing errors', async () => {
  const backend = createMockChronicleBackend()
  const backendPort = await backend.start()
  const profile = await fs.mkdtemp(path.join(os.tmpdir(), 'stellaris-deepseek-e2e-'))
  let app = await launchApp(backendPort, profile)

  const installDeepSeekMock = async (electronApp, initialMode = 'ok') => {
    await electronApp.evaluate((_electron, mode) => {
      globalThis.__deepSeekMode = mode
      globalThis.__deepSeekRequests = []
      const realFetch = globalThis.fetch
      globalThis.fetch = async (url, options = {}) => {
        const href = String(url)
        if (!href.startsWith('https://api.deepseek.com/')) return realFetch(url, options)
        const headers = options.headers || {}
        const auth = typeof headers.get === 'function'
          ? headers.get('authorization')
          : headers.Authorization || headers.authorization || ''
        if (href.endsWith('/models')) {
          globalThis.__deepSeekRequests.push({ url: href, auth })
          return Response.json({
            data: [
              { id: 'deepseek-flash' },
              { id: 'deepseek-v4-pro' },
            ],
          })
        }
        const body = JSON.parse(options.body)
        globalThis.__deepSeekRequests.push({ url: href, auth, body })
        if (globalThis.__deepSeekMode === 'billing') {
          return Response.json(
            { error: { message: 'Insufficient Balance' } },
            { status: 402 },
          )
        }
        return Response.json({
          model: body.model,
          choices: [{ message: { content: '{"status":"ok"}' }, finish_reason: 'stop' }],
        })
      }
    }, initialMode)
  }

  try {
    await installDeepSeekMock(app, 'ok')
    const page = await app.firstWindow()
    await page.waitForLoadState('domcontentloaded')
    await page.getByRole('button', { name: /Config/i }).click()
    await page.getByRole('button', { name: /Online provider/i }).click()

    const providerSelect = page.getByLabel('PROVIDER')
    await expect(providerSelect).toHaveValue('openrouter')
    await providerSelect.selectOption('deepseek')
    await expect(page.getByRole('link', { name: 'Get DeepSeek API key' })).toHaveAttribute(
      'href',
      'https://platform.deepseek.com/api_keys',
    )
    await expect(page.getByRole('link', { name: 'Manage usage and billing' })).toHaveAttribute(
      'href',
      'https://platform.deepseek.com/top_up',
    )

    await page.getByLabel('DEEPSEEK API KEY', { exact: true }).fill('sk-deepseek-fixture')
    await page.getByRole('button', { name: 'Find models', exact: true }).click()

    const modelSelect = page.getByLabel('MODEL', { exact: true })
    await expect(modelSelect).toHaveValue('deepseek-flash')
    await page.getByRole('button', { name: 'Check and save', exact: true }).click()
    await expect(page.getByText('AI setup saved. Connection verified.')).toBeVisible()

    const requests = await app.evaluate(() => globalThis.__deepSeekRequests)
    const probe = requests.find((req) => req.url.endsWith('/chat/completions'))
    expect(probe).toBeTruthy()
    expect(probe.url).toBe('https://api.deepseek.com/chat/completions')
    expect(probe.auth).toBe('Bearer sk-deepseek-fixture')
    expect(probe.body.model).toBe('deepseek-flash')
    expect(probe.body.response_format).toEqual({ type: 'json_object' })
    expect(probe.body.reasoning_effort).toBe('none')
    expect(probe.body.max_tokens).toBe(2048)

    const saved = await page.evaluate(() => window.electronAPI.getSettings())
    expect(saved.advisorProvider).toBe('deepseek')
    expect(saved.advisorModel).toBe('deepseek-flash')
    expect(saved.deepSeekApiKeySet).toBe(true)
    expect(saved.deepSeekApiKey).not.toContain('sk-deepseek-fixture')

    await app.close()
    app = await launchApp(backendPort, profile)
    await installDeepSeekMock(app, 'billing')
    const reloadedPage = await app.firstWindow()
    await reloadedPage.waitForLoadState('domcontentloaded')
    await reloadedPage.getByRole('button', { name: /Config/i }).click()
    await reloadedPage.getByTestId('provider-summary').getByRole('button', { name: /^(Change|Reconnect)$/ }).click()
    await expect(reloadedPage.getByLabel('PROVIDER')).toHaveValue('deepseek')
    await expect(reloadedPage.getByLabel('MODEL', { exact: true })).toHaveValue('deepseek-flash')
    const sessionOnlyStorage = await reloadedPage.getByText(/cannot securely save API keys right now/i).isVisible()
    // The stored key comes back masked: its first and last four characters.
    await expect(reloadedPage.getByLabel('DEEPSEEK API KEY', { exact: true })).toHaveValue(
      sessionOnlyStorage ? '' : 'sk-d...ture',
    )

    await reloadedPage.evaluate(() => window.electronAPI.saveSettings({ language: 'zh-Hans' }))
    await reloadedPage.reload()
    await reloadedPage.waitForLoadState('domcontentloaded')
    // Anchor the provider groups at the start of the name: Gemini's model buttons
    // ("将 Gemini 首选模型设为 …") also contain the group's name and can be on screen.
    const startsWith = (text) => new RegExp(`^${text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}`)
    await reloadedPage.getByRole('button', { name: new RegExp(zhHans.app.tabs.settings) }).click()
    await reloadedPage.getByTestId('provider-summary').getByRole('button').click()
    await reloadedPage.getByRole('button', { name: startsWith(zhHans.settings.advisor.providerGroups.gemini) }).click()
    await reloadedPage.getByRole('button', { name: startsWith(zhHans.settings.advisor.providerGroups.other) }).click()
    await expect(reloadedPage.getByLabel(zhHans.settings.advisor.otherProviderLabel)).toHaveValue('deepseek')

    await reloadedPage.getByLabel(zhHans.settings.aiSetup.deepseekKey, { exact: true }).fill('sk-deepseek-billing')
    await reloadedPage.getByRole('button', { name: zhHans.settings.aiSetup.findModels, exact: true }).click()
    await expect(reloadedPage.getByLabel(zhHans.settings.advisor.modelLabel, { exact: true })).toHaveValue('deepseek-flash')
    await reloadedPage.getByRole('button', { name: zhHans.settings.aiSetup.checkSave, exact: true }).click()
    await expect(reloadedPage.getByRole('alert')).toContainText(
      zhHans.chat.errors.providerBillingFailed.replace('{{provider}}', 'DeepSeek'),
    )
  } finally {
    await app?.close()
    await backend.stop()
    await fs.rm(profile, { recursive: true, force: true })
  }
})

test('Config verifies only the selected provider and preserves saved keys across a restart', async () => {
  const backend = createMockChronicleBackend()
  const port = await backend.start()
  const profile = await fs.mkdtemp(path.join(os.tmpdir(), 'provider-switch-'))
  let app
  async function start() {
    app = await launchApp(port, profile)
    await app.evaluate(({ safeStorage }) => {
      // Use the real settings file with a deterministic test-only storage backend.
      safeStorage.isAsyncEncryptionAvailable = async () => true
      safeStorage.getSelectedStorageBackend = () => 'gnome_libsecret'
      safeStorage.encryptStringAsync = async value => Buffer.from('fixture:' + value)
      safeStorage.decryptStringAsync = async bytes => ({ result: bytes.toString().slice('fixture:'.length), shouldReEncrypt: false })
      globalThis.probes = []
      const original = globalThis.fetch
      globalThis.fetch = async (url, options) => {
        const host = new URL(url).hostname
        if (host === 'api.deepseek.com') {
          globalThis.probes.push([host, options.headers.Authorization])
          if (String(url).endsWith('/models')) return Response.json({ data: [{ id: 'deepseek-flash' }] })
          return Response.json({ choices: [{ message: { content: '{"status":"ok"}' } }] })
        }
        if (host === 'generativelanguage.googleapis.com') {
          globalThis.probes.push([host, options.headers['x-goog-api-key']])
          if (String(url).includes(':generateContent')) {
            return Response.json({ candidates: [{ content: { parts: [{ text: '{"status":"ok"}' }] } }] })
          }
          return Response.json({ models: [{ name: 'models/gemini-3.1-flash-lite', supportedGenerationMethods: ['generateContent'] }] })
        }
        return original(url, options)
      }
    })
    return app.firstWindow()
  }
  try {
    let page = await start()
    await page.evaluate(() => window.electronAPI.saveSettings({ googleApiKey: 'fixture-original-gemini' }))
    await page.getByRole('button', { name: /Config/i }).click()
    await page.getByTestId('provider-summary').getByRole('button', { name: /^(Change|Reconnect)$/ }).click()
    const key = page.getByLabel('GEMINI KEY', { exact: true })
    await expect(key).toHaveValue('fixt...mini')
    await key.fill('unverified-draft')
    await page.getByRole('button', { name: /Online provider/i }).click()
    await page.getByLabel('PROVIDER').selectOption('deepseek')
    await page.getByLabel('DEEPSEEK API KEY', { exact: true }).fill('fixture-deepseek')
    await page.getByRole('button', { name: 'Find models' }).click()
    await page.getByRole('button', { name: 'Check and save' }).click()
    await expect(page.getByText('AI setup saved. Connection verified.')).toBeVisible()
    const probes = await app.evaluate(() => globalThis.probes)
    expect(probes.length).toBeGreaterThanOrEqual(2)
    for (const probe of probes) expect(probe).toEqual(['api.deepseek.com', 'Bearer fixture-deepseek'])
    await page.locator('button[aria-controls="page-chat"]').click()
    await page.locator('button[aria-controls="page-settings"]').click()
    await expect(page.getByTestId('provider-summary')).toContainText('DeepSeek')
    await expect(page.getByTestId('ai-setup-form')).toHaveCount(0)
    await app.close()
    page = await start()
    await page.getByRole('button', { name: /Config/i }).click()
    await page.getByTestId('provider-summary').getByRole('button', { name: /^(Change|Reconnect)$/ }).click()
    await page.getByRole('button', { name: /Gemini.*API key/i }).click()
    await expect(page.getByLabel('GEMINI KEY', { exact: true })).toHaveValue('fixt...mini')
    await page.getByRole('button', { name: 'Check and save' }).click()
    await expect(page.getByText('AI setup saved. Connection verified.')).toBeVisible()
    const gemini = await app.evaluate(() => globalThis.probes)
    expect(gemini.length).toBeGreaterThan(0)
    for (const probe of gemini) expect(probe).toEqual(['generativelanguage.googleapis.com', 'fixture-original-gemini'])
    expect(await page.evaluate(() => window.electronAPI.getSettings())).toMatchObject({
      advisorProvider: 'gemini', deepSeekApiKeySet: true,
    })
  } finally {
    await app?.close()
    await backend.stop()
    await fs.rm(profile, { recursive: true, force: true })
  }
})

test('Config free setup fails closed, asks before Advisor-only use and never repeats a check on confirmation', async () => {
  const backend = createMockChronicleBackend()
  const port = await backend.start()
  const profile = await fs.mkdtemp(path.join(os.tmpdir(), 'provider-free-'))
  const app = await launchApp(port, profile)
  try {
    await app.evaluate(({ ipcMain }) => {
      let count = 0
      globalThis.checks = []
      ipcMain.removeHandler('advisor-provider:list-models')
      ipcMain.removeHandler('advisor-provider:test-model')
      ipcMain.handle('advisor-provider:list-models', () => {
        const model = { id: 'text:free', name: 'Free text', contextLength: 32768, outputModalities: ['text'],
          pricing: { inputPerMillion: 0, outputPerMillion: 0 } }
        return { ok: true, suggestedModel: 'paid', models: [
          { ...model, id: 'paid', recommended: true },
          { ...model, id: 'unknown:free', pricing: undefined },
          ...(count++ ? [model] : []),
        ] }
      })
      ipcMain.handle('advisor-provider:test-model', (_, { model }) => {
        globalThis.checks.push(model)
        return { ok: true, advisorReady: true, chronicleReady: model === 'paid' }
      })
    })
    const page = await app.firstWindow()
    const settings = () => page.evaluate(() => window.electronAPI.getSettings())
    const original = await settings()
    await page.getByRole('button', { name: /Config/i }).click()
    await page.getByRole('button', { name: /Online provider/i }).click()
    await page.getByText('Use an API key instead', { exact: true }).click()
    await page.getByLabel('OPENROUTER API KEY').fill('fixture-free')
    await page.getByRole('button', { name: 'Try a free model with OpenRouter' }).click()
    await expect(page.getByRole('alert')).toContainText('No free text model')
    expect(await app.evaluate(() => globalThis.checks)).toEqual([])
    await page.getByRole('button', { name: 'Find models' }).click()
    await expect(page.getByLabel('MODEL', { exact: true })).toHaveValue('text:free')
    const check = page.getByRole('button', { name: 'Check and save' })
    await check.click()
    await expect(page.getByText('Advisor ready, Chronicle limited')).toBeVisible()
    await page.getByRole('button', { name: 'Cancel', exact: true }).click()
    expect(await settings()).toEqual(original)
    await check.click()
    await page.getByRole('button', { name: 'Use for Advisor only' }).click()
    await expect(page.getByText(/Saved for Advisor/)).toBeVisible()
    expect(await settings()).toMatchObject({ advisorProvider: 'openrouter', advisorModel: 'text:free', chronicleRefreshMode: 'manual' })
    expect(await app.evaluate(() => globalThis.checks)).toEqual(['text:free', 'text:free'])
    await page.getByRole('button', { name: /Choose your own model/ }).click()
    await page.getByRole('button', { name: 'Find models' }).click()
    const model = page.getByLabel('MODEL', { exact: true })
    await model.selectOption('paid')
    await check.click()
    const resume = page.getByRole('button', { name: /Resume automatic updates/ })
    await expect(resume).toBeVisible()
    expect((await settings()).chronicleRefreshMode).toBe('manual')
    await resume.click()
    await expect.poll(async () => (await settings()).chronicleRefreshMode).toBe(original.chronicleRefreshMode)
    await expect(resume).toHaveCount(0)
    await page.evaluate(() => window.electronAPI.saveSettings({ chronicleRefreshMode: 'manual' }))
    await model.selectOption('text:free')
    await check.click()
    await page.getByRole('button', { name: 'Use for Advisor only' }).click()
    await expect(page.getByText(/Saved for Advisor/)).toBeVisible()
    await model.selectOption('paid')
    await check.click()
    await expect(page.getByText('AI setup saved. Connection verified.')).toBeVisible()
    await expect(resume).toHaveCount(0)
    expect((await settings()).chronicleRefreshMode).toBe('manual')
  } finally {
    await app.close()
    await backend.stop()
    await fs.rm(profile, { recursive: true, force: true })
  }
})

test('a verified keyless custom server keeps the previous key isolated and removable after restart', async () => {
  const backend = createMockChronicleBackend({ advisorProvider: 'custom' })
  const port = await backend.start()
  const a = await startProviderServer()
  const b = await startProviderServer()
  const profile = await fs.mkdtemp(path.join(os.tmpdir(), 'custom-key-'))
  let app
  async function start() {
    app = await launchApp(port, profile)
    await app.evaluate(({ safeStorage }) => {
      safeStorage.isAsyncEncryptionAvailable = async () => true
      safeStorage.getSelectedStorageBackend = () => 'gnome_libsecret'
      safeStorage.encryptStringAsync = async value => Buffer.from('fixture:' + value)
      safeStorage.decryptStringAsync = async bytes => ({ result: bytes.toString().slice('fixture:'.length), shouldReEncrypt: false })
    })
    return app.firstWindow()
  }
  try {
    let page = await start()
    await page.getByRole('button', { name: /Config/i }).click()
    await page.getByRole('button', { name: /Online provider/i }).click()
    await page.getByLabel('PROVIDER').selectOption('custom')
    const url = page.getByPlaceholder('https://provider.example/v1')
    const check = page.getByRole('button', { name: 'Check and save' })
    const verified = page.getByText('AI setup saved. Connection verified.')
    await url.fill(`http://127.0.0.1:${a.port}/v1`)
    await page.getByLabel('API KEY', { exact: true }).fill('fixture-key-A')
    await page.getByRole('button', { name: 'Find models', exact: true }).click()
    await page.getByLabel('MODEL', { exact: true }).selectOption('local/strategist-large')
    await check.click()
    await expect(verified).toBeVisible()
    expect(a.getLastAuthorization()).toBe('Bearer fixture-key-A')
    await url.fill(`http://127.0.0.1:${b.port}/v1`)
    await expect(page.getByLabel('API KEY', { exact: true })).toHaveValue('')
    await check.click()
    await expect(verified).toBeVisible()
    expect(b.authorizations.length).toBeGreaterThan(0)
    expect(b.authorizations.every(header => header === '')).toBe(true)
    await app.close()
    page = await start()
    await page.getByRole('button', { name: /Config/i }).click()
    const summary = page.getByTestId('provider-summary')
    await expect(summary.or(page.getByLabel('PROVIDER', { exact: true }))).toBeVisible()
    if (await summary.isVisible()) {
      await expect(summary).toContainText('Configured')
      await summary.getByRole('button', { name: 'Change' }).click()
    }
    await expect(page.getByText(/saved key belongs to a different server/i)).toBeVisible()
    await page.getByRole('button', { name: 'Remove saved key' }).click()
    await expect(page.getByText('Saved key removed.')).toBeVisible()
    await expect(page.getByRole('button', { name: 'Remove saved key' })).toHaveCount(0)
    await app.close()
    page = await start()
    expect(await page.evaluate(() => window.electronAPI.getSettings())).toMatchObject({
      advisorProvider: 'custom', advisorBaseUrl: `http://127.0.0.1:${b.port}/v1`,
      customProviderApiKey: '', customProviderApiKeySet: false, customApiKeyDetached: false,
      customApiKeyNeedsReentry: false,
    })
    const persisted = JSON.parse(await fs.readFile(path.join(profile, 'settings.json'), 'utf8'))
    expect(persisted.secrets?.['custom-provider-api-key']).toBeFalsy()
  } finally {
    await app?.close()
    await Promise.all([backend.stop(), a.stop(), b.stop()])
    await fs.rm(profile, { recursive: true, force: true })
  }
})
