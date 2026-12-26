const fs = require('node:fs')
const path = require('node:path')
const Store = require('electron-store')

const DEFAULT_MODEL_ROUTING_MODE = 'quality_first'

function normalizeModelRoutingMode(value, fallback = DEFAULT_MODEL_ROUTING_MODE) {
  if (typeof value !== 'string') return fallback
  const normalized = value.trim().toLowerCase().replace(/-/g, '_')
  if (['quality_first', 'quality', 'auto', 'flash_first'].includes(normalized)) return 'quality_first'
  if (['conserve', 'quota_saver', 'free_tier', 'lite_first', 'flash_lite_first'].includes(normalized)) return 'conserve'
  return fallback
}

/**
 * Move an unreadable settings file aside, so that it cannot stop the app opening.
 * A byte-order mark added by a text editor is removed instead.
 * @returns {string | null} Where the damaged file is now
 */
function setAsideDamagedSettings(cwd) {
  const file = path.join(cwd, 'settings.json')
  let text
  try {
    text = fs.readFileSync(file, 'utf8')
  } catch {
    return null // There is none, or electron-store reports why it cannot be read.
  }
  const plain = text.replace(/^\uFEFF/, '')
  try {
    const saved = JSON.parse(plain)
    if (saved && typeof saved === 'object' && !Array.isArray(saved)) {
      if (plain !== text) fs.writeFileSync(file, plain)
      return null
    }
  } catch {
    // Handled below, like valid JSON that is not a settings object.
  }
  const damaged = `${file}.damaged-${new Date().toISOString().replace(/[:.]/g, '-')}`
  fs.renameSync(file, damaged)
  return damaged
}

function createSettingsStore({ cwd, defaults = {}, onDamaged, ...options }) {
  const damaged = setAsideDamagedSettings(cwd)
  if (damaged) onDamaged?.(damaged)
  // electron-store merges and persists defaults during construction. Detect an
  // upgrade first, or a missing legacy preference would silently switch tiers.
  const routingDefault = damaged || fs.existsSync(path.join(cwd, 'settings.json'))
    ? 'conserve'
    : DEFAULT_MODEL_ROUTING_MODE
  const store = new Store({
    ...options,
    cwd,
    name: 'settings',
    defaults: { ...defaults, modelRoutingMode: routingDefault },
  })
  const saved = store.get('modelRoutingMode')
  const normalized = normalizeModelRoutingMode(saved, routingDefault)
  if (saved !== normalized) store.set('modelRoutingMode', normalized)
  return store
}

module.exports = { createSettingsStore, normalizeModelRoutingMode, DEFAULT_MODEL_ROUTING_MODE }
