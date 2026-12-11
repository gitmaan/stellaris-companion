const { StringDecoder } = require('node:string_decoder')

function isChildExited(child) {
  return !child || child.exitCode !== null || child.signalCode !== null
}

function waitForChildExit(child, timeoutMs) {
  if (isChildExited(child)) {
    return Promise.resolve(true)
  }
  return new Promise((resolve) => {
    let settled = false
    const finish = (exited) => {
      if (settled) return
      settled = true
      clearTimeout(timer)
      child.removeListener('exit', onExit)
      child.removeListener('close', onExit)
      resolve(exited)
    }
    const onExit = () => finish(true)
    const timer = setTimeout(() => finish(false), timeoutMs)
    child.once('exit', onExit)
    child.once('close', onExit)
  })
}

async function terminateChildProcess(child, {
  platform = process.platform,
  killProcessGroup = (pid, signal) => process.kill(-pid, signal),
  sigtermTimeoutMs = 1500,
  sigkillTimeoutMs = 1000,
} = {}) {
  if (isChildExited(child)) return

  if (platform === 'win32') {
    try {
      child.kill()
    } catch {
      // ignore
    }
    await waitForChildExit(child, sigtermTimeoutMs)
    return
  }

  const sendUnixSignal = (signal) => {
    try {
      if (Number.isInteger(child.pid) && child.pid > 0) {
        killProcessGroup(child.pid, signal)
        return
      }
    } catch {
      // Fall back to direct child kill when process group is unavailable
    }
    try {
      child.kill(signal)
    } catch {
      // ignore
    }
  }

  sendUnixSignal('SIGTERM')
  const exited = await waitForChildExit(child, sigtermTimeoutMs)
  if (!exited && !isChildExited(child)) {
    console.warn('Python backend did not exit after SIGTERM; escalating to SIGKILL')
    sendUnixSignal('SIGKILL')
    await waitForChildExit(child, sigkillTimeoutMs)
  }
}

function createRestartSerializer({
  stopBackend,
  startBackend,
  startHealthCheck,
  isQuitting = () => false,
  restartDelayMs = 500,
}) {
  let pendingSettings = null
  let inFlight = null

  function restart(settings) {
    if (isQuitting()) {
      return Promise.resolve()
    }
    pendingSettings = settings
    if (inFlight) {
      return inFlight
    }

    inFlight = (async () => {
      while (pendingSettings !== null && !isQuitting()) {
        const nextSettings = pendingSettings
        pendingSettings = null

        try {
          await stopBackend()
        } catch {
          // ignore stop errors and continue with latest settings
        }

        if (isQuitting()) break

        if (restartDelayMs > 0) {
          await new Promise((resolve) => setTimeout(resolve, restartDelayMs))
        }

        if (isQuitting()) break
        // Latest settings win: if newer settings arrived while stopping/waiting, skip stale launch.
        if (pendingSettings !== null) continue

        await startBackend(nextSettings)
        if (!isQuitting() && typeof startHealthCheck === 'function') {
          startHealthCheck()
        }
      }
    })().finally(() => {
      inFlight = null
    })

    return inFlight
  }

  return {
    restart,
    isInFlight: () => Boolean(inFlight),
  }
}

function parseBackendReadyLine(line) {
  if (typeof line !== 'string') return null
  const prefix = 'STELLARIS_BACKEND_READY '
  const trimmed = line.trim()
  if (!trimmed.startsWith(prefix)) return null
  let payload
  try {
    payload = JSON.parse(trimmed.slice(prefix.length))
  } catch {
    return null
  }
  const port = payload?.port
  if (!Number.isInteger(port) || port <= 0 || port > 65535) {
    return null
  }
  const host = typeof payload.host === 'string' && payload.host.trim() ? payload.host.trim() : '127.0.0.1'
  const pid = Number.isInteger(payload.pid) ? payload.pid : null
  const instanceNonce = typeof payload.instance_nonce === 'string' && payload.instance_nonce.trim()
    ? payload.instance_nonce.trim()
    : null
  return { host, port, pid, instanceNonce }
}

function createBackendReadyWatcher({
  expectedNonce = null,
  timeoutMs = 0,
  child,
  onReady = null,
} = {}) {
  if (!child || !child.stdout) {
    return Promise.reject(new Error('Backend child process has no stdout stream'))
  }

  return new Promise((resolve, reject) => {
    let settled = false
    let buffer = ''
    let timer = null
    const decoder = new StringDecoder('utf8')

    const cleanup = () => {
      if (timer) {
        clearTimeout(timer)
        timer = null
      }
      child.stdout?.removeListener('data', onData)
      child.removeListener('exit', onExit)
      child.removeListener('error', onError)
    }

    const settle = (fn, value) => {
      if (settled) return
      settled = true
      cleanup()
      fn(value)
    }

    const onData = (chunk) => {
      buffer += Buffer.isBuffer(chunk) ? decoder.write(chunk) : String(chunk)
      const lines = buffer.split(/\r?\n/)
      buffer = lines.pop() ?? ''
      for (const line of lines) {
        const parsed = parseBackendReadyLine(line)
        if (!parsed) continue
        if (expectedNonce && parsed.instanceNonce !== expectedNonce) continue
        settle((value) => {
          if (typeof onReady === 'function') {
            try {
              onReady(value)
            } catch (error) {
              console.error('Backend ready callback failed:', error)
            }
          }
          resolve(value)
        }, parsed)
        return
      }
    }

    const onExit = (code, signal) => {
      settle(reject, new Error(`Python backend exited before reporting ready (code=${code}, signal=${signal})`))
    }

    const onError = (error) => {
      settle(reject, error instanceof Error ? error : new Error(String(error)))
    }

    if (Number.isFinite(timeoutMs) && timeoutMs > 0) {
      timer = setTimeout(() => {
        settle(reject, new Error('Timed out waiting for Python backend ready handshake'))
      }, timeoutMs)
      timer.unref?.()
    }

    child.stdout.on('data', onData)
    child.once('exit', onExit)
    child.once('error', onError)
  })
}

function validateBackendHealthResponse(health, { expectedNonce = null } = {}) {
  if (!health || typeof health !== 'object' || health.status !== 'ok') {
    throw new Error('Unexpected health response from backend')
  }
  if (expectedNonce) {
    if (health.instance_nonce !== expectedNonce) {
      throw new Error('Backend health check responded with mismatched instance nonce')
    }
  }
  return health
}

function createCrashRecoveryScheduler({
  restartBackend,
  getSettings,
  isQuitting = () => false,
  isRestartInFlight = () => false,
  maxAttempts = 3,
  windowMs = 120_000,
  backoffDelaysMs = [1000, 3000, 8000],
  stableResetMs = 30_000,
  now = () => Date.now(),
  onScheduled = null,
  onExhausted = null,
  onRestartError = null,
} = {}) {
  let crashTimestamps = []
  let retryTimer = null
  let stableTimer = null

  function clearRetryTimer() {
    if (retryTimer) {
      clearTimeout(retryTimer)
      retryTimer = null
    }
  }

  function clearStableTimer() {
    if (stableTimer) {
      clearTimeout(stableTimer)
      stableTimer = null
    }
  }

  function cancel() {
    clearRetryTimer()
    clearStableTimer()
  }

  function reset() {
    cancel()
    crashTimestamps = []
  }

  function notifyHealthy() {
    if (crashTimestamps.length === 0 || stableTimer) return
    stableTimer = setTimeout(() => {
      stableTimer = null
      crashTimestamps = []
    }, stableResetMs)
    stableTimer.unref?.()
  }

  function scheduleAttempt() {
    if (isQuitting() || retryTimer) {
      return { scheduled: Boolean(retryTimer), exhausted: false }
    }

    const currentTime = now()
    crashTimestamps = crashTimestamps.filter((ts) => currentTime - ts < windowMs)
    if (crashTimestamps.length >= maxAttempts) {
      if (typeof onExhausted === 'function') {
        onExhausted({ attempts: crashTimestamps.length })
      }
      return { scheduled: false, exhausted: true }
    }

    const attemptIndex = crashTimestamps.length
    crashTimestamps.push(currentTime)
    const delayMs = backoffDelaysMs[Math.min(attemptIndex, backoffDelaysMs.length - 1)] ?? 1000
    if (typeof onScheduled === 'function') {
      onScheduled({ attempt: attemptIndex + 1, maxAttempts, delayMs })
    }

    retryTimer = setTimeout(async () => {
      retryTimer = null
      if (isQuitting() || isRestartInFlight()) return
      try {
        const settings = await getSettings()
        if (isQuitting()) return
        await restartBackend(settings)
      } catch (error) {
        if (typeof onRestartError === 'function') {
          onRestartError(error)
        }
        // If the replacement crashed during startup while restartBackend was in flight,
        // its exit event was suppressed by isRestartInFlight(); continue backoff until cap.
        if (!isQuitting() && !isRestartInFlight()) {
          scheduleAttempt()
        }
      }
    }, delayMs)
    retryTimer.unref?.()
    return { scheduled: true, exhausted: false, delayMs, attempt: attemptIndex + 1 }
  }

  function handleUnexpectedExit({ reason = 'crash' } = {}) {
    clearStableTimer()
    if (isQuitting() || isRestartInFlight() || reason === 'history_upgrade_failed') {
      return { scheduled: false, exhausted: false }
    }
    return scheduleAttempt()
  }

  return {
    cancel,
    handleUnexpectedExit,
    notifyHealthy,
    reset,
    isPending: () => Boolean(retryTimer),
    getRecentCrashCount: () => crashTimestamps.length,
  }
}

module.exports = {
  createBackendReadyWatcher,
  createCrashRecoveryScheduler,
  createRestartSerializer,
  parseBackendReadyLine,
  terminateChildProcess,
  validateBackendHealthResponse,
  waitForChildExit,
}
