/**
 * Stellaris Companion Discord Relay - Worker Entry Point
 *
 * This Cloudflare Worker handles:
 * 1. Discord Interactions (slash commands via HTTP POST)
 * 2. WebSocket connections from Electron apps
 * 3. Relay token issuance for authenticated sessions
 *
 * Architecture:
 * - Discord sends slash commands to /discord/interaction
 * - Worker verifies signature + timestamp freshness, responds with deferred message
 * - Worker forwards question to user's Durable Object
 * - DO forwards via WebSocket to user's Electron app
 * - Electron calls local Python backend, returns response
 * - DO validates stored pending request and sends follow-up to Discord
 */

import { Hono } from 'hono'
import type { Context } from 'hono'

// Re-export Durable Object class for Cloudflare runtime
export { UserSession } from './durable-object.ts'
import { INTERNAL_USER_ID_HEADER } from './durable-object.ts'

// Import Discord utilities
import {
  verifyDiscordSignatureWithBody,
  readRequestTextWithinLimit,
  MAX_INTERACTION_BODY_BYTES,
  createDeferredResponse,
  createEphemeralMessageResponse,
  createPongResponse,
  createUnauthorizedResponse,
  editInteractionResponse,
  isValidInteractionToken,
  InteractionType,
  getUserId,
  getQuestionFromAskCommand,
  getPublicFromAskCommand,
  type DiscordInteraction,
} from './discord.ts'

// Import auth utilities
import {
  validateDiscordAccessToken,
  mintRelayToken,
  verifyRelayToken,
} from './auth.ts'

// Import rate limiting utilities
import {
  InMemoryRateLimiter,
  getClientIp,
  checkRateLimit,
  createRateLimitResponse,
} from './rate-limit.ts'

const MAX_DISCORD_ACCESS_TOKEN_LENGTH = 2048

/**
 * Environment bindings for the Worker
 */
export interface Env {
  // Durable Object namespace for user sessions
  USER_SESSIONS: DurableObjectNamespace

  // Discord application configuration
  DISCORD_APP_ID: string
  DISCORD_PUBLIC_KEY: string
  DISCORD_BOT_TOKEN?: string

  // Relay token signing secret
  RELAY_SIGNING_SECRET: string

  // Optional Cloudflare Rate Limiting API bindings (no wrangler.toml changes required)
  RELAY_RATE_LIMITER?: RateLimit
  WS_RATE_LIMITER?: RateLimit
  INTERACTION_RATE_LIMITER?: RateLimit
}

// Worker-side bounded rate limiters (per isolate unless Cloudflare RateLimit bindings are configured in wrangler.toml)
export const rateLimiters = {
  // Strict IP limit to prevent unauthenticated Discord /oauth2/@me API amplification
  relaySessionByIp: new InMemoryRateLimiter({ windowMs: 60_000, maxRequests: 15 }),
  // Protect WebSocket upgrade endpoint from reconnect/auth floods
  wsUpgradeByIp: new InMemoryRateLimiter({ windowMs: 60_000, maxRequests: 30 }),
  // Post-verification IP limit applied ONLY to failed Discord signature 401 probes so shared-egress traffic isn't throttled
  invalidSignatureByIp: new InMemoryRateLimiter({ windowMs: 60_000, maxRequests: 120 }),
  // Per-user command guard after Discord signature verification
  interactionByUser: new InMemoryRateLimiter({ windowMs: 60_000, maxRequests: 20 }),
}

// Create Hono app with environment typing
const app = new Hono<{ Bindings: Env }>()

/**
 * Health check endpoint
 */
app.get('/', (c: Context<{ Bindings: Env }>) => {
  return c.json({
    status: 'ok',
    service: 'stellaris-companion-relay',
    version: '1.0.0',
  })
})

/**
 * Discord Interactions endpoint
 * Receives slash commands from Discord as HTTP POST
 *
 * Flow:
 * 1. Verify Discord signature + timestamp freshness (throttle only invalid signatures by IP)
 * 2. Handle PING (Discord verification)
 * 3. For APPLICATION_COMMAND, validate userId/question/token, enforce per-user rate limit,
 *    defer response, and forward to DO
 * 4. DO forwards to Electron, receives response, sends follow-up to Discord
 */
app.post('/discord/interaction', async (c: Context<{ Bindings: Env }>) => {
  // Reject oversized request bodies before buffering or running Ed25519 verification
  const rawBody = await readRequestTextWithinLimit(c.req.raw, MAX_INTERACTION_BODY_BYTES)
  if (rawBody === null) {
    return c.json({ error: 'Payload too large' }, 413)
  }

  // Step 1: Verify Discord signature and timestamp freshness BEFORE IP throttling
  // (Discord sends all users' interactions from a small shared set of egress IPs)
  const isValid = await verifyDiscordSignatureWithBody(
    c.req.raw.headers,
    rawBody,
    c.env.DISCORD_PUBLIC_KEY
  )
  if (!isValid) {
    const clientIp = getClientIp(c.req.raw)
    const badSigLimit = await checkRateLimit(
      rateLimiters.invalidSignatureByIp,
      `interaction:bad-sig:ip:${clientIp}`
    )
    if (!badSigLimit.allowed) {
      return createRateLimitResponse(badSigLimit.retryAfterSeconds)
    }
    return createUnauthorizedResponse()
  }

  // Parse the interaction body safely
  let interaction: DiscordInteraction
  try {
    interaction = JSON.parse(rawBody) as DiscordInteraction
  } catch {
    return c.json({ error: 'Invalid JSON payload' }, 400)
  }

  // Step 2: Handle PING (Discord endpoint verification)
  if (interaction.type === InteractionType.PING) {
    return createPongResponse()
  }

  // Step 3: Handle APPLICATION_COMMAND (slash commands)
  if (interaction.type === InteractionType.APPLICATION_COMMAND) {
    const userId = getUserId(interaction)?.trim()
    const rawQuestion = getQuestionFromAskCommand(interaction)
    const question = typeof rawQuestion === 'string' ? rawQuestion.trim() : ''

    // Do not log private user question text
    console.log(`[Worker] Slash command received for userId: ${userId || 'unknown'}`)

    if (!userId || !question) {
      // Return an immediate ephemeral error instead of a stuck deferred ACK
      return createEphemeralMessageResponse(
        '⚠️ Please provide a question when using `/ask`.'
      )
    }

    if (!isValidInteractionToken(interaction.token)) {
      return createEphemeralMessageResponse(
        '❌ Invalid interaction token. Please try again.'
      )
    }

    const userLimit = await checkRateLimit(
      rateLimiters.interactionByUser,
      `interaction:user:${userId}`,
      c.env.INTERACTION_RATE_LIMITER
    )
    if (!userLimit.allowed) {
      return createEphemeralMessageResponse(
        '⏱️ You are sending questions too quickly. Please wait a moment and try again.'
      )
    }

    // DISC-006: Wire up the full interaction flow
    // 1. Immediately defer the response (shows "Thinking..." in Discord; private unless public: true)
    // 2. Use waitUntil to asynchronously forward to DO and handle response
    const ephemeral = !getPublicFromAskCommand(interaction)
    const deferredResponse = createDeferredResponse(ephemeral)

    // Get the Durable Object for this user
    console.log(`[Worker] Looking up DO for userId: ${userId}`)
    const doId = c.env.USER_SESSIONS.idFromName(userId)
    const stub = c.env.USER_SESSIONS.get(doId)

    // Prepare command data for the DO
    const commandData = {
      interactionId: interaction.id,
      interactionToken: interaction.token,
      question,
      userId,
      guildId: interaction.guild_id,
      channelId: interaction.channel_id,
      appId: c.env.DISCORD_APP_ID,
      ephemeral,
    }

    // Use waitUntil to process the command asynchronously
    c.executionCtx.waitUntil(
      forwardCommandToDO(stub, commandData)
    )

    return deferredResponse
  }

  // Unknown interaction type
  return c.json({ error: 'Unknown interaction type' }, 400)
})

/**
 * Forward a Discord command to the user's Durable Object
 * Handles the async flow: DO -> Electron -> Discord webhook follow-up
 *
 * DISC-006: Full interaction flow implementation
 */
async function forwardCommandToDO(
  stub: DurableObjectStub,
  command: {
    interactionId?: string
    interactionToken: string
    question: string
    userId: string
    guildId?: string
    channelId?: string
    appId: string
    ephemeral?: boolean
  }
): Promise<void> {
  const ephemeral = command.ephemeral !== false
  try {
    // Forward command to DO via HTTP
    const response = await stub.fetch('https://do/forward', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        interactionId: command.interactionId,
        interactionToken: command.interactionToken,
        question: command.question,
        userId: command.userId,
        guildId: command.guildId,
        channelId: command.channelId,
        appId: command.appId,
        ephemeral,
      }),
    })

    if (!response.ok) {
      const errorData = (await response.json().catch(() => ({}))) as { error?: string }

      // DISC-006: Handle APP_OFFLINE error with friendly message
      if (errorData.error === 'APP_OFFLINE' || response.status === 503) {
        await editInteractionResponse(
          command.appId,
          command.interactionToken,
          "⚠️ Your Stellaris Companion app isn't connected. Please open the app and check the Discord connection in Settings.",
          ephemeral
        )
        return
      }

      if (errorData.error === 'CLIENT_UPDATE_REQUIRED' || response.status === 409) {
        await editInteractionResponse(
          command.appId,
          command.interactionToken,
          '⚠️ Public `/ask` replies require a newer version of Stellaris Companion to keep your private chat history isolated. Update the desktop app, or run `/ask` without `public: true`.',
          ephemeral
        )
        return
      }

      if (errorData.error === 'TOO_MANY_PENDING' || response.status === 429) {
        await editInteractionResponse(
          command.appId,
          command.interactionToken,
          '⏱️ You already have too many questions in progress. Please wait for them to finish before asking another.',
          ephemeral
        )
        return
      }

      // Other errors
      await editInteractionResponse(
        command.appId,
        command.interactionToken,
        '❌ Failed to process your request. Please try again.',
        ephemeral
      )
      return
    }

    console.log('Command forwarded to DO successfully')
  } catch (error) {
    console.error(
      'Error forwarding command to DO:',
      error instanceof Error ? error.message : 'Unknown error'
    )

    // Send error response to Discord without leaking an unhandled rejection to waitUntil
    try {
      await editInteractionResponse(
        command.appId,
        command.interactionToken,
        '❌ An error occurred while processing your request. Please try again.',
        ephemeral
      )
    } catch (notifyErr) {
      console.error(
        'Failed to notify Discord of DO forwarding error:',
        notifyErr instanceof Error ? notifyErr.message : 'Unknown error'
      )
    }
  }
}

/**
 * Relay session endpoint
 * Exchanges Discord access token for a short-lived relay token
 *
 * DISC-005: Relay token minted by Worker after validating Discord access_token via /oauth2/@me
 */
app.post('/relay/session', async (c: Context<{ Bindings: Env }>) => {
  // Enforce rate limit BEFORE touching Discord /oauth2/@me to prevent API amplification
  const clientIp = getClientIp(c.req.raw)
  const ipLimit = await checkRateLimit(
    rateLimiters.relaySessionByIp,
    `relay:session:ip:${clientIp}`,
    c.env.RELAY_RATE_LIMITER
  )
  if (!ipLimit.allowed) {
    return createRateLimitResponse(ipLimit.retryAfterSeconds)
  }

  // Step 1: Extract Discord access token from Authorization header
  const authHeader = c.req.header('Authorization')
  if (!authHeader?.startsWith('Bearer ')) {
    return c.json({ error: 'Missing or invalid Authorization header' }, 401)
  }

  const discordAccessToken = authHeader.slice(7).trim() // Remove "Bearer "

  if (
    !discordAccessToken ||
    discordAccessToken.length > MAX_DISCORD_ACCESS_TOKEN_LENGTH ||
    /\s/.test(discordAccessToken)
  ) {
    return c.json({ error: 'Invalid access token' }, 401)
  }

  // Step 2: Validate Discord access token via Discord API (/oauth2/@me)
  const validation = await validateDiscordAccessToken(
    discordAccessToken,
    c.env.DISCORD_APP_ID
  )

  if (!validation.success || !validation.user) {
    if (validation.transient) {
      const status = validation.statusCode && validation.statusCode >= 500 ? 502 : 503
      const headers: Record<string, string> = {}
      if (validation.retryAfterSeconds) {
        headers['Retry-After'] = String(validation.retryAfterSeconds)
      }
      return c.json(
        { error: 'Discord authentication service temporarily unavailable' },
        status,
        headers
      )
    }
    return c.json(
      { error: validation.error || 'Failed to validate Discord token' },
      401
    )
  }

  // Step 3: Check that RELAY_SIGNING_SECRET is configured
  if (!c.env.RELAY_SIGNING_SECRET) {
    console.error('RELAY_SIGNING_SECRET not configured')
    return c.json({ error: 'Server configuration error' }, 500)
  }

  // Step 4: Mint short-lived relay token
  const relayToken = await mintRelayToken(validation.user, c.env.RELAY_SIGNING_SECRET)

  // Step 5: Return relay token and user info
  return c.json({
    relay_token: relayToken,
    user: {
      id: validation.user.id,
      username: validation.user.username,
    },
    expires_in: 3600, // 1 hour in seconds
  })
})

/**
 * WebSocket upgrade endpoint
 * Electron apps connect here to receive forwarded Discord commands
 *
 * DISC-005: Require relay_token for WS upgrade; bind connection to verified Discord user ID
 */
app.get('/ws', async (c: Context<{ Bindings: Env }>) => {
  // Enforce rate limit before JWT verification or DO routing
  const clientIp = getClientIp(c.req.raw)
  const ipLimit = await checkRateLimit(
    rateLimiters.wsUpgradeByIp,
    `relay:ws:ip:${clientIp}`,
    c.env.WS_RATE_LIMITER
  )
  if (!ipLimit.allowed) {
    return createRateLimitResponse(ipLimit.retryAfterSeconds)
  }

  // Check for WebSocket upgrade request
  const upgradeHeader = c.req.header('Upgrade')
  if (upgradeHeader?.toLowerCase() !== 'websocket') {
    return c.json({ error: 'Expected WebSocket upgrade' }, 426)
  }

  // Extract relay token from Authorization header
  const authHeader = c.req.header('Authorization')
  if (!authHeader?.startsWith('Bearer ')) {
    return c.json({ error: 'Missing Authorization header' }, 401)
  }

  const token = authHeader.slice(7).trim() // Remove "Bearer "

  if (!token) {
    return c.json({ error: 'Empty relay token' }, 401)
  }

  // Check that RELAY_SIGNING_SECRET is configured
  if (!c.env.RELAY_SIGNING_SECRET) {
    console.error('RELAY_SIGNING_SECRET not configured')
    return c.json({ error: 'Server configuration error' }, 500)
  }

  // Verify relay token signature and extract payload
  const verification = await verifyRelayToken(token, c.env.RELAY_SIGNING_SECRET)

  if (!verification.valid || !verification.payload) {
    return c.json(
      { error: verification.error || 'Invalid relay token' },
      401
    )
  }

  const userId = verification.payload.userId

  if (!userId) {
    return c.json({ error: 'Invalid token: no userId' }, 401)
  }

  console.log(`[Worker] WebSocket upgrade for userId: ${userId}`)

  // Get or create Durable Object for this user
  const doId = c.env.USER_SESSIONS.idFromName(userId)
  const stub = c.env.USER_SESSIONS.get(doId)

  // Pass verified userId via trusted internal header (overwriting any client-supplied value)
  const upgradeHeaders = new Headers(c.req.raw.headers)
  upgradeHeaders.delete('Authorization')
  upgradeHeaders.set(INTERNAL_USER_ID_HEADER, userId)

  const upgradeRequest = new Request(c.req.url, {
    method: c.req.method,
    headers: upgradeHeaders,
  })

  return stub.fetch(upgradeRequest)
})

// Export the Hono app as the default fetch handler
export default app
