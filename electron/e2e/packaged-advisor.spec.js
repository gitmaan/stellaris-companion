const fs = require('node:fs/promises')
const http = require('node:http')
const os = require('node:os')
const path = require('node:path')
const { execFileSync } = require('node:child_process')
const { test, expect, _electron: electron } = require('@playwright/test')
const { firstLoadedWindow, getElectronLaunchOptions, assertPackagedApp } = require('./helpers/electronLaunch')

function writeCampaign(file) {
  const python = process.env.PYTHON_BIN || (process.platform === 'win32' ? 'python' : 'python3')
  execFileSync(python, ['-c', `
import sys, zipfile
with zipfile.ZipFile(sys.argv[1], 'w', zipfile.ZIP_DEFLATED) as archive:
    archive.writestr('meta', """name="Aurora Union"
date="2205.01.01"
version="Pegasus v4.4.6"
required_dlcs={}
""")
    archive.writestr('gamestate', """date="2205.01.01"
version="Pegasus v4.4.6"
player={ { name="Synthetic Commander" country=0 } }
country={
  0={ name="Aurora Union" type=default capital=0
      government={ authority=auth_democratic civics={} }
      owned_planets={} modules={ standard_economy_module={ resources={ energy=300 minerals=100 trade=100 } } }
      budget={current_month={income={ planet_jobs={ energy=200 alloys=40 } }
                             expenses={ ships={ energy=260 alloys=15 } }}}
  }
}
""")
`, file])
}

test('packaged Advisor connects, briefs a synthetic campaign once and remembers it after restart', async ({}, testInfo) => {
  test.skip(!process.env.E2E_EXECUTABLE_PATH, 'Requires a packaged desktop app')
  test.setTimeout(120_000)
  const profile = await fs.mkdtemp(path.join(os.tmpdir(), 'stellaris-packaged-advisor-'))
  const saves = path.join(profile, 'saves')
  const requests = []
  const answer = 'Aurora Union spends 60 more energy than it earns each month.'
  const server = http.createServer(async (req, res) => {
    if (req.method !== 'POST' || req.url !== '/v1/chat/completions') return res.writeHead(404).end()
    let raw = ''
    for await (const chunk of req) raw += chunk
    const body = JSON.parse(raw)
    requests.push(body)
    if (!body.stream) {
      res.writeHead(200, { 'Content-Type': 'application/json' })
      return res.end(JSON.stringify({ choices: [{ message: { content: '{"status":"ok"}' }, finish_reason: 'stop' }] }))
    }
    res.writeHead(200, { 'Content-Type': 'text/event-stream' })
    const chunk = { choices: [{ delta: { content: '**' + answer + '**' }, finish_reason: 'stop' }] }
    res.end(`data: ${JSON.stringify(chunk)}\n\ndata: [DONE]\n\n`)
  })
  let app
  async function launch() {
    const env = { ...process.env, NODE_ENV: 'test', E2E: '1', E2E_SHOW_WINDOWS: '1', E2E_USER_DATA_DIR: profile,
      E2E_SAVE_DIR: saves, E2E_HEALTH_CHECK_INTERVAL_MS: '200', HOME: profile, USERPROFILE: profile }
    for (const key of Object.keys(env)) {
      if (/^(STELLARIS_|GOOGLE_|GEMINI_|OPENAI_|PARSER_BINARY$|E2E_(SKIP_BACKEND_AUTOSTART|BACKEND_CONFIGURED|ONBOARDING_COMPLETE|CHATGPT_MOCK))/.test(key)) delete env[key]
    }
    app = await electron.launch({ ...getElectronLaunchOptions(), env })
    await assertPackagedApp(app)
    expect(await app.evaluate(({ app }) => app.getPath('userData'))).toBe(profile)
    const page = await firstLoadedWindow(app)
    await expect.poll(async () => (await page.evaluate(() => window.electronAPI.backend.health()))?.data?.status,
      { timeout: 45000 }).toBe('ok')
    return page
  }
  try {
    await fs.mkdir(saves)
    writeCampaign(path.join(saves, 'synthetic.sav'))
    await fs.writeFile(path.join(profile, 'settings.json'), JSON.stringify({ language: 'en', chronicleRefreshMode: 'manual' }))
    await new Promise(resolve => server.listen(0, '127.0.0.1', resolve))
    const baseUrl = `http://127.0.0.1:${server.address().port}/v1`
    const model = 'fixture-model'
    const page = await launch()
    await page.getByRole('button', { name: 'Custom endpoint', exact: true }).click()
    await page.getByLabel('Server URL').fill(baseUrl)
    await page.getByLabel('Model', { exact: true }).fill(model)
    await page.getByRole('button', { name: 'Connect', exact: true }).click()
    await page.getByRole('button', { name: 'Open Companion' }).click()
    const briefing = page.getByRole('button', { name: 'Get my first briefing' })
    await expect(briefing).toContainText('Aurora Union', { timeout: 30000 })
    expect(requests).toHaveLength(1)
    expect(requests[0]).toMatchObject({ model, stream: false })
    expect(JSON.stringify(requests[0])).not.toContain('Aurora Union')
    await briefing.click()
    await expect(page.locator('.markdown-content')).toContainText(answer, { timeout: 30000 })
    expect(requests).toHaveLength(2)
    expect(requests[1]).toMatchObject({ stream: true, model })
    const prompt = requests[1].messages.map(message => message.content).join('\n')
    expect(prompt).toContain('Aurora Union')
    expect(prompt).toMatch(/"energy_net":\s*-60\b/)
    expect(prompt).toMatch(/"stockpiles":\s*\{[^}]*"energy":\s*300\b/)
    expect(prompt).toMatch(/"top_expenses":\s*\[\s*\{[^}]*"source":\s*"ships"[^}]*"amount":\s*260\b/)
    expect(prompt).toContain('Largest recorded expense: ships (260')
    expect(prompt).toMatch(/"months_at_current_rate":\s*5\b/)
    expect(prompt).toContain('Rank three priorities')
    expect(prompt).toContain('Energy deficit')
    await expect(page.getByTestId('resource-estimate')).toBeVisible()
    await expect(page.getByTestId('resource-estimate')).toContainText('300 ÷ 60')
    await expect(page.getByTestId('resource-estimate')).toContainText('5 months')
    await page.screenshot({ path: testInfo.outputPath('first-briefing.png') })
    const opened = app.waitForEvent('window')
    await page.evaluate(async () => {
      await window.electronAPI.compact.preference(true)
      await window.electronAPI.compact.preview()
    })
    const panel = await opened
    await expect(panel.locator('article strong')).toHaveText(answer)
    await expect(panel.getByTestId('resource-estimate')).toHaveText(await page.getByTestId('resource-estimate').innerText())
    await expect(panel.getByTestId('resource-estimate')).toBeInViewport()
    await expect(panel.locator('textarea')).toBeFocused()
    await panel.screenshot({ path: testInfo.outputPath('compact.png') })
    await panel.locator('textarea').fill('Check the next month')
    await panel.getByRole('button', { name: 'Open full chat' }).click()
    await expect(page.locator('#page-chat textarea')).toHaveValue('Check the next month')
    expect(requests).toHaveLength(2)
    await app.close()
    app = undefined
    const reopened = await launch()
    await expect(reopened.locator('.markdown-content')).toContainText(answer, { timeout: 30000 })
    expect(await reopened.evaluate(() => window.electronAPI.compact.preference())).toBe(true)
    await expect(reopened.getByTestId('resource-estimate')).toBeVisible()
    await expect(reopened.getByTestId('resource-estimate')).toContainText('5 months')
    expect(await reopened.evaluate(() => window.electronAPI.getSettings())).toMatchObject({
      advisorProvider: 'custom', advisorModel: model, advisorBaseUrl: baseUrl, saveDir: saves,
    })
    expect(requests).toHaveLength(2)
    const nextWindow = app.waitForEvent('window')
    await reopened.evaluate(() => window.electronAPI.compact.preview())
    const second = await nextWindow
    const field = second.locator('textarea')
    await expect(field).toHaveValue('')
    await field.fill('What about the next month?')
    await field.press('Enter')
    await expect(second.locator('article h2')).toHaveText('What about the next month?')
    await expect(second.locator('article')).toContainText(answer, { timeout: 30000 })
    await expect(reopened.locator('.markdown-content')).toHaveCount(2)
    expect(requests).toHaveLength(3)
  } finally {
    await app?.close().catch(() => {})
    server.closeAllConnections()
    server.close()
    await fs.rm(profile, { recursive: true, force: true, maxRetries: 5 })
  }
})
