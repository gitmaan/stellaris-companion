const { nativeText } = require('../main/nativeI18n')
const assert = require('node:assert/strict')
const { EventEmitter } = require('node:events')
const http = require('node:http')
const test = require('node:test')

const { createDiscordOAuth, escapeHtml, timingSafeStringEqual } = require('../main/discord/oauth')
const {
  RELAY_CLIENT_CAPABILITIES,
  mapDiscordErrorReply,
  formatDiscordReply,
  resolveAskBudget,
  createDiscordRelay,
} = require('../main/discord/relay')
const { registerDiscordIpcHandlers } = require('../main/ipc/discord')

function createMemoryStore(initial = {}) {
  const data = new Map(Object.entries(initial))
  return {
    get: (key, fallback) => (data.has(key) ? data.get(key) : fallback),
    set: (key, value) => data.set(key, value),
    delete: (key) => data.delete(key),
  }
}

function rawHttpRequest({ port, method = 'GET', path = '/', host }) {
  return new Promise((resolve, reject) => {
    const req = http.request({
      hostname: '127.0.0.1',
      port,
      method,
      path,
      headers: host ? { Host: host } : {},
    }, (res) => {
      const chunks = []
      res.on('data', (chunk) => chunks.push(chunk))
      res.on('end', () => {
        resolve({
          statusCode: res.statusCode,
          headers: res.headers,
          body: Buffer.concat(chunks).toString('utf8'),
        })
      })
    })
    req.on('error', reject)
    req.end()
  })
}

test('discord IPC handlers cancel sign-in and do not expose dead discord:get-tokens channel', async () => {
  let cancelled = 0
  const handlers = new Map()
  registerDiscordIpcHandlers({
    ipcMain: { handle: (channel, fn) => handlers.set(channel, fn) },
    validateSender: () => {},
    discordOAuth: { cancel: () => { cancelled += 1 } },
    discordRelay: {},
  })
  assert.equal(handlers.has('discord:get-tokens'), false)
  await handlers.get('discord:cancel-connect')({})
  assert.equal(cancelled, 1)
  assert.equal(handlers.has('discord:connect'), true)
  assert.equal(handlers.has('discord:status'), true)
})

test('Discord OAuth enforces CSRF state, GET/Host checks, CSP, HTML escaping, and single-use callback', async () => {
  assert.equal(escapeHtml('<script>"a&b\'</script>'), '&lt;script&gt;&quot;a&amp;b&#39;&lt;/script&gt;')
  assert.equal(timingSafeStringEqual('abc', 'abc'), true)
  assert.equal(timingSafeStringEqual('abc', 'abd'), false)
  assert.equal(timingSafeStringEqual('abc', 'abcd'), false)

  const secrets = new Map()
  const store = createMemoryStore()
  let openedAuthUrl = null
  const openedPromise = new Promise((resolve) => {
    openedAuthUrl = resolve
  })

  const oauth = createDiscordOAuth({
    clientId: 'discord-client-123',
    shell: {
      openExternal: (url) => {
        openedAuthUrl(new URL(url))
      },
    },
    store,
    getSecret: (k) => secrets.get(k) || '',
    setSecret: (k, v) => (v ? secrets.set(k, v) : secrets.delete(k)),
    secretKeys: { accessToken: 'access', refreshToken: 'refresh' },
    fetchImpl: async (url) => {
      if (String(url).includes('/oauth2/token')) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            access_token: 'discord-access-token',
            refresh_token: 'discord-refresh-token',
            expires_in: 3600,
          }),
        }
      }
      return {
        ok: true,
        status: 200,
        json: async () => ({ id: 'user-99', username: 'admiral' }),
      }
    },
  })

  const flowPromise = oauth.startDiscordOAuth()
  const authUrl = await openedPromise
  const redirectUri = new URL(authUrl.searchParams.get('redirect_uri'))
  const port = Number(redirectUri.port)
  const state = authUrl.searchParams.get('state')

  assert.ok(state && state.length >= 43, 'CSRF state must be 32+ random bytes base64url')
  assert.equal(authUrl.searchParams.get('code_challenge_method'), 'S256')

  // Reject non-GET
  const postRes = await rawHttpRequest({ port, method: 'POST', path: `/callback?state=${state}&code=abc` })
  assert.equal(postRes.statusCode, 405)
  assert.equal(postRes.headers['content-security-policy'], "default-src 'none'; frame-ancestors 'none'")

  // Reject mismatched Host header (DNS rebinding protection)
  const badHostRes = await rawHttpRequest({
    port,
    method: 'GET',
    path: `/callback?state=${state}&code=abc`,
    host: `evil.example:${port}`,
  })
  assert.equal(badHostRes.statusCode, 403)

  // Reject missing or wrong CSRF state without terminating valid flow
  const badStateRes = await rawHttpRequest({
    port,
    method: 'GET',
    path: '/callback?state=forged&code=abc',
  })
  assert.equal(badStateRes.statusCode, 400)
  assert.equal(badStateRes.headers['content-security-policy'], "default-src 'none'; frame-ancestors 'none'")

  // Valid GET + Host + state succeeds and stores tokens
  const okRes = await rawHttpRequest({
    port,
    method: 'GET',
    path: `/callback?state=${encodeURIComponent(state)}&code=valid-code`,
  })
  assert.equal(okRes.statusCode, 200)
  assert.equal(okRes.headers['content-security-policy'], "default-src 'none'; frame-ancestors 'none'")
  assert.equal(okRes.body.includes('<script>'), false)

  const result = await flowPromise
  assert.deepEqual(result, { success: true, userId: 'user-99', username: 'admiral' })
  assert.equal(oauth.getDiscordTokens().accessToken, 'discord-access-token')
})

test('Discord OAuth escapes HTML error descriptions and closes cleanly on cancel', async () => {
  const secrets = new Map()
  const store = createMemoryStore()
  let resolveAuthUrl
  const authUrlPromise = new Promise((r) => { resolveAuthUrl = r })

  const oauth = createDiscordOAuth({
    clientId: 'discord-client-123',
    shell: { openExternal: (url) => resolveAuthUrl(new URL(url)) },
    store,
    getSecret: (k) => secrets.get(k) || '',
    setSecret: (k, v) => (v ? secrets.set(k, v) : secrets.delete(k)),
    secretKeys: { accessToken: 'access', refreshToken: 'refresh' },
  })

  const flowPromise = oauth.startDiscordOAuth()
  const authUrl = await authUrlPromise
  const port = Number(new URL(authUrl.searchParams.get('redirect_uri')).port)
  const state = authUrl.searchParams.get('state')

  const xssPayload = '<img src=x onerror=alert(1)>'
  const errRes = await rawHttpRequest({
    port,
    path: `/callback?state=${encodeURIComponent(state)}&error=access_denied&error_description=${encodeURIComponent(xssPayload)}`,
  })
  assert.equal(errRes.statusCode, 200)
  assert.equal(errRes.headers['content-security-policy'], "default-src 'none'; frame-ancestors 'none'")
  assert.equal(errRes.body.includes('<img'), false)
  assert.ok(errRes.body.includes('&lt;img src=x onerror=alert(1)&gt;'))

  const result = await flowPromise
  assert.equal(result.success, false)

  // Starting a second flow and calling cancel() resolves cleanly and closes server
  let resolveSecondUrl
  const secondUrlPromise = new Promise((r) => { resolveSecondUrl = r })
  const oauth2 = createDiscordOAuth({
    clientId: 'discord-client-123',
    shell: { openExternal: (url) => resolveSecondUrl(new URL(url)) },
    store,
    getSecret: (k) => secrets.get(k) || '',
    setSecret: (k, v) => (v ? secrets.set(k, v) : secrets.delete(k)),
    secretKeys: { accessToken: 'access', refreshToken: 'refresh' },
  })
  const cancelFlow = oauth2.startDiscordOAuth()
  await secondUrlPromise
  oauth2.cancel()
  assert.deepEqual(await cancelFlow, { success: false, error: 'Authorization cancelled' })
})

test('Discord OAuth preserves tokens on transient network/5xx refresh failures and wipes only on 400/401', async () => {
  const createFixture = (fetchImpl) => {
    const secrets = new Map([['access', 'old-access'], ['refresh', 'keep-refresh']])
    const store = createMemoryStore({
      discordUserId: 'user-1',
      discordUsername: 'admiral',
      discordTokenExpiry: new Date(Date.now() - 10_000).toISOString(),
    })
    return {
      secrets,
      store,
      oauth: createDiscordOAuth({
        clientId: 'client-1',
        shell: { openExternal: () => {} },
        store,
        getSecret: (k) => secrets.get(k) || '',
        setSecret: (k, v) => (v ? secrets.set(k, v) : secrets.delete(k)),
        secretKeys: { accessToken: 'access', refreshToken: 'refresh' },
        fetchImpl,
      }),
    }
  }

  // Network error must NOT wipe tokens
  const netCase = createFixture(async () => { throw new Error('ECONNRESET') })
  await assert.rejects(netCase.oauth.ensureValidTokens(), /TOKEN_REFRESH_FAILED/)
  assert.equal(netCase.oauth.getDiscordTokens()?.refreshToken, 'keep-refresh')

  // HTTP 503 must NOT wipe tokens
  const outageCase = createFixture(async () => ({ ok: false, status: 503, text: async () => 'Service unavailable' }))
  await assert.rejects(outageCase.oauth.ensureValidTokens(), /TOKEN_REFRESH_FAILED/)
  assert.equal(outageCase.oauth.getDiscordTokens()?.refreshToken, 'keep-refresh')

  // HTTP 429 must NOT wipe tokens
  const rateLimitCase = createFixture(async () => ({ ok: false, status: 429, text: async () => 'Too Many Requests' }))
  await assert.rejects(rateLimitCase.oauth.ensureValidTokens(), /TOKEN_REFRESH_FAILED/)
  assert.equal(rateLimitCase.oauth.getDiscordTokens()?.refreshToken, 'keep-refresh')

  // Terminal HTTP 400 invalid_grant MUST wipe tokens
  const revoked400 = createFixture(async () => ({
    ok: false,
    status: 400,
    text: async () => JSON.stringify({ error: 'invalid_grant' }),
  }))
  await assert.rejects(revoked400.oauth.ensureValidTokens(), /TOKEN_EXPIRED/)
  assert.equal(revoked400.oauth.getDiscordTokens(), null)

  // Terminal HTTP 401 MUST wipe tokens
  const revoked401 = createFixture(async () => ({
    ok: false,
    status: 401,
    text: async () => JSON.stringify({ error: 'unauthorized' }),
  }))
  await assert.rejects(revoked401.oauth.ensureValidTokens(), /TOKEN_EXPIRED/)
  assert.equal(revoked401.oauth.getDiscordTokens(), null)
})

test('Discord relay ignores stale socket close, bounds 1001/1006 retries, skips reconnect on intentional disconnect, and sanitizes /ask', async (t) => {
  const createdSockets = []
  class FakeWebSocket extends EventEmitter {
    static OPEN = 1
    constructor(url, opts) {
      super()
      this.url = url
      this.opts = opts
      this.readyState = FakeWebSocket.OPEN
      this.sent = []
      this.closedWith = null
      createdSockets.push(this)
    }
    send(data) {
      this.sent.push(JSON.parse(data))
    }
    close(code, reason) {
      this.readyState = 3
      this.closedWith = { code, reason }
    }
  }

  const chatCalls = []
  let failChat = false
  const statusEvents = []
  const relay = createDiscordRelay({
    relayUrl: 'wss://relay.example',
    getMainWindow: () => ({
      isDestroyed: () => false,
      webContents: { send: (ch, payload) => statusEvents.push({ ch, payload }) },
    }),
    callBackendApiOrThrow: async (endpoint, options) => {
      chatCalls.push({ endpoint, body: JSON.parse(options.body) })
      if (failChat) throw new Error('sqlite3.OperationalError: database path /secret/path locked')
      return { text: 'Fortify the choke point.' }
    },
    getDiscordTokens: async () => ({ accessToken: 'tok-1', userId: 'u-1' }),
    ensureValidTokens: async () => ({ accessToken: 'tok-1', userId: 'u-1' }),
    getResolvedLanguage: () => 'ja',
    WebSocketImpl: FakeWebSocket,
    fetchImpl: async () => ({
      ok: true,
      json: async () => ({ relay_token: 'relay-tok-1' }),
    }),
    reconnectConfig: {
      initialDelayMs: 5,
      maxDelayMs: 20,
      backoffMultiplier: 2,
      maxRetries: 2,
      jitterPercent: 0,
    },
  })

  // Connect socket 1 then replace with socket 2; stale close on socket 1 must be ignored
  await relay.connectFromStoredTokens()
  const socket1 = createdSockets[0]
  socket1.emit('open')
  await relay.connectFromStoredTokens()
  const socket2 = createdSockets[1]
  socket2.emit('open')

  socket1.emit('close', 1006, 'stale close')
  assert.equal(relay.getDiscordRelayConnectionState().state, 'connected')

  // Capture console.log to ensure private question text is NEVER logged
  const logged = []
  t.mock.method(console, 'log', (...args) => logged.push(args.join(' ')))

  // /ask sends user language and never logs question content
  const secretQuestion = 'TOP_SECRET_FLEET_COORDINATES_42'
  socket2.emit('message', JSON.stringify({
    type: 'ask',
    interactionToken: 'tok-abc',
    question: secretQuestion,
    userId: 'u-1',
    guildId: 'g-1',
    channelId: 'c-1',
  }))
  await new Promise((r) => setImmediate(r))
  assert.equal(chatCalls.length, 1)
  assert.equal(chatCalls[0].body.language, 'ja')
  assert.equal(chatCalls[0].body.message, secretQuestion)
  assert.equal(logged.some((line) => line.includes(secretQuestion)), false)

  // Backend error hides raw e.message from Discord reply
  failChat = true
  socket2.emit('message', JSON.stringify({
    type: 'ask',
    interactionToken: 'tok-err',
    question: 'Will this fail?',
    userId: 'u-1',
  }))
  await new Promise((r) => setImmediate(r))
  const errReply = socket2.sent.find((msg) => msg.interactionToken === 'tok-err')
  assert.equal(errReply.text, nativeText('ja', 'discord.generic'))
  assert.equal(errReply.text.includes('sqlite3'), false)
  assert.equal(errReply.text.includes('/secret/path'), false)

  // Close with 1006 respects maxRetries (2) instead of looping forever
  socket2.emit('close', 1006, 'deploy')
  await new Promise((r) => setTimeout(r, 25))
  assert.equal(createdSockets.length, 3)
  createdSockets[2].emit('close', 1001, 'going away')
  await new Promise((r) => setTimeout(r, 35))
  assert.equal(createdSockets.length, 4)
  createdSockets[3].emit('close', 1006, 'still down')
  await new Promise((r) => setTimeout(r, 40))
  assert.equal(createdSockets.length, 4)
  assert.equal(relay.getDiscordRelayConnectionState().state, 'error')

  // Manual retry after maxRetries resets retry budget so closing before 'open' still retries
  await relay.connectFromStoredTokens()
  assert.equal(relay.getDiscordRelayConnectionState().retryCount, 0)
  const retrySocket = createdSockets[4]
  retrySocket.emit('close', 1006, 'closed before open')
  assert.equal(relay.getDiscordRelayConnectionState().state, 'reconnecting')
  await new Promise((r) => setTimeout(r, 25))
  assert.equal(createdSockets.length, 6)

  // Startup connect after hitting retries also resets retry budget
  await relay.startDiscordRelayIfConnected()
  assert.equal(relay.getDiscordRelayConnectionState().retryCount, 0)
  const startupSocket = createdSockets[6]

  // Intentional disconnect prevents reconnect even if async close arrives after disconnect
  relay.disconnectFromDiscordRelay()
  startupSocket.emit('close', 1006, 'late close after disconnect')
  await new Promise((r) => setTimeout(r, 30))
  assert.equal(createdSockets.length, 7)
  assert.equal(relay.getDiscordRelayConnectionState().state, 'disconnected')
})

test('discord OAuth serializes concurrent refreshes, saves rotated tokens before user lookup, and blocks stale generation writes', async () => {
  const secrets = new Map([
    ['acc', 'expired-access'],
    ['ref', 'refresh-1'],
  ])
  const store = createMemoryStore({
    discordUserId: 'u-1',
    discordUsername: 'admiral',
    discordTokenExpiry: new Date(Date.now() - 60_000).toISOString(),
  })

  let tokenCalls = 0
  let releaseRefresh = null
  const refreshGate = new Promise((resolve) => {
    releaseRefresh = resolve
  })

  const oauth = createDiscordOAuth({
    clientId: 'client-123',
    shell: { openExternal: async () => {} },
    store,
    getSecret: (k) => secrets.get(k) || '',
    setSecret: (k, v) => {
      if (v === null) secrets.delete(k)
      else secrets.set(k, v)
    },
    secretKeys: { accessToken: 'acc', refreshToken: 'ref' },
    fetchImpl: async (url) => {
      if (String(url).includes('/oauth2/token')) {
        tokenCalls += 1
        await refreshGate
        return {
          ok: true,
          json: async () => ({
            access_token: `new-access-${tokenCalls}`,
            refresh_token: `new-refresh-${tokenCalls}`,
            expires_in: 3600,
          }),
        }
      }
      // Transient 503 on users/@me must NOT drop rotated tokens when userId is already stored
      return { ok: false, status: 503 }
    },
  })

  // Concurrent ensureValidTokens() calls share one refresh request
  const p1 = oauth.ensureValidTokens()
  const p2 = oauth.ensureValidTokens()
  releaseRefresh()
  const [res1, res2] = await Promise.all([p1, p2])
  assert.equal(tokenCalls, 1)
  assert.equal(res1.accessToken, 'new-access-1')
  assert.equal(res2.refreshToken, 'new-refresh-1')
  assert.equal(secrets.get('acc'), 'new-access-1')
  assert.equal(secrets.get('ref'), 'new-refresh-1')

  // Calling clearDiscordTokens() mid-refresh prevents stale refresh from overwriting disconnected state
  secrets.set('acc', 'expired-2')
  secrets.set('ref', 'refresh-2')
  store.set('discordTokenExpiry', new Date(Date.now() - 60_000).toISOString())
  let releaseSecondRefresh = null
  const secondGate = new Promise((resolve) => {
    releaseSecondRefresh = resolve
  })
  const oauth2 = createDiscordOAuth({
    clientId: 'client-123',
    shell: { openExternal: async () => {} },
    store,
    getSecret: (k) => secrets.get(k) || '',
    setSecret: (k, v) => {
      if (v === null) secrets.delete(k)
      else secrets.set(k, v)
    },
    secretKeys: { accessToken: 'acc', refreshToken: 'ref' },
    fetchImpl: async (url) => {
      if (String(url).includes('/oauth2/token')) {
        await secondGate
        return {
          ok: true,
          json: async () => ({
            access_token: 'zombie-access',
            refresh_token: 'zombie-refresh',
            expires_in: 3600,
          }),
        }
      }
      return { ok: true, json: async () => ({ id: 'u-1', username: 'admiral' }) }
    },
  })

  const pending = oauth2.ensureValidTokens()
  await new Promise((r) => setImmediate(r))
  oauth2.clearDiscordTokens()
  releaseSecondRefresh()
  await assert.rejects(pending, /NOT_AUTHENTICATED/)
  assert.equal(secrets.has('acc'), false)
  assert.equal(secrets.has('ref'), false)
})

test('discord relay refreshes tokens before initial connect and sends deterministic /api/chat request_id', async () => {
  const callOrder = []
  const chatBodies = []
  const createdSockets = []

  class FakeSocket extends EventEmitter {
    constructor(url, opts) {
      super()
      this.url = url
      this.opts = opts
      this.readyState = 1
      this.sent = []
      createdSockets.push(this)
    }
    send(msg) {
      this.sent.push(JSON.parse(msg))
    }
    close() {
      this.readyState = 3
    }
  }
  FakeSocket.OPEN = 1

  const relay = createDiscordRelay({
    relayUrl: 'https://relay.example',
    getMainWindow: () => null,
    callBackendApiOrThrow: async (endpoint, opts) => {
      chatBodies.push({ endpoint, body: JSON.parse(opts.body) })
      return { text: 'Hold the chokepoint.' }
    },
    getDiscordTokens: async () => ({ accessToken: 'stale-tok', userId: 'u-1' }),
    ensureValidTokens: async () => {
      callOrder.push('ensureValidTokens')
      return { accessToken: 'fresh-tok', userId: 'u-1' }
    },
    WebSocketImpl: FakeSocket,
    fetchImpl: async (_url, opts) => {
      callOrder.push(`relaySession:${opts.headers.Authorization}`)
      return { ok: true, json: async () => ({ relay_token: 'relay-fresh' }) }
    },
  })

  await relay.startDiscordRelayIfConnected()
  assert.deepEqual(callOrder, ['ensureValidTokens', 'relaySession:Bearer fresh-tok'])

  const socket = createdSockets[0]
  socket.emit('open')
  const askPayload = {
    type: 'ask',
    interactionId: 'inter-999',
    interactionToken: 'tok-999',
    question: 'Strategy?',
    userId: 'u-1',
  }
  socket.emit('message', JSON.stringify(askPayload))
  socket.emit('message', JSON.stringify(askPayload))
  await new Promise((r) => setImmediate(r))

  assert.equal(chatBodies.length, 2)
  assert.equal(chatBodies[0].endpoint, '/api/chat')
  assert.match(chatBodies[0].body.request_id, /^discord:/)
  assert.equal(chatBodies[0].body.request_id, chatBodies[1].body.request_id)
})

test('Discord OAuth cancel does not abort in-flight refresh rotation and invalid_client preserves refresh token', async () => {
  const secrets = new Map([
    ['acc', 'expired-acc'],
    ['ref', 'refresh-initial'],
  ])
  const store = createMemoryStore({
    discordUserId: 'u-1',
    discordUsername: 'admiral',
    discordTokenExpiry: new Date(Date.now() - 60_000).toISOString(),
  })

  let releaseRefresh = null
  const refreshGate = new Promise((resolve) => {
    releaseRefresh = resolve
  })

  const oauth = createDiscordOAuth({
    clientId: 'client-123',
    shell: { openExternal: async () => {} },
    store,
    getSecret: (k) => secrets.get(k) || '',
    setSecret: (k, v) => {
      if (v === null) secrets.delete(k)
      else secrets.set(k, v)
    },
    secretKeys: { accessToken: 'acc', refreshToken: 'ref' },
    fetchImpl: async (url) => {
      if (String(url).includes('/oauth2/token')) {
        await refreshGate
        return {
          ok: true,
          json: async () => ({
            access_token: 'rotated-access',
            refresh_token: 'rotated-refresh',
            expires_in: 3600,
          }),
        }
      }
      return { ok: true, json: async () => ({ id: 'u-1', username: 'admiral' }) }
    },
  })

  const inFlight = oauth.ensureValidTokens()
  await new Promise((r) => setImmediate(r))
  oauth.cancel()
  releaseRefresh()
  const rotated = await inFlight
  assert.equal(rotated.accessToken, 'rotated-access')
  assert.equal(rotated.refreshToken, 'rotated-refresh')
  assert.equal(secrets.get('ref'), 'rotated-refresh')

  // HTTP 400 invalid_client must preserve tokens instead of treating client config as revoked grant
  const oauthInvalidClient = createDiscordOAuth({
    clientId: 'client-123',
    shell: { openExternal: async () => {} },
    store: createMemoryStore({
      discordUserId: 'u-1',
      discordUsername: 'admiral',
      discordTokenExpiry: new Date(Date.now() - 60_000).toISOString(),
    }),
    getSecret: (k) => secrets.get(k) || '',
    setSecret: (k, v) => {
      if (v === null) secrets.delete(k)
      else secrets.set(k, v)
    },
    secretKeys: { accessToken: 'acc', refreshToken: 'ref' },
    fetchImpl: async () => ({
      ok: false,
      status: 400,
      text: async () => JSON.stringify({ error: 'invalid_client' }),
    }),
  })
  await assert.rejects(oauthInvalidClient.ensureValidTokens(), /TOKEN_REFRESH_FAILED/)
  assert.equal(secrets.get('ref'), 'rotated-refresh')
})

test('Discord relay delivers /ask replies across same-user reconnect, drops for different user, retries transient session errors, and emits discord-auth-required on 4001', async () => {
  const createdSockets = []
  const rendererEvents = []
  class FakeSocket extends EventEmitter {
    static OPEN = 1
    constructor(url, opts) {
      super()
      this.url = url
      this.opts = opts
      this.readyState = FakeSocket.OPEN
      this.sent = []
      createdSockets.push(this)
    }
    send(msg) {
      this.sent.push(JSON.parse(msg))
    }
    close() {
      this.readyState = 3
    }
  }

  let releaseChat = null
  const chatGate = new Promise((resolve) => {
    releaseChat = resolve
  })

  const relay = createDiscordRelay({
    relayUrl: 'https://relay.example',
    getMainWindow: () => ({
      isDestroyed: () => false,
      webContents: { send: (ch, payload) => rendererEvents.push({ ch, payload }) },
    }),
    callBackendApiOrThrow: async () => {
      await chatGate
      return { text: 'Resumed reply' }
    },
    getDiscordTokens: async () => ({ accessToken: 'tok-1', userId: 'u-1' }),
    ensureValidTokens: async () => ({ accessToken: 'tok-1', userId: 'u-1' }),
    WebSocketImpl: FakeSocket,
    fetchImpl: async () => ({ ok: true, json: async () => ({ relay_token: 'relay-tok' }) }),
  })

  await relay.connectFromStoredTokens()
  const socket1 = createdSockets[0]
  socket1.emit('open')
  socket1.emit('message', JSON.stringify({
    type: 'ask',
    interactionToken: 'inter-tok-1',
    question: 'Wait for me',
    userId: 'u-1',
  }))
  await new Promise((r) => setImmediate(r))

  // Replace socket1 with socket2 for the same authenticated user before /api/chat completes.
  await relay.connectFromStoredTokens()
  const socket2 = createdSockets[1]
  socket2.emit('open')

  releaseChat()
  await new Promise((r) => setImmediate(r))
  assert.equal(socket1.sent.some((msg) => msg.type === 'response'), false)
  assert.equal(socket2.sent.some((msg) => msg.type === 'response' && msg.text === 'Resumed reply'), true)

  // The real relay sends auth_error and then closes with 4001 (cloudflare/src/durable-object.ts).
  socket2.emit('message', JSON.stringify({ type: 'auth_error', reason: 'Token revoked' }))
  await new Promise((r) => setImmediate(r))
  socket2.emit('close', 4001, 'Auth failed')
  assert.deepEqual(
    rendererEvents.filter((event) => event.ch === 'discord-auth-required'),
    [{ ch: 'discord-auth-required', payload: { reason: 'Token revoked' } }],
  )
  assert.equal(relay.getDiscordRelayConnectionState().state, 'disconnected')

  // A bare 4001 close (no auth_error first) also asks for re-auth.
  await relay.connectFromStoredTokens()
  const socket3 = createdSockets[2]
  socket3.emit('open')
  socket3.emit('close', 4001, 'Token revoked')
  assert.deepEqual(
    rendererEvents.filter((event) => event.ch === 'discord-auth-required').map((event) => event.payload),
    [{ reason: 'Token revoked' }, { reason: 'Token revoked' }],
  )

  // Transient 503 on initial /relay/session schedules a retry instead of stranding disconnected.
  let sessionCalls = 0
  const retrySockets = []
  class RetrySocket extends FakeSocket {
    constructor(url, opts) {
      super(url, opts)
      retrySockets.push(this)
    }
  }
  const retryingRelay = createDiscordRelay({
    relayUrl: 'https://relay.example',
    getMainWindow: () => ({ isDestroyed: () => false, webContents: { send: () => {} } }),
    callBackendApiOrThrow: async () => ({ text: 'ok' }),
    getDiscordTokens: async () => ({ accessToken: 'tok-2', userId: 'u-2' }),
    ensureValidTokens: async () => ({ accessToken: 'tok-2', userId: 'u-2' }),
    WebSocketImpl: RetrySocket,
    reconnectConfig: { initialDelayMs: 10, maxDelayMs: 50, jitterPercent: 0 },
    fetchImpl: async () => {
      sessionCalls += 1
      if (sessionCalls === 1) {
        return { ok: false, status: 503, headers: new Headers({ 'Retry-After': '0.01' }) }
      }
      return { ok: true, json: async () => ({ relay_token: 'relay-tok-retry' }) }
    },
  })
  await retryingRelay.startDiscordRelayIfConnected()
  assert.equal(retryingRelay.getDiscordRelayConnectionState().state, 'reconnecting')
  await new Promise((r) => setTimeout(r, 40))
  assert.equal(sessionCalls, 2)
  assert.equal(retrySockets.length, 1)
  retryingRelay.disconnectFromDiscordRelay()

  // A refusal that a retry cannot fix is shown instead of leaving Retry silent.
  const refusedRelay = createDiscordRelay({
    relayUrl: 'https://relay.example',
    getMainWindow: () => ({ isDestroyed: () => false, webContents: { send: () => {} } }),
    callBackendApiOrThrow: async () => ({ text: 'ok' }),
    getDiscordTokens: async () => ({ accessToken: 'tok-3', userId: 'u-3' }),
    ensureValidTokens: async () => ({ accessToken: 'tok-3', userId: 'u-3' }),
    WebSocketImpl: RetrySocket,
    fetchImpl: async () => ({ ok: false, status: 403, headers: new Headers() }),
  })
  assert.equal((await refusedRelay.connectFromStoredTokens()).success, false)
  assert.equal(refusedRelay.getDiscordRelayConnectionState().state, 'error')
})

test('Discord relay refreshes the Discord token once on a /relay/session 401 and asks for re-auth if it is still rejected', async () => {
  class FakeSocket extends EventEmitter {
    static OPEN = 1
    constructor(url, opts) {
      super()
      this.url = url
      this.opts = opts
      this.readyState = FakeSocket.OPEN
      this.sent = []
    }
    send(msg) {
      this.sent.push(JSON.parse(msg))
    }
    close() {
      this.readyState = 3
    }
  }

  function makeRelay({ sessionStatuses, refreshError = null }) {
    const rendererEvents = []
    const ensureCalls = []
    const sessionAuth = []
    const sockets = []
    class TrackedSocket extends FakeSocket {
      constructor(url, opts) {
        super(url, opts)
        sockets.push(this)
      }
    }
    const relay = createDiscordRelay({
      relayUrl: 'https://relay.example',
      getMainWindow: () => ({
        isDestroyed: () => false,
        webContents: { send: (ch, payload) => rendererEvents.push({ ch, payload }) },
      }),
      callBackendApiOrThrow: async () => ({ text: 'ok' }),
      getDiscordTokens: async () => ({ accessToken: 'tok-old', userId: 'u-1' }),
      ensureValidTokens: async (options = {}) => {
        ensureCalls.push(options)
        if (options.forceRefresh) {
          if (refreshError) throw new Error(refreshError)
          return { accessToken: 'tok-new', userId: 'u-1' }
        }
        return { accessToken: 'tok-old', userId: 'u-1' }
      },
      WebSocketImpl: TrackedSocket,
      reconnectConfig: { initialDelayMs: 10, maxDelayMs: 50, jitterPercent: 0 },
      fetchImpl: async (_url, init) => {
        sessionAuth.push(init.headers.Authorization)
        const status = sessionStatuses.shift() ?? 200
        if (status !== 200) return { ok: false, status, headers: new Headers() }
        return { ok: true, json: async () => ({ relay_token: 'relay-tok' }) }
      },
    })
    return { relay, rendererEvents, ensureCalls, sessionAuth, sockets }
  }

  const authRequired = (events) => events.filter((event) => event.ch === 'discord-auth-required')

  // 401 then OK after one forced refresh: connects with the refreshed token, no re-auth prompt.
  const recovered = makeRelay({ sessionStatuses: [401, 200] })
  assert.deepEqual(await recovered.relay.connectFromStoredTokens(), { success: true })
  assert.deepEqual(recovered.sessionAuth, ['Bearer tok-old', 'Bearer tok-new'])
  assert.equal(recovered.ensureCalls.filter((options) => options.forceRefresh).length, 1)
  assert.equal(recovered.sockets.length, 1)
  assert.deepEqual(authRequired(recovered.rendererEvents), [])
  recovered.relay.disconnectFromDiscordRelay()

  // Still 401 after the refresh: re-auth, no backoff retries.
  const rejected = makeRelay({ sessionStatuses: [401, 401, 401, 401] })
  await rejected.relay.startDiscordRelayIfConnected()
  assert.equal(rejected.sessionAuth.length, 2)
  assert.equal(rejected.relay.getDiscordRelayConnectionState().state, 'disconnected')
  assert.equal(authRequired(rejected.rendererEvents).length, 1)
  await new Promise((r) => setTimeout(r, 40))
  assert.equal(rejected.sessionAuth.length, 2)
  assert.equal(rejected.sockets.length, 0)

  // The IPC connect path reports the re-auth instead of a generic error.
  const rejectedIpc = makeRelay({ sessionStatuses: [401, 401] })
  const ipcResult = await rejectedIpc.relay.connectFromStoredTokens()
  assert.equal(ipcResult.success, false)
  assert.notEqual(ipcResult.error, 'Failed to get relay token')
  assert.equal(authRequired(rejectedIpc.rendererEvents).length, 1)

  // A terminal refresh failure also goes straight to re-auth.
  const expired = makeRelay({ sessionStatuses: [401], refreshError: 'TOKEN_EXPIRED' })
  await expired.relay.startDiscordRelayIfConnected()
  assert.equal(expired.sessionAuth.length, 1)
  assert.deepEqual(authRequired(expired.rendererEvents).map((event) => event.payload), [{ reason: 'Token expired' }])
})

test('Discord OAuth forceRefresh refreshes a token that has not expired yet', async () => {
  const secrets = new Map([['acc', 'still-valid-access'], ['ref', 'refresh-1']])
  const tokenCalls = []
  const oauth = createDiscordOAuth({
    clientId: 'client-123',
    shell: { openExternal: async () => {} },
    store: createMemoryStore({
      discordUserId: 'u-1',
      discordUsername: 'admiral',
      discordTokenExpiry: new Date(Date.now() + 60 * 60_000).toISOString(),
    }),
    getSecret: (k) => secrets.get(k) || '',
    setSecret: (k, v) => {
      if (v === null) secrets.delete(k)
      else secrets.set(k, v)
    },
    secretKeys: { accessToken: 'acc', refreshToken: 'ref' },
    fetchImpl: async (url) => {
      if (String(url).includes('/oauth2/token')) {
        tokenCalls.push(url)
        return {
          ok: true,
          json: async () => ({ access_token: 'forced-access', refresh_token: 'refresh-2', expires_in: 3600 }),
        }
      }
      return { ok: true, json: async () => ({ id: 'u-1', username: 'admiral' }) }
    },
  })

  const unforced = await oauth.ensureValidTokens()
  assert.equal(unforced.accessToken, 'still-valid-access')
  assert.equal(tokenCalls.length, 0)

  const forced = await oauth.ensureValidTokens({ forceRefresh: true })
  assert.equal(forced.accessToken, 'forced-access')
  assert.equal(tokenCalls.length, 1)
  assert.equal(secrets.get('ref'), 'refresh-2')
})

test('Discord relay recovers via slow steady retry, synchronous token getter on resume, manual retry outage recovery, and replaced race guard', async () => {
  const createdSockets = []
  class FakeSocket extends EventEmitter {
    static OPEN = 1
    constructor(url, opts) {
      super()
      this.url = url
      this.opts = opts
      this.readyState = FakeSocket.OPEN
      this.sent = []
      createdSockets.push(this)
    }
    send(msg) {
      this.sent.push(JSON.parse(msg))
    }
    close() {
      this.readyState = 3
    }
  }

  let failSessionCalls = 0
  const relay = createDiscordRelay({
    relayUrl: 'https://relay.example',
    getMainWindow: () => ({ isDestroyed: () => false, webContents: { send: () => {} } }),
    callBackendApiOrThrow: async () => ({ text: 'ok' }),
    // Synchronous getter matching production electron/main/discord/oauth.js
    getDiscordTokens: () => ({ accessToken: 'tok-1', userId: 'u-1' }),
    ensureValidTokens: async () => ({ accessToken: 'tok-1', userId: 'u-1' }),
    WebSocketImpl: FakeSocket,
    fetchImpl: async () => {
      if (failSessionCalls > 0) {
        failSessionCalls -= 1
        return { ok: false, status: 503, headers: new Headers() }
      }
      return { ok: true, json: async () => ({ relay_token: 'relay-tok' }) }
    },
    reconnectConfig: {
      initialDelayMs: 5,
      maxDelayMs: 10,
      backoffMultiplier: 2,
      maxRetries: 1,
      steadyRetryDelayMs: 30,
      jitterPercent: 0,
    },
  })

  await relay.startDiscordRelayIfConnected()
  createdSockets[0].emit('open')
  assert.deepEqual(createdSockets[0].sent[0].capabilities, RELAY_CLIENT_CAPABILITIES)

  // Drop -> fast retry 1 -> drop again -> enters 'error' AND schedules slow steady retry
  createdSockets[0].emit('close', 1006, 'outage')
  await new Promise((r) => setTimeout(r, 15))
  assert.equal(createdSockets.length, 2)
  createdSockets[1].emit('close', 1006, 'still down')
  assert.equal(relay.getDiscordRelayConnectionState().state, 'error')

  // Slow steady retry automatically creates socket 3 and recovers when opened
  await new Promise((r) => setTimeout(r, 50))
  assert.equal(createdSockets.length, 3)
  createdSockets[2].emit('open')
  assert.equal(relay.getDiscordRelayConnectionState().state, 'connected')
  // The relay confirms every accepted sign-in, and only that ends the outage.
  createdSockets[2].emit('message', '{"type":"auth_ok"}')
  assert.equal(relay.getDiscordRelayConnectionState().retryCount, 0)

  // System resume works with synchronous getDiscordTokens() and reconnects cleanly
  const resumed = await relay.handleSystemResume()
  assert.deepEqual(resumed, { resumed: true })
  assert.equal(createdSockets.length, 4)
  createdSockets[3].emit('open')

  // Clicking manual Retry during a transient 503 outage still schedules automatic recovery
  failSessionCalls = 1
  const manualRetry = await relay.connectFromStoredTokens()
  assert.equal(manualRetry.success, false)
  assert.equal(relay.getDiscordRelayConnectionState().state, 'reconnecting')
  await new Promise((r) => setTimeout(r, 25))
  assert.equal(createdSockets.length, 5)
  createdSockets[4].emit('open')

  // Replaced by another device blocks auto-resume on wake
  createdSockets[4].emit('message', JSON.stringify({ type: 'replaced' }))
  await new Promise((r) => setImmediate(r))
  const afterReplaced = await relay.handleSystemResume()
  assert.deepEqual(afterReplaced, { resumed: false, reason: 'blocked' })
  assert.equal(createdSockets.length, 5)

  // In-flight resume aborted if 'replaced' arrives while awaiting /relay/session
  let releaseDelayedSession = null
  const delayedSockets = []
  class DelayedSocket extends EventEmitter {
    static OPEN = 1
    constructor(url, opts) {
      super()
      this.url = url
      this.opts = opts
      this.readyState = DelayedSocket.OPEN
      this.sent = []
      delayedSockets.push(this)
    }
    send(msg) { this.sent.push(JSON.parse(msg)) }
    close() { this.readyState = 3 }
  }
  let sessionCallIdx = 0
  const raceRelay = createDiscordRelay({
    relayUrl: 'https://relay.example',
    getMainWindow: () => null,
    callBackendApiOrThrow: async () => ({ text: 'ok' }),
    getDiscordTokens: () => ({ accessToken: 'tok-race', userId: 'u-race' }),
    ensureValidTokens: async () => ({ accessToken: 'tok-race', userId: 'u-race' }),
    WebSocketImpl: DelayedSocket,
    fetchImpl: async () => {
      sessionCallIdx += 1
      if (sessionCallIdx === 2) {
        await new Promise((resolve) => { releaseDelayedSession = resolve })
      }
      return { ok: true, json: async () => ({ relay_token: `relay-${sessionCallIdx}` }) }
    },
  })
  await raceRelay.startDiscordRelayIfConnected()
  delayedSockets[0].emit('open')
  const resumePromise = raceRelay.handleSystemResume()
  await new Promise((r) => setImmediate(r))
  delayedSockets[0].emit('message', JSON.stringify({ type: 'replaced' }))
  await new Promise((r) => setImmediate(r))
  releaseDelayedSession()
  await resumePromise
  assert.equal(delayedSockets.length, 1)
  assert.equal(raceRelay.getDiscordRelayConnectionState().state, 'disconnected')

  // Manual connect re-enables auto-resume, then intentional disconnect blocks it again
  await relay.connectFromStoredTokens()
  assert.equal(createdSockets.length, 6)
  relay.disconnectFromDiscordRelay()
  const afterDisconnect = await relay.handleSystemResume()
  assert.deepEqual(afterDisconnect, { resumed: false, reason: 'blocked' })
  assert.equal(createdSockets.length, 6)
})

test('Discord errors share only safe next steps unless the reply is explicitly private', () => {
  const missing = { code: 'ADVISOR_PROVIDER_NOT_CONFIGURED' }
  assert.equal(mapDiscordErrorReply(missing), nativeText('en', 'discord.generic'))
  assert.equal(mapDiscordErrorReply(missing, 'en', false), nativeText('en', 'discord.setup'))
  assert.equal(mapDiscordErrorReply({ code: 'PROVIDER_UNAVAILABLE' }, 'en', false), nativeText('en', 'discord.unavailable'))
  for (const [code, key] of [['MESSAGE_TOO_LONG', 'long'], ['PROVIDER_TIMEOUT', 'timeout']]) {
    assert.equal(mapDiscordErrorReply({ code }, 'ja', true), nativeText('ja', 'discord.' + key))
  }
  assert.equal(mapDiscordErrorReply({ code: 'PROVIDER_RATE_LIMITED' }, 'en', true), nativeText('en', 'discord.generic'))
  assert.equal(mapDiscordErrorReply({ code: 'unknown or private' }, 'en', false), nativeText('en', 'discord.generic'))
})

test('Discord relay uses clock-skew-safe relative timeoutMs, isolates public /ask, stamps authoritative empire footer, and maps safe errors', async () => {
  // Relative timeoutMs works regardless of arbitrary skewed local clock values
  const skewedNow = 1_900_000_000_000
  assert.deepEqual(resolveAskBudget(undefined, skewedNow), {
    expired: false,
    timeoutMs: 185_000,
    localDeadlineAt: skewedNow + 190_000,
  })
  assert.deepEqual(resolveAskBudget(45_000, skewedNow), {
    expired: false,
    timeoutMs: 40_000,
    localDeadlineAt: skewedNow + 45_000,
  })
  assert.deepEqual(resolveAskBudget(4_500, skewedNow), {
    expired: true,
    timeoutMs: 0,
    localDeadlineAt: skewedNow,
  })

  // Footer strips markdown, mentions (@, <, >), and markdown links ([, ], (, ))
  assert.equal(
    formatDiscordReply('Hold the chokepoint.', {
      empireName: '@everyone [click](https://evil.example) <@&123>\nUnited *Nations*',
      gameDate: '2285.04.01',
    }),
    'Hold the chokepoint.\n\n— *everyone clickhttps://evil.example &123 United Nations · 2285.04.01*',
  )
  assert.equal(formatDiscordReply('Hold the chokepoint.', {}), 'Hold the chokepoint.')

  assert.equal(
    mapDiscordErrorReply(Object.assign(new Error('raw db path'), { code: 'BRIEFING_NOT_READY' }), 'en', false),
    nativeText('en', 'discord.starting'),
  )
  assert.equal(
    mapDiscordErrorReply(Object.assign(new Error('aborted'), { name: 'AbortError' })),
    nativeText('en', 'discord.timeout'),
  )
  assert.equal(
    mapDiscordErrorReply(new Error('secret internal failure')),
    nativeText('en', 'discord.generic'),
  )

  const createdSockets = []
  class FakeSocket extends EventEmitter {
    static OPEN = 1
    constructor() {
      super()
      this.readyState = FakeSocket.OPEN
      this.sent = []
      createdSockets.push(this)
    }
    send(msg) { this.sent.push(JSON.parse(msg)) }
    close() { this.readyState = 3 }
  }

  let currentNow = skewedNow
  const backendCalls = []
  let nextBackendBehavior = async () => ({
    text: 'Build anchorages.',
    save_id: 'save-1',
    empire_name: 'Terran Directorate',
    game_date: '2285.04.01',
  })

  const relay = createDiscordRelay({
    relayUrl: 'https://relay.example',
    getMainWindow: () => null,
    callBackendApiOrThrow: async (endpoint, options) => {
      backendCalls.push({ endpoint, timeoutMs: options.timeoutMs, body: JSON.parse(options.body) })
      return nextBackendBehavior()
    },
    getDiscordTokens: () => ({ accessToken: 'tok-1', userId: 'u-1' }),
    ensureValidTokens: async () => ({ accessToken: 'tok-1', userId: 'u-1' }),
    // Empty saveId in health cache must NEVER match a response without empire_name
    getActiveCampaignMeta: () => ({ empireName: 'Stale Empire', saveId: '', gameDate: '2200.01.01' }),
    WebSocketImpl: FakeSocket,
    fetchImpl: async () => ({ ok: true, json: async () => ({ relay_token: 'relay-tok' }) }),
    now: () => currentNow,
  })

  await relay.startDiscordRelayIfConnected()
  const socket = createdSockets[0]
  socket.emit('open')

  // 1. Relative timeoutMs + authoritative response.empire_name + private session key
  socket.emit('message', JSON.stringify({
    type: 'ask',
    interactionToken: 'tok-ok',
    question: 'Fleet cap?',
    userId: 'u-1',
    guildId: 'g-1',
    channelId: 'c-1',
    timeoutMs: 45_000,
    ephemeral: true,
  }))
  await new Promise((r) => setImmediate(r))
  assert.equal(backendCalls.length, 1)
  assert.equal(backendCalls[0].timeoutMs, 40_000)
  assert.equal(backendCalls[0].body.session_key, 'discord:u-1:g-1:c-1')
  assert.equal(backendCalls[0].body.stateless_public, undefined)
  const okReply = socket.sent.find((m) => m.interactionToken === 'tok-ok')
  assert.equal(okReply.text, 'Build anchorages.\n\n— *Terran Directorate · 2285.04.01*')

  // 2. Public /ask isolates session key and sets stateless_public: true; empty cached saveId never stamps Stale Empire
  nextBackendBehavior = async () => ({
    text: 'Check alloys.',
    save_id: 'save-other',
    game_date: '2310.01.01',
  })
  socket.emit('message', JSON.stringify({
    type: 'ask',
    interactionToken: 'tok-public',
    question: 'Alloys?',
    userId: 'u-1',
    guildId: 'g-1',
    channelId: 'c-1',
    timeoutMs: 30_000,
    ephemeral: false,
  }))
  await new Promise((r) => setImmediate(r))
  assert.equal(backendCalls[1].body.session_key, 'discord-public:u-1:g-1:c-1')
  assert.equal(backendCalls[1].body.stateless_public, true)
  const publicReply = socket.sent.find((m) => m.interactionToken === 'tok-public')
  assert.equal(publicReply.text, 'Check alloys.\n\n— *2310.01.01*')

  // 3. Exhausted relative timeoutMs skips backend call and sends distinct expired notice
  const callsBeforeExpired = backendCalls.length
  socket.emit('message', JSON.stringify({
    type: 'ask',
    interactionToken: 'tok-expired',
    question: 'Too late?',
    userId: 'u-1',
    timeoutMs: 2_000,
  }))
  await new Promise((r) => setImmediate(r))
  assert.equal(backendCalls.length, callsBeforeExpired)
  const expiredReply = socket.sent.find((m) => m.interactionToken === 'tok-expired')
  assert.equal(expiredReply.text, nativeText('en', 'discord.expired'))

  // 4. Distinct error code maps cleanly without leaking internal text
  nextBackendBehavior = async () => {
    const err = new Error('raw internal detail /tmp/save.sav')
    err.code = 'PROVIDER_RATE_LIMITED'
    throw err
  }
  socket.emit('message', JSON.stringify({
    type: 'ask',
    interactionToken: 'tok-rate',
    ephemeral: true,
    question: 'Economy?',
    userId: 'u-1',
    timeoutMs: 30_000,
  }))
  await new Promise((r) => setImmediate(r))
  const rateReply = socket.sent.find((m) => m.interactionToken === 'tok-rate')
  assert.equal(rateReply.text, nativeText('en', 'discord.limit'))
  assert.equal(rateReply.text.includes('/tmp/save.sav'), false)

  socket.emit('message', JSON.stringify({
    type: 'ask', interactionToken: 'tok-public-error', question: 'Economy?',
    userId: 'u-1', timeoutMs: 30_000, ephemeral: false,
  }))
  await new Promise(resolve => setImmediate(resolve))
  const publicError = socket.sent.find(message => message.interactionToken === 'tok-public-error')
  assert.equal(publicError.text, nativeText('en', 'discord.generic'))
  assert.equal(backendCalls.at(-1).body.stateless_public, true)

  relay.disconnectFromDiscordRelay()
})

function createHeartbeatFixture(t, overrides = {}) {
  t.mock.timers.enable({ apis: ['setTimeout', 'setInterval', 'Date'] })
  t.mock.method(console, 'log', () => {})
  t.mock.method(console, 'error', () => {})
  const sockets = []
  class HeartbeatSocket extends EventEmitter {
    static OPEN = 1
    constructor(url, opts) {
      super()
      this.opts = opts
      this.readyState = HeartbeatSocket.OPEN
      this.pings = 0
      this.terminated = false
      this.sent = []
      this.closedWith = null
      sockets.push(this)
    }
    send(data) { this.sent.push(JSON.parse(data)) }
    ping() { this.pings += 1 }
    close(code, reason) {
      this.readyState = 3
      this.closedWith = { code, reason }
    }
    terminate() {
      this.terminated = true
      this.readyState = 3
      this.emit('close', 1006, '')
    }
  }
  const relay = createDiscordRelay({
    relayUrl: 'https://relay.example',
    getMainWindow: () => null,
    callBackendApiOrThrow: async () => ({ text: 'ok' }),
    getDiscordTokens: () => ({ accessToken: 'tok-1', userId: 'u-1' }),
    ensureValidTokens: async () => ({ accessToken: 'tok-1', userId: 'u-1' }),
    WebSocketImpl: HeartbeatSocket,
    fetchImpl: async () => ({ ok: true, json: async () => ({ relay_token: 'relay-tok' }) }),
    reconnectConfig: { jitterPercent: 0 },
    ...overrides,
  })
  return {
    relay,
    sockets,
    state: () => relay.getDiscordRelayConnectionState(),
    advance: async (ms) => {
      t.mock.timers.tick(ms)
      await new Promise((resolve) => setImmediate(resolve))
    },
  }
}

test('Discord relay drops a silent connection after a missed pong and reconnects', async (t) => {
  const { relay, sockets, state, advance } = createHeartbeatFixture(t)
  await relay.startDiscordRelayIfConnected()
  assert.ok(sockets[0].opts.handshakeTimeout > 0)
  sockets[0].emit('open')

  await advance(25_000)
  assert.equal(sockets[0].pings, 1)
  assert.equal(sockets[0].terminated, false)
  await advance(25_000)
  assert.equal(sockets[0].terminated, true)
  assert.equal(state().state, 'reconnecting')

  // A reconnect that fails before opening keeps backing off: 1 s, then 2 s.
  await advance(1_000)
  assert.equal(sockets.length, 2)
  sockets[1].emit('close', 1006, '')
  await advance(1_999)
  assert.equal(sockets.length, 2)
  await advance(1)
  assert.equal(sockets.length, 3)
  sockets[2].emit('open')
  assert.equal(state().state, 'connected')

  // The new connection has its own heartbeat, and the old one is no longer pinged.
  await advance(25_000)
  assert.equal(sockets[0].pings, 1)
  assert.equal(sockets[2].pings, 1)
})

test('Discord relay keeps a connection that shows any sign of life', async (t) => {
  const { relay, sockets, state, advance } = createHeartbeatFixture(t)
  await relay.startDiscordRelayIfConnected()
  sockets[0].emit('open')
  for (const args of [['pong'], ['message', '{"type":"auth_ok"}'], ['ping'], ['pong']]) {
    await advance(25_000)
    sockets[0].emit(...args)
  }
  await advance(25_000)
  assert.equal(sockets.length, 1)
  assert.equal(sockets[0].pings, 5)
  assert.equal(sockets[0].terminated, false)
  assert.equal(state().state, 'connected')
})

test('Discord relay pings again instead of dropping the connection right after sleep', async (t) => {
  let sleptMs = 0
  const { relay, sockets, advance } = createHeartbeatFixture(t, { now: () => Date.now() + sleptMs })
  await relay.startDiscordRelayIfConnected()
  sockets[0].emit('open')
  await advance(25_000)
  sleptMs = 3_600_000
  await advance(25_000)
  assert.equal(sockets[0].terminated, false)
  assert.equal(sockets[0].pings, 2)
  await advance(25_000)
  assert.equal(sockets[0].terminated, true)
})

test('Discord relay stops the heartbeat on disconnect, replacement, auth error and close', async (t) => {
  const { relay, sockets, state, advance } = createHeartbeatFixture(t)
  const endings = [
    () => relay.disconnectFromDiscordRelay(),
    (socket) => socket.emit('message', '{"type":"replaced"}'),
    (socket) => socket.emit('message', '{"type":"auth_error"}'),
    (socket) => socket.emit('close', 4002, 'Replaced by new connection'),
  ]
  for (const end of endings) {
    await relay.connectFromStoredTokens()
    const socket = sockets.at(-1)
    socket.emit('open')
    end(socket)
    await advance(25_000)
    await advance(25_000)
    assert.equal(socket.pings, 0)
    assert.equal(socket.terminated, false)
    assert.equal(state().state, 'disconnected')
  }
  assert.equal(sockets.length, endings.length)

  // A manual reconnect also stops the heartbeat of the socket it replaces.
  await relay.connectFromStoredTokens()
  const replaced = sockets.at(-1)
  replaced.emit('open')
  await relay.connectFromStoredTokens()
  await advance(25_000)
  assert.equal(replaced.pings, 0)
})

test('Discord relay times out a stalled session request and retries with backoff', async (t) => {
  const deadlines = []
  t.mock.method(AbortSignal, 'timeout', (ms) => {
    const controller = new AbortController()
    deadlines.push({ ms, expire: () => controller.abort(new Error('timed out')) })
    return controller.signal
  })
  let stalled = true
  const { relay, sockets, state, advance } = createHeartbeatFixture(t, {
    fetchImpl: (_url, { signal }) => (stalled
      ? new Promise((_resolve, reject) => {
        signal.addEventListener('abort', () => reject(signal.reason))
      })
      : Promise.resolve({ ok: true, json: async () => ({ relay_token: 'relay-tok' }) })),
  })

  const started = relay.startDiscordRelayIfConnected()
  await advance(0)
  assert.equal(deadlines.length, 1)
  assert.ok(deadlines[0].ms > 0)
  deadlines[0].expire()
  await started
  assert.equal(state().state, 'reconnecting')

  await advance(1_000)
  assert.equal(deadlines.length, 2)
  deadlines[1].expire()
  await advance(0)
  stalled = false
  await advance(1_999)
  assert.equal(sockets.length, 0)
  await advance(1)
  assert.equal(sockets.length, 1)
  sockets[0].emit('open')
  assert.equal(state().state, 'connected')
})

test('Discord relay closes an active socket on 401, 403, expired token, or missing tokens and ignores stale /ask', async (t) => {
  const cases = [
    {
      name: '401 on relay session',
      trigger: async ({ relay, setFetch }) => {
        setFetch(async () => ({ ok: false, status: 401, headers: new Headers() }))
        const res = await relay.connectFromStoredTokens()
        assert.equal(res.success, false)
      },
      expectedState: 'disconnected',
      expectAuthRequired: true,
    },
    {
      name: '403 refusal on manual connect',
      trigger: async ({ relay, setFetch }) => {
        setFetch(async () => ({ ok: false, status: 403, headers: new Headers() }))
        const res = await relay.connectFromStoredTokens()
        assert.equal(res.success, false)
      },
      expectedState: 'error',
      expectAuthRequired: false,
    },
    {
      name: '403 refusal on startup connect',
      trigger: async ({ relay, setFetch }) => {
        setFetch(async () => ({ ok: false, status: 403, headers: new Headers() }))
        await relay.startDiscordRelayIfConnected()
      },
      expectedState: 'error',
      expectAuthRequired: false,
    },
    {
      name: '403 refusal during reconnect retry',
      trigger: async ({ relay, setFetch, advance }) => {
        let calls = 0
        setFetch(async () => {
          calls += 1
          return { ok: false, status: calls === 1 ? 503 : 403, headers: new Headers() }
        })
        await relay.connectFromStoredTokens()
        assert.equal(relay.getDiscordRelayConnectionState().state, 'reconnecting')
        await advance(1_000)
      },
      expectedState: 'disconnected',
      expectAuthRequired: false,
    },
    {
      name: 'expired token',
      trigger: async ({ relay, setEnsure }) => {
        setEnsure(async () => { throw new Error('TOKEN_EXPIRED') })
        const res = await relay.connectFromStoredTokens()
        assert.equal(res.success, false)
      },
      expectedState: 'disconnected',
      expectAuthRequired: true,
    },
    {
      name: 'missing tokens on connect',
      trigger: async ({ relay, setTokens }) => {
        setTokens(() => null)
        const res = await relay.connectFromStoredTokens()
        assert.equal(res.success, false)
      },
      expectedState: 'disconnected',
      expectAuthRequired: false,
    },
    {
      name: 'missing tokens on system resume',
      trigger: async ({ relay, setTokens }) => {
        setTokens(() => null)
        const res = await relay.handleSystemResume()
        assert.deepEqual(res, { resumed: false, reason: 'not_connected' })
      },
      expectedState: 'disconnected',
      expectAuthRequired: false,
    },
  ]

  for (const scenario of cases) {
    await t.test(scenario.name, async (st) => {
      let asks = 0
      const rendererEvents = []
      let tokensImpl = () => ({ accessToken: 'tok-1', userId: 'u-1' })
      let ensureImpl = async () => ({ accessToken: 'tok-1', userId: 'u-1' })
      let fetchImpl = async () => ({ ok: true, json: async () => ({ relay_token: 'relay-tok' }) })

      const { relay, sockets, state, advance } = createHeartbeatFixture(st, {
        getMainWindow: () => ({
          isDestroyed: () => false,
          webContents: { send: (ch, payload) => rendererEvents.push({ ch, payload }) },
        }),
        callBackendApiOrThrow: async () => {
          asks += 1
          return { text: 'ok' }
        },
        getDiscordTokens: () => tokensImpl(),
        ensureValidTokens: (opts) => ensureImpl(opts),
        fetchImpl: (...args) => fetchImpl(...args),
      })

      await relay.connectFromStoredTokens()
      const staleSocket = sockets[0]
      staleSocket.emit('open')
      assert.equal(state().state, 'connected')

      await scenario.trigger({
        relay,
        advance,
        setTokens: (fn) => { tokensImpl = fn },
        setEnsure: (fn) => { ensureImpl = fn },
        setFetch: (fn) => { fetchImpl = fn },
      })

      assert.equal(staleSocket.readyState, 3)
      assert.equal(staleSocket.closedWith?.code, 1000)
      assert.equal(state().state, scenario.expectedState)
      assert.equal(
        rendererEvents.some((event) => event.ch === 'discord-auth-required'),
        scenario.expectAuthRequired,
      )

      // Heartbeat pings must stop and late error/close events on the detached socket must be absorbed.
      await advance(50_000)
      assert.equal(staleSocket.pings, 0)
      assert.equal(staleSocket.terminated, false)
      assert.doesNotThrow(() => staleSocket.emit('error', new Error('closed mid-handshake')))
      staleSocket.emit('close', 1000, 'closed')
      assert.equal(sockets.length, 1)

      // Incoming /ask on the closed/detached socket must be ignored.
      staleSocket.emit('message', JSON.stringify({
        type: 'ask',
        interactionToken: 'tok-stale',
        question: 'Should be ignored',
        userId: 'u-1',
      }))
      await advance(0)
      assert.equal(asks, 0)
    })
  }
})

test('Discord relay keeps an active socket open on transient 503 until retry replaces it', async (t) => {
  let asks = 0
  let failOnce = false
  const { relay, sockets, state, advance } = createHeartbeatFixture(t, {
    callBackendApiOrThrow: async () => {
      asks += 1
      return { text: 'Still answering.' }
    },
    fetchImpl: async () => {
      if (failOnce) {
        failOnce = false
        return { ok: false, status: 503, headers: new Headers() }
      }
      return { ok: true, json: async () => ({ relay_token: 'relay-tok' }) }
    },
  })

  await relay.connectFromStoredTokens()
  const activeSocket = sockets[0]
  activeSocket.emit('open')
  assert.equal(state().state, 'connected')

  failOnce = true
  const retryResult = await relay.connectFromStoredTokens()
  assert.equal(retryResult.success, false)
  assert.equal(state().state, 'reconnecting')
  assert.equal(activeSocket.readyState, 1)
  assert.equal(activeSocket.closedWith, null)

  // While waiting for the transient retry, the existing open socket keeps serving /ask.
  activeSocket.emit('message', JSON.stringify({
    type: 'ask',
    interactionToken: 'tok-live',
    question: 'Still connected?',
    userId: 'u-1',
  }))
  await advance(0)
  assert.equal(asks, 1)
  assert.equal(
    activeSocket.sent.some((msg) => msg.type === 'response' && msg.interactionToken === 'tok-live'),
    true,
  )

  // When the retry succeeds, the new connection replaces and closes the old socket.
  await advance(1_000)
  assert.equal(sockets.length, 2)
  assert.equal(activeSocket.readyState, 3)
  assert.equal(activeSocket.closedWith?.code, 1000)
  sockets[1].emit('open')
  assert.equal(state().state, 'connected')

  await advance(25_000)
  assert.equal(activeSocket.pings, 0)
  assert.equal(sockets[1].pings, 1)
})

test('Discord relay slows down when connections open but are dropped at once', async (t) => {
  const { relay, sockets, advance } = createHeartbeatFixture(t)
  await relay.startDiscordRelayIfConnected()
  for (let second = 0; second < 30; second += 1) {
    const socket = sockets.at(-1)
    if (!socket.dropped) {
      socket.dropped = true
      socket.emit('open')
      socket.emit('close', 1011, '')
    }
    await advance(1000)
  }
  assert.ok(sockets.length > 1 && sockets.length <= 7, `${sockets.length} connections in 30 seconds`)
})
