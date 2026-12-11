// Discord Relay WebSocket Client (DISC-008)
const crypto = require('crypto')
const WebSocket = require('ws')

const SAFE_DISCORD_ERROR_REPLY =
  '⚠️ Sorry, the Stellaris Companion advisor could not process your request right now. Please check the desktop app and try again.'

function createDiscordRelay({
  relayUrl,
  getMainWindow,
  callBackendApiOrThrow,
  getDiscordTokens,
  ensureValidTokens,
  getResolvedLanguage = () => 'en',
  WebSocketImpl = WebSocket,
  fetchImpl = globalThis.fetch,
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
    maxRetries: 10,            // Give up after 10 attempts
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
  let connectGeneration = 0

  function sendToRenderer(channel, payload) {
    const mainWindow = getMainWindow()
    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.webContents.send(channel, payload)
    }
  }

  /**
   * Get the current Discord relay connection state.
   * DISC-016: Includes lastConnectedAt for showing 'Last connected: X ago' during reconnecting
   * @returns {Object} Connection state info
   */
  function getDiscordRelayConnectionState() {
    return {
      state: discordRelayConnectionState,
      userId: discordRelayUserId,
      retryCount: discordRelayRetryCount,
      lastConnectedAt: discordRelayLastConnectedAt,
      error: discordRelayError,
    }
  }

  /**
   * Update connection state and notify renderer.
   * DISC-016: Includes lastConnectedAt and error for full status indicator
   * @param {string} state - New connection state
   * @param {string} [errorMsg] - Optional error message for error state
   */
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

  /**
   * Get a relay token from the Cloudflare relay service.
   *
   * @param {string} discordAccessToken - Discord OAuth access token
   * @returns {Promise<string|null>} Relay token or null on failure
   */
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
   * Stop reconnecting and ask the renderer to re-authorize Discord.
   * Shared by relay close 4001, the relay's auth_error message, a /relay/session 401
   * that survives a token refresh, and terminal OAuth refresh failures.
   */
  function requireDiscordReauth(reason) {
    if (discordRelayReconnectTimer) {
      clearTimeout(discordRelayReconnectTimer)
      discordRelayReconnectTimer = null
    }
    updateDiscordRelayConnectionState('disconnected')
    sendToRenderer('discord-auth-required', { reason })
  }

  /**
   * Exchange the Discord access token for a relay token. A 401 means the relay no longer
   * accepts this Discord token, so refresh it once and retry; a second 401 (or a
   * terminal refresh failure) means the user must re-authorize.
   *
   * @returns {Promise<{token: string|null, userId?: string, transient?: boolean,
   *   retryAfterMs?: number|null, authRequired?: boolean, reason?: string, aborted?: boolean}>}
   */
  async function fetchRelaySession(tokens, generation) {
    const first = await fetchRelayToken(tokens.accessToken)
    if (intentionalDisconnect || generation !== connectGeneration) return { token: null, aborted: true }
    if (!first.unauthorized) return { ...first, userId: tokens.userId }

    console.log('Discord relay: session rejected the Discord token, refreshing once')
    let refreshed
    try {
      refreshed = await ensureValidTokens({ forceRefresh: true })
    } catch (error) {
      if (intentionalDisconnect || generation !== connectGeneration) return { token: null, aborted: true }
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
    if (intentionalDisconnect || generation !== connectGeneration) return { token: null, aborted: true }

    const second = await fetchRelayToken(refreshed.accessToken)
    if (intentionalDisconnect || generation !== connectGeneration) return { token: null, aborted: true }
    if (second.unauthorized) {
      return { token: null, authRequired: true, reason: 'Discord authorization was rejected' }
    }
    return { ...second, userId: refreshed.userId || tokens.userId }
  }

  function scheduleSessionRetry(userId, generation, retryAfterMs = null) {
    if (intentionalDisconnect || generation !== connectGeneration) {
      return
    }
    if (discordRelayReconnectTimer) {
      clearTimeout(discordRelayReconnectTimer)
      discordRelayReconnectTimer = null
    }
    if (discordRelayRetryCount >= RECONNECT_CONFIG.maxRetries) {
      console.log('Discord relay: max session retries exceeded, giving up')
      updateDiscordRelayConnectionState('error', `Unable to connect after ${RECONNECT_CONFIG.maxRetries} attempts`)
      return
    }
    discordRelayUserId = userId
    updateDiscordRelayConnectionState('reconnecting')
    const baseDelay = retryAfterMs !== null ? Math.max(retryAfterMs, discordRelayRetryDelay) : discordRelayRetryDelay
    const jitter = baseDelay * RECONNECT_CONFIG.jitterPercent / 100
    const delay = Math.max(0, baseDelay + (Math.random() * 2 - 1) * jitter)
    discordRelayReconnectTimer = setTimeout(() => {
      discordRelayReconnectTimer = null
      if (intentionalDisconnect || generation !== connectGeneration) {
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
    if (intentionalDisconnect || generation !== connectGeneration) {
      return
    }

    if (discordRelayReconnectTimer) {
      clearTimeout(discordRelayReconnectTimer)
      discordRelayReconnectTimer = null
    }

    if (discordRelayRetryCount >= RECONNECT_CONFIG.maxRetries) {
      console.log('Discord relay: max retries exceeded, giving up')
      updateDiscordRelayConnectionState('error', `Unable to connect after ${RECONNECT_CONFIG.maxRetries} attempts`)
      return
    }

    updateDiscordRelayConnectionState('reconnecting')

    const jitter = discordRelayRetryDelay * RECONNECT_CONFIG.jitterPercent / 100
    const delay = Math.max(0, discordRelayRetryDelay + (Math.random() * 2 - 1) * jitter)

    console.log(`Discord relay: reconnecting in ${Math.round(delay)}ms (attempt ${discordRelayRetryCount + 1}/${RECONNECT_CONFIG.maxRetries})`)

    discordRelayReconnectTimer = setTimeout(() => {
      discordRelayReconnectTimer = null
      if (intentionalDisconnect || generation !== connectGeneration) {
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

  /**
   * Connect to the Discord relay WebSocket.
   * Authenticates with relay_token in Authorization header.
   *
   * DISC-008: WebSocket client connecting to Cloudflare DO
   *
   * @param {string} relayToken - The relay token from /relay/session
   * @param {string} userId - The Discord user ID
   * @returns {Promise<boolean>} True if connection initiated
   */
  async function connectToDiscordRelay(relayToken, userId, generation = ++connectGeneration) {
    if (intentionalDisconnect && generation !== connectGeneration) {
      return false
    }
    intentionalDisconnect = false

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

    // Clear any pending reconnect timer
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
        discordRelayLastConnectedAt = Date.now()
        updateDiscordRelayConnectionState('connected')

        socket.send(JSON.stringify({
          type: 'auth',
          userId: userId,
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

  /**
   * Handle /ask command from Discord relay.
   * Routes to local Python backend's /api/chat endpoint.
   *
   * DISC-008: Route incoming 'ask' messages to POST /api/chat
   *
   * @param {Object} message - The ask command message
   */
  async function handleDiscordAskCommand(message, socket) {
    const { interactionToken, question, userId, guildId, channelId } = message

    if (!interactionToken || !question) {
      console.error('Discord relay: invalid ask command (missing interactionToken or question)')
      return
    }

    console.log(`Discord relay: processing /ask from user ${userId} (length=${String(question).length})`)

    try {
      // Build session key per DISC-009 pattern: discord:{user_id}:{guild_id}:{channel_id}
      const sessionKey = `discord:${userId}:${guildId || 'dm'}:${channelId || 'dm'}`
      const language = typeof getResolvedLanguage === 'function' ? getResolvedLanguage() : 'en'
      const rawRequestSource = message.interactionId || interactionToken
      const requestId = `discord:${crypto.createHash('sha256').update(String(rawRequestSource)).digest('hex').slice(0, 32)}`

      const response = await callBackendApiOrThrow('/api/chat', {
        method: 'POST',
        timeoutMs: 195_000,
        body: JSON.stringify({
          message: question,
          session_key: sessionKey,
          language,
          request_id: requestId,
        }),
      })

      const activeSocket =
        discordRelaySocket
        && discordRelaySocket.readyState === WebSocketImpl.OPEN
        && (!userId || !discordRelayUserId || String(discordRelayUserId) === String(userId))
          ? discordRelaySocket
          : null

      if (activeSocket) {
        activeSocket.send(JSON.stringify({
          type: 'response',
          interactionToken,
          text: response.text || response.response || 'No response from advisor',
        }))
        console.log('Discord relay: sent response back to relay')
      } else {
        console.error('Discord relay: no open WebSocket for user, dropping response')
      }
    } catch (e) {
      console.error('Discord relay: error calling backend:', e instanceof Error ? e.message : String(e))

      const activeSocket =
        discordRelaySocket
        && discordRelaySocket.readyState === WebSocketImpl.OPEN
        && (!userId || !discordRelayUserId || String(discordRelayUserId) === String(userId))
          ? discordRelaySocket
          : null

      // Never expose raw internal error messages to Discord channels
      if (activeSocket) {
        activeSocket.send(JSON.stringify({
          type: 'response',
          interactionToken,
          text: SAFE_DISCORD_ERROR_REPLY,
        }))
      }
    }
  }

  /**
   * Handle incoming message from Discord relay.
   *
   * DISC-008: Handle incoming /ask messages and route to backend
   *
   * @param {Buffer|string} data - Raw WebSocket message
   */
  async function handleDiscordRelayMessage(data, socket) {
    try {
      const message = JSON.parse(data.toString())
      const { type } = message

      switch (type) {
        case 'auth_ok':
          console.log('Discord relay authenticated successfully')
          break

        case 'auth_error':
          // The relay follows auth_error with close(4001). Detaching the socket means that
          // close is ignored, so take the same re-auth path here instead of waiting for it.
          console.error('Discord relay auth error:', message.reason)
          if (discordRelaySocket === socket) {
            discordRelaySocket = null
          }
          try { socket.close(1000, 'Auth error') } catch { /* ignore */ }
          requireDiscordReauth(message.reason || 'Auth failed')
          break

        case 'replaced':
          // Another device connected - don't retry
          console.log('Discord relay: connection replaced by another device')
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

  /**
   * Reconnect to Discord relay, refreshing token if needed.
   *
   * DISC-011: Uses ensureValidTokens to auto-refresh Discord tokens before reconnecting
   *
   * @param {string} relayToken - Current relay token (may be expired)
   * @param {string} userId - Discord user ID
   */
  async function reconnectToDiscordRelay(relayToken, userId, generation) {
    if (intentionalDisconnect || generation !== connectGeneration) {
      return
    }
    try {
      let tokens
      try {
        tokens = await ensureValidTokens()
      } catch (tokenError) {
        if (intentionalDisconnect || generation !== connectGeneration) return
        if (isTerminalTokenError(tokenError)) {
          console.log('Discord relay: authentication expired, need re-auth')
          requireDiscordReauth(tokenError.message === 'TOKEN_EXPIRED' ? 'Token expired' : 'Not authenticated')
          return
        }
        // Transient refresh error (network/5xx): preserve tokens and retry with backoff
        console.error('Discord relay: transient token refresh failure:', tokenError.message)
        scheduleReconnect(relayToken, userId, generation)
        return
      }

      if (intentionalDisconnect || generation !== connectGeneration) return

      const tokenResult = await fetchRelaySession(tokens, generation)
      if (tokenResult.aborted || intentionalDisconnect || generation !== connectGeneration) return

      if (tokenResult.authRequired) {
        console.log('Discord relay: relay session rejected Discord authorization, need re-auth')
        requireDiscordReauth(tokenResult.reason)
      } else if (!tokenResult.token) {
        console.log('Discord relay: failed to get fresh relay token')
        if (relayToken) {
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
      if (!intentionalDisconnect && generation === connectGeneration) {
        scheduleReconnect(relayToken, userId, generation)
      }
    }
  }

  /**
   * Handle WebSocket close event with reconnection logic.
   *
   * DISC-008: Reconnection with exponential backoff
   */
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
      updateDiscordRelayConnectionState('disconnected')
      return
    }

    // All retryable close codes (including 1001/1006) use bounded exponential backoff
    scheduleReconnect(relayToken, userId, generation)
  }

  /**
   * Disconnect from Discord relay.
   */
  function disconnectFromDiscordRelay() {
    intentionalDisconnect = true
    connectGeneration++

    if (discordRelayReconnectTimer) {
      clearTimeout(discordRelayReconnectTimer)
      discordRelayReconnectTimer = null
    }

    // Detach socket ref BEFORE closing so its async close event is ignored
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
    const stored = await getDiscordTokens()
    if (intentionalDisconnect || generation !== connectGeneration) return { tokens: null, aborted: true }
    if (!stored || !stored.accessToken) return { tokens: null, error: 'Not connected to Discord' }
    try {
      const valid = await ensureValidTokens()
      if (intentionalDisconnect || generation !== connectGeneration) return { tokens: null, aborted: true }
      return { tokens: valid }
    } catch (error) {
      if (intentionalDisconnect || generation !== connectGeneration) return { tokens: null, aborted: true }
      if (isTerminalTokenError(error)) {
        requireDiscordReauth(error.message === 'TOKEN_EXPIRED' ? 'Token expired' : 'Not authenticated')
        return { tokens: null, error: error.message === 'TOKEN_EXPIRED' ? 'Token expired' : 'Not connected to Discord' }
      }
      return { tokens: null, error: error instanceof Error ? error.message : 'Token refresh failed' }
    }
  }

  /**
   * Start Discord relay connection if user is connected to Discord.
   * Called after OAuth completes or on app startup.
   */
  async function startDiscordRelayIfConnected() {
    intentionalDisconnect = false
    discordRelayRetryCount = 0
    discordRelayRetryDelay = RECONNECT_CONFIG.initialDelayMs
    const generation = ++connectGeneration
    const resolved = await resolveValidTokens(generation)
    if (resolved.aborted || !resolved.tokens) {
      if (!resolved.aborted && resolved.error === 'Not connected to Discord') {
        console.log('Discord relay: not connected to Discord, skipping relay connection')
      }
      return
    }
    const tokens = resolved.tokens

    console.log('Discord relay: user is connected to Discord, establishing relay connection...')

    const tokenResult = await fetchRelaySession(tokens, generation)
    if (tokenResult.aborted || intentionalDisconnect || generation !== connectGeneration) return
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
   * Used by IPC handler: connect using stored tokens, return status for UI.
   */
  async function connectFromStoredTokens() {
    intentionalDisconnect = false
    discordRelayRetryCount = 0
    discordRelayRetryDelay = RECONNECT_CONFIG.initialDelayMs
    const generation = ++connectGeneration
    const resolved = await resolveValidTokens(generation)
    if (resolved.aborted) {
      return { success: false, error: 'Disconnected' }
    }
    if (!resolved.tokens) {
      return { success: false, error: resolved.error || 'Not connected to Discord' }
    }
    const tokens = resolved.tokens

    const tokenResult = await fetchRelaySession(tokens, generation)
    if (tokenResult.aborted || intentionalDisconnect || generation !== connectGeneration) {
      return { success: false, error: 'Disconnected' }
    }
    if (tokenResult.authRequired) {
      requireDiscordReauth(tokenResult.reason)
      return { success: false, error: tokenResult.reason }
    }
    if (!tokenResult.token) {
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
  }
}

module.exports = {
  SAFE_DISCORD_ERROR_REPLY,
  createDiscordRelay,
}
