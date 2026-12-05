const crypto = require('crypto')
const http = require('http')

const OAUTH_SECURITY_HEADERS = {
  'Cache-Control': 'no-store',
  'Content-Security-Policy': "default-src 'none'; frame-ancestors 'none'",
  'X-Content-Type-Options': 'nosniff',
  Connection: 'close',
}

function escapeHtml(value) {
  return String(value ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')
}

function timingSafeStringEqual(left, right) {
  if (typeof left !== 'string' || typeof right !== 'string') return false
  const leftBuf = Buffer.from(left, 'utf8')
  const rightBuf = Buffer.from(right, 'utf8')
  if (leftBuf.length !== rightBuf.length) return false
  return crypto.timingSafeEqual(leftBuf, rightBuf)
}

function renderHtmlPage(heading, bodyLines) {
  const paragraphs = bodyLines
    .filter(Boolean)
    .map((line) => `<p>${escapeHtml(line)}</p>`)
    .join('\n')
  return [
    '<!DOCTYPE html>',
    '<html>',
    '<head><meta charset="utf-8"><title>Stellaris Companion</title></head>',
    '<body>',
    `<h1>${escapeHtml(heading)}</h1>`,
    paragraphs,
    '</body>',
    '</html>',
  ].join('\n')
}

function createDiscordOAuth({
  clientId,
  shell,
  store,
  getSecret,
  setSecret,
  secretKeys,
  onConnected,
  fetchImpl = globalThis.fetch,
  timeoutMs = 5 * 60 * 1000,
  createServer = http.createServer,
}) {
  if (!shell) throw new Error('createDiscordOAuth: shell is required')
  if (!store) throw new Error('createDiscordOAuth: store is required')
  if (typeof getSecret !== 'function') throw new Error('createDiscordOAuth: getSecret() is required')
  if (typeof setSecret !== 'function') throw new Error('createDiscordOAuth: setSecret() is required')
  if (!secretKeys?.accessToken || !secretKeys?.refreshToken) throw new Error('createDiscordOAuth: secretKeys.accessToken/refreshToken are required')

  // Active in-flight OAuth flow controller (for cancellation / cleanup on quit)
  let activeFlow = null
  let authGeneration = 0
  let refreshInFlight = null

  function setOnConnected(next) {
    onConnected = next
  }

  function cancel() {
    if (activeFlow) {
      activeFlow.finish({ success: false, error: 'Authorization cancelled' })
    }
  }

  /**
   * Generate a random code_verifier for PKCE (43-128 characters).
   * Uses base64url encoding per RFC 7636.
   * @returns {string} Code verifier string
   */
  function generateCodeVerifier() {
    return crypto.randomBytes(32).toString('base64url')
  }

  /**
   * Generate code_challenge from code_verifier using S256 method.
   * code_challenge = base64url(sha256(code_verifier))
   * @param {string} codeVerifier - The code verifier
   * @returns {string} Code challenge string
   */
  function generateCodeChallenge(codeVerifier) {
    return crypto.createHash('sha256').update(codeVerifier).digest('base64url')
  }

  /**
   * Store Discord OAuth tokens securely via safeStorage.
   *
   * @param {Object} tokens - Token data from exchangeCodeForTokens
   */
  function storeDiscordTokens(tokens) {
    setSecret(secretKeys.accessToken, tokens.accessToken)
    if (tokens.refreshToken) {
      setSecret(secretKeys.refreshToken, tokens.refreshToken)
    }

    if (tokens.userId) {
      store.set('discordUserId', tokens.userId)
    }
    if (tokens.username) {
      store.set('discordUsername', tokens.username)
    }
    store.set('discordTokenExpiry', new Date(tokens.expiresAt).toISOString())
  }

  /**
   * Get stored Discord OAuth tokens.
   *
   * @returns {Object|null} Token data or null if not connected
   */
  function getDiscordTokens() {
    const accessToken = getSecret(secretKeys.accessToken)
    const refreshToken = getSecret(secretKeys.refreshToken)
    const userId = store.get('discordUserId')
    const username = store.get('discordUsername')
    const expiryStr = store.get('discordTokenExpiry')

    if (!accessToken || !userId) {
      return null
    }

    return {
      accessToken,
      refreshToken,
      userId,
      username,
      expiresAt: expiryStr ? new Date(expiryStr).getTime() : null,
    }
  }

  /**
   * Clear Discord OAuth tokens (disconnect).
   */
  function clearDiscordTokens() {
    authGeneration++
    refreshInFlight = null
    setSecret(secretKeys.accessToken, null)
    setSecret(secretKeys.refreshToken, null)
    store.delete('discordUserId')
    store.delete('discordUsername')
    store.delete('discordTokenExpiry')
  }

  /**
   * Check if Discord is connected (has valid tokens).
   *
   * @returns {Promise<Object>} Connection status with user info if connected
   */
  async function getDiscordConnectionStatus() {
    const tokens = await getDiscordTokens()

    if (!tokens) {
      return { connected: false }
    }

    // Check if token is expired (with 5 minute buffer)
    const now = Date.now()
    const isExpired = tokens.expiresAt && (tokens.expiresAt - 5 * 60 * 1000) < now

    if (isExpired && tokens.refreshToken) {
      return {
        connected: true,
        needsRefresh: true,
        userId: tokens.userId,
        username: tokens.username,
      }
    }

    return {
      connected: !isExpired,
      userId: tokens.userId,
      username: tokens.username,
    }
  }

  /**
   * Exchange authorization code for tokens.
   * Uses PKCE - no client_secret required.
   *
   * @param {string} code - Authorization code from Discord
   * @param {string} redirectUri - The redirect URI used in the auth request
   * @param {string} codeVerifier - The PKCE code verifier
   * @returns {Promise<Object>} Token response with access_token, refresh_token, user info
   */
  async function exchangeCodeForTokens(code, redirectUri, codeVerifier) {
    const tokenResponse = await fetchImpl('https://discord.com/api/oauth2/token', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/x-www-form-urlencoded',
      },
      body: new URLSearchParams({
        client_id: clientId,
        grant_type: 'authorization_code',
        code: code,
        redirect_uri: redirectUri,
        code_verifier: codeVerifier,
      }),
    })

    if (!tokenResponse.ok) {
      const errorText = await tokenResponse.text().catch(() => '')
      throw new Error(`Token exchange failed: ${tokenResponse.status} - ${errorText}`)
    }

    const tokenData = await tokenResponse.json()

    if (!tokenData.access_token) {
      throw new Error('No access token in response')
    }

    const userResponse = await fetchImpl('https://discord.com/api/v10/users/@me', {
      headers: {
        Authorization: `Bearer ${tokenData.access_token}`,
      },
    })

    if (!userResponse.ok) {
      throw new Error(`Failed to fetch user info: ${userResponse.status}`)
    }

    const userData = await userResponse.json()

    return {
      accessToken: tokenData.access_token,
      refreshToken: tokenData.refresh_token,
      expiresIn: tokenData.expires_in,
      expiresAt: Date.now() + (tokenData.expires_in * 1000),
      userId: userData.id,
      username: userData.username,
    }
  }

  /**
   * Start the Discord OAuth PKCE flow.
   * Opens a browser for user authorization and catches the callback.
   *
   * DISC-007: OAuth PKCE uses code_verifier/code_challenge, CSRF state, localhost callback
   *
   * @returns {Promise<Object>} Result with tokens or error
   */
  async function startDiscordOAuth() {
    if (!clientId) {
      return { success: false, error: 'Discord client ID not configured' }
    }

    // Cancel any existing in-flight OAuth flow and close its callback server
    cancel()
    const flowGeneration = ++authGeneration

    // Local per-flow PKCE & CSRF state
    const codeVerifier = generateCodeVerifier()
    const codeChallenge = generateCodeChallenge(codeVerifier)
    const expectedState = crypto.randomBytes(32).toString('base64url')

    return new Promise((resolve) => {
      let settled = false
      let consumed = false
      let timer = null

      const sendHtml = (res, statusCode, heading, bodyLines) => {
        if (res.writableEnded || res.headersSent) return
        res.writeHead(statusCode, {
          ...OAUTH_SECURITY_HEADERS,
          'Content-Type': 'text/html; charset=utf-8',
        })
        res.end(renderHtmlPage(heading, bodyLines))
      }

      const sendText = (res, statusCode, text) => {
        if (res.writableEnded || res.headersSent) return
        res.writeHead(statusCode, {
          ...OAUTH_SECURITY_HEADERS,
          'Content-Type': 'text/plain; charset=utf-8',
        })
        res.end(text)
      }

      const server = createServer(async (req, res) => {
        const address = server.address()
        const port = typeof address === 'object' && address ? address.port : null
        const expectedHost = port ? `127.0.0.1:${port}` : null

        if (req.method !== 'GET') {
          sendText(res, 405, 'Method not allowed')
          return
        }

        if (!expectedHost || req.headers.host !== expectedHost) {
          sendText(res, 403, 'Invalid host')
          return
        }

        let url
        try {
          url = new URL(req.url, `http://${expectedHost}`)
        } catch {
          sendText(res, 400, 'Invalid request')
          return
        }

        if (url.pathname !== '/callback') {
          sendText(res, 404, 'Not found')
          return
        }

        const returnedState = url.searchParams.get('state')
        if (!timingSafeStringEqual(returnedState, expectedState)) {
          sendHtml(res, 400, 'Authorization Failed', [
            'Invalid or missing authorization state.',
            'You can close this window and try again from Stellaris Companion.',
          ])
          return
        }

        if (consumed || settled) {
          sendHtml(res, 409, 'Authorization Already Handled', [
            'This authorization request has already been processed.',
            'You can close this window.',
          ])
          return
        }
        consumed = true

        const code = url.searchParams.get('code')
        const error = url.searchParams.get('error')
        const errorDescription = url.searchParams.get('error_description')

        if (error) {
          const safeErrorMessage = errorDescription || error
          sendHtml(res, 200, 'Authorization Failed', [
            safeErrorMessage,
            'You can close this window.',
          ])
          finish({ success: false, error: safeErrorMessage })
          return
        }

        if (!code) {
          sendHtml(res, 400, 'Authorization Failed', [
            'No authorization code received.',
            'You can close this window.',
          ])
          finish({ success: false, error: 'No authorization code received' })
          return
        }

        const redirectUri = `http://${expectedHost}/callback`

        try {
          const tokens = await exchangeCodeForTokens(code, redirectUri, codeVerifier)
          if (settled || flowGeneration !== authGeneration) {
            sendHtml(res, 409, 'Authorization Expired', [
              'This authorization request has expired.',
              'You can close this window.',
            ])
            return
          }

          await storeDiscordTokens(tokens)

          sendHtml(res, 200, 'Connected to Discord!', [
            'You can close this window and return to Stellaris Companion.',
          ])

          finish({
            success: true,
            userId: tokens.userId,
            username: tokens.username,
          })

          // Start Discord relay connection after OAuth resolves
          setImmediate(async () => {
            if (flowGeneration !== authGeneration) return
            if (typeof onConnected === 'function') {
              try {
                await onConnected()
              } catch (callbackErr) {
                console.error('Discord OAuth: onConnected callback failed:', callbackErr)
              }
            }
          })
        } catch (e) {
          const errMessage = e instanceof Error ? e.message : String(e)
          sendHtml(res, 502, 'Authorization Failed', [
            errMessage,
            'You can close this window.',
          ])
          finish({ success: false, error: errMessage })
        }
      })

      const finish = (result) => {
        if (settled) return
        settled = true
        if (timer) {
          clearTimeout(timer)
          timer = null
        }
        try {
          server.close()
        } catch {
          // ignore
        }
        server.closeIdleConnections?.()
        if (activeFlow?.finish === finish) {
          activeFlow = null
        }
        resolve(result)
      }

      server.requestTimeout = 10_000
      server.headersTimeout = 10_000
      server.maxConnections = 8

      activeFlow = { finish }

      server.on('error', (err) => {
        console.error('OAuth callback server error:', err)
        finish({ success: false, error: `Server error: ${err.message}` })
      })

      timer = setTimeout(() => {
        finish({ success: false, error: 'Authorization timeout' })
      }, timeoutMs)
      timer.unref?.()

      server.listen(0, '127.0.0.1', () => {
        if (settled) {
          try { server.close() } catch { /* ignore */ }
          return
        }
        const port = server.address().port
        const authUrl = new URL('https://discord.com/oauth2/authorize')
        authUrl.searchParams.set('client_id', clientId)
        authUrl.searchParams.set('response_type', 'code')
        authUrl.searchParams.set('redirect_uri', `http://127.0.0.1:${port}/callback`)
        authUrl.searchParams.set('scope', 'identify guilds')
        authUrl.searchParams.set('state', expectedState)
        authUrl.searchParams.set('code_challenge', codeChallenge)
        authUrl.searchParams.set('code_challenge_method', 'S256')

        console.log(`Discord OAuth: Opening browser for authorization (port ${port})`)

        Promise.resolve(shell.openExternal(authUrl.toString())).catch((err) => {
          finish({ success: false, error: err instanceof Error ? err.message : String(err) })
        })
      })
    })
  }

  // =============================================================================
  // Discord Token Refresh Flow (DISC-011)
  // =============================================================================

  /**
   * Refresh the Discord access token using the refresh token.
   * Calls Discord's token endpoint with grant_type=refresh_token.
   *
   * DISC-011: Token refresh flow - no client_secret required for PKCE public clients
   *
   * @param {string} refreshToken - The OAuth refresh token
   * @returns {Promise<Object>} New token data with access_token, refresh_token, expiry
   * @throws {Error} If refresh fails (terminal errors have err.isTerminalAuthError = true)
   */
  async function refreshAccessToken(refreshToken, existingTokens = null, expectedGeneration = authGeneration) {
    if (!refreshToken) {
      const error = new Error('No refresh token provided')
      error.isTerminalAuthError = true
      throw error
    }

    if (!clientId) {
      throw new Error('Discord client ID not configured')
    }

    console.log('Discord OAuth: refreshing access token...')

    const tokenResponse = await fetchImpl('https://discord.com/api/oauth2/token', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/x-www-form-urlencoded',
      },
      body: new URLSearchParams({
        client_id: clientId,
        grant_type: 'refresh_token',
        refresh_token: refreshToken,
      }),
    })

    if (!tokenResponse.ok) {
      const errorText = await tokenResponse.text().catch(() => '')
      console.error('Discord OAuth: token refresh failed:', tokenResponse.status)
      const error = new Error(`Token refresh failed: ${tokenResponse.status}`)
      error.status = tokenResponse.status
      if (errorText) {
        try {
          const parsed = JSON.parse(errorText)
          if (parsed?.error) error.oauthError = parsed.error
        } catch {
          // ignore non-JSON body
        }
      }
      // Only terminal 400/401 grant errors invalidate the refresh token; client/request
      // configuration errors or transient 5xx/429 failures must preserve stored tokens.
      if (
        (tokenResponse.status === 400 || tokenResponse.status === 401)
        && error.oauthError !== 'invalid_client'
        && error.oauthError !== 'invalid_request'
      ) {
        error.isTerminalAuthError = true
      }
      throw error
    }

    const tokenData = await tokenResponse.json()

    if (!tokenData.access_token) {
      throw new Error('No access token in refresh response')
    }

    if (expectedGeneration !== authGeneration) {
      throw new Error('NOT_AUTHENTICATED')
    }

    const rotatedTokens = {
      accessToken: tokenData.access_token,
      refreshToken: tokenData.refresh_token || refreshToken,
      expiresIn: tokenData.expires_in,
      expiresAt: Date.now() + (tokenData.expires_in * 1000),
      userId: existingTokens?.userId,
      username: existingTokens?.username,
    }
    // Persist rotated refresh/access tokens immediately before fetching profile metadata
    // so a transient /users/@me error never loses single-use refresh tokens.
    await storeDiscordTokens(rotatedTokens)
    console.log('Discord OAuth: token refreshed successfully')

    try {
      const userResponse = await fetchImpl('https://discord.com/api/v10/users/@me', {
        headers: {
          Authorization: `Bearer ${tokenData.access_token}`,
        },
      })

      if (expectedGeneration !== authGeneration) {
        throw new Error('NOT_AUTHENTICATED')
      }

      if (!userResponse.ok) {
        const error = new Error(`Failed to fetch user info after refresh: ${userResponse.status}`)
        error.status = userResponse.status
        if (userResponse.status === 401) {
          error.isTerminalAuthError = true
          throw error
        }
        if (rotatedTokens.userId) {
          return rotatedTokens
        }
        throw error
      }

      const userData = await userResponse.json()
      if (expectedGeneration !== authGeneration) {
        throw new Error('NOT_AUTHENTICATED')
      }

      const completeTokens = {
        ...rotatedTokens,
        userId: userData.id || rotatedTokens.userId,
        username: userData.username || rotatedTokens.username,
      }
      await storeDiscordTokens(completeTokens)
      return completeTokens
    } catch (error) {
      if (error?.message === 'NOT_AUTHENTICATED' || error?.isTerminalAuthError) {
        throw error
      }
      if (expectedGeneration !== authGeneration) {
        throw new Error('NOT_AUTHENTICATED')
      }
      if (rotatedTokens.userId) {
        return rotatedTokens
      }
      throw error
    }
  }

  /**
   * Ensure we have valid Discord tokens, refreshing if necessary.
   * Checks if access token expires within 5 minutes and refreshes proactively.
   * Serializes concurrent refreshes and prevents disconnected flows from writing back.
   *
   * DISC-011: Check token expiry before each reconnect attempt
   *
   * @param {Object} [options]
   * @param {boolean} [options.forceRefresh] - Refresh even if the access token has not
   *   expired yet (e.g. a service rejected it with 401). An in-flight refresh is shared.
   * @returns {Promise<Object>} Valid token data
   * @throws {Error} If not authenticated or refresh fails
   */
  async function ensureValidTokens({ forceRefresh = false } = {}) {
    if (refreshInFlight) {
      return await refreshInFlight
    }

    const gen = authGeneration
    const run = (async () => {
      const tokens = await getDiscordTokens()
      if (gen !== authGeneration) {
        throw new Error('NOT_AUTHENTICATED')
      }

      if (!tokens || !tokens.accessToken) {
        throw new Error('NOT_AUTHENTICATED')
      }

      const expiryBuffer = 5 * 60 * 1000
      const needsRefresh = forceRefresh
        || (tokens.expiresAt && tokens.expiresAt < (Date.now() + expiryBuffer))

      if (!needsRefresh) {
        return tokens
      }

      console.log(forceRefresh
        ? 'Discord OAuth: access token rejected, attempting refresh...'
        : 'Discord OAuth: access token expiring soon, attempting refresh...')

      if (!tokens.refreshToken) {
        await clearDiscordTokens()
        throw new Error('TOKEN_EXPIRED')
      }

      try {
        const newTokens = await refreshAccessToken(tokens.refreshToken, tokens, gen)
        if (gen !== authGeneration) {
          throw new Error('NOT_AUTHENTICATED')
        }
        console.log('Discord OAuth: tokens refreshed and stored')
        return newTokens
      } catch (error) {
        if (error?.message === 'NOT_AUTHENTICATED' || gen !== authGeneration) {
          throw new Error('NOT_AUTHENTICATED')
        }
        console.error('Discord OAuth: refresh failed:', error instanceof Error ? error.message : String(error))
        if (error?.isTerminalAuthError) {
          await clearDiscordTokens()
          throw new Error('TOKEN_EXPIRED')
        }
        const transientError = new Error('TOKEN_REFRESH_FAILED')
        transientError.transient = true
        transientError.cause = error
        throw transientError
      }
    })()

    const tracked = run.finally(() => {
      if (refreshInFlight === tracked) {
        refreshInFlight = null
      }
    })
    refreshInFlight = tracked
    return await tracked
  }

  return {
    startDiscordOAuth,
    cancel,
    getDiscordTokens,
    clearDiscordTokens,
    getDiscordConnectionStatus,
    ensureValidTokens,
    setOnConnected,
  }
}

module.exports = {
  createDiscordOAuth,
  escapeHtml,
  timingSafeStringEqual,
}
