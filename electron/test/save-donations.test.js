const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs/promises')
const path = require('node:path')
const os = require('node:os')
const crypto = require('node:crypto')
const { createSaveDonationService, CONSENT_VERSION } = require('../main/saveDonations')

const sha = bytes => crypto.createHash('sha256').update(bytes).digest('hex')

async function fixture(t, { duplicate = false, enabled = true } = {}) {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'save-donation-test-'))
  t.after(() => fs.rm(root, { recursive: true, force: true }))
  const directory = path.join(root, 'staging')
  const state = new Map(), secrets = new Map(), requests = [], prepared = [], prepareInputs = []
  const control = { failUpload: false, badHash: false }
  const store = { get: (key, fallback) => state.get(key) ?? fallback, set: (key, value) => state.set(key, value) }
  const service = createSaveDonationService({
    directory, store, appVersion: '1.2.0-test',
    getSecret: key => secrets.get(key), setSecret: (key, value) => value ? secrets.set(key, value) : secrets.delete(key),
    listCandidates: async () => ({
      campaign: 'synthetic_1',
      saves: [
        { path: path.join(root, 'a.sav'), filename: 'a.sav', sizeBytes: 40, modifiedAt: 2, empireName: 'Synthetic Union', gameDate: '2250.01.01', gameVersion: '4.2.4', playerCount: 1, multiplayer: false },
        { path: path.join(root, 'b.sav'), filename: 'b.sav', sizeBytes: 40, modifiedAt: 1, empireName: 'Synthetic Union', gameDate: '2249.01.01', gameVersion: '4.2.4', playerCount: 3, multiplayer: true },
      ],
    }),
    prepare: async input => {
      prepareInputs.push(input)
      const { path: source, destination } = input
      const bytes = Buffer.from(`PK\x03\x04prepared copy of ${path.basename(source)}`)
      await fs.writeFile(destination, bytes, { flag: 'wx' })
      prepared.push({ source, destination })
      return { sha256: control.badHash ? sha(Buffer.from('other')) : sha(bytes), sizeBytes: bytes.length, empireName: 'Synthetic Union', gameDate: '2250.01.01', gameVersion: '4.2.4', playerCount: source.endsWith('b.sav') ? 3 : 1, multiplayer: source.endsWith('b.sav') }
    },
    fetchImpl: async (url, options = {}) => {
      requests.push({ url, options })
      if (url.endsWith('/save-donations/capabilities')) return Response.json({ enabled, consentVersion: CONSENT_VERSION, maxBytes: 52428800 })
      if (url.endsWith('/save-donations') && options.method === 'POST') {
        const body = JSON.parse(options.body)
        return duplicate ? Response.json({ id: body.id, status: 'duplicate' }) : Response.json({ id: body.id, status: 'pending', uploadExpiresAt: Date.now() + 3600000 }, { status: 201 })
      }
      if (options.method === 'PUT') {
        const chunks = []
        for await (const chunk of options.body) chunks.push(chunk)
        if (control.failUpload) return Response.json({ code: 'save_integrity_failed', error: 'The save could not be verified.' }, { status: 400 })
        return Response.json({ id: url.split('/').pop(), status: 'ready', bytes: Buffer.concat(chunks).length }, { status: 201 })
      }
      return Response.json({ error: 'not found' }, { status: 404 })
    },
  })
  return { service, directory, requests, prepared, prepareInputs, secrets, control, state }
}

test('donates the prepared copy, never a path, and keeps no credential afterwards', async t => {
  const { service, directory, requests, prepared, secrets } = await fixture(t)
  const listed = await service.candidates()
  assert.equal(listed.consentVersion, CONSENT_VERSION)
  assert.equal(listed.saves.length, 2)
  assert.ok(listed.saves.every(save => !('path' in save) && save.selectionId))
  const results = await service.donate({ selectionIds: [listed.saves[0].selectionId], consent: true, consentVersion: CONSENT_VERSION, note: 'late game\u0007 crisis\nmods' })
  assert.equal(results.length, 1)
  assert.equal(results[0].ok, true)
  assert.equal(results[0].data.status, 'ready')
  const registration = JSON.parse(requests.find(r => r.options.method === 'POST').options.body)
  assert.equal(registration.consent, true)
  assert.equal(registration.note, 'late game crisis\nmods')
  assert.equal(registration.appVersion, '1.2.0-test')
  assert.equal(registration.multiplayer, false)
  assert.ok(!JSON.stringify(registration).includes(prepared[0].source))
  const upload = requests.find(r => r.options.method === 'PUT')
  assert.match(upload.options.headers.Authorization, /^Bearer [a-f0-9]{64}$/)
  assert.equal(secrets.size, 0)
  assert.deepEqual(await fs.readdir(directory), [])
  assert.equal((await service.list())[0].status, 'ready')
})

test('a save already donated is not uploaded again', async t => {
  const { service, requests } = await fixture(t, { duplicate: true })
  const listed = await service.candidates()
  const [result] = await service.donate({ selectionIds: [listed.saves[1].selectionId], consent: true, consentVersion: CONSENT_VERSION, note: '' })
  assert.equal(result.data.status, 'duplicate')
  assert.equal(result.data.multiplayer, true)
  assert.ok(!requests.some(r => r.options.method === 'PUT'))
})

test('a failed upload can be retried and then completes', async t => {
  const { service, directory, control, secrets } = await fixture(t)
  const listed = await service.candidates()
  control.failUpload = true
  const [failed] = await service.donate({ selectionIds: [listed.saves[0].selectionId], consent: true, consentVersion: CONSENT_VERSION, note: '' })
  assert.equal(failed.ok, false)
  assert.equal((await service.list())[0].status, 'failed')
  assert.equal((await fs.readdir(directory)).length, 1)
  assert.equal(secrets.size, 1)
  control.failUpload = false
  const done = await service.retry(failed.id)
  assert.equal(done.status, 'ready')
  assert.deepEqual(await fs.readdir(directory), [])
  assert.equal(secrets.size, 0)
})

test('refuses without consent, unknown selections, too many saves and unverifiable copies', async t => {
  const { service, directory, control } = await fixture(t)
  const listed = await service.candidates()
  const ids = listed.saves.map(save => save.selectionId)
  await assert.rejects(service.donate({ selectionIds: ids, consent: false, consentVersion: CONSENT_VERSION }), /accept/)
  await assert.rejects(service.donate({ selectionIds: ids, consent: true, consentVersion: 'old' }), /accept/)
  await assert.rejects(service.donate({ selectionIds: ['nope'], consent: true, consentVersion: CONSENT_VERSION }), /changed/)
  await assert.rejects(service.donate({ selectionIds: Array(6).fill(0).map((_, i) => `id-${i}`), consent: true, consentVersion: CONSENT_VERSION }), /between 1 and 5/)
  control.badHash = true
  const [result] = await service.donate({ selectionIds: [ids[0]], consent: true, consentVersion: CONSENT_VERSION })
  assert.equal(result.ok, false)
  assert.match(result.error, /verified/)
  assert.deepEqual(await fs.readdir(directory), [])
})

test('prepare is told the size and time of the save the player saw', async t => {
  const { service, prepareInputs } = await fixture(t)
  const listed = await service.candidates()
  await service.donate({ selectionIds: [listed.saves[1].selectionId], consent: true, consentVersion: CONSENT_VERSION })
  assert.equal(prepareInputs.length, 1)
  assert.equal(path.basename(prepareInputs[0].path), 'b.sav')
  assert.equal(prepareInputs[0].expected_size, 40)
  assert.equal(prepareInputs[0].expected_modified_at, 1)
})

test('a donation interrupted mid-upload is offered for retry', async t => {
  const { service, directory, secrets, state } = await fixture(t)
  const id = crypto.randomUUID()
  const bytes = Buffer.from('PK\x03\x04interrupted copy')
  await fs.mkdir(directory, { recursive: true })
  await fs.writeFile(path.join(directory, `${id}.sav`), bytes)
  secrets.set(`saveDonationToken-${id}`, 'a'.repeat(64))
  state.set('saveDonations', [{ id, sha256: sha(bytes), sizeBytes: bytes.length, createdAt: Date.now(), status: 'pending', playerCount: 1, multiplayer: false, note: '' }])
  const [record] = await service.list()
  assert.equal(record.status, 'failed')
  assert.match(record.error, /interrupted/)
  assert.equal((await service.retry(id)).status, 'ready')
  assert.deepEqual(await fs.readdir(directory), [])
})

test('donations are unavailable when the service does not accept them', async t => {
  const { service } = await fixture(t, { enabled: false })
  await assert.rejects(service.candidates(), /unavailable/)
})

test('the invitation card shows until dismissed, and never in suppressed test profiles', async () => {
  const values = new Map()
  const store = { get: (key, fallback) => values.get(key) ?? fallback, set: (key, value) => values.set(key, value) }
  const base = { directory: os.tmpdir(), store, getSecret: () => null, setSecret: () => {}, listCandidates: async () => ({}), prepare: async () => ({}) }
  const service = createSaveDonationService(base)
  assert.deepEqual(await service.promptState(), { show: true })
  await service.dismissPrompt()
  assert.deepEqual(await service.promptState(), { show: false })
  values.clear()
  assert.deepEqual(await createSaveDonationService({ ...base, suppressPrompt: true }).promptState(), { show: false })
})
