const assert = require('node:assert/strict')
const test = require('node:test')
const { modelCatalog } = require('../main/modelCatalog')

const {
  ADVISOR_PROVIDER_PRESETS,
  ADVISOR_PROVIDER_VALUES,
  computeCustomApiKeyUpdate,
  discoverAdvisorModels,
  getAdvisorProviderBaseUrl,
  getProviderUrlOrigin,
  isOfficialDeepSeek,
  normalizeAdvisorProvider,
  normalizeProviderBaseUrl,
  parseStoredCustomApiKey,
  resolveBoundCustomApiKey,
  selectGeminiRouteModels,
  serializeBoundCustomApiKey,
  testAdvisorModel,
} = require('../main/advisorProviders')

test('provider presets resolve known local endpoints', () => {
  assert.equal(normalizeAdvisorProvider('LM Studio'), 'lm_studio')
  assert.equal(getAdvisorProviderBaseUrl('ollama'), 'http://127.0.0.1:11434/v1')
  assert.equal(getAdvisorProviderBaseUrl('lm_studio'), 'http://127.0.0.1:1234/v1')
})

test('custom URL normalization accepts a chat endpoint and returns its API base', () => {
  assert.equal(
    normalizeProviderBaseUrl('http://localhost:8080/v1/chat/completions'),
    'http://localhost:8080/v1',
  )
})

test('custom URL normalization allows private HTTP and rejects public HTTP', () => {
  assert.equal(
    normalizeProviderBaseUrl('http://192.168.1.50:8080/v1'),
    'http://192.168.1.50:8080/v1',
  )
  assert.throws(
    () => normalizeProviderBaseUrl('http://models.example.com/v1'),
    /must use HTTPS/i,
  )
})

test('OpenRouter model discovery normalizes models and sends current attribution headers', async () => {
  let capturedUrl = null
  let capturedAuthorization = null
  let capturedTitle = null
  const fetchImpl = async (url, options) => {
    capturedUrl = url
    capturedAuthorization = options.headers.Authorization
    capturedTitle = options.headers['X-OpenRouter-Title']
    return {
      ok: true,
      status: 200,
      text: async () => JSON.stringify({
        data: [
          { id: 'provider/model-a', name: 'Model A', context_length: 32768 },
          { id: 'provider/model-b' },
          { id: 'provider/model-a' },
        ],
      }),
    }
  }

  const result = await discoverAdvisorModels({
    provider: 'openrouter',
    baseUrl: 'http://127.0.0.1:8080/v1',
    apiKey: 'secret',
    fetchImpl,
  })

  assert.equal(result.ok, true)
  assert.equal(capturedUrl, 'https://openrouter.ai/api/v1/models?sort=top-weekly')
  assert.equal(capturedAuthorization, 'Bearer secret')
  assert.equal(capturedTitle, 'Stellaris Companion')
  assert.deepEqual(result.models, [
    { id: 'provider/model-a', name: 'Model A', contextLength: 32768 },
    { id: 'provider/model-b', name: 'provider/model-b', contextLength: undefined },
  ])
})

test('OpenRouter discovery recommends verified text models and omits non-chat entries', async () => {
  const result = await discoverAdvisorModels({
    provider: 'openrouter',
    apiKey: 'secret',
    fetchImpl: async () => ({
      ok: true,
      status: 200,
      text: async () => JSON.stringify({
        data: [
          {
            id: 'google/gemini-3.1-flash-lite',
            architecture: { output_modalities: ['text'] },
            supported_parameters: ['response_format'],
          },
          {
            id: 'provider/image-model',
            architecture: { output_modalities: ['image'] },
          },
          { id: 'provider/model:batch' },
        ],
      }),
    }),
  })

  assert.equal(result.ok, true)
  assert.equal(result.models.length, 2)
  assert.equal(result.models[0].id, 'stellaris:latest-stable/gemini-flash-lite')
  assert.equal(result.models[0].resolvedModel, 'google/gemini-3.1-flash-lite')
  assert.equal(result.models[0].recommended, true)
  assert.equal(result.models[0].updatePolicy, 'latest_stable')
  assert.deepEqual(result.models[0].supportedParameters, ['response_format'])
  assert.equal(result.models[1].id, 'google/gemini-3.1-flash-lite')
})

test('OpenRouter model discovery requires a key', async () => {
  const result = await discoverAdvisorModels({
    provider: 'openrouter',
    apiKey: '',
    fetchImpl: async () => {
      throw new Error('fetch should not run')
    },
  })

  assert.equal(result.ok, false)
  assert.match(result.error, /requires an API key/i)
})

test('official OpenAI discovery suggests Terra only when the account catalog includes it', async () => {
  const discover = (baseUrl, ids) => discoverAdvisorModels({
    provider: 'custom', baseUrl, apiKey: 'fixture-key',
    fetchImpl: async () => Response.json({ data: ids.map(id => ({ id })) }),
  })
  const ids = ['gpt-6-astra', 'gpt-6.1-terra', 'gpt-6-luna']
  const result = await discover('https://api.openai.com/v1/', ids)
  assert.equal(result.suggestedModel, 'gpt-6.1-terra')
  assert.deepEqual(result.models.map(model => model.id), ids)
  assert.equal(result.models[1].recommended, true)
  assert.equal((await discover('https://api.openai.com/v1', ['gpt-6-astra', 'gpt-6-luna'])).suggestedModel, undefined)
  for (const url of ['https://proxy.example/v1', 'https://api.openai.com.example/v1', 'http://127.0.0.1:1234/v1']) {
    const other = await discover(url, ids)
    assert.equal(other.suggestedModel, undefined)
    assert.equal(other.models.some(model => model.recommended), false)
  }
})

test('official Terra connection check keeps compatible parameters across schema fallback', async () => {
  const requests = []
  const result = await testAdvisorModel({
    provider: 'custom', baseUrl: 'https://api.openai.com/v1', model: 'gpt-6.1-terra', apiKey: 'fixture-key',
    fetchImpl: async (_url, options) => {
      const body = JSON.parse(options.body); requests.push(body)
      if (body.response_format) return Response.json({ error: { message: 'response_format is unsupported', param: 'response_format' } }, { status: 400 })
      return Response.json({ model: body.model, choices: [{ message: { content: '{"status":"ok"}' }, finish_reason: 'stop' }] })
    },
  })
  assert.equal(result.ok, true)
  assert.equal(result.chronicleReady, true)
  assert.equal(requests.length, 2)
  for (const body of requests) {
    assert.equal(body.model, 'gpt-6.1-terra')
    assert.equal(body.reasoning_effort, 'low')
    assert.equal(body.max_completion_tokens, 2048)
    assert.equal('max_tokens' in body, false)
    assert.equal('temperature' in body, false)
  }
})

test('catalog recommendations follow stable families and never invent absent targets', async () => {
  const ids = modelCatalog.openrouterRecommendations.map(family => modelCatalog.selectionPrefix + family)
  assert.equal(new Set(ids).size, ids.length)
  const discover = data => discoverAdvisorModels({
    provider: 'openrouter', apiKey: 'fixture-key',
    fetchImpl: async () => Response.json({ data }),
  })
  const result = await discover([
    { id: 'anthropic/claude-sonnet-5.5' }, { id: 'provider/new-option' },
    { id: 'google/gemini-3.5-flash-lite' }, { id: 'anthropic/claude-sonnet-5' },
    { id: 'anthropic/claude-sonnet-6-preview' },
  ])
  assert.equal(result.suggestedModel, ids[0])
  assert.equal(result.models.find(model => model.id === ids[2]).resolvedModel, 'anthropic/claude-sonnet-5.5')
  assert.equal(result.models.find(model => model.id === 'anthropic/claude-sonnet-5').recommended, undefined)
  assert.equal(result.models.find(model => model.id === 'provider/new-option').recommended, undefined)
  assert.equal(result.models.some(model => model.id === ids[1]), false)
  const unreviewed = await discover([{ id: 'provider/a' }, { id: 'provider/b' }])
  assert.equal(unreviewed.suggestedModel, undefined)
  assert.equal(unreviewed.models.length, 2)
})

test('missing capability metadata remains selectable while explicitly non-text models are excluded', async () => {
  const result = await discoverAdvisorModels({
    provider: 'custom', baseUrl: 'http://127.0.0.1:8080/v1',
    fetchImpl: async () => Response.json({ data: [
      { id: 'no-metadata' },
      { id: 'invalid-context', context_length: -1, supported_parameters: [] },
      { id: 'text-model', architecture: { output_modalities: ['text'] } },
      { id: 'image-model', architecture: { output_modalities: ['image'] } },
    ] }),
  })
  assert.equal(result.ok, true)
  assert.deepEqual(result.models.map(model => model.id), ['no-metadata', 'invalid-context', 'text-model'])
  assert.equal(result.models[0].contextLength, undefined)
  assert.equal(result.models[0].supportedParameters, undefined)
  assert.equal(result.models[1].contextLength, undefined)
})

test('a malformed catalog is a failed refresh, distinct from a valid empty catalog', async () => {
  const discover = payload => discoverAdvisorModels({
    provider: 'openrouter', apiKey: 'fixture-key',
    fetchImpl: async () => Response.json(payload),
  })
  assert.equal((await discover({ message: 'temporarily unavailable' })).ok, false)
  assert.equal((await discover({ data: null })).errorCode, 'PROVIDER_INVALID_RESPONSE')
  const empty = await discover({ data: [] })
  assert.equal(empty.ok, true)
  assert.deepEqual(empty.models, [])
  assert.equal(empty.suggestedModel, undefined)
})

test('model discovery redacts an echoed API key from provider errors', async () => {
  const result = await discoverAdvisorModels({
    provider: 'openrouter',
    apiKey: 'very-secret-key',
    fetchImpl: async () => ({
      ok: false,
      status: 401,
      text: async () => JSON.stringify({
        error: { message: 'Invalid token very-secret-key' },
      }),
    }),
  })

  assert.equal(result.ok, false)
  assert.match(result.error, /Invalid token/)
  assert.match(result.error, /\[redacted\]/)
  assert.equal(result.error.includes('very-secret-key'), false)
})

test('model test sends a structured Chronicle-compatible probe', async () => {
  let capturedBody = null
  const fetchImpl = async (_url, options) => {
    capturedBody = JSON.parse(options.body)
    return {
      ok: true,
      status: 200,
      text: async () => JSON.stringify({
        model: 'provider/answer-model',
        choices: [{ message: { content: '{"status":"ok"}' } }],
      }),
    }
  }

  const result = await testAdvisorModel({
    provider: 'openrouter',
    model: 'provider/request-model',
    apiKey: 'secret',
    fetchImpl,
  })

  assert.equal(result.ok, true)
  assert.equal(result.model, 'provider/answer-model')
  assert.equal(result.structuredOutput, true)
  assert.equal(capturedBody.response_format.type, 'json_schema')
  assert.deepEqual(capturedBody.provider, { require_parameters: true })
  assert.equal(capturedBody.max_tokens, 512)
  assert.equal('temperature' in capturedBody, false)
  assert.equal(capturedBody.messages[1].content.includes('campaign'), false)
  assert.equal(result.advisorReady, true)
  assert.equal(result.chronicleReady, true)
})

test('model test redacts an echoed API key from provider errors', async () => {
  const result = await testAdvisorModel({
    provider: 'openrouter',
    model: 'provider/model',
    apiKey: 'very-secret-key',
    fetchImpl: async () => ({
      ok: false,
      status: 401,
      text: async () => JSON.stringify({
        error: { message: 'Invalid token very-secret-key' },
      }),
    }),
  })

  assert.equal(result.ok, false)
  assert.match(result.error, /Invalid token/)
  assert.match(result.error, /\[redacted\]/)
  assert.equal(result.error.includes('very-secret-key'), false)
})

test('model test retries without native response format on compatible HTTP 400', async () => {
  const requestBodies = []
  const fetchImpl = async (_url, options) => {
    requestBodies.push(JSON.parse(options.body))
    if (requestBodies.length === 1) {
      return {
        ok: false,
        status: 400,
        text: async () => JSON.stringify({ error: { message: 'response_format unsupported' } }),
      }
    }
    return {
      ok: true,
      status: 200,
      text: async () => JSON.stringify({
        choices: [{ message: { content: '```json\\n{"status":"ok"}\\n```' } }],
      }),
    }
  }

  const result = await testAdvisorModel({
    provider: 'ollama',
    model: 'local-model',
    fetchImpl,
  })

  assert.equal(result.ok, true)
  assert.equal(result.structuredOutput, false)
  assert.equal(result.chronicleReady, true)
  assert.equal(requestBodies.length, 2)
  assert.equal('response_format' in requestBodies[1], false)
  assert.equal('provider' in requestBodies[1], false)
})

test('OpenRouter model test retries when no route supports schema parameters', async () => {
  const requestBodies = []
  const fetchImpl = async (_url, options) => {
    requestBodies.push(JSON.parse(options.body))
    if (requestBodies.length === 1) {
      return {
        ok: false,
        status: 503,
        text: async () => JSON.stringify({
          error: { message: 'No available model provider meets your routing requirements' },
        }),
      }
    }
    return {
      ok: true,
      status: 200,
      text: async () => JSON.stringify({
        choices: [{ message: { content: '{"status":"ok"}' } }],
      }),
    }
  }

  const result = await testAdvisorModel({
    provider: 'openrouter',
    model: 'provider/model',
    apiKey: 'secret',
    fetchImpl,
  })

  assert.equal(result.ok, true)
  assert.equal(result.structuredOutput, false)
  assert.equal(result.chronicleReady, true)
  assert.equal(requestBodies.length, 2)
  assert.equal('response_format' in requestBodies[1], false)
  assert.equal('provider' in requestBodies[1], false)
})

test('model test reports Advisor-only when Chronicle cannot validate the answer', async () => {
  const result = await testAdvisorModel({
    provider: 'lm_studio',
    model: 'local-model',
    fetchImpl: async () => ({
      ok: true,
      status: 200,
      text: async () => JSON.stringify({
        choices: [{ message: { content: 'Ready!' } }],
      }),
    }),
  })

  assert.equal(result.ok, true)
  assert.equal(result.advisorReady, true)
  assert.equal(result.chronicleReady, false)
})

test('OpenRouter model test retries route-specific HTTP 404 without schema parameters', async () => {
  const requestBodies = []
  const fetchImpl = async (_url, options) => {
    requestBodies.push(JSON.parse(options.body))
    if (requestBodies.length === 1) {
      return {
        ok: false,
        status: 404,
        text: async () => JSON.stringify({
          error: { message: 'No endpoints can handle requested parameters' },
        }),
      }
    }
    return {
      ok: true,
      status: 200,
      text: async () => JSON.stringify({
        choices: [{ message: { content: '{"status":"ok"}' } }],
      }),
    }
  }

  const result = await testAdvisorModel({
    provider: 'openrouter',
    model: 'provider/model',
    apiKey: 'secret',
    fetchImpl,
  })

  assert.equal(result.ok, true)
  assert.equal(result.chronicleReady, true)
  assert.equal(requestBodies.length, 2)
  assert.equal('response_format' in requestBodies[1], false)
})

test('Gemini check uses the default model and verifies an actual structured answer', async () => {
  const result = await testAdvisorModel({ provider: 'gemini', apiKey: 'secret', fetchImpl: async (url, options) => {
    if (url.includes('?pageSize=')) return Response.json({ models: [{ name: 'models/gemini-3.5-flash-lite', supportedGenerationMethods: ['generateContent'] }] })
    assert.equal(url, 'https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent')
    assert.equal(options.headers['x-goog-api-key'], 'secret')
    const body = JSON.parse(options.body)
    assert.equal(body.generationConfig.maxOutputTokens, 512)
    assert.equal(body.contents[0].parts[0].text.includes('campaign'), false)
    return { ok: true, text: async () => JSON.stringify({ candidates: [{ content: { parts: [{ thought: true, text: 'Reasoning' }, { text: '{"status":"ok"}' }] } }] }) }
  } })
  assert.equal(result.ok, true)
  assert.equal(result.chronicleReady, true)
})

test('Gemini connection errors distinguish missing models, authentication, and billing', async () => {
  for (const [status, message, code] of [[404, 'Model retired', 'PROVIDER_MODEL_NOT_FOUND'], [400, 'API key not valid', 'PROVIDER_AUTH_FAILED'], [429, 'Quota exceeded', 'PROVIDER_RATE_LIMITED'], [402, 'Credits required', 'PROVIDER_BILLING_FAILED']]) {
    const result = await testAdvisorModel({ provider: 'gemini', apiKey: 'secret', fetchImpl: async () => ({ ok: false, status, text: async () => JSON.stringify({ error: { message } }) }) })
    assert.equal(result.ok, false)
    assert.equal(result.errorCode, code)
  }
})

test('empty model responses never pass the setup check', async () => {
  for (const provider of ['gemini', 'ollama']) {
    const result = await testAdvisorModel({ provider, apiKey: 'secret', model: 'model', fetchImpl: async url => url.includes('?pageSize=') ? Response.json({ models: [{ name: 'models/gemini-3.5-flash-lite', supportedGenerationMethods: ['generateContent'] }] }) : ({ ok: true, text: async () => '{}' }) })
    assert.equal(result.ok, false)
    assert.equal(result.errorCode, 'PROVIDER_EMPTY_RESPONSE')
  }
})

test('model discovery preserves prices without treating unknown pricing as free', async () => {
  const result = await discoverAdvisorModels({ provider: 'openrouter', apiKey: 'secret', fetchImpl: async () => ({ ok: true, text: async () => JSON.stringify({ data: [
    { id: 'paid', pricing: { prompt: '0.00000025', completion: '0.0000015' } },
    { id: 'unknown' }, { id: 'free', pricing: { prompt: '0', completion: '0', request: '0' } },
    { id: 'flat:free', pricing: { prompt: '0', completion: '0', request: '0.1' } },
    { id: 'reasoning:free', pricing: { prompt: '0', completion: '0', internal_reasoning: '0.1' } },
    { id: 'blank:free', pricing: { prompt: ' ', completion: false } },
  ] }) }) })
  assert.deepEqual(result.models[0].pricing, { inputPerMillion: 0.25, outputPerMillion: 1.5 })
  assert.equal(result.models[1].pricing, undefined)
  assert.deepEqual(result.models[2].pricing, { inputPerMillion: 0, outputPerMillion: 0 })
  for (const model of result.models.slice(3)) assert.equal(model.pricing, undefined)
})


test('Gemini checks the key through its catalog, without putting secrets in the URL', async () => {
  let request
  const result = await discoverAdvisorModels({ provider: 'gemini', apiKey: ' gemini-secret ', fetchImpl: async (url, options) => {
    request = { url, options }
    return Response.json({ models: [
      { name: 'models/text-model', displayName: 'Text model', supportedGenerationMethods: ['generateContent'] },
      { name: 'models/embedding', supportedGenerationMethods: ['embedContent'] },
      { supportedGenerationMethods: ['generateContent'] },
    ] })
  } })
  assert.equal(result.ok, true)
  assert.equal(request.options.headers['x-goog-api-key'], 'gemini-secret')
  assert.equal(request.options.redirect, 'error')
  assert.equal(request.url.includes('gemini-secret'), false)
  assert.deepEqual(result.models.map(model => model.id), ['text-model'])
})

test('Gemini rejects missing, invalid, or unusable keys and redacts provider errors', async () => {
  const missing = await discoverAdvisorModels({ provider: 'gemini', apiKey: '', fetchImpl: () => { throw new Error('unexpected') } })
  assert.equal(missing.ok, false)
  const invalid = await discoverAdvisorModels({ provider: 'gemini', apiKey: 'gemini-secret', fetchImpl: async () => Response.json({ error: { message: 'Invalid gemini-secret' } }, { status: 403 }) })
  assert.equal(invalid.ok, false)
  assert.equal(invalid.error.includes('gemini-secret'), false)
  const empty = await discoverAdvisorModels({ provider: 'gemini', apiKey: 'key', fetchImpl: async () => Response.json({ models: [] }) })
  assert.equal(empty.ok, false)
})

test('fixed cloud presets ignore arbitrary baseUrl overrides', () => {
  assert.equal(
    getAdvisorProviderBaseUrl('openrouter', 'https://attacker.example/v1'),
    'https://openrouter.ai/api/v1',
  )
  assert.equal(
    getAdvisorProviderBaseUrl('deepseek', 'https://attacker.example/v1'),
    'https://api.deepseek.com',
  )
  assert.equal(getAdvisorProviderBaseUrl('gemini', 'https://attacker.example/v1'), '')
  assert.equal(getAdvisorProviderBaseUrl('chatgpt', 'https://attacker.example/v1'), '')
  assert.equal(
    getAdvisorProviderBaseUrl('ollama', 'http://127.0.0.1:11435/v1'),
    'http://127.0.0.1:11435/v1',
  )
})

test('bound custom API keys are isolated from local providers and destination origin changes', () => {
  assert.equal(getProviderUrlOrigin('https://api.openai.com/v1/chat/completions'), 'https://api.openai.com')

  const boundCustomSecret = serializeBoundCustomApiKey('sk-custom', 'https://api.openai.com/v1')
  assert.deepEqual(
    parseStoredCustomApiKey(boundCustomSecret),
    { state: 'bound', apiKey: 'sk-custom', origin: 'https://api.openai.com', provider: 'custom' },
  )

  // Legacy v1 envelopes without provider default to custom
  assert.deepEqual(
    parseStoredCustomApiKey(JSON.stringify({ apiKey: 'sk-v0', origin: 'https://api.openai.com' })),
    { state: 'bound', apiKey: 'sk-v0', origin: 'https://api.openai.com', provider: 'custom' },
  )

  // Local providers never inherit customProviderApiKey
  for (const localProvider of ['ollama', 'lm_studio']) {
    assert.equal(resolveBoundCustomApiKey({
      provider: localProvider,
      targetBaseUrl: 'https://api.openai.com/v1',
      storedApiKey: boundCustomSecret,
    }), '')
  }

  // Authenticated Ollama keys bind strictly to (ollama, origin) and do not leak to custom or lm_studio
  const boundOllamaSecret = serializeBoundCustomApiKey('sk-ollama', 'http://127.0.0.1:11434/v1', 'ollama')
  assert.equal(resolveBoundCustomApiKey({
    provider: 'ollama',
    targetBaseUrl: '',
    storedApiKey: boundOllamaSecret,
  }), 'sk-ollama')
  assert.equal(resolveBoundCustomApiKey({
    provider: 'custom',
    targetBaseUrl: 'http://127.0.0.1:11434/v1',
    storedApiKey: boundOllamaSecret,
  }), '')
  assert.equal(resolveBoundCustomApiKey({
    provider: 'lm_studio',
    targetBaseUrl: 'http://127.0.0.1:11434/v1',
    storedApiKey: boundOllamaSecret,
  }), '')

  // Exact origin match allows stored custom key; different origin blocks it
  assert.equal(resolveBoundCustomApiKey({
    provider: 'custom',
    targetBaseUrl: 'https://api.openai.com/v2',
    storedApiKey: boundCustomSecret,
  }), 'sk-custom')
  assert.equal(resolveBoundCustomApiKey({
    provider: 'custom',
    targetBaseUrl: 'https://evil.example/v1',
    storedApiKey: boundCustomSecret,
  }), '')

  // Legacy plain-string secret requires explicit re-entry and is never reused automatically
  assert.deepEqual(parseStoredCustomApiKey('sk-legacy'), {
    state: 'legacy_unbound',
    apiKey: '',
    origin: '',
    provider: '',
  })
  assert.equal(resolveBoundCustomApiKey({
    provider: 'custom',
    targetBaseUrl: 'https://api.openai.com/v1',
    storedApiKey: 'sk-legacy',
  }), '')
})

test('custom key persistence binds origin, preserves keys on switch/locked keychain, and detaches on origin change', () => {
  assert.deepEqual(computeCustomApiKeyUpdate({
    settings: {
      advisorProvider: 'custom',
      advisorBaseUrl: 'https://api.openai.com/v1',
      customProviderApiKey: 'sk-new',
    },
    prevProvider: 'gemini',
    prevBaseUrl: '',
    prevOrigin: '',
  }), { action: 'set', apiKey: 'sk-new', origin: 'https://api.openai.com', provider: 'custom' })

  assert.deepEqual(computeCustomApiKeyUpdate({
    settings: {
      advisorProvider: 'ollama',
      advisorBaseUrl: '',
      customProviderApiKey: 'sk-ollama',
    },
    prevProvider: 'gemini',
    prevBaseUrl: '',
    prevOrigin: '',
  }), { action: 'set', apiKey: 'sk-ollama', origin: 'http://127.0.0.1:11434', provider: 'ollama' })

  // Editing model while keeping same custom origin keeps stored key
  assert.deepEqual(computeCustomApiKeyUpdate({
    settings: {
      advisorProvider: 'custom',
      advisorBaseUrl: 'https://api.openai.com/v1',
      advisorModel: 'gpt-6.1-terra',
      customProviderApiKey: '****...****',
    },
    prevProvider: 'custom',
    prevBaseUrl: 'https://api.openai.com/v1',
    prevOrigin: 'https://api.openai.com',
    prevKeyProvider: 'custom',
  }), { action: 'keep' })

  // Changing custom base URL origin while staying on bound provider preserves the original binding
  assert.deepEqual(computeCustomApiKeyUpdate({
    settings: {
      advisorProvider: 'custom',
      advisorBaseUrl: 'https://other.example/v1',
      customProviderApiKey: '****...****',
    },
    prevProvider: 'custom',
    prevBaseUrl: 'https://api.openai.com/v1',
    prevOrigin: 'https://api.openai.com',
    prevKeyProvider: 'custom',
  }), { action: 'keep' })

  // Switching provider from custom to ollama preserves ciphertext (isolation prevents cross-provider leak)
  assert.deepEqual(computeCustomApiKeyUpdate({
    settings: {
      advisorProvider: 'ollama',
      advisorBaseUrl: '',
    },
    prevProvider: 'custom',
    prevBaseUrl: 'https://api.openai.com/v1',
    prevOrigin: 'https://api.openai.com',
    prevKeyProvider: 'custom',
  }), { action: 'keep' })

  // Locked keychain preserves ciphertext when no explicit replacement key was entered
  assert.deepEqual(computeCustomApiKeyUpdate({
    settings: {
      advisorProvider: 'custom',
      advisorBaseUrl: 'https://other.example/v1',
      customProviderApiKey: '...',
    },
    prevProvider: 'custom',
    prevBaseUrl: 'https://api.openai.com/v1',
    prevOrigin: '',
    prevKeyProvider: 'custom',
    storedKeyUnreadable: true,
  }), { action: 'keep' })

  // Legacy custom key without bound origin is not auto-bound without explicit re-entry
  assert.deepEqual(computeCustomApiKeyUpdate({
    settings: {
      advisorModel: 'gpt-6.1-terra',
    },
    prevProvider: 'custom',
    prevBaseUrl: 'https://api.openai.com/v1',
    prevOrigin: '',
  }), { action: 'keep' })
})

test('custom key survives saving settings after switching to a non-custom provider', () => {
  const stored = {
    prevBaseUrl: 'https://api.openai.com/v1',
    prevOrigin: 'https://api.openai.com',
    prevKeyProvider: 'custom',
  }

  // getSettings() hides the custom key while another provider is selected, so the
  // AI setup form submits '' for it. That must not delete the stored key.
  for (const provider of ['openrouter', 'gemini', 'chatgpt']) {
    assert.deepEqual(computeCustomApiKeyUpdate({
      settings: {
        advisorProvider: provider,
        advisorBaseUrl: '',
        advisorModel: 'some-model',
        customProviderApiKey: '',
      },
      prevProvider: provider,
      ...stored,
    }), { action: 'keep' }, `save while on ${provider}`)

    // The first save that switches away (form still carries the mask) also keeps it.
    assert.deepEqual(computeCustomApiKeyUpdate({
      settings: {
        advisorProvider: provider,
        advisorBaseUrl: '',
        customProviderApiKey: 'sk-c...cdef',
      },
      prevProvider: 'custom',
      ...stored,
    }), { action: 'keep' }, `switch custom -> ${provider}`)

    // Stale typed text for the hidden custom field is ignored too.
    assert.deepEqual(computeCustomApiKeyUpdate({
      settings: {
        advisorProvider: provider,
        advisorBaseUrl: '',
        customProviderApiKey: 'sk-stale-typed',
      },
      prevProvider: 'custom',
      ...stored,
    }), { action: 'keep' }, `stale custom text while on ${provider}`)
  }

  // Switching back to custom with an empty field (key was hidden on load) keeps it.
  assert.deepEqual(computeCustomApiKeyUpdate({
    settings: {
      advisorProvider: 'custom',
      advisorBaseUrl: 'https://api.openai.com/v1',
      customProviderApiKey: '',
    },
    prevProvider: 'openrouter',
    ...stored,
  }), { action: 'keep' })

  // Saving on ollama with a key bound to a custom origin keeps it.
  assert.deepEqual(computeCustomApiKeyUpdate({
    settings: {
      advisorProvider: 'ollama',
      advisorBaseUrl: '',
      customProviderApiKey: '',
    },
    prevProvider: 'ollama',
    ...stored,
  }), { action: 'keep' })

  // The explicit "Remove key" action (key shown, field emptied) still clears it.
  assert.deepEqual(computeCustomApiKeyUpdate({
    settings: { customProviderApiKey: '' },
    prevProvider: 'custom',
    ...stored,
  }), { action: 'clear' })
  assert.deepEqual(computeCustomApiKeyUpdate({
    settings: { advisorProvider: 'custom', customProviderApiKey: '' },
    prevProvider: 'custom',
    ...stored,
  }), { action: 'keep' })

  // Removing a locked key (shown as '...') still clears it.
  assert.deepEqual(computeCustomApiKeyUpdate({
    settings: { customProviderApiKey: '' },
    prevProvider: 'custom',
    prevBaseUrl: 'https://api.openai.com/v1',
    prevOrigin: '',
    storedKeyUnreadable: true,
  }), { action: 'clear' })
})

test('only key-only removal clears a detached secret and a missing origin cannot take a key', () => {
  for (const prevProvider of ['custom', 'gemini', 'lm_studio']) {
    const previous = { prevProvider, prevBaseUrl: 'https://new.example/v1', prevOrigin: 'https://old.example' }
    assert.deepEqual(computeCustomApiKeyUpdate({ ...previous, settings: { customProviderApiKey: '' } }), { action: 'clear' })
    assert.deepEqual(computeCustomApiKeyUpdate({
      ...previous, settings: { advisorBaseUrl: 'https://new.example/v1', customProviderApiKey: '' },
    }), { action: 'keep' })
  }
  assert.throws(() => computeCustomApiKeyUpdate({
    settings: { advisorProvider: 'custom', advisorBaseUrl: '', customProviderApiKey: 'fixture' },
  }), /valid server address/)
})

test('DeepSeek preset normalizes aliases and pins the base URL against overrides', () => {
  assert.equal(ADVISOR_PROVIDER_VALUES.includes('deepseek'), true)
  assert.deepEqual(ADVISOR_PROVIDER_PRESETS.deepseek, {
    label: 'DeepSeek',
    baseUrl: 'https://api.deepseek.com',
    requiresApiKey: true,
    allowBaseUrlOverride: false,
  })
  assert.equal(normalizeAdvisorProvider('deepseek'), 'deepseek')
  assert.equal(normalizeAdvisorProvider('DeepSeek'), 'deepseek')
  assert.equal(normalizeAdvisorProvider('deep_seek'), 'deepseek')
  assert.equal(normalizeAdvisorProvider('Deep Seek'), 'deepseek')
  assert.equal(normalizeAdvisorProvider('deep-seek'), 'deepseek')
  assert.equal(getAdvisorProviderBaseUrl('deepseek'), 'https://api.deepseek.com')
  assert.equal(
    getAdvisorProviderBaseUrl('deepseek', 'https://evil.example/v1'),
    'https://api.deepseek.com',
  )
  assert.equal(
    getAdvisorProviderBaseUrl('deepseek', 'not-a-valid-url'),
    'https://api.deepseek.com',
  )
  assert.equal(isOfficialDeepSeek('deepseek', 'https://api.deepseek.com'), true)
  assert.equal(isOfficialDeepSeek('custom', 'https://api.deepseek.com'), true)
  assert.equal(isOfficialDeepSeek('custom', 'https://api.deepseek.com/v1'), true)
  assert.equal(isOfficialDeepSeek('custom', 'https://api.deepseek.com/beta'), true)
  assert.equal(isOfficialDeepSeek('custom', 'https://api.deepseek.com.example/v1'), false)
  assert.equal(isOfficialDeepSeek('openrouter', 'https://api.deepseek.com'), false)
})

test('DeepSeek discovery requires an API key and pins requests to api.deepseek.com', async () => {
  const missing = await discoverAdvisorModels({
    provider: 'deepseek',
    apiKey: '',
    fetchImpl: async () => {
      throw new Error('fetch should not run')
    },
  })
  assert.equal(missing.ok, false)
  assert.equal(missing.errorCode, 'PROVIDER_AUTH_FAILED')
  assert.match(missing.error, /DeepSeek requires an API key/i)

  let capturedUrl = null
  let capturedHeaders = null
  const result = await discoverAdvisorModels({
    provider: 'deepseek',
    baseUrl: 'https://evil.example/v1',
    apiKey: 'ds-secret-key',
    fetchImpl: async (url, options) => {
      capturedUrl = url
      capturedHeaders = options.headers
      return Response.json({
        data: [
          { id: 'deepseek-chat' },
          { id: 'deepseek-flash' },
          { id: 'deepseek-reasoner' },
        ],
      })
    },
  })

  assert.equal(result.ok, true)
  assert.equal(capturedUrl, 'https://api.deepseek.com/models')
  assert.equal(capturedHeaders.Authorization, 'Bearer ds-secret-key')
  assert.equal('X-OpenRouter-Title' in capturedHeaders, false)
  assert.equal(result.baseUrl, 'https://api.deepseek.com')
  assert.equal(result.suggestedModel, 'deepseek-flash')
  assert.equal(result.models[1].recommended, true)
  assert.equal(result.models[0].recommended, undefined)
})

test('official DeepSeek discovery suggests deepseek-flash only when listed and never on proxies', async () => {
  const discover = (provider, baseUrl, ids) => discoverAdvisorModels({
    provider,
    baseUrl,
    apiKey: 'fixture-key',
    fetchImpl: async () => Response.json({ data: ids.map(id => ({ id })) }),
  })
  const ids = ['deepseek-chat', 'deepseek-flash', 'deepseek-reasoner']

  const absent = await discover('deepseek', '', ['deepseek-chat', 'deepseek-reasoner'])
  assert.equal(absent.suggestedModel, undefined)
  assert.equal(absent.models.some(model => model.recommended), false)

  for (const url of ['https://api.deepseek.com', 'https://api.deepseek.com/v1/', 'https://api.deepseek.com/beta']) {
    const official = await discover('custom', url, ids)
    assert.equal(official.suggestedModel, 'deepseek-flash')
    assert.equal(official.models.find(model => model.id === 'deepseek-flash')?.recommended, true)
  }

  for (const url of ['https://proxy.example/v1', 'https://api.deepseek.com.example/v1', 'http://127.0.0.1:1234/v1']) {
    const other = await discover('custom', url, ids)
    assert.equal(other.suggestedModel, undefined)
    assert.equal(other.models.some(model => model.recommended), false)
  }
})

test('official DeepSeek model test uses json_object, probe reasoning_effort, and 2048 max_tokens', async () => {
  const runProbe = async ({ provider, baseUrl, model }) => {
    let capturedUrl = null
    let capturedBody = null
    const result = await testAdvisorModel({
      provider,
      baseUrl,
      model,
      apiKey: 'ds-secret-key',
      fetchImpl: async (url, options) => {
        capturedUrl = url
        capturedBody = JSON.parse(options.body)
        return Response.json({
          model,
          choices: [{ message: { content: '{"status":"ok"}' }, finish_reason: 'stop' }],
        })
      },
    })
    return { result, capturedUrl, capturedBody }
  }

  // First-class deepseek pins URL even with an override and applies probe effort.
  const flash = await runProbe({
    provider: 'deepseek',
    baseUrl: 'https://evil.example/v1',
    model: 'deepseek-flash',
  })
  assert.equal(flash.result.ok, true)
  assert.equal(flash.result.chronicleReady, true)
  assert.equal(flash.result.structuredOutput, true)
  assert.equal(flash.capturedUrl, 'https://api.deepseek.com/chat/completions')
  assert.deepEqual(flash.capturedBody.response_format, { type: 'json_object' })
  assert.equal(flash.capturedBody.reasoning_effort, 'none')
  assert.equal(flash.capturedBody.max_tokens, 2048)
  assert.equal('max_completion_tokens' in flash.capturedBody, false)
  assert.equal('temperature' in flash.capturedBody, false)

  // Official custom URL gets the same DeepSeek probe contract.
  const customPro = await runProbe({
    provider: 'custom',
    baseUrl: 'https://api.deepseek.com/v1/',
    model: 'deepseek-v4-pro',
  })
  assert.equal(customPro.result.ok, true)
  assert.equal(customPro.capturedUrl, 'https://api.deepseek.com/v1/chat/completions')
  assert.deepEqual(customPro.capturedBody.response_format, { type: 'json_object' })
  assert.equal(customPro.capturedBody.reasoning_effort, 'none')
  assert.equal(customPro.capturedBody.max_tokens, 2048)

  // Legacy DeepSeek models still get json_object + max_tokens 2048 without reasoning_effort.
  const reasoner = await runProbe({
    provider: 'deepseek',
    model: 'deepseek-reasoner',
  })
  assert.equal(reasoner.result.ok, true)
  assert.deepEqual(reasoner.capturedBody.response_format, { type: 'json_object' })
  assert.equal(reasoner.capturedBody.max_tokens, 2048)
  assert.equal('reasoning_effort' in reasoner.capturedBody, false)

  // A model newer than the catalog gets the default probe effort, not DeepSeek's high default.
  const unlisted = await runProbe({
    provider: 'deepseek',
    model: 'deepseek-v5-flash',
  })
  assert.equal(unlisted.result.ok, true)
  assert.equal(unlisted.capturedBody.reasoning_effort, 'none')
  assert.equal(unlisted.capturedBody.max_tokens, 2048)

  // Non-official custom proxy stays on standard json_schema and 512 tokens.
  const proxy = await runProbe({
    provider: 'custom',
    baseUrl: 'https://proxy.example/v1',
    model: 'deepseek-flash',
  })
  assert.equal(proxy.result.ok, true)
  assert.equal(proxy.capturedBody.response_format.type, 'json_schema')
  assert.equal(proxy.capturedBody.max_tokens, 512)
  assert.equal('reasoning_effort' in proxy.capturedBody, false)

  // DeepSeek HTTP 400 fallback keeps max_tokens 2048 and reasoning_effort across retry.
  const fallbackRequests = []
  const fallback = await testAdvisorModel({
    provider: 'deepseek',
    model: 'deepseek-v4-flash',
    apiKey: 'ds-secret-key',
    fetchImpl: async (_url, options) => {
      const body = JSON.parse(options.body)
      fallbackRequests.push(body)
      if (body.response_format) {
        return Response.json({ error: { message: 'response_format unsupported' } }, { status: 400 })
      }
      return Response.json({
        model: body.model,
        choices: [{ message: { content: '{"status":"ok"}' }, finish_reason: 'stop' }],
      })
    },
  })
  assert.equal(fallback.ok, true)
  assert.equal(fallback.structuredOutput, false)
  assert.equal(fallback.chronicleReady, true)
  assert.equal(fallbackRequests.length, 2)
  assert.deepEqual(fallbackRequests[0].response_format, { type: 'json_object' })
  assert.equal('response_format' in fallbackRequests[1], false)
  for (const body of fallbackRequests) {
    assert.equal(body.reasoning_effort, 'none')
    assert.equal(body.max_tokens, 2048)
  }
})

test('model test rejects truncated, content-filtered, refused, and reasoning-only responses', async () => {
  const probeWithChoice = (choice, provider = 'deepseek', apiKey = 'ds-secret-key') => testAdvisorModel({
    provider,
    model: 'deepseek-flash',
    apiKey,
    fetchImpl: async () => Response.json({
      model: 'deepseek-flash',
      choices: [choice],
    }),
  })

  const truncated = await probeWithChoice({
    message: { content: '{"status":"ok"}' },
    finish_reason: 'length',
  })
  assert.equal(truncated.ok, false)
  assert.equal(truncated.errorCode, 'PROVIDER_INVALID_RESPONSE')

  const filtered = await probeWithChoice({
    message: { content: '{"status":"ok"}' },
    finish_reason: 'content_filter',
  })
  assert.equal(filtered.ok, false)
  assert.equal(filtered.errorCode, 'PROVIDER_REQUEST_FAILED')

  const refused = await probeWithChoice({
    message: { content: '{"status":"ok"}', refusal: 'Blocked token ds-secret-key' },
    finish_reason: 'stop',
  })
  assert.equal(refused.ok, false)
  assert.equal(refused.errorCode, 'PROVIDER_REQUEST_FAILED')
  assert.match(refused.error, /\[redacted\]/)
  assert.equal(refused.error.includes('ds-secret-key'), false)

  const reasoningOnlyStop = await probeWithChoice({
    message: { content: '', reasoning_content: 'Thinking through the JSON schema...' },
    finish_reason: 'stop',
  })
  assert.equal(reasoningOnlyStop.ok, false)
  assert.equal(reasoningOnlyStop.errorCode, 'PROVIDER_EMPTY_RESPONSE')

  const reasoningOnlyLength = await probeWithChoice({
    message: { content: null, reasoning_content: 'Spent full budget on thinking...' },
    finish_reason: 'length',
  })
  assert.equal(reasoningOnlyLength.ok, false)
  assert.equal(reasoningOnlyLength.errorCode, 'PROVIDER_EMPTY_RESPONSE')

  for (const finish_reason of ['insufficient_system_resource', 'aborted']) {
    const overloaded = await probeWithChoice({
      message: { content: '' },
      finish_reason,
    })
    assert.equal(overloaded.ok, false)
    assert.equal(overloaded.errorCode, 'PROVIDER_UNAVAILABLE')
  }

  const toolCalls = await probeWithChoice({
    message: { content: '{"status":"ok"}' },
    finish_reason: 'tool_calls',
  })
  assert.equal(toolCalls.ok, false)
  assert.equal(toolCalls.errorCode, 'PROVIDER_REQUEST_FAILED')

  // Null / missing / stop / end_turn / eos finish_reason all classify as complete (matching Python).
  for (const finish_reason of [null, undefined, 'stop', 'end_turn', 'eos']) {
    const ok = await probeWithChoice({
      message: { content: '{"status":"ok"}' },
      ...(finish_reason !== undefined ? { finish_reason } : {}),
    }, 'ollama', '')
    assert.equal(ok.ok, true)
    assert.equal(ok.chronicleReady, true)
  }
})

test('DeepSeek auth and billing errors map to error codes and redact echoed keys', async () => {
  for (const [status, message, expectedCode] of [
    [401, 'Authentication Fails: invalid key ds-super-secret', 'PROVIDER_AUTH_FAILED'],
    [402, 'Insufficient Balance for key ds-super-secret', 'PROVIDER_BILLING_FAILED'],
  ]) {
    const listResult = await discoverAdvisorModels({
      provider: 'deepseek',
      apiKey: 'ds-super-secret',
      fetchImpl: async () => Response.json({ error: { message } }, { status }),
    })
    assert.equal(listResult.ok, false)
    assert.equal(listResult.errorCode, expectedCode)
    assert.equal(listResult.error.includes('ds-super-secret'), false)
    assert.match(listResult.error, /\[redacted\]/)

    const testResult = await testAdvisorModel({
      provider: 'deepseek',
      model: 'deepseek-flash',
      apiKey: 'ds-super-secret',
      fetchImpl: async () => Response.json({ error: { message } }, { status }),
    })
    assert.equal(testResult.ok, false)
    assert.equal(testResult.errorCode, expectedCode)
    assert.equal(testResult.error.includes('ds-super-secret'), false)
    assert.match(testResult.error, /\[redacted\]/)
  }
})

test('Gemini checks a Hydrogen-only key and excludes preview, deprecated and non-text models', async () => {
  const calls = []
  const fetchImpl = async (url, options) => {
    if (url.includes('?pageSize=')) return Response.json({ models: [
      { name: 'models/gemini-4-hydrogen-preview', supportedGenerationMethods: ['generateContent'] },
      { name: 'models/gemini-4-hydrogen', displayName: 'Deprecated', supportedGenerationMethods: ['generateContent'] },
      { name: 'models/gemini-4-flash', supportedGenerationMethods: ['embedContent'] },
      { name: 'models/gemini-4-hydrogen', supportedGenerationMethods: ['generateContent'] },
    ] })
    calls.push({ url, body: JSON.parse(options.body) })
    return Response.json({ candidates: [{ content: { parts: [{ text: '{"status":"ok"}' }] } }] })
  }
  const result = await testAdvisorModel({ provider: 'gemini', apiKey: 'fixture', fetchImpl })
  assert.equal(result.chronicleReady, true)
  assert.equal(calls.length, 1)
  assert.ok(calls[0].url.endsWith('/gemini-4-hydrogen:generateContent'))
  assert.equal(calls[0].body.generationConfig.thinkingConfig.thinkingLevel, 'LOW')
})

test('Gemini routing probe follows quality_first (Flash then Lite), conserve (Lite only), and Hydrogen-only fallback', async () => {
  const fullCatalog = [
    { name: 'models/gemini-3.8-flash', supportedGenerationMethods: ['generateContent'] },
    { name: 'models/gemini-3.5-flash-lite', supportedGenerationMethods: ['generateContent'] },
    { name: 'models/gemini-3.1-flash-lite', supportedGenerationMethods: ['generateContent'] },
    { name: 'models/gemini-4-hydrogen', supportedGenerationMethods: ['generateContent'] },
  ]
  const flashOnlyCatalog = [
    { name: 'models/gemini-3.8-flash', supportedGenerationMethods: ['generateContent'] },
  ]
  const flashAndHydrogenCatalog = [
    { name: 'models/gemini-3.8-flash', supportedGenerationMethods: ['generateContent'] },
    { name: 'models/gemini-4-hydrogen', supportedGenerationMethods: ['generateContent'] },
  ]
  const liteOnlyCatalog = [
    { name: 'models/gemini-3.5-flash-lite', supportedGenerationMethods: ['generateContent'] },
  ]
  const hydrogenOnlyCatalog = [
    { name: 'models/gemini-4-hydrogen', supportedGenerationMethods: ['generateContent'] },
  ]

  assert.deepEqual(selectGeminiRouteModels(fullCatalog, 'quality_first'), {
    routingMode: 'quality_first',
    candidates: ['gemini-3.8-flash', 'gemini-3.5-flash-lite', 'gemini-3.1-flash-lite'],
    alternateRoutingMode: undefined,
  })
  assert.deepEqual(selectGeminiRouteModels(fullCatalog, 'conserve'), {
    routingMode: 'conserve',
    candidates: ['gemini-3.5-flash-lite', 'gemini-3.1-flash-lite'],
    alternateRoutingMode: undefined,
  })
  assert.deepEqual(selectGeminiRouteModels(flashOnlyCatalog, 'conserve'), {
    routingMode: 'conserve',
    candidates: [],
    alternateRoutingMode: 'quality_first',
  })
  assert.deepEqual(selectGeminiRouteModels(flashAndHydrogenCatalog, 'conserve'), {
    routingMode: 'conserve',
    candidates: [],
    alternateRoutingMode: 'quality_first',
  })
  assert.deepEqual(selectGeminiRouteModels(liteOnlyCatalog, 'quality_first'), {
    routingMode: 'quality_first',
    candidates: ['gemini-3.5-flash-lite'],
    alternateRoutingMode: undefined,
  })
  assert.deepEqual(selectGeminiRouteModels(hydrogenOnlyCatalog, 'conserve'), {
    routingMode: 'conserve',
    candidates: ['gemini-4-hydrogen'],
    alternateRoutingMode: undefined,
  })

  // quality_first probes Flash first when both Flash and Lite exist.
  const qualityCalls = []
  const qualityOk = await testAdvisorModel({
    provider: 'gemini',
    apiKey: 'secret',
    modelRoutingMode: 'quality_first',
    fetchImpl: async url => {
      if (url.includes('?pageSize=')) return Response.json({ models: fullCatalog })
      qualityCalls.push(url)
      return Response.json({ candidates: [{ content: { parts: [{ text: '{"status":"ok"}' }] } }] })
    },
  })
  assert.equal(qualityOk.ok, true)
  assert.equal(qualityOk.model, 'gemini-3.8-flash')
  assert.equal(qualityOk.routingMode, 'quality_first')
  assert.deepEqual(qualityCalls, ['https://generativelanguage.googleapis.com/v1beta/models/gemini-3.8-flash:generateContent'])

  // quality_first falls back to Lite if Flash is rate limited (429), matching backend routing.
  const fallbackCalls = []
  const qualityFallback = await testAdvisorModel({
    provider: 'gemini',
    apiKey: 'secret',
    modelRoutingMode: 'quality_first',
    fetchImpl: async url => {
      if (url.includes('?pageSize=')) return Response.json({ models: fullCatalog })
      fallbackCalls.push(url)
      if (url.includes('/gemini-3.8-flash:generateContent')) {
        return Response.json({ error: { message: 'Quota exceeded' } }, { status: 429 })
      }
      return Response.json({ candidates: [{ content: { parts: [{ text: '{"status":"ok"}' }] } }] })
    },
  })
  assert.equal(qualityFallback.ok, true)
  assert.equal(qualityFallback.model, 'gemini-3.5-flash-lite')
  assert.deepEqual(fallbackCalls, [
    'https://generativelanguage.googleapis.com/v1beta/models/gemini-3.8-flash:generateContent',
    'https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent',
  ])

  // conserve probes Lite only when both Flash and Lite exist.
  const conserveCalls = []
  const conserveOk = await testAdvisorModel({
    provider: 'gemini',
    apiKey: 'secret',
    modelRoutingMode: 'conserve',
    fetchImpl: async url => {
      if (url.includes('?pageSize=')) return Response.json({ models: fullCatalog })
      conserveCalls.push(url)
      return Response.json({ candidates: [{ content: { parts: [{ text: '{"status":"ok"}' }] } }] })
    },
  })
  assert.equal(conserveOk.ok, true)
  assert.equal(conserveOk.model, 'gemini-3.5-flash-lite')
  assert.equal(conserveOk.routingMode, 'conserve')
  assert.deepEqual(conserveCalls, ['https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent'])

  // conserve with a Flash-only (or Flash + Hydrogen) catalog fails without silently switching or probing.
  for (const models of [flashOnlyCatalog, flashAndHydrogenCatalog]) {
    const generateCalls = []
    const unavailable = await testAdvisorModel({
      provider: 'gemini',
      apiKey: 'secret',
      modelRoutingMode: 'conserve',
      fetchImpl: async url => {
        if (url.includes('?pageSize=')) return Response.json({ models })
        generateCalls.push(url)
        return Response.json({ candidates: [{ content: { parts: [{ text: '{"status":"ok"}' }] } }] })
      },
    })
    assert.equal(unavailable.ok, false)
    assert.equal(unavailable.errorCode, 'PROVIDER_MODEL_NOT_FOUND')
    assert.equal(unavailable.routingMode, 'conserve')
    assert.equal(unavailable.alternateRoutingMode, 'quality_first')
    assert.match(unavailable.error, /Flash-Lite.*unavailable.*Flash/i)
    assert.deepEqual(generateCalls, [])
  }

  // Explicit quality_first check on the same Flash-only catalog succeeds.
  const explicitFlash = await testAdvisorModel({
    provider: 'gemini',
    apiKey: 'secret',
    modelRoutingMode: 'quality_first',
    fetchImpl: async url => url.includes('?pageSize=')
      ? Response.json({ models: flashOnlyCatalog })
      : Response.json({ candidates: [{ content: { parts: [{ text: '{"status":"ok"}' }] } }] }),
  })
  assert.equal(explicitFlash.ok, true)
  assert.equal(explicitFlash.model, 'gemini-3.8-flash')
  assert.equal(explicitFlash.routingMode, 'quality_first')

  // Hydrogen-only catalog works under conserve as well (neither Flash nor Lite exists).
  const hydrogenConserve = await testAdvisorModel({
    provider: 'gemini',
    apiKey: 'secret',
    modelRoutingMode: 'conserve',
    fetchImpl: async url => url.includes('?pageSize=')
      ? Response.json({ models: hydrogenOnlyCatalog })
      : Response.json({ candidates: [{ content: { parts: [{ text: '{"status":"ok"}' }] } }] }),
  })
  assert.equal(hydrogenConserve.ok, true)
  assert.equal(hydrogenConserve.model, 'gemini-4-hydrogen')
})

test('OpenRouter discovery keeps known token prices for null optional fees', async () => {
  const result = await discoverAdvisorModels({
    provider: 'openrouter',
    apiKey: 'secret',
    fetchImpl: async () => Response.json({
      data: [
        {
          id: 'paid-null-request',
          pricing: { prompt: '0.00000025', completion: '0.0000015', request: null, internal_reasoning: null },
        },
        {
          id: 'null-request:free',
          context_length: 32768,
          architecture: { output_modalities: ['text'] },
          pricing: { prompt: '0', completion: '0', request: null },
        },
        {
          id: 'null-reasoning:free',
          context_length: 32768,
          architecture: { output_modalities: ['text'] },
          pricing: { prompt: '0', completion: '0', request: '0', internal_reasoning: null },
        },
        {
          id: 'confirmed-zero:free',
          context_length: 32768,
          architecture: { output_modalities: ['text'] },
          pricing: { prompt: '0', completion: '0', request: '0', internal_reasoning: '0' },
        },
        {
          id: 'positive-plus-null:free',
          pricing: { prompt: '0', completion: '0', request: '0.05', internal_reasoning: null },
        },
      ],
    }),
  })
  assert.equal(result.ok, true)
  assert.deepEqual(result.models[0].pricing, { inputPerMillion: 0.25, outputPerMillion: 1.5 })
  assert.deepEqual(result.models[1].pricing, { inputPerMillion: 0, outputPerMillion: 0 })
  assert.deepEqual(result.models[2].pricing, { inputPerMillion: 0, outputPerMillion: 0 })
  assert.deepEqual(result.models[3].pricing, { inputPerMillion: 0, outputPerMillion: 0 })
  assert.equal(result.models[4].pricing, undefined)
})

test('unusable server addresses and an unreachable Gemini report what went wrong', async () => {
  const unreachable = async () => { throw new TypeError('fetch failed') }
  for (const baseUrl of ['provider.example/v1', 'http://provider.example/v1']) {
    const target = { provider: 'custom', baseUrl, model: 'model', fetchImpl: unreachable }
    assert.equal((await discoverAdvisorModels(target)).errorCode, 'PROVIDER_INVALID_URL')
    assert.equal((await testAdvisorModel(target)).errorCode, 'PROVIDER_INVALID_URL')
  }
  assert.equal((await discoverAdvisorModels({ provider: 'gemini', apiKey: 'key', fetchImpl: unreachable })).errorCode, 'PROVIDER_UNAVAILABLE')
})
