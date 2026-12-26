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
  assert.equal('modelRoutingMode' in setup.verifiedProviderSettings('gemini', { ...draft, apiKey: 'gem' }), false)
  assert.equal(setup.verifiedProviderSettings('gemini', { ...draft, apiKey: 'gem' }, false, 'quality_first').modelRoutingMode, 'quality_first')
  assert.equal('modelRoutingMode' in setup.verifiedProviderSettings('deepseek', { ...draft, apiKey: 'ds' }, false, 'quality_first'), false)
})

test('free setup skips moving aliases, missing prices and non-text models', () => {
  const model = { id: 'text:free', pricing: { inputPerMillion: 0, outputPerMillion: 0 }, outputModalities: ['text'], contextLength: 32768 }
  const unavailable = [{ ...model, updatePolicy: 'latest_stable' }, { ...model, pricing: undefined },
    { ...model, outputModalities: ['image'] }, { ...model, contextLength: 8192 }, { ...model, id: 'openrouter/free' }]
  assert.equal(setup.freeTextModel(unavailable), undefined)
  assert.equal(setup.freeTextModel([...unavailable, model]), model)
})

test('Chronicle resume is offered only for paused automatic modes on eligible providers, including ChatGPT', () => {
  const pausedBalanced = { chronicleRefreshMode: 'manual', pausedChronicleMode: 'balanced' }
  const pausedEnhanced = { chronicleRefreshMode: 'manual', pausedChronicleMode: 'enhanced' }
  const intentionalManual = { chronicleRefreshMode: 'manual', pausedChronicleMode: null }
  const alreadyAutomatic = { chronicleRefreshMode: 'balanced', pausedChronicleMode: 'balanced' }

  assert.equal(setup.resumableChronicleMode(pausedBalanced, 'chatgpt'), 'balanced')
  assert.equal(setup.resumableChronicleMode(pausedEnhanced, 'gemini', { chronicleReady: true }), 'enhanced')
  assert.equal(setup.resumableChronicleMode(pausedBalanced, 'openrouter', { model: 'anthropic/claude-sonnet-5.5', chronicleReady: true }), 'balanced')
  assert.equal(setup.resumableChronicleMode(pausedBalanced, 'openrouter', { model: 'text:free', chronicleReady: true }), null)
  assert.equal(setup.resumableChronicleMode(pausedBalanced, 'ollama', { model: 'local', advisorOnly: true }), null)
  assert.equal(setup.resumableChronicleMode(pausedBalanced, 'custom', { model: 'local', chronicleReady: false }), null)
  assert.equal(setup.resumableChronicleMode(pausedBalanced, 'gemini', { manualChronicle: true }), null)
  assert.equal(setup.resumableChronicleMode(intentionalManual, 'chatgpt'), null)
  assert.equal(setup.resumableChronicleMode(intentionalManual, 'gemini', { chronicleReady: true }), null)
  assert.equal(setup.resumableChronicleMode(alreadyAutomatic, 'chatgpt'), null)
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

test('typing into a masked key field starts a new key instead of extending the mask', () => {
  const mask = 'AIza...wxyz'
  assert.equal(setup.replaceMaskedKey(mask, `${mask}NEWKEY`), 'NEWKEY')
  assert.equal(setup.replaceMaskedKey(mask, `NEWKEY${mask}`), 'NEWKEY')
  assert.equal(setup.replaceMaskedKey(mask, 'AIzaNEWKEY'), 'AIzaNEWKEY')
  assert.equal(setup.replaceMaskedKey(mask, 'AIza...wxy'), '')
  assert.equal(setup.replaceMaskedKey(mask, mask), mask)
  assert.equal(setup.replaceMaskedKey('...', '...K'), 'K')
  assert.equal(setup.replaceMaskedKey('', 'a...b'), 'a...b')
})

test('pasting or typing inside a masked key keeps an unambiguous insertion and clears ambiguous or partial edits', () => {
  const mask = 'AIza...wxyz'
  // Paste mid-mask
  assert.equal(setup.replaceMaskedKey(mask, 'AIzaNEWKEY...wxyz'), 'NEWKEY')
  assert.equal(setup.replaceMaskedKey(mask, 'AIza.NEWKEY..wxyz'), 'NEWKEY')
  assert.equal(setup.replaceMaskedKey(mask, 'AIza...NEWKEYwxyz'), 'NEWKEY')
  // Single character typed mid-mask
  assert.equal(setup.replaceMaskedKey(mask, 'AIzaK...wxyz'), 'K')
  assert.equal(setup.replaceMaskedKey(mask, 'AIza.K..wxyz'), 'K')
  assert.equal(setup.replaceMaskedKey('...', '.K..'), 'K')
  // Ambiguous paste (could be inserted at two positions with different rotations)
  assert.equal(setup.replaceMaskedKey(mask, 'AIza...wNEWwxyz'), '')
  assert.equal(setup.replaceMaskedKey(mask, 'AIzaNEWa...wxyz'), '')
  // Partial deletion or replacement leaving mask dots behind
  assert.equal(setup.replaceMaskedKey(mask, 'AIza...wxy'), '')
  assert.equal(setup.replaceMaskedKey(mask, 'AIza..wxyz'), '')
  assert.equal(setup.replaceMaskedKey(mask, 'AINEWKEY...wxyz'), '')
})
