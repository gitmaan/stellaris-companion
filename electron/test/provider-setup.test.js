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
