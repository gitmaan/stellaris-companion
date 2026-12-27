import { useState, useEffect } from 'react'
import { motion, useReducedMotion } from 'framer-motion'
import Modal from './Modal'
import ReleaseNotesLink from './ReleaseNotesLink'
import { useTranslation } from 'react-i18next'

interface UpdateState {
  available: boolean
  downloaded: boolean
  version?: string
  releaseName?: string
  releaseNotes?: string
  checking: boolean
  downloading: boolean
  installing: boolean
  progress: number
  error?: string
  dismissed?: { version?: string; downloaded: boolean }
}

interface UpdateInfoPayload {
  version?: string
  releaseName?: string
  releaseNotes?: string
}

function decodeHtmlEntities(value: string): string {
  return value
    .replace(/&nbsp;/gi, ' ')
    .replace(/&amp;/gi, '&')
    .replace(/&lt;/gi, '<')
    .replace(/&gt;/gi, '>')
    .replace(/&quot;/gi, '"')
    .replace(/&#39;/gi, "'")
}

function stripReleaseNoteHtml(value: string): string {
  return decodeHtmlEntities(
    value
      .replace(/\r\n/g, '\n')
      .replace(/<\s*li\b[^>]*>/gi, '\n- ')
      .replace(/<\s*\/li\s*>/gi, '')
      .replace(/<\s*br\s*\/?>/gi, '\n')
      .replace(/<\s*\/p\s*>/gi, '\n')
      .replace(/<\s*p\b[^>]*>/gi, '')
      .replace(/<\s*\/?(ul|ol|div|section|article|h[1-6])\b[^>]*>/gi, '\n')
      .replace(/<[^>]+>/g, ' ')
  )
}

function normalizeReleaseNotes(value: unknown): string | undefined {
  if (typeof value !== 'string') return undefined
  const trimmed = stripReleaseNoteHtml(value)
    .replace(/[ \t]+\n/g, '\n')
    .replace(/\n{3,}/g, '\n\n')
    .replace(/[ \t]{2,}/g, ' ')
    .trim()
  return trimmed.length > 0 ? trimmed : undefined
}

function normalizeNoteLine(line: string): string {
  return stripReleaseNoteHtml(line)
    .replace(/\[([^\]]+)\]\([^)]+\)/g, '$1')
    .replace(/\*\*([^*]+)\*\*/g, '$1')
    .replace(/\*([^*]+)\*/g, '$1')
    .replace(/`([^`]+)`/g, '$1')
    .replace(/^#+\s*/, '')
    .trim()
}

function extractReleaseHighlights(releaseNotes?: string, maxHighlights = 5): string[] {
  if (!releaseNotes) return []

  const lines = releaseNotes
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean)

  const bullets = lines
    .map((line) => {
      const match = line.match(/^[-*•]\s+(.+)$/) || line.match(/^\d+\.\s+(.+)$/)
      return match ? normalizeNoteLine(match[1]) : ''
    })
    .filter(Boolean)

  if (bullets.length > 0) {
    return bullets.slice(0, maxHighlights)
  }

  return lines
    .filter((line) => !line.startsWith('#'))
    .map((line) => normalizeNoteLine(line))
    .filter(Boolean)
    .slice(0, Math.min(maxHighlights, 3))
}

/** Notes already shown belong to this update only if it is the same version. */
function sameVersion(state: UpdateState, info?: UpdateInfoPayload): UpdateState | undefined {
  return !info?.version || state.version === info.version ? state : undefined
}

function isSameDownload(state: UpdateState, info?: UpdateInfoPayload): boolean {
  return state.downloaded && state.version === info?.version
}

export default function UpdateDialog() {
  const { t } = useTranslation()
  const reducedMotion = useReducedMotion()
  const [update, setUpdate] = useState<UpdateState>({
    available: false,
    downloaded: false,
    checking: false,
    downloading: false,
    installing: false,
    progress: 0,
  })

  // Hydrate cached updater state on mount without triggering a duplicate network check
  useEffect(() => {
    const api = window.electronAPI
    if (!api?.getUpdateState) return
    let cancelled = false

    const syncUpdateState = async () => {
      try {
        const result = await api.getUpdateState()
        if (cancelled || !result) return
        const releaseNotes = normalizeReleaseNotes(result.releaseNotes)
        const isDownloaded = Boolean(result.downloaded)
        const isAvailable = Boolean(result.updateAvailable || isDownloaded)
        if (isAvailable) {
          setUpdate(prev => {
            const resolvedDownloaded = isDownloaded || prev.downloaded
            return {
              ...prev,
              available: true,
              downloaded: resolvedDownloaded,
              version: result.version ?? prev.version,
              releaseName: typeof result.releaseName === 'string' ? result.releaseName : prev.releaseName,
              releaseNotes: releaseNotes ?? prev.releaseNotes,
              downloading: resolvedDownloaded ? false : Boolean(result.downloading ?? true),
              installing: Boolean(result.installing || prev.installing),
              progress: resolvedDownloaded
                ? 100
                : typeof result.progress === 'number' && Number.isFinite(result.progress)
                  ? result.progress
                  : prev.progress,
              error: typeof result.error === 'string' ? result.error : prev.error,
            }
          })
        }
      } catch (err) {
        console.error('Failed to read update state:', err)
      }
    }

    void syncUpdateState()
    return () => { cancelled = true }
  }, [])

  // Listen for update events
  useEffect(() => {
    const api = window.electronAPI
    if (!api) return

    const unlistenUpdateAvailable = api.onUpdateAvailable?.((info: UpdateInfoPayload) => {
      const releaseNotes = normalizeReleaseNotes(info?.releaseNotes)
      setUpdate(prev => ({
        ...prev,
        // Checks repeat every hour. Ask again only about a version the player has not dismissed.
        available: prev.available || prev.dismissed?.version !== info?.version,
        downloaded: isSameDownload(prev, info),
        version: info?.version ?? prev.version,
        releaseName: info?.releaseName ?? sameVersion(prev, info)?.releaseName,
        releaseNotes: releaseNotes ?? sameVersion(prev, info)?.releaseNotes,
        downloading: !isSameDownload(prev, info),
        progress: isSameDownload(prev, info) ? 100 : 0,
        error: undefined,
      }))
    })

    const unlistenDownloadProgress = api.onUpdateDownloadProgress?.((progress: number) => {
      setUpdate(prev => ({
        ...prev,
        available: prev.available || !prev.dismissed,
        downloading: !prev.downloaded,
        progress: prev.downloaded ? 100 : progress,
        error: undefined,
      }))
    })

    const unlistenUpdateDownloaded = api.onUpdateDownloaded?.((info: UpdateInfoPayload) => {
      const releaseNotes = normalizeReleaseNotes(info?.releaseNotes)
      setUpdate(prev => ({
        ...prev,
        // "Later" during a download still allows one reminder when it is ready.
        available: prev.available || prev.dismissed?.version !== info?.version || !prev.dismissed?.downloaded,
        downloaded: true,
        version: info?.version ?? prev.version,
        releaseName: info?.releaseName ?? sameVersion(prev, info)?.releaseName,
        releaseNotes: releaseNotes ?? sameVersion(prev, info)?.releaseNotes,
        downloading: false,
        installing: false,
        progress: 100,
      }))
    })

    const unlistenUpdateInstalling = api.onUpdateInstalling?.(() => {
      setUpdate(prev => ({
        ...prev,
        available: true,
        installing: true,
        downloading: false,
        error: undefined,
      }))
    })

    const unlistenUpdateError = api.onUpdateError?.((error: string) => {
      // A failed background check does not affect an update that is ready to install.
      setUpdate(prev => prev.downloaded && !prev.installing ? prev : ({
        ...prev,
        installing: false,
        downloading: false,
        error,
      }))
    })

    return () => {
      unlistenUpdateAvailable?.()
      unlistenDownloadProgress?.()
      unlistenUpdateDownloaded?.()
      unlistenUpdateInstalling?.()
      unlistenUpdateError?.()
    }
  }, [])

  const handleInstall = async () => {
    const api = window.electronAPI
    if (!api?.installUpdate) return

    setUpdate(prev => ({
      ...prev,
      installing: true,
      error: undefined,
    }))

    try {
      const result = await api.installUpdate()
      if (!result?.success) {
        setUpdate(prev => ({
          ...prev,
          installing: false,
          error: result?.error || t('update.installError'),
        }))
      }
    } catch (err) {
      console.error('Failed to install update:', err)
      setUpdate(prev => ({
        ...prev,
        installing: false,
        error: t('update.installError'),
      }))
    }
  }

  const handleDismiss = () => {
    if (update.installing) return

    setUpdate(prev => ({
      ...prev,
      available: false,
      dismissed: { version: prev.version, downloaded: prev.downloaded },
      error: undefined,
    }))
  }

  const releaseHighlights = extractReleaseHighlights(update.releaseNotes)
  const releaseName = update.releaseName?.trim()
  const releaseNameVersion = releaseName?.replace(/^Stellaris Companion\s+/i, '').replace(/^v(?=\d)/i, '')
  const showReleaseName = releaseName && releaseNameVersion !== update.version

  return (
    <Modal open={update.available} onClose={update.installing ? undefined : handleDismiss} label={t('update.title')} className="w-full max-w-md overflow-y-auto p-6">
          {/* Corner accents */}
          <div className="absolute top-0 left-0 w-3 h-3 border-l-2 border-t-2 border-accent-cyan/50" />
          <div className="absolute top-0 right-0 w-3 h-3 border-r-2 border-t-2 border-accent-cyan/50" />
          <div className="absolute bottom-0 left-0 w-3 h-3 border-l-2 border-b-2 border-accent-cyan/50" />
          <div className="absolute bottom-0 right-0 w-3 h-3 border-r-2 border-b-2 border-accent-cyan/50" />

          {/* Glow effect */}
          <div className="absolute inset-0 rounded-lg pointer-events-none shadow-inset-cyan" />

          <div className="relative z-10">
            {/* Header */}
            <div className="mb-6">
              <h2 className="text-xl font-bold text-accent-cyan mb-1 tracking-wide">
                {t('update.title')}
              </h2>
              <p className="text-text-secondary text-sm">
                Stellaris Companion {update.version}
              </p>
              {showReleaseName && (
                <p className="text-text-muted text-xs mt-1">
                  {releaseName}
                </p>
              )}
            </div>

            {/* Content */}
            {update.error ? (
              <div className="mb-6 p-4 bg-accent-red/10 border border-accent-red/40 rounded-md">
                <p className="text-accent-red text-sm">{update.error}</p>
              </div>
            ) : (
              <div className="mb-6">
                {update.installing ? (
                  <p className="text-text-primary text-sm mb-4">
                    {t('update.installingBody')}
                  </p>
                ) : (
                  <p className="text-text-primary text-sm mb-4">
                    {t('update.readyBody')}
                  </p>
                )}

                {releaseHighlights.length > 0 && !update.installing && (
                  <div className="mb-4 p-3 bg-bg-tertiary/40 border border-border/50 rounded-md">
                    <p className="text-[11px] text-accent-cyan font-semibold uppercase tracking-wider">
                      {t('update.whatsNew')}
                    </p>
                    <ul className="mt-2 space-y-1.5">
                      {releaseHighlights.map((item, idx) => (
                        <li key={`${idx}-${item}`} className="text-xs text-text-secondary leading-relaxed flex items-start gap-2">
                          <span className="text-accent-cyan mt-[1px]">•</span>
                          <span>{item}</span>
                        </li>
                      ))}
                    </ul>
                    {update.version && (
                      <div className="mt-2">
                        <ReleaseNotesLink version={update.version} notes={update.releaseNotes} />
                      </div>
                    )}
                  </div>
                )}

                {/* Progress bar */}
                {update.downloading && (
                  <div className="mb-4">
                    <div className="flex items-center justify-between mb-2">
                      <span className="text-xs text-text-secondary">{t('update.downloading')}</span>
                      <span className="text-xs text-accent-cyan font-semibold">{update.progress}%</span>
                    </div>
                    <div className="w-full h-2 bg-bg-tertiary rounded-full overflow-hidden border border-border/50">
                      <motion.div
                        className="h-full bg-gradient-to-r from-accent-cyan to-accent-teal"
                        style={{
                          boxShadow: '0 0 10px rgb(var(--color-accent-cyan) / 0.6)',
                        }}
                        initial={{ width: 0 }}
                        animate={{ width: `${update.progress}%` }}
                        transition={{ duration: reducedMotion ? 0 : 0.16 }}
                      />
                    </div>
                  </div>
                )}

                {(update.downloaded || (update.progress === 100 && !update.downloading)) && (
                  <div className="mb-4 p-3 bg-accent-green/10 border border-accent-green/40 rounded-md">
                    <p className="text-accent-green text-xs font-semibold">
                      ✓ {t('common.downloadedReady')}
                    </p>
                  </div>
                )}

                {update.installing && (
                  <div className="mb-4 p-3 bg-accent-cyan/10 border border-accent-cyan/40 rounded-md">
                    <p className="text-accent-cyan text-xs font-semibold">
                      {t('update.applying')}
                    </p>
                  </div>
                )}

                {update.checking && !update.installing && !update.downloading && (
                  <p className="text-xs text-text-secondary">{t('update.checking')}</p>
                )}
              </div>
            )}

            {/* Actions */}
            <div className="flex gap-3">
              <button
                onClick={handleDismiss}
                disabled={update.installing}
                className="flex-1 px-4 py-2.5 bg-bg-tertiary hover:bg-bg-elevated border border-border rounded text-text-primary text-sm font-semibold uppercase tracking-wider transition-colors"
              >
                {update.error ? t('common.close') : t('common.later')}
              </button>

              {(!update.error || update.downloaded) && (
                <button
                  onClick={handleInstall}
                  disabled={update.installing || (!update.downloaded && update.downloading && update.progress < 100)}
                  className="flex-1 px-4 py-2.5 bg-gradient-to-r from-accent-cyan/20 to-accent-teal/20 hover:from-accent-cyan/30 hover:to-accent-teal/30 border border-accent-cyan/50 hover:border-accent-cyan rounded text-accent-cyan text-sm font-semibold uppercase tracking-wider transition-all disabled:opacity-50 disabled:cursor-not-allowed"
                  style={{
                    boxShadow: '0 0 10px rgb(var(--color-accent-cyan) / 0.2)',
                  }}
                >
                  {update.installing
                    ? t('update.applyingButton')
                    : (!update.downloaded && update.downloading)
                      ? t('update.downloadingButton', { progress: update.progress })
                      : t('update.installRestart')}
                </button>
              )}
            </div>
          </div>
    </Modal>
  )
}
