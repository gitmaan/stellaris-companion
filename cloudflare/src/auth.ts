/**
 * Authentication and Token Management
 *
 * Handles:
 * - Discord access token validation via Discord API
 * - Relay token minting (short-lived JWT for WebSocket auth)
 * - Relay token verification
 *
 * DISC-005: Relay token minted by Worker after validating Discord access_token via /oauth2/@me
 */

/**
 * Discord user object (partial - only fields we need)
 */
export interface DiscordUser {
  id: string
  username: string
  discriminator: string
  avatar: string | null
}

/**
 * Relay token payload
 */
export interface RelayTokenPayload {
  userId: string
  username: string
  exp: number // Expiration timestamp (seconds since epoch)
  iat: number // Issued at timestamp (seconds since epoch)
}

/**
 * Result of Discord token validation
 */
export interface ValidationResult {
  success: boolean
  user?: DiscordUser
  error?: string
  transient?: boolean
  statusCode?: number
  retryAfterSeconds?: number
}

const DISCORD_AUTH_TIMEOUT_MS = 10_000

/**
 * Relay token expiration time (1 hour in seconds)
 * Electron can refresh by calling /relay/session again with a valid Discord token
 */
const RELAY_TOKEN_EXPIRY_SECONDS = 60 * 60 // 1 hour

/**
 * Validate a Discord access token by calling the Discord API
 *
 * Makes a request to /oauth2/@me to verify the token is valid, belongs to
 * this application when expectedAppId is provided, and extracts the user info.
 *
 * @param accessToken - Discord OAuth access token
 * @param expectedAppId - Expected Discord application ID (DISCORD_APP_ID)
 * @returns ValidationResult with user info on success, or error on failure
 */
export async function validateDiscordAccessToken(
  accessToken: string,
  expectedAppId?: string
): Promise<ValidationResult> {
  const controller = new AbortController()
  const timeout = setTimeout(() => controller.abort(), DISCORD_AUTH_TIMEOUT_MS)
  try {
    const response = await fetch('https://discord.com/api/v10/oauth2/@me', {
      headers: {
        Authorization: `Bearer ${accessToken}`,
      },
      signal: controller.signal,
    })

    if (!response.ok) {
      const transient = response.status === 429 || response.status === 408 || response.status >= 500
      const retryAfterRaw = response.headers.get('Retry-After')
      const retryAfterParsed = retryAfterRaw ? Number(retryAfterRaw) : NaN
      const retryAfterSeconds =
        Number.isFinite(retryAfterParsed) && retryAfterParsed > 0
          ? Math.ceil(retryAfterParsed)
          : undefined
      return {
        success: false,
        transient,
        statusCode: response.status,
        ...(retryAfterSeconds ? { retryAfterSeconds } : {}),
        error: transient
          ? 'Discord authentication service temporarily unavailable'
          : `Discord token rejected (${response.status})`,
      }
    }

    const data = (await response.json()) as {
      application?: { id?: string }
      user?: DiscordUser
    }

    if (expectedAppId && data.application?.id !== expectedAppId) {
      return {
        success: false,
        error: 'Discord token does not belong to this application',
      }
    }

    if (!data.user?.id) {
      return {
        success: false,
        error: 'Invalid Discord response: missing user ID',
      }
    }

    return {
      success: true,
      user: data.user,
    }
  } catch (error) {
    return {
      success: false,
      transient: true,
      error: `Failed to validate Discord token: ${error instanceof Error ? error.message : 'Unknown error'}`,
    }
  } finally {
    clearTimeout(timeout)
  }
}

const BASE64URL_SEGMENT_REGEX = /^[A-Za-z0-9_-]+$/
const HMAC_SHA256_SIGNATURE_BYTES = 32

/**
 * Encode raw bytes to base64url (URL-safe base64 without padding)
 */
function base64urlEncodeBytes(bytes: Uint8Array): string {
  let binary = ''
  for (let i = 0; i < bytes.length; i++) {
    binary += String.fromCharCode(bytes[i])
  }
  const base64 = btoa(binary)
  return base64.replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '')
}

/**
 * Encode UTF-8 string to base64url (URL-safe base64 without padding)
 */
function base64urlEncode(data: string): string {
  return base64urlEncodeBytes(new TextEncoder().encode(data))
}

/**
 * Decode base64url segment to raw bytes
 */
function base64urlDecodeToBytes(data: string): Uint8Array {
  let padded = data.replace(/-/g, '+').replace(/_/g, '/')
  const paddingNeeded = (4 - (padded.length % 4)) % 4
  padded += '='.repeat(paddingNeeded)
  const binary = atob(padded)
  const bytes = new Uint8Array(binary.length)
  for (let i = 0; i < binary.length; i++) {
    bytes[i] = binary.charCodeAt(i)
  }
  return bytes
}

/**
 * Decode base64url segment to UTF-8 string
 */
function base64urlDecode(data: string): string {
  return new TextDecoder().decode(base64urlDecodeToBytes(data))
}

/**
 * Create HMAC-SHA256 signature using Web Crypto API
 *
 * @param data - Data to sign
 * @param secret - Secret key for signing
 * @returns Base64url-encoded signature
 */
async function hmacSha256(data: string, secret: string): Promise<string> {
  const encoder = new TextEncoder()
  const keyData = encoder.encode(secret)
  const messageData = encoder.encode(data)

  const key = await crypto.subtle.importKey(
    'raw',
    keyData,
    { name: 'HMAC', hash: 'SHA-256' },
    false,
    ['sign']
  )

  const signature = await crypto.subtle.sign('HMAC', key, messageData)
  return base64urlEncodeBytes(new Uint8Array(signature))
}

/**
 * Verify an HMAC-SHA256 signature in constant time using Web Crypto API
 */
async function verifyHmacSha256(
  data: string,
  signatureBase64Url: string,
  secret: string
): Promise<boolean> {
  if (!secret || !BASE64URL_SEGMENT_REGEX.test(signatureBase64Url)) {
    return false
  }

  let signatureBytes: Uint8Array
  try {
    signatureBytes = base64urlDecodeToBytes(signatureBase64Url)
  } catch {
    return false
  }

  if (signatureBytes.byteLength !== HMAC_SHA256_SIGNATURE_BYTES) {
    return false
  }

  const encoder = new TextEncoder()
  const keyData = encoder.encode(secret)
  const messageData = encoder.encode(data)

  const key = await crypto.subtle.importKey(
    'raw',
    keyData,
    { name: 'HMAC', hash: 'SHA-256' },
    false,
    ['verify']
  )

  return crypto.subtle.verify('HMAC', key, signatureBytes, messageData)
}

/**
 * Mint a short-lived relay token for WebSocket authentication
 *
 * Creates a JWT-like token signed with HMAC-SHA256.
 * Format: header.payload.signature (base64url encoded)
 *
 * Token expires in 1 hour. Electron can refresh by calling /relay/session
 * again with a valid Discord access token.
 *
 * @param user - Validated Discord user
 * @param signingSecret - Secret for signing the token (RELAY_SIGNING_SECRET)
 * @returns Signed relay token
 */
export async function mintRelayToken(
  user: DiscordUser,
  signingSecret: string
): Promise<string> {
  const now = Math.floor(Date.now() / 1000)

  // Header (simplified JWT header)
  const header = {
    alg: 'HS256',
    typ: 'JWT',
  }

  // Payload
  const payload: RelayTokenPayload = {
    userId: user.id,
    username: user.username,
    iat: now,
    exp: now + RELAY_TOKEN_EXPIRY_SECONDS,
  }

  // Encode header and payload
  const encodedHeader = base64urlEncode(JSON.stringify(header))
  const encodedPayload = base64urlEncode(JSON.stringify(payload))

  // Create signature
  const dataToSign = `${encodedHeader}.${encodedPayload}`
  const signature = await hmacSha256(dataToSign, signingSecret)

  // Return complete token
  return `${dataToSign}.${signature}`
}

/**
 * Result of relay token verification
 */
export interface VerifyResult {
  valid: boolean
  payload?: RelayTokenPayload
  error?: string
}

/**
 * Verify a relay token and extract its payload
 *
 * Checks:
 * 1. Token has valid format (3 base64url parts)
 * 2. HMAC-SHA256 signature matches (constant-time crypto.subtle.verify)
 * 3. Header algorithm is explicitly HS256
 * 4. Payload has finite numeric exp and is not expired
 * 5. Payload has non-empty userId
 *
 * @param token - Relay token to verify
 * @param signingSecret - Secret used for signing (RELAY_SIGNING_SECRET)
 * @param nowSeconds - Optional current timestamp in seconds (for testing)
 * @returns VerifyResult with payload on success, or error on failure
 */
export async function verifyRelayToken(
  token: string,
  signingSecret: string,
  nowSeconds: number = Math.floor(Date.now() / 1000)
): Promise<VerifyResult> {
  try {
    if (!signingSecret) {
      return { valid: false, error: 'Missing signing secret' }
    }

    // Split token into parts
    const parts = token.split('.')
    if (parts.length !== 3) {
      return { valid: false, error: 'Invalid token format' }
    }

    const [encodedHeader, encodedPayload, signature] = parts
    if (
      !BASE64URL_SEGMENT_REGEX.test(encodedHeader) ||
      !BASE64URL_SEGMENT_REGEX.test(encodedPayload) ||
      !BASE64URL_SEGMENT_REGEX.test(signature)
    ) {
      return { valid: false, error: 'Invalid token format' }
    }

    // Verify signature in constant time before parsing untrusted JSON
    const dataToSign = `${encodedHeader}.${encodedPayload}`
    const signatureValid = await verifyHmacSha256(dataToSign, signature, signingSecret)
    if (!signatureValid) {
      return { valid: false, error: 'Invalid signature' }
    }

    // Parse and validate header algorithm explicitly
    let header: unknown
    try {
      header = JSON.parse(base64urlDecode(encodedHeader))
    } catch {
      return { valid: false, error: 'Invalid header format' }
    }

    if (
      typeof header !== 'object' ||
      header === null ||
      Array.isArray(header) ||
      (header as Record<string, unknown>).alg !== 'HS256'
    ) {
      return { valid: false, error: 'Unsupported token algorithm' }
    }

    const typ = (header as Record<string, unknown>).typ
    if (typ !== undefined && typ !== 'JWT') {
      return { valid: false, error: 'Unsupported token type' }
    }

    // Parse payload
    let parsedPayload: unknown
    try {
      parsedPayload = JSON.parse(base64urlDecode(encodedPayload))
    } catch {
      return { valid: false, error: 'Invalid payload format' }
    }

    if (
      typeof parsedPayload !== 'object' ||
      parsedPayload === null ||
      Array.isArray(parsedPayload)
    ) {
      return { valid: false, error: 'Invalid payload format' }
    }

    const rawPayload = parsedPayload as Record<string, unknown>

    // Require numeric expiration and check freshness
    if (typeof rawPayload.exp !== 'number' || !Number.isFinite(rawPayload.exp)) {
      return { valid: false, error: 'Missing or invalid token expiration' }
    }

    if (rawPayload.exp <= nowSeconds) {
      return { valid: false, error: 'Token expired' }
    }

    // Check required userId field
    if (typeof rawPayload.userId !== 'string' || rawPayload.userId.trim().length === 0) {
      return { valid: false, error: 'Missing userId in token' }
    }

    const payload: RelayTokenPayload = {
      userId: rawPayload.userId,
      username: typeof rawPayload.username === 'string' ? rawPayload.username : '',
      exp: rawPayload.exp,
      iat: typeof rawPayload.iat === 'number' && Number.isFinite(rawPayload.iat) ? rawPayload.iat : 0,
    }

    return { valid: true, payload }
  } catch (error) {
    return {
      valid: false,
      error: `Token verification failed: ${error instanceof Error ? error.message : 'Unknown error'}`,
    }
  }
}
