import type { AdvisorProvider, Settings } from '../hooks/useSettings'

type Providers = NonNullable<Window['electronAPI']>['advisorProviders']
export type ProviderModel = NonNullable<Awaited<ReturnType<Providers['listModels']>>['models']>[number]
export type ProviderCheck = Awaited<ReturnType<Providers['testModel']>>
export type ProviderSettings = Partial<Settings> & { openRouterCredentialId?: string }

// Never choose a moving alias, a router, or a model with incomplete pricing for free setup.
export function freeTextModel(models: ProviderModel[]) {
  return models.find(model => model.id.endsWith(':free') && !model.updatePolicy
    && model.pricing?.inputPerMillion === 0 && model.pricing.outputPerMillion === 0
    && (model.contextLength ?? 0) >= 32768 && model.outputModalities?.includes('text'))
}

export function providerOrigin(url: string) {
  try { return new URL(url.trim()).origin } catch { return null }
}

export function requiresManualChronicle(provider: AdvisorProvider, model: string) {
  return provider === 'openrouter' && model.trim().endsWith(':free')
}

// A check applies to one destination and one key. Never spread the form's other
// drafts into this patch. Only a separate Remove key action submits a blank key.
export function verifiedProviderSettings(
  provider: AdvisorProvider,
  draft: { model: string; baseUrl: string; apiKey: string; credentialId?: string },
  advisorOnly = false,
): ProviderSettings {
  const model = provider === 'gemini' ? '' : draft.model.trim()
  const values: ProviderSettings = {
    advisorProvider: provider,
    advisorModel: model,
    advisorBaseUrl: draft.baseUrl.trim(),
  }
  if (advisorOnly || requiresManualChronicle(provider, model)) values.chronicleRefreshMode = 'manual'

  const key = draft.apiKey.trim()
  if (provider === 'openrouter' && draft.credentialId) {
    values.openRouterCredentialId = draft.credentialId
  } else if (key && !key.includes('...')) {
    if (provider === 'gemini') values.googleApiKey = key
    else if (provider === 'deepseek') values.deepSeekApiKey = key
    else if (provider === 'openrouter') values.openRouterApiKey = key
    else if (provider !== 'chatgpt') values.customProviderApiKey = key
  }
  return values
}
