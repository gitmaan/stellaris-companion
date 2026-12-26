const fs = require('node:fs/promises')
const os = require('node:os')
const path = require('node:path')
const { test, expect, _electron: electron } = require('@playwright/test')
const { firstLoadedWindow, getElectronLaunchArgs } = require('./helpers/electronLaunch')

const CUSTOM = { advisorProvider: 'custom', advisorBaseUrl: 'http://127.0.0.1:9/v1', customProviderApiKey: 'fixture-key-123456' }

let profile, app, page
const entries = async () => (await fs.readFile(path.join(profile, 'backend.log'), 'utf8')).trim().split('\n').map(line => JSON.parse(line))
const starts = async () => (await entries()).flatMap(entry => entry.start || [])
const applied = async () => (await entries()).flatMap(entry => entry.apply || [])
const save = values => page.evaluate(settings => window.electronAPI.saveSettings(settings), values)
const activeModel = async () => {
  const health = await page.evaluate(() => window.electronAPI.backend.health())
  return health.ok ? health.data.advisor_model : null
}
const expectModel = model => expect.poll(activeModel, { timeout: 15_000 }).toBe(model)

test.beforeEach(async () => {
  profile = await fs.mkdtemp(path.join(os.tmpdir(), 'stellaris-settings-'))
  const env = {
    ...process.env, NODE_ENV: 'test', E2E: '1', E2E_ONBOARDING_COMPLETE: '1', E2E_BACKEND_CONFIGURED: '1',
    E2E_FAKE_SECURE_STORAGE: '1', E2E_USER_DATA_DIR: profile, E2E_FAKE_BACKEND_LOG: path.join(profile, 'backend.log'),
  }
  for (const key of Object.keys(env)) if (/^(STELLARIS_|GOOGLE_API_KEY$|E2E_SKIP_BACKEND)/.test(key)) delete env[key]
  app = await electron.launch({
    args: ['--require', path.resolve(__dirname, 'helpers', 'fakeBackend.js'), ...getElectronLaunchArgs(path.resolve(__dirname, '..', 'main.js'))],
    env,
  })
  page = await firstLoadedWindow(app)
  await expect.poll(activeModel).not.toBeNull()
  await save({ ...CUSTOM, advisorModel: 'first' })
  await expectModel('first')
  await expect.poll(async () => (await starts()).length).toBe(2)
})

test.afterEach(async () => {
  await app?.close().catch(() => {})
  await fs.rm(profile, { recursive: true, force: true })
})

test('a changed model and an unchanged save keep the backend running', async () => {
  await save({ advisorProvider: 'custom', advisorBaseUrl: CUSTOM.advisorBaseUrl, advisorModel: 'second' })
  // The save only returns once the next question uses the new model.
  expect(await activeModel()).toBe('second')
  await save({ advisorProvider: 'custom', advisorBaseUrl: CUSTOM.advisorBaseUrl, advisorModel: 'second' })
  await save({ playerName: '' })
  await save({ modelRoutingMode: 'conserve' })
  await Promise.all([save({ advisorModel: 'third' }), save({ advisorModel: 'fourth' })])
  await expectModel('fourth')
  expect(await starts()).toHaveLength(2)
  expect((await applied()).at(-1)).toEqual({ model: 'fourth', model_routing_mode: 'conserve' })
  expect(JSON.stringify(await applied())).not.toContain(CUSTOM.customProviderApiKey)

  // A later start reads the same settings from disk.
  await page.evaluate(() => window.electronAPI.backend.restart())
  expect((await starts()).at(-1)).toMatchObject({ model: 'fourth', mode: 'conserve', key: CUSTOM.customProviderApiKey })
})

for (const [name, change, expected] of [
  ['key', { customProviderApiKey: 'fixture-key-654321' }, { key: 'fixture-key-654321' }],
  ['server', { advisorBaseUrl: 'http://127.0.0.1:10/v1' }, { url: 'http://127.0.0.1:10/v1' }],
  ['provider', { advisorProvider: 'ollama', advisorBaseUrl: '' }, { provider: 'ollama' }],
  ['player', { playerName: 'Fixture' }, { player: 'Fixture' }],
  ['save folder', { saveDir: '' }, { model: 'first' }],
]) {
  test(`choosing a ${name} restarts the backend`, async () => {
    await save(change)
    await expect.poll(async () => (await starts()).length).toBe(3)
    expect((await starts()).at(-1)).toMatchObject(expected)
    expect(await applied()).toEqual([])
  })
}

for (const fault of ['fail', 'hang', 'crash']) {
  test(`a ${fault} while the model changes restarts the backend with it`, async () => {
    await save({ advisorModel: `${fault}-model` })
    await expect.poll(async () => (await starts()).at(-1).model, { timeout: 15_000 }).toBe(`${fault}-model`)
    await expectModel(`${fault}-model`)
    expect(await starts()).toHaveLength(3)
  })
}

test('saves during a restart and a hang end with the latest model', async () => {
  await save({ customProviderApiKey: 'fixture-key-654321' })
  await save({ advisorModel: 'second' })
  await expectModel('second')
  await Promise.all([save({ advisorModel: 'hang' }), page.waitForTimeout(300).then(() => save({ advisorModel: 'last' }))])
  await expectModel('last')
  expect((await applied()).at(-1).model).toBe('last')
})
