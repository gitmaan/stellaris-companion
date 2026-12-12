const test = require('node:test')
const assert = require('node:assert/strict')
const { EventEmitter } = require('node:events')

const { createBackendClient, BackendApiError } = require('../main/backendClient')
const { registerBackendIpcHandlers } = require('../main/ipc/backend')
const { createChatGPTBridge } = require('../main/chatgptBridge')

function makeSseResponse(chunks, status = 200, headers = { 'content-type': 'text/event-stream' }) {
  const encoder = new TextEncoder()
  const stream = new ReadableStream({
    async start(controller) {
      for (const chunk of chunks) {
        controller.enqueue(encoder.encode(chunk))
      }
      controller.close()
    },
  })
  return new Response(stream, { status, headers })
}

test('streamBackendSse parses split frames, ignores keepalive comments, and maps HTTP errors', async () => {
  const events = []
  const client = createBackendClient({
    host: '127.0.0.1',
    getPort: () => 8765,
    getAuthToken: () => 'tok',
    fetchImpl: async (url, options) => {
      assert.equal(url, 'http://127.0.0.1:8765/api/chat/stream')
      assert.equal(options.headers.Authorization, 'Bearer tok')
      assert.equal(options.headers.Accept, 'text/event-stream')
      return makeSseResponse([
        ': keepalive\n\nevent: delta\ndata: {"delta":"Hel',
        'lo "}\n\nevent: delta\ndata: {"delta":"world"}\n\n',
        'event: done\ndata: {"text":"Hello world"}\n\n',
      ])
    },
  })

  await client.streamBackendSse('/api/chat/stream', {
    method: 'POST',
    body: '{}',
    onEvent: (ev) => events.push(ev),
  })

  assert.deepEqual(events, [
    { event: 'delta', data: { delta: 'Hello ' } },
    { event: 'delta', data: { delta: 'world' } },
    { event: 'done', data: { text: 'Hello world' } },
  ])

  const errClient = createBackendClient({
    host: '127.0.0.1',
    getPort: () => 8765,
    getAuthToken: () => 'tok',
    fetchImpl: async () =>
      new Response(
        JSON.stringify({ detail: { error: 'Not ready', code: 'BRIEFING_NOT_READY', retry_after_ms: 2000 } }),
        { status: 503, headers: { 'content-type': 'application/json' } },
      ),
  })

  await assert.rejects(
    () => errClient.streamBackendSse('/api/chat/stream', { method: 'POST', body: '{}' }),
    (err) => err instanceof BackendApiError && err.code === 'BRIEFING_NOT_READY' && err.retryAfterMs === 2000,
  )
})

test('backend:chat-stream forwards deltas, resolves done, and backend:chat-cancel aborts active stream', async () => {
  const handlers = new Map()
  const ipcMain = {
    handle: (channel, fn) => handlers.set(channel, fn),
  }
  const sent = []
  const sender = Object.assign(new EventEmitter(), {
    id: 42,
    isDestroyed: () => false,
    send: (channel, payload) => sent.push({ channel, payload }),
  })
  const otherSender = Object.assign(new EventEmitter(), {
    id: 99,
    isDestroyed: () => false,
    send: () => {},
  })

  let capturedSignal = null
  let resolveSlowStream = null
  let slowMode = false

  registerBackendIpcHandlers({
    ipcMain,
    validateSender: () => {},
    callBackendApiEnvelope: async () => ({ ok: true, data: {} }),
    getResolvedLanguage: () => 'en',
    streamBackendSse: async (_endpoint, { signal, onEvent }) => {
      capturedSignal = signal
      onEvent({ event: 'delta', data: { delta: 'Part 1 ' } })
      if (slowMode) {
        await new Promise((resolve, reject) => {
          resolveSlowStream = resolve
          signal.addEventListener('abort', () => {
            const err = new Error('Aborted')
            err.name = 'AbortError'
            reject(err)
          })
        })
        return
      }
      onEvent({ event: 'reset', data: {} })
      onEvent({ event: 'delta', data: { delta: 'Final answer' } })
      onEvent({ event: 'done', data: { text: 'Final answer', history_saved: true } })
    },
  })

  // 1. Happy path
  const okRes = await handlers.get('backend:chat-stream')({ sender }, {
    stream_id: 'stream-1',
    message: 'Status?',
  })
  assert.equal(okRes.ok, true)
  assert.equal(okRes.data.text, 'Final answer')
  assert.deepEqual(sent.map((m) => m.payload), [
    { stream_id: 'stream-1', type: 'delta', delta: 'Part 1 ' },
    { stream_id: 'stream-1', type: 'reset' },
    { stream_id: 'stream-1', type: 'delta', delta: 'Final answer' },
  ])

  // 2. Cancel path + sender ownership enforcement
  slowMode = true
  const inflight = handlers.get('backend:chat-stream')({ sender }, {
    stream_id: 'stream-2',
    message: 'Long question',
  })
  await new Promise((r) => setImmediate(r))

  // A different sender cannot cancel sender 42's stream
  const deniedCancel = await handlers.get('backend:chat-cancel')({ sender: otherSender }, {
    stream_id: 'stream-2',
  })
  assert.equal(deniedCancel.data.cancelled, false)
  assert.equal(capturedSignal.aborted, false)

  // Owning sender cancels stream
  const cancelRes = await handlers.get('backend:chat-cancel')({ sender }, {
    stream_id: 'stream-2',
  })
  assert.equal(cancelRes.ok, true)
  assert.equal(cancelRes.data.cancelled, true)
  assert.equal(capturedSignal.aborted, true)

  const abortedResult = await inflight
  assert.equal(abortedResult.ok, false)
  assert.equal(abortedResult.code, 'REQUEST_CANCELLED')
  if (resolveSlowStream) resolveSlowStream()

  // 3. Stop-vs-done race: when done already arrived, abort still returns doneData
  let triggerDoneThenAbort = null
  registerBackendIpcHandlers({
    ipcMain,
    validateSender: () => {},
    callBackendApiEnvelope: async () => ({ ok: true, data: {} }),
    getResolvedLanguage: () => 'en',
    streamBackendSse: async (_endpoint, { signal, onEvent }) => {
      onEvent({ event: 'done', data: { text: 'Committed answer', history_saved: true, turn_id: 't-1' } })
      await new Promise((resolve) => {
        triggerDoneThenAbort = () => {
          signal.addEventListener('abort', resolve, { once: true })
        }
        triggerDoneThenAbort()
      })
    },
  })
  const racing = handlers.get('backend:chat-stream')({ sender }, {
    stream_id: 'stream-race',
    message: 'Race me',
  })
  await new Promise((r) => setImmediate(r))
  await handlers.get('backend:chat-cancel')({ sender }, { stream_id: 'stream-race' })
  const raceResult = await racing
  assert.equal(raceResult.ok, true)
  assert.equal(raceResult.data.turn_id, 't-1')

  // 4. Reload (did-start-navigation) and duplicate stream_id ownership enforcement
  let reloadSignal = null
  registerBackendIpcHandlers({
    ipcMain,
    validateSender: () => {},
    callBackendApiEnvelope: async () => ({ ok: true, data: {} }),
    getResolvedLanguage: () => 'en',
    streamBackendSse: async (_endpoint, { signal }) => {
      reloadSignal = signal
      await new Promise((_resolve, reject) => {
        signal.addEventListener('abort', () => {
          const err = new Error('Aborted')
          err.name = 'AbortError'
          reject(err)
        })
      })
    },
  })
  const reloadSender = Object.assign(new EventEmitter(), {
    id: 77,
    isDestroyed: () => false,
    send: () => {},
  })
  const reloadInflight = handlers.get('backend:chat-stream')({ sender: reloadSender }, {
    stream_id: 'stream-reload',
    message: 'Reload test',
  })
  await new Promise((r) => setImmediate(r))
  // Different sender attempting to reuse stream_id gets STREAM_ID_CONFLICT
  const conflict = await handlers.get('backend:chat-stream')({ sender: otherSender }, {
    stream_id: 'stream-reload',
    message: 'Hijack',
  })
  assert.equal(conflict.ok, false)
  assert.equal(conflict.code, 'STREAM_ID_CONFLICT')
  assert.equal(reloadSignal.aborted, false)

  // Main-frame navigation cancels the stream cleanly
  reloadSender.emit('did-start-navigation', {}, 'http://localhost', false, true)
  const reloadResult = await reloadInflight
  assert.equal(reloadResult.ok, false)
  assert.equal(reloadResult.code, 'REQUEST_CANCELLED')
})

test('ChatGPT bridge /generate-stream streams deltas and aborts upstream on client disconnect', async () => {
  let upstreamAborted = false
  let releaseSecondChunk = null
  const secondChunkReady = new Promise((r) => { releaseSecondChunk = r })
  let holdStream = false

  const service = {
    generate: async (_payload, { onDelta, signal } = {}) => {
      if (signal) {
        signal.addEventListener('abort', () => { upstreamAborted = true })
      }
      onDelta?.('Alpha ')
      if (holdStream) {
        await secondChunkReady
        if (signal?.aborted) {
          throw new Error('aborted')
        }
      }
      onDelta?.('Beta')
      return { text: 'Alpha Beta', model: 'gpt-6.1-terra', schemaFallbackUsed: false }
    },
  }

  const bridge = createChatGPTBridge(service)
  await bridge.start()
  const { url, token } = bridge.connection()
  try {
    // 1. Streaming happy path
    const res = await fetch(`${url}/generate-stream`, {
      method: 'POST',
      headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
      body: JSON.stringify({ instructions: 'Advise', input: 'Hello' }),
    })
    assert.equal(res.status, 200)
    const text = await res.text()
    assert.match(text, /event: delta\ndata: \{"delta":"Alpha "\}/)
    assert.match(text, /event: delta\ndata: \{"delta":"Beta"\}/)
    assert.match(text, /event: done\ndata: \{"text":"Alpha Beta"/)

    // 2. Client disconnect aborts upstream signal
    holdStream = true
    const ac = new AbortController()
    const res2 = await fetch(`${url}/generate-stream`, {
      method: 'POST',
      headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
      body: JSON.stringify({ instructions: 'Advise', input: 'Hold' }),
      signal: ac.signal,
    })
    const reader = res2.body.getReader()
    const first = await reader.read()
    assert.match(new TextDecoder().decode(first.value), /Alpha/)
    ac.abort()
    await reader.cancel().catch(() => {})
    for (let i = 0; i < 20 && !upstreamAborted; i += 1) {
      await new Promise((r) => setTimeout(r, 10))
    }
    releaseSecondChunk()
    assert.equal(upstreamAborted, true)
  } finally {
    bridge.close()
  }
})

function openChatStream(start) {
  const encoder = new TextEncoder()
  let cancelled = false
  const client = createBackendClient({
    host: '127.0.0.1', getPort: () => 8765, getAuthToken: () => 'test',
    fetchImpl: async () => new Response(new ReadableStream({
      start(controller) { start(data => controller.enqueue(encoder.encode(data))) },
      cancel() {
        cancelled = true
        // Simulate a server which never acknowledges closing the stream.
        return new Promise(() => {})
      },
    })),
  })
  return { client, cancelled: () => cancelled }
}

for (const event of ['done', 'error']) {
  test(`chat settles immediately on ${event} without waiting for EOF or cancel acknowledgement`, { timeout: 1500 }, async () => {
    const data = event === 'done' ? { text: 'Ready' } : { error: 'Unavailable' }
    const { client, cancelled } = openChatStream(send => {
      send(`event: ${event}\r\ndata: ${JSON.stringify(data)}\r`)
      send('\n\r\nevent: delta\ndata: {"delta":"late"}\n\n')
    })
    const events = []
    await client.streamBackendSse('/api/chat/stream', { onEvent: frame => events.push(frame) })
    assert.deepEqual(events, [{ event, data }])
    assert.ok(cancelled())
  })
}

test('invalid terminal objects cannot commit a malformed turn', async () => {
  const { client } = openChatStream(send => send('event: done\ndata: {}\n\n'))
  await assert.rejects(client.streamBackendSse('/api/chat/stream'), { code: 'PROVIDER_INVALID_RESPONSE' })
})

test('first-answer and idle deadlines ignore heartbeats and empty deltas', { timeout: 2000 }, async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  for (const started of [false, true]) {
    let send
    const { client, cancelled } = openChatStream(push => { send = push })
    const deltas = []
    const pending = client.streamBackendSse('/api/chat/stream', {
      firstContentTimeoutMs: 1000, idleTimeoutMs: 100, onEvent: frame => deltas.push(frame),
    })
    const rejected = assert.rejects(pending, { code: 'PROVIDER_TIMEOUT' })
    await new Promise(resolve => setImmediate(resolve))
    if (started) {
      for (let i = 0; i < 15; i++) {
        t.mock.timers.tick(90)
        send('event: delta\ndata: {"delta":"progress"}\n\n')
        await new Promise(resolve => setImmediate(resolve))
      }
      assert.equal(deltas.length, 15)
    }
    t.mock.timers.tick(started ? 99 : 999)
    send(': keepalive\n\nevent: delta\ndata: {"delta":" "}\n\n')
    await new Promise(resolve => setImmediate(resolve))
    assert.equal(cancelled(), false)
    t.mock.timers.tick(1)
    await rejected
    assert.ok(cancelled())
  }
})

test('one recovery reset restarts the first-content timer without allowing endless resets', { timeout: 2000 }, async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  for (const completes of [true, false]) {
    let send
    const { client, cancelled } = openChatStream(push => { send = push })
    const events = []
    const pending = client.streamBackendSse('/api/chat/stream', {
      firstContentTimeoutMs: 1000, idleTimeoutMs: 100, onEvent: frame => events.push(frame.event),
    })
    const outcome = completes ? assert.doesNotReject(pending) : assert.rejects(pending, { code: 'PROVIDER_TIMEOUT' })
    send('event: delta\ndata: {"delta":"first"}\n\nevent: reset\ndata: {}\n\n')
    await new Promise(resolve => setImmediate(resolve))
    t.mock.timers.tick(900)
    assert.equal(cancelled(), false)
    if (completes) {
      send('event: delta\ndata: {"delta":"second"}\n\nevent: done\ndata: {"text":"second"}\n\n')
    } else {
      send('event: reset\ndata: {}\n\n: ping\n\n')
      await new Promise(resolve => setImmediate(resolve))
      t.mock.timers.tick(100)
    }
    await outcome
    if (completes) assert.deepEqual(events, ['delta', 'reset', 'delta', 'done'])
  }
})

test('chat IPC distinguishes deadline expiry from Stop before response headers', { timeout: 2000 }, async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const handlers = new Map()
  const sender = Object.assign(new EventEmitter(), { id: 71, isDestroyed: () => false, send: () => {} })
  const client = createBackendClient({
    host: '127.0.0.1', getPort: () => 8765, getAuthToken: () => 'test',
    fetchImpl: (_, { signal }) => new Promise((_, reject) => {
      signal.addEventListener('abort', () => reject(signal.reason), { once: true })
    }),
  })
  registerBackendIpcHandlers({
    ipcMain: { handle: (key, fn) => handlers.set(key, fn) },
    validateSender: () => {}, getResolvedLanguage: () => 'en',
    callBackendApiEnvelope: async () => ({ ok: true, data: {} }),
    streamBackendSse: (url, args) => client.streamBackendSse(url, { ...args, firstContentTimeoutMs: 50 }),
  })
  for (const cancel of [true, false]) {
    const body = { stream_id: 'early', message: 'Check this' }
    const result = handlers.get('backend:chat-stream')({ sender }, body)
    await new Promise(resolve => setImmediate(resolve))
    if (cancel) await handlers.get('backend:chat-cancel')({ sender }, body)
    else t.mock.timers.tick(50)
    assert.equal((await result).code, cancel ? 'REQUEST_CANCELLED' : 'PROVIDER_TIMEOUT')
  }
})
