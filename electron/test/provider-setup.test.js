const test = require('node:test')
const assert = require('node:assert/strict')
const ts = require('../renderer/node_modules/typescript')
const fs = require('node:fs')
const path = require('node:path')

const setup = {}
const source = fs.readFileSync(path.join(__dirname, '../renderer/lib/providerSetup.ts'), 'utf8')
const { outputText } = ts.transpileModule(source, { compilerOptions: {
  module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022,
} })
new Function('exports', outputText)(setup)

test('a verified setup omits blanks and masks, prioritizes approval and scopes each key', () => {
  const draft = { model: ' model ', baseUrl: ' https://local.example/v1 ', apiKey: '  ' }
  const saved = { advisorProvider: 'custom', advisorModel: 'model', advisorBaseUrl: 'https://local.example/v1' }
  for (const apiKey of ['  ', '...', 'abcd...efgh']) {
    assert.deepEqual(setup.verifiedProviderSettings('custom', { ...draft, apiKey }), saved)
  }
  assert.deepEqual(setup.verifiedProviderSettings('openrouter', { ...draft, apiKey: 'draft', credentialId: 'approval' }),
    { ...saved, advisorProvider: 'openrouter', openRouterCredentialId: 'approval' })
  assert.deepEqual(setup.verifiedProviderSettings('custom', { ...draft, apiKey: ' key ' }, true),
    { ...saved, customProviderApiKey: 'key', chronicleRefreshMode: 'manual' })
  assert.equal(setup.verifiedProviderSettings('openrouter', { ...draft, model: 'text:free' }).chronicleRefreshMode, 'manual')
})

test('free setup skips moving aliases, missing prices and non-text models', () => {
  const model = { id: 'text:free', pricing: { inputPerMillion: 0, outputPerMillion: 0 }, outputModalities: ['text'], contextLength: 32768 }
  const unavailable = [{ ...model, updatePolicy: 'latest_stable' }, { ...model, pricing: undefined },
    { ...model, outputModalities: ['image'] }, { ...model, contextLength: 8192 }, { ...model, id: 'openrouter/free' }]
  assert.equal(setup.freeTextModel(unavailable), undefined)
  assert.equal(setup.freeTextModel([...unavailable, model]), model)
})

test('a locked key affects only its own provider, never a local app or ChatGPT', () => {
  const fields = { gemini: 'googleApiKey', custom: 'customProviderApiKey', openrouter: 'openRouterApiKey', deepseek: 'deepSeekApiKey' }
  for (const [locked, field] of Object.entries(fields)) {
    const settings = { secretStorageReadFailed: true, [field]: '...' }
    for (const provider of [...Object.keys(fields), 'ollama', 'lm_studio', 'chatgpt']) {
      assert.equal(setup.providerKeyLocked(provider, settings), locked === provider)
    }
    assert.equal(setup.providerKeyLocked(locked, { ...settings, secretStorageReadFailed: false }), false)
  }
})

test('provider summary separates the saved selection from live readiness', () => {
  const local = { advisorProvider: 'ollama', advisorModel: 'local' }
  assert.equal(setup.hasProviderSelection({ advisorProvider: 'gemini', googleApiKeySet: false }), false)
  assert.equal(setup.hasProviderSelection({ advisorProvider: 'gemini', googleApiKeySet: true }), true)
  assert.equal(setup.hasProviderSelection(local), true)
  const failed = { advisor_configured: false, advisor_provider: 'ollama', advisor_model_display: 'Old model' }
  for (const health of [null, { ...failed, connected: false }, { ...failed, advisor_provider: 'custom' }]) {
    assert.deepEqual(setup.providerSummary(local, health, null), { model: 'local', reconnect: false })
  }
  assert.equal(setup.providerSummary(local, failed, null).reconnect, true)
  const chatgpt = { advisorProvider: 'chatgpt', advisorModel: 'saved' }
  assert.equal(setup.providerSummary(chatgpt, null, null).reconnect, false)
  assert.equal(setup.providerSummary(chatgpt, null, { ready: false }).reconnect, true)
  assert.deepEqual(setup.providerSummary(chatgpt, null, { ready: true, account: { modelName: 'Current' } }), { model: 'Current', reconnect: false })
})

test('a fresh health check supersedes cached replay but never a newer event or unmount', async () => {
  for (const mode of ['cached', 'live', 'closed']) {
    const received = []
    let push
    const api = {
      onBackendStatus(callback) {
        push = callback
        push('cached')
        return () => { push = null }
      },
      backend: { health: async () => ({ ok: true, data: 'fetched' }) },
    }
    const unsubscribe = setup.observeProviderHealth(api, value => received.push(value))
    if (mode === 'live') push('live')
    if (mode === 'closed') unsubscribe()
    await new Promise(resolve => setImmediate(resolve))
    if (mode !== 'closed') unsubscribe()
    assert.deepEqual(received, { cached: ['cached', 'fetched'], live: ['cached', 'live'], closed: ['cached'] }[mode])
    assert.equal(push, null)
  }
})
