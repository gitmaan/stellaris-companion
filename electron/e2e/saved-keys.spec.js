const fs = require('node:fs/promises')
const os = require('node:os')
const path = require('node:path')
const { test, expect, _electron: electron } = require('@playwright/test')
const { firstLoadedWindow, getElectronLaunchArgs } = require('./helpers/electronLaunch')

// Uses the real OS key store, so it skips on Linux without a keyring. It also skips
// from Electron 46, which can no longer create keys in the earlier way.
test('keys saved with the earlier synchronous calls still open', async () => {
  const profile = await fs.mkdtemp(path.join(os.tmpdir(), 'stellaris-saved-keys-'))
  const settingsPath = path.join(profile, 'settings.json')
  let app
  const launch = async () => {
    app = await electron.launch({
      // Without an explicit binary, Playwright replaces the OS key store.
      executablePath: require('electron'),
      args: getElectronLaunchArgs(path.resolve(__dirname, '..', 'main.js')),
      env: { ...process.env, NODE_ENV: 'test', E2E: '1', E2E_ONBOARDING_COMPLETE: '1', E2E_SKIP_BACKEND_AUTOSTART: '1', E2E_USER_DATA_DIR: profile },
    })
    const page = await firstLoadedWindow(app)
    await expect(page.locator('#page-chat')).toBeAttached()
    return page
  }
  try {
    await launch()
    const { supported, encrypted } = await app.evaluate(({ safeStorage }) => ({
      supported: typeof safeStorage.encryptString === 'function',
      encrypted: safeStorage.isEncryptionAvailable?.()
        ? safeStorage.encryptString('fixture-saved-key').toString('base64') : null,
    }))
    test.skip(!supported, 'Requires Electron 45 or earlier')
    test.skip(process.platform === 'linux' && !encrypted, 'Requires a keyring')
    expect(encrypted).toBeTruthy()
    await app.close()
    const stored = JSON.parse(await fs.readFile(settingsPath, 'utf8'))
    await fs.writeFile(settingsPath, JSON.stringify({ ...stored, secrets: { 'google-api-key': encrypted } }))

    const page = await launch()
    expect(await page.evaluate(() => window.electronAPI.getSettings())).toMatchObject({
      googleApiKey: 'fixt...-key', googleApiKeySet: true, secretStorageAvailable: true, secretStorageReadFailed: false,
    })
    // A key saved now can also be read back by the earlier calls after a downgrade.
    await page.evaluate(() => window.electronAPI.saveSettings({ googleApiKey: 'fixture-new-key' }))
    const saved = JSON.parse(await fs.readFile(settingsPath, 'utf8')).secrets['google-api-key']
    expect(await app.evaluate(({ safeStorage }, value) => safeStorage.decryptString(Buffer.from(value, 'base64')), saved))
      .toBe('fixture-new-key')
  } finally {
    await app?.close().catch(() => {})
    await fs.rm(profile, { recursive: true, force: true })
  }
})
