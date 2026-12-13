const path = require('node:path')
const { pathToFileURL } = require('node:url')

const clamp = (n, min, max) => Math.min(Math.max(min, n), max)

function panelBounds(area, position, height, scale) {
  const width = clamp(Math.round(position?.width || 480), 420, area.width)
  const h = clamp(Math.ceil(height * scale), Math.min(136, Math.ceil(136 * scale)), area.height)
  const x = Number.isFinite(position?.x) ? position.x : area.x + area.width - width - 24
  const y = Number.isFinite(position?.y) ? position.y : area.y + 72
  return {
    width, height: h,
    x: clamp(Math.round(x), area.x, area.x + area.width - width),
    y: clamp(Math.round(y), area.y, area.y + area.height - h),
  }
}

function isChatAction(command) {
  if (!command || typeof command.revision !== 'string' || !command.revision || command.revision.length > 128) return false
  if (command.type === 'edit' || command.type === 'send') {
    return typeof command.text === 'string' && command.text.length <= 32000
      && Number.isSafeInteger(command.seq) && command.seq > 0
  }
  return ['stop', 'back', 'retry'].includes(command.type)
}

function registerCompactAdvisor({
  BrowserWindow, ipcMain, screen, store, getMain, validateSender, getScale, openFull, canOpen, dev,
}) {
  const url = dev ? 'http://localhost:5173/compact.html'
    : pathToFileURL(path.join(__dirname, '..', 'renderer', 'dist', 'compact.html')).href
  let panel = null
  let ready = false
  let pinned = false
  let serial = 0
  let active = 0
  let shown = 0
  let state = null
  let height = 136
  let timer
  let moved

  const selected = () => store.get('askAdvisorCompact', false) === true
  function notify(message) {
    const owner = getMain()
    if (owner && !owner.isDestroyed() && !owner.webContents.isDestroyed()) {
      owner.webContents.send('compact:owner', message)
    }
  }
  function hide() {
    clearTimeout(timer)
    if (active) notify({ type: 'close', focus: active })
    active = shown = 0
    state = null
    pinned = false
    if (panel && !panel.isDestroyed()) panel.hide()
  }
  function destroy() {
    hide()
    clearTimeout(moved)
    const current = panel
    panel = null
    ready = false
    if (current && !current.isDestroyed()) current.destroy()
  }
  function fallback() {
    const requested = active
    destroy()
    if (requested) openFull()
  }
  function layout() {
    if (!panel || panel.isDestroyed()) return
    const bounds = panel.getBounds()
    const area = screen.getDisplayMatching(bounds).workArea
    const scale = getScale()
    const next = panelBounds(area, bounds, height, scale)
    if (Math.abs(panel.webContents.getZoomFactor() - scale) > 0.001) panel.webContents.setZoomFactor(scale)
    if (Object.keys(next).some(key => next[key] !== bounds[key])) panel.setBounds(next)
  }
  function render() {
    if (panel && ready && active && state) {
      panel.webContents.send('compact:view', { ...state, pinned, focus: active })
    }
  }
  function create() {
    const saved = store.get('compactPosition')
    const position = saved && [saved.x, saved.y, saved.width].every(Number.isFinite) ? saved : null
    const area = (position ? screen.getDisplayMatching({ ...position, height: 136 })
      : screen.getDisplayNearestPoint(screen.getCursorScreenPoint())).workArea
    const win = new BrowserWindow({
      ...panelBounds(area, position, height, getScale()),
      minWidth: Math.min(420, area.width), minHeight: 120, show: false, frame: false,
      resizable: true, maximizable: false, fullscreenable: false, skipTaskbar: true,
      alwaysOnTop: true, backgroundColor: '#050e15', autoHideMenuBar: true,
      webPreferences: {
        preload: path.join(__dirname, 'compactPreload.js'), sandbox: true,
        nodeIntegration: false, contextIsolation: true, webviewTag: false,
        partition: 'compact-advisor', zoomFactor: getScale(),
      },
    })
    panel = win
    const web = win.webContents
    web.session.setPermissionRequestHandler((_wc, _permission, callback) => callback(false))
    web.session.setPermissionCheckHandler(() => false)
    web.setWindowOpenHandler(() => ({ action: 'deny' }))
    web.on('will-navigate', event => event.preventDefault())
    web.on('will-redirect', event => event.preventDefault())
    web.on('render-process-gone', () => { if (panel === win) fallback() })
    web.on('did-start-navigation', (_event, _url, inPlace, mainFrame) => {
      if (panel === win && ready && mainFrame && !inPlace) fallback()
    })
    win.on('close', event => {
      if (panel === win) {
        event.preventDefault()
        hide()
      }
    })
    win.on('blur', () => {
      if (panel === win && !pinned && shown === active && active) hide()
    })
    function remember() {
      clearTimeout(moved)
      moved = setTimeout(() => {
        if (panel !== win || win.isDestroyed()) return
        const { x, y, width } = win.getBounds()
        store.set('compactPosition', { x, y, width })
      }, 250)
    }
    win.on('move', remember)
    win.on('resize', remember)
    win.loadURL(url).catch(() => { if (panel === win) fallback() })
  }
  function open() {
    if (!canOpen()) return openFull()
    clearTimeout(timer)
    active = ++serial
    state = null
    // Wait for a fresh render before showing a hidden window. Never flash a
    // draft from the previous campaign while the controller is catching up.
    timer = setTimeout(fallback, 5000)
    try {
      if (!panel) create()
      notify({ type: 'open', focus: active })
    } catch {
      fallback()
    }
  }

  ipcMain.handle('compact:preference', (event, value) => {
    validateSender(event)
    if (typeof value === 'boolean') {
      store.set('askAdvisorCompact', value)
      if (!value) hide()
    }
    return selected()
  })
  ipcMain.handle('compact:preview', event => { validateSender(event); open() })
  ipcMain.on('compact:snapshot', (event, payload) => {
    try { validateSender(event) } catch { return }
    if (!active || payload?.focus !== active) return
    if (!payload.state) return fallback()
    state = payload.state
    render()
  })
  ipcMain.on('compact:action', (event, command) => {
    if (!panel || event.sender !== panel.webContents || event.senderFrame !== panel.webContents.mainFrame
      || event.senderFrame?.url !== url || typeof command?.type !== 'string') return
    if (command.type === 'ready') {
      ready = true
      layout()
      return render()
    }
    if (!active || !state) return
    switch (command.type) {
      case 'presented':
        if (command.focus !== active || shown === active) return
        clearTimeout(timer)
        layout()
        shown = active
        panel.show()
        panel.focus()
        panel.webContents.focus()
        return
      case 'resize':
        if (Number.isFinite(command.height)) {
          height = clamp(command.height, 136, 540)
          layout()
        }
        return
      case 'dismiss': return hide()
      case 'full':
        hide()
        return openFull()
      case 'pin':
        pinned = !pinned
        return render()
      default:
        if (shown === active && isChatAction(command) && command.revision === state.revision) {
          notify({ type: 'action', focus: active, command })
        }
    }
  })

  return { open, hide, destroy, layout, selected }
}

module.exports = { registerCompactAdvisor, panelBounds, isChatAction }
