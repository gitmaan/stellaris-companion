const assert = require('node:assert/strict')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const test = require('node:test')
const { createSettingsStore } = require('../main/settingsStore')

function profile(t, saved) {
  const cwd = fs.mkdtempSync(path.join(os.tmpdir(), 'stellaris-routing-'))
  t.after(() => fs.rmSync(cwd, { recursive: true, force: true }))
  if (saved !== undefined) fs.writeFileSync(path.join(cwd, 'settings.json'), JSON.stringify(saved))
  return () => createSettingsStore({ cwd, projectVersion: '1.0.0' })
}

test('fresh installations persist Flash as the default across restart', t => {
  const open = profile(t)
  assert.equal(open().get('modelRoutingMode'), 'quality_first')
  assert.equal(open().get('modelRoutingMode'), 'quality_first')
})

test('legacy installations without a routing preference keep Lite across restart', t => {
  const open = profile(t, { advisorProvider: 'gemini', hasCompletedOnboarding: true })
  assert.equal(open().get('modelRoutingMode'), 'conserve')
  assert.equal(open().get('modelRoutingMode'), 'conserve')
})

for (const [saved, expected] of [
  ['conserve', 'conserve'], ['quality_first', 'quality_first'],
  ['flash-first', 'quality_first'], ['quota-saver', 'conserve'],
  [' FLASH_LITE_FIRST ', 'conserve'], ['free_tier', 'conserve'],
  ['unknown', 'conserve'], [null, 'conserve'],
]) {
  test(`upgrade preserves routing intent for ${JSON.stringify(saved)} and explicit models`, t => {
    const open = profile(t, { modelRoutingMode: saved, advisorModel: 'gemini-3.5-flash-lite' })
    const store = open()
    assert.equal(store.get('modelRoutingMode'), expected)
    assert.equal(store.get('advisorModel'), 'gemini-3.5-flash-lite')
    assert.equal(open().get('modelRoutingMode'), expected)
  })
}

test('a new user can choose Lite and keep it after restart', t => {
  const open = profile(t)
  open().set('modelRoutingMode', 'conserve')
  assert.equal(open().get('modelRoutingMode'), 'conserve')
})

for (const [name, text] of [['empty', ''], ['cut-off', '{"hasCompletedOnboarding":true,"language":'], ['not an object', 'null']]) {
  test(`a settings file that is ${name} is kept aside and the app starts with defaults`, t => {
    const open = profile(t, {})
    const store = open()
    const directory = path.dirname(store.path)
    fs.writeFileSync(store.path, text)
    let damaged
    const reopened = createSettingsStore({ cwd: directory, projectVersion: '1.0.0', defaults: { language: 'system' }, onDamaged: file => { damaged = file } })
    assert.equal(reopened.get('language'), 'system')
    // The player's choice is unknown, so take the one that uses less of their quota.
    assert.equal(reopened.get('modelRoutingMode'), 'conserve')
    assert.equal(fs.readFileSync(damaged, 'utf8'), text)
    assert.equal(open().get('modelRoutingMode'), 'conserve')
  })
}

test('a byte-order mark added by a text editor does not lose the settings', t => {
  const open = profile(t, { language: 'de' })
  const store = open()
  fs.writeFileSync(store.path, `\uFEFF${JSON.stringify({ language: 'fr' })}`)
  assert.equal(open().get('language'), 'fr')
  assert.deepEqual(fs.readdirSync(path.dirname(store.path)), ['settings.json'])
})
