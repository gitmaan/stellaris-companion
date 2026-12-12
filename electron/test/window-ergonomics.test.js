const assert = require('node:assert/strict')
const test = require('node:test')

const { DEFAULT_WINDOW_BOUNDS, sanitizeWindowBounds, recoverWindowBounds } = require('../main/windowBounds')
const { trayCacheKey } = require('../main/language')
const {
  normalizeAlwaysOnTop,
  validateGlobalShortcutAccelerator,
  createGlobalHotkeyManager,
  formatTrayCampaignLabel,
  formatTrayTooltip,
} = require('../main/windowErgonomics')

test('windowBounds permits narrow second-monitor dimensions (420x500) and resets sub-minimum sizes', () => {
  assert.equal(DEFAULT_WINDOW_BOUNDS.minWidth, 420)
  assert.equal(DEFAULT_WINDOW_BOUNDS.minHeight, 500)

  const displays = [{ workArea: { x: 0, y: 0, width: 1920, height: 1080 } }]

  assert.deepEqual(
    sanitizeWindowBounds({ x: 1480, y: 120, width: 420, height: 500 }, displays),
    { x: 1480, y: 120, width: 420, height: 500 },
  )

  // Below minimum falls back to default 1000x700
  assert.deepEqual(
    sanitizeWindowBounds({ x: 100, y: 100, width: 419, height: 499 }, displays),
    { x: 100, y: 100, width: 1000, height: 700 },
  )
})

test('disconnecting a display rescues only stranded windows and keeps the original size when possible', () => {
  const primary = { workArea: { x: 8, y: 32, width: 1280, height: 720 } }
  const left = { workArea: { x: -1920, y: 0, width: 1920, height: 1080 } }
  const bounds = { x: -1000, y: 80, width: 800, height: 600 }
  assert.equal(recoverWindowBounds(bounds, [primary, left], primary), null)
  assert.equal(recoverWindowBounds(bounds, [], primary), null)
  assert.deepEqual(recoverWindowBounds(bounds, [primary], primary), { x: 248, y: 92, width: 800, height: 600 })
  const large = { x: -1920, y: 0, width: 1920, height: 1080 }
  assert.deepEqual(recoverWindowBounds(large, [primary], primary), primary.workArea)
})

test('validateGlobalShortcutAccelerator canonicalizes valid shortcuts and rejects unsafe/invalid ones', () => {
  assert.deepEqual(validateGlobalShortcutAccelerator(''), {
    valid: true,
    accelerator: '',
    errorCode: null,
  })
  assert.deepEqual(validateGlobalShortcutAccelerator(null), {
    valid: true,
    accelerator: '',
    errorCode: null,
  })
  assert.deepEqual(validateGlobalShortcutAccelerator('  commandorcontrol + shift + s '), {
    valid: true,
    accelerator: 'CommandOrControl+Shift+S',
    errorCode: null,
  })
  assert.deepEqual(validateGlobalShortcutAccelerator('alt+f9'), {
    valid: true,
    accelerator: 'Alt+F9',
    errorCode: null,
  })
  assert.deepEqual(validateGlobalShortcutAccelerator('ctrl+alt+enter'), {
    valid: true,
    accelerator: 'Control+Alt+Return',
    errorCode: null,
  })

  // Bare keys and Shift-only must be rejected so global shortcut cannot trap typing or Stellaris F-keys
  for (const unsafe of ['S', 'F1', 'Space', 'Shift+A', 'Shift+F5']) {
    const res = validateGlobalShortcutAccelerator(unsafe)
    assert.equal(res.valid, false, `${unsafe} should require a primary modifier`)
    assert.equal(res.errorCode, 'MODIFIER_REQUIRED')
  }

  // Common clipboard/OS shortcuts and bare Alt+letter/digit must be rejected
  for (const reserved of [
    'CommandOrControl+C',
    'Control+V',
    'Command+Q',
    'Alt+Tab',
    'Alt+Shift+Tab',
    'Alt+F4',
    'Alt+E',
    'Super+L',
  ]) {
    const res = validateGlobalShortcutAccelerator(reserved)
    assert.equal(res.valid, false, `${reserved} should be rejected as reserved`)
    assert.equal(res.errorCode, 'RESERVED_SHORTCUT')
  }

  // Malformed / duplicate / multi-key / AltGr / control-char strings must be rejected
  for (const invalid of [
    'AltGr+F9',
    'AltGr+E',
    'Ctrl+Ctrl+S',
    'Ctrl+Shift',
    'Ctrl+A+B',
    'Ctrl++S',
    'Ctrl+InvalidKey',
    'Ctrl+Shift+S\n',
    'Ctrl+' + 'A'.repeat(70),
    123,
  ]) {
    const res = validateGlobalShortcutAccelerator(invalid)
    assert.equal(res.valid, false, `${String(invalid)} should be rejected`)
    assert.equal(res.errorCode, 'INVALID_ACCELERATOR')
  }
})

test('createGlobalHotkeyManager registers, keeps the active key on conflict, handles startup failure, and cleans up', () => {
  const registered = new Map()
  const unregisterCalls = []
  let failKeys = new Set()
  let triggerCount = 0

  const fakeGlobalShortcut = {
    register: (accel, cb) => {
      if (failKeys.has(accel)) return false
      registered.set(accel, cb)
      return true
    },
    unregister: (accel) => {
      unregisterCalls.push(accel)
      registered.delete(accel)
    },
  }

  const manager = createGlobalHotkeyManager({
    globalShortcut: fakeGlobalShortcut,
    onTrigger: () => { triggerCount += 1 },
  })

  // Initial status is disabled
  assert.deepEqual(manager.getStatus(), { accelerator: '', registered: false, errorCode: null })

  // Register a valid shortcut and trigger it
  const ok1 = manager.applyInteractive('commandorcontrol+shift+s')
  assert.deepEqual(ok1, {
    ok: true,
    accelerator: 'CommandOrControl+Shift+S',
    registered: true,
    errorCode: null,
  })
  assert.equal(registered.has('CommandOrControl+Shift+S'), true)
  registered.get('CommandOrControl+Shift+S')()
  assert.equal(triggerCount, 1)

  // Idempotent re-apply does not unregister/reregister
  const unregisterBefore = unregisterCalls.length
  const okSame = manager.applyInteractive('CommandOrControl+Shift+S')
  assert.equal(okSame.ok, true)
  assert.equal(unregisterCalls.length, unregisterBefore)

  // Conflict on new key rolls back to the previously active shortcut
  failKeys = new Set(['Alt+F9'])
  const conflict = manager.applyInteractive('alt+f9')
  assert.deepEqual(conflict, {
    ok: false,
    accelerator: 'CommandOrControl+Shift+S',
    registered: true,
    errorCode: 'REGISTRATION_FAILED',
  })
  assert.equal(registered.has('CommandOrControl+Shift+S'), true)

  assert.equal(unregisterCalls.length, unregisterBefore, 'a conflict must not release the old shortcut')
  // Disabling unregisters cleanly
  const off = manager.applyInteractive('')
  assert.deepEqual(off, { ok: true, accelerator: '', registered: false, errorCode: null })
  assert.equal(registered.size, 0)

  // Startup collision keeps configured shortcut while surfacing REGISTRATION_FAILED
  const startupStatus = manager.applyOnStartup('Alt+F9')
  assert.deepEqual(startupStatus, {
    accelerator: 'Alt+F9',
    registered: false,
    errorCode: 'REGISTRATION_FAILED',
  })

  // Startup success registers and dispose releases
  failKeys = new Set()
  const startupOk = manager.applyOnStartup('Alt+F9')
  assert.deepEqual(startupOk, {
    accelerator: 'Alt+F9',
    registered: true,
    errorCode: null,
  })
  manager.dispose()
  assert.equal(registered.size, 0)
})

test('equivalent shortcut spellings reuse the active binding on each platform', () => {
  for (const [platform, modifier] of [['win32', 'Control'], ['linux', 'Control'], ['darwin', 'Command']]) {
    const calls = []
    const manager = createGlobalHotkeyManager({
      platform,
      globalShortcut: {
        register: value => { calls.push(value); return calls.length === 1 },
        unregister: value => calls.push(value),
      },
      onTrigger: () => {},
    })
    manager.applyOnStartup('CommandOrControl+Shift+A')
    assert.equal(manager.applyInteractive(`Shift+${modifier}+A`).ok, true)
    assert.deepEqual(calls, ['CommandOrControl+Shift+A'])
  }
})

test('a shortcut belongs to the configured action even if registration failed at startup', () => {
  const globalShortcut = { register: () => false }
  const toggle = createGlobalHotkeyManager({ globalShortcut, onTrigger: () => {} })
  const ask = createGlobalHotkeyManager({
    globalShortcut, onTrigger: () => {}, platform: 'linux',
    otherAccelerator: () => toggle.getStatus().accelerator,
  })
  assert.equal(toggle.applyOnStartup('CommandOrControl+Shift+S').errorCode, 'REGISTRATION_FAILED')
  globalShortcut.register = () => true
  assert.equal(ask.applyOnStartup('Control+Shift+S').errorCode, 'SHORTCUT_IN_USE')
  assert.equal(ask.applyInteractive('Alt+Shift+A').ok, true)
  assert.deepEqual(ask.applyInteractive('Shift+Ctrl+S'), {
    ok: false, accelerator: 'Alt+Shift+A', registered: true, errorCode: 'SHORTCUT_IN_USE',
  })
  toggle.applyInteractive('')
  assert.equal(ask.applyInteractive('Control+Shift+S').ok, true)
})

test('normalizeAlwaysOnTop and tray formatting handle mnemonics, long names, and cache keys', () => {
  assert.equal(normalizeAlwaysOnTop(true), true)
  assert.equal(normalizeAlwaysOnTop(false), false)
  assert.equal(normalizeAlwaysOnTop('true'), false)

  assert.equal(
    formatTrayCampaignLabel('R&D Syndicate\nPrime', '2285.04.01'),
    'R&&D Syndicate Prime · 2285.04.01',
  )
  assert.equal(
    formatTrayTooltip('R&D Syndicate', '2285.04.01'),
    'Stellaris Companion — R&D Syndicate · 2285.04.01',
  )
  assert.equal(formatTrayTooltip('', ''), 'Stellaris Companion')

  const longEmpire = 'The Grand Interstellar Coalition of Very Long Empire Names'
  const truncated = formatTrayCampaignLabel(longEmpire, '2300.01.01')
  assert.ok(truncated.includes('… · 2300.01.01'))

  // Tray cache key stays backward-compatible with 2 args and invalidates when details change
  assert.equal(trayCacheKey('en', 'connected'), 'en:connected')
  assert.notEqual(
    trayCacheKey('en', 'connected', '0|UNE · 2200.01.01'),
    trayCacheKey('en', 'connected', '1|UNE · 2200.01.01'),
  )
  assert.notEqual(
    trayCacheKey('en', 'connected', '0|UNE · 2200.01.01'),
    trayCacheKey('en', 'connected', '0|UNE · 2201.01.01'),
  )
})
