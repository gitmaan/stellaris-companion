import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import Modal from './Modal'
import { useTranslation } from 'react-i18next'
import type { ChronicleResponse, NarrativeSection } from '../hooks/useBackend'
import { normalizeResolvedLanguage } from '../hooks/useSettings'
import { chapterSections, narrativeSections } from '../lib/chronicleNarrative'
import { publishingErrorText } from '../lib/publishingErrors'
import type {
  ChroniclePublicStory,
  ChroniclePublicationPayload,
  ChroniclePublicationReceipt,
  ChroniclePublicationVisibility,
} from '../global'

interface ChroniclePublishDialogProps {
  isOpen: boolean
  onClose: () => void
  saveId: string | null
  empireName: string
  chronicle: ChronicleResponse | null
  language?: string
}

function PublicationPreview({ story }: { story: ChroniclePublicStory }) {
  const { t } = useTranslation()
  const era = story.document.current_era
  return (
    <details data-publication-preview className="border-t border-border pt-3 text-xs text-text-secondary">
      <summary className="cursor-pointer font-semibold text-accent-cyan hover:underline">
        {t('chronicle.publish.preview')}
      </summary>
      <div className="mt-3 max-h-[45vh] space-y-4 overflow-y-auto rounded border border-border bg-bg-primary/75 p-4 leading-relaxed [overflow-wrap:anywhere] custom-scrollbar">
        <header>
          <h3 className="font-display text-base text-text-primary">{story.title}</h3>
          <p>{story.empire_name} · {story.language}</p>
        </header>
        {story.document.chapters.map(chapter => (
          <section key={chapter.number} className="space-y-2 border-t border-border pt-3">
            <h4 className="font-semibold text-accent-cyan">{chapter.number} · {chapter.title}</h4>
            <p className="font-mono text-[11px]">{chapter.start_date} – {chapter.end_date}</p>
            {chapter.summary !== chapter.title && <p className="italic">{chapter.summary}</p>}
            {chapter.epigraph && <blockquote className="italic">{chapter.epigraph}</blockquote>}
            <PreviewProse {...chapter} />
          </section>
        ))}
        {era && (
          <section className="space-y-2 border-t border-border pt-3">
            <h4 className="font-semibold text-accent-yellow">{t('chronicle.content.currentEra')}</h4>
            <p className="font-mono text-[11px]">
              {era.start_date} · {t('chronicle.content.eventsInEra', { count: era.events_covered })}
            </p>
            <PreviewProse {...era} />
          </section>
        )}
        <details>
          <summary className="cursor-pointer text-accent-cyan hover:underline">{t('chronicle.publish.fields')}</summary>
          <pre data-testid="publication-json" className="mt-2 whitespace-pre-wrap text-[11px]">{JSON.stringify(story, null, 2)}</pre>
        </details>
      </div>
    </details>
  )
}

// The public page shows text without sections exactly as written, markup included.
function withSections<T extends { narrative: string; sections?: NarrativeSection[] | null }>(chapter: T): T {
  const sections = chapterSections(chapter) ?? narrativeSections(chapter.narrative)
  return sections ? { ...chapter, sections } : chapter
}

function PreviewProse({ narrative, sections }: Pick<NonNullable<ChronicleResponse['current_era']>, 'narrative' | 'sections'>) {
  return (
    <div className="space-y-2 whitespace-pre-wrap text-sm text-text-primary">
      {sections?.length ? sections.map((section, index) => (
        <p key={index} className={section.type === 'quote' ? 'italic' : section.type === 'declaration' ? 'font-semibold' : ''}>
          {section.text}
          {section.attribution && <span className="block text-xs text-text-secondary">— {section.attribution}</span>}
        </p>
      )) : narrative}
    </div>
  )
}

function ChroniclePublishDialog({
  isOpen,
  onClose,
  saveId,
  empireName,
  chronicle,
  language,
}: ChroniclePublishDialogProps) {
  const { t, i18n } = useTranslation()
  const defaultTitle = useMemo(
    () => t('chronicle.publish.defaultTitle', { empireName }),
    [empireName, t],
  )
  const [title, setTitle] = useState(defaultTitle)
  // New publications are public by default. The service and stored receipts still
  // support unlisted stories so existing links remain manageable.
  const [visibility, setVisibility] = useState<ChroniclePublicationVisibility>('discoverable')
  const [receipt, setReceipt] = useState<ChroniclePublicationReceipt | null>(null)
  const [loadingStatus, setLoadingStatus] = useState(true)
  const statusSequence = useRef(0)
  const titleEdited = useRef(false)
  const [statusReady, setStatusReady] = useState(false)
  const [eraSelection, setEraSelection] = useState<boolean | null>(null)
  const [preview, setPreview] = useState<{
    source: ChroniclePublicationPayload
    story?: ChroniclePublicStory
    error?: string
  } | null>(null)
  const [submitting, setSubmitting] = useState(false)
  const [removing, setRemoving] = useState(false)
  const [confirmRemove, setConfirmRemove] = useState(false)
  const [copied, setCopied] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [syncWarning, setSyncWarning] = useState<string | null>(null)

  const errorText = useCallback((error: { code?: string; message: string }) => publishingErrorText(error, t), [t])

  const loadStatus = useCallback(async (localOnly = true) => {
    const sequence = ++statusSequence.current
    setStatusReady(false)
    setLoadingStatus(true)
    setError(null)
    try {
      if (!saveId || !window.electronAPI?.chroniclePublishing) {
        setError(t('chronicle.publish.unavailable'))
        return
      }
      const result = await window.electronAPI.chroniclePublishing.status(saveId, localOnly)
      if (sequence !== statusSequence.current) return
      if (!result.ok) {
        setError(errorText(result.error))
        return
      }
      setStatusReady(true)
      setSyncWarning(result.data.syncWarning
        ? errorText({ code: result.data.syncWarningCode, message: result.data.syncWarning }) : null)
      const nextReceipt = result.data.receipt || null
      setReceipt(nextReceipt)
      if (nextReceipt) {
        if (!titleEdited.current) setTitle(nextReceipt.title || defaultTitle)
        setVisibility(nextReceipt.visibility)
      } else {
        if (!titleEdited.current) setTitle(defaultTitle)
        setVisibility('discoverable')
      }
    } catch {
      if (sequence === statusSequence.current) setError(t('chronicle.publish.unavailable'))
    } finally {
      if (sequence === statusSequence.current) setLoadingStatus(false)
    }
  }, [defaultTitle, errorText, saveId, t])

  useEffect(() => {
    if (!isOpen) return
    titleEdited.current = false
    setConfirmRemove(false)
    setCopied(false)
    setError(null)
    setSyncWarning(null)
    setEraSelection(null)
    void loadStatus()
    return () => {
      statusSequence.current++
      setStatusReady(false)
      setPreview(null)
    }
  }, [isOpen, loadStatus])

  // Keep unfinished text out by default when an earlier edit needs review.
  const includeEra = eraSelection ?? !(chronicle?.current_era?.context_stale && chronicle.chapters.length)
  const emptyStory = !chronicle?.chapters.length && !(includeEra && chronicle?.current_era)
  const publication = useMemo<ChroniclePublicationPayload | null>(() => {
    if (!isOpen || !statusReady || !saveId || !chronicle || !title.trim() || emptyStory) return null
    return {
      saveId,
      title: title.trim(),
      empireName,
      language: normalizeResolvedLanguage(language || chronicle.language || i18n.resolvedLanguage || i18n.language),
      visibility,
      document: {
        chapters: chronicle.chapters.map(withSections),
        ...(includeEra && chronicle.current_era ? { current_era: withSections(chronicle.current_era) } : {}),
      },
    }
  }, [isOpen, statusReady, saveId, chronicle, title, emptyStory, empireName, language, i18n.resolvedLanguage, i18n.language, visibility, includeEra])

  useEffect(() => {
    if (!publication || !window.electronAPI?.chroniclePublishing) return
    let active = true
    void window.electronAPI.chroniclePublishing.preview(publication).then(result => {
      if (!active) return
      if (result.ok) setPreview({ source: publication, story: result.data })
      else {
        const { code, chapterLimit } = result.error
        const error = chapterLimit
          ? t('chronicle.publish.chapterLimit', {
            number: chapterLimit.number,
            field: t(chapterLimit.field === 'title' ? 'continuity.chapterTitle' : 'continuity.chapterText'),
            limit: chapterLimit.limit,
          })
          : t(code === 'payload_too_large' ? 'chronicle.publish.tooLarge' : 'chronicle.publish.invalid')
        setPreview({ source: publication, error })
      }
    }).catch(() => {
      if (active) setPreview({ source: publication, error: t('chronicle.publish.unavailable') })
    })
    return () => { active = false }
  }, [publication, t])

  // A previous preview cannot authorize a changed title, selection or campaign.
  const prepared = preview?.source === publication ? preview : null
  const handlePublish = async () => {
    if (!prepared?.story || submitting || removing || !window.electronAPI?.chroniclePublishing) return
    const story = prepared.story
    setSubmitting(true)
    setError(null)
    setSyncWarning(null)
    try {
      const result = await window.electronAPI.chroniclePublishing.publish({
        saveId: prepared.source.saveId,
        title: story.title,
        empireName: story.empire_name,
        language: story.language,
        visibility: story.visibility,
        document: story.document,
      })
      if (!result.ok) {
        setError(errorText(result.error))
        if (result.error.code === 'revision_conflict') {
          // Show the newer story as it stands before anything replaces it.
          titleEdited.current = false
          await loadStatus(false)
          setError(errorText(result.error))
        }
        return
      }
      setReceipt(result.data)
      titleEdited.current = false
      setTitle(result.data.title || title)
      setVisibility(result.data.visibility)
      setCopied(false)
    } catch {
      setError(t('chronicle.publish.unavailable'))
    } finally {
      setSubmitting(false)
    }
  }

  const handleCopy = async () => {
    if (!receipt) return
    const result = await window.electronAPI?.copyToClipboard(receipt.publicUrl)
    if (result?.success) {
      setCopied(true)
      window.setTimeout(() => setCopied(false), 1800)
    }
  }

  const handleOpen = async () => {
    if (!receipt) return
    await window.electronAPI?.openExternal(receipt.publicUrl)
  }

  const handleRemove = async () => {
    if (!saveId || !window.electronAPI?.chroniclePublishing) return
    if (!confirmRemove) {
      setConfirmRemove(true)
      return
    }

    setRemoving(true)
    setError(null)
    try {
      const result = await window.electronAPI.chroniclePublishing.delete(saveId)
      if (!result.ok) {
        setError(errorText(result.error))
        return
      }
      setReceipt(null)
      titleEdited.current = false
      setTitle(defaultTitle)
      setVisibility('discoverable')
      setConfirmRemove(false)
    } finally {
      setRemoving(false)
    }
  }

  const moderationMessage = receipt?.moderationStatus === 'pending'
    ? t('chronicle.publish.pendingReview')
    : receipt?.moderationStatus === 'approved'
      ? t('chronicle.publish.approved')
      : receipt
        ? t('chronicle.publish.unlistedStatus')
        : null

  return (
    <Modal open={isOpen} onClose={submitting || removing ? undefined : onClose} labelledBy="chronicle-publish-title" className="w-full max-w-2xl overflow-y-auto">
            <header className="flex items-start gap-4 border-b border-border p-5">
              <div className="flex-1">
                <p className="text-[10px] uppercase tracking-[0.25em] text-accent-teal mb-1">{t('chronicle.publish.eyebrow')}</p>
                <h2 id="chronicle-publish-title" className="font-display text-xl uppercase tracking-wider text-text-primary">
                  {t('chronicle.publish.title')}
                </h2>
                <p className="mt-2 text-sm text-text-secondary leading-relaxed">{t(visibility === 'unlisted' ? 'chronicle.publish.audienceUnlisted' : 'chronicle.publish.subtitle')}</p>
              </div>
              <button
                type="button"
                onClick={onClose}
                disabled={submitting || removing}
                className="w-8 h-8 rounded border border-border text-text-secondary hover:text-accent-cyan hover:border-accent-cyan/50 disabled:opacity-40 transition-colors"
                aria-label={t('chronicle.publish.close')}
              >
                ×
              </button>
            </header>

            <div className="p-5 space-y-4">
              {loadingStatus ? (
                <div className="h-40 flex items-center justify-center gap-3 text-sm text-text-secondary">
                  <span className="w-4 h-4 border border-accent-cyan border-t-transparent rounded-full animate-spin-loader" />
                  {t('chronicle.publish.checking')}
                </div>
              ) : (
                <>
                  {receipt && (
                    <div className="border border-accent-teal/30 bg-accent-teal/5 rounded-md p-4">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="w-2 h-2 rounded-full bg-accent-teal shadow-[0_0_8px_rgba(45,212,191,0.8)]" />
                        <strong className="text-sm text-accent-teal">{t('chronicle.publish.published')}</strong>
                      </div>
                      {moderationMessage && <p className="mt-2 text-xs text-text-secondary">{moderationMessage}</p>}
                      <div className="mt-4 flex flex-wrap gap-2">
                        <button type="button" onClick={handleCopy} className="px-3 py-2 rounded border border-accent-teal/45 bg-accent-teal/10 text-xs font-semibold text-accent-teal hover:bg-accent-teal/20 transition-colors">
                          {copied ? t('chronicle.publish.copied') : t('chronicle.publish.copyLink')}
                        </button>
                        <button type="button" onClick={handleOpen} className="px-3 py-2 rounded border border-border text-xs text-text-secondary hover:text-text-primary hover:border-accent-cyan/40 transition-colors">
                          {t('chronicle.publish.openStory')}
                        </button>
                      </div>
                    </div>
                  )}

                  {syncWarning && (
                    <div className="border border-accent-yellow/25 bg-accent-yellow/5 rounded-md px-4 py-3 text-xs text-accent-yellow">
                      {t('chronicle.publish.syncWarning', { message: syncWarning })}
                    </div>
                  )}

                  <div>
                    <label htmlFor="chronicle-publication-title" className="block text-xs uppercase tracking-wider text-text-secondary mb-2">
                      {t('chronicle.publish.storyTitle')}
                    </label>
                    <input
                      id="chronicle-publication-title"
                      value={title}
                      onChange={(event) => { titleEdited.current = true; setTitle(event.target.value.slice(0, 120)) }}
                      disabled={submitting || removing}
                      maxLength={120}
                      className="w-full rounded-md border border-border bg-bg-tertiary px-3 py-2.5 text-sm text-text-primary focus:outline-none focus:border-accent-cyan/60"
                    />
                    {title.length >= 100 && (
                      <p className="mt-1 text-right text-[10px] text-text-muted">{title.length}/120</p>
                    )}
                  </div>

                  {chronicle?.current_era && (
                    <div>
                      <label className="flex cursor-pointer items-center gap-2 text-sm text-text-primary">
                        <input type="checkbox" className="accent-accent-cyan"
                          checked={includeEra} disabled={submitting || removing}
                          onChange={event => setEraSelection(event.target.checked)} />
                        {t('chronicle.publish.includeEra')}
                      </label>
                      {chronicle.current_era.context_stale && includeEra && (
                        <p className="mt-1 text-xs text-accent-yellow">{t('chronicle.content.eraReview')}</p>
                      )}
                      {emptyStory && <p role="status" className="mt-1 text-xs text-accent-yellow">{t('chronicle.publish.eraRequired')}</p>}
                    </div>
                  )}

                  {prepared?.story && <PublicationPreview story={prepared.story} />}

                  <div className="rounded-md border border-border bg-bg-primary/50 p-4">
                    <h3 className="text-xs uppercase tracking-wider text-text-primary">{t('chronicle.publish.privacyTitle')}</h3>
                    <p className="mt-2 text-xs leading-relaxed text-text-secondary">
                      {t('chronicle.publish.privacyStoryOnly')} {t('chronicle.publish.privacyNoSave')}
                    </p>
                    <details className="mt-3 text-xs text-text-secondary">
                      <summary className="cursor-pointer select-none text-accent-cyan/80 hover:text-accent-cyan transition-colors">
                        {t('chronicle.publish.privacyLearnMore')}
                      </summary>
                      <p className="mt-2 leading-relaxed">{t('chronicle.publish.privacyKey')}</p>
                    </details>
                  </div>

                  {(error || prepared?.error) && (
                    <div role="alert" className="rounded-md border border-accent-red/30 bg-accent-red/10 px-4 py-3 text-sm text-accent-red">
                      {error || prepared?.error}
                    </div>
                  )}

                  {receipt && (
                    <details className="rounded-md border border-border/80 bg-bg-primary/30 px-4 py-3">
                      <summary className="cursor-pointer select-none text-xs text-text-secondary hover:text-text-primary transition-colors">
                        {t('chronicle.publish.manageStory')}
                      </summary>
                      <div className="mt-3 flex flex-wrap gap-2 border-t border-border/70 pt-3">
                        <button type="button" disabled={removing || submitting} onClick={() => void loadStatus(false)}
                          className="rounded border border-border px-3 py-2 text-xs text-text-secondary hover:text-accent-cyan">
                          {t('chronicle.publish.refreshStatus')}
                        </button>
                        <button
                          type="button"
                          onClick={handleRemove}
                          disabled={removing || submitting}
                          className={`px-3 py-2 text-xs rounded border transition-colors disabled:opacity-50 ${confirmRemove ? 'border-accent-red bg-accent-red/15 text-accent-red' : 'border-accent-red/25 text-accent-red/70 hover:text-accent-red hover:border-accent-red/50'}`}
                        >
                          {removing
                            ? t('chronicle.publish.removing')
                            : confirmRemove
                              ? t('chronicle.publish.confirmRemove')
                              : t('chronicle.publish.remove')}
                        </button>
                      </div>
                    </details>
                  )}

                  <div className="flex justify-end border-t border-border pt-5">
                    <button
                      type="button"
                      onClick={handlePublish}
                      disabled={submitting || removing || !prepared?.story}
                      className="px-5 py-2.5 rounded border border-accent-cyan/50 bg-accent-cyan/10 text-xs font-semibold uppercase tracking-wider text-accent-cyan hover:bg-accent-cyan/20 disabled:opacity-40 disabled:cursor-not-allowed transition-colors"
                    >
                      {submitting
                        ? t(receipt ? 'chronicle.publish.updating' : 'chronicle.publish.publishing')
                        : t(receipt ? 'chronicle.publish.update' : 'chronicle.publish.publish')}
                    </button>
                  </div>
                </>
              )}
            </div>
              </Modal>
  )
}

export default ChroniclePublishDialog
