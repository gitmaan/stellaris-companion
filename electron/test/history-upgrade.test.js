const assert = require('node:assert/strict')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const test = require('node:test')

const {
  buildHistoryUpgradeFailureDialog,
  extractHistoryUpgradeError,
  isHistoryDamaged,
  setAsideDamagedHistory,
} = require('../main/historyUpgrade')

test('extracts the protected database-upgrade error from backend logs', () => {
  const stderr = [
    '2026-08-08 INFO Starting backend',
    '2026-08-08 ERROR HISTORY_DB_UPGRADE_FAILED: Could not create safety backup',
    '2026-08-08 INFO Backend stopped',
  ].join('\n')

  assert.equal(
    extractHistoryUpgradeError(stderr),
    'Could not create safety backup',
  )
  assert.equal(extractHistoryUpgradeError('ordinary backend error'), null)
})

test('upgrade failure dialog explains that existing Chronicles were protected', () => {
  const options = buildHistoryUpgradeFailureDialog('Disk is full')

  assert.equal(options.type, 'error')
  assert.match(options.title, /Upgrade Paused/)
  assert.match(options.message, /Chronicles were not changed/)
  assert.match(options.detail, /disk space/i)
  assert.match(options.detail, /Disk is full/)
})

test('a damaged history file is told apart from a failed upgrade and kept with its journal', t => {
  const stderr = 'ERROR HISTORY_DB_DAMAGED: file is not a database'
  assert.equal(isHistoryDamaged(stderr), true)
  assert.equal(extractHistoryUpgradeError(stderr), null)
  assert.equal(isHistoryDamaged('ERROR HISTORY_DB_BUSY: database is locked'), false)

  const directory = fs.mkdtempSync(path.join(os.tmpdir(), 'stellaris-history-'))
  t.after(() => fs.rmSync(directory, { recursive: true, force: true }))
  const file = path.join(directory, 'stellaris_history.db')
  fs.writeFileSync(file, 'damaged')
  fs.writeFileSync(`${file}-wal`, 'journal')
  const kept = setAsideDamagedHistory(file)
  assert.equal(fs.readFileSync(kept, 'utf8'), 'damaged')
  assert.equal(fs.readFileSync(`${kept}-wal`, 'utf8'), 'journal')
  assert.equal(fs.readdirSync(directory).length, 2)
})
