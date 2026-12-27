import { describe, it, beforeEach, afterEach } from 'node:test'
import assert from 'node:assert/strict'

import { mintRelayToken, verifyRelayToken } from '../src/auth.ts'
import {
  splitResponse,
  isSignatureTimestampFresh,
  verifyDiscordSignature,
  isValidInteractionToken,
  InteractionType,
  InteractionResponseType,
  MessageFlags,
  MAX_DISCORD_MESSAGE_LENGTH,
  MAX_DISCORD_CHUNKS,
} from '../src/discord.ts'
import {
  UserSession,
  INTERNAL_USER_ID_HEADER,
  SESSION_TTL_MS,
  RESPONSE_TIMEOUT_MS,
  DISCORD_TOKEN_TTL_MS,
  DELIVERY_LEASE_MS,
  type Env as DOEnv,
  type PendingRequest,
  type SessionData,
} from '../src/durable-object.ts'
import { InMemoryRateLimiter } from '../src/rate-limit.ts'
import app, { rateLimiters, type Env as WorkerEnv } from '../src/index.ts'

// ---------------------------------------------------------------------------
// Helpers for JWT / Ed25519 / Mock DurableObjectState
// ---------------------------------------------------------------------------

function base64urlEncode(input: string | Uint8Array): string {
  const bytes = typeof input === 'string' ? new TextEncoder().encode(input) : input
  return Buffer.from(bytes)
    .toString('base64')
    .replace(/\+/g, '-')
    .replace(/\//g, '_')
    .replace(/=+$/, '')
}

async function signJwtRaw(
  header: Record<string, unknown>,
  payload: Record<string, unknown>,
  secret: string
): Promise<string> {
  const encodedHeader = base64urlEncode(JSON.stringify(header))
  const encodedPayload = base64urlEncode(JSON.stringify(payload))
  const data = `${encodedHeader}.${encodedPayload}`

  const key = await crypto.subtle.importKey(
    'raw',
    new TextEncoder().encode(secret),
    { name: 'HMAC', hash: 'SHA-256' },
    false,
    ['sign']
  )
  const sig = await crypto.subtle.sign('HMAC', key, new TextEncoder().encode(data))
  return `${data}.${base64urlEncode(new Uint8Array(sig))}`
}

async function createEd25519KeyPairHex(): Promise<{
  publicKeyHex: string
  privateKey: CryptoKey
}> {
  const pair = (await crypto.subtle.generateKey('Ed25519', true, [
    'sign',
    'verify',
  ])) as CryptoKeyPair
  const rawPub = new Uint8Array(await crypto.subtle.exportKey('raw', pair.publicKey))
  return {
    publicKeyHex: Buffer.from(rawPub).toString('hex'),
    privateKey: pair.privateKey,
  }
}

async function signDiscordRequest(
  url: string,
  body: string,
  timestampSeconds: number,
  privateKey: CryptoKey,
  extraHeaders: Record<string, string> = {}
): Promise<Request> {
  const ts = String(timestampSeconds)
  const msg = new TextEncoder().encode(`${ts}${body}`)
  const sig = new Uint8Array(await crypto.subtle.sign('Ed25519', privateKey, msg))
  return new Request(url, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      'X-Signature-Timestamp': ts,
      'X-Signature-Ed25519': Buffer.from(sig).toString('hex'),
      ...extraHeaders,
    },
    body,
  })
}

class MockWebSocket {
  readyState: number = 1
  sent: string[] = []
  closedWith: { code?: number; reason?: string } | null = null
  private attachment: unknown = null

  send(data: string): void {
    if (this.readyState !== 1) {
      throw new Error('Socket is not open')
    }
    this.sent.push(data)
  }

  close(code?: number, reason?: string): void {
    this.readyState = 3
    this.closedWith = { code, reason }
  }

  serializeAttachment(value: unknown): void {
    this.attachment = value === null ? null : structuredClone(value)
  }

  deserializeAttachment(): unknown {
    return this.attachment === null ? null : structuredClone(this.attachment)
  }
}

class MockStorage {
  readonly data = new Map<string, unknown>()
  alarmAt: number | null = null

  async get<T>(key: string): Promise<T | undefined> {
    const val = this.data.get(key)
    return val === undefined ? undefined : (structuredClone(val) as T)
  }

  async put<T>(key: string, value: T): Promise<void> {
    this.data.set(key, structuredClone(value))
  }

  async delete(key: string): Promise<boolean> {
    return this.data.delete(key)
  }

  async list<T>(options?: { prefix?: string }): Promise<Map<string, T>> {
    const result = new Map<string, T>()
    const prefix = options?.prefix ?? ''
    for (const [k, v] of this.data.entries()) {
      if (k.startsWith(prefix)) {
        result.set(k, structuredClone(v) as T)
      }
    }
    return result
  }

  async setAlarm(time: number | Date): Promise<void> {
    this.alarmAt = typeof time === 'number' ? time : time.getTime()
  }

  async deleteAlarm(): Promise<void> {
    this.alarmAt = null
  }
}

class MockDurableObjectState {
  readonly storage = new MockStorage()
  readonly sockets: MockWebSocket[] = []

  acceptWebSocket(ws: MockWebSocket): void {
    this.sockets.push(ws)
  }

  getWebSockets(): MockWebSocket[] {
    return [...this.sockets]
  }
}

// ---------------------------------------------------------------------------
// 1. splitResponse tests
// ---------------------------------------------------------------------------

describe('splitResponse', () => {
  it('returns single chunk unchanged when <= maxLength', () => {
    const exact = 'a'.repeat(MAX_DISCORD_MESSAGE_LENGTH)
    const chunks = splitResponse(exact)
    assert.equal(chunks.length, 1)
    assert.equal(chunks[0].length, MAX_DISCORD_MESSAGE_LENGTH)
  })

  it('fixes the 2001-char sentence-boundary bug when ". " starts at index maxLength', () => {
    // Previously lastIndexOf('. ', 2000) returned 2000, +1 => slice(0, 2001) (2001 chars!)
    const text = `${'a'.repeat(2000)}. ${'b'.repeat(50)}`
    const chunks = splitResponse(text, 2000)
    assert.ok(chunks.length >= 2)
    for (const chunk of chunks) {
      assert.ok(
        chunk.length <= 2000,
        `expected chunk length <= 2000, got ${chunk.length}`
      )
    }
    assert.equal(chunks[0].length, 2000)
  })

  it('keeps sentence period when ". " starts at maxLength - 1 (exact 2000 chars)', () => {
    const text = `${'a'.repeat(1999)}. ${'b'.repeat(40)}`
    const chunks = splitResponse(text, 2000)
    assert.equal(chunks.length, 2)
    assert.equal(chunks[0].length, 2000)
    assert.ok(chunks[0].endsWith('.'))
    assert.equal(chunks[1], 'b'.repeat(40))
  })

  it('never cuts an emoji in half', () => {
    const chunks = splitResponse(`${'航'.repeat(1999)}🚀${'航'.repeat(200)}`)
    assert.deepEqual(chunks, ['航'.repeat(1999), `🚀${'航'.repeat(200)}`])
    const truncated = splitResponse('🚀'.repeat(9000), 1999)
    assert.ok(truncated.every(chunk => chunk.length <= 1999 && chunk.isWellFormed()))
  })

  it('caps outgoing chunks at MAX_DISCORD_CHUNKS (5) with truncation suffix <= 2000 chars', () => {
    const longText = Array.from({ length: 12 }, (_, i) => `Section ${i}: ${'x'.repeat(1800)}`).join('\n\n')
    const chunks = splitResponse(longText)
    assert.equal(chunks.length, MAX_DISCORD_CHUNKS)
    for (const chunk of chunks) {
      assert.ok(chunk.length > 0 && chunk.length <= MAX_DISCORD_MESSAGE_LENGTH)
    }
    assert.ok(chunks[chunks.length - 1].includes('truncated'))
  })

  it('never produces empty chunks on leading/repeated whitespace', () => {
    const text = `   ${'a'.repeat(1900)}\n\n   \n\n${'b'.repeat(1900)}`
    const chunks = splitResponse(text, 2000)
    assert.ok(chunks.length >= 2)
    for (const chunk of chunks) {
      assert.ok(chunk.length > 0 && chunk.length <= 2000)
    }
  })
})

// ---------------------------------------------------------------------------
// 2. JWT & Auth tests
// ---------------------------------------------------------------------------

describe('Relay JWT auth', () => {
  const SECRET = 'super-secret-relay-signing-key-32chars!'

  it('mints and verifies a valid HS256 token including Unicode usernames', async () => {
    const token = await mintRelayToken(
      { id: '123456789', username: '皇帝★Commander', discriminator: '0', avatar: null },
      SECRET
    )
    const res = await verifyRelayToken(token, SECRET)
    assert.equal(res.valid, true)
    assert.equal(res.payload?.userId, '123456789')
    assert.equal(res.payload?.username, '皇帝★Commander')
  })

  it('rejects tampered signature and wrong secret', async () => {
    const token = await mintRelayToken(
      { id: '123', username: 'admiral', discriminator: '0', avatar: null },
      SECRET
    )
    const [h, p, s] = token.split('.')
    const sigBytes = Uint8Array.from(
      Buffer.from(s.replace(/-/g, '+').replace(/_/g, '/'), 'base64')
    )
    sigBytes[0] ^= 0xff
    const tamperedSig = base64urlEncode(sigBytes)

    const r1 = await verifyRelayToken(`${h}.${p}.${tamperedSig}`, SECRET)
    assert.equal(r1.valid, false)

    const r2 = await verifyRelayToken(token, 'wrong-secret')
    assert.equal(r2.valid, false)
  })

  it('rejects non-HS256 header algorithms even if validly signed with HMAC-SHA256', async () => {
    const now = Math.floor(Date.now() / 1000)
    const noneAlg = await signJwtRaw(
      { alg: 'none', typ: 'JWT' },
      { userId: '123', username: 'u', iat: now, exp: now + 3600 },
      SECRET
    )
    const hs512Alg = await signJwtRaw(
      { alg: 'HS512', typ: 'JWT' },
      { userId: '123', username: 'u', iat: now, exp: now + 3600 },
      SECRET
    )

    const r1 = await verifyRelayToken(noneAlg, SECRET, now)
    assert.equal(r1.valid, false)
    assert.match(r1.error ?? '', /algorithm/i)

    const r2 = await verifyRelayToken(hs512Alg, SECRET, now)
    assert.equal(r2.valid, false)
    assert.match(r2.error ?? '', /algorithm/i)
  })

  it('requires finite numeric exp and rejects expired tokens', async () => {
    const now = Math.floor(Date.now() / 1000)

    const missingExp = await signJwtRaw(
      { alg: 'HS256', typ: 'JWT' },
      { userId: '123', username: 'u', iat: now },
      SECRET
    )
    const stringExp = await signJwtRaw(
      { alg: 'HS256', typ: 'JWT' },
      { userId: '123', username: 'u', iat: now, exp: String(now + 3600) },
      SECRET
    )
    const expired = await signJwtRaw(
      { alg: 'HS256', typ: 'JWT' },
      { userId: '123', username: 'u', iat: now - 100, exp: now },
      SECRET
    )

    assert.equal((await verifyRelayToken(missingExp, SECRET, now)).valid, false)
    assert.equal((await verifyRelayToken(stringExp, SECRET, now)).valid, false)
    assert.equal((await verifyRelayToken(expired, SECRET, now)).valid, false)
  })
})

// ---------------------------------------------------------------------------
// 3. Discord signature timestamp freshness & interactionToken validation
// ---------------------------------------------------------------------------

describe('Discord signature & token validation', () => {
  it('enforces +/- 300s timestamp freshness window', () => {
    const nowSec = 1_750_000_000
    const nowMs = nowSec * 1000

    assert.equal(isSignatureTimestampFresh(String(nowSec), nowMs), true)
    assert.equal(isSignatureTimestampFresh(String(nowSec - 300), nowMs), true)
    assert.equal(isSignatureTimestampFresh(String(nowSec + 300), nowMs), true)
    assert.equal(isSignatureTimestampFresh(String(nowSec - 301), nowMs), false)
    assert.equal(isSignatureTimestampFresh(String(nowSec + 301), nowMs), false)
    assert.equal(isSignatureTimestampFresh(`${nowSec}abc`, nowMs), false)
    assert.equal(isSignatureTimestampFresh('', nowMs), false)
    assert.equal(isSignatureTimestampFresh('-100', nowMs), false)
  })

  it('accepts valid Ed25519 signature with fresh timestamp and rejects replayed stale timestamp', async () => {
    const { publicKeyHex, privateKey } = await createEd25519KeyPairHex()
    const nowSec = Math.floor(Date.now() / 1000)
    const body = JSON.stringify({ type: InteractionType.PING })

    const freshReq = await signDiscordRequest(
      'https://relay.example/discord/interaction',
      body,
      nowSec,
      privateKey
    )
    assert.equal(await verifyDiscordSignature(freshReq, publicKeyHex, nowSec * 1000), true)

    const staleReq = await signDiscordRequest(
      'https://relay.example/discord/interaction',
      body,
      nowSec - 301,
      privateKey
    )
    assert.equal(await verifyDiscordSignature(staleReq, publicKeyHex, nowSec * 1000), false)
  })

  it('validates interactionToken strictly against ^[A-Za-z0-9._-]+$ and blocks path traversal', () => {
    assert.equal(isValidInteractionToken('aW50ZXJhY3Rpb24.token_123-abc'), true)
    assert.equal(isValidInteractionToken(''), false)
    assert.equal(isValidInteractionToken('..'), false)
    assert.equal(isValidInteractionToken('.'), false)
    assert.equal(isValidInteractionToken('../users/@me'), false)
    assert.equal(isValidInteractionToken('abc/def'), false)
    assert.equal(isValidInteractionToken('abc?wait=true'), false)
    assert.equal(isValidInteractionToken('abc#frag'), false)
    assert.equal(isValidInteractionToken('abc def'), false)
    assert.equal(isValidInteractionToken('a'.repeat(1025)), false)
    assert.equal(isValidInteractionToken(null), false)
  })
})

// ---------------------------------------------------------------------------
// 4. Durable Object hibernation, stale socket, persisted pendingRequests & alarm
// ---------------------------------------------------------------------------

describe('UserSession Durable Object', () => {
  const originalFetch = globalThis.fetch
  const originalDateNow = Date.now
  const originalWebSocketPair = (globalThis as Record<string, unknown>).WebSocketPair
  let fetchCalls: Array<{ url: string; method: string; body: string }> = []

  const doEnv: DOEnv = {
    DISCORD_APP_ID: '1460412463282524231',
    DISCORD_PUBLIC_KEY: '00'.repeat(32),
    RELAY_SIGNING_SECRET: 'test-secret',
  }

  beforeEach(() => {
    fetchCalls = []
    globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
      fetchCalls.push({
        url: String(input),
        method: init?.method ?? 'GET',
        body: String(init?.body ?? ''),
      })
      return new Response(JSON.stringify({ id: 'ok' }), { status: 200 })
    }) as typeof fetch
    ;(globalThis as Record<string, unknown>).WebSocketPair = class {
      0 = new MockWebSocket()
      1 = new MockWebSocket()
    }
  })

  afterEach(() => {
    globalThis.fetch = originalFetch
    Date.now = originalDateNow
    ;(globalThis as Record<string, unknown>).WebSocketPair = originalWebSocketPair
  })

  it('closes prior stale sockets on upgrade and avoids returning stale/unauthenticated sockets[0]', async () => {
    const ctx = new MockDurableObjectState()
    // Pre-existing unauthenticated stale socket at index 0
    const unauthSocket = new MockWebSocket()
    ctx.sockets.push(unauthSocket)

    const session = new UserSession(ctx as unknown as DurableObjectState, doEnv)

    // Upgrade without trusted header must be rejected
    const unverifiedRes = await session.fetch(
      new Request('https://do/ws', { headers: { Upgrade: 'websocket' } })
    )
    assert.equal(unverifiedRes.status, 401)

    // Upgrade with trusted internal header closes stale socket and attaches verified userId
    // Note: Node's Response doesn't allow status 101, so test via WebSocketPair stub or inspect side effects
    const origResponse = globalThis.Response
    ;(globalThis as unknown as { Response: unknown }).Response = class extends origResponse {
      readonly webSocket?: unknown
      constructor(body?: BodyInit | null, init?: ResponseInit & { webSocket?: unknown }) {
        super(body, { ...init, status: init?.status === 101 ? 200 : init?.status })
        this.webSocket = init?.webSocket
      }
    }
    try {
      await session.fetch(
        new Request('https://do/ws', {
          headers: {
            Upgrade: 'websocket',
            [INTERNAL_USER_ID_HEADER]: 'user-42',
          },
        })
      )
    } finally {
      globalThis.Response = origResponse
    }

    assert.equal(unauthSocket.closedWith?.code, 4002)
    assert.equal(ctx.sockets.length, 2)
    const activeSocket = ctx.sockets[1]
    assert.deepEqual(
      (activeSocket.deserializeAttachment() as { userId: string; authenticated: boolean }).userId,
      'user-42'
    )

    // Forwarding must go to activeSocket (index 1), never stale unauthSocket (index 0)
    const fwdRes = await session.fetch(
      new Request('https://do/forward', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          interactionToken: 'tok_valid_1',
          question: 'How is my fleet?',
          userId: 'user-42',
          appId: doEnv.DISCORD_APP_ID,
        }),
      })
    )
    assert.equal(fwdRes.status, 200)
    assert.equal(unauthSocket.sent.filter((s) => s.includes('"type":"ask"')).length, 0)
    assert.equal(activeSocket.sent.length, 1)
  })

  it('rehydrates userId across hibernation so active 7-day sessions are not evicted, and coordinates single alarm for request timeout + session TTL', async () => {
    let fakeNow = 1_000_000
    Date.now = () => fakeNow

    const ctx = new MockDurableObjectState()
    const ws = new MockWebSocket()
    ws.serializeAttachment({ userId: 'user-77', authenticated: true, connectedAt: fakeNow })
    ctx.acceptWebSocket(ws)

    // Initial instance handles auth at day 0
    const instance1 = new UserSession(ctx as unknown as DurableObjectState, doEnv)
    await instance1.webSocketMessage(
      ws as unknown as WebSocket,
      JSON.stringify({ type: 'auth', userId: 'user-77' })
    )
    assert.equal(ctx.storage.alarmAt, fakeNow + SESSION_TTL_MS)

    // Simulate hibernation: brand-new UserSession instance (this.userId === null!)
    // Day 6: forward a command
    fakeNow += 6 * 24 * 60 * 60 * 1000
    const instance2 = new UserSession(ctx as unknown as DurableObjectState, doEnv)
    const fwdRes = await instance2.fetch(
      new Request('https://do/forward', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          interactionToken: 'tok_hibernated_1',
          question: 'Status?',
          userId: 'user-77',
          appId: doEnv.DISCORD_APP_ID,
        }),
      })
    )
    assert.equal(fwdRes.status, 200)

    // Alarm must be pulled in to pending request deadline (now + RESPONSE_TIMEOUT_MS), not 7 days
    assert.equal(ctx.storage.alarmAt, fakeNow + RESPONSE_TIMEOUT_MS)
    const storedPending = await ctx.storage.get<PendingRequest>('pending:tok_hibernated_1')
    assert.ok(storedPending)

    // Simulate another hibernation wake 10 seconds later when Electron responds
    fakeNow += 10_000
    const instance3 = new UserSession(ctx as unknown as DurableObjectState, doEnv)
    await instance3.webSocketMessage(
      ws as unknown as WebSocket,
      JSON.stringify({
        type: 'response',
        interactionToken: 'tok_hibernated_1',
        text: 'Empire is thriving.',
      })
    )

    // Response delivered to Discord, pending deleted, session lastSeen refreshed, alarm moved to new 7-day TTL
    assert.equal(fetchCalls.length, 1)
    assert.match(fetchCalls[0].url, /\/webhooks\/1460412463282524231\/tok_hibernated_1\/messages\/@original$/)
    assert.equal(await ctx.storage.get('pending:tok_hibernated_1'), undefined)
    const sessionData = await ctx.storage.get<SessionData>('session')
    assert.equal(sessionData?.userId, 'user-77')
    assert.equal(sessionData?.lastSeen, fakeNow)
    assert.equal(ctx.storage.alarmAt, fakeNow + SESSION_TTL_MS)

    // Day 7.5 from start (only 1.5 days since activity): alarm firing must NOT evict active session!
    fakeNow += 1.5 * 24 * 60 * 60 * 1000
    await instance3.alarm()
    assert.equal(ws.closedWith, null)
    assert.ok(await ctx.storage.get<SessionData>('session'))
  })

  it('expires pending request via alarm() and discards late/unknown/invalid interactionToken responses', async () => {
    let fakeNow = 5_000_000
    Date.now = () => fakeNow

    const ctx = new MockDurableObjectState()
    const ws = new MockWebSocket()
    ws.serializeAttachment({ userId: 'user-99', authenticated: true, connectedAt: fakeNow })
    ctx.acceptWebSocket(ws)

    const session = new UserSession(ctx as unknown as DurableObjectState, doEnv)
    await session.fetch(
      new Request('https://do/forward', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          interactionToken: 'tok_timeout_1',
          question: 'Slow question',
          userId: 'user-99',
          appId: doEnv.DISCORD_APP_ID,
        }),
      })
    )

    // Advance past RESPONSE_TIMEOUT_MS and trigger alarm()
    fakeNow += RESPONSE_TIMEOUT_MS
    await session.alarm()

    assert.equal(fetchCalls.length, 1)
    assert.match(fetchCalls[0].body, /timed out/i)
    assert.equal(await ctx.storage.get('pending:tok_timeout_1'), undefined)

    // Late response arrives after expiry -> MUST be discarded (no second Discord call!)
    await session.webSocketMessage(
      ws as unknown as WebSocket,
      JSON.stringify({
        type: 'response',
        interactionToken: 'tok_timeout_1',
        text: 'Late answer',
      })
    )
    assert.equal(fetchCalls.length, 1)

    // Fabricated / unknown token -> MUST be discarded
    await session.webSocketMessage(
      ws as unknown as WebSocket,
      JSON.stringify({
        type: 'response',
        interactionToken: 'tok_never_existed',
        text: 'Injected answer',
      })
    )
    assert.equal(fetchCalls.length, 1)

    // Path-traversal token -> MUST be discarded
    await session.webSocketMessage(
      ws as unknown as WebSocket,
      JSON.stringify({
        type: 'response',
        interactionToken: '../evil/path',
        text: 'Traversal attempt',
      })
    )
    assert.equal(fetchCalls.length, 1)
  })

  it('caps outgoing Discord webhook chunks per WS response at MAX_DISCORD_CHUNKS and never logs interactionToken', async () => {
    const logged: string[] = []
    const origLog = console.log
    const origWarn = console.warn
    const origErr = console.error
    console.log = (...args: unknown[]) => logged.push(args.map(String).join(' '))
    console.warn = (...args: unknown[]) => logged.push(args.map(String).join(' '))
    console.error = (...args: unknown[]) => logged.push(args.map(String).join(' '))

    try {
      const ctx = new MockDurableObjectState()
      const ws = new MockWebSocket()
      ws.serializeAttachment({ userId: 'user-cap', authenticated: true, connectedAt: Date.now() })
      ctx.acceptWebSocket(ws)

      const session = new UserSession(ctx as unknown as DurableObjectState, doEnv)
      const secretToken = 'super_sensitive_interaction_token_xyz987'

      await session.fetch(
        new Request('https://do/forward', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            interactionToken: secretToken,
            question: 'Write a huge treatise',
            userId: 'user-cap',
            appId: doEnv.DISCORD_APP_ID,
          }),
        })
      )

      const hugeText = Array.from({ length: 12 }, (_, i) => `Part ${i}: ${'z'.repeat(1900)}`).join('\n\n')
      await session.webSocketMessage(
        ws as unknown as WebSocket,
        JSON.stringify({
          type: 'response',
          interactionToken: secretToken,
          text: hugeText,
        })
      )

      assert.equal(fetchCalls.length, MAX_DISCORD_CHUNKS)
      assert.equal(fetchCalls[0].method, 'PATCH')
      for (let i = 1; i < fetchCalls.length; i++) {
        assert.equal(fetchCalls[i].method, 'POST')
      }
      for (const call of fetchCalls) {
        const parsed = JSON.parse(call.body) as { content: string }
        assert.ok(parsed.content.length <= MAX_DISCORD_MESSAGE_LENGTH)
      }

      // Also trigger unknown/invalid response log paths and verify token never appears in logs
      await session.webSocketMessage(
        ws as unknown as WebSocket,
        JSON.stringify({
          type: 'response',
          interactionToken: secretToken,
          text: 'duplicate late reply',
        })
      )
      await session.webSocketMessage(
        ws as unknown as WebSocket,
        JSON.stringify({
          type: 'response',
          interactionToken: secretToken,
          text: '',
        })
      )

      assert.equal(
        logged.some((line) => line.includes(secretToken)),
        false,
        'interactionToken must never be logged'
      )
    } finally {
      console.log = origLog
      console.warn = origWarn
      console.error = origErr
    }
  })

  it('evicts truly inactive sessions after SESSION_TTL_MS via alarm() and deletes alarm', async () => {
    let fakeNow = 10_000_000
    Date.now = () => fakeNow

    const ctx = new MockDurableObjectState()
    const ws = new MockWebSocket()
    ws.serializeAttachment({ userId: 'user-idle', authenticated: true, connectedAt: fakeNow })
    ctx.acceptWebSocket(ws)

    const session = new UserSession(ctx as unknown as DurableObjectState, doEnv)
    await session.webSocketMessage(
      ws as unknown as WebSocket,
      JSON.stringify({ type: 'auth', userId: 'user-idle' })
    )

    fakeNow += SESSION_TTL_MS
    await session.alarm()

    assert.equal(ws.closedWith?.code, 4003)
    assert.equal(await ctx.storage.get('session'), undefined)
    assert.equal(ctx.storage.alarmAt, null)
  })

  it('deduplicates repeated /ask forwarding by interactionToken and interactionId', async () => {
    let fakeNow = 20_000_000
    Date.now = () => fakeNow

    const ctx = new MockDurableObjectState()
    const ws = new MockWebSocket()
    ws.serializeAttachment({ userId: 'user-dedupe', authenticated: true, connectedAt: fakeNow })
    ctx.acceptWebSocket(ws)

    const session = new UserSession(ctx as unknown as DurableObjectState, doEnv)

    const sendForward = (interactionToken: string, interactionId: string) =>
      session.fetch(
        new Request('https://do/forward', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            interactionId,
            interactionToken,
            question: 'Should I build a Dyson Sphere?',
            userId: 'user-dedupe',
            appId: doEnv.DISCORD_APP_ID,
          }),
        })
      )

    const r1 = await sendForward('tok_dedupe_1', 'int_dedupe_1')
    assert.equal(r1.status, 200)
    assert.equal(ws.sent.length, 1)

    // Exact duplicate delivery while still pending -> deduplicated, no second WS send
    const r2 = await sendForward('tok_dedupe_1', 'int_dedupe_1')
    assert.equal(r2.status, 200)
    assert.equal(ws.sent.length, 1)

    // Duplicate interactionId even with rotated token -> deduplicated
    const r3 = await sendForward('tok_dedupe_2', 'int_dedupe_1')
    assert.equal(r3.status, 200)
    assert.equal(ws.sent.length, 1)

    // Deliver response, then replay same interactionId -> still deduplicated by receipt
    await session.webSocketMessage(
      ws as unknown as WebSocket,
      JSON.stringify({
        type: 'response',
        interactionToken: 'tok_dedupe_1',
        text: 'Yes, prioritize Energy reserves.',
      })
    )
    assert.equal(fetchCalls.length, 1)
    const r4 = await sendForward('tok_dedupe_3', 'int_dedupe_1')
    assert.equal(r4.status, 200)
    assert.equal(ws.sent.length, 1)
  })

  it('retains pending request across transient webhook 5xx and retries via alarm()', async () => {
    let fakeNow = 30_000_000
    Date.now = () => fakeNow

    let attempt = 0
    globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
      attempt += 1
      fetchCalls.push({
        url: String(input),
        method: init?.method ?? 'GET',
        body: String(init?.body ?? ''),
      })
      if (attempt === 1) {
        return new Response('Upstream error', { status: 503 })
      }
      return new Response(JSON.stringify({ id: 'delivered' }), { status: 200 })
    }) as typeof fetch

    const ctx = new MockDurableObjectState()
    const ws = new MockWebSocket()
    ws.serializeAttachment({ userId: 'user-retry', authenticated: true, connectedAt: fakeNow })
    ctx.acceptWebSocket(ws)

    const session = new UserSession(ctx as unknown as DurableObjectState, doEnv)
    await session.fetch(
      new Request('https://do/forward', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          interactionId: 'int_retry_1',
          interactionToken: 'tok_retry_1',
          question: 'Fleet check?',
          userId: 'user-retry',
          appId: doEnv.DISCORD_APP_ID,
        }),
      })
    )

    // Electron replies; first Discord webhook fails with 503 -> pending MUST remain stored
    await session.webSocketMessage(
      ws as unknown as WebSocket,
      JSON.stringify({
        type: 'response',
        interactionToken: 'tok_retry_1',
        text: 'All fleets operational.',
      })
    )
    assert.equal(fetchCalls.length, 1)
    const keptPending = await ctx.storage.get<PendingRequest>('pending:tok_retry_1')
    assert.ok(keptPending)
    assert.equal(keptPending.retryCount, 1)
    assert.deepEqual(keptPending.responseChunks, ['All fleets operational.'])
    assert.equal(keptPending.nextChunkIndex, 0)
    assert.ok(typeof ctx.storage.alarmAt === 'number' && ctx.storage.alarmAt > fakeNow)

    // Advance to retry alarm -> second attempt succeeds and deletes pending record
    fakeNow = keptPending.nextRetryAt!
    await session.alarm()
    assert.equal(fetchCalls.length, 2)
    assert.equal(await ctx.storage.get('pending:tok_retry_1'), undefined)
  })

  it('recovers a stuck delivering lease via alarm() after DELIVERY_LEASE_MS', async () => {
    let fakeNow = 35_000_000
    Date.now = () => fakeNow

    const ctx = new MockDurableObjectState()
    const ws = new MockWebSocket()
    ws.serializeAttachment({ userId: 'user-lease', authenticated: true, connectedAt: fakeNow })
    ctx.acceptWebSocket(ws)

    const session = new UserSession(ctx as unknown as DurableObjectState, doEnv)
    await ctx.storage.put<PendingRequest>('pending:tok_stuck_lease', {
      interactionToken: 'tok_stuck_lease',
      interactionId: 'int_stuck_lease',
      appId: doEnv.DISCORD_APP_ID,
      createdAt: fakeNow - 10_000,
      expiresAt: fakeNow + RESPONSE_TIMEOUT_MS,
      deliveryExpiresAt: fakeNow + DISCORD_TOKEN_TTL_MS,
      responseChunks: ['Recovered answer after DO eviction'],
      nextChunkIndex: 0,
      delivering: true,
      deliveryStartedAt: fakeNow,
      retryCount: 0,
    })

    // Before lease expires: alarm does not re-send
    fakeNow += DELIVERY_LEASE_MS - 1
    await session.alarm()
    assert.equal(fetchCalls.length, 0)
    assert.equal(ctx.storage.alarmAt, fakeNow + 1)

    // Once lease expires: alarm retries delivery and records receipt
    fakeNow += 1
    await session.alarm()
    assert.equal(fetchCalls.length, 1)
    assert.match(fetchCalls[0].body, /Recovered answer/)
    assert.equal(await ctx.storage.get('pending:tok_stuck_lease'), undefined)
    assert.ok(await ctx.storage.get('receipt:int_stuck_lease'))
  })

  it('pauses on follow-up chunk 2 429 with Retry-After 120s and resumes from chunk 2 without duplicating chunk 1', async () => {
    let fakeNow = 40_000_000
    Date.now = () => fakeNow

    let followUpAttempt = 0
    globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
      fetchCalls.push({
        url: String(input),
        method: init?.method ?? 'GET',
        body: String(init?.body ?? ''),
      })
      if (String(input).endsWith('/messages/@original')) {
        return new Response(JSON.stringify({ id: 'chunk1' }), { status: 200 })
      }
      followUpAttempt += 1
      if (followUpAttempt === 1) {
        return new Response('Rate limited', {
          status: 429,
          headers: { 'Retry-After': '120' },
        })
      }
      return new Response(JSON.stringify({ id: `chunk_${followUpAttempt}` }), { status: 200 })
    }) as typeof fetch

    const ctx = new MockDurableObjectState()
    const ws = new MockWebSocket()
    ws.serializeAttachment({ userId: 'user-chunk', authenticated: true, connectedAt: fakeNow })
    ctx.acceptWebSocket(ws)

    const session = new UserSession(ctx as unknown as DurableObjectState, doEnv)
    await session.fetch(
      new Request('https://do/forward', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          interactionId: 'int_chunk_resume',
          interactionToken: 'tok_chunk_resume',
          question: 'Long reply please',
          userId: 'user-chunk',
          appId: doEnv.DISCORD_APP_ID,
        }),
      })
    )

    const threeChunkText = [
      `First chunk ${'a'.repeat(1850)}`,
      `Second chunk ${'b'.repeat(1850)}`,
      `Third chunk ${'c'.repeat(500)}`,
    ].join('\n\n')

    await session.webSocketMessage(
      ws as unknown as WebSocket,
      JSON.stringify({
        type: 'response',
        interactionToken: 'tok_chunk_resume',
        text: threeChunkText,
      })
    )

    // Chunk 1 (PATCH) succeeded, chunk 2 (POST) returned 429, chunk 3 must NOT have been attempted yet
    assert.equal(fetchCalls.length, 2)
    assert.equal(fetchCalls[0].method, 'PATCH')
    assert.equal(fetchCalls[1].method, 'POST')

    const paused = await ctx.storage.get<PendingRequest>('pending:tok_chunk_resume')
    assert.ok(paused)
    assert.equal(paused.nextChunkIndex, 1)
    assert.equal(paused.retryCount, 1)
    assert.ok((paused.nextRetryAt ?? 0) - fakeNow >= 120_000)

    // Alarm resumes cleanly from chunk 2 and then sends chunk 3 without resending chunk 1
    fakeNow = paused.nextRetryAt!
    await session.alarm()
    assert.equal(fetchCalls.length, 4)
    assert.equal(fetchCalls[2].method, 'POST')
    assert.match(fetchCalls[2].body, /Second chunk/)
    assert.equal(fetchCalls[3].method, 'POST')
    assert.match(fetchCalls[3].body, /Third chunk/)
    assert.equal(await ctx.storage.get('pending:tok_chunk_resume'), undefined)
  })

  it('bounds oversized answers to MAX_DISCORD_CHUNKS before persisting to storage', async () => {
    const fakeNow = 45_000_000
    Date.now = () => fakeNow

    let storedChunksCount = 0
    globalThis.fetch = (async () => new Response('Unavailable', { status: 503 })) as typeof fetch

    const ctx = new MockDurableObjectState()
    const ws = new MockWebSocket()
    ws.serializeAttachment({ userId: 'user-oversize', authenticated: true, connectedAt: fakeNow })
    ctx.acceptWebSocket(ws)

    const session = new UserSession(ctx as unknown as DurableObjectState, doEnv)
    await session.fetch(
      new Request('https://do/forward', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          interactionId: 'int_oversize',
          interactionToken: 'tok_oversize',
          question: 'Very big answer',
          userId: 'user-oversize',
          appId: doEnv.DISCORD_APP_ID,
        }),
      })
    )

    const huge160Kb = 'x'.repeat(165_000)
    await session.webSocketMessage(
      ws as unknown as WebSocket,
      JSON.stringify({
        type: 'response',
        interactionToken: 'tok_oversize',
        text: huge160Kb,
      })
    )

    const saved = await ctx.storage.get<PendingRequest>('pending:tok_oversize')
    assert.ok(saved)
    assert.equal(saved.responseText, undefined)
    storedChunksCount = saved.responseChunks?.length ?? 0
    assert.ok(storedChunksCount > 0 && storedChunksCount <= MAX_DISCORD_CHUNKS)
    const serializedBytes = Buffer.byteLength(JSON.stringify(saved), 'utf8')
    assert.ok(serializedBytes < 16_384, `expected bounded storage entry, got ${serializedBytes} bytes`)
  })

  it('records timeout receipt, includes receipt expiry in alarm after disconnect, exhausts retries, and rejects replaced socket auth', async () => {
    let fakeNow = 50_000_000
    Date.now = () => fakeNow

    const ctx = new MockDurableObjectState()
    const wsOld = new MockWebSocket()
    wsOld.serializeAttachment({ userId: 'user-misc', authenticated: true, connectedAt: fakeNow })
    ctx.acceptWebSocket(wsOld)

    const session = new UserSession(ctx as unknown as DurableObjectState, doEnv)

    // Replaced socket has its attachment wiped and subsequent auth is rejected
    const wsNew = new MockWebSocket()
    wsNew.serializeAttachment({ userId: 'user-misc', authenticated: true, connectedAt: fakeNow })
    ctx.acceptWebSocket(wsNew)
    await session.webSocketMessage(
      wsNew as unknown as WebSocket,
      JSON.stringify({ type: 'auth', userId: 'user-misc' })
    )
    assert.equal(wsOld.closedWith?.code, 4002)
    // Simulate stale socket whose attachment was wiped before transport teardown finished
    wsOld.readyState = 1
    await session.webSocketMessage(
      wsOld as unknown as WebSocket,
      JSON.stringify({ type: 'auth', userId: 'user-misc' })
    )
    assert.equal(wsOld.closedWith?.code, 4001)
    assert.ok(wsOld.sent.some((m) => m.includes('"auth_error"')))
    assert.equal(wsOld.sent.some((m) => m.includes('"auth_ok"')), false)

    // Timeout records an interaction receipt so late redelivery is deduplicated
    await session.fetch(
      new Request('https://do/forward', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          interactionId: 'int_timeout_dedupe',
          interactionToken: 'tok_timeout_dedupe',
          question: 'Timeout dedupe test',
          userId: 'user-misc',
          appId: doEnv.DISCORD_APP_ID,
        }),
      })
    )
    fakeNow += RESPONSE_TIMEOUT_MS
    await session.alarm()
    assert.ok(await ctx.storage.get('receipt:int_timeout_dedupe'))

    const replayAfterTimeout = await session.fetch(
      new Request('https://do/forward', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          interactionId: 'int_timeout_dedupe',
          interactionToken: 'tok_timeout_dedupe_2',
          question: 'Timeout dedupe test',
          userId: 'user-misc',
          appId: doEnv.DISCORD_APP_ID,
        }),
      })
    )
    assert.equal(replayAfterTimeout.status, 200)
    assert.equal(wsNew.sent.filter((s) => s.includes('tok_timeout_dedupe_2')).length, 0)

    // Retry exhaustion removes pending record and retains receipt
    globalThis.fetch = (async () => new Response('Down', { status: 503 })) as typeof fetch
    await session.fetch(
      new Request('https://do/forward', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          interactionId: 'int_exhaust',
          interactionToken: 'tok_exhaust',
          question: 'Exhaust retries',
          userId: 'user-misc',
          appId: doEnv.DISCORD_APP_ID,
        }),
      })
    )
    await session.webSocketMessage(
      wsNew as unknown as WebSocket,
      JSON.stringify({ type: 'response', interactionToken: 'tok_exhaust', text: 'Answer' })
    )
    for (let step = 0; step < 3; step++) {
      const pending = await ctx.storage.get<PendingRequest>('pending:tok_exhaust')
      assert.ok(pending)
      fakeNow = pending.nextRetryAt!
      await session.alarm()
    }
    assert.equal(await ctx.storage.get('pending:tok_exhaust'), undefined)
    assert.ok(await ctx.storage.get('receipt:int_exhaust'))

    // Explicit disconnect schedules alarm for the earliest receipt expiry and cleans up every receipt sequentially
    await session.webSocketMessage(
      wsNew as unknown as WebSocket,
      JSON.stringify({ type: 'disconnect' })
    )
    assert.ok(typeof ctx.storage.alarmAt === 'number')
    fakeNow = ctx.storage.alarmAt + 1
    await session.alarm()
    assert.equal(await ctx.storage.get('receipt:int_timeout_dedupe'), undefined)
    assert.ok(typeof ctx.storage.alarmAt === 'number')
    fakeNow = ctx.storage.alarmAt + 1
    await session.alarm()
    assert.equal(await ctx.storage.get('receipt:int_exhaust'), undefined)
    assert.equal(ctx.storage.alarmAt, null)
  })
})

// ---------------------------------------------------------------------------
// 5. Worker routes: rate limiting, ephemeral error on invalid /ask, internal header
// ---------------------------------------------------------------------------

describe('Worker endpoints', () => {
  const originalFetch = globalThis.fetch

  beforeEach(() => {
    rateLimiters.relaySessionByIp.reset()
    rateLimiters.wsUpgradeByIp.reset()
    rateLimiters.invalidSignatureByIp.reset()
    rateLimiters.interactionByUser.reset()
  })

  afterEach(() => {
    globalThis.fetch = originalFetch
  })

  it('InMemoryRateLimiter blocks after maxRequests and resets after windowMs', () => {
    const limiter = new InMemoryRateLimiter({ windowMs: 10_000, maxRequests: 2 })
    assert.equal(limiter.check('ip:1', 1000).allowed, true)
    assert.equal(limiter.check('ip:1', 2000).allowed, true)
    const blocked = limiter.check('ip:1', 3000)
    assert.equal(blocked.allowed, false)
    assert.ok(blocked.retryAfterSeconds >= 1)
    // After window passes
    assert.equal(limiter.check('ip:1', 11_000).allowed, true)
  })

  it('rate-limits /relay/session BEFORE calling Discord /oauth2/@me and binds OAuth application ID', async () => {
    let discordCalls = 0
    globalThis.fetch = (async () => {
      discordCalls += 1
      return new Response('Unauthorized', { status: 401 })
    }) as typeof fetch

    const env: WorkerEnv = {
      USER_SESSIONS: {} as DurableObjectNamespace,
      DISCORD_APP_ID: '1460412463282524231',
      DISCORD_PUBLIC_KEY: '00'.repeat(32),
      RELAY_SIGNING_SECRET: 'test-secret',
    }

    // First 15 requests are allowed through; 16th must return 429 without calling Discord
    for (let i = 0; i < 15; i++) {
      const res = await app.fetch(
        new Request('https://relay.example/relay/session', {
          method: 'POST',
          headers: {
            'CF-Connecting-IP': '203.0.113.10',
            Authorization: 'Bearer fake-token',
          },
        }),
        env
      )
      assert.equal(res.status, 401)
    }
    assert.equal(discordCalls, 15)

    const limitedRes = await app.fetch(
      new Request('https://relay.example/relay/session', {
        method: 'POST',
        headers: {
          'CF-Connecting-IP': '203.0.113.10',
          Authorization: 'Bearer fake-token',
        },
      }),
      env
    )
    assert.equal(limitedRes.status, 429)
    assert.ok(Number(limitedRes.headers.get('Retry-After')) >= 1)
    assert.equal(discordCalls, 15) // Did NOT hit Discord API

    // Token belonging to another Discord application ID must be rejected
    globalThis.fetch = (async () =>
      new Response(
        JSON.stringify({
          application: { id: '999999999999999999' },
          user: { id: 'user-1', username: 'captain', discriminator: '0', avatar: null },
        }),
        { status: 200 }
      )) as typeof fetch

    const wrongAppRes = await app.fetch(
      new Request('https://relay.example/relay/session', {
        method: 'POST',
        headers: {
          'CF-Connecting-IP': '203.0.113.11',
          Authorization: 'Bearer foreign-app-token',
        },
      }),
      env
    )
    assert.equal(wrongAppRes.status, 401)

    // Oversized interaction payload must return 413 before signature verify or JSON parsing
    const hugeInteractionRes = await app.fetch(
      new Request('https://relay.example/discord/interaction', {
        method: 'POST',
        headers: {
          'CF-Connecting-IP': '203.0.113.12',
          'Content-Type': 'application/json',
        },
        body: 'x'.repeat(140_000),
      }),
      env
    )
    assert.equal(hugeInteractionRes.status, 413)
  })

  it('returns an immediate ephemeral error (not deferred ACK) when /ask lacks userId or question', async () => {
    const { publicKeyHex, privateKey } = await createEd25519KeyPairHex()
    const nowSec = Math.floor(Date.now() / 1000)

    const env: WorkerEnv = {
      USER_SESSIONS: {} as DurableObjectNamespace,
      DISCORD_APP_ID: '1460412463282524231',
      DISCORD_PUBLIC_KEY: publicKeyHex,
      RELAY_SIGNING_SECRET: 'test-secret',
    }

    const body = JSON.stringify({
      id: 'int-1',
      application_id: env.DISCORD_APP_ID,
      type: InteractionType.APPLICATION_COMMAND,
      token: 'valid_token_123',
      user: { id: 'user-1', username: 'player', discriminator: '0' },
      data: { id: 'cmd-1', name: 'ask', options: [] },
    })

    const req = await signDiscordRequest(
      'https://relay.example/discord/interaction',
      body,
      nowSec,
      privateKey,
      { 'CF-Connecting-IP': '203.0.113.20' }
    )

    const res = await app.fetch(req, env)
    assert.equal(res.status, 200)
    const json = (await res.json()) as {
      type: number
      data: { content: string; flags: number }
    }
    assert.equal(json.type, InteractionResponseType.CHANNEL_MESSAGE_WITH_SOURCE)
    assert.equal(json.data.flags, MessageFlags.EPHEMERAL)
    assert.ok(json.data.content.length > 0)
  })

  it('passes verified userId via trusted internal header on /ws upgrade and overwrites spoofed header', async () => {
    const SECRET = 'ws-upgrade-signing-secret'
    const token = await mintRelayToken(
      { id: 'real-user-123', username: 'captain', discriminator: '0', avatar: null },
      SECRET
    )

    let forwardedReq: Request | null = null
    const env: WorkerEnv = {
      USER_SESSIONS: {
        idFromName(name: string) {
          return name as unknown as DurableObjectId
        },
        get() {
          return {
            async fetch(req: Request) {
              forwardedReq = req
              return new Response('upgraded', { status: 200 })
            },
          } as unknown as DurableObjectStub
        },
      } as unknown as DurableObjectNamespace,
      DISCORD_APP_ID: '1460412463282524231',
      DISCORD_PUBLIC_KEY: '00'.repeat(32),
      RELAY_SIGNING_SECRET: SECRET,
    }

    const res = await app.fetch(
      new Request('https://relay.example/ws', {
        method: 'GET',
        headers: {
          'CF-Connecting-IP': '203.0.113.30',
          Upgrade: 'websocket',
          Authorization: `Bearer ${token}`,
          [INTERNAL_USER_ID_HEADER]: 'spoofed-attacker-id',
        },
      }),
      env
    )

    assert.equal(res.status, 200)
    assert.ok(forwardedReq)
    assert.equal(
      (forwardedReq as Request).headers.get(INTERNAL_USER_ID_HEADER),
      'real-user-123'
    )
    assert.equal((forwardedReq as Request).headers.get('Authorization'), null)
  })

  it('rate-limits /ws and /discord/interaction and does not log private question text', async () => {
    const { publicKeyHex, privateKey } = await createEd25519KeyPairHex()
    const nowSec = Math.floor(Date.now() / 1000)
    const privateQuestion = 'PRIVATE_SECRET_STRATEGY_QUESTION_999'

    const env: WorkerEnv = {
      USER_SESSIONS: {
        idFromName(name: string) {
          return name as unknown as DurableObjectId
        },
        get() {
          return {
            async fetch() {
              return new Response(JSON.stringify({ success: true }), { status: 200 })
            },
          } as unknown as DurableObjectStub
        },
      } as unknown as DurableObjectNamespace,
      DISCORD_APP_ID: '1460412463282524231',
      DISCORD_PUBLIC_KEY: publicKeyHex,
      RELAY_SIGNING_SECRET: 'test-secret',
    }

    // /ws IP limit (30/min) -> 31st returns 429
    for (let i = 0; i < 30; i++) {
      const r = await app.fetch(
        new Request('https://relay.example/ws', {
          headers: { 'CF-Connecting-IP': '203.0.113.40' },
        }),
        env
      )
      assert.equal(r.status, 426)
    }
    const wsLimited = await app.fetch(
      new Request('https://relay.example/ws', {
        headers: { 'CF-Connecting-IP': '203.0.113.40' },
      }),
      env
    )
    assert.equal(wsLimited.status, 429)

    // /discord/interaction per-user limit (20/min) + verify no question text logged
    const logged: string[] = []
    const origLog = console.log
    console.log = (...args: unknown[]) => logged.push(args.map(String).join(' '))
    const waitPromises: Promise<unknown>[] = []
    const execCtx = {
      waitUntil(p: Promise<unknown>) {
        waitPromises.push(p)
      },
      passThroughOnException() {},
    } as unknown as ExecutionContext

    try {
      const body = JSON.stringify({
        id: 'int-rl',
        application_id: env.DISCORD_APP_ID,
        type: InteractionType.APPLICATION_COMMAND,
        token: 'valid_rl_token_123',
        user: { id: 'rate-limited-user', username: 'player', discriminator: '0' },
        data: {
          id: 'cmd-1',
          name: 'ask',
          options: [{ name: 'question', type: 3, value: privateQuestion }],
        },
      })

      for (let i = 0; i < 20; i++) {
        const req = await signDiscordRequest(
          'https://relay.example/discord/interaction',
          body,
          nowSec,
          privateKey,
          { 'CF-Connecting-IP': '203.0.113.50' }
        )
        const r = await app.fetch(req, env, execCtx)
        assert.equal(r.status, 200)
        const json = (await r.json()) as { type: number }
        assert.equal(json.type, InteractionResponseType.DEFERRED_CHANNEL_MESSAGE_WITH_SOURCE)
      }

      // 21st request for same user returns immediate ephemeral rate-limit message
      const req21 = await signDiscordRequest(
        'https://relay.example/discord/interaction',
        body,
        nowSec,
        privateKey,
        { 'CF-Connecting-IP': '203.0.113.50' }
      )
      const r21 = await app.fetch(req21, env, execCtx)
      assert.equal(r21.status, 200)
      const json21 = (await r21.json()) as {
        type: number
        data: { content: string; flags: number }
      }
      assert.equal(json21.type, InteractionResponseType.CHANNEL_MESSAGE_WITH_SOURCE)
      assert.equal(json21.data.flags, MessageFlags.EPHEMERAL)
      assert.match(json21.data.content, /too quickly/i)

      await Promise.all(waitPromises)

      assert.equal(
        logged.some((line) => line.includes(privateQuestion)),
        false,
        'Private user question text must never be logged'
      )
    } finally {
      console.log = origLog
    }

    // Valid signed interactions from 130 distinct users sharing Discord's egress IP must NOT be throttled by IP
    for (let i = 0; i < 130; i++) {
      const sharedIpBody = JSON.stringify({
        id: `int-shared-${i}`,
        application_id: env.DISCORD_APP_ID,
        type: InteractionType.PING,
        token: `tok_shared_${i}`,
      })
      const sharedReq = await signDiscordRequest(
        'https://relay.example/discord/interaction',
        sharedIpBody,
        nowSec,
        privateKey,
        { 'CF-Connecting-IP': '198.51.100.5' }
      )
      const okRes = await app.fetch(sharedReq, env)
      assert.equal(okRes.status, 200)
    }

    // Failed signature IP limit (120/min) -> 121st bad signature from one IP returns 429
    for (let i = 0; i < 120; i++) {
      const r = await app.fetch(
        new Request('https://relay.example/discord/interaction', {
          method: 'POST',
          headers: { 'CF-Connecting-IP': '203.0.113.60' },
          body: '{}',
        }),
        env
      )
      assert.equal(r.status, 401)
    }
    const ipLimited = await app.fetch(
      new Request('https://relay.example/discord/interaction', {
        method: 'POST',
        headers: { 'CF-Connecting-IP': '203.0.113.60' },
        body: '{}',
      }),
      env
    )
    assert.equal(ipLimited.status, 429)
  })

  it('returns 503/502 instead of 401 on transient upstream Discord errors in /relay/session', async () => {
    const env: WorkerEnv = {
      USER_SESSIONS: {} as DurableObjectNamespace,
      DISCORD_APP_ID: '1460412463282524231',
      DISCORD_PUBLIC_KEY: '00'.repeat(32),
      RELAY_SIGNING_SECRET: 'test-secret',
    }
    const origFetch = globalThis.fetch
    try {
      globalThis.fetch = (async () =>
        new Response('rate limited', {
          status: 429,
          headers: { 'Retry-After': '12' },
        })) as typeof fetch
      const r429 = await app.fetch(
        new Request('https://relay.example/relay/session', {
          method: 'POST',
          headers: {
            Authorization: 'Bearer valid-format-token',
            'CF-Connecting-IP': '203.0.113.71',
          },
        }),
        env
      )
      assert.equal(r429.status, 503)
      assert.equal(r429.headers.get('Retry-After'), '12')

      globalThis.fetch = (async () =>
        new Response('internal server error', { status: 500 })) as typeof fetch
      const r500 = await app.fetch(
        new Request('https://relay.example/relay/session', {
          method: 'POST',
          headers: {
            Authorization: 'Bearer valid-format-token',
            'CF-Connecting-IP': '203.0.113.72',
          },
        }),
        env
      )
      assert.equal(r500.status, 502)
    } finally {
      globalThis.fetch = origFetch
    }
  })

  it('closes legacy unauthenticated sockets, handles whitespace responses, and sends fallback on chunk-0 400 with fetch timeout signal', async () => {
    const doEnv = {
      DISCORD_APP_ID: '123456789012345678',
      DISCORD_PUBLIC_KEY: 'a'.repeat(64),
      RELAY_SIGNING_SECRET: 'test-secret-0123456789abcdef',
      USER_SESSIONS: {} as DurableObjectNamespace,
    }
    const ctx = new MockDurableObjectState()
    const legacySocket = new MockWebSocket()
    ctx.acceptWebSocket(legacySocket)
    const session = new UserSession(ctx as unknown as DurableObjectState, doEnv)

    // Forwarding when only a legacy unattached socket exists closes it (1012) so it reconnects
    const offlineRes = await session.fetch(
      new Request('https://do/forward', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          interactionToken: 'tok_legacy_1',
          question: 'Ping?',
          userId: 'user-legacy',
          appId: doEnv.DISCORD_APP_ID,
        }),
      })
    )
    assert.equal(offlineRes.status, 503)
    assert.equal(legacySocket.closedWith?.code, 1012)

    // Whitespace-only response still resolves the pending interaction with a notice + AbortSignal
    const activeSocket = new MockWebSocket()
    activeSocket.serializeAttachment({
      userId: 'user-legacy',
      authenticated: true,
      connectedAt: Date.now(),
    })
    ctx.acceptWebSocket(activeSocket)
    const fwdOk = await session.fetch(
      new Request('https://do/forward', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          interactionToken: 'tok_ws_empty',
          question: 'Status?',
          userId: 'user-legacy',
          appId: doEnv.DISCORD_APP_ID,
        }),
      })
    )
    assert.equal(fwdOk.status, 200)

    const webhookCalls: Array<{ body: string; hasSignal: boolean }> = []
    const origFetch = globalThis.fetch
    try {
      globalThis.fetch = (async (_url: string | URL | Request, init?: RequestInit) => {
        webhookCalls.push({
          body: String(init?.body ?? ''),
          hasSignal: init?.signal instanceof AbortSignal,
        })
        return new Response('{}', { status: 200 })
      }) as typeof fetch

      await session.webSocketMessage(
        activeSocket as unknown as WebSocket,
        JSON.stringify({
          type: 'response',
          interactionToken: 'tok_ws_empty',
          text: '   \n\t  ',
        })
      )
      assert.equal(webhookCalls.length, 1)
      assert.equal(webhookCalls[0].hasSignal, true)
      assert.match(webhookCalls[0].body, /empty response/i)

      // Chunk-0 HTTP 400 triggers one fallback error edit so Discord does not hang on thinking...
      const fwd400 = await session.fetch(
        new Request('https://do/forward', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            interactionToken: 'tok_chunk0_400',
            question: 'Status?',
            userId: 'user-legacy',
            appId: doEnv.DISCORD_APP_ID,
          }),
        })
      )
      assert.equal(fwd400.status, 200)

      let calls = 0
      globalThis.fetch = (async (_url: string | URL | Request, init?: RequestInit) => {
        calls++
        webhookCalls.push({
          body: String(init?.body ?? ''),
          hasSignal: init?.signal instanceof AbortSignal,
        })
        return calls === 1
          ? new Response('bad content', { status: 400 })
          : new Response('{}', { status: 200 })
      }) as typeof fetch

      await session.webSocketMessage(
        activeSocket as unknown as WebSocket,
        JSON.stringify({
          type: 'response',
          interactionToken: 'tok_chunk0_400',
          text: 'Malformed response',
        })
      )
      assert.equal(calls, 2)
      assert.match(webhookCalls[webhookCalls.length - 1].body, /Unable to deliver/i)
    } finally {
      globalThis.fetch = origFetch
    }
  })

  it('supports opt-in public /ask with allowed_mentions disabled, relative timeoutMs, and rejects legacy clients lacking public_ask', async () => {
    const { publicKeyHex, privateKey } = await createEd25519KeyPairHex()
    const nowSec = Math.floor(Date.now() / 1000)

    const doEnv: DOEnv = {
      DISCORD_APP_ID: '1460412463282524231',
      DISCORD_PUBLIC_KEY: publicKeyHex,
      RELAY_SIGNING_SECRET: 'test-secret',
    }
    const ctx = new MockDurableObjectState()
    const legacySocket = new MockWebSocket()
    legacySocket.serializeAttachment({
      userId: 'mp-user-1',
      authenticated: true,
      connectedAt: Date.now() - 1000,
    })
    ctx.acceptWebSocket(legacySocket)
    const session = new UserSession(ctx as unknown as DurableObjectState, doEnv)

    const env: WorkerEnv = {
      USER_SESSIONS: {
        idFromName(name: string) {
          return name as unknown as DurableObjectId
        },
        get() {
          return {
            fetch(input: RequestInfo | URL, init?: RequestInit) {
              const req = input instanceof Request ? input : new Request(input, init)
              return session.fetch(req)
            },
          } as unknown as DurableObjectStub
        },
      } as unknown as DurableObjectNamespace,
      DISCORD_APP_ID: doEnv.DISCORD_APP_ID,
      DISCORD_PUBLIC_KEY: publicKeyHex,
      RELAY_SIGNING_SECRET: 'test-secret',
    }

    const waitPromises: Promise<unknown>[] = []
    const execCtx = {
      waitUntil(p: Promise<unknown>) {
        waitPromises.push(p)
      },
      passThroughOnException() {},
    } as unknown as ExecutionContext

    const webhookPayloads: Array<{
      content?: string
      flags?: number
      allowed_mentions?: { parse?: string[] }
    }> = []
    const origFetch = globalThis.fetch
    try {
      globalThis.fetch = (async (_url: string | URL | Request, init?: RequestInit) => {
        webhookPayloads.push(
          JSON.parse(String(init?.body ?? '{}')) as {
            content?: string
            flags?: number
            allowed_mentions?: { parse?: string[] }
          }
        )
        return new Response('{}', { status: 200 })
      }) as typeof fetch

      // 0. Legacy desktop socket (without public_ask capability) rejects public: true safely
      const legacyPublicBody = JSON.stringify({
        id: 'int-public-legacy',
        application_id: env.DISCORD_APP_ID,
        type: InteractionType.APPLICATION_COMMAND,
        token: 'tok_public_legacy',
        user: { id: 'mp-user-1', username: 'admiral', discriminator: '0' },
        data: {
          id: 'cmd-1',
          name: 'ask',
          options: [
            { name: 'question', type: 3, value: 'Share fleet intel?' },
            { name: 'public', type: 5, value: true },
          ],
        },
      })
      const legacyReq = await signDiscordRequest(
        'https://relay.example/discord/interaction',
        legacyPublicBody,
        nowSec,
        privateKey,
        { 'CF-Connecting-IP': '203.0.113.88' }
      )
      const legacyRes = await app.fetch(legacyReq, env, execCtx)
      assert.equal(legacyRes.status, 200)
      await Promise.all(waitPromises.splice(0))
      assert.equal(legacySocket.sent.length, 0)
      assert.equal(webhookPayloads.length, 1)
      assert.match(webhookPayloads[0].content ?? '', /newer version/i)
      assert.deepEqual(webhookPayloads[0].allowed_mentions, { parse: [] })

      // Upgrade to a modern socket advertising public_ask + relative_timeout via auth handshake
      const activeSocket = new MockWebSocket()
      activeSocket.serializeAttachment({
        userId: 'mp-user-1',
        authenticated: true,
        connectedAt: Date.now(),
      })
      ctx.acceptWebSocket(activeSocket)
      await session.webSocketMessage(
        activeSocket as unknown as WebSocket,
        JSON.stringify({
          type: 'auth',
          userId: 'mp-user-1',
          capabilities: ['public_ask', 'relative_timeout'],
        })
      )
      activeSocket.sent.length = 0

      // 1. public: true -> non-ephemeral deferred ACK + SUPPRESS_EMBEDS + allowed_mentions: { parse: [] }
      const publicBody = JSON.stringify({
        id: 'int-public-1',
        application_id: env.DISCORD_APP_ID,
        type: InteractionType.APPLICATION_COMMAND,
        token: 'tok_public_1',
        user: { id: 'mp-user-1', username: 'admiral', discriminator: '0' },
        data: {
          id: 'cmd-1',
          name: 'ask',
          options: [
            { name: 'question', type: 3, value: 'Share fleet intel?' },
            { name: 'public', type: 5, value: true },
          ],
        },
      })
      const publicReq = await signDiscordRequest(
        'https://relay.example/discord/interaction',
        publicBody,
        nowSec,
        privateKey,
        { 'CF-Connecting-IP': '203.0.113.88' }
      )
      const publicRes = await app.fetch(publicReq, env, execCtx)
      assert.equal(publicRes.status, 200)
      const publicAck = (await publicRes.json()) as { type: number; data?: { flags?: number } }
      assert.equal(publicAck.type, InteractionResponseType.DEFERRED_CHANNEL_MESSAGE_WITH_SOURCE)
      assert.equal(publicAck.data?.flags, undefined)

      await Promise.all(waitPromises.splice(0))
      assert.equal(activeSocket.sent.length, 1)
      const forwardedPublic = JSON.parse(activeSocket.sent[0]) as {
        type: string
        timeoutMs?: number
        deadlineAt?: number
        ephemeral?: boolean
      }
      assert.equal(forwardedPublic.type, 'ask')
      assert.equal(forwardedPublic.ephemeral, false)
      assert.equal(forwardedPublic.deadlineAt, undefined)
      assert.equal(typeof forwardedPublic.timeoutMs, 'number')
      assert.ok((forwardedPublic.timeoutMs as number) > 0 && (forwardedPublic.timeoutMs as number) <= RESPONSE_TIMEOUT_MS)

      await session.webSocketMessage(
        activeSocket as unknown as WebSocket,
        JSON.stringify({
          type: 'response',
          interactionToken: 'tok_public_1',
          text: `@everyone ${'A'.repeat(1900)}\n\n${'B'.repeat(400)}`,
        })
      )
      assert.equal(webhookPayloads.length, 3)
      assert.equal(webhookPayloads[1].flags, MessageFlags.SUPPRESS_EMBEDS)
      assert.deepEqual(webhookPayloads[1].allowed_mentions, { parse: [] })
      assert.equal(webhookPayloads[2].flags, MessageFlags.SUPPRESS_EMBEDS)
      assert.deepEqual(webhookPayloads[2].allowed_mentions, { parse: [] })

      // 2. Default (no public flag) stays ephemeral end-to-end with allowed_mentions: { parse: [] }
      const privateBody = JSON.stringify({
        id: 'int-private-1',
        application_id: env.DISCORD_APP_ID,
        type: InteractionType.APPLICATION_COMMAND,
        token: 'tok_private_1',
        user: { id: 'mp-user-1', username: 'admiral', discriminator: '0' },
        data: {
          id: 'cmd-1',
          name: 'ask',
          options: [{ name: 'question', type: 3, value: 'Secret plan?' }],
        },
      })
      const privateReq = await signDiscordRequest(
        'https://relay.example/discord/interaction',
        privateBody,
        nowSec,
        privateKey,
        { 'CF-Connecting-IP': '203.0.113.88' }
      )
      const privateRes = await app.fetch(privateReq, env, execCtx)
      const privateAck = (await privateRes.json()) as { data?: { flags?: number } }
      assert.equal(privateAck.data?.flags, MessageFlags.EPHEMERAL)
      await Promise.all(waitPromises.splice(0))

      const forwardedPrivate = JSON.parse(activeSocket.sent[1]) as {
        timeoutMs?: number
        ephemeral?: boolean
      }
      assert.equal(forwardedPrivate.ephemeral, true)
      assert.equal(typeof forwardedPrivate.timeoutMs, 'number')

      await session.webSocketMessage(
        activeSocket as unknown as WebSocket,
        JSON.stringify({
          type: 'response',
          interactionToken: 'tok_private_1',
          text: 'Keep it quiet.',
        })
      )
      assert.equal(webhookPayloads[3].flags, MessageFlags.EPHEMERAL)
      assert.deepEqual(webhookPayloads[3].allowed_mentions, { parse: [] })
    } finally {
      globalThis.fetch = origFetch
    }
  })
})
