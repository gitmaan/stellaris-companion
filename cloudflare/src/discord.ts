/**
 * Discord Integration Utilities
 *
 * Handles Discord-specific functionality:
 * - Signature verification for incoming interactions
 * - Interaction response helpers
 * - Discord API types and constants
 */

import { verifyKey } from 'discord-interactions'

/**
 * Discord Interaction Types
 * @see https://discord.com/developers/docs/interactions/receiving-and-responding#interaction-object-interaction-type
 */
export const InteractionType = {
  PING: 1,
  APPLICATION_COMMAND: 2,
  MESSAGE_COMPONENT: 3,
  APPLICATION_COMMAND_AUTOCOMPLETE: 4,
  MODAL_SUBMIT: 5,
} as const

/**
 * Discord Interaction Response Types
 * @see https://discord.com/developers/docs/interactions/receiving-and-responding#interaction-response-object-interaction-callback-type
 */
export const InteractionResponseType = {
  PONG: 1,
  CHANNEL_MESSAGE_WITH_SOURCE: 4,
  DEFERRED_CHANNEL_MESSAGE_WITH_SOURCE: 5,
  DEFERRED_UPDATE_MESSAGE: 6,
  UPDATE_MESSAGE: 7,
  APPLICATION_COMMAND_AUTOCOMPLETE_RESULT: 8,
  MODAL: 9,
} as const

/**
 * Discord Message Flags
 * @see https://discord.com/developers/docs/resources/channel#message-object-message-flags
 */
export const MessageFlags = {
  SUPPRESS_EMBEDS: 4,
  EPHEMERAL: 64,
} as const

/**
 * Discord Interaction object (partial)
 */
export interface DiscordInteraction {
  id: string
  application_id: string
  type: number
  token: string
  data?: {
    id: string
    name: string
    options?: Array<{
      name: string
      type: number
      value: string | number | boolean
    }>
  }
  guild_id?: string
  channel_id?: string
  member?: {
    user: {
      id: string
      username: string
      discriminator: string
    }
  }
  user?: {
    id: string
    username: string
    discriminator: string
  }
}

/**
 * Maximum allowed drift (in seconds) for X-Signature-Timestamp replay protection
 */
export const SIGNATURE_TIMESTAMP_MAX_DRIFT_SECONDS = 300

/**
 * Discord message length limit and max webhook chunks per WebSocket response
 */
export const MAX_DISCORD_MESSAGE_LENGTH = 2000
export const MAX_DISCORD_CHUNKS = 5
export const MAX_INTERACTION_BODY_BYTES = 128 * 1024
const TRUNCATION_SUFFIX = '\n\n… (response truncated)'

/**
 * Strict character allowlist for Discord interaction tokens used in webhook URLs
 */
export const INTERACTION_TOKEN_REGEX = /^[A-Za-z0-9._-]+$/
const MAX_INTERACTION_TOKEN_LENGTH = 1024
const DISCORD_APP_ID_REGEX = /^[A-Za-z0-9_-]+$/

/**
 * Validate Discord interaction token format before using it in webhook URLs or storage keys
 */
export function isValidInteractionToken(token: unknown): token is string {
  return (
    typeof token === 'string' &&
    token.length > 0 &&
    token.length <= MAX_INTERACTION_TOKEN_LENGTH &&
    INTERACTION_TOKEN_REGEX.test(token) &&
    token !== '.' &&
    token !== '..'
  )
}

/**
 * Validate Discord application ID before interpolating into webhook URLs
 */
export function isValidAppId(appId: unknown): appId is string {
  return (
    typeof appId === 'string' &&
    appId.length > 0 &&
    appId.length <= 64 &&
    DISCORD_APP_ID_REGEX.test(appId)
  )
}

/**
 * Check whether a Discord X-Signature-Timestamp header is within the allowed freshness window
 */
export function isSignatureTimestampFresh(
  timestamp: string,
  nowMs: number = Date.now(),
  maxDriftSeconds: number = SIGNATURE_TIMESTAMP_MAX_DRIFT_SECONDS
): boolean {
  if (!/^\d+$/.test(timestamp)) {
    return false
  }
  const timestampSeconds = Number(timestamp)
  if (!Number.isSafeInteger(timestampSeconds)) {
    return false
  }
  const nowSeconds = Math.floor(nowMs / 1000)
  return Math.abs(nowSeconds - timestampSeconds) <= maxDriftSeconds
}

/**
 * Read a request body as UTF-8 text while enforcing a strict byte limit.
 * Returns null when the declared or streamed body size exceeds maxBytes.
 */
export async function readRequestTextWithinLimit(
  request: Request,
  maxBytes: number = MAX_INTERACTION_BODY_BYTES
): Promise<string | null> {
  const contentLengthHeader = request.headers.get('Content-Length')
  if (contentLengthHeader !== null) {
    const declaredLength = Number(contentLengthHeader)
    if (Number.isFinite(declaredLength) && declaredLength > maxBytes) {
      return null
    }
  }

  if (!request.body) {
    const bodyText = await request.text()
    const bodyBytes = new TextEncoder().encode(bodyText).byteLength
    return bodyBytes > maxBytes ? null : bodyText
  }

  const reader = request.body.getReader()
  const chunks: Uint8Array[] = []
  let totalBytes = 0

  try {
    while (true) {
      const { done, value } = await reader.read()
      if (done) {
        break
      }
      if (!value) {
        continue
      }
      totalBytes += value.byteLength
      if (totalBytes > maxBytes) {
        await reader.cancel().catch(() => {})
        return null
      }
      chunks.push(value)
    }
  } finally {
    reader.releaseLock()
  }

  const combined = new Uint8Array(totalBytes)
  let offset = 0
  for (const chunk of chunks) {
    combined.set(chunk, offset)
    offset += chunk.byteLength
  }
  return new TextDecoder().decode(combined)
}

/**
 * Verify Discord signature headers against an already-read raw body string.
 */
export async function verifyDiscordSignatureWithBody(
  headers: Headers,
  body: string,
  publicKey: string,
  nowMs: number = Date.now()
): Promise<boolean> {
  const signature = headers.get('X-Signature-Ed25519')
  const timestamp = headers.get('X-Signature-Timestamp')

  if (!signature || !timestamp || !publicKey) {
    return false
  }

  if (!isSignatureTimestampFresh(timestamp, nowMs)) {
    return false
  }

  // Use discord-interactions library for Ed25519 verification
  try {
    return await verifyKey(body, signature, timestamp, publicKey)
  } catch {
    return false
  }
}

/**
 * Verify Discord request signature
 *
 * Discord sends two headers for verification:
 * - X-Signature-Ed25519: The signature
 * - X-Signature-Timestamp: The timestamp
 *
 * These must be verified against the request body using the application's public key,
 * and the timestamp must be within +/- 300 seconds to prevent replay attacks.
 *
 * @param request - The incoming request
 * @param publicKey - Discord application public key (from Developer Portal)
 * @param nowMs - Optional current timestamp in milliseconds (for testing)
 * @param maxBodyBytes - Maximum allowed body byte length before rejecting
 * @returns Promise<boolean> - True if signature and timestamp are valid
 */
export async function verifyDiscordSignature(
  request: Request,
  publicKey: string,
  nowMs: number = Date.now(),
  maxBodyBytes: number = MAX_INTERACTION_BODY_BYTES
): Promise<boolean> {
  const signature = request.headers.get('X-Signature-Ed25519')
  const timestamp = request.headers.get('X-Signature-Timestamp')

  if (!signature || !timestamp || !publicKey) {
    return false
  }

  if (!isSignatureTimestampFresh(timestamp, nowMs)) {
    return false
  }

  const body = await readRequestTextWithinLimit(request.clone(), maxBodyBytes)
  if (body === null) {
    return false
  }

  return verifyDiscordSignatureWithBody(request.headers, body, publicKey, nowMs)
}

/**
 * Create a deferred response for Discord interactions
 *
 * This immediately acknowledges the interaction, showing "Thinking..." in Discord.
 * The actual response must be sent later via webhook follow-up.
 *
 * @param ephemeral - If true, response is only visible to the user who triggered it
 * @returns Response - HTTP response with deferred message
 */
export function createDeferredResponse(ephemeral: boolean = true): Response {
  return new Response(
    JSON.stringify({
      type: InteractionResponseType.DEFERRED_CHANNEL_MESSAGE_WITH_SOURCE,
      data: ephemeral ? { flags: MessageFlags.EPHEMERAL } : undefined,
    }),
    {
      headers: { 'Content-Type': 'application/json' },
    }
  )
}

/**
 * Create an immediate ephemeral message response for Discord interactions
 */
export function createEphemeralMessageResponse(content: string): Response {
  return new Response(
    JSON.stringify({
      type: InteractionResponseType.CHANNEL_MESSAGE_WITH_SOURCE,
      data: {
        content,
        flags: MessageFlags.EPHEMERAL,
      },
    }),
    {
      headers: { 'Content-Type': 'application/json' },
    }
  )
}

/**
 * Create a PONG response for Discord PING verification
 *
 * Discord sends a PING interaction when the Interactions Endpoint URL is configured.
 * We must respond with a PONG to verify the endpoint.
 *
 * @returns Response - HTTP response with PONG
 */
export function createPongResponse(): Response {
  return new Response(
    JSON.stringify({ type: InteractionResponseType.PONG }),
    {
      headers: { 'Content-Type': 'application/json' },
    }
  )
}

/**
 * Create an error response for invalid signature
 *
 * @returns Response - 401 Unauthorized response
 */
export function createUnauthorizedResponse(): Response {
  return new Response('Invalid request signature', { status: 401 })
}

/**
 * Create a new follow-up message (for additional chunks)
 *
 * Unlike editInteractionResponse which edits the original deferred message,
 * this creates a NEW message in the channel. Use for sending additional chunks
 * when a response exceeds Discord's 2000 character limit.
 *
 * @param appId - Discord application ID
 * @param interactionToken - Token from the original interaction
 * @param content - Message content to send
 * @param ephemeral - If true, message is only visible to the user
 */
export const DISCORD_WEBHOOK_TIMEOUT_MS = 15_000

async function fetchWithTimeout(
  url: string,
  init: RequestInit,
  timeoutMs: number = DISCORD_WEBHOOK_TIMEOUT_MS
): Promise<Response> {
  const controller = new AbortController()
  const timeout = setTimeout(() => controller.abort(), timeoutMs)
  try {
    return await fetch(url, { ...init, signal: controller.signal })
  } finally {
    clearTimeout(timeout)
  }
}

export async function createFollowUpMessage(
  appId: string,
  interactionToken: string,
  content: string,
  ephemeral: boolean = true,
  timeoutMs: number = DISCORD_WEBHOOK_TIMEOUT_MS
): Promise<Response> {
  if (!isValidAppId(appId) || !isValidInteractionToken(interactionToken)) {
    throw new Error('Invalid Discord webhook parameters')
  }

  const url = `https://discord.com/api/v10/webhooks/${appId}/${interactionToken}`

  return fetchWithTimeout(
    url,
    {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
      },
      body: JSON.stringify({
        content,
        flags: ephemeral ? MessageFlags.EPHEMERAL : MessageFlags.SUPPRESS_EMBEDS,
        allowed_mentions: { parse: [] },
      }),
    },
    timeoutMs
  )
}

/**
 * Edit the original interaction response
 *
 * DISC-006: Use interaction token for follow-up via webhook
 * PATCH /webhooks/{app_id}/{token}/messages/@original
 *
 * @param appId - Discord application ID
 * @param interactionToken - Token from the original interaction
 * @param content - New message content
 * @param ephemeral - If true, message is only visible to the user
 * @returns Promise<Response> - The fetch response
 */
export async function editInteractionResponse(
  appId: string,
  interactionToken: string,
  content: string,
  ephemeral: boolean = true,
  timeoutMs: number = DISCORD_WEBHOOK_TIMEOUT_MS
): Promise<Response> {
  if (!isValidAppId(appId) || !isValidInteractionToken(interactionToken)) {
    throw new Error('Invalid Discord webhook parameters')
  }

  const url = `https://discord.com/api/v10/webhooks/${appId}/${interactionToken}/messages/@original`

  return fetchWithTimeout(
    url,
    {
      method: 'PATCH',
      headers: {
        'Content-Type': 'application/json',
      },
      body: JSON.stringify({
        content,
        flags: ephemeral ? MessageFlags.EPHEMERAL : MessageFlags.SUPPRESS_EMBEDS,
        allowed_mentions: { parse: [] },
      }),
    },
    timeoutMs
  )
}

/** Whether cutting here would leave half of an emoji, which Discord cannot show. */
function splitsEmoji(text: string, index: number): boolean {
  return /[\uD800-\uDBFF]/.test(text.charAt(index - 1)) && /[\uDC00-\uDFFF]/.test(text.charAt(index))
}

/**
 * Split a long response into multiple chunks for Discord's 2000 character limit,
 * capping the total number of outgoing webhook chunks.
 *
 * @param text - The full response text
 * @param maxLength - Maximum length per chunk (default 2000 for Discord)
 * @param maxChunks - Maximum number of chunks to emit (default 5)
 * @returns Array of text chunks, each <= maxLength
 */
export function splitResponse(
  text: string,
  maxLength: number = MAX_DISCORD_MESSAGE_LENGTH,
  maxChunks: number = MAX_DISCORD_CHUNKS
): string[] {
  if (maxLength <= 0 || maxChunks <= 0) {
    return []
  }

  if (text.length <= maxLength) {
    return [text]
  }

  const chunks: string[] = []
  let remaining = text.trim()
  let truncated = false

  while (remaining.length > 0) {
    if (chunks.length >= maxChunks) {
      truncated = true
      break
    }

    if (remaining.length <= maxLength) {
      chunks.push(remaining)
      remaining = ''
      break
    }

    // Try to split on paragraph boundary
    let splitIndex = remaining.lastIndexOf('\n\n', maxLength)

    // Try sentence boundary if no paragraph.
    // Search up to maxLength - 1 so adding +1 to include '.' never exceeds maxLength.
    if (splitIndex <= 0 && maxLength > 1) {
      splitIndex = remaining.lastIndexOf('. ', maxLength - 1)
      if (splitIndex > 0) splitIndex += 1 // Include the period
    }

    // Try word boundary if no sentence
    if (splitIndex <= 0) {
      splitIndex = remaining.lastIndexOf(' ', maxLength)
    }

    // Fall back to hard split
    if (splitIndex <= 0) {
      splitIndex = maxLength
      if (splitIndex > 1 && splitsEmoji(remaining, splitIndex)) splitIndex -= 1
    }

    const chunk = remaining.slice(0, splitIndex).trim()
    if (chunk.length > 0) {
      chunks.push(chunk)
    }
    remaining = remaining.slice(splitIndex).trim()
  }

  if (truncated && chunks.length > 0) {
    const lastIdx = chunks.length - 1
    if (maxLength > TRUNCATION_SUFFIX.length) {
      const maxBaseLength = maxLength - TRUNCATION_SUFFIX.length
      const base =
        chunks[lastIdx].length <= maxBaseLength
          ? chunks[lastIdx]
          : chunks[lastIdx]
              .slice(0, splitsEmoji(chunks[lastIdx], maxBaseLength) ? maxBaseLength - 1 : maxBaseLength)
              .trimEnd()
      chunks[lastIdx] = `${base}${TRUNCATION_SUFFIX}`
    } else {
      chunks[lastIdx] = chunks[lastIdx].slice(0, maxLength)
    }
  }

  return chunks
}

/**
 * Get the user ID from a Discord interaction
 *
 * In guild context, user is nested under member.user
 * In DM context, user is directly on the interaction
 *
 * @param interaction - Discord interaction object
 * @returns User ID or undefined
 */
export function getUserId(interaction: DiscordInteraction): string | undefined {
  return interaction.member?.user?.id ?? interaction.user?.id
}

/**
 * Get the question text from a /ask command
 *
 * Extracts the value of the "question" option from the slash command.
 *
 * @param interaction - Discord interaction object
 * @returns Question text or undefined
 */
export function getQuestionFromAskCommand(
  interaction: DiscordInteraction
): string | undefined {
  const options = interaction.data?.options
  if (!options) return undefined

  const questionOption = options.find((opt) => opt.name === 'question')
  return typeof questionOption?.value === 'string' ? questionOption.value : undefined
}

/**
 * Check whether the optional "public" boolean flag was set to true on /ask.
 * Defaults to false (ephemeral/private reply) when omitted or non-boolean.
 */
export function getPublicFromAskCommand(
  interaction: DiscordInteraction
): boolean {
  const options = interaction.data?.options
  if (!options) return false

  const publicOption = options.find((opt) => opt.name === 'public')
  return publicOption?.value === true
}
