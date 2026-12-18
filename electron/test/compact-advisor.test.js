const test = require('node:test')
const assert = require('node:assert/strict')
const { EventEmitter } = require('node:events')
const {
  registerCompactAdvisor,
  panelBounds,
  validatePanelPosition,
  shouldBlockCompactShortcut,
  isChatAction,
} = require('../main/compactAdvisor')

const PANEL_URL = 'http://localhost:5173/compact.html'

function createFakeMainEnv({
  savedPosition,
  displays = [{ workArea: { x: 0, y: 0, width: 1920, height: 1080 } }],
  cursorDisplay,
  scale = 1,
  platform = 'linux',
  dev = false,
  canOpen = () => true,
  emitBoundsOnSetBounds = 'sync',
  roundBounds = bounds => bounds,
} = {}) {
  const storeData = new Map()
  if (savedPosition !== undefined) storeData.set('compactPosition', savedPosition)
  const storeSets = []
  const store = {
    get: (key, fallback) => (storeData.has(key) ? storeData.get(key) : fallback),
    set: (key, value) => {
      storeSets.push({ key, value })
      storeData.set(key, value)
    },
  }

  const handlers = new Map()
  const listeners = new Map()
  const ipcMain = {
    handle: (channel, fn) => handlers.set(channel, fn),
    on: (channel, fn) => listeners.set(channel, fn),
    emit: (channel, event, payload) => listeners.get(channel)?.(event, payload),
  }

  const ownerMessages = []
  const mainWindow = {
    isDestroyed: () => false,
    webContents: {
      backgroundThrottling: true,
      isDestroyed: () => false,
      send: (channel, payload) => ownerMessages.push({ channel, payload }),
    },
  }

  const createdWindows = []
  class FakeBrowserWindow extends EventEmitter {
    constructor(options) {
      super()
      this.options = options
      this._bounds = { x: options.x, y: options.y, width: options.width, height: options.height }
      this._visible = Boolean(options.show)
      this._focused = false
      this._topmost = options.alwaysOnTop
      this._destroyed = false
      this._zoom = options.webPreferences?.zoomFactor ?? 1
      this.menuRemoved = false
      this.showCalls = 0
      this.focusCalls = 0
      this.webFocusCalls = 0
      this.sentViews = []
      const web = new EventEmitter()
      web.mainFrame = { url: dev ? PANEL_URL : '' }
      web.session = {
        setPermissionRequestHandler: () => {},
        setPermissionCheckHandler: () => {},
      }
      web.setWindowOpenHandler = () => {}
      web.getZoomFactor = () => this._zoom
      web.setZoomFactor = value => { this._zoom = value }
      web.focus = () => { this.webFocusCalls += 1 }
      web.send = (channel, payload) => this.sentViews.push({ channel, payload })
      this.webContents = web
      createdWindows.push(this)
    }
    loadURL(targetUrl) {
      this.webContents.mainFrame.url = targetUrl
      return Promise.resolve()
    }
    removeMenu() { this.menuRemoved = true }
    setMenu(menu) { if (menu === null) this.menuRemoved = true }
    isDestroyed() { return this._destroyed }
    destroy() { this._destroyed = true; this._visible = false }
    isVisible() { return this._visible }
    show() { this._visible = true; this.showCalls += 1 }
    hide() { this._visible = this._focused = false }
    focus() { this._focused = true; this.focusCalls += 1 }
    isFocused() { return this._focused }
    setAlwaysOnTop(value) { this._topmost = value }
    blur() { this._focused = false; this.emit('blur') }
    getBounds() { return roundBounds({ ...this._bounds }) }
    setBounds(next) {
      const prev = this._bounds
      this._bounds = { ...next }
      const fire = () => {
        if (next.x !== prev.x || next.y !== prev.y) this.emit('move')
        if (next.width !== prev.width || next.height !== prev.height) this.emit('resize')
      }
      if (emitBoundsOnSetBounds === 'sync') fire()
      else if (emitBoundsOnSetBounds === 'async') queueMicrotask(fire)
    }
  }

  const primary = displays[0]
  const screen = {
    getAllDisplays: () => displays,
    getPrimaryDisplay: () => primary,
    getCursorScreenPoint: () => ({ x: 10, y: 10 }),
    getDisplayNearestPoint: () => cursorDisplay || primary,
    getDisplayMatching: rect => {
      if (!Number.isInteger(rect.x) || !Number.isInteger(rect.y)
        || !Number.isInteger(rect.width) || !Number.isInteger(rect.height)
        || rect.width < 0 || rect.height < 0) {
        throw new TypeError('Invalid display rect')
      }
      const match = displays.find(display => {
        const a = display.workArea
        return rect.x < a.x + a.width && rect.x + rect.width > a.x
          && rect.y < a.y + a.height && rect.y + rect.height > a.y
      })
      return match || primary
    },
  }

  let openFullCount = 0
  const advisor = registerCompactAdvisor({
    BrowserWindow: FakeBrowserWindow,
    ipcMain,
    screen,
    store,
    getMain: () => mainWindow,
    validateSender: () => {},
    getScale: () => scale,
    openFull: () => { openFullCount += 1 },
    canOpen,
    dev,
    platform,
  })

  const sendSnapshot = (focus, state) => ipcMain.emit('compact:snapshot', {}, { focus, state })
  const sendAction = (win, command) => ipcMain.emit('compact:action', {
    sender: win.webContents,
    senderFrame: win.webContents.mainFrame,
  }, command)

  return {
    advisor,
    mainWindow,
    store,
    storeSets,
    ownerMessages,
    createdWindows,
    sendSnapshot,
    sendAction,
    get openFullCount() { return openFullCount },
  }
}

test('compact window stays on the work area at scaled and negative display coordinates', () => {
  const area = { x: -1920, y: -40, width: 1920, height: 1040 }
  assert.deepEqual(panelBounds(area, { x: 200, y: 950, width: 480 }, 250, 1.4),
    { x: -480, y: 650, width: 480, height: 350 })
  const small = { x: 16, y: 0, width: 375, height: 322 }
  assert.deepEqual(panelBounds(small, null, 500, 1.4), small)
  assert.equal(panelBounds(area, null, 136, 1).x, -504)
  // Corrupt width/height/scale values fall back cleanly instead of producing NaN.
  assert.deepEqual(panelBounds(area, { x: -1000, y: 100, width: -50 }, Number.NaN, 0),
    { x: -1000, y: 100, width: 480, height: 136 })
})

test('saved panel position validation rejects corrupt and offscreen values and rounds floats', () => {
  const displays = [
    { workArea: { x: 0, y: 0, width: 1920, height: 1080 } },
    { workArea: { x: -1920, y: 0, width: 1920, height: 1080 } },
  ]
  assert.deepEqual(validatePanelPosition({ x: 100.4, y: 200.6, width: 512.2 }, displays),
    { x: 100, y: 201, width: 512 })
  assert.deepEqual(validatePanelPosition({ x: -1200, y: 80, width: 480 }, displays),
    { x: -1200, y: 80, width: 480 })
  for (const invalid of [
    null,
    undefined,
    'bad',
    [],
    { x: '100', y: 100, width: 480 },
    { x: Number.NaN, y: 100, width: 480 },
    { x: Infinity, y: 100, width: 480 },
    { x: 100, y: 100, width: 0 },
    { x: 100, y: 100, width: -480 },
    { x: 100, y: 100, width: 50 },
    { x: 100, y: 100, width: 20000 },
    { x: 500000, y: 100, width: 480 },
    { x: 2500, y: 100, width: 480 }, // disconnected display
  ]) {
    assert.equal(validatePanelPosition(invalid, displays), null, `expected null for ${JSON.stringify(invalid)}`)
  }
})

test('panel commands are versioned, sequenced and bounded', () => {
  const action = { type: 'edit', seq: 1, text: '', revision: 'valid' }
  for (const type of ['edit', 'send', 'stop', 'back', 'retry']) {
    assert.equal(isChatAction({ ...action, type }), true)
  }
  for (const change of [{ type: 'chat' }, { text: 'x'.repeat(32001) }, { seq: 0 }, { seq: 3.5 },
    { revision: null }, { revision: '' }, { text: {} }]) {
    assert.equal(isChatAction({ ...action, ...change }), false)
  }
})

test('compact shortcuts remove unintended menu accelerators while preserving editing and macOS conventions', () => {
  for (const platform of ['linux', 'win32']) {
    const env = createFakeMainEnv({ platform })
    env.advisor.open()
    const win = env.createdWindows[0]
    assert.equal(win.menuRemoved, true, `expected menu removed on ${platform}`)
    for (const blocked of [
      { type: 'keyDown', key: 'q', code: 'KeyQ', control: true },
      { type: 'keyDown', key: 'r', code: 'KeyR', control: true },
      { type: 'keyDown', key: 'R', code: 'KeyR', control: true, shift: true },
      { type: 'keyDown', key: 'w', code: 'KeyW', control: true },
      { type: 'keyDown', key: 'F5', code: 'F5' },
      { type: 'keyDown', key: 'F12', code: 'F12' },
      { type: 'keyDown', key: 'I', code: 'KeyI', control: true, shift: true },
      { type: 'keyDown', key: '=', code: 'Equal', control: true },
      { type: 'keyDown', key: '-', code: 'Minus', control: true },
      { type: 'keyDown', key: '0', code: 'Digit0', control: true },
    ]) {
      let prevented = false
      win.webContents.emit('before-input-event', { preventDefault: () => { prevented = true } }, blocked)
      assert.equal(prevented, true, `expected ${blocked.key} blocked on ${platform}`)
    }
    for (const allowed of [
      { type: 'keyDown', key: 'c', code: 'KeyC', control: true },
      { type: 'keyDown', key: 'v', code: 'KeyV', control: true },
      { type: 'keyDown', key: 'x', code: 'KeyX', control: true },
      { type: 'keyDown', key: 'a', code: 'KeyA', control: true },
      { type: 'keyDown', key: 'z', code: 'KeyZ', control: true },
      { type: 'keyDown', key: 'y', code: 'KeyY', control: true },
      { type: 'keyDown', key: 'Z', code: 'KeyZ', control: true, shift: true },
      { type: 'keyDown', key: 'q', code: 'KeyQ', control: true, alt: true }, // AltGr
      { type: 'keyDown', key: 'Escape', code: 'Escape' },
      { type: 'keyUp', key: 'q', code: 'KeyQ', control: true },
    ]) {
      assert.equal(shouldBlockCompactShortcut(allowed, { platform }), false,
        `expected ${allowed.key} allowed on ${platform}`)
    }
    env.advisor.destroy()
  }

  const mac = createFakeMainEnv({ platform: 'darwin' })
  mac.advisor.open()
  const macWin = mac.createdWindows[0]
  assert.equal(macWin.menuRemoved, false)
  for (const blocked of [
    { type: 'keyDown', key: 'r', code: 'KeyR', meta: true },
    { type: 'keyDown', key: 'R', code: 'KeyR', meta: true, shift: true },
    { type: 'keyDown', key: 'F5', code: 'F5' },
    { type: 'keyDown', key: '=', code: 'Equal', meta: true },
    { type: 'keyDown', key: 'i', code: 'KeyI', meta: true, alt: true },
  ]) {
    assert.equal(shouldBlockCompactShortcut(blocked, { platform: 'darwin' }), true)
  }
  for (const allowed of [
    { type: 'keyDown', key: 'q', code: 'KeyQ', meta: true },
    { type: 'keyDown', key: 'w', code: 'KeyW', meta: true },
    { type: 'keyDown', key: 'c', code: 'KeyC', meta: true },
    { type: 'keyDown', key: 'v', code: 'KeyV', meta: true },
    { type: 'keyDown', key: 'a', code: 'KeyA', meta: true },
    { type: 'keyDown', key: 'z', code: 'KeyZ', meta: true },
    { type: 'keyDown', key: 'Backspace', code: 'Backspace', alt: true },
  ]) {
    assert.equal(shouldBlockCompactShortcut(allowed, { platform: 'darwin' }), false)
  }
  // DevTools shortcuts remain usable in dev mode.
  assert.equal(shouldBlockCompactShortcut({ type: 'keyDown', key: 'I', code: 'KeyI', control: true, shift: true },
    { platform: 'linux', dev: true }), false)
  assert.equal(shouldBlockCompactShortcut({ type: 'keyDown', key: 'i', code: 'KeyI', meta: true, alt: true },
    { platform: 'darwin', dev: true }), false)
  mac.advisor.destroy()
})

test('auto layout does not overwrite saved panel position, while manual drags still persist', async () => {
  const saved = { x: 1400, y: 920, width: 480 }
  for (const mode of ['sync', 'async']) {
    const env = createFakeMainEnv({ savedPosition: saved, emitBoundsOnSetBounds: mode })
    env.advisor.open()
    const win = env.createdWindows[0]
    env.sendAction(win, { type: 'ready' })
    env.sendSnapshot(1, { revision: 'r1', draftRevision: 'd1', ack: 0, draft: '' })
    env.sendAction(win, { type: 'presented', focus: 1 })
    // Growing tall clamps y upward from 920 to 580; saved position must remain untouched.
    env.sendAction(win, { type: 'resize', height: 500 })
    assert.equal(win.getBounds().y, 580)
    await new Promise(resolve => setTimeout(resolve, 300))
    assert.deepEqual(env.store.get('compactPosition'), saved)
    assert.equal(env.storeSets.length, 0)

    // A real user drag followed by a height-only resize during debounce still persists.
    win._bounds = { ...win._bounds, x: 500, y: 300 }
    win.emit('move')
    env.sendAction(win, { type: 'resize', height: 420 })
    await new Promise(resolve => setTimeout(resolve, 300))
    assert.deepEqual(env.store.get('compactPosition'), { x: 500, y: 300, width: 480 })
    assert.equal(env.storeSets.length, 1)
    env.advisor.destroy()
  }

  // Corrupt saved positions fall back safely without throwing or writing back garbage.
  const corrupt = createFakeMainEnv({ savedPosition: { x: 100.5, y: 200.5, width: -10 } })
  corrupt.advisor.open()
  assert.equal(corrupt.openFullCount, 0)
  assert.equal(corrupt.createdWindows.length, 1)
  assert.equal(corrupt.createdWindows[0].getBounds().width, 480)
  corrupt.advisor.destroy()
})

test('the owner stays responsive only during compact use and restores throttling on fallback', () => {
  const env = createFakeMainEnv({ platform: 'win32' })
  const owner = env.mainWindow.webContents
  env.advisor.open()
  assert.equal(owner.backgroundThrottling, false)
  env.sendSnapshot(1, null)
  assert.equal(env.openFullCount, 1)
  assert.equal(owner.backgroundThrottling, true)
  env.advisor.open()
  env.advisor.open()
  assert.equal(owner.backgroundThrottling, false)
  env.advisor.hide()
  assert.equal(owner.backgroundThrottling, true)
  owner.backgroundThrottling = false
  env.advisor.open()
  env.advisor.destroy()
  assert.equal(owner.backgroundThrottling, false)
})

test('Windows dismissal yields focus before hiding without overriding an outside click', () => {
  const env = createFakeMainEnv({ platform: 'win32' })
  env.advisor.open()
  const win = env.createdWindows[0]
  env.sendAction(win, { type: 'ready' })
  const handoffs = []
  win.on('blur', () => handoffs.push({ visible: win.isVisible(), topmost: win._topmost }))
  for (const focus of [1, 2, 3]) {
    if (focus > 1) env.advisor.open()
    env.sendSnapshot(focus, { revision: 'rev', ack: 0, draft: '' })
    env.sendAction(win, { type: 'presented', focus })
    assert.equal(win.isFocused(), true)
    assert.equal(win._topmost, true)
    if (focus === 1) env.sendAction(win, { type: 'dismiss' })
    if (focus === 2) {
      env.sendAction(win, { type: 'pin' })
      win.emit('close', { preventDefault() {} })
    }
    if (focus === 3) win.blur()
    assert.equal(win.isVisible(), false)
    assert.equal(win._topmost, true)
  }
  assert.deepEqual(handoffs, [
    { visible: true, topmost: false },
    { visible: true, topmost: false },
    { visible: false, topmost: true },
  ])
  assert.equal(env.ownerMessages.filter(m => m.payload.type === 'close').length, 3)
  env.advisor.destroy()
})

test('fractional display rounding does not accumulate on resize or reopen', () => {
  const env = createFakeMainEnv({
    platform: 'win32',
    roundBounds: b => ({ ...b, x: b.x - 1, width: b.width + 4, height: b.height + 1 }),
  })
  env.advisor.open()
  const win = env.createdWindows[0]
  const initial = win.getBounds()
  env.sendAction(win, { type: 'ready' })
  for (const focus of [1, 2, 3]) {
    if (focus > 1) env.advisor.open()
    env.sendSnapshot(focus, { revision: 'rev', ack: 0, draft: '' })
    env.sendAction(win, { type: 'presented', focus })
    assert.deepEqual(win.getBounds(), initial)
    env.sendAction(win, { type: 'resize', height: 320 })
    assert.deepEqual(win.getBounds(), { ...initial, height: 321 })
    env.sendAction(win, { type: 'resize', height: 136 })
    assert.deepEqual(win.getBounds(), initial)
    env.sendAction(win, { type: 'dismiss' })
  }
  env.advisor.destroy()
})

test('re-summoning an already open pinned panel focuses directly without dropping edits', () => {
  const env = createFakeMainEnv()
  env.advisor.open()
  const win = env.createdWindows[0]
  env.sendAction(win, { type: 'ready' })
  env.sendSnapshot(1, { revision: 'rev-1', draftRevision: 'draft-1', ack: 0, draft: 'Hel' })
  env.sendAction(win, { type: 'presented', focus: 1 })
  env.sendAction(win, { type: 'pin' })
  win.emit('blur')
  assert.equal(win.isVisible(), true)

  const opensBefore = env.ownerMessages.filter(m => m.payload.type === 'open').length
  env.advisor.open()
  const opensAfter = env.ownerMessages.filter(m => m.payload.type === 'open').length
  assert.equal(opensAfter, opensBefore, 're-summoning an open panel must not start a new open handshake')
  assert.equal(win.focusCalls, 2)
  assert.equal(win.webFocusCalls, 2)
  const latestView = win.sentViews[win.sentViews.length - 1].payload
  assert.equal(latestView.focus, 1)
  assert.equal(latestView.pinned, true)
  assert.equal(latestView.summon, 1)

  // An in-flight edit from before/during the re-summon is still accepted and forwarded.
  env.sendAction(win, { type: 'edit', text: 'Hello world', revision: 'draft-1', seq: 1 })
  const forwarded = env.ownerMessages.find(m => m.payload.type === 'action' && m.payload.command.type === 'edit')
  assert.deepEqual(forwarded?.payload.command, { type: 'edit', text: 'Hello world', revision: 'draft-1', seq: 1 })
  env.advisor.destroy()
})
