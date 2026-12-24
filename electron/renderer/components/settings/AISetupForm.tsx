import { useEffect, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import type { AdvisorProvider, ModelRoutingMode, Settings } from '../../hooks/useSettings'
import { useChatGPT } from '../../hooks/useChatGPT'
import {
  freeTextModel, providerOrigin as getUrlOrigin, replaceMaskedKey, requiresManualChronicle, resumableChronicleMode,
  verifiedProviderSettings,
  type ProviderCheck as CheckResult, type ProviderModel as Model, type ProviderSettings,
} from '../../lib/providerSetup'
import { getAdvisorProviderName } from '../../lib/providerName'
import { HUDButton } from '../hud/HUDButton'
import { HUDInput } from '../hud/HUDInput'
import { HUDSelect } from '../hud/HUDForm'
import { HUDMicro } from '../hud/HUDText'
import { AdvisorProviderChooser } from './AdvisorProviderChooser'
import { ProviderStorageNotice } from './ProviderStorageNotice'
import ChatGPTConnection from '../ChatGPTConnection'

export type AISetupValues = Pick<
  Settings,
  | 'advisorProvider'
  | 'advisorModel'
  | 'advisorBaseUrl'
  | 'googleApiKey'
  | 'openRouterApiKey'
  | 'deepSeekApiKey'
  | 'customProviderApiKey'
> & { openRouterCredentialId?: string }
interface Props {
  active: boolean
  onBack?: () => void
  initialSettings?: Partial<Settings> | null
  onSave: (values: ProviderSettings) => Promise<boolean>
  onSaved?: () => void
  onProviderChange?: (provider: AdvisorProvider) => void
  onChatGPTActivated?: () => Promise<void>
}

function initialValues(settings?: Partial<Settings> | null): AISetupValues {
  return {
    advisorProvider: settings?.advisorProvider || 'gemini',
    advisorModel: settings?.advisorModel || '',
    advisorBaseUrl: settings?.advisorBaseUrl || '',
    googleApiKey: settings?.googleApiKey || '',
    openRouterApiKey: settings?.openRouterApiKey || '',
    deepSeekApiKey: settings?.deepSeekApiKey || '',
    customProviderApiKey: settings?.customProviderApiKey || '',
  }
}
const errorKeys: Record<string, string> = {
  PROVIDER_AUTH_FAILED: 'providerAuthFailed',
  PROVIDER_MODEL_NOT_FOUND: 'providerModelNotFound',
  PROVIDER_INVALID_URL: 'providerInvalidUrl',
  PROVIDER_UNAVAILABLE: 'providerUnavailable',
  PROVIDER_TIMEOUT: 'providerTimeout',
  PROVIDER_RATE_LIMITED: 'providerRateLimited',
  PROVIDER_BILLING_FAILED: 'providerBillingFailed',
  PROVIDER_CONTEXT_LIMIT: 'providerContextLimit',
  PROVIDER_INVALID_RESPONSE: 'providerInvalidResponse',
  PROVIDER_EMPTY_RESPONSE: 'providerEmptyResponse',
  PROVIDER_REQUEST_FAILED: 'providerRequestFailed',
}

export function AISetupForm({
  active,
  onBack,
  initialSettings,
  onSave,
  onSaved,
  onProviderChange,
  onChatGPTActivated,
}: Props) {
  const { t, i18n } = useTranslation()
  const { status: chatgptStatus } = useChatGPT()
  const [values, setValues] = useState(() => initialValues(initialSettings))
  const [dirty, setDirty] = useState(false)
  const [chatGPTBusy, setChatGPTBusy] = useState(false)
  const [chatGPTActivated, setChatGPTActivated] = useState(false)
  const [models, setModels] = useState<Model[]>([])
  const [freeMode, setFreeMode] = useState(false)
  const [allModels, setAllModels] = useState(true)
  const [catalogStatus, setCatalogStatus] = useState<'unchecked' | 'loaded' | 'failed'>('unchecked')
  const [search, setSearch] = useState('')
  const [manualKey, setManualKey] = useState(false)
  const [busy, setBusy] = useState<'models' | 'check' | 'browser' | null>(null)
  const [result, setResult] = useState<CheckResult | null>(null)
  const [limited, setLimited] = useState<CheckResult | null>(null)
  const [pendingRoutingMode, setPendingRoutingMode] = useState<ModelRoutingMode | null>(null)
  const [notice, setNotice] = useState('')
  const [savedCustomOrigin, setSavedCustomOrigin] = useState<string | null>(() =>
    initialSettings?.advisorProvider === 'custom'
      ? getUrlOrigin(initialSettings.advisorBaseUrl || '')
      : null,
  )
  const [savedCustomKeyPresent, setSavedCustomKeyPresent] = useState<boolean>(() =>
    Boolean(initialSettings?.customProviderApiKeySet || initialSettings?.customProviderApiKey?.includes('...')),
  )
  const [customKeyClearedNotice, setCustomKeyClearedNotice] = useState(false)
  const [customKeyNeedsReentry, setCustomKeyNeedsReentry] = useState<boolean>(() =>
    Boolean(initialSettings?.customApiKeyNeedsReentry),
  )
  const request = useRef(0)
  const mounted = useRef(true)
  const browserPending = useRef(false)
  const provider = values.advisorProvider
  const isLocal = provider === 'ollama' || provider === 'lm_studio'
  const keyField =
    provider === 'gemini'
      ? 'googleApiKey'
      : provider === 'openrouter'
        ? 'openRouterApiKey'
        : provider === 'deepseek'
          ? 'deepSeekApiKey'
          : 'customProviderApiKey'
  const apiKey = isLocal ? '' : values[keyField]
  const hasKey = Boolean(
    apiKey.trim() || (provider === 'openrouter' && values.openRouterCredentialId)
  )
  const api = window.electronAPI?.advisorProviders
  const pausedMode = initialSettings?.pausedChronicleMode
  const detachedKey = Boolean(initialSettings?.customApiKeyDetached)

  useEffect(() => {
    mounted.current = true
    return () => {
      mounted.current = false
      request.current += 1
      if (browserPending.current) void window.electronAPI?.advisorProviders.cancelOpenRouter()
    }
  }, [])

  useEffect(() => {
    if (!active && !busy && !chatGPTBusy && !dirty) onBack?.()
  }, [active, busy, chatGPTBusy, dirty, onBack])

  useEffect(() => {
    setResult((current) =>
      current?.alternateRoutingMode && current.routingMode !== initialSettings?.modelRoutingMode
        ? null
        : current,
    )
  }, [initialSettings?.modelRoutingMode])

  const change = (next: Partial<AISetupValues>) => {
    setDirty(true)
    request.current += 1
    setResult(null)
    setLimited(null)
    setPendingRoutingMode(null)
    setNotice('')
    if (
      next.advisorProvider ||
      next.advisorBaseUrl !== undefined ||
      next.openRouterApiKey !== undefined ||
      next.deepSeekApiKey !== undefined ||
      next.customProviderApiKey !== undefined
    ) {
      setModels([])
      setCatalogStatus('unchecked')
    }
    if (next.advisorProvider && next.advisorProvider !== provider) {
      setChatGPTActivated(false)
      setFreeMode(false)
      next.advisorModel = ''
      next.advisorBaseUrl = ''
      setAllModels(true)
      setSearch('')
      setCustomKeyClearedNotice(false)
      setCustomKeyNeedsReentry(false)
      onProviderChange?.(next.advisorProvider)
    }
    if (provider === 'custom' && next.advisorBaseUrl !== undefined) {
      const origin = getUrlOrigin(next.advisorBaseUrl)
      if (origin !== getUrlOrigin(values.advisorBaseUrl)) {
        // A typed draft must never follow a switch to a different server.
        next.customProviderApiKey = ''
        setCustomKeyClearedNotice(!next.advisorProvider && origin !== savedCustomOrigin
          && (savedCustomKeyPresent || Boolean(values.customProviderApiKey)))
      }
    }
    if (next.customProviderApiKey !== undefined && next.customProviderApiKey.trim() && !next.customProviderApiKey.includes('...')) {
      setCustomKeyClearedNotice(false)
      setCustomKeyNeedsReentry(false)
    }
    if (
      next.openRouterApiKey !== undefined ||
      (next.advisorProvider && next.advisorProvider !== provider)
    ) {
      next.openRouterCredentialId = undefined
      if (browserPending.current) {
        void api?.cancelOpenRouter()
        browserPending.current = false
      }
    }
    setValues((current) => ({ ...current, ...next }))
  }

  const config = (draft = values) => ({
    provider: draft.advisorProvider,
    baseUrl: draft.advisorBaseUrl,
    model: draft.advisorModel,
    apiKey:
      draft.advisorProvider === 'gemini'
        ? draft.googleApiKey
        : draft.advisorProvider === 'openrouter'
          ? draft.openRouterApiKey
          : draft.advisorProvider === 'deepseek'
            ? draft.deepSeekApiKey
            : draft.advisorProvider === 'custom'
              ? draft.customProviderApiKey.trim() || undefined
              : undefined,
    credentialId: draft.advisorProvider === 'openrouter' ? draft.openRouterCredentialId : undefined,
  })

  function showCheckFailure(failure: CheckResult, credentialId?: string) {
    if (credentialId && failure.errorCode === 'PROVIDER_AUTH_FAILED') {
      browserPending.current = false
      void api?.cancelOpenRouter()
      setValues(current => ({ ...current, openRouterCredentialId: undefined }))
      setResult({ ok: false, errorCode: 'CONNECTION_FAILED' })
      return
    }
    setResult({ ...failure, ok: false })
  }

  const findModels = async (draft = values, freeOnly = false) => {
    if (!api) return
    const id = ++request.current
    setBusy('models')
    setFreeMode(freeOnly)
    if (freeOnly) {
      setValues(current => ({ ...current, advisorModel: '' }))
      setModels([])
      setSearch('')
      setAllModels(true)
    }
    setResult(null)
    setLimited(null)
    setNotice('')
    setCatalogStatus('unchecked')
    try {
      const found = await api.listModels(config(draft))
      if (!mounted.current || id !== request.current) return
      if (!found.ok) {
        setCatalogStatus('failed')
        showCheckFailure(found, draft.openRouterCredentialId)
        return
      }
      const available = found.models || []
      if (freeOnly) {
        const free = freeTextModel(available)
        if (!free) {
          setResult({ ok: false, errorCode: 'FREE_UNAVAILABLE' })
          return
        }
        setModels([free])
        setDirty(true)
        setValues(current => ({ ...current, advisorModel: free.id }))
        setCatalogStatus('loaded')
        return
      }
      setModels(available)
      setCatalogStatus('loaded')
      // The main process resolves the shared recommendations against this catalog.
      const suggested = available.find((model) => model.id === found.suggestedModel)
        || (available.length === 1 ? available[0] : null)
      if (suggested && !draft.advisorModel) {
        setDirty(true)
        setValues((current) => ({ ...current, advisorModel: suggested.id }))
      }
      setNotice(available.length ? 'chooseModel' : 'noModels')
    } catch {
      if (mounted.current && id === request.current) {
        setCatalogStatus('failed')
        setResult({ ok: false, errorCode: 'PROVIDER_UNAVAILABLE' })
      }
    } finally {
      if (mounted.current && id === request.current) setBusy(null)
    }
  }

  // Starting another sign-in discards the previous one, so fall back to the saved key.
  const dropBrowserCredential = () => setValues(current => ({
    ...current,
    openRouterCredentialId: undefined,
    openRouterApiKey: current.openRouterApiKey || initialSettings?.openRouterApiKey || '',
  }))

  const connectBrowser = async (freeOnly = false) => {
    if (!api) return
    const id = ++request.current
    browserPending.current = true
    setBusy('browser')
    setResult(null)
    setLimited(null)
    setNotice('')
    try {
      const connected = await api.connectOpenRouter()
      if (!mounted.current || id !== request.current) return
      if (!connected.ok || !connected.credentialId) {
        browserPending.current = false
        dropBrowserCredential()
        setResult({ ok: false, errorCode: connected.errorCode || 'CONNECTION_FAILED' })
        return
      }
      const draft = {
        ...values,
        openRouterCredentialId: connected.credentialId,
        openRouterApiKey: '',
        advisorModel: freeOnly ? '' : values.advisorModel,
      }
      setDirty(true)
      setValues(draft)
      await findModels(draft, freeOnly)
    } catch {
      if (mounted.current && id === request.current)
        setResult({ ok: false, errorCode: 'CONNECTION_FAILED' })
    } finally {
      if (mounted.current && id === request.current) setBusy(null)
    }
  }

  const cancelBrowser = () => {
    request.current += 1
    browserPending.current = false
    void api?.cancelOpenRouter()
    dropBrowserCredential()
    setBusy(null)
    setResult({ ok: false, errorCode: 'CONNECTION_CANCELLED' })
  }

  const checkAndSave = async (overrideRoutingMode?: ModelRoutingMode) => {
    if (!api) return
    if ((provider !== 'gemini' && !values.advisorModel.trim()) ||
        (freeMode && freeTextModel(models)?.id !== values.advisorModel)) {
      await findModels(values, freeMode)
      return
    }
    const id = ++request.current
    const effectiveRoutingMode = provider === 'gemini'
      ? (overrideRoutingMode ?? pendingRoutingMode ?? undefined)
      : undefined
    const confirmAdvisorOnly = Boolean(limited && !overrideRoutingMode)
    setBusy('check')
    setResult(null)
    setLimited(null)
    setNotice('')
    try {
      const checked = confirmAdvisorOnly && limited
        ? limited
        : await api.testModel({
            ...config(),
            ...(effectiveRoutingMode ? { modelRoutingMode: effectiveRoutingMode } : {}),
          })
      if (!mounted.current || id !== request.current) return
      if (!checked.ok || checked.advisorReady === false) {
        setPendingRoutingMode(null)
        showCheckFailure(checked, values.openRouterCredentialId)
        return
      }
      if (!confirmAdvisorOnly && !checked.chronicleReady) {
        setLimited(checked)
        setPendingRoutingMode(effectiveRoutingMode ?? null)
        return
      }
      const saved = await onSave(verifiedProviderSettings(provider, {
        model: values.advisorModel,
        baseUrl: values.advisorBaseUrl,
        apiKey,
        credentialId: values.openRouterCredentialId,
      }, confirmAdvisorOnly, effectiveRoutingMode))
      if (!mounted.current || id !== request.current) return
      if (!saved) {
        setPendingRoutingMode(null)
        setResult({ ok: false, errorCode: 'SAVE_FAILED' })
        return
      }
      setPendingRoutingMode(null)
      browserPending.current = false
      const settings = (await window.electronAPI?.getSettings()) as Settings
      if (!mounted.current || id !== request.current) return
      setValues(initialValues(settings))
      setDirty(false)
      setSavedCustomOrigin(
        settings?.advisorProvider === 'custom' ? getUrlOrigin(settings.advisorBaseUrl || '') : null,
      )
      setSavedCustomKeyPresent(
        Boolean(settings?.customProviderApiKeySet || settings?.customProviderApiKey?.includes('...')),
      )
      setCustomKeyClearedNotice(false)
      setCustomKeyNeedsReentry(Boolean(settings?.customApiKeyNeedsReentry))
      setResult({ ...checked, chronicleReady: Boolean(checked.chronicleReady) })
      onSaved?.()
    } catch {
      if (mounted.current && id === request.current)
        setResult({ ok: false, errorCode: 'SAVE_FAILED' })
    } finally {
      if (mounted.current && id === request.current) setBusy(null)
    }
  }

  const resumeChronicle = async () => {
    if (!pausedMode || busy) return
    setBusy('check')
    try {
      if (!await onSave({ chronicleRefreshMode: pausedMode })) setNotice('saveFailed')
    } finally {
      if (mounted.current) setBusy(null)
    }
  }

  const removeSavedKey = async () => {
    const id = ++request.current
    setBusy('check')
    setResult(null)
    setLimited(null)
    setNotice('')
    try {
      const saved = await onSave({ [keyField]: '' })
      if (!mounted.current || id !== request.current) return
      if (!saved) {
        setResult({ ok: false, errorCode: 'SAVE_FAILED' })
        return
      }
      if (browserPending.current) {
        void api?.cancelOpenRouter()
        browserPending.current = false
      }
      setValues((current) => ({ ...current, [keyField]: '', openRouterCredentialId: undefined }))
      setModels([])
      setFreeMode(false)
      if (provider === 'custom') {
        setSavedCustomKeyPresent(false)
        setCustomKeyClearedNotice(false)
        setCustomKeyNeedsReentry(false)
      }
      setNotice('keyRemoved')
    } catch {
      if (mounted.current && id === request.current)
        setResult({ ok: false, errorCode: 'SAVE_FAILED' })
    } finally {
      if (mounted.current && id === request.current) setBusy(null)
    }
  }

  const recommended = models.filter((model) => model.recommended)
  const pool = provider === 'openrouter' && !allModels && recommended.length ? recommended : models
  const filtered = pool
    .filter((model) => `${model.name} ${model.id}`.toLowerCase().includes(search.toLowerCase()))
    .slice(0, 200)
  const selected = models.find((model) => model.id === values.advisorModel)
  const choices = selected && !filtered.includes(selected) ? [selected, ...filtered] : filtered
  const modelOptions = [
    { value: '', label: t('settings.advisor.selectModel') },
    ...choices.map((model) => ({ value: model.id, label: model.updatePolicy === 'latest_stable'
      ? t('settings.aiSetup.latestStableModel', { name: model.name }) : model.name })),
  ]
  if (values.advisorModel && !modelOptions.some((option) => option.value === values.advisorModel))
    modelOptions.push({ value: values.advisorModel, label: values.advisorModel })
  const billingUrl =
    provider === 'gemini'
      ? 'https://aistudio.google.com/usage'
      : provider === 'openrouter'
        ? 'https://openrouter.ai/credits'
        : provider === 'deepseek'
          ? 'https://platform.deepseek.com/top_up'
          : null
  const requiresKey = provider === 'gemini' || provider === 'openrouter' || provider === 'deepseek'
  const missingRequired =
    (requiresKey && !hasKey) || (provider === 'custom' && !values.advisorBaseUrl.trim())
  const geminiQuotaUnavailable = provider === 'gemini' && result?.alternateRoutingMode === 'quality_first'
  const canResume = provider === 'chatgpt'
    ? chatgptStatus?.ready && (chatGPTActivated || initialSettings?.advisorProvider === 'chatgpt')
    : result?.ok && result.chronicleReady
  const resumeMode = canResume
    ? resumableChronicleMode(initialSettings, provider, { model: values.advisorModel })
    : null
  const errorKey = errorKeys[result?.errorCode || ''] || 'providerRequestFailed'
  const oauthError = result?.errorCode?.startsWith('CONNECTION_')
  const unitPrice = (value: number) =>
    new Intl.NumberFormat(i18n.language, {
      style: 'currency',
      currency: 'USD',
      maximumFractionDigits: 3,
    }).format(value)

  return (
    <div className="space-y-4" data-testid="ai-setup-form">
      <fieldset disabled={Boolean(busy)} className="min-w-0 space-y-4 disabled:opacity-70">
        <AdvisorProviderChooser
          disabled={chatGPTBusy}
          onBack={onBack}
          dirty={dirty}
          provider={provider}
          onChange={(advisorProvider) => change({ advisorProvider })}
        />
        {provider === 'chatgpt' ? (
          <ChatGPTConnection
            onBusyChange={setChatGPTBusy}
            active={initialSettings?.advisorProvider === 'chatgpt'}
            onActivated={async status => {
              setValues(current => ({ ...current, advisorModel: status.model, advisorBaseUrl: '' }))
              await onChatGPTActivated?.()
              setDirty(false)
              setChatGPTActivated(true)
              onSaved?.()
            }}
          />
        ) : <>
        <p className="text-sm leading-relaxed text-text-secondary">
          {t(`settings.aiSetup.help.${provider}`)}
        </p>
        {provider === 'gemini' && (
          <>
            <details className="text-sm text-text-secondary">
              <summary className="cursor-pointer text-accent-cyan">{t('settings.aiSetup.geminiModels')}</summary>
              <p className="pt-2">{t('settings.aiSetup.geminiStableUpdates')} {t('onboarding.slim.hydrogen')}</p>
            </details>
            <HUDInput
              label={t('onboarding.ai.geminiKey')}
              type="password"
              autoComplete="off"
              value={values.googleApiKey}
              onChange={(event) => change({ googleApiKey: replaceMaskedKey(values.googleApiKey, event.target.value) })}
              placeholder={t('onboarding.provider.keyLabel')}
            />
            <a
              className="inline-block text-sm text-accent-cyan underline"
              href="https://aistudio.google.com/app/apikey"
              target="_blank"
              rel="noreferrer"
            >
              {t('onboarding.ai.getGeminiKey')}
            </a>
          </>
        )}
        {provider === 'openrouter' && (
          <>
            <HUDButton
              type="button"
              variant={hasKey ? 'secondary' : 'primary'}
              onClick={() => void connectBrowser(freeMode)}
            >
              {t('settings.aiSetup.connectOpenRouter')}
            </HUDButton>
            <button
              type="button"
              className="block text-sm text-accent-cyan underline"
              onClick={() => {
                if (freeMode) {
                  setFreeMode(false)
                  setModels([])
                  change({ advisorModel: '' })
                } else if (hasKey) void findModels(values, true)
                else void connectBrowser(true)
              }}
            >
              {t(freeMode ? 'onboarding.slim.chooseOwn' : hasKey ? 'onboarding.slim.freeAlternative' : 'onboarding.slim.tryFree')}
            </button>
            {values.openRouterCredentialId && (
              <p className="text-sm text-text-secondary">{t('settings.aiSetup.accountEntered')}</p>
            )}
            <details
              open={manualKey || undefined}
              onToggle={(event) => setManualKey(event.currentTarget.open)}
            >
              <summary className="cursor-pointer text-sm text-text-secondary">
                {t('settings.aiSetup.manualKey')}
              </summary>
              <div className="mt-3">
                <HUDInput
                  label={t('settings.advisor.apiKeyLabel')}
                  type="password"
                  autoComplete="off"
                  value={values.openRouterApiKey}
                  onChange={(event) => change({ openRouterApiKey: replaceMaskedKey(values.openRouterApiKey, event.target.value) })}
                />
              </div>
            </details>
          </>
        )}
        {provider === 'deepseek' && (
          <>
            <HUDInput
              label={t('settings.aiSetup.deepseekKey')}
              type="password"
              autoComplete="off"
              value={values.deepSeekApiKey}
              onChange={(event) => change({ deepSeekApiKey: replaceMaskedKey(values.deepSeekApiKey, event.target.value) })}
              placeholder="sk-…"
            />
            <a
              className="inline-block text-sm text-accent-cyan underline"
              href="https://platform.deepseek.com/api_keys"
              target="_blank"
              rel="noreferrer"
            >
              {t('settings.aiSetup.getDeepSeekKey')}
            </a>
          </>
        )}
        {provider === 'custom' && (
          <>
            <HUDInput
              label={t('settings.advisor.baseUrlLabel')}
              value={values.advisorBaseUrl}
              onChange={(event) => change({ advisorBaseUrl: event.target.value })}
              placeholder="https://provider.example/v1"
            />
            {customKeyClearedNotice ? (
              <p role="status" className="text-xs leading-relaxed text-accent-yellow">
                {t('settings.aiSetup.customUrlKeyCleared')}
              </p>
            ) : customKeyNeedsReentry ? (
              <p role="status" className="text-xs leading-relaxed text-accent-yellow">
                {t('settings.aiSetup.customKeyNeedsReentry')}
              </p>
            ) : detachedKey && !apiKey ? (
              <p role="status" className="text-xs leading-relaxed text-text-secondary">
                {t('settings.aiSetup.detachedKey')}
              </p>
            ) : savedCustomKeyPresent ? (
              <p className="text-xs leading-relaxed text-text-secondary">
                {t('settings.aiSetup.customUrlKeyHint')}
              </p>
            ) : null}
            <HUDInput
              label={t('settings.advisor.optionalApiKeyLabel')}
              type="password"
              autoComplete="off"
              value={values.customProviderApiKey}
              onChange={(event) => change({ customProviderApiKey: replaceMaskedKey(values.customProviderApiKey, event.target.value) })}
              placeholder={t('settings.advisor.optional')}
            />
          </>
        )}
        {provider !== 'gemini' && (models.length > 0 || values.advisorModel) && (
          <div className="space-y-3">
            {provider === 'openrouter' && recommended.length > 0 && (
              <button
                type="button"
                onClick={() => {
                  setAllModels(!allModels)
                  setSearch('')
                }}
                className="text-sm text-accent-cyan underline"
              >
                {t(
                  allModels
                    ? 'settings.advisor.showRecommendedModels'
                    : 'settings.advisor.showAllModels'
                )}
              </button>
            )}
            {!freeMode && (allModels || !recommended.length) && models.length > 0 && (
              <HUDInput
                label={t('settings.advisor.searchModels')}
                value={search}
                onChange={(event) => setSearch(event.target.value)}
                placeholder={t('settings.aiSetup.searchPlaceholder')}
              />
            )}
            <HUDSelect
              label={t('settings.advisor.modelLabel')}
              value={values.advisorModel}
              options={modelOptions}
              onChange={(event) => change({ advisorModel: event.target.value })}
            />
            {selected?.updatePolicy === 'latest_stable' && (
              <p role="status" className="text-sm text-text-secondary">
                {t('settings.aiSetup.latestStableDetails', { model: selected.resolvedName || selected.resolvedModel })}
              </p>
            )}
            {catalogStatus === 'loaded' && values.advisorModel && !selected && (
              <p role="status" className="text-sm text-text-secondary">
                {t('settings.aiSetup.selectedNotListed')}
              </p>
            )}
            {catalogStatus === 'failed' && (
              <p role="status" className="text-sm text-text-secondary">
                {t('settings.aiSetup.catalogFailed')}
              </p>
            )}
            {requiresManualChronicle(provider, values.advisorModel) ? (
              <p className="text-sm text-text-secondary">{t('onboarding.slim.freeDetails')}</p>
            ) : selected?.pricing && (
              <p className="text-sm text-text-secondary">
                {t(
                  selected.pricing.inputPerMillion === 0 && selected.pricing.outputPerMillion === 0
                    ? 'settings.aiSetup.freeModel'
                    : selected.pricing.inputPerMillion <= 1 &&
                        selected.pricing.outputPerMillion <= 2
                      ? 'settings.aiSetup.lowerCost'
                      : 'settings.aiSetup.paidModel'
                )}
              </p>
            )}
          </div>
        )}
        {provider !== 'gemini' && !freeMode && (
          <details className="border-t border-white/10 pt-3">
            <summary className="cursor-pointer text-sm text-text-secondary">
              {t('settings.aiSetup.advanced')}
            </summary>
            <div className="mt-3 space-y-3">
              {isLocal && (
                <HUDInput
                  label={t('settings.advisor.baseUrlLabel')}
                  value={values.advisorBaseUrl}
                  onChange={(event) => change({ advisorBaseUrl: event.target.value })}
                  placeholder={
                    provider === 'ollama' ? 'http://127.0.0.1:11434/v1' : 'http://127.0.0.1:1234/v1'
                  }
                />
              )}
              <HUDInput
                label={t('settings.aiSetup.modelId')}
                value={values.advisorModel}
                onChange={(event) => change({ advisorModel: event.target.value })}
              />
              <HUDButton
                type="button"
                variant="secondary"
                disabled={missingRequired}
                onClick={() => void findModels()}
              >
                {t('settings.aiSetup.refreshModels')}
              </HUDButton>
              {selected?.contextLength && (
                <p className="text-sm text-text-secondary">
                  {t('settings.advisor.modelContextDetected', {
                    context: selected.contextLength.toLocaleString(i18n.language),
                  })}
                </p>
              )}
              {selected?.pricing && (
                <p className="text-sm text-text-secondary">
                  {t('settings.aiSetup.prices', {
                    input: unitPrice(selected.pricing.inputPerMillion),
                    output: unitPrice(selected.pricing.outputPerMillion),
                  })}
                </p>
              )}
            </div>
          </details>
        )}
        {selected?.contextLength && selected.contextLength < 32768 && (
          <p className="text-sm text-accent-yellow">{t('settings.aiSetup.smallModel')}</p>
        )}
        {isLocal && (
          <a
            className="inline-block text-sm text-accent-cyan underline"
            href={
              provider === 'ollama'
                ? 'https://docs.ollama.com/quickstart'
                : 'https://lmstudio.ai/docs/developer/core/server'
            }
            target="_blank"
            rel="noreferrer"
          >
            {t('settings.aiSetup.localHelp')}
          </a>
        )}
        {(provider === 'openrouter' ||
          provider === 'deepseek' ||
          provider === 'custom' ||
          provider === 'gemini' ||
          values.advisorModel.includes(':cloud')) && (
          <p className="text-xs leading-relaxed text-text-secondary">
            {t('settings.advisor.remoteContextNotice')}
          </p>
        )}
        {billingUrl && (
          <p className="text-xs leading-relaxed text-text-secondary">
            {t('settings.aiSetup.billing')}{' '}
            <a
              className="text-accent-cyan underline"
              href={billingUrl}
              target="_blank"
              rel="noreferrer"
            >
              {t('settings.aiSetup.manageUsage')}
            </a>
          </p>
        )}
        </>}
      </fieldset>
      <ProviderStorageNotice provider={provider} settings={initialSettings} />
      {provider !== 'chatgpt' && (
        busy === 'browser' ? (
          <div className="space-y-2" role="status">
            <p className="text-sm text-text-secondary">{t('settings.aiSetup.browserWaiting')}</p>
            <HUDButton type="button" variant="secondary" onClick={cancelBrowser}>
              {t('common.cancel')}
            </HUDButton>
          </div>
        ) : limited ? (
          <div role="status" className="space-y-2 text-sm text-accent-yellow">
            <p>{t('onboarding.slim.advisorOnlyTitle')}</p>
            <p>{t('onboarding.slim.advisorOnlyHint')}</p>
            <div className="flex flex-wrap gap-2">
              <HUDButton type="button" variant="secondary" onClick={() => void checkAndSave()}>
                {t('onboarding.slim.useForAdvisorOnly')}
              </HUDButton>
              <HUDButton type="button" variant="secondary" onClick={() => { setLimited(null); setPendingRoutingMode(null) }}>
                {t('common.cancel')}
              </HUDButton>
            </div>
          </div>
        ) : (
          <>
            <HUDButton
              type="button"
              variant="primary"
              disabled={Boolean(busy) || missingRequired}
              onClick={() => void checkAndSave()}
            >
              {t(
                busy
                  ? 'settings.aiSetup.checking'
                  : provider !== 'gemini' && !values.advisorModel
                    ? 'settings.aiSetup.findModels'
                    : 'settings.aiSetup.checkSave'
              )}
            </HUDButton>
            <HUDMicro className="block normal-case leading-relaxed">
              {t('settings.aiSetup.testNotice')}
            </HUDMicro>
          </>
        )
      )}
      {notice && (
        <p role="status" className="text-sm text-text-secondary">
          {t(`settings.aiSetup.${notice}`)}
        </p>
      )}
      {result && (
        <div
          role={result.ok ? 'status' : 'alert'}
          className={`space-y-2 text-sm ${result.ok ? 'text-accent-green' : 'text-accent-yellow'}`}
        >
          <p>
            {result.ok
              ? t(
                  result.chronicleReady === false
                    ? 'settings.aiSetup.advisorOnly'
                    : 'settings.aiSetup.verified'
                )
              : geminiQuotaUnavailable
                ? t('settings.aiSetup.geminiQuotaUnavailable', {
                    current: t('settings.geminiQuota.standard'),
                    available: t('settings.geminiQuota.higher'),
                  })
              : result.errorCode === 'FREE_UNAVAILABLE'
                ? t('onboarding.slim.freeUnavailable')
              : result.errorCode === 'SAVE_FAILED'
                ? t('settings.aiSetup.saveFailed')
                : oauthError
                  ? t(
                      `settings.aiSetup.${result.errorCode === 'CONNECTION_CANCELLED' ? 'cancelled' : result.errorCode === 'CONNECTION_TIMEOUT' ? 'browserTimeout' : 'browserFailed'}`
                    )
                  : t(`chat.errors.${errorKey}`, { provider: getAdvisorProviderName(provider, t) })}
          </p>
          {geminiQuotaUnavailable && (
            <div className="space-y-2">
              <p className="text-xs text-text-secondary">{t('settings.geminiQuota.higherHelp')}</p>
              <HUDButton
                type="button"
                variant="secondary"
                disabled={Boolean(busy)}
                onClick={() => void checkAndSave('quality_first')}
              >
                {t('settings.geminiQuota.aria', { mode: t('settings.geminiQuota.higher') })}
              </HUDButton>
            </div>
          )}
          {!result.ok && result.error && (
            <details>
              <summary className="cursor-pointer">{t('settings.aiSetup.details')}</summary>
              <p className="mt-1 break-words font-mono text-xs">{result.error}</p>
            </details>
          )}
          {!result.ok && (
            <button
              type="button"
              className="underline"
              onClick={async () => {
                const version = await window.electronAPI?.getAppVersion()
                await window.electronAPI?.copyToClipboard(
                  JSON.stringify(
                    {
                      version,
                      provider,
                      model: values.advisorModel || 'Gemini default',
                      error: result.errorCode,
                      status: result.status,
                    },
                    null,
                    2
                  )
                )
              }}
            >
              {t('settings.aiSetup.copyDetails')}
            </button>
          )}
        </div>
      )}
      {resumeMode && (
        <button type="button" disabled={Boolean(busy || chatGPTBusy)} className="text-accent-cyan underline"
          onClick={() => void resumeChronicle()}>
          {t('settings.aiSetup.resumeChronicle', { mode: t(`settings.chronicleRefresh.${resumeMode}`) })}
        </button>
      )}
      {provider !== 'chatgpt' && !isLocal && (initialSettings?.[`${keyField}Set`] || apiKey.includes('...')
        || (provider === 'custom' && (detachedKey || initialSettings?.customApiKeyNeedsReentry))) && (
        <button
          type="button"
          disabled={Boolean(busy)}
          className="block text-sm text-text-secondary underline"
          onClick={() => void removeSavedKey()}
        >
          {t('settings.aiSetup.removeKey')}
        </button>
      )}

    </div>
  )
}
