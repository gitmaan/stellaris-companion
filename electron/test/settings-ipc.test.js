const assert = require('node:assert/strict')
const test = require('node:test')
const { serializeBoundCustomApiKey } = require('../main/advisorProviders')
const { registerSettingsIpcHandlers } = require('../main/ipc/settings')

function setup() {
  const handlers = new Map()
  const state = {
    advisorProvider: 'gemini',
    advisorBaseUrl: '',
    googleApiKey: 'saved-google-key',
    openRouterApiKey: 'saved-router-key',
    deepSeekApiKey: 'saved-deepseek-key',
    customProviderApiKey: serializeBoundCustomApiKey('saved-custom-key', 'https://custom.example'),
  }
  let pendingKey = 'browser-key'
  let failSave = false
  registerSettingsIpcHandlers({
    ipcMain: { handle: (channel, handler) => handlers.set(channel, handler) },
    validateSender: (event) => {
      if (event !== 'trusted') throw new Error('Untrusted sender')
    },
    getSettings: () => ({
      ...state,
      googleApiKey: '****...****',
      openRouterApiKey: '****...****',
      deepSeekApiKey: '****...****',
      customProviderApiKey: '****...****',
    }),
    getSettingsWithSecrets: async () => ({ ...state }),
    saveSettings: async (values) => {
      if (failSave) throw new Error('Storage unavailable')
      Object.assign(state, values)
    },
    onSettingsSaved: async () => {},
    testAdvisorModel: async (options) => options,
    discoverAdvisorModels: async (options) => options,
    openRouterOAuth: {
      getKey: (id) => {
        if (id !== 'pending-id' || !pendingKey) throw new Error('Expired')
        return pendingKey
      },
      discard: () => {
        pendingKey = null
      },
      connect: async () => ({ ok: true, credentialId: 'pending-id' }),
      cancel: () => {
        pendingKey = null
      },
    },
  })
  return {
    state,
    invoke: (name, values, sender = 'trusted') => handlers.get(name)(sender, values),
    failSave: () => {
      failSave = true
    },
  }
}

test('model checks resolve saved masked keys and respect explicit empty keys', async () => {
  const app = setup()
  for (const channel of ['advisor-provider:list-models', 'advisor-provider:test-model']) {
    assert.equal(
      (await app.invoke(channel, { provider: 'gemini', apiKey: '****...****' })).apiKey,
      'saved-google-key'
    )
    assert.equal((await app.invoke(channel, { provider: 'gemini', apiKey: '' })).apiKey, '')
    assert.equal(
      (await app.invoke(channel, { provider: 'deepseek', apiKey: '****...****' })).apiKey,
      'saved-deepseek-key'
    )
    assert.equal(
      (await app.invoke(channel, { provider: 'deepseek', apiKey: ' sk-fresh-ds ' })).apiKey,
      'sk-fresh-ds'
    )
    assert.equal((await app.invoke(channel, { provider: 'deepseek', apiKey: '' })).apiKey, '')
    assert.equal(
      (await app.invoke(channel, {
        provider: 'custom',
        baseUrl: 'https://custom.example/v1',
        apiKey: '****...****',
      })).apiKey,
      'saved-custom-key'
    )
    assert.equal(
      (await app.invoke(channel, { provider: 'openrouter', credentialId: 'pending-id' })).apiKey,
      'browser-key'
    )
    assert.equal(
      (await app.invoke(channel, { provider: 'openrouter', credentialId: 'bad-id' })).errorCode,
      'PROVIDER_AUTH_FAILED'
    )
    await assert.rejects(app.invoke(channel, {}, 'untrusted'), /Untrusted/)
  }
})

test('browser credentials are saved only when requested and are not exposed to the renderer', async () => {
  const app = setup()
  await app.invoke('advisor-provider:test-model', {
    provider: 'openrouter',
    credentialId: 'pending-id',
  })
  assert.equal(app.state.openRouterApiKey, 'saved-router-key')
  const result = await app.invoke('save-settings', {
    advisorProvider: 'openrouter',
    openRouterCredentialId: 'pending-id',
    openRouterApiKey: '',
  })
  assert.equal(app.state.openRouterApiKey, 'browser-key')
  assert.equal('openRouterCredentialId' in app.state, false)
  assert.equal(JSON.stringify(result).includes('browser-key'), false)
  assert.equal(
    (
      await app.invoke('advisor-provider:test-model', {
        provider: 'openrouter',
        credentialId: 'pending-id',
      })
    ).errorCode,
    'PROVIDER_AUTH_FAILED'
  )
})

test('failed persistence retains both the saved key and pending authorization for retry', async () => {
  const app = setup()
  app.failSave()
  await assert.rejects(
    app.invoke('save-settings', { openRouterCredentialId: 'pending-id' }),
    /Storage unavailable/
  )
  assert.equal(app.state.openRouterApiKey, 'saved-router-key')
  assert.equal(
    (
      await app.invoke('advisor-provider:test-model', {
        provider: 'openrouter',
        credentialId: 'pending-id',
      })
    ).apiKey,
    'browser-key'
  )
})

test('provider IPC binds stored custom keys to origin, isolates local providers, and strips OpenRouter baseUrl', async () => {
  const app = setup()
  for (const channel of ['advisor-provider:list-models', 'advisor-provider:test-model']) {
    // OpenRouter drops any attacker-supplied baseUrl override
    const routerCall = await app.invoke(channel, {
      provider: 'openrouter',
      baseUrl: 'https://attacker.example/v1',
      apiKey: '****...****',
    })
    assert.equal(routerCall.baseUrl, undefined)
    assert.equal(routerCall.apiKey, 'saved-router-key')

    // Local providers do not receive stored customProviderApiKey when apiKey is omitted or masked
    for (const localProvider of ['ollama', 'lm_studio']) {
      assert.equal(
        (await app.invoke(channel, { provider: localProvider })).apiKey,
        '',
      )
      assert.equal(
        (await app.invoke(channel, { provider: localProvider, apiKey: '****...****' })).apiKey,
        '',
      )
      // Explicit non-masked key is still respected when supplied
      assert.equal(
        (await app.invoke(channel, { provider: localProvider, apiKey: 'explicit-local-key' })).apiKey,
        'explicit-local-key',
      )
    }

    // Custom provider injects stored key only for its bound origin
    assert.equal(
      (await app.invoke(channel, {
        provider: 'custom',
        baseUrl: 'https://custom.example/v1',
        apiKey: '****...****',
      })).apiKey,
      'saved-custom-key',
    )
    assert.equal(
      (await app.invoke(channel, {
        provider: 'custom',
        baseUrl: 'https://attacker.example/v1',
        apiKey: '****...****',
      })).apiKey,
      '',
    )
  }

  // Omitting baseUrl for Ollama when a remote custom key is bound must NOT leak the remote key
  app.state.advisorProvider = 'ollama'
  app.state.advisorBaseUrl = 'https://remote-ollama.example/v1'
  app.state.customProviderApiKey = serializeBoundCustomApiKey('sk-remote-ollama', 'https://remote-ollama.example', 'ollama')
  for (const channel of ['advisor-provider:list-models', 'advisor-provider:test-model']) {
    // Switching to lm_studio without baseUrl must not borrow saved ollama baseUrl or key
    const lmCall = await app.invoke(channel, { provider: 'lm_studio', apiKey: '****...****' })
    assert.equal(lmCall.baseUrl, undefined)
    assert.equal(lmCall.apiKey, '')
    // Same saved provider with omitted baseUrl passes the exact saved URL to both lookup and transport
    const sameCall = await app.invoke(channel, { provider: 'ollama', apiKey: '****...****' })
    assert.equal(sameCall.baseUrl, 'https://remote-ollama.example/v1')
    assert.equal(sameCall.apiKey, 'sk-remote-ollama')
  }

  // Legacy plain-string secret requires explicit re-entry and is never sent to any endpoint
  app.state.customProviderApiKey = 'legacy-plain-custom-key'
  for (const channel of ['advisor-provider:list-models', 'advisor-provider:test-model']) {
    assert.equal(
      (await app.invoke(channel, {
        provider: 'custom',
        baseUrl: 'https://custom.example/v1',
        apiKey: '****...****',
      })).apiKey,
      '',
    )
  }
})

test('provider saves ignore unrelated drafts, empty fields, masks and inactive OAuth handles', async () => {
  for (const googleApiKey of ['typed-and-unverified', '', '****...****']) {
    const app = setup()
    const original = { ...app.state }
    await app.invoke('save-settings', {
      advisorProvider: 'deepseek', deepSeekApiKey: ' verified ',
      googleApiKey, customProviderApiKey: 'stale', openRouterApiKey: '',
      openRouterCredentialId: 'expired',
    })
    assert.deepEqual(app.state, { ...original, advisorProvider: 'deepseek', deepSeekApiKey: 'verified' })
    const checked = await app.invoke('advisor-provider:test-model', { provider: 'gemini' })
    assert.equal(checked.apiKey, original.googleApiKey)
    await app.invoke('save-settings', { advisorProvider: 'gemini', googleApiKey: '' })
    assert.equal(app.state.googleApiKey, original.googleApiKey)
    await app.invoke('save-settings', { googleApiKey: '' })
    assert.equal(app.state.googleApiKey, '')
  }
})

test('an expired browser approval cannot change the working provider or model', async () => {
  const app = setup()
  const original = { ...app.state }
  await assert.rejects(app.invoke('save-settings', {
    advisorProvider: 'openrouter', openRouterCredentialId: 'expired', advisorModel: 'test:free',
  }), /Expired/)
  assert.deepEqual(app.state, original)
})

test('Gemini model checks pass saved routing mode and honor explicit probe overrides without saving them', async () => {
  const app = setup()
  app.state.modelRoutingMode = 'conserve'
  for (const channel of ['advisor-provider:list-models', 'advisor-provider:test-model']) {
    const savedRoute = await app.invoke(channel, { provider: 'gemini', apiKey: '****...****' })
    assert.equal(savedRoute.modelRoutingMode, 'conserve')
    const explicitOverride = await app.invoke(channel, {
      provider: 'gemini',
      apiKey: '****...****',
      modelRoutingMode: 'quality_first',
    })
    assert.equal(explicitOverride.modelRoutingMode, 'quality_first')
    assert.equal(app.state.modelRoutingMode, 'conserve')
    const nonGemini = await app.invoke(channel, { provider: 'deepseek', apiKey: '****...****' })
    assert.equal('modelRoutingMode' in nonGemini, false)
  }
})
