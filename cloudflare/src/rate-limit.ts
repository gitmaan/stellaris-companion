/**
 * Lightweight Worker-side rate limiter with optional Cloudflare RateLimit binding support.
 *
 * Uses a bounded in-memory sliding/fixed-window counter per Worker isolate so rate limits
 * are always enforced without requiring account-specific wrangler.toml unsafe bindings,
 * while optionally delegating to a configured Cloudflare RateLimit binding if present.
 */

export interface RateLimitResult {
  allowed: boolean
  remaining: number
  retryAfterSeconds: number
}

interface RateLimitBucket {
  count: number
  resetAt: number
}

export interface RateLimiterOptions {
  windowMs: number
  maxRequests: number
  maxEntries?: number
}

export class InMemoryRateLimiter {
  private readonly windowMs: number
  private readonly maxRequests: number
  private readonly maxEntries: number
  private readonly buckets: Map<string, RateLimitBucket> = new Map()

  constructor(options: RateLimiterOptions) {
    this.windowMs = options.windowMs
    this.maxRequests = options.maxRequests
    this.maxEntries = options.maxEntries ?? 10_000
  }

  check(key: string, nowMs: number = Date.now()): RateLimitResult {
    const existing = this.buckets.get(key)

    if (!existing || nowMs >= existing.resetAt) {
      if (this.buckets.size >= this.maxEntries) {
        this.prune(nowMs)
      }
      if (this.buckets.size >= this.maxEntries) {
        const oldestKey = this.buckets.keys().next().value
        if (oldestKey !== undefined) {
          this.buckets.delete(oldestKey)
        }
      }

      const resetAt = nowMs + this.windowMs
      this.buckets.set(key, { count: 1, resetAt })
      return {
        allowed: true,
        remaining: Math.max(0, this.maxRequests - 1),
        retryAfterSeconds: Math.max(1, Math.ceil(this.windowMs / 1000)),
      }
    }

    if (existing.count >= this.maxRequests) {
      return {
        allowed: false,
        remaining: 0,
        retryAfterSeconds: Math.max(1, Math.ceil((existing.resetAt - nowMs) / 1000)),
      }
    }

    existing.count += 1
    return {
      allowed: true,
      remaining: Math.max(0, this.maxRequests - existing.count),
      retryAfterSeconds: Math.max(1, Math.ceil((existing.resetAt - nowMs) / 1000)),
    }
  }

  private prune(nowMs: number): void {
    for (const [key, bucket] of this.buckets) {
      if (nowMs >= bucket.resetAt) {
        this.buckets.delete(key)
      }
    }
  }

  reset(): void {
    this.buckets.clear()
  }
}

/**
 * Extract best-effort client IP from Cloudflare/proxy headers.
 */
export function getClientIp(request: Request): string {
  const cfIp = request.headers.get('CF-Connecting-IP')?.trim()
  if (cfIp) {
    return cfIp
  }

  return 'unknown'
}

/**
 * Check rate limit using the Worker-side limiter and optional Cloudflare RateLimit binding.
 */
export async function checkRateLimit(
  limiter: InMemoryRateLimiter,
  key: string,
  binding?: RateLimit,
  nowMs: number = Date.now()
): Promise<RateLimitResult> {
  const localResult = limiter.check(key, nowMs)
  if (!localResult.allowed) {
    return localResult
  }

  if (binding) {
    const outcome = await binding.limit({ key })
    if (!outcome.success) {
      return {
        allowed: false,
        remaining: 0,
        retryAfterSeconds: localResult.retryAfterSeconds,
      }
    }
  }

  return localResult
}

/**
 * Build a standard HTTP 429 response with Retry-After header.
 */
export function createRateLimitResponse(retryAfterSeconds: number): Response {
  const retryAfter = Math.max(1, Math.ceil(retryAfterSeconds))
  return new Response(
    JSON.stringify({ error: 'Too many requests. Please try again later.' }),
    {
      status: 429,
      headers: {
        'Content-Type': 'application/json',
        'Retry-After': String(retryAfter),
      },
    }
  )
}
