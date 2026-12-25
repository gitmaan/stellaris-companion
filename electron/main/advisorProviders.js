const net = require('node:net')
const { modelCatalog, selectionFamily, stableFamilyModels } = require('./modelCatalog')
const { normalizeModelRoutingMode } = require('./settingsStore')

const ADVISOR_PROVIDER_VALUES = ['gemini', 'chatgpt', 'ollama', 'lm_studio', 'openrouter', 'deepseek', 'custom']
const DEFAULT_ADVISOR_PROVIDER = 'gemini'

const ADVISOR_PROVIDER_PRESETS = {
  ollama: {
    label: 'Ollama',
    baseUrl: 'http://127.0.0.1:11434/v1',
    requiresApiKey: false,
    allowBaseUrlOverride: true,
  },
  lm_studio: {
    label: 'LM Studio',
    baseUrl: 'http://127.0.0.1:1234/v1',
    requiresApiKey: false,
    allowBaseUrlOverride: true,
  },
  openrouter: {
    label: 'OpenRouter',
    baseUrl: 'https://openrouter.ai/api/v1',
    requiresApiKey: true,
    allowBaseUrlOverride: false,
  },
  deepseek: {
    label: 'DeepSeek',
    baseUrl: modelCatalog.deepseek?.baseUrl || 'https://api.deepseek.com',
    requiresApiKey: true,
    allowBaseUrlOverride: false,
  },
}

function normalizeAdvisorProvider(rawValue) {
  if (typeof rawValue !== 'string') return DEFAULT_ADVISOR_PROVIDER
  const normalized = rawValue.trim().toLowerCase().replace(/[ -]/g, '_')
  const aliases = {
    lmstudio: 'lm_studio',
    open_router: 'openrouter',
    deep_seek: 'deepseek',
    openai_compatible: 'custom',
  }
  const resolved = aliases[normalized] || normalized
  return ADVISOR_PROVIDER_VALUES.includes(resolved) ? resolved : DEFAULT_ADVISOR_PROVIDER
}

function normalizeProviderBaseUrl(rawValue) {
  const value = String(rawValue || '').trim().replace(/\/+$/, '')
  if (!value) return ''

  let parsed
  try {
    parsed = new URL(value)
  } catch {
    throw new Error('Enter a valid HTTP or HTTPS provider URL.')
  }
  if (!['http:', 'https:'].includes(parsed.protocol)) {
    throw new Error('Provider URL must use HTTP or HTTPS.')
  }
  if (parsed.username || parsed.password) {
    throw new Error('Enter API credentials separately from the provider URL.')
  }
  if (parsed.protocol === 'http:' && !isLocalOrPrivateHost(parsed.hostname)) {
    throw new Error(
      'Public provider URLs must use HTTPS. HTTP is allowed only for local or private-network model servers.',
    )
  }

  for (const suffix of ['/chat/completions', '/models']) {
    if (value.endsWith(suffix)) {
      return value.slice(0, -suffix.length).replace(/\/+$/, '')
    }
  }
  return value
}

function isLocalOrPrivateHost(rawHostname) {
  const hostname = String(rawHostname || '')
    .trim()
    .toLowerCase()
    .replace(/^\[|\]$/g, '')
    .replace(/\.$/, '')
  if (!hostname) return false
  if (
    hostname === 'localhost'
    || hostname.endsWith('.localhost')
    || hostname.endsWith('.local')
    || hostname === 'host.docker.internal'
  ) {
    return true
  }

  const address = hostname.split('%', 1)[0]
  if (net.isIPv4(address)) {
    const octets = address.split('.').map(Number)
    return octets[0] === 0
      || octets[0] === 10
      || octets[0] === 127
      || (octets[0] === 169 && octets[1] === 254)
      || (octets[0] === 172 && octets[1] >= 16 && octets[1] <= 31)
      || (octets[0] === 192 && octets[1] === 168)
  }
  if (net.isIPv6(address)) {
    if (address === '::' || address === '::1') return true
    if (address.startsWith('::ffff:')) {
      return isLocalOrPrivateHost(address.slice('::ffff:'.length))
    }
    const firstGroup = Number.parseInt(address.split(':', 1)[0], 16)
    return (firstGroup >= 0xfc00 && firstGroup <= 0xfdff)
      || (firstGroup >= 0xfe80 && firstGroup <= 0xfebf)
  }
  return false
}

function isFixedPresetProvider(provider) {
  const selected = normalizeAdvisorProvider(provider)
  if (selected === 'chatgpt' || selected === 'gemini') return true
  return ADVISOR_PROVIDER_PRESETS[selected]?.allowBaseUrlOverride === false
}

function getProviderUrlOrigin(rawUrl) {
  try {
    const normalized = normalizeProviderBaseUrl(rawUrl)
    if (!normalized) return ''
    return new URL(normalized).origin
  } catch {
    return ''
  }
}

function getAdvisorProviderBaseUrl(provider, override = '') {
  const selected = normalizeAdvisorProvider(provider)
  if (selected === 'chatgpt' || selected === 'gemini') return ''
  const preset = ADVISOR_PROVIDER_PRESETS[selected]
  if (preset && preset.allowBaseUrlOverride === false) {
    return preset.baseUrl
  }
  const normalizedOverride = normalizeProviderBaseUrl(override)
  if (normalizedOverride) return normalizedOverride
  return preset?.baseUrl || ''
}

const BINDABLE_KEY_PROVIDERS = new Set(['custom', 'ollama', 'lm_studio'])

function safeProviderOrigin(provider, rawUrl) {
  try {
    return getProviderUrlOrigin(getAdvisorProviderBaseUrl(provider, rawUrl))
  } catch {
    return ''
  }
}

function serializeBoundCustomApiKey(apiKey, origin, provider = 'custom') {
  const trimmed = String(apiKey || '').trim()
  const normalizedOrigin = getProviderUrlOrigin(origin)
  const normalizedProvider = normalizeAdvisorProvider(provider)
  if (!trimmed || !normalizedOrigin || !BINDABLE_KEY_PROVIDERS.has(normalizedProvider)) return ''
  return JSON.stringify({
    v: 1,
    apiKey: trimmed,
    origin: normalizedOrigin,
    provider: normalizedProvider,
  })
}

function parseStoredCustomApiKey(rawSecret) {
  const raw = typeof rawSecret === 'string' ? rawSecret.trim() : ''
  if (!raw) {
    return { state: 'empty', apiKey: '', origin: '', provider: '' }
  }
  try {
    const parsed = JSON.parse(raw)
    if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
      const apiKey = typeof parsed.apiKey === 'string' ? parsed.apiKey.trim() : ''
      const origin = typeof parsed.origin === 'string' ? getProviderUrlOrigin(parsed.origin) : ''
      const rawProvider = typeof parsed.provider === 'string'
        ? normalizeAdvisorProvider(parsed.provider)
        : 'custom'
      const provider = BINDABLE_KEY_PROVIDERS.has(rawProvider) ? rawProvider : 'custom'
      if (apiKey && origin) {
        return { state: 'bound', apiKey, origin, provider }
      }
      if (apiKey || parsed.origin) {
        return { state: 'legacy_unbound', apiKey: '', origin: '', provider: '' }
      }
    }
  } catch {
    // Plain-string legacy secrets require explicit re-entry to bind to an origin atomically.
  }
  return { state: 'legacy_unbound', apiKey: '', origin: '', provider: '' }
}

function resolveBoundCustomApiKey({
  provider,
  targetBaseUrl,
  storedApiKey,
}) {
  const normalizedProvider = normalizeAdvisorProvider(provider)
  if (!BINDABLE_KEY_PROVIDERS.has(normalizedProvider) || !storedApiKey) return ''
  const targetOrigin = safeProviderOrigin(normalizedProvider, targetBaseUrl)
  if (!targetOrigin) return ''
  const parsed = parseStoredCustomApiKey(storedApiKey)
  if (
    parsed.state !== 'bound'
    || parsed.origin !== targetOrigin
    || parsed.provider !== normalizedProvider
  ) {
    return ''
  }
  return parsed.apiKey
}

function computeCustomApiKeyUpdate({
  settings = {},
  prevProvider = DEFAULT_ADVISOR_PROVIDER,
  prevBaseUrl = '',
}) {
  const rawKey = settings.customProviderApiKey
  if (typeof rawKey !== 'string' || rawKey.includes('...')) return { action: 'keep' }
  const trimmed = rawKey.trim()
  // Explicit removal addresses the single saved secret even when its server
  // no longer exists. A blank field in a larger form is never a deletion.
  if (!trimmed) return { action: Object.keys(settings).length === 1 ? 'clear' : 'keep' }

  const normalizedPrevProvider = normalizeAdvisorProvider(prevProvider)
  const nextProvider = settings.advisorProvider !== undefined
    ? normalizeAdvisorProvider(settings.advisorProvider)
    : normalizedPrevProvider
  const nextBaseUrl = settings.advisorBaseUrl !== undefined
    ? (isFixedPresetProvider(nextProvider) ? '' : normalizeProviderBaseUrl(settings.advisorBaseUrl))
    : String(prevBaseUrl || '')
  const nextOrigin = BINDABLE_KEY_PROVIDERS.has(nextProvider)
    ? safeProviderOrigin(nextProvider, nextBaseUrl)
    : ''
  if (!BINDABLE_KEY_PROVIDERS.has(nextProvider)) return { action: 'keep' }
  if (!nextOrigin) throw new Error('A valid server address is required to save this API key.')
  return { action: 'set', apiKey: trimmed, origin: nextOrigin, provider: nextProvider }
}

function isOfficialDeepSeek(selected, resolvedBaseUrl) {
  if (selected === 'deepseek') return true
  if (selected !== 'custom') return false
  const officialUrls = Array.isArray(modelCatalog.deepseek?.officialBaseUrls)
    ? modelCatalog.deepseek.officialBaseUrls
    : [ADVISOR_PROVIDER_PRESETS.deepseek.baseUrl]
  return officialUrls.includes(resolvedBaseUrl)
}

function getAdvisorProviderLabel(provider) {
  const selected = normalizeAdvisorProvider(provider)
  if (selected === 'gemini') return 'Gemini'
  if (selected === 'chatgpt') return 'ChatGPT'
  if (selected === 'custom') return 'Custom provider'
  return ADVISOR_PROVIDER_PRESETS[selected]?.label || 'Provider'
}

function buildProviderHeaders(selected, apiKey, { contentType = false } = {}) {
  const headers = contentType
    ? { Accept: 'application/json', 'Content-Type': 'application/json' }
    : { Accept: 'application/json' }
  if (apiKey) headers.Authorization = `Bearer ${apiKey}`
  if (selected === 'openrouter') {
    headers['HTTP-Referer'] = 'https://github.com/gitmaan/stellaris-companion'
    headers['X-OpenRouter-Title'] = 'Stellaris Companion'
  }
  return headers
}

function redactProviderMessage(rawMessage, apiKey) {
  let message = String(rawMessage)
  const candidates = [...new Set([String(apiKey || ''), String(apiKey || '').trim()])]
    .filter(Boolean)
    .sort((left, right) => right.length - left.length)
  for (const candidate of candidates) {
    message = message.split(candidate).join('[redacted]')
  }
  return message.slice(0, 300)
}

function providerErrorCode(status, message = '') {
  const normalized = String(message).toLowerCase().replace(/_/g, ' ')
  if (/context|token limit|too many tokens/.test(normalized)) return 'PROVIDER_CONTEXT_LIMIT'
  if (status === 402 || /billing|insufficient credits|no available credits/.test(normalized)) return 'PROVIDER_BILLING_FAILED'
  if ([401, 403].includes(status) || /api key.*(invalid|not valid)|invalid api key/.test(normalized)) return 'PROVIDER_AUTH_FAILED'
  if (status === 404 || /model.*not found/.test(normalized)) return 'PROVIDER_MODEL_NOT_FOUND'
  if (status === 429) return 'PROVIDER_RATE_LIMITED'
  if ([408, 504].includes(status)) return 'PROVIDER_TIMEOUT'
  if (status >= 500) return 'PROVIDER_UNAVAILABLE'
  return 'PROVIDER_REQUEST_FAILED'
}

function providerFailure(selected, response, payload, apiKey) {
  const error = providerHttpError(selected, response, payload, apiKey)
  return { ok: false, error, errorCode: providerErrorCode(response.status, error), status: response.status }
}

function providerHttpError(selected, response, payload, apiKey) {
  const providerMessage = payload?.error?.message || payload?.error || payload?.detail
  const suffix = providerMessage ? `: ${redactProviderMessage(providerMessage, apiKey)}` : ''
  return `${getAdvisorProviderLabel(selected)} returned HTTP ${response.status}${suffix}`
}

async function readJsonResponse(response) {
  const rawBody = await response.text()
  try {
    return rawBody ? JSON.parse(rawBody) : null
  } catch {
    return null
  }
}

function catalogPrice(value) {
  if (typeof value !== 'number' && (typeof value !== 'string' || !value.trim())) return undefined
  const price = Number(value)
  return Number.isFinite(price) && price >= 0 ? price : undefined
}

function selectGeminiRouteModels(entries, modelRoutingMode) {
  const routingMode = normalizeModelRoutingMode(modelRoutingMode)
  const flash = stableFamilyModels(entries, 'gemini', 'gemini-flash')
    .slice(0, 1)
    .map(entry => entry.id)
  const lite = stableFamilyModels(entries, 'gemini', 'gemini-flash-lite')
    .slice(0, 2)
    .map(entry => entry.id)
  // Match backend routing: use Hydrogen only when neither Flash nor Flash-Lite is available.
  if (!flash.length && !lite.length) {
    const hydrogen = stableFamilyModels(entries, 'gemini', 'gemini-hydrogen')
      .slice(0, 1)
      .map(entry => entry.id)
    return { routingMode, candidates: hydrogen, alternateRoutingMode: undefined }
  }
  const candidates = routingMode === 'conserve' ? lite : [...flash, ...lite]
  const alternateRoutingMode = !candidates.length && routingMode === 'conserve' && flash.length
    ? 'quality_first'
    : undefined
  return { routingMode, candidates, alternateRoutingMode }
}

async function discoverAdvisorModels({
  provider,
  baseUrl,
  apiKey,
  modelRoutingMode,
  timeoutMs = 10_000,
  fetchImpl = globalThis.fetch,
}) {
  const selected = normalizeAdvisorProvider(provider)
  if (selected === 'gemini') {
    // Authenticate with the model catalog without generating paid content.
    // https://ai.google.dev/api/models#method:-models.list
    if (!String(apiKey || '').trim()) return { ok: false, error: 'Gemini requires an API key.' }
    const controller = new AbortController()
    const timer = setTimeout(() => controller.abort(), timeoutMs)
    try {
      const response = await fetchImpl('https://generativelanguage.googleapis.com/v1beta/models?pageSize=1000', {
        headers: { Accept: 'application/json', 'x-goog-api-key': apiKey.trim() },
        signal: controller.signal, redirect: 'error',
      })
      const payload = await readJsonResponse(response)
      if (!response.ok) return providerFailure(selected, response, payload, apiKey)
      if (!Array.isArray(payload?.models)) return { ok: false, error: 'Gemini returned an invalid model catalog.' }
      const models = payload.models.filter(entry => typeof entry?.name === 'string' && Array.isArray(entry.supportedGenerationMethods) && entry.supportedGenerationMethods.includes('generateContent'))
        .map(entry => ({ id: String(entry.name).replace(/^models\//, ''), name: entry.displayName || entry.name, contextLength: entry.inputTokenLimit }))
      if (!models.length) return { ok: false, error: 'No Gemini text models are available for this key.' }
      const route = selectGeminiRouteModels(payload.models, modelRoutingMode)
      return {
        ok: true,
        models,
        baseUrl: '',
        provider: selected,
        routingMode: route.routingMode,
        candidates: route.candidates,
        suggestedModel: route.candidates[0],
        ...(route.alternateRoutingMode ? { alternateRoutingMode: route.alternateRoutingMode } : {}),
      }
    } catch (error) {
      return {
        ok: false,
        errorCode: error?.name === 'AbortError' ? 'PROVIDER_TIMEOUT' : 'PROVIDER_UNAVAILABLE',
        error: 'Could not connect to Gemini. Check your API key and connection.',
      }
    } finally { clearTimeout(timer) }
  }
  if (typeof fetchImpl !== 'function') {
    return { ok: false, error: 'Model discovery is unavailable in this build.' }
  }

  let resolvedBaseUrl
  try {
    resolvedBaseUrl = getAdvisorProviderBaseUrl(selected, baseUrl)
  } catch (error) {
    return { ok: false, errorCode: 'PROVIDER_INVALID_URL', error: error instanceof Error ? error.message : 'Invalid provider URL.' }
  }
  if (!resolvedBaseUrl) {
    return { ok: false, error: 'Enter the provider URL before checking the connection.' }
  }
  if (ADVISOR_PROVIDER_PRESETS[selected]?.requiresApiKey && !String(apiKey || '').trim()) {
    return { ok: false, error: `${getAdvisorProviderLabel(selected)} requires an API key.`, errorCode: 'PROVIDER_AUTH_FAILED' }
  }

  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), timeoutMs)
  const headers = buildProviderHeaders(selected, apiKey)
  const modelsUrl = selected === 'openrouter'
    ? `${resolvedBaseUrl}/models?sort=top-weekly`
    : `${resolvedBaseUrl}/models`

  try {
    const response = await fetchImpl(modelsUrl, {
      method: 'GET',
      headers,
      signal: controller.signal,
      redirect: 'error',
    })
    const payload = await readJsonResponse(response)

    if (!response.ok) {
      return providerFailure(selected, response, payload, apiKey)
    }

    if (!Array.isArray(payload?.data) && !Array.isArray(payload?.models)) {
      return {
        ok: false,
        error: `${getAdvisorProviderLabel(selected)} returned an invalid model catalog.`,
        errorCode: 'PROVIDER_INVALID_RESPONSE',
      }
    }
    const entries = Array.isArray(payload?.data)
      ? payload.data
      : Array.isArray(payload?.models)
        ? payload.models
        : []
    const seen = new Set()
    const models = []
    for (const entry of entries) {
      const id = typeof entry === 'string'
        ? entry.trim()
        : String(entry?.id || entry?.name || entry?.model || '').trim()
      if (!id || seen.has(id)) continue
      const outputModalities = Array.isArray(entry?.architecture?.output_modalities)
        ? entry.architecture.output_modalities.map(String)
        : []
      if (id.endsWith(':batch') || (outputModalities.length && !outputModalities.includes('text'))) {
        continue
      }
      seen.add(id)
      const contextLength = Number(entry?.context_length || entry?.context_window || 0)
      const modelEntry = {
        id,
        name: String(entry?.name || entry?.display_name || id),
        contextLength: Number.isFinite(contextLength) && contextLength > 0 ? contextLength : undefined,
      }
      const inputPrice = catalogPrice(entry?.pricing?.prompt)
      const outputPrice = catalogPrice(entry?.pricing?.completion)
      // Optional fees may be absent or null. A stated nonzero or malformed
      // fee makes a token-only price misleading, even on a :free entry.
      const extraFees = ['request', 'internal_reasoning'].some(field =>
        entry?.pricing?.[field] != null && catalogPrice(entry.pricing[field]) !== 0)
      if (!extraFees && inputPrice !== undefined && outputPrice !== undefined) {
        modelEntry.pricing = { inputPerMillion: inputPrice * 1_000_000, outputPerMillion: outputPrice * 1_000_000 }
      }
      if (Array.isArray(entry?.supported_parameters)) {
        modelEntry.supportedParameters = entry.supported_parameters.map(String)
      }
      if (outputModalities.length) modelEntry.outputModalities = outputModalities
      models.push(modelEntry)
    }

    const latestChoices = []
    if (selected === 'openrouter') {
      for (const family of modelCatalog.openrouterRecommendations) {
        const current = stableFamilyModels(entries, selected, family)[0]
        const concrete = current && models.find(model => model.id === current.id)
        if (!concrete) continue
        latestChoices.push({
          ...concrete,
          id: modelCatalog.selectionPrefix + family,
          name: modelCatalog.families[family].name,
          recommended: true,
          updatePolicy: 'latest_stable',
          resolvedModel: concrete.id,
          resolvedName: concrete.name,
        })
      }
    }

    const openaiDefault = selected === 'custom' && resolvedBaseUrl === modelCatalog.openai.baseUrl
      ? models.find(model => model.id === modelCatalog.openai.defaultModel)
      : undefined
    if (openaiDefault) openaiDefault.recommended = true

    const deepseekDefault = isOfficialDeepSeek(selected, resolvedBaseUrl)
      ? models.find(model => model.id === modelCatalog.deepseek?.defaultModel)
      : undefined
    if (deepseekDefault) deepseekDefault.recommended = true

    return {
      ok: true,
      models: [...latestChoices, ...models],
      // A family choice resolves only to a concrete model observed in this catalog.
      suggestedModel: openaiDefault?.id || deepseekDefault?.id || latestChoices[0]?.id || (models.length === 1 ? models[0].id : undefined),
      baseUrl: resolvedBaseUrl,
      provider: selected,
    }
  } catch (error) {
    if (error?.name === 'AbortError') {
      return { ok: false, error: `${getAdvisorProviderLabel(selected)} did not respond in time.`, errorCode: 'PROVIDER_TIMEOUT' }
    }
    return {
      ok: false,
      error: `Could not connect to ${getAdvisorProviderLabel(selected)} at ${resolvedBaseUrl}.`,
      errorCode: 'PROVIDER_UNAVAILABLE',
    }
  } finally {
    clearTimeout(timer)
  }
}

async function testGeminiConnection({ apiKey, modelRoutingMode, timeoutMs, fetchImpl }) {
  if (!String(apiKey || '').trim()) {
    return { ok: false, errorCode: 'PROVIDER_AUTH_FAILED', error: 'Enter a Gemini API key.' }
  }
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), timeoutMs)
  try {
    const catalog = await discoverAdvisorModels({ provider: 'gemini', apiKey, modelRoutingMode, timeoutMs, fetchImpl })
    if (!catalog.ok) return catalog
    const candidates = Array.isArray(catalog.candidates) && catalog.candidates.length
      ? catalog.candidates
      : (catalog.suggestedModel ? [catalog.suggestedModel] : [])
    if (!candidates.length) {
      if (catalog.alternateRoutingMode === 'quality_first') {
        return {
          ok: false,
          errorCode: 'PROVIDER_MODEL_NOT_FOUND',
          error: 'Flash-Lite is unavailable for this Gemini key, but Flash is available. Switch Gemini model preference to Flash to use this key.',
          routingMode: catalog.routingMode,
          alternateRoutingMode: catalog.alternateRoutingMode,
        }
      }
      return {
        ok: false,
        errorCode: 'PROVIDER_MODEL_NOT_FOUND',
        error: 'No supported stable Gemini model is available.',
        routingMode: catalog.routingMode,
      }
    }
    let lastFailure = null
    for (let index = 0; index < candidates.length; index += 1) {
      const model = candidates[index]
      const response = await fetchImpl(`https://generativelanguage.googleapis.com/v1beta/models/${model}:generateContent`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'x-goog-api-key': apiKey.trim() },
        body: JSON.stringify({
          contents: [{ parts: [{ text: 'Return only a JSON object with status set to ok.' }] }],
          generationConfig: {
            responseMimeType: 'application/json',
            ...(model === 'gemini-4-hydrogen'
              ? { maxOutputTokens: 2048, thinkingConfig: { thinkingLevel: 'LOW' } }
              : { maxOutputTokens: 512 }),
          },
        }),
        signal: controller.signal,
        redirect: 'error',
      })
      const payload = await readJsonResponse(response)
      if (!response.ok) {
        lastFailure = { ...providerFailure('gemini', response, payload, apiKey), routingMode: catalog.routingMode }
        if (lastFailure.errorCode === 'PROVIDER_RATE_LIMITED' && index + 1 < candidates.length) {
          continue
        }
        return lastFailure
      }
      const answer = payload?.candidates?.[0]?.content?.parts?.filter(part => !part.thought).map(part => part.text || '').join('') || ''
      if (!answer.trim()) {
        return {
          ok: false,
          errorCode: 'PROVIDER_EMPTY_RESPONSE',
          error: 'Gemini returned no answer.',
          routingMode: catalog.routingMode,
        }
      }
      let chronicleReady = false
      try { chronicleReady = JSON.parse(answer).status === 'ok' } catch { /* Plain text can still serve Advisor. */ }
      return {
        ok: true,
        provider: 'gemini',
        model,
        advisorReady: true,
        chronicleReady,
        structuredOutput: chronicleReady,
        routingMode: catalog.routingMode,
      }
    }
    return lastFailure || {
      ok: false,
      errorCode: 'PROVIDER_MODEL_NOT_FOUND',
      error: 'No supported stable Gemini model is available.',
      routingMode: catalog.routingMode,
    }
  } catch (error) {
    return { ok: false, errorCode: error?.name === 'AbortError' ? 'PROVIDER_TIMEOUT' : 'PROVIDER_UNAVAILABLE', error: 'Could not complete the Gemini connection check.' }
  } finally {
    clearTimeout(timer)
  }
}

async function testAdvisorModel({
  provider,
  baseUrl,
  apiKey,
  model,
  modelRoutingMode,
  timeoutMs = 30_000,
  fetchImpl = globalThis.fetch,
}) {
  const selected = normalizeAdvisorProvider(provider)
  if (selected === 'gemini') {
    return testGeminiConnection({ apiKey, modelRoutingMode, timeoutMs, fetchImpl })
  }
  if (typeof fetchImpl !== 'function') {
    return { ok: false, error: 'Model testing is unavailable in this build.' }
  }

  let resolvedBaseUrl
  try {
    resolvedBaseUrl = getAdvisorProviderBaseUrl(selected, baseUrl)
  } catch (error) {
    return { ok: false, errorCode: 'PROVIDER_INVALID_URL', error: error instanceof Error ? error.message : 'Invalid provider URL.' }
  }
  if (!resolvedBaseUrl) {
    return { ok: false, error: 'Enter the provider URL before testing the model.' }
  }
  if (ADVISOR_PROVIDER_PRESETS[selected]?.requiresApiKey && !String(apiKey || '').trim()) {
    return { ok: false, error: `${getAdvisorProviderLabel(selected)} requires an API key.`, errorCode: 'PROVIDER_AUTH_FAILED' }
  }

  const selectedModel = String(model || '').trim()
  if (!selectedModel) {
    return { ok: false, error: 'Choose or enter a model before testing it.' }
  }

  let resolvedModel = selectedModel
  try {
    const family = selectionFamily(selectedModel, selected)
    if (family) {
      const catalog = await discoverAdvisorModels({ provider: selected, baseUrl: resolvedBaseUrl, apiKey, timeoutMs, fetchImpl })
      if (!catalog.ok) return catalog
      resolvedModel = catalog.models.find(item => item.id === selectedModel)?.resolvedModel
      if (!resolvedModel) return { ok: false, errorCode: 'PROVIDER_MODEL_NOT_FOUND', error: 'No stable model is available in the selected family.' }
    }
  } catch (error) {
    return { ok: false, errorCode: 'PROVIDER_MODEL_NOT_FOUND', error: error.message }
  }

  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), timeoutMs)
  const headers = buildProviderHeaders(selected, apiKey, { contentType: true })
  const responseSchema = {
    type: 'object',
    additionalProperties: false,
    properties: {
      status: { type: 'string', enum: ['ok'] },
    },
    required: ['status'],
  }
  const baseBody = {
    model: resolvedModel,
    messages: [
      {
        role: 'system',
        content: 'This is a private connection test. Return only JSON matching the requested schema.',
      },
      {
        role: 'user',
        content: [
          'Return exactly one JSON object with status set to ok. Do not add Markdown.',
          'The JSON must match this schema:',
          JSON.stringify(responseSchema),
        ].join('\n'),
      },
    ],
    max_tokens: 512,
    stream: false,
  }
  // Official OpenAI reasoning models share one reasoning/output budget. Keep local
  // and other compatible servers on their existing Chat Completions contract.
  const effort = selected === 'custom' && resolvedBaseUrl === modelCatalog.openai.baseUrl
    ? modelCatalog.openai.reasoningEffort[resolvedModel]?.advisor : undefined
  if (effort) {
    delete baseBody.max_tokens
    baseBody.max_completion_tokens = 2048
    baseBody.reasoning_effort = effort
  }
  const officialDeepSeek = isOfficialDeepSeek(selected, resolvedBaseUrl)
  if (officialDeepSeek) {
    baseBody.max_tokens = 2048
    const deepseekCatalog = modelCatalog.deepseek || {}
    // A model the catalog does not list yet gets the default effort: DeepSeek
    // otherwise thinks at high effort and can spend the probe's budget on it.
    const knownDeepSeekModel = Boolean(deepseekCatalog.reasoningEffort?.[resolvedModel])
      || Object.prototype.hasOwnProperty.call(deepseekCatalog.outputLimits || {}, resolvedModel)
    const deepseekProbeEffort = knownDeepSeekModel
      ? deepseekCatalog.reasoningEffort?.[resolvedModel]?.probe
      : deepseekCatalog.defaultReasoningEffort?.probe
    if (deepseekProbeEffort) {
      baseBody.reasoning_effort = deepseekProbeEffort
    }
  }
  const structuredBody = {
    ...baseBody,
    response_format: officialDeepSeek
      ? { type: 'json_object' }
      : {
          type: 'json_schema',
          json_schema: {
            name: 'stellaris_connection_test',
            strict: true,
            schema: responseSchema,
          },
        },
  }
  if (selected === 'openrouter') {
    structuredBody.provider = { require_parameters: true }
  }

  const send = async (body) => {
    const response = await fetchImpl(`${resolvedBaseUrl}/chat/completions`, {
      method: 'POST',
      headers,
      body: JSON.stringify(body),
      signal: controller.signal,
      redirect: 'error',
    })
    return { response, payload: await readJsonResponse(response) }
  }

  try {
    let structuredOutput = true
    let { response, payload } = await send(structuredBody)
    if (shouldRetryWithoutSchema(selected, response, payload)) {
      structuredOutput = false
      ;({ response, payload } = await send(baseBody))
    }
    if (!response.ok) {
      return providerFailure(selected, response, payload, apiKey)
    }

    const choice = payload?.choices?.[0]
    const finishReason = typeof choice?.finish_reason === 'string'
      ? choice.finish_reason.trim().toLowerCase()
      : ''
    const refusal = typeof choice?.message?.refusal === 'string'
      ? choice.message.refusal.trim()
      : ''
    const content = choice?.message?.content
    const text = typeof content === 'string'
      ? content
      : Array.isArray(content)
        ? content.map((part) => typeof part === 'string' ? part : part?.text || '').join('\n')
        : ''
    if (refusal || finishReason === 'content_filter') {
      return {
        ok: false,
        errorCode: 'PROVIDER_REQUEST_FAILED',
        error: refusal
          ? `${getAdvisorProviderLabel(selected)} refused the model test: ${redactProviderMessage(refusal, apiKey)}`
          : `${getAdvisorProviderLabel(selected)} blocked the model test response (${finishReason}).`,
      }
    }
    if (finishReason === 'insufficient_system_resource' || finishReason === 'aborted') {
      return {
        ok: false,
        errorCode: 'PROVIDER_UNAVAILABLE',
        error: `${getAdvisorProviderLabel(selected)} could not finish the model test right now (${finishReason}). Try again shortly.`,
      }
    }
    if (!text.trim()) return { ok: false, errorCode: 'PROVIDER_EMPTY_RESPONSE', error: 'The model returned no answer.' }
    if (finishReason === 'length') {
      return {
        ok: false,
        errorCode: 'PROVIDER_INVALID_RESPONSE',
        error: `${getAdvisorProviderLabel(selected)} returned an incomplete model test response (${finishReason}).`,
      }
    }
    const completeFinishReasons = new Set(['stop', 'end_turn', 'eos'])
    if (finishReason && !completeFinishReasons.has(finishReason)) {
      return {
        ok: false,
        errorCode: 'PROVIDER_REQUEST_FAILED',
        error: `${getAdvisorProviderLabel(selected)} returned an unsupported completion state (${finishReason}).`,
      }
    }
    const start = text.indexOf('{')
    const end = text.lastIndexOf('}')
    if (start < 0 || end < start) {
      return {
        ok: true,
        advisorReady: true,
        chronicleReady: false,
        provider: selected,
        model: String(payload?.model || selectedModel),
        baseUrl: resolvedBaseUrl,
        structuredOutput: false,
      }
    }

    let probe
    try {
      probe = JSON.parse(text.slice(start, end + 1))
    } catch {
      return {
        ok: true,
        advisorReady: true,
        chronicleReady: false,
        provider: selected,
        model: String(payload?.model || selectedModel),
        baseUrl: resolvedBaseUrl,
        structuredOutput: false,
      }
    }
    if (String(probe?.status || '').toLowerCase() !== 'ok') {
      return {
        ok: true,
        advisorReady: true,
        chronicleReady: false,
        provider: selected,
        model: String(payload?.model || selectedModel),
        baseUrl: resolvedBaseUrl,
        structuredOutput: false,
      }
    }

    return {
      ok: true,
      provider: selected,
      model: String(payload?.model || selectedModel),
      baseUrl: resolvedBaseUrl,
      advisorReady: true,
      chronicleReady: true,
      structuredOutput,
    }
  } catch (error) {
    if (error?.name === 'AbortError') {
      return {
        ok: false,
        error: `${getAdvisorProviderLabel(selected)} did not complete the model test in time.`,
        errorCode: 'PROVIDER_TIMEOUT',
      }
    }
    return {
      ok: false,
      error: `Could not connect to ${getAdvisorProviderLabel(selected)} at ${resolvedBaseUrl}.`,
      errorCode: 'PROVIDER_UNAVAILABLE',
    }
  } finally {
    clearTimeout(timer)
  }
}

function shouldRetryWithoutSchema(selected, response, payload) {
  const message = String(payload?.error?.message || payload?.error || payload?.detail || '')
    .toLowerCase()
    .replaceAll('_', ' ')
    .replace(/\s+/g, ' ')
    .trim()
  const contextMarkers = [
    'context length',
    'context window',
    'maximum context',
    'too many tokens',
    'token limit',
    'prompt is too long',
    'input is too long',
  ]
  if (contextMarkers.some((marker) => message.includes(marker))) return false
  if (response.status === 400 || response.status === 422) return true
  if (selected !== 'openrouter') return false
  if (response.status === 503) return true
  if (response.status !== 404) return false
  return [
    'no endpoints can handle requested parameters',
    'no endpoints found that can handle requested parameters',
    'routing requirements',
    'require parameters',
  ].some((marker) => message.includes(marker))
}

module.exports = {
  ADVISOR_PROVIDER_VALUES,
  ADVISOR_PROVIDER_PRESETS,
  DEFAULT_ADVISOR_PROVIDER,
  computeCustomApiKeyUpdate,
  isFixedPresetProvider,
  isLocalOrPrivateHost,
  isOfficialDeepSeek,
  normalizeAdvisorProvider,
  normalizeProviderBaseUrl,
  getProviderUrlOrigin,
  getAdvisorProviderBaseUrl,
  parseStoredCustomApiKey,
  resolveBoundCustomApiKey,
  serializeBoundCustomApiKey,
  selectGeminiRouteModels,
  discoverAdvisorModels,
  testAdvisorModel,
}
