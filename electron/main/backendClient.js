const http = require('node:http')

class BackendApiError extends Error {
  constructor(message, { httpStatus, code, retryAfterMs, details } = {}) {
    super(message)
    this.name = 'BackendApiError'
    this.httpStatus = httpStatus
    this.code = code
    this.retryAfterMs = retryAfterMs
    this.details = details
  }
}

/**
 * Summarize a FastAPI/pydantic validation error (HTTP 422 `{detail: [{loc, msg, type, input, ctx}]}`).
 *
 * Each item's `input` holds the rejected value, which for /api/chat is the user's own
 * message, so it is dropped: neither the message nor `details` may echo it back.
 */
function summarizeValidationErrors(items) {
  const issues = items
    .filter((item) => item && typeof item === 'object')
    .map((item) => {
      const loc = Array.isArray(item.loc)
        ? item.loc.filter((part) => typeof part === 'string' || typeof part === 'number').map(String)
        : []
      const maxLength = Number.isInteger(item.ctx?.max_length) ? item.ctx.max_length : undefined
      return {
        loc,
        type: typeof item.type === 'string' ? item.type.slice(0, 80) : undefined,
        msg: typeof item.msg === 'string' ? item.msg.slice(0, 200) : undefined,
        ...(maxLength !== undefined ? { max_length: maxLength } : {}),
      }
    })

  const tooLong = issues.find((issue) => issue.type === 'string_too_long' && issue.loc.at(-1) === 'message')
  if (tooLong) {
    const limit = tooLong.max_length ? ` (limit: ${tooLong.max_length} characters)` : ''
    return {
      message: `Your message is too long${limit}. Shorten it and try again.`,
      code: 'MESSAGE_TOO_LONG',
      details: { validation_errors: issues, ...(tooLong.max_length ? { max_length: tooLong.max_length } : {}) },
    }
  }

  const described = issues
    .slice(0, 3)
    .map((issue) => {
      const field = issue.loc.filter((part) => part !== 'body').join('.')
      return [field, issue.msg].filter(Boolean).join(': ')
    })
    .filter(Boolean)
    .join('; ')
  return {
    message: `The request was not valid${described ? ` (${described})` : ''}.`,
    code: 'INVALID_REQUEST',
    details: { validation_errors: issues },
  }
}

function extractBackendErrorFields(parsedBody, rawBody) {
  const detail = parsedBody?.detail
  if (Array.isArray(detail)) {
    const { message, code, details } = summarizeValidationErrors(detail)
    return { message, code, retryAfterMs: undefined, details }
  }
  const error =
    detail?.error ||
    (typeof detail === 'string' ? detail : null) ||
    parsedBody?.error ||
    (typeof parsedBody === 'string' ? parsedBody : null)

  const retryAfterMs = detail?.retry_after_ms ?? parsedBody?.retry_after_ms
  const code = detail?.code ?? parsedBody?.code

  const fallback = rawBody ? rawBody.slice(0, 500) : null
  const message = error || fallback || 'Request failed'

  return {
    message,
    code: typeof code === 'string' ? code : undefined,
    retryAfterMs: typeof retryAfterMs === 'number' ? retryAfterMs : undefined,
    details: detail ?? parsedBody ?? (fallback ? { raw: fallback } : undefined),
  }
}

const DEFAULT_BACKEND_TIMEOUT_MS = 30_000
const UNDICI_HEADERS_TIMEOUT_GUARD_MS = 250_000

function requestLoopbackHttp({ host, port, endpoint, method = 'GET', headers = {}, body, signal }) {
  return new Promise((resolve, reject) => {
    const req = http.request(
      {
        host,
        port,
        path: endpoint,
        method,
        headers,
        signal,
      },
      (res) => {
        const chunks = []
        res.on('data', (chunk) => chunks.push(chunk))
        res.on('end', () => {
          const rawBody = Buffer.concat(chunks).toString('utf8')
          const status = res.statusCode || 0
          resolve({
            ok: status >= 200 && status < 300,
            status,
            text: async () => rawBody,
          })
        })
        res.on('error', reject)
      },
    )
    // Let our explicit AbortController enforce the configured deadline rather than
    // Node/Undici's 300s default headers timeout on long LLM/Chronicle calls.
    req.setTimeout(0)
    req.on('error', reject)
    if (body !== undefined && body !== null) {
      req.write(typeof body === 'string' || Buffer.isBuffer(body) ? body : String(body))
    }
    req.end()
  })
}

/**
 * Creates a backend client bound to the current backend port/token.
 *
 * This keeps the "IPC envelope" logic centralized as the single source of truth.
 */
function createBackendClient({
  host,
  getPort,
  getAuthToken,
  fetchImpl = globalThis.fetch,
  defaultTimeoutMs = DEFAULT_BACKEND_TIMEOUT_MS,
}) {
  if (!host) throw new Error('createBackendClient: host is required')
  if (typeof getPort !== 'function') throw new Error('createBackendClient: getPort() is required')
  if (typeof getAuthToken !== 'function') throw new Error('createBackendClient: getAuthToken() is required')

  /**
   * Call the Python backend API and throw on failure.
   *
   * Prefer `callBackendApiEnvelope` for renderer IPC handlers so structured
   * errors (retry_after_ms, code, status) propagate to the UI.
   */
  async function callBackendApiOrThrow(endpoint, options = {}) {
    const port = getPort()
    if (!Number.isInteger(port) || port <= 0 || port > 65535) {
      throw new BackendApiError('Backend is not running', { code: 'BACKEND_UNAVAILABLE' })
    }
    const url = `http://${host}:${port}${endpoint}`

    const { timeoutMs, ...restOptions } = options
    const effectiveTimeoutMs = timeoutMs === undefined ? defaultTimeoutMs : timeoutMs
    const hasTimeout = Number.isFinite(effectiveTimeoutMs) && effectiveTimeoutMs > 0
    const controller = hasTimeout ? new AbortController() : null
    const timer = hasTimeout
      ? setTimeout(() => {
        try {
          controller.abort()
        } catch {
          // ignore
        }
      }, effectiveTimeoutMs)
      : null
    timer?.unref?.()

    const fetchOptions = {
      ...restOptions,
      signal: controller ? controller.signal : undefined,
      headers: {
        ...restOptions.headers,
        Authorization: `Bearer ${getAuthToken()}`,
        'Content-Type': 'application/json',
      },
    }

    let response
    let rawBody = ''
    try {
      const useLoopbackHttp = fetchImpl === globalThis.fetch
        && hasTimeout
        && effectiveTimeoutMs > UNDICI_HEADERS_TIMEOUT_GUARD_MS
      response = useLoopbackHttp
        ? await requestLoopbackHttp({
          host,
          port,
          endpoint,
          method: restOptions.method || 'GET',
          headers: fetchOptions.headers,
          body: restOptions.body,
          signal: fetchOptions.signal,
        })
        : await fetchImpl(url, fetchOptions)
      try {
        rawBody = await response.text()
      } catch (bodyError) {
        if (controller?.signal?.aborted || bodyError?.name === 'AbortError') {
          throw bodyError
        }
        rawBody = ''
      }
    } catch (error) {
      if (controller?.signal?.aborted) {
        throw new BackendApiError('The local backend timed out before responding.', {
          code: 'BACKEND_TIMEOUT',
          httpStatus: 504,
        })
      }
      throw error
    } finally {
      if (timer) clearTimeout(timer)
    }

    let parsedBody = null
    if (rawBody) {
      try {
        parsedBody = JSON.parse(rawBody)
      } catch {
        parsedBody = null
      }
    }

    if (!response.ok) {
      const { message, code, retryAfterMs, details } = extractBackendErrorFields(parsedBody, rawBody)
      throw new BackendApiError(message, {
        httpStatus: response.status,
        code,
        retryAfterMs,
        details,
      })
    }

    if (parsedBody === null) {
      throw new BackendApiError('Invalid JSON response from backend', {
        httpStatus: response.status,
      })
    }

    return parsedBody
  }

  /**
   * Call the Python backend API and return a structured envelope.
   *
   * This is the preferred API for renderer IPC handlers.
   */
  async function callBackendApiEnvelope(endpoint, options = {}) {
    try {
      const data = await callBackendApiOrThrow(endpoint, options)
      return { ok: true, data }
    } catch (e) {
      if (e instanceof BackendApiError) {
        return {
          ok: false,
          error: e.message,
          code: e.code,
          retry_after_ms: e.retryAfterMs,
          http_status: e.httpStatus,
          details: e.details,
        }
      }

      return {
        ok: false,
        error: e instanceof Error ? e.message : 'Request failed',
      }
    }
  }

  /**
   * Stream Server-Sent Events from the Python backend API.
   *
   * Throws `BackendApiError` on non-2xx HTTP status before SSE begins.
   * Invokes `onEvent({ event, data })` for each parsed JSON SSE frame.
   */
  async function streamBackendSse(endpoint, options = {}) {
    const { signal, firstContentTimeoutMs = 390_000, idleTimeoutMs = 120_000, ...request } = options
    const deadline = new AbortController()
    const combined = signal ? AbortSignal.any([signal, deadline.signal]) : deadline.signal
    let timer
    function arm(timeout) {
      clearTimeout(timer)
      timer = setTimeout(() => deadline.abort(new BackendApiError(
        'The Advisor stopped responding.', { code: 'PROVIDER_TIMEOUT', httpStatus: 504 },
      )), timeout)
    }
    // Include connection setup in the first deadline. Keepalives only prove
    // the backend is alive, not that the provider is producing an answer.
    arm(firstContentTimeoutMs)
    try {
      // The backend can start one replacement generation after truncation.
      // Never let a stream extend the initial deadline with repeated resets.
      let recoveryStarted = false
      await readBackendSse(endpoint, { ...request, signal: combined }, event => {
        if (event === 'delta') arm(idleTimeoutMs)
        else if (!recoveryStarted) {
          recoveryStarted = true
          arm(firstContentTimeoutMs)
        }
      })
    } catch (error) {
      if (combined.aborted) throw combined.reason
      throw error
    } finally {
      clearTimeout(timer)
    }
  }

  async function readBackendSse(endpoint, options, progress) {
    const port = getPort()
    if (!Number.isInteger(port) || port <= 0 || port > 65535) {
      throw new BackendApiError('Backend is not running', { code: 'BACKEND_UNAVAILABLE' })
    }
    const url = `http://${host}:${port}${endpoint}`
    const { onEvent, signal, ...restOptions } = options

    const response = await fetchImpl(url, {
      ...restOptions,
      signal,
      headers: {
        ...restOptions.headers,
        Authorization: `Bearer ${getAuthToken()}`,
        'Content-Type': 'application/json',
        Accept: 'text/event-stream',
      },
    })

    if (!response.ok) {
      let rawBody = ''
      try {
        rawBody = await response.text()
      } catch (bodyError) {
        if (signal?.aborted || bodyError?.name === 'AbortError') throw bodyError
        rawBody = ''
      }
      let parsedBody = null
      if (rawBody) {
        try {
          parsedBody = JSON.parse(rawBody)
        } catch {
          parsedBody = null
        }
      }
      const { message, code, retryAfterMs, details } = extractBackendErrorFields(parsedBody, rawBody)
      throw new BackendApiError(message, {
        httpStatus: response.status,
        code,
        retryAfterMs,
        details,
      })
    }

    if (!response.body || typeof response.body.getReader !== 'function') {
      throw new BackendApiError('Streaming response body unavailable', {
        httpStatus: response.status,
        code: 'BACKEND_STREAM_UNAVAILABLE',
      })
    }

    const reader = response.body.getReader()
    const decoder = new TextDecoder()
    let buffer = ''

    const dispatchFrame = (rawFrame) => {
      const lines = rawFrame.split('\n')
      let eventName = 'message'
      const dataLines = []
      for (const line of lines) {
        if (!line || line.startsWith(':')) continue
        if (line.startsWith('event:')) {
          eventName = line.slice(6).trim() || 'message'
        } else if (line.startsWith('data:')) {
          dataLines.push(line.slice(5).trimStart())
        }
      }
      if (dataLines.length === 0) return
      const rawData = dataLines.join('\n')
      let parsed = rawData
      try {
        parsed = JSON.parse(rawData)
      } catch {
        // Leave non-JSON payload as string
      }
      const terminal = eventName === 'done' || eventName === 'error'
      if (terminal) {
        const field = eventName === 'done' ? 'text' : 'error'
        if (typeof parsed?.[field] !== 'string' || !parsed[field].trim()) {
          throw new BackendApiError('Invalid Advisor response', { code: 'PROVIDER_INVALID_RESPONSE' })
        }
      }
      if (eventName === 'reset' || (eventName === 'delta' && typeof parsed?.delta === 'string' && parsed.delta.trim())) {
        progress(eventName)
      }
      onEvent?.({ event: eventName, data: parsed })
      return terminal
    }

    // Some transports leave the response open or take arbitrarily long
    // to acknowledge cancellation. Neither should delay the next turn.
    const cancelRead = () => { void reader.cancel().catch(() => {}) }
    signal.addEventListener('abort', cancelRead, { once: true })
    try {
      signal.throwIfAborted()
      while (true) {
        const { value, done } = await reader.read()
        signal.throwIfAborted()
        buffer += done ? decoder.decode() : decoder.decode(value, { stream: true })
        buffer = buffer.replace(/\r\n/g, '\n')
        let boundary
        while ((boundary = buffer.indexOf('\n\n')) >= 0) {
          const frame = buffer.slice(0, boundary)
          buffer = buffer.slice(boundary + 2)
          if (frame.trim() && dispatchFrame(frame)) return
        }
        if (done) break
      }
      if (buffer.trim()) dispatchFrame(buffer)
    } finally {
      signal.removeEventListener('abort', cancelRead)
      if (!signal.aborted) cancelRead()
      reader.releaseLock()
    }
  }

  return {
    callBackendApiOrThrow,
    callBackendApiEnvelope,
    streamBackendSse,
  }
}

module.exports = {
  BackendApiError,
  extractBackendErrorFields,
  createBackendClient,
}

