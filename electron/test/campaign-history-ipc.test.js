const assert = require('node:assert/strict')
const test = require('node:test')
const { registerBackendIpcHandlers } = require('../main/ipc/backend')

function createHarness({ validateSender = () => {} } = {}) {
  const handlers = new Map()
  const calls = []
  registerBackendIpcHandlers({
    ipcMain: {
      handle(channel, handler) {
        handlers.set(channel, handler)
      },
    },
    validateSender,
    getResolvedLanguage: () => 'de',
    callBackendApiEnvelope: async (url, options) => {
      calls.push({ url, options })
      return { ok: true, data: {} }
    },
  })
  const invoke = (channel, ...args) => handlers.get(channel)({}, ...args)
  return { calls, handlers, invoke }
}

test('backend IPC rejects an invalid sender before calling the backend', async () => {
  const { calls, invoke } = createHarness({
    validateSender: () => {
      throw new Error('Untrusted renderer')
    },
  })

  const result = await invoke('backend:health')

  assert.deepEqual(result, {
    ok: false,
    error: 'Untrusted renderer',
    code: 'IPC_SENDER_INVALID',
  })
  assert.equal(calls.length, 0)
})

test('campaign history IPC uses language-scoped, URL-safe backend routes', async () => {
  const { calls, invoke } = createHarness()
  const saveId = 'campaign/with spaces'

  await invoke('backend:playthroughs', { include_trashed: true })
  await invoke('backend:cached-chronicle', { save_id: saveId })
  await invoke('backend:reset-chronicle', { save_id: saveId })
  await invoke('backend:undo-chronicle-reset', { save_id: saveId })

  assert.equal(calls[0].url, '/api/playthroughs?language=de&include_trashed=true')
  assert.equal(calls[1].url, '/api/playthroughs/campaign%2Fwith%20spaces/chronicle?language=de')
  assert.deepEqual(JSON.parse(calls[2].options.body), { confirm: true, language: 'de' })
  assert.deepEqual(JSON.parse(calls[3].options.body), { language: 'de' })
})

test('permanent deletion is always sent with explicit confirmation', async () => {
  const { calls, invoke } = createHarness()

  await invoke('backend:delete-playthrough', { save_id: 'save-1' })

  assert.deepEqual(calls[0], {
    url: '/api/playthroughs/save-1?confirm=true',
    options: { method: 'DELETE' },
  })
})

test('continuity routes preserve request identity, pagination and expected revision', async () => {
  const { calls, invoke } = createHarness()
  await invoke('backend:chat', { message: 'What about the second option?', save_id: 'campaign/1', conversation_id: 'chat-1', request_id: 'request-1' })
  assert.deepEqual(JSON.parse(calls[0].options.body), { message: 'What about the second option?', save_id: 'campaign/1', conversation_id: 'chat-1', request_id: 'request-1', model: null, model_routing_mode: null, language: 'de' })
  await invoke('backend:conversation', { save_id: 'campaign/1', conversation_id: 'chat/1', before_turn_id: 'turn 2' })
  assert.equal(calls[1].url, '/api/playthroughs/campaign%2F1/conversations/chat%2F1?limit=150&before_turn_id=turn+2')
  await invoke('backend:edit-chapter', { save_id: 'campaign/1', chapter_number: 2, expected_revision: 'revision-1', title: 'Title', narrative: 'Text' })
  assert.equal(calls[2].options.method, 'PUT')
  assert.deepEqual(JSON.parse(calls[2].options.body), { expected_revision: 'revision-1', title: 'Title', narrative: 'Text', language: 'de' })
  await invoke('backend:undo-chapter', { save_id: 'campaign/1', chapter_number: 2, expected_revision: 'revision-2' })
  assert.deepEqual(JSON.parse(calls[3].options.body), { expected_revision: 'revision-2', language: 'de' })
})

test('backend IPC removes dead backend:status, wires retry-ingestion, and scopes chronicle custom instructions', async () => {
  const { calls, handlers, invoke } = createHarness()

  assert.equal(handlers.has('backend:status'), false)

  await invoke('backend:retry-ingestion')
  assert.deepEqual(calls[0], {
    url: '/api/ingestion/retry',
    options: { method: 'POST' },
  })

  // get-chronicle-custom supports string, { saveId }, { save_id }, and empty
  await invoke('backend:get-chronicle-custom', 'save/a b')
  await invoke('backend:get-chronicle-custom', { saveId: 'save/c' })
  await invoke('backend:get-chronicle-custom', { save_id: 'save/d' })
  await invoke('backend:get-chronicle-custom')
  assert.equal(calls[1].url, '/api/chronicle-custom-instructions?save_id=save%2Fa%20b')
  assert.equal(calls[2].url, '/api/chronicle-custom-instructions?save_id=save%2Fc')
  assert.equal(calls[3].url, '/api/chronicle-custom-instructions?save_id=save%2Fd')
  assert.equal(calls[4].url, '/api/chronicle-custom-instructions')

  // set-chronicle-custom supports positional (text, saveId), camelCase object, snake_case object, and omitted saveId
  await invoke('backend:set-chronicle-custom', 'Epic tone', 'save-1')
  await invoke('backend:set-chronicle-custom', { customInstructions: 'Grim tone', saveId: 'save-2' })
  await invoke('backend:set-chronicle-custom', { custom_instructions: 'Short tone', save_id: 'save-3' })
  await invoke('backend:set-chronicle-custom', { custom_instructions: 'Default tone' })
  assert.deepEqual(JSON.parse(calls[5].options.body), { custom_instructions: 'Epic tone', save_id: 'save-1' })
  assert.deepEqual(JSON.parse(calls[6].options.body), { custom_instructions: 'Grim tone', save_id: 'save-2' })
  assert.deepEqual(JSON.parse(calls[7].options.body), { custom_instructions: 'Short tone', save_id: 'save-3' })
  assert.deepEqual(JSON.parse(calls[8].options.body), { custom_instructions: 'Default tone' })
})

test('backend IPC validates chapter_number/session_id, encodes query params, and wraps throws into canonical envelopes', async () => {
  const { calls, invoke } = createHarness()

  await invoke('backend:session-events', { session_id: 'sess/1?a=b', limit: 25 })
  assert.equal(calls[0].url, '/api/sessions/sess%2F1%3Fa%3Db/events?limit=25')

  const badChapter = await invoke('backend:edit-chapter', {
    save_id: 'save-1',
    chapter_number: '1/../99',
    expected_revision: 'r1',
    title: 'T',
    narrative: 'N',
  })
  assert.equal(badChapter.ok, false)
  assert.equal(badChapter.code, 'IPC_HANDLER_ERROR')

  const zeroChapter = await invoke('backend:undo-chapter', {
    save_id: 'save-1',
    chapter_number: 0,
    expected_revision: 'r1',
  })
  assert.equal(zeroChapter.ok, false)
  assert.equal(zeroChapter.code, 'IPC_HANDLER_ERROR')

  const badLimit = await invoke('backend:session-events', { session_id: 'sess-1', limit: '10&evil=1' })
  assert.equal(badLimit.ok, false)
  assert.equal(badLimit.code, 'IPC_HANDLER_ERROR')

  // Only the valid first session-events call should have reached backendClient
  assert.equal(calls.length, 1)
})
