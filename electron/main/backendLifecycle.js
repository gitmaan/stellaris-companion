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
    timer.unref?.()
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

module.exports = {
  createBackendReadyWatcher,
  createRestartSerializer,
  parseBackendReadyLine,
  terminateChildProcess,
  validateBackendHealthResponse,
  waitForChildExit,
}
