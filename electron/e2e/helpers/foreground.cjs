// Disposable, unrelated foreground application. No Companion preload or profile.
const { app, BrowserWindow } = require('electron')
app.setPath('userData', process.env.FIXTURE_PROFILE)
app.whenReady().then(async () => {
  const win = globalThis.fixture = new BrowserWindow({
    show: process.env.E2E_SHOW_WINDOWS === '1',
    frame: false, x: 0, y: 0, width: 1280, height: 720,
    webPreferences: { sandbox: true, nodeIntegration: false, contextIsolation: true },
  })
  await win.loadURL('data:text/html,<title>Test foreground</title><input autofocus>')
})
