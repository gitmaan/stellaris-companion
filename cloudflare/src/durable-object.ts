/**
 * UserSession Durable Object
 *
 * Manages WebSocket connection between Cloudflare and a user's Electron app.
 * Uses hibernatable WebSocket API for cost efficiency.
 *
 * Responsibilities:
 * - Accept WebSocket connections from authenticated Electron clients (verified by Worker)
 * - Persist/rehydrate user identity across hibernation via WebSocket attachments and DO storage
 * - Persist pending requests in DO storage with a single coordinated alarm for deadlines & session TTL
 * - Forward Discord commands to Electron
 * - Receive responses from Electron, validate against stored pending requests, and forward to Discord
 * - Handle connection lifecycle (upgrade replacement, auth confirmation, disconnect)
 */

// Import Discord utilities for webhook follow-up
import {
  editInteractionResponse,
  createFollowUpMessage,
  splitResponse,
  isValidInteractionToken,
  isValidAppId,
  MAX_DISCORD_MESSAGE_LENGTH,
  MAX_DISCORD_CHUNKS,
} from './discord.ts'

export interface Env {
  DISCORD_APP_ID: string
  DISCORD_PUBLIC_KEY: string
  DISCORD_BOT_TOKEN?: string
  RELAY_SIGNING_SECRET: string
}

/**
 * Trusted internal header set by the Worker after verifying the relay JWT on WebSocket upgrade.
 */
export const INTERNAL_USER_ID_HEADER = 'X-Relay-Verified-User-Id'

/**
 * WebSocket attachment persisted across Durable Object hibernation
 */
export interface SocketAttachment {
  userId: string
  authenticated: boolean
  connectedAt: number
  capabilities?: string[]
}

/**
 * Session metadata stored in DO storage
 */
export interface SessionData {
  userId: string
  lastSeen: number
}

/**
 * Pending request awaiting response from Electron, persisted in DO storage
 */
export interface PendingRequest {
  interactionToken: string
  interactionId?: string
  appId: string
  ephemeral?: boolean
  createdAt: number
  expiresAt: number
  deliveryExpiresAt?: number
  responseChunks?: string[]
  nextChunkIndex?: number
  responseText?: string
  delivering?: boolean
  deliveryStartedAt?: number
  retryCount?: number
  nextRetryAt?: number
}

interface InteractionReceipt {
  expiresAt: number
}

/**
 * Session TTL - 7 days in milliseconds
 * Sessions without activity for this duration will be cleaned up
 */
export const SESSION_TTL_MS = 7 * 24 * 60 * 60 * 1000

/**
 * Response timeout for Electron (195 seconds).
 * Reconciles the local backend's 180s LLM provider timeout with 15s relay headroom,
 * while staying well within Discord's 15-minute interaction webhook token window.
 */
export const RESPONSE_TIMEOUT_MS = 195_000

/**
 * Discord interaction webhook tokens remain usable for ~15 minutes.
 */
export const DISCORD_TOKEN_TTL_MS = 14 * 60 * 1000
export const DELIVERY_LEASE_MS = 30_000
const DELIVERY_RETRY_DELAYS_MS = [1_000, 3_000, 10_000]
const MAX_DELIVERY_RETRIES = DELIVERY_RETRY_DELAYS_MS.length

function hasPendingResponse(pending: PendingRequest): boolean {
  return pending.responseChunks !== undefined || pending.responseText !== undefined
}

function resolvePendingChunks(pending: PendingRequest): string[] {
  if (Array.isArray(pending.responseChunks)) {
    return pending.responseChunks
  }
  return splitResponse(pending.responseText ?? '', MAX_DISCORD_MESSAGE_LENGTH, MAX_DISCORD_CHUNKS)
}

/**
 * Maximum concurrent in-flight requests per user session
 */
export const MAX_PENDING_REQUESTS = 10

const SESSION_STORAGE_KEY = 'session'
const PENDING_REQUEST_PREFIX = 'pending:'
const RECEIPT_PREFIX = 'receipt:'
const WS_READY_STATE_OPEN = 1
const TIMEOUT_MESSAGE =
  "⏱️ Request timed out. The Stellaris Companion app didn't respond in time. Please try again."

function pendingStorageKey(interactionToken: string): string {
  return `${PENDING_REQUEST_PREFIX}${interactionToken}`
}

function receiptStorageKey(interactionId: string): string {
  return `${RECEIPT_PREFIX}${interactionId}`
}

function sanitizeCapabilities(raw: unknown): string[] | undefined {
  if (!Array.isArray(raw)) return undefined
  const caps: string[] = []
  for (const item of raw) {
    if (typeof item === 'string') {
      const trimmed = item.trim()
      if (trimmed && trimmed.length <= 64 && !caps.includes(trimmed)) {
        caps.push(trimmed)
        if (caps.length >= 16) break
      }
    }
  }
  return caps.length > 0 ? caps : undefined
}

function readSocketAttachment(ws: WebSocket): SocketAttachment | null {
  try {
    const raw = ws.deserializeAttachment() as Partial<SocketAttachment> | null
    if (
      raw &&
      typeof raw === 'object' &&
      typeof raw.userId === 'string' &&
      raw.userId.length > 0 &&
      raw.authenticated === true &&
      typeof raw.connectedAt === 'number' &&
      Number.isFinite(raw.connectedAt)
    ) {
      const capabilities = sanitizeCapabilities(raw.capabilities)
      return {
        userId: raw.userId,
        authenticated: true,
        connectedAt: raw.connectedAt,
        ...(capabilities ? { capabilities } : {}),
      }
    }
  } catch {
    // Ignore malformed attachment data
  }
  return null
}

/**
 * UserSession Durable Object
 *
 * One instance per authenticated Discord user.
 * Maintains WebSocket connection to user's Electron app.
 */
export class UserSession {
  private ctx: DurableObjectState
  private env: Env
  private userId: string | null = null

  constructor(ctx: DurableObjectState, env: Env) {
    this.ctx = ctx
    this.env = env
  }

  /**
   * Get the newest active, authenticated Electron WebSocket connection.
   * Uses ctx.getWebSockets() and serialized attachments to survive hibernation
   * while avoiding stale, closing, or unauthenticated sockets.
   */
  private getElectronSocket(expectedUserId?: string): WebSocket | null {
    const sockets = this.ctx.getWebSockets()
    let bestSocket: WebSocket | null = null
    let bestConnectedAt = -Infinity

    for (const socket of sockets) {
      if (socket.readyState !== WS_READY_STATE_OPEN) {
        continue
      }

      const attachment = readSocketAttachment(socket)
      if (!attachment) {
        // Legacy pre-hardening sockets have no serialized attachment; close them so
        // clients reconnect immediately instead of sitting connected while /ask gets APP_OFFLINE.
        try {
          socket.close(1012, 'Session upgrade required')
        } catch {
          // Ignore close errors on stale sockets
        }
        continue
      }

      if (expectedUserId && attachment.userId !== expectedUserId) {
        continue
      }

      if (attachment.connectedAt >= bestConnectedAt) {
        bestConnectedAt = attachment.connectedAt
        bestSocket = socket
      }
    }

    return bestSocket
  }

  /**
   * Rehydrate userId across hibernation from socket attachment, in-memory cache,
   * active socket, or persisted session storage.
   */
  private async resolveUserId(ws?: WebSocket): Promise<string | null> {
    if (ws) {
      const attachment = readSocketAttachment(ws)
      if (attachment) {
        this.userId = attachment.userId
        return attachment.userId
      }
    }

    if (this.userId) {
      return this.userId
    }

    const activeSocket = this.getElectronSocket()
    if (activeSocket) {
      const attachment = readSocketAttachment(activeSocket)
      if (attachment) {
        this.userId = attachment.userId
        return attachment.userId
      }
    }

    const session = await this.ctx.storage.get<SessionData>(SESSION_STORAGE_KEY)
    if (session?.userId) {
      this.userId = session.userId
      return session.userId
    }

    return null
  }

  /**
   * Close all existing WebSockets except an optional retained socket.
   */
  private closePriorSockets(except?: WebSocket): void {
    const existingSockets = this.ctx.getWebSockets()
    for (const socket of existingSockets) {
      if (socket === except) {
        continue
      }
      try {
        socket.serializeAttachment({
          userId: '',
          authenticated: false,
          connectedAt: 0,
        } satisfies SocketAttachment)
      } catch {
        // Ignore attachment errors on stale/closing sockets
      }
      try {
        if (socket.readyState === WS_READY_STATE_OPEN) {
          socket.send(JSON.stringify({ type: 'replaced' }))
        }
      } catch {
        // Ignore send errors on stale/closing sockets
      }
      try {
        socket.close(4002, 'Replaced by new connection')
      } catch {
        // Ignore close errors on already-closed sockets
      }
    }
  }

  /**
   * Handle HTTP requests to this Durable Object
   * Primary use: WebSocket upgrade for Electron connections
   */
  async fetch(request: Request): Promise<Response> {
    const url = new URL(request.url)

    // Handle WebSocket upgrade
    if (request.headers.get('Upgrade')?.toLowerCase() === 'websocket') {
      return this.handleWebSocketUpgrade(request)
    }

    // Handle Discord command forwarding (called by Worker)
    if (url.pathname === '/forward' && request.method === 'POST') {
      return this.handleForwardCommand(request)
    }

    return new Response('Not Found', { status: 404 })
  }

  /**
   * Handle WebSocket upgrade request from Electron (verified by Worker)
   */
  private async handleWebSocketUpgrade(request: Request): Promise<Response> {
    const verifiedUserId = request.headers.get(INTERNAL_USER_ID_HEADER)?.trim()
    if (!verifiedUserId) {
      return new Response('Unauthorized', { status: 401 })
    }

    // Close any prior stale sockets immediately so getWebSockets() doesn't serve old connections
    this.closePriorSockets()

    // Create WebSocket pair
    const pair = new WebSocketPair()
    const [client, server] = [pair[0], pair[1]]

    // Use hibernation API for cost efficiency
    this.ctx.acceptWebSocket(server)

    // Persist verified user identity on the socket so it survives hibernation
    const attachment: SocketAttachment = {
      userId: verifiedUserId,
      authenticated: true,
      connectedAt: Date.now(),
    }
    server.serializeAttachment(attachment)

    this.userId = verifiedUserId
    await this.updateLastSeen(verifiedUserId)

    console.log(`[DO] WebSocket accepted for userId=${verifiedUserId}`)

    return new Response(null, {
      status: 101,
      webSocket: client,
    })
  }

  /**
   * Handle incoming WebSocket messages (hibernation API)
   * Called when DO wakes from hibernation to process a message
   */
  async webSocketMessage(ws: WebSocket, message: string | ArrayBuffer): Promise<void> {
    if (typeof message !== 'string') {
      return
    }

    let msg: unknown
    try {
      msg = JSON.parse(message)
    } catch (e) {
      console.error(
        'Failed to parse WebSocket message:',
        e instanceof Error ? e.message : 'Invalid JSON'
      )
      return
    }

    if (typeof msg !== 'object' || msg === null || Array.isArray(msg)) {
      console.error('Ignoring malformed WebSocket message payload')
      return
    }

    await this.handleMessage(ws, msg as Record<string, unknown>)
  }

  /**
   * Handle WebSocket close (hibernation API)
   */
  async webSocketClose(
    _ws: WebSocket,
    code: number,
    reason: string,
    _wasClean: boolean
  ): Promise<void> {
    console.log(`WebSocket closed: code=${code}, reason=${reason}`)
  }

  /**
   * Handle WebSocket error (hibernation API)
   */
  async webSocketError(_ws: WebSocket, error: unknown): Promise<void> {
    console.error(
      'WebSocket error:',
      error instanceof Error ? error.message : 'Unknown WebSocket error'
    )
  }

  /**
   * Process a parsed WebSocket message
   */
  private async handleMessage(
    ws: WebSocket,
    msg: Record<string, unknown>
  ): Promise<void> {
    const type = typeof msg.type === 'string' ? msg.type : ''

    switch (type) {
      case 'auth':
        await this.handleAuth(ws, msg)
        break

      case 'response':
        await this.handleResponse(ws, msg)
        break

      case 'disconnect':
        await this.handleDisconnect(ws)
        break

      default:
        console.log('Unknown message type:', type || '<missing>')
    }
  }

  private sendAuthErrorAndClose(ws: WebSocket, reason: string): void {
    try {
      if (ws.readyState === WS_READY_STATE_OPEN) {
        ws.send(JSON.stringify({ type: 'auth_error', reason }))
      }
    } catch {
      // Ignore send errors on closing sockets
    }
    try {
      ws.close(4001, 'Auth failed')
    } catch {
      // Ignore close errors on already-closed sockets
    }
  }

  /**
   * Handle authentication confirmation message from Electron.
   * Must match the Worker-verified userId attached during WebSocket upgrade.
   */
  private async handleAuth(
    ws: WebSocket,
    msg: Record<string, unknown>
  ): Promise<void> {
    const attachment = readSocketAttachment(ws)
    if (!attachment) {
      this.sendAuthErrorAndClose(ws, 'Unauthenticated connection')
      return
    }

    const claimedUserId = typeof msg.userId === 'string' ? msg.userId.trim() : ''
    if (!claimedUserId) {
      this.sendAuthErrorAndClose(ws, 'Missing userId')
      return
    }

    if (claimedUserId !== attachment.userId) {
      this.sendAuthErrorAndClose(ws, 'User ID mismatch')
      return
    }

    // Ensure no other stale sockets remain open
    this.closePriorSockets(ws)

    // Refresh serialized attachment and persisted session timestamp
    const capabilities = sanitizeCapabilities(msg.capabilities) ?? attachment.capabilities
    ws.serializeAttachment({
      userId: attachment.userId,
      authenticated: true,
      connectedAt: attachment.connectedAt,
      ...(capabilities ? { capabilities } : {}),
    } satisfies SocketAttachment)

    this.userId = attachment.userId
    await this.updateLastSeen(attachment.userId)

    ws.send(JSON.stringify({ type: 'auth_ok', userId: attachment.userId }))
  }

  /**
   * Handle response from Electron (answer to Discord command).
   * Requires a matching, unexpired pending request in DO storage and a valid interactionToken.
   */
  private async handleResponse(
    ws: WebSocket,
    msg: Record<string, unknown>
  ): Promise<void> {
    const attachment = readSocketAttachment(ws)
    if (!attachment) {
      console.error('Ignoring response from unauthenticated WebSocket')
      ws.close(4001, 'Unauthenticated')
      return
    }

    const interactionToken = msg.interactionToken
    const rawText = msg.text

    if (!isValidInteractionToken(interactionToken) || typeof rawText !== 'string') {
      console.error('Invalid response message: missing or malformed fields')
      return
    }

    const text =
      rawText.trim().length > 0
        ? rawText
        : '❌ Advisor returned an empty response. Please try again.'

    // Rehydrate userId from attachment and refresh session lastSeen
    this.userId = attachment.userId
    await this.updateLastSeen(attachment.userId)

    const key = pendingStorageKey(interactionToken)
    const pending = await this.ctx.storage.get<PendingRequest>(key)

    if (!pending) {
      // Request was never registered, already answered, or already expired — discard
      console.warn('Discarding response with no matching pending request')
      return
    }

    const now = Date.now()
    if (hasPendingResponse(pending) || pending.delivering) {
      console.warn('Discarding duplicate response for pending request already in delivery')
      return
    }

    if (now >= pending.expiresAt) {
      // Request already expired — expire it (if alarm hasn't yet) and discard the late response
      await this.expirePendingRequest(key, pending)
      await this.scheduleNextAlarm()
      console.warn('Discarding late response for expired pending request')
      return
    }

    if (!isValidAppId(pending.appId) || !isValidInteractionToken(pending.interactionToken)) {
      await this.ctx.storage.delete(key)
      await this.scheduleNextAlarm()
      console.error('Stored pending request has invalid Discord webhook parameters')
      return
    }

    // Split/bound response BEFORE persisting so oversized texts cannot breach the 128 KiB DO value limit.
    const responseChunks = splitResponse(text, MAX_DISCORD_MESSAGE_LENGTH, MAX_DISCORD_CHUNKS)
    if (responseChunks.length === 0) {
      await this.ctx.storage.delete(key)
      await this.recordInteractionReceipt(pending, now)
      await this.scheduleNextAlarm()
      return
    }

    // Keep the bounded chunks in storage through webhook delivery so transient 429/5xx errors
    // or mid-fetch DO evictions can resume cleanly from the next unsent chunk via alarm().
    const deliveryPending: PendingRequest = {
      interactionToken: pending.interactionToken,
      ...(pending.interactionId ? { interactionId: pending.interactionId } : {}),
      appId: pending.appId,
      ephemeral: pending.ephemeral !== false,
      createdAt: pending.createdAt,
      expiresAt: pending.expiresAt,
      deliveryExpiresAt: pending.deliveryExpiresAt ?? pending.createdAt + DISCORD_TOKEN_TTL_MS,
      responseChunks,
      nextChunkIndex: 0,
      delivering: true,
      deliveryStartedAt: now,
      retryCount: pending.retryCount ?? 0,
    }
    await this.ctx.storage.put<PendingRequest>(key, deliveryPending)
    await this.scheduleNextAlarm()
    await this.deliverPendingResponse(key, deliveryPending)
  }

  private async recordInteractionReceipt(pending: PendingRequest, now: number): Promise<void> {
    if (!pending.interactionId) {
      return
    }
    const expiresAt = Math.max(
      now + 60_000,
      pending.deliveryExpiresAt ?? pending.createdAt + DISCORD_TOKEN_TTL_MS
    )
    await this.ctx.storage.put<InteractionReceipt>(receiptStorageKey(pending.interactionId), {
      expiresAt,
    })
  }

  private computeRetryDelayMs(
    response: Response | null,
    retryCount: number,
    remainingMs: number
  ): number {
    if (response) {
      const retryAfter = response.headers.get('Retry-After')
      if (retryAfter) {
        const parsedSeconds = Number(retryAfter)
        if (Number.isFinite(parsedSeconds) && parsedSeconds > 0) {
          const maxWait = Math.max(1_000, remainingMs - 1_000)
          return Math.min(maxWait, Math.ceil(parsedSeconds * 1000))
        }
      }
    }
    return DELIVERY_RETRY_DELAYS_MS[Math.min(retryCount, DELIVERY_RETRY_DELAYS_MS.length - 1)]
  }

  /**
   * Deliver a pending response to Discord via webhook, persisting chunk progress so
   * transient 429/5xx failures or mid-fetch evictions resume without duplicating or skipping chunks.
   */
  private async deliverPendingResponse(
    key: string,
    pending: PendingRequest
  ): Promise<void> {
    const startNow = Date.now()
    const chunks = resolvePendingChunks(pending)
    let nextChunkIndex = pending.nextChunkIndex ?? 0
    if (chunks.length === 0 || nextChunkIndex >= chunks.length) {
      await this.ctx.storage.delete(key)
      await this.recordInteractionReceipt(pending, startNow)
      await this.scheduleNextAlarm()
      return
    }

    const leaseExpired =
      Boolean(pending.delivering) && (pending.deliveryStartedAt ?? 0) + DELIVERY_LEASE_MS <= startNow
    const ephemeral = pending.ephemeral !== false
    let workingPending: PendingRequest = {
      interactionToken: pending.interactionToken,
      ...(pending.interactionId ? { interactionId: pending.interactionId } : {}),
      appId: pending.appId,
      ephemeral,
      createdAt: pending.createdAt,
      expiresAt: pending.expiresAt,
      deliveryExpiresAt: pending.deliveryExpiresAt ?? pending.createdAt + DISCORD_TOKEN_TTL_MS,
      responseChunks: chunks,
      nextChunkIndex,
      delivering: true,
      deliveryStartedAt: startNow,
      retryCount: pending.retryCount ?? 0,
    }
    if (!pending.delivering || leaseExpired) {
      await this.ctx.storage.put<PendingRequest>(key, workingPending)
      await this.scheduleNextAlarm()
    }

    let failedResponse: Response | null = null
    let transientFailure = false

    try {
      for (let i = nextChunkIndex; i < chunks.length; i++) {
        const res =
          i === 0
            ? await editInteractionResponse(
                workingPending.appId,
                workingPending.interactionToken,
                chunks[i],
                ephemeral
              )
            : await createFollowUpMessage(
                workingPending.appId,
                workingPending.interactionToken,
                chunks[i],
                ephemeral
              )

        if (!res.ok) {
          console.error(
            `Failed to send Discord chunk ${i + 1}/${chunks.length}: status=${res.status}`
          )
          transientFailure = res.status === 429 || res.status === 408 || res.status >= 500
          if (transientFailure) {
            failedResponse = res
          } else if (i === 0 && res.status === 400) {
            // Avoid leaving Discord stuck on "thinking..." when chunk 0 is rejected as malformed.
            try {
              await editInteractionResponse(
                workingPending.appId,
                workingPending.interactionToken,
                '❌ Unable to deliver the response to Discord. Please try again.',
                ephemeral
              )
            } catch {
              // Best-effort fallback only
            }
          }
          break
        }

        nextChunkIndex = i + 1
        if (nextChunkIndex < chunks.length) {
          workingPending = {
            ...workingPending,
            nextChunkIndex,
            delivering: true,
            deliveryStartedAt: Date.now(),
          }
          await this.ctx.storage.put<PendingRequest>(key, workingPending)
          await this.scheduleNextAlarm()
        }
      }

      if (nextChunkIndex === chunks.length) {
        console.log(
          `Discord response sent successfully (${chunks.length} chunk${chunks.length > 1 ? 's' : ''})`
        )
      }
    } catch (error) {
      transientFailure = true
      console.error(
        'Error sending Discord response:',
        error instanceof Error ? error.message : 'Unknown error'
      )
    }

    const doneNow = Date.now()
    if (transientFailure) {
      const retryCount = workingPending.retryCount ?? 0
      const maxDeadline =
        workingPending.deliveryExpiresAt ?? workingPending.createdAt + DISCORD_TOKEN_TTL_MS
      const backoffMs = this.computeRetryDelayMs(
        failedResponse,
        retryCount,
        maxDeadline - doneNow
      )
      const nextRetryAt = doneNow + backoffMs

      if (retryCount < MAX_DELIVERY_RETRIES && nextRetryAt < maxDeadline) {
        await this.ctx.storage.put<PendingRequest>(key, {
          interactionToken: workingPending.interactionToken,
          ...(workingPending.interactionId ? { interactionId: workingPending.interactionId } : {}),
          appId: workingPending.appId,
          ephemeral: workingPending.ephemeral !== false,
          createdAt: workingPending.createdAt,
          expiresAt: workingPending.expiresAt,
          deliveryExpiresAt: workingPending.deliveryExpiresAt,
          responseChunks: chunks,
          nextChunkIndex,
          delivering: false,
          retryCount: retryCount + 1,
          nextRetryAt,
        })
        await this.scheduleNextAlarm()
        return
      }
    }

    await this.ctx.storage.delete(key)
    await this.recordInteractionReceipt(workingPending, doneNow)
    await this.scheduleNextAlarm()
  }

  /**
   * Handle explicit disconnect from Electron
   */
  private async handleDisconnect(ws: WebSocket): Promise<void> {
    const activeSocket = this.getElectronSocket()
    if (!activeSocket || activeSocket === ws) {
      await this.ctx.storage.delete(SESSION_STORAGE_KEY)
      this.userId = null
      await this.scheduleNextAlarm()
    }
    ws.close(1000, 'Disconnect requested')
  }

  /**
   * Handle Discord command forwarding (called by Worker).
   * Persists the pending request in DO storage and coordinates the DO alarm for timeout handling.
   */
  private async handleForwardCommand(request: Request): Promise<Response> {
    let command: Record<string, unknown>
    try {
      const parsed = await request.json()
      if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) {
        return new Response(
          JSON.stringify({ error: 'Invalid command payload' }),
          { status: 400, headers: { 'Content-Type': 'application/json' } }
        )
      }
      command = parsed as Record<string, unknown>
    } catch {
      return new Response(
        JSON.stringify({ error: 'Invalid JSON body' }),
        { status: 400, headers: { 'Content-Type': 'application/json' } }
      )
    }

    const interactionId =
      typeof command.interactionId === 'string' ? command.interactionId.trim() : ''
    const interactionToken = command.interactionToken
    const appId =
      typeof command.appId === 'string' && command.appId.length > 0
        ? command.appId
        : this.env.DISCORD_APP_ID
    const commandUserId = typeof command.userId === 'string' ? command.userId.trim() : ''

    if (!isValidInteractionToken(interactionToken)) {
      return new Response(
        JSON.stringify({ error: 'Invalid interactionToken' }),
        { status: 400, headers: { 'Content-Type': 'application/json' } }
      )
    }

    if (!isValidAppId(appId)) {
      return new Response(
        JSON.stringify({ error: 'Invalid appId' }),
        { status: 400, headers: { 'Content-Type': 'application/json' } }
      )
    }

    const now = Date.now()
    const key = pendingStorageKey(interactionToken)
    const existingPending = await this.ctx.storage.list<PendingRequest>({
      prefix: PENDING_REQUEST_PREFIX,
    })

    // Prune expired receipts opportunistically and check for interaction-level deduplication
    if (interactionId) {
      const existingReceipt = await this.ctx.storage.get<InteractionReceipt>(
        receiptStorageKey(interactionId)
      )
      if (existingReceipt) {
        if (now < existingReceipt.expiresAt) {
          return new Response(JSON.stringify({ success: true, deduplicated: true }), {
            headers: { 'Content-Type': 'application/json' },
          })
        }
        await this.ctx.storage.delete(receiptStorageKey(interactionId))
      }
    }

    let activeCount = 0
    const expiredToNotify: PendingRequest[] = []
    for (const [pendingKey, item] of existingPending) {
      if (hasPendingResponse(item)) {
        const deliveryDeadline = item.deliveryExpiresAt ?? item.createdAt + DISCORD_TOKEN_TTL_MS
        if (now >= deliveryDeadline) {
          const deleted = await this.ctx.storage.delete(pendingKey)
          if (deleted) {
            await this.recordInteractionReceipt(item, now)
          }
          continue
        }
      } else if (now >= item.expiresAt) {
        const deleted = await this.ctx.storage.delete(pendingKey)
        if (deleted) {
          await this.recordInteractionReceipt(item, now)
          expiredToNotify.push(item)
        }
        continue
      }

      if (
        pendingKey === key ||
        (interactionId && item.interactionId && item.interactionId === interactionId)
      ) {
        for (const expiredItem of expiredToNotify) {
          await this.sendTimeoutNotification(expiredItem)
        }
        await this.scheduleNextAlarm()
        return new Response(JSON.stringify({ success: true, deduplicated: true }), {
          headers: { 'Content-Type': 'application/json' },
        })
      }

      if (!hasPendingResponse(item)) {
        activeCount += 1
      }
    }

    const electronSocket = this.getElectronSocket(commandUserId || undefined)
    if (!electronSocket) {
      for (const expiredItem of expiredToNotify) {
        await this.sendTimeoutNotification(expiredItem)
      }
      await this.scheduleNextAlarm()
      console.log('[DO] No authenticated electron socket found - returning APP_OFFLINE')
      return new Response(
        JSON.stringify({ error: 'APP_OFFLINE' }),
        { status: 503, headers: { 'Content-Type': 'application/json' } }
      )
    }

    if (activeCount >= MAX_PENDING_REQUESTS) {
      for (const expiredItem of expiredToNotify) {
        await this.sendTimeoutNotification(expiredItem)
      }
      await this.scheduleNextAlarm()
      return new Response(
        JSON.stringify({ error: 'TOO_MANY_PENDING' }),
        { status: 429, headers: { 'Content-Type': 'application/json' } }
      )
    }

    const ephemeral = command.ephemeral !== false
    if (!ephemeral) {
      const attachment = readSocketAttachment(electronSocket)
      const supportsPublicAsk = Boolean(attachment?.capabilities?.includes('public_ask'))
      if (!supportsPublicAsk) {
        for (const expiredItem of expiredToNotify) {
          await this.sendTimeoutNotification(expiredItem)
        }
        await this.scheduleNextAlarm()
        return new Response(
          JSON.stringify({ error: 'CLIENT_UPDATE_REQUIRED' }),
          { status: 409, headers: { 'Content-Type': 'application/json' } }
        )
      }
    }

    const pending: PendingRequest = {
      interactionToken,
      ...(interactionId ? { interactionId } : {}),
      appId,
      ephemeral,
      createdAt: now,
      expiresAt: now + RESPONSE_TIMEOUT_MS,
      deliveryExpiresAt: now + DISCORD_TOKEN_TTL_MS,
    }

    // Persist pending request and refresh session activity before sending over WebSocket
    await this.ctx.storage.put<PendingRequest>(key, pending)
    const resolvedUserId = (await this.resolveUserId(electronSocket)) || commandUserId || null
    if (resolvedUserId) {
      await this.updateLastSeen(resolvedUserId, now, false)
    }
    await this.scheduleNextAlarm()

    try {
      electronSocket.send(
        JSON.stringify({
          type: 'ask',
          ...(interactionId ? { interactionId } : {}),
          interactionToken,
          question: command.question,
          userId: commandUserId || resolvedUserId,
          guildId: command.guildId,
          channelId: command.channelId,
          timeoutMs: Math.max(0, pending.expiresAt - now),
          ephemeral,
        })
      )
    } catch {
      await this.ctx.storage.delete(key)
      await this.scheduleNextAlarm()
      try {
        electronSocket.close(1011, 'Failed to forward command')
      } catch {
        // Ignore close error
      }
      for (const expiredItem of expiredToNotify) {
        await this.sendTimeoutNotification(expiredItem)
      }
      return new Response(
        JSON.stringify({ error: 'APP_OFFLINE' }),
        { status: 503, headers: { 'Content-Type': 'application/json' } }
      )
    }

    for (const expiredItem of expiredToNotify) {
      await this.sendTimeoutNotification(expiredItem)
    }

    return new Response(JSON.stringify({ success: true }), {
      headers: { 'Content-Type': 'application/json' },
    })
  }

  private async sendTimeoutNotification(pending: PendingRequest): Promise<void> {
    if (!isValidAppId(pending.appId) || !isValidInteractionToken(pending.interactionToken)) {
      return
    }

    try {
      await editInteractionResponse(
        pending.appId,
        pending.interactionToken,
        TIMEOUT_MESSAGE,
        pending.ephemeral !== false
      )
    } catch (error) {
      console.error(
        'Error sending timeout response:',
        error instanceof Error ? error.message : 'Unknown error'
      )
    }
  }

  /**
   * Atomically expire a single pending request, record its receipt, and send the timeout notice to Discord.
   */
  private async expirePendingRequest(
    key: string,
    pending: PendingRequest
  ): Promise<void> {
    const deleted = await this.ctx.storage.delete(key)
    if (!deleted) {
      return
    }
    await this.recordInteractionReceipt(pending, Date.now())
    await this.sendTimeoutNotification(pending)
  }

  /**
   * Single coordinated Durable Object alarm handler.
   * Processes pending request deadlines, stuck delivery leases, receipt expiry, and 7-day session TTL,
   * then schedules the next earliest deadline.
   */
  async alarm(): Promise<void> {
    const now = Date.now()

    // 1. Process pending request deadlines, stuck delivery leases, and transient retries
    const [pendingEntries, receiptEntries] = await Promise.all([
      this.ctx.storage.list<PendingRequest>({ prefix: PENDING_REQUEST_PREFIX }),
      this.ctx.storage.list<InteractionReceipt>({ prefix: RECEIPT_PREFIX }),
    ])

    for (const [key, pending] of pendingEntries) {
      if (hasPendingResponse(pending)) {
        const deliveryDeadline = pending.deliveryExpiresAt ?? pending.createdAt + DISCORD_TOKEN_TTL_MS
        const leaseExpired =
          Boolean(pending.delivering) && (pending.deliveryStartedAt ?? 0) + DELIVERY_LEASE_MS <= now
        if (now >= deliveryDeadline) {
          const deleted = await this.ctx.storage.delete(key)
          if (deleted) {
            await this.recordInteractionReceipt(pending, now)
          }
        } else if ((!pending.delivering && (pending.nextRetryAt ?? 0) <= now) || leaseExpired) {
          await this.deliverPendingResponse(key, pending)
        }
      } else if (now >= pending.expiresAt) {
        await this.expirePendingRequest(key, pending)
      }
    }

    for (const [receiptKey, receipt] of receiptEntries) {
      if (now >= receipt.expiresAt) {
        await this.ctx.storage.delete(receiptKey)
      }
    }

    // 2. Check 7-day session inactivity TTL
    const session = await this.ctx.storage.get<SessionData>(SESSION_STORAGE_KEY)
    if (session && now - session.lastSeen >= SESSION_TTL_MS) {
      console.log(`Session expired for user ${session.userId}, cleaning up`)
      await this.ctx.storage.delete(SESSION_STORAGE_KEY)
      this.userId = null

      const sockets = this.ctx.getWebSockets()
      for (const socket of sockets) {
        try {
          socket.close(4003, 'Session expired')
        } catch {
          // Ignore close errors on already-closed sockets
        }
      }
    }

    // 3. Recompute and schedule the next earliest alarm
    await this.scheduleNextAlarm()
  }

  /**
   * Schedule the single DO alarm for the earliest upcoming deadline across all
   * pending requests, receipts, and the active session TTL.
   */
  private async scheduleNextAlarm(): Promise<void> {
    const [session, pendingEntries, receiptEntries] = await Promise.all([
      this.ctx.storage.get<SessionData>(SESSION_STORAGE_KEY),
      this.ctx.storage.list<PendingRequest>({ prefix: PENDING_REQUEST_PREFIX }),
      this.ctx.storage.list<InteractionReceipt>({ prefix: RECEIPT_PREFIX }),
    ])

    let nextAlarmAt: number | null = null

    if (session) {
      nextAlarmAt = session.lastSeen + SESSION_TTL_MS
    }

    for (const pending of pendingEntries.values()) {
      let deadline: number
      if (hasPendingResponse(pending)) {
        const deliveryDeadline = pending.deliveryExpiresAt ?? pending.createdAt + DISCORD_TOKEN_TTL_MS
        if (pending.delivering) {
          deadline = Math.min(deliveryDeadline, (pending.deliveryStartedAt ?? Date.now()) + DELIVERY_LEASE_MS)
        } else {
          deadline = pending.nextRetryAt ?? deliveryDeadline
        }
      } else {
        deadline = pending.expiresAt
      }
      if (nextAlarmAt === null || deadline < nextAlarmAt) {
        nextAlarmAt = deadline
      }
    }

    for (const receipt of receiptEntries.values()) {
      if (nextAlarmAt === null || receipt.expiresAt < nextAlarmAt) {
        nextAlarmAt = receipt.expiresAt
      }
    }

    if (nextAlarmAt !== null) {
      await this.ctx.storage.setAlarm(nextAlarmAt)
    } else {
      await this.ctx.storage.deleteAlarm()
    }
  }

  /**
   * Update last seen timestamp in storage and coordinate the DO alarm.
   */
  private async updateLastSeen(
    explicitUserId?: string,
    now: number = Date.now(),
    reschedule: boolean = true
  ): Promise<void> {
    const resolvedUserId = explicitUserId || (await this.resolveUserId())
    if (!resolvedUserId) {
      return
    }

    this.userId = resolvedUserId
    await this.ctx.storage.put<SessionData>(SESSION_STORAGE_KEY, {
      userId: resolvedUserId,
      lastSeen: now,
    })

    if (reschedule) {
      await this.scheduleNextAlarm()
    }
  }
}
