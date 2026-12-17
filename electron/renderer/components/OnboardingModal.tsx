import { useModalFocus } from '../hooks/useModalFocus'
import { useState, useEffect, useLayoutEffect, useCallback, useRef } from 'react'
import { createPortal } from 'react-dom'
import { motion, useReducedMotion } from 'framer-motion'
import { ProviderLogo } from './ProviderLogo'
import { HUDButton } from './hud/HUDButton'
import { OnboardingFrame, OnboardingIcon, OnboardingSpinner } from './OnboardingFrame'
import { OnboardingAdvisorActions, OnboardingAdvisorContent, onboardingAdvisorTitle, providerName, useOnboardingAdvisor } from './OnboardingAdvisorSetup'
import { useTranslation } from 'react-i18next'
import { LANGUAGE_OPTIONS } from '../i18n/languages'
import type { AdvisorProvider, ChronicleRefreshMode, LanguageSetting, ModelRoutingMode } from '../hooks/useSettings'
import type { PausedChronicleMode } from '../lib/providerSetup'

interface OnboardingModalProps {
  onComplete: (openAIApps?: boolean, info?: {
    manualChronicle?: boolean
    chronicleRefreshMode?: ChronicleRefreshMode
    modelRoutingMode?: ModelRoutingMode
  }) => void
  language: LanguageSetting
  onLanguageSelect: (language: LanguageSetting) => Promise<boolean>
}
type Step = 1 | 2
interface SaveDetectionResult {
  found: boolean
  directory: string | null
  saveCount: number
  latest: { name: string; modified: string } | null
}
const emptySaves: SaveDetectionResult = { found: false, directory: null, saveCount: 0, latest: null }
export default function OnboardingModal({ onComplete, language, onLanguageSelect }: OnboardingModalProps) {
  const { t } = useTranslation()
  const reducedMotion = useReducedMotion()
  const [step, setStep] = useState<Step>(1)
  const [aiApps, setAIApps] = useState(false)
  const [connectedProvider, setConnectedProvider] = useState<AdvisorProvider | null>(null)
  const [connectedAdvisorOnly, setConnectedAdvisorOnly] = useState(false)
  const [manualChronicle, setManualChronicle] = useState(false)
  const [pausedChronicleMode, setPausedChronicleMode] = useState<PausedChronicleMode | null>(null)
  const [chronicleRefreshMode, setChronicleRefreshMode] = useState<ChronicleRefreshMode | undefined>(undefined)
  const [modelRoutingMode, setModelRoutingMode] = useState<ModelRoutingMode | undefined>(undefined)
  const [resumingChronicle, setResumingChronicle] = useState(false)
  const [resumeChronicleError, setResumeChronicleError] = useState(false)
  const advisor = useOnboardingAdvisor((provider, info) => {
    setManualChronicle(Boolean(info?.manualChronicle || info?.advisorOnly))
    setPausedChronicleMode(info?.pausedChronicleMode ?? null)
    setChronicleRefreshMode(info?.chronicleRefreshMode)
    if (info?.modelRoutingMode) setModelRoutingMode(info.modelRoutingMode)
    setResumeChronicleError(false)
    setConnectedProvider(provider)
    setConnectedAdvisorOnly(Boolean(info?.advisorOnly))
    setStep(2)
  })
  const [saveResult, setSaveResult] = useState<SaveDetectionResult | null>(null)
  const [scanning, setScanning] = useState(true)
  const [selectedPath, setSelectedPath] = useState<string | null>(null)
  const [fullLocation, setFullLocation] = useState(false)
  const [languageSaving, setLanguageSaving] = useState(false)
  const [languageError, setLanguageError] = useState(false)
  const [completionSaving, setCompletionSaving] = useState(false)
  const [completionError, setCompletionError] = useState(false)
  const [browseError, setBrowseError] = useState(false)
  const dialogRef = useRef<HTMLDivElement>(null)
  useModalFocus(dialogRef, true)
  const scanRequest = useRef(0)
  const browseRequest = useRef(0)
  const selectedPathRef = useRef(selectedPath)
  selectedPathRef.current = selectedPath
  const detectSaves = useCallback(async (directory?: string) => {
    const id = ++scanRequest.current
    setScanning(true); setBrowseError(false)
    try {
      const result = directory ? await window.electronAPI?.onboarding.detectSavesInDir(directory) : await window.electronAPI?.onboarding.detectSaves()
      if (id !== scanRequest.current) return
      setSaveResult(result || emptySaves)
      if (result?.directory) setSelectedPath(result.directory)
    } catch {
      if (id === scanRequest.current) setSaveResult({ ...emptySaves, directory: directory || null })
    } finally { if (id === scanRequest.current) setScanning(false) }
  }, [])
  useEffect(() => {
    // Discover folder metadata while the player connects. Never persist it before confirmation.
    void detectSaves()
    return () => { scanRequest.current++; browseRequest.current++ }
  }, [detectSaves])
  useEffect(() => {
    if (step !== 2) return
    // A player may have created their first save during sign-in.
    if (!scanning && !saveResult?.found) void detectSaves(selectedPathRef.current || undefined)
    return () => { browseRequest.current++ }
  }, [step])
  // A second scan catches saves arriving just after the initial folder check.
  const rescanned = useRef(false)
  useEffect(() => { rescanned.current = false }, [step])
  useEffect(() => {
    if (step !== 2 || scanning || !saveResult || saveResult.found || rescanned.current) return
    const timer = setTimeout(() => {
      rescanned.current = true
      void detectSaves(selectedPathRef.current || undefined)
    }, 2000)
    return () => clearTimeout(timer)
  }, [step, scanning, saveResult, detectSaves])
  // Finishing a background scan must not take focus from a key or language field.
  const folderState = step === 1 ? null : scanning ? 'scanning' : saveResult?.found ? 'found' : 'missing'
  // Set the default before the new view becomes interactive. A later animation
  // frame can otherwise override a player's first click or keyboard action.
  useLayoutEffect(() => {
    const dialog = dialogRef.current
    if (!dialog) return
    const target = dialog.querySelector<HTMLElement>('[data-onboarding-content] input:enabled, [data-onboarding-primary]:enabled')
      || dialog.querySelector<HTMLElement>('[data-onboarding-content] button:enabled')
      || dialog
    target.focus()
    if (target instanceof HTMLInputElement && target.getAttribute('aria-invalid') === 'true') target.select()
  }, [step, advisor.view, advisor.settingsState, aiApps, folderState])
  async function selectLanguage(value: string) {
    setLanguageSaving(true); setLanguageError(false)
    try { setLanguageError(!await onLanguageSelect(value as LanguageSetting)) }
    catch { setLanguageError(true) }
    finally { setLanguageSaving(false) }
  }
  async function browse() {
    // An automatic rescan may finish while the native folder picker is open.
    // Only leaving this step should invalidate the user's folder selection.
    const id = browseRequest.current
    try {
      const folder = await window.electronAPI?.showFolderDialog()
      if (folder && id === browseRequest.current) { setSelectedPath(folder); setFullLocation(false); await detectSaves(folder) }
    } catch { if (id === browseRequest.current) setBrowseError(true) }
  }
  async function resumeChronicle() {
    if (!pausedChronicleMode || resumingChronicle || completionSaving) return
    const nextMode = pausedChronicleMode
    setResumingChronicle(true)
    setResumeChronicleError(false)
    try {
      const result = await window.electronAPI?.saveSettings({ chronicleRefreshMode: nextMode })
      if (!result?.success) throw new Error('save')
      setPausedChronicleMode(null)
      setManualChronicle(false)
      setChronicleRefreshMode(nextMode)
    } catch {
      setResumeChronicleError(true)
    } finally {
      setResumingChronicle(false)
    }
  }
  async function complete(useFoundSaves: boolean) {
    if (completionSaving || resumingChronicle) return
    setCompletionSaving(true); setCompletionError(false)
    try {
      const api = window.electronAPI
      if (!api) throw new Error('unavailable')
      const saveDir = selectedPath || saveResult?.directory
      if (useFoundSaves && saveResult?.found && saveDir) {
        if (!(await api.saveSettings({ saveDir })).success) throw new Error('save')
      }
      if (!(await api.onboarding.complete()).success) throw new Error('complete')
      onComplete(aiApps, { manualChronicle, chronicleRefreshMode, modelRoutingMode })
    } catch { setCompletionError(true) }
    finally { setCompletionSaving(false) }
  }
  const languageMenu = <div className="flex shrink-0 flex-col items-end gap-1">
    <label htmlFor="onboarding-language" className="sr-only">{t('onboarding.language')}</label>
    <select id="onboarding-language" data-testid="onboarding-language" value={language} disabled={languageSaving || completionSaving}
      onChange={event => void selectLanguage(event.target.value)} className="h-8 w-[148px] max-w-full rounded border border-white/20 bg-bg-primary px-2 text-sm text-text-primary outline-none focus:border-accent-cyan">
      {LANGUAGE_OPTIONS.map(option => <option key={option.value} value={option.value}>{option.value === 'system' ? t('languages.system') : option.nativeLabel}</option>)}
    </select>{languageError && <p role="alert" className="max-w-[148px] text-xs text-accent-red">{t('onboarding.languageError')}</p>}
  </div>
  const title = step === 1 ? onboardingAdvisorTitle(advisor, t)
    : !scanning && saveResult?.found ? t('onboarding.slim.foundCount', { count: saveResult.saveCount })
      : t('onboarding.slim.findSaves')
  const showLogo = step === 1 && advisor.view !== 'choice' && advisor.view !== 'connecting'
    && advisor.view !== 'error' && advisor.provider !== 'ollama' && advisor.provider !== 'lm_studio'
  const path = selectedPath || saveResult?.directory || ''
  const folderName = path.split(/[\\/]/).filter(Boolean).slice(-2).join(' / ')
  function skipProvider(openApps = false) {
    setConnectedProvider(null)
    setConnectedAdvisorOnly(false)
    setManualChronicle(false)
    setPausedChronicleMode(null)
    setResumeChronicleError(false)
    setAIApps(openApps)
    setStep(2)
  }
  const step2Busy = completionSaving || resumingChronicle
  const actions = step === 1
    ? <OnboardingAdvisorActions controller={advisor} onSkip={skipProvider} onConnectAIApps={() => skipProvider(true)} />
    : <><HUDButton variant="secondary" disabled={step2Busy} onClick={() => { setAIApps(false); setStep(1) }}>{t('onboarding.actions.back')}</HUDButton>
        {!scanning && (saveResult?.found ? <HUDButton data-onboarding-primary="true" disabled={step2Busy} onClick={() => void complete(true)}>{t(aiApps ? 'onboarding.actions.continue' : 'onboarding.slim.openCompanion')}</HUDButton>
          : <div className="ml-auto flex flex-wrap justify-end gap-2"><HUDButton variant="ghost" disabled={step2Busy} onClick={() => void complete(false)}>{t('onboarding.actions.setUpLater')}</HUDButton>
            <HUDButton data-onboarding-primary="true" disabled={step2Busy} onClick={() => void browse()}>{t('onboarding.slim.chooseFolder')}</HUDButton></div>)}</>
  return createPortal(<motion.div initial={{ opacity: 0 }} animate={{ opacity: 1 }} exit={{ opacity: 0 }} className="fixed inset-0 z-[9000] flex items-center justify-center bg-black/60 p-4 backdrop-blur-sm">
    <motion.div ref={dialogRef} role="dialog" aria-modal="true" aria-labelledby="onboarding-step-title" tabIndex={-1}
      initial={reducedMotion ? false : { opacity: 0, y: 8 }} animate={{ opacity: 1, y: 0 }} transition={{ duration: 0.2 }}
      className="relative w-full max-w-[704px] outline-none" style={{ height: 'min(500px, calc(100dvh - 32px))' }}>
      <OnboardingFrame step={step} title={title} languageMenu={languageMenu} actions={actions}
        icon={showLogo && advisor.provider !== 'custom' && <ProviderLogo provider={advisor.provider} className="h-7 w-7" />}>
        {step === 1 ? <OnboardingAdvisorContent controller={advisor} onSkip={skipProvider} />
          : <div className="flex flex-1 flex-col justify-center gap-4 py-1">
            {connectedProvider && (
              <div className="flex flex-wrap items-center gap-2">
                <p className="flex items-center gap-2 text-sm text-accent-green">{connectedProvider !== 'custom' && <ProviderLogo provider={connectedProvider} className="h-5 w-5" />}<span>{t('onboarding.slim.providerConnected', { provider: connectedProvider === 'custom' ? t('onboarding.slim.customEndpoint') : providerName(connectedProvider) })}</span></p>
                {connectedAdvisorOnly && (
                  <p className="self-start rounded border border-accent-yellow/35 bg-accent-yellow/10 px-2 py-1 font-mono text-xs text-accent-yellow">{t('settings.aiSetup.advisorOnly')}</p>
                )}
                {pausedChronicleMode && (
                  <button type="button" disabled={step2Busy} className="text-sm text-accent-cyan underline disabled:opacity-50" onClick={() => void resumeChronicle()}>
                    {t('settings.aiSetup.resumeChronicle', { mode: t(`settings.chronicleRefresh.${pausedChronicleMode}`) })}
                  </button>
                )}
              </div>
            )}
            {resumeChronicleError && <p role="alert" className="text-sm text-accent-red">{t('settings.chronicleRefresh.toastError')}</p>}
            {aiApps && !connectedProvider && <p className="self-start rounded border border-accent-cyan/30 bg-accent-cyan/10 px-2 py-1 font-mono text-xs text-accent-cyan">{t('settings.aiSetup.routes.relay.title')}</p>}
            {scanning ? <div role="status" aria-live="polite" className="flex flex-1 flex-col items-center justify-center gap-4 py-3"><OnboardingIcon kind="folder" className="h-12 w-12" /><p className="flex items-center gap-3 text-lg"><OnboardingSpinner />{t('onboarding.slim.findingSaves')}</p></div>
              : saveResult?.found ? <div className="space-y-3">
                <div className="flex min-w-0 items-center gap-4 rounded-lg border border-white/15 bg-bg-tertiary/35 p-4">
                  <OnboardingIcon kind="folder" className="h-9 w-9" />
                  <div className="min-w-0 flex-1">
                    <p className="truncate text-lg font-medium" dir="auto">{folderName || t('onboarding.slim.folderLabel')}</p>
                    {saveResult.latest && <p className="mt-1 flex items-baseline gap-3 text-sm">
                      <span className="shrink-0 text-text-secondary">{t('onboarding.slim.latestSave')}</span>
                      <bdi className="truncate font-mono text-text-primary" title={saveResult.latest.name}>{saveResult.latest.name}</bdi>
                    </p>}
                  </div>
                </div>
                <div className="flex flex-wrap justify-between gap-3">
                  <button type="button" className="text-sm text-accent-cyan hover:underline" aria-expanded={fullLocation} onClick={() => setFullLocation(!fullLocation)}>{t(fullLocation ? 'onboarding.slim.hideLocation' : 'onboarding.slim.showLocation')}</button>
                  <button type="button" className="text-sm text-accent-cyan hover:underline" disabled={completionSaving} onClick={() => void browse()}>{t('onboarding.slim.chooseAnother')}</button>
                </div>
                {fullLocation && <p className="break-all font-mono text-xs text-text-secondary">{path}</p>}
              </div> : <div className="flex flex-1 flex-col items-center justify-center gap-4 py-3 text-center"><OnboardingIcon kind="folder" className="h-12 w-12" /><p className="text-xl leading-7">{t('onboarding.slim.noSaves')}</p><p className="text-sm leading-5 text-text-secondary">{t('onboarding.slim.noSavesHint')}</p>
                <button type="button" className="text-sm text-accent-cyan hover:underline" disabled={completionSaving} onClick={() => void detectSaves(selectedPath || undefined)}>{t('onboarding.actions.scanAgain')}</button></div>}
            {(completionError || browseError) && <p role="alert" className="text-sm text-accent-red">{t(completionError ? 'onboarding.completionError' : 'onboarding.slim.browseError')}</p>}
          </div>}
      </OnboardingFrame>
    </motion.div>
  </motion.div>, document.body)
}
