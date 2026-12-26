const assert = require('node:assert/strict')
const { EventEmitter } = require('node:events')
const test = require('node:test')

const { createBackendClient } = require('../main/backendClient')
const {
  createBackendReadyWatcher,
  createCrashRecoveryScheduler,
  createRestartSerializer,
  createSettingsApplier,
  differsOnlyInModel,
  parseBackendReadyLine,
  terminateChildProcess,
  validateBackendHealthResponse,
  waitForQuitCleanup,
} = require('../main/backendLifecycle')
const { registerBackendIpcHandlers } = require('../main/ipc/backend')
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
        // Stands in for the open socket of a real stalled read. The client's timeout timer is
        // unref'd, so without a ref'd handle Node 22 exits the file before the abort fires.
        const socket = setInterval(() => {}, 1000)
        options.signal.addEventListener('abort', () => {
          clearInterval(socket)
          const err = new Error('The operation was aborted')
          err.name = 'AbortError'
          reject(err)
        })
      }),
    }),
  })

  await assert.rejects(
    client.callBackendApiOrThrow('/api/health', { timeoutMs: 25 }),
    (err) => err.name === 'BackendApiError' && err.code === 'BACKEND_TIMEOUT' && err.httpStatus === 504,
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

  // An intervening one-off health request may have seen a temporary outage.
  manager.requestStatusReplay()
  await new Promise((r) => setTimeout(r, 45))
  assert.equal(sent.length, 4)
  assert.deepEqual(sent[3], sent[2])

  manager.stop()
})

test('healthcheck polls faster while a save is loading, then slows down again', async () => {
  let checks = 0
  let stage = 'precomputing_t2'
  const manager = createHealthCheckManager({
    checkBackendHealth: async () => {
      checks++
      return { status: 'ok', ingestion: { stage } }
    },
    getMainWindow: () => null,
    getBackendConfigured: () => true,
    onStatusPayload: () => {},
    updateTrayMenu: () => {},
    intervalMs: 60_000,
    loadingIntervalMs: 5,
    failThreshold: 2,
  })

  manager.start()
  while (checks < 4) await new Promise((r) => setTimeout(r, 5))
  stage = 'ready'
  await new Promise((r) => setTimeout(r, 30))
  const settled = checks
  await new Promise((r) => setTimeout(r, 50))
  assert.equal(checks, settled)
  manager.stop()
})

test('healthcheck checks at once when a save is detected, also when a check is already running', async () => {
  const finish = []
  const manager = createHealthCheckManager({
    checkBackendHealth: () => new Promise((resolve) => { finish.push(() => resolve({ status: 'ok' })) }),
    getMainWindow: () => null,
    getBackendConfigured: () => true,
    onStatusPayload: () => {},
    updateTrayMenu: () => {},
    intervalMs: 60_000,
    failThreshold: 2,
  })
  const settle = () => new Promise((r) => setTimeout(r, 20))

  manager.checkNow()
  assert.equal(finish.length, 0)

  manager.start()
  assert.equal(finish.length, 1)
  // The running check may have read the state from before the save.
  manager.checkNow()
  manager.checkNow()
  assert.equal(finish.length, 1)
  finish[0]()
  await settle()
  assert.equal(finish.length, 2)
  finish[1]()
  await settle()
  assert.equal(finish.length, 2)

  manager.checkNow()
  assert.equal(finish.length, 3)
  finish[2]()
  await settle()
  assert.equal(finish.length, 3)

  manager.stop()
  manager.checkNow()
  assert.equal(finish.length, 3)
})

test('healthcheck drops a check that finishes after stop and resumes when quitting is called off', async () => {
  const statuses = []
  let finishCheck
  let pending = new Promise((resolve) => { finishCheck = resolve })
  const manager = createHealthCheckManager({
    checkBackendHealth: () => pending,
    getMainWindow: () => null,
    getBackendConfigured: () => true,
    onStatusPayload: (payload) => statuses.push(payload),
    updateTrayMenu: () => {},
    intervalMs: 5,
    failThreshold: 1,
  })

  manager.start()
  manager.stop()
  finishCheck({ status: 'ok' })
  await new Promise((r) => setTimeout(r, 20))
  assert.equal(statuses.length, 0)

  pending = Promise.resolve({ status: 'ok' })
  manager.setIsQuitting(true)
  manager.start()
  await new Promise((r) => setTimeout(r, 20))
  assert.equal(statuses.length, 0)
  manager.setIsQuitting(false)
  while (statuses.length === 0) await new Promise((r) => setTimeout(r, 5))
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

test('only a changed model or routing mode leaves the rest of the backend environment equal', () => {
  const running = {
    STELLARIS_ADVISOR_PROVIDER: 'custom', STELLARIS_ADVISOR_MODEL: 'old', STELLARIS_ADVISOR_API_KEY: 'key',
    STELLARIS_MODEL_ROUTING_MODE: 'quality_first', STELLARIS_BACKEND_INSTANCE_NONCE: 'nonce', STELLARIS_LAST_SAVE_PATH: 'a.sav',
  }
  const { STELLARIS_ADVISOR_MODEL: _model, STELLARIS_BACKEND_INSTANCE_NONCE: _nonce, ...next } = running
  assert.equal(differsOnlyInModel(running, { ...next, STELLARIS_MODEL_ROUTING_MODE: 'conserve', STELLARIS_LAST_SAVE_PATH: 'b.sav' }), true)
  assert.equal(differsOnlyInModel(running, { ...next, STELLARIS_ADVISOR_API_KEY: 'other' }), false)
  assert.equal(differsOnlyInModel(running, { ...next, STELLARIS_SAVE_DIR: '/saves' }), false)
  const { STELLARIS_ADVISOR_API_KEY: _key, ...withoutKey } = next
  assert.equal(differsOnlyInModel(running, withoutKey), false)
})

test('settings applier runs one save at a time and restarts only for the latest one', async () => {
  const applying = []
  const restarts = []
  const apply = createSettingsApplier({
    applyInPlace: settings => new Promise((resolve, reject) => { applying.push({ settings, resolve, reject }) }),
    restart: settings => restarts.push(settings),
  })
  const settle = () => new Promise(resolve => setImmediate(resolve))

  apply('v1')
  apply('v2')
  const last = apply('v3')
  await settle()
  assert.deepEqual(applying.map(call => call.settings), ['v3'])
  applying[0].resolve(true)
  await last
  assert.deepEqual(restarts, [])

  // A failure is left to the newer save that is already waiting.
  apply('v4')
  await settle()
  const newer = apply('v5')
  applying[1].reject(new Error('timed out'))
  await settle()
  assert.equal(applying[2].settings, 'v5')
  applying[2].resolve(false)
  await newer
  assert.deepEqual(restarts, ['v5'])

  // A forced restart does not wait, and the save it replaced cannot restart again.
  const replaced = apply('v6')
  await settle()
  await apply('v7', { forceRestart: true })
  applying[3].reject(new Error('stopped'))
  await replaced
  assert.deepEqual(restarts, ['v5', 'v7'])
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

test('backendClient enforces defaultTimeoutMs unless explicitly disabled', async () => {
  const client = createBackendClient({
    host: '127.0.0.1',
    getPort: () => 8742,
    getAuthToken: () => 'tok',
    defaultTimeoutMs: 25,
    fetchImpl: async (_url, options) => new Promise((_resolve, reject) => {
      const socket = setInterval(() => {}, 1000)
      options.signal.addEventListener('abort', () => {
        clearInterval(socket)
        const err = new Error('The operation was aborted')
        err.name = 'AbortError'
        reject(err)
      })
    }),
  })

  await assert.rejects(
    client.callBackendApiOrThrow('/api/sessions'),
    (err) => err.name === 'BackendApiError' && err.code === 'BACKEND_TIMEOUT' && err.httpStatus === 504,
  )
  const envelope = await client.callBackendApiEnvelope('/api/sessions')
  assert.equal(envelope.ok, false)
  assert.equal(envelope.code, 'BACKEND_TIMEOUT')
  assert.equal(envelope.http_status, 504)

  let receivedSignal = 'unset'
  const unboundedClient = createBackendClient({
    host: '127.0.0.1',
    getPort: () => 8742,
    getAuthToken: () => 'tok',
    defaultTimeoutMs: 25,
    fetchImpl: async (_url, options) => {
      receivedSignal = options.signal
      return { ok: true, status: 200, text: async () => '{"ok":true}' }
    },
  })
  const result = await unboundedClient.callBackendApiOrThrow('/api/sessions', { timeoutMs: 0 })
  assert.deepEqual(result, { ok: true })
  assert.equal(receivedSignal, undefined)
})

test('crashRecoveryScheduler restarts with backoff, caps crash loops, and resets after stability', async () => {
  const events = []
  let nowMs = 1_000
  let quitting = false
  let inFlight = false

  const scheduler = createCrashRecoveryScheduler({
    restartBackend: async (settings) => {
      events.push(`restart:${settings.tag}`)
    },
    getSettings: async () => ({ tag: 'current' }),
    isQuitting: () => quitting,
    isRestartInFlight: () => inFlight,
    maxAttempts: 2,
    windowMs: 60_000,
    backoffDelaysMs: [10, 15],
    stableResetMs: 25,
    now: () => nowMs,
    onScheduled: ({ attempt, delayMs }) => events.push(`scheduled:${attempt}:${delayMs}`),
    onExhausted: ({ attempts }) => events.push(`exhausted:${attempts}`),
  })

  // History upgrade failures and quitting never schedule restarts
  assert.equal(scheduler.handleUnexpectedExit({ reason: 'history_upgrade_failed' }).scheduled, false)
  quitting = true
  assert.equal(scheduler.handleUnexpectedExit({ reason: 'crash' }).scheduled, false)
  quitting = false
  inFlight = true
  assert.equal(scheduler.handleUnexpectedExit({ reason: 'crash' }).scheduled, false)
  inFlight = false

  // First two crashes schedule restarts
  const first = scheduler.handleUnexpectedExit({ reason: 'crash' })
  assert.equal(first.scheduled, true)
  assert.equal(first.delayMs, 10)
  await new Promise((r) => setTimeout(r, 30))
  assert.deepEqual(events, ['scheduled:1:10', 'restart:current'])

  nowMs += 5_000
  const second = scheduler.handleUnexpectedExit({ reason: 'crash' })
  assert.equal(second.scheduled, true)
  assert.equal(second.delayMs, 15)
  await new Promise((r) => setTimeout(r, 35))
  assert.deepEqual(events, ['scheduled:1:10', 'restart:current', 'scheduled:2:15', 'restart:current'])

  // Third crash within window exhausts budget
  nowMs += 5_000
  const third = scheduler.handleUnexpectedExit({ reason: 'crash' })
  assert.equal(third.scheduled, false)
  assert.equal(third.exhausted, true)
  assert.equal(events.at(-1), 'exhausted:2')

  // Staying healthy clears the crash counter
  scheduler.notifyHealthy()
  await new Promise((r) => setTimeout(r, 40))
  assert.equal(scheduler.getRecentCrashCount(), 0)

  const recovered = scheduler.handleUnexpectedExit({ reason: 'crash' })
  assert.equal(recovered.scheduled, true)
  scheduler.cancel()
  assert.equal(scheduler.isPending(), false)
})

test('backend IPC forwards save_id on advisor custom instructions and invokes manual restart', async () => {
  const handlers = new Map()
  const calls = []
  let restarted = 0
  registerBackendIpcHandlers({
    ipcMain: { handle: (channel, handler) => handlers.set(channel, handler) },
    validateSender: () => {},
    getResolvedLanguage: () => 'en',
    callBackendApiEnvelope: async (endpoint, options) => {
      calls.push({ endpoint, options })
      return { ok: true, data: {} }
    },
    restartBackend: async () => {
      restarted += 1
    },
  })

  await handlers.get('backend:set-session-advisor-custom')({}, {
    custom_instructions: 'Speak concisely.',
    save_id: 'save-abc',
  })
  assert.equal(calls[0].endpoint, '/api/session-advisor-custom')
  assert.deepEqual(JSON.parse(calls[0].options.body), {
    custom_instructions: 'Speak concisely.',
    save_id: 'save-abc',
  })

  const restartResult = await handlers.get('backend:restart')({})
  assert.deepEqual(restartResult, { ok: true, data: { restarted: true } })
  assert.equal(restarted, 1)

  const failingHandlers = new Map()
  registerBackendIpcHandlers({
    ipcMain: { handle: (channel, handler) => failingHandlers.set(channel, handler) },
    validateSender: () => {},
    getResolvedLanguage: () => 'en',
    callBackendApiEnvelope: async () => ({ ok: true, data: {} }),
    restartBackend: async () => {
      throw new Error('Python backend failed to become ready')
    },
  })
  const failedRestart = await failingHandlers.get('backend:restart')({})
  assert.equal(failedRestart.ok, false)
  assert.match(failedRestart.error, /failed to become ready/)
})

test('crashRecoveryScheduler retries through startup crashes when wired with real restartSerializer', async () => {
  const events = []
  let nowMs = 10_000
  let startCount = 0

  const serializer = createRestartSerializer({
    stopBackend: async () => {},
    startBackend: async () => {
      startCount += 1
      events.push(`start:${startCount}`)
      // Simulate child exiting before readiness while serializer is in flight
      scheduler.handleUnexpectedExit({ reason: 'crash' })
      throw new Error('Python backend failed to become ready')
    },
    startHealthCheck: () => {},
    isQuitting: () => false,
    restartDelayMs: 5,
  })

  const scheduler = createCrashRecoveryScheduler({
    restartBackend: (settings) => serializer.restart(settings),
    getSettings: async () => ({ tag: 'cfg' }),
    isQuitting: () => false,
    isRestartInFlight: () => serializer.isInFlight(),
    maxAttempts: 3,
    windowMs: 60_000,
    backoffDelaysMs: [10, 10, 10],
    now: () => nowMs,
    onScheduled: ({ attempt }) => events.push(`scheduled:${attempt}`),
    onExhausted: ({ attempts }) => events.push(`exhausted:${attempts}`),
  })

  const initial = scheduler.handleUnexpectedExit({ reason: 'crash' })
  assert.equal(initial.scheduled, true)
  await new Promise((r) => setTimeout(r, 150))

  assert.equal(startCount, 3)
  assert.deepEqual(events, [
    'scheduled:1',
    'start:1',
    'scheduled:2',
    'start:2',
    'scheduled:3',
    'start:3',
    'exhausted:3',
  ])
})

test('waitForQuitCleanup waits for secret flush, survives backend stop failure, and respects timeout', async () => {
  // Waits for flushSecrets even after stopBackend resolves quickly.
  let flushDone = false
  let releaseFlush
  const waiting = waitForQuitCleanup({
    stopBackend: async () => {},
    flushSecrets: () => new Promise((resolve) => {
      releaseFlush = () => {
        flushDone = true
        resolve()
      }
    }),
    timeoutMs: 1000,
  })
  let waitingResolved = false
  waiting.then(() => { waitingResolved = true })
  await new Promise((resolve) => setImmediate(resolve))
  assert.equal(flushDone, false)
  assert.equal(waitingResolved, false)
  releaseFlush()
  await waiting
  assert.equal(flushDone, true)
  assert.equal(waitingResolved, true)

  // Survives both async rejection and synchronous throw from stopBackend while still finishing flushSecrets.
  for (const stopBackend of [
    async () => { throw new Error('stop rejected') },
    () => { throw new Error('stop threw synchronously') },
  ]) {
    let flushedAfterError = false
    await waitForQuitCleanup({
      stopBackend,
      flushSecrets: async () => {
        await new Promise((resolve) => setTimeout(resolve, 15))
        flushedAfterError = true
      },
      timeoutMs: 1000,
    })
    assert.equal(flushedAfterError, true)
  }

  // Resolves when timeoutMs elapses even if shutdown tasks hang.
  const startedAt = Date.now()
  await waitForQuitCleanup({
    stopBackend: () => new Promise(() => {}),
    flushSecrets: () => new Promise(() => {}),
    timeoutMs: 30,
    secretsTimeoutMs: 30,
  })
  assert.ok(Date.now() - startedAt < 500)

  // A key that is slow to save outlasts the backend's limit.
  let saved = false
  await waitForQuitCleanup({
    stopBackend: () => new Promise(() => {}),
    flushSecrets: async () => {
      await new Promise((resolve) => setTimeout(resolve, 80))
      saved = true
    },
    timeoutMs: 20,
    secretsTimeoutMs: 2000,
  })
  assert.equal(saved, true)
})

test('settings saved during a failed restart are still applied', async () => {
  const started = []
  let failFirst
  const serializer = createRestartSerializer({
    stopBackend: async () => {},
    startBackend: settings => {
      started.push(settings.key)
      return started.length === 1 ? new Promise((_, reject) => { failFirst = reject }) : Promise.resolve()
    },
    restartDelayMs: 0,
  })
  const first = serializer.restart({ key: 'A' })
  while (!failFirst) await new Promise(resolve => setImmediate(resolve))
  const second = serializer.restart({ key: 'B' })
  failFirst(new Error('Python backend failed to become ready'))
  await Promise.all([first, second])
  assert.deepEqual(started, ['A', 'B'])
})
