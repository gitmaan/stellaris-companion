import type { BackendStatusEvent } from '../hooks/useBackend'
import type { ChatGPTStatus } from '../global'
import type { AdvisorProvider, ModelRoutingMode, Settings } from '../hooks/useSettings'

type Providers = NonNullable<Window['electronAPI']>['advisorProviders']
export type ProviderModel = NonNullable<Awaited<ReturnType<Providers['listModels']>>['models']>[number]
export type ProviderCheck = Awaited<ReturnType<Providers['testModel']>>
export type ProviderSettings = Partial<Settings> & { openRouterCredentialId?: string }
export type PausedChronicleMode = 'balanced' | 'enhanced'

// Never choose a moving alias, a router, or a model with incomplete pricing for free setup.
export function freeTextModel(models: ProviderModel[]) {
  return models.find(model => model.id.endsWith(':free') && !model.updatePolicy
    && model.pricing?.inputPerMillion === 0 && model.pricing.outputPerMillion === 0
    && (model.contextLength ?? 0) >= 32768 && model.outputModalities?.includes('text'))
}

// A saved key is shown as a short mask. Typing or pasting into that field starts a new key.
export function replaceMaskedKey(previous: string, next: string) {
  if (!previous.includes('...') || next === previous) return next
  if (next.includes(previous)) return next.replace(previous, '')
  if (!next.includes('..')) return next
  // Text added inside the mask starts the new key. If its position is ambiguous, or
  // part of the mask was removed, there is no usable key to keep.
  const added = next.length - previous.length
  const candidates = new Set<string>()
  for (let at = 1; added > 0 && at < previous.length; at += 1) {
    if (next.startsWith(previous.slice(0, at)) && next.endsWith(previous.slice(at))) candidates.add(next.slice(at, at + added))
  }
  return candidates.size === 1 ? [...candidates][0] : ''
}

export function providerOrigin(url: string) {
  try { return new URL(url.trim()).origin } catch { return null }
}

export function requiresManualChronicle(provider: AdvisorProvider, model: string) {
  return provider === 'openrouter' && model.trim().endsWith(':free')
}

export function resumableChronicleMode(
  settings: Partial<Settings> | null | undefined,
  provider: AdvisorProvider,
  options: { model?: string; advisorOnly?: boolean; chronicleReady?: boolean; manualChronicle?: boolean } = {},
): PausedChronicleMode | null {
  const paused = settings?.pausedChronicleMode
  if (paused !== 'balanced' && paused !== 'enhanced') return null
  if (settings?.chronicleRefreshMode && settings.chronicleRefreshMode !== 'manual') return null
  if (options.advisorOnly || options.manualChronicle || options.chronicleReady === false) return null
  return requiresManualChronicle(provider, options.model || '') ? null : paused
}

// A check applies to one destination and one key. Never spread the form's other
// drafts into this patch. Only a separate Remove key action submits a blank key.
export function verifiedProviderSettings(
  provider: AdvisorProvider,
  draft: { model: string; baseUrl: string; apiKey: string; credentialId?: string },
  advisorOnly = false,
  modelRoutingMode?: ModelRoutingMode,
): ProviderSettings {
  const model = provider === 'gemini' ? '' : draft.model.trim()
  const values: ProviderSettings = {
    advisorProvider: provider,
    advisorModel: model,
    advisorBaseUrl: draft.baseUrl.trim(),
  }
  if (advisorOnly || requiresManualChronicle(provider, model)) values.chronicleRefreshMode = 'manual'
  if (provider === 'gemini' && modelRoutingMode) values.modelRoutingMode = modelRoutingMode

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

export function hasProviderSelection(settings: Settings) {
  // Gemini is the default even on a fresh installation.
  return settings.advisorProvider !== 'gemini' || settings.googleApiKeySet
}

export function providerKeyLocked(provider: AdvisorProvider, settings?: Partial<Settings> | null) {
  if (!settings?.secretStorageReadFailed) return false
  switch (provider) {
    case 'gemini': return settings.googleApiKey === '...'
    case 'deepseek': return settings.deepSeekApiKey === '...'
    case 'openrouter': return settings.openRouterApiKey === '...'
    case 'custom': return settings.customProviderApiKey === '...'
    default: return false // Local servers use no key. ChatGPT has its own account status.
  }
}

export function providerSummary(settings: Settings, health: BackendStatusEvent | null, chatgpt: ChatGPTStatus | null) {
  const provider = settings.advisorProvider
  // Ignore stale status during a provider switch or backend restart.
  const active = health?.advisor_provider === provider && health.connected !== false ? health : null
  const model = (provider === 'chatgpt' && (chatgpt?.account?.modelName || chatgpt?.model))
    || active?.advisor_model_display || settings.advisorModel || active?.advisor_model
  const reconnect = providerKeyLocked(provider, settings) || active?.advisor_configured === false
    || (provider === 'chatgpt' && chatgpt?.ready === false)
    || (provider === 'custom' && Boolean(settings.customApiKeyNeedsReentry))
    || (provider === 'openrouter' && !settings.openRouterApiKeySet)
    || (provider === 'deepseek' && !settings.deepSeekApiKeySet)
  return { model, reconnect }
}

export function observeProviderHealth(
  api: NonNullable<Window['electronAPI']>,
  setHealth: (status: BackendStatusEvent | null) => void,
) {
  let acceptFetch = false
  const unsubscribe = api.onBackendStatus(status => {
    acceptFetch = false
    setHealth(status)
  })
  // Registration can replay the last status synchronously. Only a newer
  // event during the fetch should take precedence over the fresh result.
  acceptFetch = true
  void api.backend.health().then(result => {
    if (acceptFetch) setHealth(result.ok ? result.data : null)
  }).catch(() => { if (acceptFetch) setHealth(null) })
  return () => { acceptFetch = false; unsubscribe() }
}
