const { test, expect, _electron: electron } = require('@playwright/test')
const { start } = require('../../scripts/steam-trial/server.cjs')
const { firstLoadedWindow, getElectronLaunchArgs } = require('./helpers/electronLaunch')
const fs = require('node:fs/promises')
const os = require('node:os')
const path = require('node:path')

test('isolated browser trial requires approval, streams dummy updates and forgets pairing on reload', async () => {
  const trial = await start({ interval: 500 })
  const profile = await fs.mkdtemp(path.join(os.tmpdir(), 'steam-trial-'))
  let app
  try {
    app = await electron.launch({ args: getElectronLaunchArgs(require.resolve('./helpers/foreground.cjs')),
      env: { ...process.env, FIXTURE_PROFILE: profile } })
    const page = await firstLoadedWindow(app)
    const payloads = []
    page.on('request', req => { if (req.method() === 'POST') payloads.push(req.postData()) })
    await page.goto(trial.origin)
    await page.locator('button').click()
    const status = page.getByRole('status')
    await expect(status).toContainText(/\d{6}/)
    expect(trial.approve((await status.textContent()).match(/\d{6}/)[0])).toBe(true)
    const field = page.locator('textarea')
    await field.fill('TEST')
    await field.press('Enter')
    await expect(page.locator('article')).toContainText('Update 1')
    await expect(page.locator('article')).toContainText('Update 3')
    expect(payloads.length).toBeGreaterThan(2)
    expect(payloads.every(body => !body)).toBe(true)
    expect(await page.evaluate(() => [localStorage.length, sessionStorage.length, document.cookie])).toEqual([0, 0, ''])
    await page.reload()
    await expect(page.locator('button')).toHaveText('Pair this tab')
    await expect(page.locator('textarea')).toHaveCount(0)
  } finally {
    trial.close()
    await app?.close()
    await fs.rm(profile, { recursive: true, force: true, maxRetries: 4 })
  }
})
