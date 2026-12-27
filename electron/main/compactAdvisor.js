const path = require('node:path')
const { pathToFileURL } = require('node:url')

const clamp = (n, min, max) => Math.min(Math.max(min, n), max)
const MIN_PANEL_WIDTH = 420
const DEFAULT_PANEL_WIDTH = 480
const MIN_PANEL_HEIGHT = 136
const MAX_COORD = 100_000
const MAX_WIDTH = 10_000

function rectIntersectsDisplay(rect, area) {
  if (!area || !Number.isFinite(area.x) || !Number.isFinite(area.y)
    || !Number.isFinite(area.width) || !Number.isFinite(area.height)
    || area.width <= 0 || area.height <= 0) {
    return false
  }
  const minOverlapX = Math.min(rect.width, 40)
  const minOverlapY = Math.min(rect.height, 40)
  const overlapX = Math.min(rect.x + rect.width, area.x + area.width) - Math.max(rect.x, area.x)
  const overlapY = Math.min(rect.y + rect.height, area.y + area.height) - Math.max(rect.y, area.y)
  return overlapX >= minOverlapX && overlapY >= minOverlapY
}

function validatePanelPosition(saved, displays) {
  if (!saved || typeof saved !== 'object' || Array.isArray(saved)) return null
  const { x, y, width } = saved
  if (![x, y, width].every(value => typeof value === 'number' && Number.isFinite(value))) return null
  const roundedX = Math.round(x)
  const roundedY = Math.round(y)
  const roundedWidth = Math.round(width)
  if (roundedWidth < 200 || roundedWidth > MAX_WIDTH) return null
  if (Math.abs(roundedX) > MAX_COORD || Math.abs(roundedY) > MAX_COORD) return null
  const candidate = { x: roundedX, y: roundedY, width: roundedWidth, height: MIN_PANEL_HEIGHT }
  if (Array.isArray(displays) && displays.length > 0) {
    const visible = displays.some(display => rectIntersectsDisplay(candidate, display?.workArea || display?.bounds))
    if (!visible) return null
  }
  return { x: roundedX, y: roundedY, width: roundedWidth }
}

function panelBounds(area, position, height, scale) {
  const safeScale = Number.isFinite(scale) && scale > 0 ? scale : 1
  const safeHeight = Number.isFinite(height) && height > 0 ? height : MIN_PANEL_HEIGHT
  const rawWidth = Number.isFinite(position?.width) && position.width > 0 ? position.width : DEFAULT_PANEL_WIDTH
  const width = clamp(Math.round(rawWidth), Math.min(MIN_PANEL_WIDTH, area.width), area.width)
  const minHeight = Math.min(MIN_PANEL_HEIGHT, Math.ceil(MIN_PANEL_HEIGHT * safeScale), area.height)
  const h = clamp(Math.ceil(safeHeight * safeScale), minHeight, area.height)
  const x = Number.isFinite(position?.x) ? position.x : area.x + area.width - width - 24
  const y = Number.isFinite(position?.y) ? position.y : area.y + 72
  return {
    width, height: h,
    x: clamp(Math.round(x), area.x, area.x + area.width - width),
    y: clamp(Math.round(y), area.y, area.y + area.height - h),
  }
}

function shouldBlockCompactShortcut(input, { platform = process.platform, dev = false } = {}) {
  if (!input || input.type !== 'keyDown') return false
  const key = typeof input.key === 'string' ? input.key.toLowerCase() : ''
  const code = typeof input.code === 'string' ? input.code : ''
  const isMac = platform === 'darwin'
  const primary = isMac ? Boolean(input.meta && !input.control) : Boolean(input.control && !input.meta)

  // Preserve AltGr characters on Windows/Linux and Option text-editing on macOS.
  if (input.alt) {
    return !dev && isMac && Boolean(input.meta && !input.control) && (key === 'i' || code === 'KeyI')
  }
  if (key === 'f5' || code === 'F5') return true
  if (!dev && (key === 'f12' || code === 'F12')) return true
  if (!primary) return false

  if (key === 'r' || code === 'KeyR') return true
  if (!isMac && (key === 'q' || code === 'KeyQ' || key === 'w' || code === 'KeyW')) return true
  if (!dev && !isMac && input.shift && (key === 'i' || code === 'KeyI')) return true
  if (['+', '=', '-', '_', '0'].includes(key)
    || ['Equal', 'Minus', 'Digit0', 'NumpadAdd', 'NumpadSubtract', 'Numpad0'].includes(code)) {
    return true
  }
  return false
}

function expectedRevision(state, type) {
  if (type === 'edit' || type === 'back') return state.draftRevision ?? state.revision
  return state.revision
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
  platform = process.platform,
}) {
  const url = dev ? 'http://localhost:5173/compact.html'
    : pathToFileURL(path.join(__dirname, '..', 'renderer', 'dist', 'compact.html')).href
  let panel = null
  let ready = false
  let pinned = false
  let serial = 0
  let active = 0
  let shown = 0
  let summon = 0
  let state = null
  let height = MIN_PANEL_HEIGHT
  let timer
  let moved
  let layingOut = false
  let lastBounds = null
  let lastLayout = null
  let unthrottledOwner = null

  const selected = () => store.get('askAdvisorCompact', false) === true
  function notify(message) {
    const owner = getMain()
    if (owner && !owner.isDestroyed() && !owner.webContents.isDestroyed()) {
      owner.webContents.send('compact:owner', message)
    }
  }
  function hide({ returnFocus = false } = {}) {
    clearTimeout(timer)
    clearTimeout(moved)
    if (active) notify({ type: 'close', focus: active })
    if (unthrottledOwner && !unthrottledOwner.isDestroyed()) {
      unthrottledOwner.backgroundThrottling = true
    }
    unthrottledOwner = null
    active = shown = 0
    state = null
    pinned = false
    if (!panel || panel.isDestroyed()) return
    // Chromium hides Windows panels without activating another window.
    // On explicit dismissal, leave the topmost group before blur so the
    // next ordinary window can take focus. A click elsewhere already chose
    // its target and must never trigger a second focus change.
    const handoff = returnFocus && platform === 'win32' && panel.isFocused()
    if (handoff) {
      panel.setAlwaysOnTop(false)
      panel.blur()
    }
    panel.hide()
    if (handoff) panel.setAlwaysOnTop(true)
  }
  function destroy() {
    hide()
    clearTimeout(moved)
    const current = panel
    panel = null
    ready = false
    layingOut = false
    lastBounds = null
    lastLayout = null
    if (current && !current.isDestroyed()) current.destroy()
  }
  function fallback() {
    const requested = active
    destroy()
    if (requested) openFull()
  }
  function getWorkArea(rect) {
    try {
      return (rect
        ? screen.getDisplayMatching({
          x: Math.round(rect.x), y: Math.round(rect.y),
          width: Math.max(1, Math.round(rect.width)), height: Math.max(1, Math.round(rect.height)),
        })
        : screen.getDisplayNearestPoint(screen.getCursorScreenPoint())).workArea
    } catch {
      return screen.getPrimaryDisplay().workArea
    }
  }
  // On fractional Windows displays, setBounds followed by getBounds can
  // return a wider rectangle. Reusing that width grows the panel on every
  // resize or reopen. Keep requested values until the OS or user changes them.
  function logicalBounds(win) {
    const bounds = win.getBounds()
    if (lastLayout) {
      for (const key of Object.keys(lastLayout.requested)) {
        if (bounds[key] === lastLayout.actual[key]) bounds[key] = lastLayout.requested[key]
      }
    }
    return bounds
  }
  function layout() {
    if (!panel || panel.isDestroyed()) return
    const bounds = logicalBounds(panel)
    const area = getWorkArea(bounds)
    const scale = getScale()
    const next = panelBounds(area, bounds, height, scale)
    if (Math.abs(panel.webContents.getZoomFactor() - scale) > 0.001) panel.webContents.setZoomFactor(scale)
    if (Object.keys(next).some(key => next[key] !== bounds[key])) {
      const movedByLayout = next.x !== bounds.x || next.y !== bounds.y || next.width !== bounds.width
      if (movedByLayout) {
        clearTimeout(moved)
        lastBounds = { x: next.x, y: next.y, width: next.width }
      }
      layingOut = true
      try {
        panel.setBounds(next)
        lastLayout = { requested: next, actual: panel.getBounds() }
      } finally {
        layingOut = false
      }
    }
  }
  function render() {
    if (panel && ready && active && state) {
      panel.webContents.send('compact:view', { ...state, pinned, focus: active, summon })
    }
  }
  function create() {
    const displays = typeof screen.getAllDisplays === 'function' ? screen.getAllDisplays() : []
    const position = validatePanelPosition(store.get('compactPosition'), displays)
    const area = getWorkArea(position ? { ...position, height: MIN_PANEL_HEIGHT } : null)
    const initial = panelBounds(area, position, height, getScale())
    lastBounds = { x: initial.x, y: initial.y, width: initial.width }
    const win = new BrowserWindow({
      ...initial,
      minWidth: Math.min(MIN_PANEL_WIDTH, area.width), minHeight: 120, show: false, frame: false,
      resizable: true, maximizable: false, fullscreenable: false, skipTaskbar: true,
      alwaysOnTop: true, backgroundColor: '#050e15', autoHideMenuBar: true,
      webPreferences: {
        preload: path.join(__dirname, 'compactPreload.js'), sandbox: true,
        nodeIntegration: false, contextIsolation: true, webviewTag: false,
        partition: 'compact-advisor', zoomFactor: getScale(),
      },
    })
    if (platform !== 'darwin') {
      if (typeof win.removeMenu === 'function') win.removeMenu()
      else if (typeof win.setMenu === 'function') win.setMenu(null)
    }
    panel = win
    lastLayout = { requested: initial, actual: win.getBounds() }
    const web = win.webContents
    web.session.setPermissionRequestHandler((_wc, _permission, callback) => callback(false))
    web.session.setPermissionCheckHandler(() => false)
    web.setWindowOpenHandler(() => ({ action: 'deny' }))
    web.on('before-input-event', (event, input) => {
      if (shouldBlockCompactShortcut(input, { platform, dev })) event.preventDefault()
    })
    web.on('will-navigate', event => event.preventDefault())
    web.on('will-redirect', event => event.preventDefault())
    web.on('render-process-gone', () => { if (panel === win) fallback() })
    web.on('did-start-navigation', (_event, _url, inPlace, mainFrame) => {
      if (panel === win && ready && mainFrame && !inPlace) fallback()
    })
    win.on('close', event => {
      if (panel === win) {
        event.preventDefault()
        hide({ returnFocus: true })
      }
    })
    win.on('blur', () => {
      if (panel === win && !pinned && shown === active && active) hide()
    })
    function remember() {
      if (layingOut || panel !== win || win.isDestroyed() || !active || shown !== active) return
      if (typeof win.isVisible === 'function' && !win.isVisible()) return
      const current = logicalBounds(win)
      if (lastBounds && current.x === lastBounds.x && current.y === lastBounds.y && current.width === lastBounds.width) return
      clearTimeout(moved)
      moved = setTimeout(() => {
        if (layingOut || panel !== win || win.isDestroyed() || !active || shown !== active) return
        if (typeof win.isVisible === 'function' && !win.isVisible()) return
        const { x, y, width } = logicalBounds(win)
        if (lastBounds && x === lastBounds.x && y === lastBounds.y && width === lastBounds.width) return
        lastBounds = { x, y, width }
        try {
          store.set('compactPosition', { x, y, width })
        } catch (error) {
          console.error('Could not save the compact window position:', error)
        }
      }, 250)
    }
    win.on('move', remember)
    win.on('resize', remember)
    win.loadURL(url).catch(() => { if (panel === win) fallback() })
  }
  function open() {
    if (!canOpen()) return openFull()
    if (panel && !panel.isDestroyed() && ready && active && shown === active && state
      && (typeof panel.isVisible !== 'function' || panel.isVisible())) {
      clearTimeout(timer)
      layout()
      panel.show()
      panel.focus()
      panel.webContents.focus()
      summon += 1
      render()
      return
    }
    clearTimeout(timer)
    active = ++serial
    state = null
    // Wait for a fresh render before showing a hidden window. Never flash a
    // draft from the previous campaign while the controller is catching up.
    timer = setTimeout(fallback, 5000)
    try {
      // The tray window still owns the live composer. Chromium can suspend
      // its first render after hide, starving the panel of its initial state.
      const owner = getMain()?.webContents
      if (owner?.backgroundThrottling) {
        owner.backgroundThrottling = false
        unthrottledOwner = owner
      }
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
          height = clamp(command.height, MIN_PANEL_HEIGHT, 540)
          layout()
        }
        return
      case 'dismiss': return hide({ returnFocus: true })
      case 'full':
        hide()
        return openFull()
      case 'pin':
        pinned = !pinned
        return render()
      default:
        if (shown === active && isChatAction(command) && command.revision === expectedRevision(state, command.type)) {
          notify({ type: 'action', focus: active, command })
        }
    }
  })

  return { open, hide, destroy, layout, selected }
}

module.exports = {
  registerCompactAdvisor,
  panelBounds,
  validatePanelPosition,
  shouldBlockCompactShortcut,
  isChatAction,
}
