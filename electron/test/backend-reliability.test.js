const assert = require('node:assert/strict')
const { EventEmitter } = require('node:events')
const test = require('node:test')

const { createBackendClient } = require('../main/backendClient')
const {
  createBackendReadyWatcher,
  createRestartSerializer,
  parseBackendReadyLine,
  terminateChildProcess,
  validateBackendHealthResponse,
} = require('../main/backendLifecycle')
const { createHealthCheckManager } = require('../main/healthcheck')
const { sanitizeWindowBounds } = require('../main/windowBounds')

test('backendClient timeout aborts stalled response.text() body reads', async () => {
  const client = createBackendClient({
    host: '127.0.0.1',
    getPort: () => 8742,
    getAuthToken: () => 'tok',
    fetchImpl: async (_url, options) => ({
      ok: true,
      status: 200,
      text: () => new Promise((_resolve, reject) => {
        options.signal.addEventListener('abort', () => {
          const err = new Error('The operation was aborted')
          err.name = 'AbortError'
          reject(err)
        })
      }),
    }),
  })

  await assert.rejects(
    client.callBackendApiOrThrow('/api/health', { timeoutMs: 25 }),
    (err) => err.name === 'AbortError',
  )
})

test('healthcheck deduplicates unchanged backend-status payloads and resends on change or new window', async () => {
  const sent = []
  let healthResponse = { status: 'ok', save_loaded: true, game_date: '2200.01.01' }
  let currentWindow = {
    isDestroyed: () => false,
    webContents: { send: (ch, payload) => sent.push({ win: 1, ch, payload }) },
  }

  const manager = createHealthCheckManager({
    checkBackendHealth: async () => ({ ...healthResponse }),
    getMainWindow: () => currentWindow,
    getBackendConfigured: () => true,
    onStatusPayload: () => {},
    updateTrayMenu: () => {},
    intervalMs: 15,
    failThreshold: 2,
  })

  manager.start()
  await new Promise((r) => setTimeout(r, 55))
  // Despite multiple ticks with identical payload, only sent once!
  assert.equal(sent.length, 1)

  // Changing a field triggers a second push
  healthResponse = { status: 'ok', save_loaded: true, game_date: '2201.01.01' }
  await new Promise((r) => setTimeout(r, 35))
  assert.equal(sent.length, 2)
  assert.equal(sent[1].payload.game_date, '2201.01.01')

  // Recreated window (new webContents) receives current status immediately on next tick
  currentWindow = {
    isDestroyed: () => false,
    webContents: { send: (ch, payload) => sent.push({ win: 2, ch, payload }) },
  }
  await new Promise((r) => setTimeout(r, 35))
  assert.equal(sent.length, 3)
  assert.equal(sent[2].win, 2)

  manager.stop()
})

test('sanitizeWindowBounds keeps visible bounds and resets off-screen or corrupt bounds', () => {
  const displays = [
    { workArea: { x: 0, y: 0, width: 1920, height: 1080 } },
  ]

  assert.deepEqual(
    sanitizeWindowBounds({ x: 100, y: 120, width: 1100, height: 750 }, displays),
    { x: 100, y: 120, width: 1100, height: 750 },
  )

  // Disconnected second monitor to the right -> drop x/y so OS centers on primary display
  assert.deepEqual(
    sanitizeWindowBounds({ x: 2200, y: 100, width: 1000, height: 700 }, displays),
    { x: undefined, y: undefined, width: 1000, height: 700 },
  )

  // Barely overlapping 10px edge -> reset position
  assert.deepEqual(
    sanitizeWindowBounds({ x: 1910, y: 100, width: 1000, height: 700 }, displays),
    { x: undefined, y: undefined, width: 1000, height: 700 },
  )

  // Corrupt dimensions below minimum fall back to defaults
  assert.deepEqual(
    sanitizeWindowBounds({ x: NaN, y: undefined, width: 100, height: -5 }, displays),
    { x: undefined, y: undefined, width: 1000, height: 700 },
  )
})

test('restart serializer enforces latest-settings-wins and aborts when quitting', async () => {
  const events = []
  let quitting = false
  const serializer = createRestartSerializer({
    stopBackend: async () => {
      events.push('stop')
      await new Promise((r) => setTimeout(r, 15))
    },
    startBackend: (settings) => {
      events.push(`start:${settings.tag}`)
    },
    startHealthCheck: () => {
      events.push('health')
    },
    isQuitting: () => quitting,
    restartDelayMs: 15,
  })

  const p1 = serializer.restart({ tag: 'v1' })
  const p2 = serializer.restart({ tag: 'v2' })
  const p3 = serializer.restart({ tag: 'v3' })
  assert.equal(p1, p2)
  assert.equal(p2, p3)
  await p3

  assert.deepEqual(events, ['stop', 'stop', 'start:v3', 'health'])

  // If quitting begins mid-restart, no new backend is spawned
  events.length = 0
  const pQuit = serializer.restart({ tag: 'v4' })
  quitting = true
  await pQuit
  assert.equal(events.some((e) => e.startsWith('start:')), false)
})

test('terminateChildProcess escalates from SIGTERM to SIGKILL on Unix when child hangs', async () => {
  const signals = []
  const fakeChild = new EventEmitter()
  fakeChild.pid = 43210
  fakeChild.exitCode = null
  fakeChild.signalCode = null
  fakeChild.kill = (sig) => {
    signals.push(`direct:${sig}`)
  }

  await terminateChildProcess(fakeChild, {
    platform: 'linux',
    sigtermTimeoutMs: 20,
    sigkillTimeoutMs: 50,
    killProcessGroup: (pid, signal) => {
      signals.push(`pg:${pid}:${signal}`)
      if (signal === 'SIGKILL') {
        fakeChild.signalCode = 'SIGKILL'
        setImmediate(() => fakeChild.emit('exit', null, 'SIGKILL'))
      }
    },
  })

  assert.deepEqual(signals, ['pg:43210:SIGTERM', 'pg:43210:SIGKILL'])
})

test('backendClient refuses calls cleanly when backend port is unavailable', async () => {
  let called = false
  const client = createBackendClient({
    host: '127.0.0.1',
    getPort: () => null,
    getAuthToken: () => 'tok',
    fetchImpl: async () => {
      called = true
      throw new Error('should not fetch without a valid port')
    },
  })

  await assert.rejects(
    client.callBackendApiOrThrow('/api/health'),
    (err) => err.code === 'BACKEND_UNAVAILABLE',
  )
  assert.equal(called, false)
})

test('backendClient turns FastAPI 422 validation errors into a friendly message without echoing input', async () => {
  const secretText = 'PRIVATE-PLAYER-TEXT '.repeat(1700)
  const validationBody = (items) => async () => ({
    ok: false,
    status: 422,
    text: async () => JSON.stringify({ detail: items }),
  })
  const makeClient = (fetchImpl) => createBackendClient({
    host: '127.0.0.1',
    getPort: () => 8742,
    getAuthToken: () => 'tok',
    fetchImpl,
  })

  const tooLong = makeClient(validationBody([{
    type: 'string_too_long',
    loc: ['body', 'message'],
    msg: 'String should have at most 32000 characters',
    input: secretText,
    ctx: { max_length: 32000 },
  }]))
  const envelope = await tooLong.callBackendApiEnvelope('/api/chat', {
    method: 'POST',
    body: JSON.stringify({ message: secretText }),
  })
  assert.equal(envelope.ok, false)
  assert.equal(envelope.http_status, 422)
  assert.equal(envelope.code, 'MESSAGE_TOO_LONG')
  assert.match(envelope.error, /too long/)
  assert.match(envelope.error, /32000/)
  assert.equal(envelope.details.max_length, 32000)
  assert.doesNotMatch(JSON.stringify(envelope), /PRIVATE-PLAYER-TEXT/)
  assert.doesNotMatch(envelope.error, /detail|\[\{/)

  const otherInvalid = makeClient(validationBody([
    { type: 'string_too_short', loc: ['body', 'message'], msg: 'String should have at least 1 character', input: '' },
    { type: 'missing', loc: ['body', 'expected_revision'], msg: 'Field required', input: { message: secretText } },
  ]))
  await assert.rejects(
    otherInvalid.callBackendApiOrThrow('/api/chat', { method: 'POST' }),
    (err) => {
      assert.equal(err.httpStatus, 422)
      assert.equal(err.code, 'INVALID_REQUEST')
      assert.equal(
        err.message,
        'The request was not valid (message: String should have at least 1 character; expected_revision: Field required).',
      )
      assert.doesNotMatch(JSON.stringify(err.details), /PRIVATE-PLAYER-TEXT/)
      return true
    },
  )
})

test('backend ready watcher parses chunked stdout, verifies instance nonce, and rejects early exit', async () => {
  assert.equal(parseBackendReadyLine('STELLARIS_BACKEND_READY {bad'), null)
  assert.equal(parseBackendReadyLine('STELLARIS_BACKEND_READY {"port":0}'), null)
  assert.deepEqual(
    parseBackendReadyLine('STELLARIS_BACKEND_READY {"host":"127.0.0.1","port":51234,"pid":99,"instance_nonce":"n1"}'),
    { host: '127.0.0.1', port: 51234, pid: 99, instanceNonce: 'n1' },
  )

  const child = new EventEmitter()
  child.stdout = new EventEmitter()
  const readyPromise = createBackendReadyWatcher({
    expectedNonce: 'nonce-good',
    timeoutMs: 1000,
    child,
  })

  // Mismatched nonce line is ignored; chunked matching line resolves
  child.stdout.emit('data', Buffer.from('INFO: starting\nSTELLARIS_BACKEND_READY {"port":4444,"instance_nonce":"nonce-wrong"}\n'))
  child.stdout.emit('data', Buffer.from('STELLARIS_BACKEND_READY {"port":55'))
  child.stdout.emit('data', Buffer.from('666,"instance_nonce":"nonce-good","pid":77}\n'))

  const ready = await readyPromise
  assert.deepEqual(ready, { host: '127.0.0.1', port: 55666, pid: 77, instanceNonce: 'nonce-good' })

  assert.throws(
    () => validateBackendHealthResponse({ status: 'ok', instance_nonce: 'other' }, { expectedNonce: 'nonce-good' }),
    /mismatched instance nonce/,
  )
  assert.equal(
    validateBackendHealthResponse({ status: 'ok', instance_nonce: 'nonce-good' }, { expectedNonce: 'nonce-good' }).status,
    'ok',
  )

  const exitingChild = new EventEmitter()
  exitingChild.stdout = new EventEmitter()
  const failPromise = createBackendReadyWatcher({
    expectedNonce: 'n2',
    timeoutMs: 1000,
    child: exitingChild,
  })
  exitingChild.emit('exit', 1, null)
  await assert.rejects(failPromise, /exited before reporting ready/)
})

test('lifetime backend ready watcher stays attached across slow startup and invokes onReady', async () => {
  const child = new EventEmitter()
  child.stdout = new EventEmitter()
  const readyEvents = []

  const watcher = createBackendReadyWatcher({
    expectedNonce: 'slow-nonce',
    timeoutMs: 0,
    child,
    onReady: (ready) => readyEvents.push(ready),
  })

  await new Promise((r) => setTimeout(r, 40))
  // Chunked UTF-8 log output followed by delayed STELLARIS_BACKEND_READY must still resolve.
  child.stdout.emit('data', Buffer.from('INFO: warm\u00e9 '))
  child.stdout.emit('data', Buffer.from('up\nSTELLARIS_BACKEND_READY {"host":"127.0.0.1","port":59999,"pid":4242,"instance_nonce":"slow-nonce"}\n'))

  const ready = await watcher
  assert.deepEqual(ready, {
    host: '127.0.0.1',
    port: 59999,
    pid: 4242,
    instanceNonce: 'slow-nonce',
  })
  assert.deepEqual(readyEvents, [ready])
  assert.equal(child.stdout.listenerCount('data'), 0)
})
