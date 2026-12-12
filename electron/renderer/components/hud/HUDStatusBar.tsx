import React, { useState, useEffect, useCallback } from 'react'
import { useTranslation } from 'react-i18next'
import { BackendStatusEvent } from '../../hooks/useBackend'
import { useToast } from '../Toast'
import { HUDLabel, HUDValue } from './HUDText'

type ConnectionStatus = 'ready' | 'warning' | 'stale' | 'error' | 'analyzing' | 'connecting' | 'no-save' | 'not-configured' | 'disconnected'

interface StatusState {
  connectionStatus: ConnectionStatus
  empireName: string | null
  gameDate: string | null
  stage: string | null
  error: string | null
}

function isStaleBriefingError(stage: string | null, lastError: string | null): boolean {
  if (stage === 'error') return true
  if (!lastError) return false
  return /\b(t2 failed|tier 2|activation failed|extraction failed)\b/i.test(lastError)
}

function getConnectionStatus(payload: BackendStatusEvent | null): ConnectionStatus {
  if (!payload) return 'disconnected'

  if (payload.connected === false) {
    return payload.backend_configured ? 'disconnected' : 'not-configured'
  }

  const healthy = payload.status === 'healthy' || payload.status === 'ok'
  if (!healthy) return 'disconnected'

  const stage = payload.ingestion?.stage ?? null
  const lastError = payload.ingestion?.last_error ?? null

  if (!payload.save_loaded) {
    if (stage === 'error' || Boolean(lastError)) return 'error'
    if (
      stage === 'waiting_for_stable_save' ||
      stage === 'parsing_t0' ||
      stage === 'precomputing_t2' ||
      stage === 'persisting'
    ) {
      return 'analyzing'
    }
    return 'no-save'
  }

  if (!payload.precompute_ready) {
    return stage === 'error' || Boolean(lastError) ? 'error' : 'analyzing'
  }

  if (lastError) {
    return isStaleBriefingError(stage, lastError) ? 'stale' : 'warning'
  }
  if (stage === 'error') return 'stale'

  return 'ready'
}

function getStageLabel(
  stage: string | null,
  t: (key: string, options?: Record<string, unknown>) => string,
): string | null {
  if (!stage) return null
  const stageKey = stage.replace(/-/g, '_')
  return t(`status.stages.${stageKey}`, { defaultValue: '' }) || null
}

function getStatusLabel(status: ConnectionStatus, stage: string | null, t: (key: string, options?: Record<string, unknown>) => string): string {
  switch (status) {
    case 'ready': return t('status.ready')
    case 'warning': return t('status.historyNotSaved')
    case 'stale': return t('status.updateFailed')
    case 'error': return t('status.analysisFailed')
    case 'analyzing': {
      const label = getStageLabel(stage, t)
      return label ? t('status.analyzingWithStage', { stage: label }) : t('status.analyzing')
    }
    case 'connecting': return t('status.connecting')
    case 'no-save': return t('status.noSave')
    case 'not-configured': return t('status.notConfigured')
    case 'disconnected': return t('status.disconnected')
  }
}

const statusColors: Record<ConnectionStatus, string> = {
  ready: 'text-accent-green',
  warning: 'text-accent-yellow',
  stale: 'text-accent-yellow',
  error: 'text-accent-red',
  analyzing: 'text-accent-yellow',
  connecting: 'text-accent-yellow',
  'no-save': 'text-accent-cyan',
  'not-configured': 'text-accent-orange',
  disconnected: 'text-accent-red',
}

interface HUDStatusBarProps {
  transmissionsOpen?: boolean
  transmissionsTotal?: number
  transmissionsUnread?: number
  onToggleTransmissions?: () => void
  onReportIngestionIssue?: (error?: string | null) => void
}

export const HUDStatusBar: React.FC<HUDStatusBarProps> = ({
  transmissionsOpen = false,
  transmissionsTotal = 0,
  transmissionsUnread = 0,
  onToggleTransmissions,
  onReportIngestionIssue,
}) => {
  const { t } = useTranslation()
  const { showToast } = useToast()
  const [state, setState] = useState<StatusState>({
    connectionStatus: 'connecting',
    empireName: null,
    gameDate: null,
    stage: null,
    error: null,
  })
  const [retrying, setRetrying] = useState(false)
  const [restarting, setRestarting] = useState(false)
  const [alwaysOnTop, setAlwaysOnTop] = useState(false)
  const [pinBusy, setPinBusy] = useState(false)

  useEffect(() => {
    const controls = window.electronAPI?.windowControls
    if (!controls) return
    let active = true
    controls.getAlwaysOnTop().then((enabled) => {
      if (active) setAlwaysOnTop(Boolean(enabled))
    }).catch(() => {})
    const cleanup = controls.onAlwaysOnTopChanged((enabled) => {
      setAlwaysOnTop(Boolean(enabled))
    })
    return () => {
      active = false
      if (typeof cleanup === 'function') cleanup()
    }
  }, [])

  const handleTogglePin = useCallback(async () => {
    const controls = window.electronAPI?.windowControls
    if (!controls || pinBusy) return
    const next = !alwaysOnTop
    setPinBusy(true)
    setAlwaysOnTop(next)
    try {
      const result = await controls.setAlwaysOnTop(next)
      if (result?.ok) {
        setAlwaysOnTop(Boolean(result.enabled))
      } else {
        setAlwaysOnTop(!next)
      }
    } catch {
      setAlwaysOnTop(!next)
    } finally {
      setPinBusy(false)
    }
  }, [alwaysOnTop, pinBusy])

  useEffect(() => {
    if (!window.electronAPI?.onBackendStatus) {
      setState(prev => (prev.connectionStatus === 'disconnected' ? prev : { ...prev, connectionStatus: 'disconnected' }))
      return
    }

    const cleanup = window.electronAPI.onBackendStatus((health) => {
      const next: StatusState = {
        connectionStatus: getConnectionStatus(health),
        empireName: health?.empire_name ?? null,
        gameDate: health?.game_date ?? null,
        stage: health?.ingestion?.stage ?? null,
        error: health?.ingestion?.last_error ?? null,
      }
      setState(prev => (
        prev.connectionStatus === next.connectionStatus &&
        prev.empireName === next.empireName &&
        prev.gameDate === next.gameDate &&
        prev.stage === next.stage &&
        prev.error === next.error
          ? prev
          : next
      ))
    })

    return () => {
      if (typeof cleanup === 'function') cleanup()
    }
  }, [])

  const handleRetryIngestion = useCallback(async () => {
    if (!window.electronAPI?.backend?.retryIngestion || retrying) return
    setRetrying(true)
    try {
      const result = await window.electronAPI.backend.retryIngestion()
      if (!result?.ok) {
        showToast({
          type: 'error',
          message: result?.error || t('chat.welcome.analysisFailed'),
        })
      } else if (result.data?.ok === false) {
        showToast({
          type: 'error',
          message: t('chat.welcome.analysisFailed'),
        })
      }
    } catch {
      showToast({
        type: 'error',
        message: t('chat.welcome.analysisFailed'),
      })
    } finally {
      setRetrying(false)
    }
  }, [retrying, showToast, t])

  const handleRestartBackend = useCallback(async () => {
    if (!window.electronAPI?.backend?.restart || restarting) return
    setRestarting(true)
    try {
      const result = await window.electronAPI.backend.restart()
      if (!result?.ok) {
        showToast({
          type: 'error',
          message: result?.error || t('visualQuality.offline'),
        })
      }
    } catch {
      showToast({
        type: 'error',
        message: t('visualQuality.offline'),
      })
    } finally {
      setRestarting(false)
    }
  }, [restarting, showToast, t])

  const statusColor = statusColors[state.connectionStatus]
  const statusLabel = getStatusLabel(state.connectionStatus, state.stage, t)
  const canRecoverIngestion = state.connectionStatus === 'error' || state.connectionStatus === 'stale'
  const canRestartBackend = state.connectionStatus === 'disconnected' && Boolean(window.electronAPI?.backend?.restart)

  return (
    <div className="grid grid-cols-[minmax(0,1fr)_minmax(0,0.55fr)] items-center gap-4 px-6 h-12 title-bar-drag-region status-bar z-50 pointer-events-none">
      {/* Left: Empire Info */}
      <div className="status-empire flex min-w-0 items-center gap-3 pointer-events-auto">
        <div className="w-2 h-2 shrink-0 bg-accent-cyan rounded-full shadow-glow-sm" />
        <h2 title={state.empireName ?? t('status.unknownEmpire')} className="truncate font-display font-bold text-sm tracking-wide text-text-primary uppercase">
          {state.empireName ?? t('status.unknownEmpire')}
        </h2>
        {state.gameDate && (
          <>
            <span className="status-divider w-4 h-px shrink-0 bg-white/30" />
            <HUDValue className="text-xs text-text-secondary whitespace-nowrap tabular-nums">{state.gameDate}</HUDValue>
          </>
        )}
      </div>

      {/* Right: Status */}
      <div className="flex min-w-0 items-center justify-end gap-2 pointer-events-auto" title={state.error ?? statusLabel}>
        {onToggleTransmissions && transmissionsTotal > 0 && (
          <button
            type="button"
            onClick={onToggleTransmissions}
            className={`mr-3 inline-flex items-center gap-1.5 px-2.5 py-1 rounded-sm border transition-colors ${
              transmissionsOpen
                ? 'border-accent-cyan/50 bg-accent-cyan/10 text-accent-cyan'
                : 'border-white/15 bg-black/30 text-text-secondary hover:text-text-primary hover:border-white/35'
            }`}
            title={t('announcements.title')}
            aria-label={t('announcements.title')}
            aria-expanded={transmissionsOpen}
          >
            <span className="text-[10px]">{'\u25C8'}</span>
            <span className="hidden xl:inline font-mono text-[10px] tracking-[0.14em] uppercase">
              {t('announcements.title')}
            </span>
            {transmissionsUnread > 0 && (
              <span className="w-1.5 h-1.5 rounded-full bg-accent-cyan shadow-glow-dot animate-pulse" />
            )}
          </button>
        )}
        {canRestartBackend && (
          <button
            type="button"
            data-advisor-recovery="restart"
            onClick={() => void handleRestartBackend()}
            disabled={restarting}
            className="shrink-0 px-2 py-0.5 rounded-sm border border-accent-cyan/40 bg-accent-cyan/10 font-mono text-[10px] uppercase tracking-wider text-accent-cyan hover:bg-accent-cyan/20 disabled:opacity-50 transition-colors"
          >
            {restarting ? t('common.restarting') : t('common.restartService')}
          </button>
        )}
        {canRecoverIngestion && (
          <div className="flex shrink-0 items-center gap-1.5">
            <button
              type="button"
              onClick={() => void handleRetryIngestion()}
              disabled={retrying}
              className="px-2 py-0.5 rounded-sm border border-accent-cyan/40 bg-accent-cyan/10 font-mono text-[10px] uppercase tracking-wider text-accent-cyan hover:bg-accent-cyan/20 disabled:opacity-50 transition-colors"
            >
              {retrying ? t('common.retrying') : t('common.retry')}
            </button>
            {onReportIngestionIssue && (
              <button
                type="button"
                onClick={() => onReportIngestionIssue(state.error)}
                className="px-2 py-0.5 rounded-sm border border-white/15 bg-black/30 font-mono text-[10px] uppercase tracking-wider text-text-secondary hover:text-text-primary hover:border-white/35 transition-colors"
              >
                {t('recovery.report')}
              </button>
            )}
          </div>
        )}
        <HUDLabel className={`status-label-text ${statusColor} truncate whitespace-nowrap transition-colors duration-150`}>
          {statusLabel}
        </HUDLabel>
        <div className={`w-1.5 h-1.5 shrink-0 rounded-full ${statusColor.replace('text-', 'bg-')} shadow-glow-sm`} />
        {window.electronAPI?.windowControls && (
          <button
            type="button"
            onClick={() => void handleTogglePin()}
            disabled={pinBusy}
            aria-pressed={alwaysOnTop}
            aria-label={t(alwaysOnTop ? 'window.unpinAria' : 'window.pinAria')}
            title={t(alwaysOnTop ? 'window.unpinAria' : 'window.pinAria')}
            className={`ml-1 inline-flex h-6 w-6 shrink-0 items-center justify-center rounded-sm border transition-colors ${
              alwaysOnTop
                ? 'border-accent-cyan/60 bg-accent-cyan/15 text-accent-cyan shadow-glow-sm'
                : 'border-white/15 bg-black/30 text-text-secondary hover:border-white/35 hover:text-text-primary'
            } disabled:opacity-50`}
          >
            <svg
              aria-hidden="true"
              viewBox="0 0 16 16"
              className="h-3.5 w-3.5"
              fill={alwaysOnTop ? 'currentColor' : 'none'}
              stroke="currentColor"
              strokeWidth="1.5"
              strokeLinecap="round"
              strokeLinejoin="round"
            >
              <path d="M5.5 2.5h5l-.75 3.75 2 2v1H4.25v-1l2-2L5.5 2.5Z" />
              <path d="M8 9.25V14" />
            </svg>
          </button>
        )}
      </div>
    </div>
  )
}
