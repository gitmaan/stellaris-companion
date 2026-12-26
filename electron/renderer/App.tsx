import { lazy, Suspense, useState, useRef, useEffect, useCallback } from 'react'
import { motion, AnimatePresence } from 'framer-motion'
import { useTranslation } from 'react-i18next'
import ErrorBoundary from './components/ErrorBoundary'
import OnboardingModal from './components/OnboardingModal'
import ChatGPTWelcome from './components/ChatGPTWelcome'
import ReportIssueModal from './components/ReportIssueModal'
import DonateSaveModal from './components/DonateSaveModal'
import DonateSavePrompt from './components/DonateSavePrompt'
import UpdateDialog from './components/UpdateDialog'
import { useErrorReporter } from './hooks/useErrorReporter'
import { useAnnouncements } from './hooks/useAnnouncements'
import {
  DEFAULT_CHRONICLE_REFRESH_MODE,
  DEFAULT_MODEL_ROUTING_MODE,
  DEFAULT_LANGUAGE,
  DEFAULT_RESOLVED_LANGUAGE,
  DEFAULT_UI_THEME,
  normalizeChronicleRefreshMode,
  normalizeModelRoutingMode,
  normalizeResolvedLanguage,
  normalizeLanguage,
  normalizeUiTheme,
  type ChronicleRefreshMode,
  type ModelRoutingMode,
  type ResolvedLanguage,
  type LanguageSetting,
  type UiTheme,
} from './hooks/useSettings'
import { isRtlLanguage } from './i18n/languages'
import { loadLanguage } from './i18n'
import { AnnouncementPanel } from './components/AnnouncementPanel'
import { HUDContainer } from './components/hud/HUDContainer'
import { HUDNavBar } from './components/hud/HUDNavBar'
import { HUDStatusBar } from './components/hud/HUDStatusBar'
import { motionTiming } from './lib/motion'

import type { ChronicleEventDraft } from './hooks/useBackend'
import ChatPage from './pages/ChatPage'
const ChroniclePage = lazy(() => import('./pages/ChroniclePage'))
const SettingsPage = lazy(() => import('./pages/SettingsPage'))

type Tab = 'chat' | 'chronicle' | 'settings'

// Shared transition for tab crossfade
const tabTransition = {
  duration: motionTiming.content,
  ease: [0.25, 0.46, 0.45, 0.94] as const,
}

function App() {
  const { t, i18n } = useTranslation()
  const [activeTab, setActiveTab] = useState<Tab>('chat')
  const [mountedTabs, setMountedTabs] = useState<Set<Tab>>(() => new Set(['chat']))
  useEffect(() => {
    setMountedTabs(previous => previous.has(activeTab) ? previous : new Set([...previous, activeTab]))
  }, [activeTab])
  useEffect(() => {
    // Chronicle owns chapter finalization while gameplay is in the foreground.
    // Activate that service on minimize even if the reader has not been opened.
    const ensureBackgroundChronicle = () => {
      if (document.visibilityState !== 'hidden' && !window.electronAPI?.isWindowHidden()) return
      setMountedTabs(previous => previous.has('chronicle') ? previous : new Set([...previous, 'chronicle']))
    }
    ensureBackgroundChronicle()
    document.addEventListener('visibilitychange', ensureBackgroundChronicle)
    const unsubscribe = window.electronAPI?.onWindowVisibilityChanged(ensureBackgroundChronicle)
    return () => {
      unsubscribe?.()
      document.removeEventListener('visibilitychange', ensureBackgroundChronicle)
    }
  }, [])
  const [settingsTarget, setSettingsTarget] = useState({ id: 'ai-setup', request: 0 })
  const openAISetup = (id = 'ai-setup') => {
    setSettingsTarget(current => ({ id, request: current.request + 1 }))
    setActiveTab('settings')
  }
  const [campaignHistoryOpenRequest, setCampaignHistoryOpenRequest] = useState(0)
  const [preparedEvent, setPreparedEvent] = useState<ChronicleEventDraft | null>(null)
  const [pendingAdvisorPrompt, setPendingAdvisorPrompt] = useState<{
    id: number
    saveId: string
    text: string
    createdAt: number
  } | null>(null)
  const [newChatRequest, setNewChatRequest] = useState(0)
  const [uiTheme, setUiTheme] = useState<UiTheme>(DEFAULT_UI_THEME)
  const [chronicleRefreshMode, setChronicleRefreshMode] = useState<ChronicleRefreshMode>(
    DEFAULT_CHRONICLE_REFRESH_MODE,
  )
  const [modelRoutingMode, setModelRoutingMode] = useState<ModelRoutingMode>(
    DEFAULT_MODEL_ROUTING_MODE,
  )
  const [resolvedLanguage, setResolvedLanguage] = useState<ResolvedLanguage>(
    DEFAULT_RESOLVED_LANGUAGE,
  )
  const [language, setLanguage] = useState<LanguageSetting>(DEFAULT_LANGUAGE)
  const [languageReady, setLanguageReady] = useState(false)
  // Onboarding: null = checking, true = done, false = show modal
  const [onboardingDone, setOnboardingDone] = useState<boolean | null>(null)

  useEffect(() => {
    window.electronAPI?.onboarding.getStatus().then((done) => {
      setOnboardingDone(!!done)
    }).catch(() => {
      setOnboardingDone(true) // If check fails, skip onboarding
    })
  }, [])

  useEffect(() => {
    const timeout = new Promise<never>((_, reject) => {
      setTimeout(() => reject(new Error('Settings load timed out')), 5000)
    })
    Promise.race([window.electronAPI?.getPreferences() ?? Promise.reject(new Error('Electron API unavailable')), timeout]).then(async (settings) => {
      const loadedSettings = settings as {
        uiTheme?: unknown
        chronicleRefreshMode?: unknown
        modelRoutingMode?: unknown
        resolvedLanguage?: unknown
        language?: unknown
      }
      const loadedTheme = normalizeUiTheme(loadedSettings?.uiTheme)
      const loadedChronicleRefreshMode = normalizeChronicleRefreshMode(
        loadedSettings?.chronicleRefreshMode,
      )
      const loadedModelRoutingMode = normalizeModelRoutingMode(loadedSettings?.modelRoutingMode)
      let loadedResolvedLanguage = normalizeResolvedLanguage(loadedSettings?.resolvedLanguage)
      try {
        await loadLanguage(loadedResolvedLanguage)
      } catch {
        // A damaged catalog must not strand the application behind a blank window.
        loadedResolvedLanguage = DEFAULT_RESOLVED_LANGUAGE
      }
      await i18n.changeLanguage(loadedResolvedLanguage)
      document.documentElement.lang = loadedResolvedLanguage
      setUiTheme(loadedTheme)
      setChronicleRefreshMode(loadedChronicleRefreshMode)
      setModelRoutingMode(loadedModelRoutingMode)
      setResolvedLanguage(loadedResolvedLanguage)
      setLanguage(normalizeLanguage(loadedSettings?.language))
    }).catch(() => {
      // A failed settings read must not strand first-run users behind a blank window.
    }).finally(() => {
      setLanguageReady(true)
    })
  }, [i18n])

  const changeLanguage = useCallback(async (nextLanguage: LanguageSetting): Promise<boolean> => {
    if (!window.electronAPI) return false
    let persisted = false
    try {
      if (nextLanguage !== 'system') await loadLanguage(nextLanguage)
      const result = await window.electronAPI.saveSettings({ language: nextLanguage })
      if (result?.success === false) return false
      persisted = true
      const resolved = normalizeResolvedLanguage(result.resolvedLanguage)
      await loadLanguage(resolved)
      await i18n.changeLanguage(resolved)
      setLanguage(normalizeLanguage(result.language))
      setResolvedLanguage(resolved)
      return true
    } catch {
      // System-default is resolved by the main process. Restore the previous
      // preference if its catalog could not be loaded after that resolution.
      if (persisted) {
        try { await window.electronAPI.saveSettings({ language }) } catch { /* The selector reports the failed change. */ }
      }
      return false
    }
  }, [i18n, language])

  useEffect(() => {
    document.documentElement.setAttribute('data-theme', uiTheme)
  }, [uiTheme])

  useEffect(() => {
    document.documentElement.lang = resolvedLanguage
    document.documentElement.dir = isRtlLanguage(resolvedLanguage) ? 'rtl' : 'ltr'
  }, [resolvedLanguage])

  const tabs: { id: Tab; label: string; icon: string }[] = [
    { id: 'chat', label: t('app.tabs.chat'), icon: '◈' },
    { id: 'chronicle', label: t('app.tabs.chronicle'), icon: '◇' },
    { id: 'settings', label: t('app.tabs.settings'), icon: '⚙' },
  ]

  // Error reporting
  const {
    promptErrorReport,
    openLLMReportModal,
    openErrorReportModal,
    openReportModal,
    modalOpen,
    modalPrefill,
    closeModal,
  } = useErrorReporter()

  const [donateOpen, setDonateOpen] = useState(false)
  const openDonateModal = useCallback(() => {
    closeModal()
    setDonateOpen(true)
  }, [closeModal])

  const handleReportIngestionIssue = useCallback((message?: string | null) => {
    openErrorReportModal(message || t('chat.welcome.analysisFailed'), 'extraction')
  }, [openErrorReportModal, t])

  const handleUiError = useCallback((err: Error) => {
    promptErrorReport(err, 'ui')
  }, [promptErrorReport])

  const handleUiReport = useCallback((err: Error) => {
    openErrorReportModal(err, 'ui')
  }, [openErrorReportModal])

  // Announcements
  const {
    announcements,
    unreadCount,
    loading: announcementsLoading,
    dismissAnnouncement,
    dismissAllAnnouncements,
    markAllRead,
    refresh: refreshAnnouncements,
  } = useAnnouncements()

  const totalTransmissions = announcements.length
  const hasTransmissions = totalTransmissions > 0
  const [transmissionsOpen, setTransmissionsOpen] = useState(false)
  const [windowVisible, setWindowVisible] = useState(false)

  const [askRequested, setAskRequested] = useState<'open' | 'focus' | null>(null)
  const quietReveal = useRef(false)

  useEffect(() => {
    const update = () => document.documentElement.toggleAttribute('data-window-blurred', !document.hasFocus())
    update()
    window.addEventListener('focus', update)
    window.addEventListener('blur', update)
    return () => {
      window.removeEventListener('focus', update)
      window.removeEventListener('blur', update)
    }
  }, [])

  useEffect(() => window.electronAPI?.compact.onCommand(event => {
    if (event.type === 'open') setPendingAdvisorPrompt(null)
  }), [])
  useEffect(() => window.electronAPI?.windowControls.onAskAdvisor(deferFocus => {
    quietReveal.current = true
    // Opening the composer must never send an older, queued Insights question.
    setPendingAdvisorPrompt(null)
    if (!deferFocus) setAskRequested('open')
  }), [])

  // Dialogs own keyboard focus until their exit animation and focus restoration
  // finish. Chat stays mounted so neither an active stream nor a draft is reset.
  useEffect(() => {
    if (!askRequested || !languageReady || !onboardingDone || !windowVisible) return
    let frame: number
    const focus = () => {
      if (document.querySelector('[role="dialog"], [role="alertdialog"], dialog[open]')) return
      if (activeTab !== 'chat' && askRequested === 'open') {
        setAskRequested('focus')
        setActiveTab('chat')
        return
      }
      // A later tab change belongs to the player. Finish this request even if
      // analysis is still running, so recovery cannot steal focus later.
      if (activeTab === 'chat') {
        const input = document.querySelector<HTMLTextAreaElement>('#page-chat textarea:enabled')
        const target = input
          ?? document.querySelector<HTMLButtonElement>('#page-chat [data-advisor-recovery="setup"]:enabled')
          ?? document.querySelector<HTMLButtonElement>('[data-advisor-recovery="restart"]:enabled')
          ?? document.querySelector<HTMLButtonElement>('#page-chat [data-advisor-recovery]:enabled')
          ?? document.querySelector<HTMLButtonElement>('button[aria-controls="page-chat"]')
        target?.focus({ preventScroll: target === input })
      }
      quietReveal.current = false
      setAskRequested(null)
    }
    const schedule = () => {
      cancelAnimationFrame(frame)
      frame = requestAnimationFrame(focus)
    }
    const observer = new MutationObserver(schedule)
    observer.observe(document.body, { childList: true, subtree: true, attributeFilter: ['inert', 'disabled'] })
    schedule()
    return () => { observer.disconnect(); cancelAnimationFrame(frame) }
  }, [askRequested, languageReady, onboardingDone, windowVisible, activeTab])

  // Closing the desktop window usually hides it in the tray, without a new launch.
  useEffect(() => {
    const api = window.electronAPI
    if (!api) {
      setWindowVisible(document.visibilityState === 'visible')
      return
    }
    let cancelled = false
    let receivedVisibilityEvent = false
    const cleanup = api.onWindowVisibilityChanged((visible) => {
      receivedVisibilityEvent = true
      setWindowVisible(visible)
      if (visible) {
        // A regular reveal refreshes the inbox. Ask leaves existing items
        // unread and continues to receive new push updates after focus.
        if (!quietReveal.current) refreshAnnouncements()
      } else {
        quietReveal.current = false
        setAskRequested(null)
        setTransmissionsOpen(false)
      }
    })
    api.getWindowVisible().then((visible) => {
      if (!cancelled && !receivedVisibilityEvent) setWindowVisible(visible)
    }).catch(() => {})
    return () => {
      cancelled = true
      cleanup()
    }
  }, [refreshAnnouncements])

  // Set platform class on body for platform-specific styling
  useEffect(() => {
    const isMac = navigator.platform.toLowerCase().includes('mac')
    document.body.classList.add(isMac ? 'platform-mac' : 'platform-win')
  }, [])

  useEffect(() => {
    if (!hasTransmissions) {
      setTransmissionsOpen(false)
      return
    }
    if (quietReveal.current || !windowVisible || !languageReady || onboardingDone !== true
      || announcementsLoading || unreadCount <= 0) return

    setTransmissionsOpen(true)
  }, [hasTransmissions, windowVisible, languageReady, onboardingDone, announcementsLoading, unreadCount])

  // Only acknowledge IDs after their panel has rendered in the ready app.
  useEffect(() => {
    if (transmissionsOpen && windowVisible && languageReady && onboardingDone === true
      && !announcementsLoading && unreadCount > 0) markAllRead()
  }, [transmissionsOpen, windowVisible, languageReady, onboardingDone, announcementsLoading, unreadCount, markAllRead])

  const handleToggleTransmissions = useCallback(() => {
    setTransmissionsOpen((prev) => !prev)
  }, [])

  const handleCloseTransmissions = useCallback(() => {
    setTransmissionsOpen(false)
  }, [])

  const handleOpenCampaignHistory = useCallback(() => {
    setActiveTab('chronicle')
    setCampaignHistoryOpenRequest(request => request + 1)
  }, [])

  const handleAskAdvisor = useCallback((prompt: string, saveId: string) => {
    const trimmedSaveId = saveId.trim()
    if (!trimmedSaveId) return
    const now = Date.now()
    setPendingAdvisorPrompt({ id: now, saveId: trimmedSaveId, text: prompt, createdAt: now })
    setActiveTab('chat')
  }, [])

  const handlePendingPromptConsumed = useCallback(() => {
    setPendingAdvisorPrompt(null)
  }, [])
  // In-app keyboard shortcuts for second-monitor navigation:
  // Cmd/Ctrl+1/2/3 switch tabs (code-aware for AZERTY/international layouts);
  // Cmd/Ctrl+N starts a new chat on the Advisor tab.
  useEffect(() => {
    if (onboardingDone !== true) return
    const isMac = navigator.platform.toLowerCase().includes('mac')
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.isComposing || event.keyCode === 229) return
      if (event.altKey || event.shiftKey) return
      const primary = isMac ? (event.metaKey && !event.ctrlKey) : (event.ctrlKey && !event.metaKey)
      if (!primary) return
      if (modalOpen || transmissionsOpen) return
      if (document.querySelector('[role="dialog"]')) return

      const key = event.key.toLowerCase()
      const code = event.code
      if (code === 'Digit1' || code === 'Numpad1' || key === '1') {
        event.preventDefault()
        setActiveTab('chat')
      } else if (code === 'Digit2' || code === 'Numpad2' || key === '2') {
        event.preventDefault()
        setActiveTab('chronicle')
      } else if (code === 'Digit3' || code === 'Numpad3' || key === '3') {
        event.preventDefault()
        setActiveTab('settings')
      } else if ((code === 'KeyN' || key === 'n') && activeTab === 'chat') {
        event.preventDefault()
        if (!event.repeat) {
          setNewChatRequest((count) => count + 1)
        }
      }
    }
    window.addEventListener('keydown', handleKeyDown)
    return () => window.removeEventListener('keydown', handleKeyDown)
  }, [onboardingDone, modalOpen, transmissionsOpen, activeTab])

  if (!languageReady || onboardingDone === null) return null

  return (
    <>
      <ErrorBoundary onError={handleUiError} onReport={handleUiReport}>
        <HUDContainer data-theme={uiTheme} className="flex flex-col h-screen">
          {/* Top Status Bar - Fixed */}
          <div className="flex-none">
              <HUDStatusBar
                transmissionsOpen={transmissionsOpen}
                transmissionsTotal={totalTransmissions}
                transmissionsUnread={unreadCount}
                onToggleTransmissions={hasTransmissions ? handleToggleTransmissions : undefined}
                onReportIngestionIssue={handleReportIngestionIssue}
              />
          </div>

          {/* Floating Navigation */}
          <div className="app-navigation flex-none pt-2 pb-2">
              <HUDNavBar
                tabs={tabs}
                activeTab={activeTab}
                onTabChange={(id) => setActiveTab(id as Tab)}
              />
          </div>

          <AnnouncementPanel
            announcements={announcements}
            unreadCount={unreadCount}
            isOpen={transmissionsOpen}
            onClose={handleCloseTransmissions}
            onDismiss={dismissAnnouncement}
            onDismissAll={dismissAllAnnouncements}
            onMarkRead={markAllRead}
          />

          {/* Main Content Area */}
          <main className="flex-1 min-h-0 relative overflow-hidden">
              {(['chat', 'chronicle', 'settings'] as const).map((tab) => {
                const isActive = activeTab === tab
                return (
                  <motion.div
                    key={tab}
                    id={`page-${tab}`}
                    data-active={isActive}
                    className="app-page absolute inset-0 px-4 pb-4 min-h-0 overflow-hidden"
                    initial={false}
                    animate={{
                      opacity: isActive ? 1 : 0,
                    }}
                    transition={tabTransition}
                    style={{
                      pointerEvents: isActive ? 'auto' : 'none',
                      zIndex: isActive ? 1 : 0,
                    }}
                    // React 18 forwards inert as a string attribute, not a boolean.
                    // @ts-expect-error framer-motion types do not include inert yet
                    inert={isActive ? undefined : ''}
                    aria-hidden={!isActive}
                  >
                    <div className="h-full w-full">
                      <ErrorBoundary
                        inline
                        resetKey={activeTab}
                        onError={handleUiError}
                        onReport={handleUiReport}
                      >
                        <Suspense fallback={<div role="status" className="p-6 text-text-secondary">{t('common.loading')}</div>}>
                        {tab === 'chat' && (
                          <ChatPage
                            isActive={isActive}
                            modelRoutingMode={modelRoutingMode}
                            preparedEvent={preparedEvent}
                            pendingPrompt={pendingAdvisorPrompt}
                            onPendingPromptConsumed={handlePendingPromptConsumed}
                            newChatRequest={newChatRequest}
                            onOpenSettings={() => openAISetup()}
                            onOpenSaveSettings={() => openAISetup('save-data')}
                            onReportIssue={openReportModal}
                            onReportIngestionIssue={handleReportIngestionIssue}
                            onReportLlmIssue={openLLMReportModal}
                          />
                        )}
                        {tab === 'chronicle' && (isActive || mountedTabs.has(tab)) && (
                          <ChroniclePage
                            isActive={isActive}
                            refreshMode={chronicleRefreshMode}
                            modelRoutingMode={modelRoutingMode}
                            onOpenSettings={() => openAISetup()}
                            onAskAdvisor={handleAskAdvisor}
                            onPrepareEvent={draft => {
                              setPendingAdvisorPrompt(null)
                              setPreparedEvent(draft)
                              setActiveTab('chat')
                            }}
                            historyOpenRequest={campaignHistoryOpenRequest}
                          />
                        )}
                        {tab === 'settings' && (isActive || mountedTabs.has(tab)) && (
                          <SettingsPage
                            isActive={isActive}
                            openTarget={settingsTarget}
                            key={onboardingDone ? 'post-onboarding' : 'pre-onboarding'}
                            onReportIssue={openReportModal}
                            onDonateSave={openDonateModal}
                            onThemeChange={setUiTheme}
                            onChronicleRefreshModeChange={setChronicleRefreshMode}
                            onModelRoutingModeChange={setModelRoutingMode}
                            onLanguageSelect={changeLanguage}
                            onOpenCampaignHistory={handleOpenCampaignHistory}
                          />
                        )}
                        </Suspense>
                      </ErrorBoundary>
                    </div>
                  </motion.div>
                )
              })}
          </main>
        </HUDContainer>

        {/* Onboarding Modal */}
        <ErrorBoundary inline onError={handleUiError} onReport={handleUiReport}>
          <AnimatePresence>
            {onboardingDone === false && (
              <OnboardingModal
                onComplete={(openAIApps, info) => {
                  setOnboardingDone(true)
                  if (info?.chronicleRefreshMode) setChronicleRefreshMode(info.chronicleRefreshMode)
                  else if (info?.manualChronicle) setChronicleRefreshMode('manual')
                  if (info?.modelRoutingMode) setModelRoutingMode(info.modelRoutingMode)
                  if (openAIApps) openAISetup('ai-app-connections')
                }}
                language={language}
                onLanguageSelect={changeLanguage}
              />
            )}
          </AnimatePresence>
        </ErrorBoundary>

        <ErrorBoundary inline onError={handleUiError} onReport={handleUiReport}>
          <ChatGPTWelcome enabled={onboardingDone === true} />
        </ErrorBoundary>
      </ErrorBoundary>

      {/* Report Issue Modal & Update Dialog stay mounted outside content ErrorBoundary */}
      <ErrorBoundary inline onError={handleUiError}>
        <ReportIssueModal
          isOpen={modalOpen}
          onClose={closeModal}
          prefill={modalPrefill || undefined}
          onDonateSave={openDonateModal}
        />
      </ErrorBoundary>
      <ErrorBoundary inline onError={handleUiError}>
        <DonateSaveModal isOpen={donateOpen} onClose={() => setDonateOpen(false)} />
        <DonateSavePrompt enabled={onboardingDone === true && !donateOpen} onDonate={openDonateModal} />
      </ErrorBoundary>
      <ErrorBoundary inline onError={handleUiError} onReport={handleUiReport}>
        <UpdateDialog />
      </ErrorBoundary>
    </>
  )
}

export default App
