// Discord Relay WebSocket Client (DISC-008)
const crypto = require('crypto')
const WebSocket = require('ws')

const SAFE_DISCORD_ERROR_REPLY =
  '⚠️ Sorry, the Stellaris Companion advisor could not process your request right now. Please check the desktop app and try again.'

const DISCORD_EXPIRED_BEFORE_PROCESSING_REPLY =
  '⏱️ This request expired before it reached the advisor. Please try again.'

const DISCORD_ERROR_REPLIES_BY_CODE = {
  NO_SAVE_LOADED:
    '⚠️ No Stellaris save is currently loaded in Stellaris Companion. Load or save your game and try again.',
  BRIEFING_NOT_READY:
    '⏳ Your latest Stellaris save is still being analyzed. Please try again in a few seconds.',
  COMPANION_NOT_INITIALIZED:
    '⏳ Stellaris Companion is still starting up. Please try again in a few seconds.',
  ADVISOR_PROVIDER_NOT_CONFIGURED:
    '⚙️ Your AI advisor provider is not configured in Stellaris Companion Settings. Please finish setup in the desktop app.',
  PROVIDER_AUTH_FAILED:
    '⚙️ Your AI provider credentials need attention in Stellaris Companion Settings before Discord can reply.',
  CHATGPT_RECONNECT:
    '⚙️ Your ChatGPT connection needs to be reconnected in Stellaris Companion Settings before Discord can reply.',
  CHATGPT_INELIGIBLE:
    '⚙️ Your ChatGPT account cannot be used for advisor replies right now. Check AI setup in Stellaris Companion Settings.',
  PROVIDER_RATE_LIMITED:
    '⏱️ Your AI provider is currently rate-limited. Please wait a moment and try again.',
  CHATGPT_LIMIT:
    '⏱️ Your ChatGPT usage limit has been reached. Please wait or review usage in Stellaris Companion Settings.',
  PROVIDER_TIMEOUT:
    '⏱️ The advisor took too long to respond. Please try a shorter question or check the desktop app.',
  MESSAGE_TOO_LONG:
    '⚠️ Your question is too long for the advisor. Please shorten it and try again.',
  CAMPAIGN_CHANGED:
    '🔄 Your active campaign changed while preparing a reply. Please ask again.',
  STORY_CHANGED:
    '🔄 Your campaign story changed while preparing a reply. Please ask again.',
}

const DEFAULT_ASK_TIMEOUT_MS = 185_000
const MAX_ASK_TIMEOUT_MS = 360_000
const DEADLINE_DELIVERY_BUFFER_MS = 5_000
const MIN_REMAINING_ASK_MS = 1_000
const RELAY_CLIENT_CAPABILITIES = ['public_ask', 'relative_timeout']

/**
 * Map a backend or transport error to a static, user-safe Discord reply.
 * Never echoes raw internal error messages, file paths, or stack traces.
 */
function mapDiscordErrorReply(error) {
  if (error?.name === 'AbortError') {
    return DISCORD_ERROR_REPLIES_BY_CODE.PROVIDER_TIMEOUT
  }
  const code = typeof error?.code === 'string' ? error.code : ''
  if (code && Object.prototype.hasOwnProperty.call(DISCORD_ERROR_REPLIES_BY_CODE, code)) {
    return DISCORD_ERROR_REPLIES_BY_CODE[code]
  }
  return SAFE_DISCORD_ERROR_REPLY
}

function sanitizeFooterSegment(value, maxLength) {
  if (typeof value !== 'string') return ''
  const cleaned = value
    .replace(/[\r\n\t]+/g, ' ')
    .replace(/[*_`~|>@<[\]()]/g, '')
    .replace(/\s+/g, ' ')
    .trim()
  if (!cleaned) return ''
  if (cleaned.length <= maxLength) return cleaned
  return `${cleaned.slice(0, Math.max(1, maxLength - 1)).trimEnd()}…`
}

/**
 * Stamp a Discord reply with empire name and game date when reliable metadata is available.
 * Keeps replies unchanged when neither empireName nor gameDate is known.
 */
function formatDiscordReply(rawText, { empireName, gameDate } = {}) {
  const text = typeof rawText === 'string' && rawText.trim().length > 0
    ? rawText.trimEnd()
    : 'No response from advisor'
  const safeEmpire = sanitizeFooterSegment(empireName, 60)
  const safeDate = sanitizeFooterSegment(gameDate, 24)
  if (!safeEmpire && !safeDate) return text
  const label = safeEmpire && safeDate
    ? `${safeEmpire} · ${safeDate}`
    : (safeEmpire || safeDate)
  return `${text}\n\n— *${label}*`
}

/**
 * Derive a local backend timeout and local deadline from a relative timeoutMs budget.
 * Never compares a remote server's absolute wall-clock timestamp against Date.now(),
 * so local PC clock skew cannot falsely expire fresh requests.
 */
function resolveAskBudget(rawTimeoutMs, receivedAtMs) {
  if (typeof rawTimeoutMs !== 'number' || !Number.isFinite(rawTimeoutMs)) {
    return {
      expired: false,
      timeoutMs: DEFAULT_ASK_TIMEOUT_MS,
      localDeadlineAt: receivedAtMs + DEFAULT_ASK_TIMEOUT_MS + DEADLINE_DELIVERY_BUFFER_MS,
    }
  }
  const remaining = Math.floor(rawTimeoutMs - DEADLINE_DELIVERY_BUFFER_MS)
  if (remaining < MIN_REMAINING_ASK_MS) {
    return { expired: true, timeoutMs: 0, localDeadlineAt: receivedAtMs }
  }
  const clampedTimeout = Math.min(remaining, MAX_ASK_TIMEOUT_MS)
  const clampedTotal = Math.min(Math.floor(rawTimeoutMs), MAX_ASK_TIMEOUT_MS + DEADLINE_DELIVERY_BUFFER_MS)
  return {
    expired: false,
    timeoutMs: clampedTimeout,
    localDeadlineAt: receivedAtMs + clampedTotal,
  }
}

function createDiscordRelay({
  relayUrl,
  getMainWindow,
  callBackendApiOrThrow,
  getDiscordTokens,
  ensureValidTokens,
  getResolvedLanguage = () => 'en',
  getActiveCampaignMeta = () => null,
  WebSocketImpl = WebSocket,
  fetchImpl = globalThis.fetch,
  now = () => Date.now(),
  reconnectConfig = {},
}) {
  if (!relayUrl) throw new Error('createDiscordRelay: relayUrl is required')
  if (typeof getMainWindow !== 'function') throw new Error('createDiscordRelay: getMainWindow() is required')
  if (typeof callBackendApiOrThrow !== 'function') throw new Error('createDiscordRelay: callBackendApiOrThrow() is required')
  if (typeof getDiscordTokens !== 'function') throw new Error('createDiscordRelay: getDiscordTokens() is required')
  if (typeof ensureValidTokens !== 'function') throw new Error('createDiscordRelay: ensureValidTokens() is required')

  // DISC-008: Reconnection configuration per architecture spec
  const RECONNECT_CONFIG = {
    initialDelayMs: 1000,      // First retry after 1 second
    maxDelayMs: 30000,         // Cap at 30 seconds
    backoffMultiplier: 2,      // Double each time
    maxRetries: 10,            // Fast exponential backoff attempts before reporting error
    steadyRetryDelayMs: 60000, // Slow steady retry after fast retries exhaust (outage/sleep recovery)
    jitterPercent: 20,         // Add ±20% randomness to prevent thundering herd
    ...reconnectConfig,
  }

  // WebSocket state
  let discordRelaySocket = null
  let discordRelayRetryCount = 0
  let discordRelayRetryDelay = RECONNECT_CONFIG.initialDelayMs
  let discordRelayReconnectTimer = null
  let discordRelayConnectionState = 'disconnected' // 'disconnected' | 'connecting' | 'connected' | 'reconnecting' | 'error'
  let discordRelayUserId = null
  let discordRelayLastConnectedAt = null // DISC-016: Track last successful connection time
  let discordRelayError = null // DISC-016: Track error message for error state
  let intentionalDisconnect = false
  let autoResumeBlocked = false
  let connectGeneration = 0

  // Production oauth.getDiscordTokens() is synchronous; test doubles may be async.
  function safeGetDiscordTokens() {
    return Promise.resolve()
      .then(() => getDiscordTokens())
      .catch(() => null)
  }

  function isAttemptCancelled(generation) {
    return intentionalDisconnect || autoResumeBlocked || generation !== connectGeneration
  }

  function sendToRenderer(channel, payload) {
    const mainWindow = getMainWindow()
    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.webContents.send(channel, payload)
    }
  }

  function getDiscordRelayConnectionState() {
    return {
      state: discordRelayConnectionState,
      userId: discordRelayUserId,
      retryCount: discordRelayRetryCount,
      lastConnectedAt: discordRelayLastConnectedAt,
      error: discordRelayError,
    }
  }

  function updateDiscordRelayConnectionState(state, errorMsg = null) {
    discordRelayConnectionState = state
    discordRelayError = errorMsg
    sendToRenderer('discord-relay-status', {
      state,
      userId: discordRelayUserId,
      retryCount: discordRelayRetryCount,
      lastConnectedAt: discordRelayLastConnectedAt,
      error: discordRelayError,
    })
  }

  function applyJitter(baseDelay) {
    const jitter = baseDelay * RECONNECT_CONFIG.jitterPercent / 100
    return Math.max(0, baseDelay + (Math.random() * 2 - 1) * jitter)
  }

  async function fetchRelayToken(discordAccessToken) {
    try {
      const response = await fetchImpl(`${relayUrl}/relay/session`, {
        method: 'POST',
        headers: {
          Authorization: `Bearer ${discordAccessToken}`,
          'Content-Type': 'application/json',
        },
      })

      if (!response.ok) {
        console.error('Failed to get relay token:', response.status)
        const transient = response.status === 429 || response.status === 408 || response.status >= 500
        const retryAfterRaw = response.headers?.get?.('Retry-After')
        const parsedSeconds = retryAfterRaw ? Number(retryAfterRaw) : NaN
        const retryAfterMs =
          Number.isFinite(parsedSeconds) && parsedSeconds > 0
            ? Math.min(Math.ceil(parsedSeconds * 1000), RECONNECT_CONFIG.maxDelayMs)
            : null
        return { token: null, transient, retryAfterMs, unauthorized: response.status === 401 }
      }

      const data = await response.json()
      return { token: data.relay_token || null, transient: false, retryAfterMs: null, unauthorized: false }
    } catch (e) {
      console.error('Error getting relay token:', e instanceof Error ? e.message : String(e))
      return { token: null, transient: true, retryAfterMs: null, unauthorized: false }
    }
  }

  function isTerminalTokenError(error) {
    return error?.message === 'NOT_AUTHENTICATED' || error?.message === 'TOKEN_EXPIRED'
  }

  /**
   * Stop reconnecting, invalidate any in-flight connect attempt, and ask the renderer
   * to re-authorize Discord.
   */
  function requireDiscordReauth(reason) {
    autoResumeBlocked = true
    connectGeneration++
    if (discordRelayReconnectTimer) {
      clearTimeout(discordRelayReconnectTimer)
      discordRelayReconnectTimer = null
    }
    updateDiscordRelayConnectionState('disconnected')
    sendToRenderer('discord-auth-required', { reason })
  }

  async function fetchRelaySession(tokens, generation) {
    const first = await fetchRelayToken(tokens.accessToken)
    if (isAttemptCancelled(generation)) return { token: null, aborted: true }
    if (!first.unauthorized) return { ...first, userId: tokens.userId }

    console.log('Discord relay: session rejected the Discord token, refreshing once')
    let refreshed
    try {
      refreshed = await ensureValidTokens({ forceRefresh: true })
    } catch (error) {
      if (isAttemptCancelled(generation)) return { token: null, aborted: true }
      if (isTerminalTokenError(error)) {
        return {
          token: null,
          authRequired: true,
          reason: error.message === 'TOKEN_EXPIRED' ? 'Token expired' : 'Not authenticated',
        }
      }
      console.error('Discord relay: transient token refresh failure:', error?.message || String(error))
      return { token: null, transient: true, retryAfterMs: null, userId: tokens.userId }
    }
    if (isAttemptCancelled(generation)) return { token: null, aborted: true }

    const second = await fetchRelayToken(refreshed.accessToken)
    if (isAttemptCancelled(generation)) return { token: null, aborted: true }
    if (second.unauthorized) {
      return { token: null, authRequired: true, reason: 'Discord authorization was rejected' }
    }
    return { ...second, userId: refreshed.userId || tokens.userId }
  }

  function scheduleSteadyRetry(relayToken, userId, generation) {
    if (isAttemptCancelled(generation)) {
      return
    }
    const steadyDelay = RECONNECT_CONFIG.steadyRetryDelayMs
    if (!Number.isFinite(steadyDelay) || steadyDelay <= 0) {
      return
    }
    const delay = applyJitter(steadyDelay)
    console.log(`Discord relay: scheduling slow steady retry in ${Math.round(delay)}ms`)
    discordRelayReconnectTimer = setTimeout(() => {
      discordRelayReconnectTimer = null
      if (isAttemptCancelled(generation)) {
        return
      }
      void reconnectToDiscordRelay(relayToken, userId, generation)
    }, delay)
    discordRelayReconnectTimer.unref?.()
  }

  function scheduleSessionRetry(userId, generation, retryAfterMs = null) {
    if (isAttemptCancelled(generation)) {
      return
    }
    if (discordRelayReconnectTimer) {
      clearTimeout(discordRelayReconnectTimer)
      discordRelayReconnectTimer = null
    }
    discordRelayUserId = userId
    if (discordRelayRetryCount >= RECONNECT_CONFIG.maxRetries) {
      console.log('Discord relay: max fast session retries exceeded, falling back to slow steady retry')
      updateDiscordRelayConnectionState('error', `Unable to connect after ${RECONNECT_CONFIG.maxRetries} attempts`)
      scheduleSteadyRetry('', userId, generation)
      return
    }
    updateDiscordRelayConnectionState('reconnecting')
    const baseDelay = retryAfterMs !== null ? Math.max(retryAfterMs, discordRelayRetryDelay) : discordRelayRetryDelay
    const delay = applyJitter(baseDelay)
    discordRelayReconnectTimer = setTimeout(() => {
      discordRelayReconnectTimer = null
      if (isAttemptCancelled(generation)) {
        return
      }
      discordRelayRetryCount++
      discordRelayRetryDelay = Math.min(
        discordRelayRetryDelay * RECONNECT_CONFIG.backoffMultiplier,
        RECONNECT_CONFIG.maxDelayMs,
      )
      void reconnectToDiscordRelay('', userId, generation)
    }, delay)
    discordRelayReconnectTimer.unref?.()
  }

  function scheduleReconnect(relayToken, userId, generation) {
    if (isAttemptCancelled(generation)) {
      return
    }

    if (discordRelayReconnectTimer) {
      clearTimeout(discordRelayReconnectTimer)
      discordRelayReconnectTimer = null
    }

    if (discordRelayRetryCount >= RECONNECT_CONFIG.maxRetries) {
      console.log('Discord relay: max fast retries exceeded, falling back to slow steady retry')
      updateDiscordRelayConnectionState('error', `Unable to connect after ${RECONNECT_CONFIG.maxRetries} attempts`)
      scheduleSteadyRetry(relayToken, userId, generation)
      return
    }

    updateDiscordRelayConnectionState('reconnecting')

    const delay = applyJitter(discordRelayRetryDelay)

    console.log(`Discord relay: reconnecting in ${Math.round(delay)}ms (attempt ${discordRelayRetryCount + 1}/${RECONNECT_CONFIG.maxRetries})`)

    discordRelayReconnectTimer = setTimeout(() => {
      discordRelayReconnectTimer = null
      if (isAttemptCancelled(generation)) {
        return
      }
      discordRelayRetryCount++
      discordRelayRetryDelay = Math.min(
        discordRelayRetryDelay * RECONNECT_CONFIG.backoffMultiplier,
        RECONNECT_CONFIG.maxDelayMs,
      )
      reconnectToDiscordRelay(relayToken, userId, generation)
    }, delay)
    discordRelayReconnectTimer.unref?.()
  }

  async function connectToDiscordRelay(relayToken, userId, generation = ++connectGeneration) {
    if (isAttemptCancelled(generation)) {
      return false
    }

    // Detach any existing socket BEFORE closing it so its asynchronous close event is ignored
    const previousSocket = discordRelaySocket
    discordRelaySocket = null
    if (previousSocket) {
      try {
        previousSocket.close(1000, 'Reconnecting')
      } catch {
        // ignore
      }
    }

    if (discordRelayReconnectTimer) {
      clearTimeout(discordRelayReconnectTimer)
      discordRelayReconnectTimer = null
    }

    discordRelayUserId = userId
    updateDiscordRelayConnectionState('connecting')

    try {
      const socket = new WebSocketImpl(`${relayUrl}/ws`, {
        headers: {
          Authorization: `Bearer ${relayToken}`,
        },
      })
      discordRelaySocket = socket

      socket.on('open', () => {
        if (socket !== discordRelaySocket) return
        console.log('Discord relay WebSocket connected')
        discordRelayRetryCount = 0
        discordRelayRetryDelay = RECONNECT_CONFIG.initialDelayMs
        discordRelayLastConnectedAt = now()
        updateDiscordRelayConnectionState('connected')

        socket.send(JSON.stringify({
          type: 'auth',
          userId: userId,
          capabilities: RELAY_CLIENT_CAPABILITIES,
        }))
      })

      socket.on('message', async (data) => {
        if (socket !== discordRelaySocket) return
        await handleDiscordRelayMessage(data, socket)
      })

      socket.on('close', (code, reason) => {
        if (socket !== discordRelaySocket) return
        console.log(`Discord relay WebSocket closed: code=${code}, reason=${reason}`)
        handleDiscordRelayClose(code, reason?.toString() || '', relayToken, userId, generation)
      })

      socket.on('error', (err) => {
        if (socket !== discordRelaySocket) return
        console.error('Discord relay WebSocket error:', err?.message || String(err))
      })

      return true
    } catch (e) {
      console.error('Failed to connect to Discord relay:', e)
      discordRelaySocket = null
      updateDiscordRelayConnectionState('disconnected')
      return false
    }
  }

  function getActiveSocketForUser(userId) {
    return (
      discordRelaySocket
      && discordRelaySocket.readyState === WebSocketImpl.OPEN
      && (!userId || !discordRelayUserId || String(discordRelayUserId) === String(userId))
        ? discordRelaySocket
        : null
    )
  }

  async function handleDiscordAskCommand(message, _socket) {
    const { interactionToken, question, userId, guildId, channelId, timeoutMs, ephemeral } = message

    if (!interactionToken || !question) {
      console.error('Discord relay: invalid ask command (missing interactionToken or question)')
      return
    }

    console.log(`Discord relay: processing /ask from user ${userId} (length=${String(question).length})`)

    const receivedAt = now()
    const budget = resolveAskBudget(timeoutMs, receivedAt)
    if (budget.expired) {
      console.warn('Discord relay: /ask timeout budget already expired before calling backend')
      const activeSocket = getActiveSocketForUser(userId)
      if (activeSocket) {
        activeSocket.send(JSON.stringify({
          type: 'response',
          interactionToken,
          text: DISCORD_EXPIRED_BEFORE_PROCESSING_REPLY,
        }))
      }
      return
    }

    try {
      const isPublic = ephemeral === false
      // Isolate public /ask requests completely from private conversation history & linked-story discussions.
      const sessionKey = isPublic
        ? `discord-public:${userId}:${guildId || 'dm'}:${channelId || 'dm'}`
        : `discord:${userId}:${guildId || 'dm'}:${channelId || 'dm'}`
      const language = typeof getResolvedLanguage === 'function' ? getResolvedLanguage() : 'en'
      const rawRequestSource = message.interactionId || interactionToken
      const requestId = `discord:${crypto.createHash('sha256').update(String(rawRequestSource)).digest('hex').slice(0, 32)}`

      const response = await callBackendApiOrThrow('/api/chat', {
        method: 'POST',
        timeoutMs: budget.timeoutMs,
        body: JSON.stringify({
          message: question,
          session_key: sessionKey,
          language,
          request_id: requestId,
          ...(isPublic ? { stateless_public: true } : {}),
        }),
      })

      if (now() >= budget.localDeadlineAt) {
        console.warn('Discord relay: /ask completed after local timeout budget, skipping late reply')
        return
      }

      const activeSocket = getActiveSocketForUser(userId)
      if (activeSocket) {
        const campaignMeta = typeof getActiveCampaignMeta === 'function' ? getActiveCampaignMeta() : null
        const hasAuthoritativeEmpire = typeof response.empire_name === 'string' && response.empire_name.trim().length > 0
        const hasMatchingCachedSave = (
          typeof response.save_id === 'string'
          && response.save_id.length > 0
          && typeof campaignMeta?.saveId === 'string'
          && campaignMeta.saveId.length > 0
          && response.save_id === campaignMeta.saveId
          && typeof campaignMeta?.empireName === 'string'
          && campaignMeta.empireName.trim().length > 0
        )
        const matchingEmpire = hasAuthoritativeEmpire
          ? response.empire_name
          : (hasMatchingCachedSave ? campaignMeta.empireName : '')
        const gameDate = typeof response.game_date === 'string' && response.game_date.trim()
          ? response.game_date
          : ''
        const formattedText = formatDiscordReply(
          response.text || response.response || 'No response from advisor',
          { empireName: matchingEmpire, gameDate },
        )

        activeSocket.send(JSON.stringify({
          type: 'response',
          interactionToken,
          text: formattedText,
        }))
        console.log('Discord relay: sent response back to relay')
      } else {
        console.error('Discord relay: no open WebSocket for user, dropping response')
      }
    } catch (e) {
      console.error('Discord relay: error calling backend:', e instanceof Error ? e.message : String(e))

      if (now() >= budget.localDeadlineAt) {
        console.warn('Discord relay: /ask failed after local timeout budget, skipping late error reply')
        return
      }

      const activeSocket = getActiveSocketForUser(userId)
      // Never expose raw internal error messages to Discord channels
      if (activeSocket) {
        activeSocket.send(JSON.stringify({
          type: 'response',
          interactionToken,
          text: mapDiscordErrorReply(e),
        }))
      }
    }
  }

  async function handleDiscordRelayMessage(data, socket) {
    try {
      const message = JSON.parse(data.toString())
      const { type } = message

      switch (type) {
        case 'auth_ok':
          console.log('Discord relay authenticated successfully')
          break

        case 'auth_error':
          console.error('Discord relay auth error:', message.reason)
          if (discordRelaySocket === socket) {
            discordRelaySocket = null
          }
          try { socket.close(1000, 'Auth error') } catch { /* ignore */ }
          requireDiscordReauth(message.reason || 'Auth failed')
          break

        case 'replaced':
          // Another device connected - stop retries, block auto-resume, and invalidate pending attempts
          console.log('Discord relay: connection replaced by another device')
          autoResumeBlocked = true
          connectGeneration++
          if (discordRelayReconnectTimer) {
            clearTimeout(discordRelayReconnectTimer)
            discordRelayReconnectTimer = null
          }
          if (discordRelaySocket === socket) {
            discordRelaySocket = null
          }
          try { socket.close(1000, 'Replaced') } catch { /* ignore */ }
          updateDiscordRelayConnectionState('disconnected')
          break

        case 'ask':
          await handleDiscordAskCommand(message, socket)
          break

        default:
          console.log('Discord relay: unknown message type:', type)
      }
    } catch (e) {
      console.error('Failed to parse Discord relay message:', e)
    }
  }

  async function reconnectToDiscordRelay(relayToken, userId, generation) {
    if (isAttemptCancelled(generation)) {
      return
    }
    try {
      let tokens
      try {
        tokens = await ensureValidTokens()
      } catch (tokenError) {
        if (isAttemptCancelled(generation)) return
        if (isTerminalTokenError(tokenError)) {
          console.log('Discord relay: authentication expired, need re-auth')
          requireDiscordReauth(tokenError.message === 'TOKEN_EXPIRED' ? 'Token expired' : 'Not authenticated')
          return
        }
        console.error('Discord relay: transient token refresh failure:', tokenError.message)
        scheduleReconnect(relayToken, userId, generation)
        return
      }

      if (isAttemptCancelled(generation)) return

      const tokenResult = await fetchRelaySession(tokens, generation)
      if (tokenResult.aborted || isAttemptCancelled(generation)) return

      if (tokenResult.authRequired) {
        console.log('Discord relay: relay session rejected Discord authorization, need re-auth')
        requireDiscordReauth(tokenResult.reason)
      } else if (!tokenResult.token) {
        console.log('Discord relay: failed to get fresh relay token')
        if (relayToken && discordRelayRetryCount < RECONNECT_CONFIG.maxRetries) {
          await connectToDiscordRelay(relayToken, userId, generation)
        } else if (tokenResult.transient) {
          scheduleSessionRetry(tokenResult.userId || tokens.userId, generation, tokenResult.retryAfterMs)
        } else {
          updateDiscordRelayConnectionState('disconnected')
        }
      } else {
        await connectToDiscordRelay(tokenResult.token, tokenResult.userId || tokens.userId, generation)
      }
    } catch (e) {
      console.error('Discord relay: reconnect failed:', e instanceof Error ? e.message : String(e))
      if (!isAttemptCancelled(generation)) {
        scheduleReconnect(relayToken, userId, generation)
      }
    }
  }

  function handleDiscordRelayClose(code, reason, relayToken, userId, generation) {
    discordRelaySocket = null

    if (intentionalDisconnect || generation !== connectGeneration) {
      return
    }

    if (code === 4001) {
      console.log('Discord relay: auth revoked, not retrying')
      requireDiscordReauth(reason || 'Auth revoked')
      return
    }

    if (code === 4002) {
      console.log('Discord relay: replaced by another device, not retrying')
      autoResumeBlocked = true
      connectGeneration++
      if (discordRelayReconnectTimer) {
        clearTimeout(discordRelayReconnectTimer)
        discordRelayReconnectTimer = null
      }
      updateDiscordRelayConnectionState('disconnected')
      return
    }

    scheduleReconnect(relayToken, userId, generation)
  }

  function disconnectFromDiscordRelay() {
    intentionalDisconnect = true
    autoResumeBlocked = true
    connectGeneration++

    if (discordRelayReconnectTimer) {
      clearTimeout(discordRelayReconnectTimer)
      discordRelayReconnectTimer = null
    }

    const socket = discordRelaySocket
    discordRelaySocket = null
    if (socket) {
      try {
        if (socket.readyState === WebSocketImpl.OPEN) {
          socket.send(JSON.stringify({ type: 'disconnect' }))
        }
        socket.close(1000, 'User disconnected')
      } catch {
        // ignore
      }
    }

    discordRelayUserId = null
    discordRelayRetryCount = 0
    discordRelayRetryDelay = RECONNECT_CONFIG.initialDelayMs
    updateDiscordRelayConnectionState('disconnected')
  }

  async function resolveValidTokens(generation) {
    const stored = await safeGetDiscordTokens()
    if (isAttemptCancelled(generation)) return { tokens: null, aborted: true }
    if (!stored || !stored.accessToken) return { tokens: null, error: 'Not connected to Discord' }
    try {
      const valid = await ensureValidTokens()
      if (isAttemptCancelled(generation)) return { tokens: null, aborted: true }
      return { tokens: valid }
    } catch (error) {
      if (isAttemptCancelled(generation)) return { tokens: null, aborted: true }
      if (isTerminalTokenError(error)) {
        requireDiscordReauth(error.message === 'TOKEN_EXPIRED' ? 'Token expired' : 'Not authenticated')
        return { tokens: null, error: error.message === 'TOKEN_EXPIRED' ? 'Token expired' : 'Not connected to Discord' }
      }
      return {
        tokens: null,
        transient: true,
        userId: stored.userId,
        error: error instanceof Error ? error.message : 'Token refresh failed',
      }
    }
  }

  async function startDiscordRelayIfConnected() {
    intentionalDisconnect = false
    autoResumeBlocked = false
    discordRelayRetryCount = 0
    discordRelayRetryDelay = RECONNECT_CONFIG.initialDelayMs
    const generation = ++connectGeneration
    const resolved = await resolveValidTokens(generation)
    if (resolved.aborted || isAttemptCancelled(generation)) return
    if (!resolved.tokens) {
      if (resolved.transient && resolved.userId) {
        scheduleSessionRetry(resolved.userId, generation)
      } else if (resolved.error === 'Not connected to Discord') {
        console.log('Discord relay: not connected to Discord, skipping relay connection')
      }
      return
    }
    const tokens = resolved.tokens

    console.log('Discord relay: user is connected to Discord, establishing relay connection...')

    const tokenResult = await fetchRelaySession(tokens, generation)
    if (tokenResult.aborted || isAttemptCancelled(generation)) return
    if (tokenResult.authRequired) {
      console.log('Discord relay: relay session rejected Discord authorization, need re-auth')
      requireDiscordReauth(tokenResult.reason)
      return
    }
    if (!tokenResult.token) {
      console.error('Discord relay: failed to get relay token')
      if (tokenResult.transient) {
        scheduleSessionRetry(tokenResult.userId || tokens.userId, generation, tokenResult.retryAfterMs)
      }
      return
    }

    await connectToDiscordRelay(tokenResult.token, tokenResult.userId || tokens.userId, generation)
  }

  /**
   * Reset retry budget and re-establish the Discord relay connection after OS sleep/wake.
   * Skips when intentionally disconnected, replaced by another device, or awaiting re-auth.
   */
  async function handleSystemResume() {
    if (intentionalDisconnect || autoResumeBlocked) {
      return { resumed: false, reason: 'blocked' }
    }
    const stored = await safeGetDiscordTokens()
    if (intentionalDisconnect || autoResumeBlocked) {
      return { resumed: false, reason: 'blocked' }
    }
    if (!stored || !stored.accessToken) {
      return { resumed: false, reason: 'not_connected' }
    }
    console.log('Discord relay: system resumed, resetting retry budget and reconnecting')
    await startDiscordRelayIfConnected()
    return { resumed: true }
  }

  /**
   * Used by IPC handler: connect using stored tokens, return status for UI.
   * Schedules automatic retry on transient outage errors so manual Retry never stalls recovery.
   */
  async function connectFromStoredTokens() {
    intentionalDisconnect = false
    autoResumeBlocked = false
    discordRelayRetryCount = 0
    discordRelayRetryDelay = RECONNECT_CONFIG.initialDelayMs
    const generation = ++connectGeneration
    const resolved = await resolveValidTokens(generation)
    if (resolved.aborted || isAttemptCancelled(generation)) {
      return { success: false, error: 'Disconnected' }
    }
    if (!resolved.tokens) {
      if (resolved.transient && resolved.userId) {
        scheduleSessionRetry(resolved.userId, generation)
      }
      return { success: false, error: resolved.error || 'Not connected to Discord' }
    }
    const tokens = resolved.tokens

    const tokenResult = await fetchRelaySession(tokens, generation)
    if (tokenResult.aborted || isAttemptCancelled(generation)) {
      return { success: false, error: 'Disconnected' }
    }
    if (tokenResult.authRequired) {
      requireDiscordReauth(tokenResult.reason)
      return { success: false, error: tokenResult.reason }
    }
    if (!tokenResult.token) {
      if (tokenResult.transient) {
        scheduleSessionRetry(tokenResult.userId || tokens.userId, generation, tokenResult.retryAfterMs)
      }
      return { success: false, error: 'Failed to get relay token' }
    }

    const connected = await connectToDiscordRelay(
      tokenResult.token,
      tokenResult.userId || tokens.userId,
      generation,
    )
    return { success: connected }
  }

  return {
    startDiscordRelayIfConnected,
    connectFromStoredTokens,
    disconnectFromDiscordRelay,
    getDiscordRelayConnectionState,
    handleSystemResume,
  }
}

module.exports = {
  SAFE_DISCORD_ERROR_REPLY,
  DISCORD_EXPIRED_BEFORE_PROCESSING_REPLY,
  DISCORD_ERROR_REPLIES_BY_CODE,
  DEFAULT_ASK_TIMEOUT_MS,
  RELAY_CLIENT_CAPABILITIES,
  mapDiscordErrorReply,
  formatDiscordReply,
  resolveAskBudget,
  createDiscordRelay,
}
