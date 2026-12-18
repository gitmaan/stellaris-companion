const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs/promises')
const os = require('node:os')
const path = require('node:path')
const { start, staticFiles } = require('../../scripts/steam-trial/server.cjs')

async function fixture(t, options) {
  const trial = await start({ files: new Map(), ...options })
  t.after(trial.close)
  const post = (route, key, headers = {}) => fetch(trial.origin + '/' + route, {
    method: 'POST', headers: { Origin: trial.origin, 'X-Trial': '1', 'X-Turn': '1', Authorization: 'Bearer ' + key, ...headers },
  })
  return { ...trial, post }
}

test('pairing requires same origin, matching approval and one live tab', async t => {
  const { origin, approve, post, revoke } = await fixture(t)
  assert.equal((await post('pair', '', { Origin: 'https://example.org' })).status, 403)
  assert.equal((await fetch(origin + '/api/chat')).status, 404)
  assert.equal((await post('sample', '')).status, 403)
  const denied = await (await post('pair')).json()
  assert.equal(approve('invalid'), false)
  assert.equal((await post('claim', denied.proof)).status, 403)
  const { code, proof } = await (await post('pair')).json()
  assert.equal((await post('pair')).status, 409)
  assert.equal((await post('claim', proof)).status, 202)
  assert.equal(approve(code), true)
  assert.equal((await post('claim', code)).status, 403)
  const { token } = await (await post('claim', proof)).json()
  assert.ok(token.length >= 40)
  assert.equal((await post('claim', proof)).status, 403)
  assert.equal((await post('pair')).status, 409)
  const first = await post('sample', token)
  assert.equal(first.status, 200)
  assert.equal((await post('sample', token)).status, 409)
  assert.equal((await post('stop', proof)).status, 403)
  assert.equal((await post('stop', token)).status, 200)
  assert.match(await first.text(), /stopped/)
  assert.equal((await post('sample', token)).status, 409)
  const second = await post('sample', token, { 'X-Turn': '2' })
  revoke()
  assert.match(await second.text(), /revoked/)
  assert.equal((await post('sample', token)).status, 403)
})

test('trial approvals expire and repeated attempts are capped', async t => {
  const { approve, post } = await fixture(t, { pairingMs: 0 })
  for (let i = 0; i < 5; i++) {
    const { code } = await (await post('pair')).json()
    assert.equal(approve(code), false)
  }
  assert.equal((await post('pair')).status, 409)
})

test('only static compact dependencies are served, including nested and cyclic imports', async t => {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'compact-manifest-'))
  t.after(() => fs.rm(root, { recursive: true, force: true }))
  await fs.mkdir(path.join(root, '.vite'))
  await fs.mkdir(path.join(root, 'assets'))
  await fs.writeFile(path.join(root, '.vite/manifest.json'), JSON.stringify({
    'compact.html': { file: 'assets/panel.js', css: ['assets/panel.css'], imports: ['base'] },
    base: { file: 'assets/base.js', imports: ['nested'], dynamicImports: ['other'] },
    nested: { file: 'assets/nested.js', imports: ['base'] },
    other: { file: 'assets/other.js' },
  }))
  for (const file of ['panel.js', 'panel.css', 'base.js', 'nested.js']) {
    await fs.writeFile(path.join(root, 'assets', file), '')
  }
  const files = staticFiles(root)
  assert.ok(files.has('/assets/nested.js'))
  assert.equal(files.has('/assets/other.js'), false)
})
