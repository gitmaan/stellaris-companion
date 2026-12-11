const fs = require('node:fs')
const fsp = require('node:fs/promises')
const path = require('node:path')
const crypto = require('node:crypto')

// Must match the feedback service's donation consent version.
const CONSENT_VERSION = 'save-donation-2026-12-11'
const MAX_BYTES = 50 * 1024 * 1024
const MAX_PER_DONATION = 5
const UPLOAD_WINDOW_MS = 3600000
const MAX_RECORDS = 50
const UUID = /^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$/
const SHA256 = /^[a-f0-9]{64}$/

const text = (value, length) => typeof value === 'string' ? value.replace(/[\x00-\x1f\x7f]/g, '').slice(0, length) : ''

/**
 * Donated saves for the maintainer's test collection.
 *
 * The backend writes a copy of each chosen save with player names replaced into
 * this service's staging folder; only that copy is uploaded. Donations have no
 * delete credential: the upload token is kept only until the upload finishes.
 */
function createSaveDonationService({ directory, store, getSecret, setSecret, listCandidates, prepare, appVersion = '', suppressPrompt = false, fetchImpl = globalThis.fetch, notify = () => {}, baseUrl = 'https://feedback.galacticfilingcabinet.com' }) {
  const selections = new Map()
  const active = new Set()
  const file = id => {
    if (!UUID.test(id)) throw new Error('Invalid donation reference.')
    return path.join(directory, `${id}.sav`)
  }
  const records = () => store.get('saveDonations', []).filter(r => UUID.test(r.id))
  const saveRecord = record => store.set('saveDonations', [...records().filter(r => r.id !== record.id), record].slice(-MAX_RECORDS))
  const secretKey = id => `saveDonationToken-${id}`
  async function request(route, options = {}) {
    const response = await fetchImpl(`${baseUrl}${route}`, { ...options, redirect: 'error', signal: AbortSignal.timeout(120000) })
    const data = await response.json().catch(() => ({}))
    if (!response.ok) {
      const error = new Error(typeof data.error === 'string' ? data.error : `Donation request failed (${response.status}).`)
      error.status = response.status
      throw error
    }
    return data
  }
  async function finish(id) {
    await fsp.rm(file(id), { force: true })
    setSecret(secretKey(id), null)
  }
  async function list() {
    for (const record of records()) {
      if (active.has(record.id) || ['ready', 'duplicate', 'expired'].includes(record.status)) continue
      if (record.createdAt + UPLOAD_WINDOW_MS <= Date.now()) {
        await finish(record.id)
        saveRecord({ ...record, status: 'expired' })
      } else if (record.status === 'pending') {
        // Interrupted (the app closed mid-upload): offer Retry.
        saveRecord({ ...record, status: 'failed', error: 'The upload was interrupted. Retry to send it again.' })
      }
    }
    // Remove staged copies left by an interrupted donation.
    for (const name of await fsp.readdir(directory).catch(() => [])) {
      const id = name.replace(/\.sav$/, '')
      const record = records().find(r => r.id === id)
      if (!UUID.test(id) || active.has(id) || (record && !['ready', 'duplicate', 'expired'].includes(record.status))) continue
      const filename = path.join(directory, name)
      const stat = await fsp.lstat(filename)
      if (stat.isFile() && (record || stat.mtimeMs < Date.now() - UPLOAD_WINDOW_MS)) await fsp.rm(filename)
    }
    return records()
  }
  async function candidates() {
    const capabilities = await request('/save-donations/capabilities')
    if (!capabilities.enabled || capabilities.consentVersion !== CONSENT_VERSION) throw new Error('Save donations are unavailable right now. Please try again later.')
    const { campaign, saves } = await listCandidates()
    selections.clear()
    return {
      campaign: text(campaign, 200),
      consentVersion: CONSENT_VERSION,
      maxSaves: MAX_PER_DONATION,
      saves: (Array.isArray(saves) ? saves : []).filter(s => s && typeof s.path === 'string' && s.sizeBytes <= MAX_BYTES).map(({ path: savePath, ...preview }) => {
        const selectionId = crypto.randomUUID()
        // The preview's size and time go with the path, so a save replaced since is refused.
        selections.set(selectionId, { path: savePath, sizeBytes: preview.sizeBytes, modifiedAt: preview.modifiedAt })
        return { ...preview, selectionId }
      }),
    }
  }
  async function upload(id) {
    if (active.has(id)) throw new Error('This donation is already being sent.')
    const record = records().find(r => r.id === id)
    if (!record) throw new Error('Donation not found.')
    if (['ready', 'duplicate'].includes(record.status)) return record
    if (record.createdAt + UPLOAD_WINDOW_MS <= Date.now()) throw new Error('This donation expired. Donate the save again.')
    const token = getSecret(secretKey(id))
    if (!token) throw new Error('This donation can no longer be sent from this device. Donate the save again.')
    active.add(id)
    try {
      notify({ id, stage: 'register', percent: 0 })
      const registered = await request('/save-donations', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ id, token, sha256: record.sha256, sizeBytes: record.sizeBytes, consent: true, consentVersion: CONSENT_VERSION, gameVersion: record.gameVersion, gameDate: record.gameDate, empireName: record.empireName, multiplayer: record.multiplayer, playerCount: record.playerCount, note: record.note, appVersion }) })
      let status = registered.status
      if (status !== 'duplicate') {
        if (registered.id !== id) throw new Error('The server did not confirm this donation. Retry to send it again.')
        notify({ id, stage: 'upload', percent: 0 })
        const body = fs.createReadStream(file(id))
        async function* chunks() {
          let sent = 0
          for await (const chunk of body) {
            sent += chunk.length
            notify({ id, stage: 'upload', percent: Math.min(99, Math.floor(sent / record.sizeBytes * 100)) })
            yield chunk
          }
        }
        try {
          status = (await request(`/save-donations/${id}`, { method: 'PUT', headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/octet-stream', 'Content-Length': String(record.sizeBytes) }, body: chunks(), duplex: 'half' })).status
        } finally { body.destroy() }
        if (!['ready', 'duplicate'].includes(status)) throw new Error('The upload was not confirmed. Retry to send it again.')
      }
      const done = { ...record, status, error: undefined }
      saveRecord(done)
      await finish(id)
      notify({ id, stage: 'complete', percent: 100 })
      return done
    } catch (error) {
      saveRecord({ ...record, status: 'failed', error: error.message })
      throw error
    } finally { active.delete(id) }
  }
  async function verify(id, prepared) {
    const hash = crypto.createHash('sha256')
    let size = 0
    for await (const chunk of fs.createReadStream(file(id))) { size += chunk.length; hash.update(chunk) }
    if (size !== prepared.sizeBytes || size > MAX_BYTES || hash.digest('hex') !== prepared.sha256 || !SHA256.test(prepared.sha256)) throw new Error('The prepared save could not be verified. Try again.')
  }
  async function donate({ selectionIds, consent, consentVersion, note } = {}) {
    if (consent !== true || consentVersion !== CONSENT_VERSION) throw new Error('Review and accept the donation terms first.')
    if (!Array.isArray(selectionIds) || selectionIds.length < 1 || selectionIds.length > MAX_PER_DONATION || new Set(selectionIds).size !== selectionIds.length) throw new Error(`Choose between 1 and ${MAX_PER_DONATION} saves.`)
    const chosen = selectionIds.map(id => selections.get(id))
    if (chosen.some(p => !p)) throw new Error('The list of saves changed. Open it again.')
    for (const id of selectionIds) selections.delete(id)
    await fsp.mkdir(directory, { recursive: true, mode: 0o700 })
    const results = []
    for (const selection of chosen) {
      const id = crypto.randomUUID()
      active.add(id)
      let record
      try {
        notify({ id, stage: 'prepare', percent: 0 })
        const prepared = await prepare({
          path: selection.path,
          destination: file(id),
          ...(Number.isSafeInteger(selection.sizeBytes) && { expected_size: selection.sizeBytes }),
          ...(Number.isSafeInteger(selection.modifiedAt) && { expected_modified_at: selection.modifiedAt }),
        })
        await verify(id, prepared)
        setSecret(secretKey(id), crypto.randomBytes(32).toString('hex'))
        record = { id, sha256: prepared.sha256, sizeBytes: prepared.sizeBytes, empireName: text(prepared.empireName, 200), gameDate: text(prepared.gameDate, 32), gameVersion: text(prepared.gameVersion, 80), multiplayer: prepared.multiplayer === true, playerCount: Number.isSafeInteger(prepared.playerCount) ? Math.min(64, Math.max(0, prepared.playerCount)) : 0, note: typeof note === 'string' ? note.replace(/[\x00-\x09\x0b-\x1f\x7f]/g, '').slice(0, 500) : '', createdAt: Date.now(), status: 'pending' }
        saveRecord(record)
      } catch (error) {
        await finish(id)
        results.push({ ok: false, error: error.message })
        continue
      } finally { active.delete(id) }
      try { results.push({ ok: true, data: await upload(id) }) }
      catch (error) { results.push({ ok: false, id, error: error.message }) }
    }
    return results
  }
  // The one-time invitation card. Automated test profiles never show it unless asked.
  const promptState = async () => ({ show: !suppressPrompt && store.get('saveDonationPromptDismissed') !== true })
  const dismissPrompt = async () => { store.set('saveDonationPromptDismissed', true) }
  return { candidates, donate, retry: upload, list, promptState, dismissPrompt }
}

function registerSaveDonationIpc({ ipcMain, validateSender, service }) {
  for (const method of ['candidates', 'donate', 'retry', 'list', 'promptState', 'dismissPrompt']) {
    ipcMain.handle(`save-donations:${method}`, async (event, input) => {
      validateSender(event)
      try { return { ok: true, data: await service[method](input) } }
      catch (error) { return { ok: false, error: error.message || 'Save donation failed.' } }
    })
  }
}

module.exports = { createSaveDonationService, registerSaveDonationIpc, CONSENT_VERSION }
