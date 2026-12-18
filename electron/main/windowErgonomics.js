// Second-monitor ergonomics: Always-on-Top, opt-in global shortcuts, and Tray formatting.

const GLOBAL_HOTKEY_PRESETS = [
  '',
  'CommandOrControl+Shift+S',
  'Alt+Shift+S',
  ...(process.platform === 'win32' ? [] : ['CommandOrControl+Alt+S']),
]

const PRIMARY_MODIFIER_MAP = new Map([
  ['commandorcontrol', 'CommandOrControl'],
  ['cmdorctrl', 'CommandOrControl'],
  ['command', 'Command'],
  ['cmd', 'Command'],
  ['control', 'Control'],
  ['ctrl', 'Control'],
  ['alt', 'Alt'],
  ['option', 'Alt'],
  ['super', 'Super'],
  ['meta', 'Super'],
])

const RESERVED_CTRL_CMD_KEYS = new Set([
  'C', 'V', 'X', 'A', 'Z', 'Y', 'S', 'W', 'Q', 'N', 'T', 'R', 'F', 'P', 'Tab',
])

const RESERVED_SUPER_KEYS = new Set(['L', 'D', 'E', 'R', 'Tab', 'Space', 'Q', 'W'])

const RESERVED_ALT_KEYS = new Set(['Tab', 'Space', 'F4'])

const SECONDARY_MODIFIER_MAP = new Map([
  ['shift', 'Shift'],
])

const NAMED_KEY_MAP = new Map([
  ['space', 'Space'],
  ['tab', 'Tab'],
  ['backspace', 'Backspace'],
  ['delete', 'Delete'],
  ['insert', 'Insert'],
  ['return', 'Return'],
  ['enter', 'Return'],
  ['up', 'Up'],
  ['down', 'Down'],
  ['left', 'Left'],
  ['right', 'Right'],
  ['home', 'Home'],
  ['end', 'End'],
  ['pageup', 'PageUp'],
  ['pagedown', 'PageDown'],
  ['escape', 'Escape'],
  ['esc', 'Escape'],
  ['plus', 'Plus'],
  ['numadd', 'numadd'],
  ['numsub', 'numsub'],
  ['nummult', 'nummult'],
  ['numdiv', 'numdiv'],
])

const PUNCTUATION_KEYS = new Set(['`', '-', '=', '[', ']', '\\', ';', "'", ',', '.', '/'])

function normalizeAlwaysOnTop(value) {
  return value === true
}

function canonicalizeKeyToken(token) {
  const trimmed = token.trim()
  if (!trimmed) return null
  if (/^[a-zA-Z]$/.test(trimmed)) return trimmed.toUpperCase()
  if (/^[0-9]$/.test(trimmed)) return trimmed
  if (/^f([1-9]|1[0-9]|2[0-4])$/i.test(trimmed)) return trimmed.toUpperCase()
  if (PUNCTUATION_KEYS.has(trimmed)) return trimmed
  return NAMED_KEY_MAP.get(trimmed.toLowerCase()) || null
}

/**
 * Validate and normalize an Electron globalShortcut accelerator string.
 * Empty string means disabled (valid).
 * Requires at least one primary modifier (Ctrl/Cmd/Alt/Super) + exactly one non-modifier key
 * so global shortcuts cannot trap ordinary typing or Stellaris F-keys.
 *
 * @param {unknown} rawValue
 * @returns {{ valid: boolean, accelerator: string, errorCode: string | null }}
 */
function validateGlobalShortcutAccelerator(rawValue) {
  if (rawValue === null || rawValue === undefined) {
    return { valid: true, accelerator: '', errorCode: null }
  }
  if (typeof rawValue !== 'string') {
    return { valid: false, accelerator: '', errorCode: 'INVALID_ACCELERATOR' }
  }
  if (/[\r\n\t\0]/.test(rawValue)) {
    return { valid: false, accelerator: '', errorCode: 'INVALID_ACCELERATOR' }
  }

  const trimmed = rawValue.trim()
  if (!trimmed) {
    return { valid: true, accelerator: '', errorCode: null }
  }
  if (trimmed.length > 64) {
    return { valid: false, accelerator: '', errorCode: 'INVALID_ACCELERATOR' }
  }

  const rawParts = trimmed.split('+')
  const modifiers = []
  const seenModifiers = new Set()
  let hasPrimaryModifier = false
  let keyToken = null

  for (const part of rawParts) {
    const token = part.trim()
    if (!token) {
      return { valid: false, accelerator: '', errorCode: 'INVALID_ACCELERATOR' }
    }

    const lower = token.toLowerCase()
    const primary = PRIMARY_MODIFIER_MAP.get(lower)
    if (primary) {
      if (seenModifiers.has(primary)) {
        return { valid: false, accelerator: '', errorCode: 'INVALID_ACCELERATOR' }
      }
      seenModifiers.add(primary)
      modifiers.push(primary)
      hasPrimaryModifier = true
      continue
    }

    const secondary = SECONDARY_MODIFIER_MAP.get(lower)
    if (secondary) {
      if (seenModifiers.has(secondary)) {
        return { valid: false, accelerator: '', errorCode: 'INVALID_ACCELERATOR' }
      }
      seenModifiers.add(secondary)
      modifiers.push(secondary)
      continue
    }

    if (keyToken !== null) {
      return { valid: false, accelerator: '', errorCode: 'INVALID_ACCELERATOR' }
    }
    const canonicalKey = canonicalizeKeyToken(token)
    if (!canonicalKey) {
      return { valid: false, accelerator: '', errorCode: 'INVALID_ACCELERATOR' }
    }
    keyToken = canonicalKey
  }

  if (!keyToken) {
    return { valid: false, accelerator: '', errorCode: 'INVALID_ACCELERATOR' }
  }
  if (!hasPrimaryModifier) {
    return { valid: false, accelerator: '', errorCode: 'MODIFIER_REQUIRED' }
  }

  // Reject shortcuts that break clipboard/OS navigation or international character input.
  if (modifiers.length === 1) {
    const sole = modifiers[0]
    if (
      (sole === 'CommandOrControl' || sole === 'Command' || sole === 'Control')
      && RESERVED_CTRL_CMD_KEYS.has(keyToken)
    ) {
      return { valid: false, accelerator: '', errorCode: 'RESERVED_SHORTCUT' }
    }
    if (sole === 'Super' && RESERVED_SUPER_KEYS.has(keyToken)) {
      return { valid: false, accelerator: '', errorCode: 'RESERVED_SHORTCUT' }
    }
    if (sole === 'Alt' && (RESERVED_ALT_KEYS.has(keyToken) || /^[A-Z0-9]$/.test(keyToken))) {
      return { valid: false, accelerator: '', errorCode: 'RESERVED_SHORTCUT' }
    }
  } else if (
    modifiers.length === 2
    && seenModifiers.has('Alt')
    && seenModifiers.has('Shift')
    && keyToken === 'Tab'
  ) {
    return { valid: false, accelerator: '', errorCode: 'RESERVED_SHORTCUT' }
  }

  return {
    valid: true,
    accelerator: [...modifiers, keyToken].join('+'),
    errorCode: null,
  }
}

/**
 * Manage registration of a single opt-in global shortcut without releasing the previous binding on conflict.
 */
function createGlobalHotkeyManager({
  globalShortcut, onTrigger, isAvailable = () => true,
  otherAccelerator = () => '', platform = process.platform,
}) {
  let registeredAccelerator = ''
  let configuredAccelerator = ''
  let lastErrorCode = null

  // Electron registers physical combinations, independent of modifier order
  // and the spelling of the platform's primary modifier.
  function identity(value) {
    return value.replace('CommandOrControl', platform === 'darwin' ? 'Command' : 'Control')
      .split('+').sort().join('+')
  }

  function unregisterCurrent() {
    if (!registeredAccelerator) return
    const toRelease = registeredAccelerator
    registeredAccelerator = ''
    try {
      if (globalShortcut && typeof globalShortcut.unregister === 'function') {
        globalShortcut.unregister(toRelease)
      }
    } catch {
      // Best-effort cleanup during teardown or when shortcut was already released.
    }
  }

  function tryRegister(accelerator) {
    if (!isAvailable() || !globalShortcut || typeof globalShortcut.register !== 'function') {
      return false
    }
    try {
      if (globalShortcut.isRegistered?.(accelerator)) return false
      return Boolean(globalShortcut.register(accelerator, onTrigger))
    } catch {
      return false
    }
  }

  function getStatus() {
    return {
      accelerator: configuredAccelerator,
      registered: Boolean(registeredAccelerator && registeredAccelerator === configuredAccelerator),
      errorCode: lastErrorCode,
    }
  }

  /**
   * Apply a user-initiated shortcut change.
   * On validation or OS registration failure, keeps the previous active shortcut
   * and returns `{ ok: false, errorCode, ... }`.
   */
  function applyInteractive(rawAccelerator) {
    const validated = validateGlobalShortcutAccelerator(rawAccelerator)
    if (!validated.valid) {
      return {
        ok: false,
        ...getStatus(),
        errorCode: validated.errorCode,
      }
    }

    const next = validated.accelerator
    if (!next) {
      unregisterCurrent()
      configuredAccelerator = ''
      lastErrorCode = null
      return { ok: true, ...getStatus() }
    }

    if (identity(next) === identity(registeredAccelerator)) {
      lastErrorCode = null
      return { ok: true, ...getStatus() }
    }
    if (identity(next) === identity(otherAccelerator())) {
      return { ok: false, ...getStatus(), errorCode: 'SHORTCUT_IN_USE' }
    }

    // Keep the working binding until Electron accepts the replacement. This
    // also preserves both actions if the other shortcut already owns the key.
    if (tryRegister(next)) {
      unregisterCurrent()
      registeredAccelerator = next
      configuredAccelerator = next
      lastErrorCode = null
      return { ok: true, ...getStatus() }
    }

    return {
      ok: false,
      accelerator: configuredAccelerator,
      registered: Boolean(registeredAccelerator && registeredAccelerator === configuredAccelerator),
      errorCode: 'REGISTRATION_FAILED',
    }
  }

  /**
   * Apply a previously persisted shortcut on app startup without wiping the user's preference
   * if another application temporarily owns the accelerator.
   */
  function applyOnStartup(rawAccelerator) {
    const validated = validateGlobalShortcutAccelerator(rawAccelerator)
    unregisterCurrent()
    if (!validated.valid || !validated.accelerator) {
      configuredAccelerator = ''
      lastErrorCode = null
      return getStatus()
    }

    configuredAccelerator = validated.accelerator
    if (identity(configuredAccelerator) === identity(otherAccelerator())) {
      lastErrorCode = 'SHORTCUT_IN_USE'
    } else if (tryRegister(validated.accelerator)) {
      registeredAccelerator = validated.accelerator
      lastErrorCode = null
    } else {
      lastErrorCode = 'REGISTRATION_FAILED'
    }
    return getStatus()
  }

  function dispose() {
    unregisterCurrent()
  }

  return {
    getStatus,
    applyInteractive,
    applyOnStartup,
    dispose,
  }
}

function clampSingleLine(text, maxLen) {
  if (typeof text !== 'string') return ''
  const cleaned = text.replace(/[\r\n\t]+/g, ' ').replace(/\s+/g, ' ').trim()
  if (!cleaned) return ''
  if (cleaned.length <= maxLen) return cleaned
  return `${cleaned.slice(0, Math.max(1, maxLen - 1)).trimEnd()}…`
}

/**
 * Format active campaign metadata for the system tray menu label.
 * Escapes '&' as '&&' for Electron Menu labels so ampersands are not parsed as mnemonics.
 */
function formatTrayCampaignLabel(empireName, gameDate, { escapeMnemonic = true, maxEmpireLength = 36 } = {}) {
  const safeEmpire = clampSingleLine(empireName, maxEmpireLength)
  const safeDate = clampSingleLine(gameDate, 20)
  let raw = ''
  if (safeEmpire && safeDate) raw = `${safeEmpire} · ${safeDate}`
  else if (safeEmpire) raw = safeEmpire
  else if (safeDate) raw = safeDate
  if (!raw) return ''
  return escapeMnemonic ? raw.replace(/&/g, '&&') : raw
}

function formatTrayTooltip(empireName, gameDate) {
  const campaign = formatTrayCampaignLabel(empireName, gameDate, { escapeMnemonic: false, maxEmpireLength: 48 })
  return campaign ? `Stellaris Companion — ${campaign}` : 'Stellaris Companion'
}

module.exports = {
  GLOBAL_HOTKEY_PRESETS,
  normalizeAlwaysOnTop,
  validateGlobalShortcutAccelerator,
  createGlobalHotkeyManager,
  formatTrayCampaignLabel,
  formatTrayTooltip,
}
