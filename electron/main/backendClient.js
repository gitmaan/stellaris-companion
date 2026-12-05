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

/**
 * Creates a backend client bound to the current backend port/token.
 *
 * This keeps the "IPC envelope" logic centralized as the single source of truth.
 */
function createBackendClient({ host, getPort, getAuthToken, fetchImpl = globalThis.fetch }) {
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
    const controller = timeoutMs ? new AbortController() : null
    const timer = timeoutMs
      ? setTimeout(() => {
        try {
          controller.abort()
        } catch {
          // ignore
        }
      }, timeoutMs)
      : null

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
      response = await fetchImpl(url, fetchOptions)
      try {
        rawBody = await response.text()
      } catch (bodyError) {
        if (controller?.signal?.aborted || bodyError?.name === 'AbortError') {
          throw bodyError
        }
        rawBody = ''
      }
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

  return {
    callBackendApiOrThrow,
    callBackendApiEnvelope,
  }
}

module.exports = {
  BackendApiError,
  extractBackendErrorFields,
  createBackendClient,
}

