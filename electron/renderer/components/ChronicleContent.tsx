import { useEffect, useMemo, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import {
  ChronicleChapter,
  type ChronicleDraft,
  CurrentEra,
  NarrativeSection,
  type ChapterSourceEventsResponse,
  type ChronicleEventReference,
} from '../hooks/useBackend'
import { chapterSections, parseNarrative } from '../lib/chronicleNarrative'
import { eventText } from '../lib/eventText'
import { toRoman } from '../lib/roman'
import Tooltip from './Tooltip'

interface ChronicleContentProps {
  saveId?: string | null
  revision?: string
  coverageDate?: string | null
  mutationBusy?: boolean
  onEdit?: (chapterNumber: number, revision: string, title: string, narrative: string) => Promise<boolean>
  onUndo?: (chapterNumber: number, revision: string) => void
  onRefreshEra?: () => void
  /** `line` is the event as the player sees it; the reference keeps its recorded summary. */
  onAskEvent?: (event: Omit<ChronicleEventReference, 'language'>, line: string) => void
  onLoadChapterEvents?: (
    chapterNumber: number,
    chapterId?: string,
  ) => Promise<{ data: ChapterSourceEventsResponse | null; error: string | null; errorCode?: string | null }>
  empireName: string
  chapters: ChronicleChapter[]
  currentEra: CurrentEra | null
  drafts: ChronicleDraft[]
  legacyChronicle?: string
  onRegenerate: (chapterNumber: number, regenerationInstructions?: string) => void
  confirmingRegen: number | null
  onCancelRegen: () => void
  regeneratingChapter: number | null
  justRegenerated: number | null
}

/**
 * ChronicleContent - Main content panel for the Galactic Archives
 * Renders all chapters in sequence with current era at the bottom
 */
function ChronicleContent({
  saveId, revision, coverageDate, mutationBusy, onEdit, onUndo, onLoadChapterEvents,
  onRefreshEra, onAskEvent, empireName,
  chapters,
  currentEra,
  drafts,
  legacyChronicle,
  onRegenerate,
  confirmingRegen,
  onCancelRegen,
  regeneratingChapter,
  justRegenerated,
}: ChronicleContentProps) {
  const { t } = useTranslation()
  return (
    <article className="max-w-[800px] mx-auto">
      {/* Empire header */}
      <header className="chronicle-header text-center mb-5 lg:mb-8 relative">
        <ChronicleHeading empireName={empireName} coverageDate={drafts.filter(draft => !draft.rewrite).pop()?.end_date || coverageDate} />
        <div className="energy-line mt-4 max-w-[200px] mx-auto" />
      </header>

      {chapters.length === 0 && !currentEra && legacyChronicle?.trim() && (
        <section className="chronicle-narrative text-base leading-relaxed text-text-primary">
          {renderNarrative(legacyChronicle)}
        </section>
      )}

      {chapters.length === 0 && !currentEra && !drafts.length && !legacyChronicle?.trim() && (
        <div className="flex flex-col items-center justify-center text-center text-text-secondary text-sm h-[200px] gap-3">
          <h2>{t('chronicle.page.emptyTitle')}</h2>
          <p>{t('chronicle.page.emptyBody')}</p>
        </div>
      )}

      {chapters.map(chapter => (
        <ChapterBlock
          key={`${saveId}:${chapter.number}`}
          chapter={chapter}
          saveId={saveId}
          revision={revision}
          mutationBusy={mutationBusy}
          onEdit={onEdit}
          onUndo={onUndo}
          onLoadChapterEvents={onLoadChapterEvents}
          onAskEvent={onAskEvent}
          onRegenerate={onRegenerate}
          confirmingRegen={confirmingRegen}
          onCancelRegen={onCancelRegen}
          regeneratingChapter={regeneratingChapter}
          justRegenerated={justRegenerated}
          rewrite={drafts.find(draft => draft.rewrite && draft.number === chapter.number)}
        />
      ))}

      {drafts.filter(draft => !draft.rewrite).map((draft, index) => (
        <DraftBlock key={draft.number ?? 'era'} draft={draft} writing={index === drafts.length - 1} />
      ))}

      {currentEra && <CurrentEraBlock
        key={`${saveId}:${revision}`}
        currentEra={currentEra}
        onRefresh={onRefreshEra}
        busy={mutationBusy || regeneratingChapter !== null}
      />}
    </article>
  )
}

function ChronicleHeading({ empireName, coverageDate }: {
  empireName: string
  coverageDate?: string | null
}) {
  const { t } = useTranslation()
  const title = t('chronicle.content.title', { empireName })
  return <div className="min-w-0">
    <h1 title={title} className="chronicle-display-title font-display tracking-wide text-text-primary text-glow-sm uppercase text-lg lg:text-2xl leading-relaxed break-words">
      <span aria-hidden="true" className="text-accent-cyan mr-2">◈</span>
      {title}
    </h1>
    {coverageDate && <p className="mt-3 text-xs text-text-secondary">{t('continuity.storyCoverage', { date: coverageDate })}</p>}
  </div>
}

/**
 * Single chapter block with its own memoized narrative
 */
interface EditStart { revision: string; id?: string; title: string; narrative: string }

// Another campaign replaces every chapter on the page. Unsaved text waits here.
const chapterDrafts = new Map<string, { title: string; narrative: string; start: EditStart }>()

function ChapterBlock({
  chapter, saveId, revision, mutationBusy, onEdit, onUndo, onLoadChapterEvents, onAskEvent,
  onRegenerate,
  confirmingRegen,
  onCancelRegen,
  regeneratingChapter,
  justRegenerated,
  rewrite,
}: {
  rewrite?: ChronicleDraft
  chapter: ChronicleChapter
  saveId?: string | null
  revision?: string
  mutationBusy?: boolean
  onEdit?: ChronicleContentProps['onEdit']
  onUndo?: ChronicleContentProps['onUndo']
  onAskEvent?: ChronicleContentProps['onAskEvent']
  onLoadChapterEvents?: ChronicleContentProps['onLoadChapterEvents']
  onRegenerate: (chapterNumber: number, regenerationInstructions?: string) => void
  confirmingRegen: number | null
  onCancelRegen: () => void
  regeneratingChapter: number | null
  justRegenerated: number | null
}) {
  const { t, i18n } = useTranslation()
  const isRegenerating = regeneratingChapter === chapter.number
  const wasJustRegenerated = justRegenerated === chapter.number
  const isConfirming = confirmingRegen === chapter.number
  const [regenInstructions, setRegenInstructions] = useState('')
  const [draftKey] = useState(() => [saveId, i18n.resolvedLanguage, chapter.id ?? chapter.number].join('|'))
  const [unsaved] = useState(() => chapterDrafts.get(draftKey))
  const [editing, setEditing] = useState(Boolean(unsaved))
  const [draftTitle, setDraftTitle] = useState(unsaved?.title ?? '')
  const [draftNarrative, setDraftNarrative] = useState(unsaved?.narrative ?? '')
  const [editStart, setEditStart] = useState<EditStart | null>(unsaved?.start ?? null)
  useEffect(() => {
    if (editing && editStart) chapterDrafts.set(draftKey, { title: draftTitle, narrative: draftNarrative, start: editStart })
    else chapterDrafts.delete(draftKey)
  }, [draftKey, editing, editStart, draftTitle, draftNarrative])
  const [saving, setSaving] = useState(false)
  const [sourcesOpen, setSourcesOpen] = useState(false)
  const [sourcesLoading, setSourcesLoading] = useState(false)
  const [sourcesError, setSourcesError] = useState<string | null>(null)
  const [sourceData, setSourceData] = useState<ChapterSourceEventsResponse | null>(null)
  const sourcesTokenRef = useRef(0)
  const busy = Boolean(mutationBusy || saving || regeneratingChapter !== null)

  // Reset lazy-loaded source events only when this chapter's own scope or content
  // changes (not on unrelated Current Era background refreshes).
  useEffect(() => {
    sourcesTokenRef.current += 1
    setSourcesOpen(false)
    setSourcesLoading(false)
    setSourcesError(null)
    setSourceData(null)
  }, [saveId, chapter.id, chapter.number, chapter.end_date, chapter.narrative, i18n.resolvedLanguage, i18n.language])

  const loadSourceEvents = async () => {
    if (!onLoadChapterEvents) return
    const token = ++sourcesTokenRef.current
    setSourcesLoading(true)
    setSourcesError(null)
    const result = await onLoadChapterEvents(chapter.number, chapter.id)
    if (token !== sourcesTokenRef.current) return
    setSourcesLoading(false)
    if (result.error) {
      setSourcesError(
        result.errorCode === 'CHRONICLE_CONFLICT'
          ? t('chronicle.content.sourceEventsStale')
          : result.error,
      )
      return
    }
    setSourceData(result.data)
  }

  const handleToggleSources = () => {
    const nextOpen = !sourcesOpen
    setSourcesOpen(nextOpen)
    if (nextOpen && !sourceData && !sourcesLoading) {
      void loadSourceEvents()
    }
  }


  const renderedNarrative = useMemo(
    () => {
      const sections = chapterSections(chapter)
      if (sections) {
        return renderSections(sections, chapter.epigraph)
      }
      return chapter.narrative ? renderNarrative(chapter.narrative) : []
    },
    [chapter.narrative, chapter.sections, chapter.epigraph]
  )

  const rewriting = isRegenerating && Boolean(rewrite)
  const rewriteShown = useRef(false)
  const followRewrite = useRef(false)
  if (rewriting && !rewriteShown.current) followRewrite.current = isInView(chapter.number)
  rewriteShown.current = rewriting
  // The button sits below the old text, so show the start of the new text, unless the
  // reader has moved on to another chapter.
  useEffect(() => {
    if (rewriting && followRewrite.current) document.getElementById(`chapter-${chapter.number}`)?.scrollIntoView({ block: 'start' })
  }, [rewriting, chapter.number])

  // Without a version, a reading position saved now opens at the start of this chapter.
  if (rewriting && rewrite) return <div id={`chapter-${chapter.number}`} data-reading-id={chapter.id || chapter.start_date}><DraftBlock draft={rewrite} writing /></div>

  return (
    <div id={`chapter-${chapter.number}`} data-reading-id={chapter.id || chapter.start_date} data-reading-version={readingVersion(chapter.narrative)} className={`chronicle-chapter stellaris-panel rounded-lg p-4 lg:p-8 relative mb-8 ${wasJustRegenerated ? 'animate-highlight-flash' : ''}`}>
      {/* Regenerating overlay */}
      {isRegenerating && (
        <div className="absolute inset-0 bg-bg-primary/90 backdrop-blur-sm rounded-lg flex flex-col items-center justify-center gap-4 z-10">
          <div className="w-12 h-12 border-2 border-accent-cyan border-t-transparent rounded-full animate-spin-loader shadow-glow" />
          <p className="text-text-secondary italic text-sm">{t('chronicle.content.rewriting')}</p>
        </div>
      )}

      {/* Chapter header */}
      <div className="chapter-header flex justify-between items-start gap-3 mb-3 pb-3 lg:mb-6 lg:pb-4 border-b border-border">
        <div className="chapter-heading flex flex-col gap-1 lg:gap-2 min-w-0 flex-1">
          <span className="text-xs font-semibold text-accent-cyan uppercase tracking-wider flex items-center gap-2">
            <span>◇</span>
            {t('chronicle.content.chapter', { number: chapterNumeral(chapter.number, i18n.language) })}
          </span>
          <h2 className="chapter-title text-xl font-semibold text-text-primary m-0">{cleanTitle(chapter.title)}</h2>
          <span className="chapter-dates text-sm text-text-secondary font-mono">{chapter.start_date} – {chapter.end_date}</span>
        </div>
        <div className="flex items-center gap-2 text-lg">
          {chapter.context_stale && (
            <Tooltip content={t('chronicle.content.staleTooltip')} position="left">
              <span className="text-accent-yellow ">⚠</span>
            </Tooltip>
          )}
          {chapter.is_finalized && (
            <Tooltip content={t('chronicle.content.finalizedTooltip')} position="left">
              <span className="text-accent-cyan/60 ">◆</span>
            </Tooltip>
          )}
        </div>
      </div>

      {editing && <div className="mb-6 space-y-3 rounded border border-accent-cyan/30 bg-black/20 p-4">
        <label className="block text-xs text-text-secondary">{t('continuity.chapterTitle')}
          <input aria-label={t('continuity.chapterTitle')} value={draftTitle} maxLength={200} onChange={event => setDraftTitle(event.target.value)} disabled={saving} className="mt-1 w-full rounded border border-border bg-bg-primary px-3 py-2 text-sm text-text-primary" />
        </label>
        <label className="block text-xs text-text-secondary">{t('continuity.chapterText')}
          <textarea aria-label={t('continuity.chapterText')} value={draftNarrative} maxLength={100000} rows={12} onChange={event => setDraftNarrative(event.target.value)} disabled={saving} className="mt-1 w-full rounded border border-border bg-bg-primary px-3 py-2 text-sm leading-relaxed text-text-primary" />
        </label>
        <p className="text-xs text-text-muted">{t('continuity.editProtection')}</p>
        <div className="flex gap-3">
          <button type="button" disabled={busy || !draftTitle.trim() || !draftNarrative.trim()} className="rounded bg-accent-cyan px-4 py-2 text-sm text-bg-primary disabled:opacity-40" onClick={async () => {
            if (!onEdit || !editStart) return
            // The revision covers the whole Chronicle. A new era or another chapter
            // must not block this save; a change to this chapter still does.
            const unchanged = chapter.id === editStart.id && chapter.title === editStart.title
              && chapter.narrative === editStart.narrative
            const baseRevision = unchanged && revision ? revision : editStart.revision
            setSaving(true)
            try { if (await onEdit(chapter.number, baseRevision, draftTitle.trim(), draftNarrative.trim())) setEditing(false) }
            finally { setSaving(false) }
          }}>{t('continuity.saveChanges')}</button>
          <button type="button" disabled={saving} className="px-3 py-2 text-sm text-text-secondary" onClick={() => setEditing(false)}>{t('chronicle.content.cancel')}</button>
        </div>
      </div>}

      {/* Chapter narrative */}
      <div className={`chronicle-narrative text-base leading-relaxed text-text-primary ${isRegenerating ? 'blur-sm' : ''} ${editing ? 'hidden' : ''}`}>
        {renderedNarrative}
      </div>

      {/* Regenerate controls */}
      {!editing && !isRegenerating && (chapter.can_regenerate || revision) && (
        <div className="mt-8 pt-4 border-t border-border">
          {isConfirming ? (
            <div className="bg-accent-yellow/10 border border-accent-yellow/30 rounded-lg p-4">
              <p className="text-sm text-text-secondary mb-3 leading-relaxed">
                {t('chronicle.content.regenerateWarning')}
              </p>
              <textarea
                value={regenInstructions}
                onChange={(e) => setRegenInstructions(e.target.value)}
                placeholder={t('chronicle.content.regenPlaceholder')}
                maxLength={300}
                rows={2}
                className="w-full px-3 py-2 mb-3 border border-accent-yellow/30 rounded-md bg-bg-primary/50 text-text-primary text-sm font-sans outline-none transition-all duration-200 focus:border-accent-yellow/60 placeholder:text-text-secondary/50 resize-none"
              />
              <div className="flex items-center gap-3">
                <button
                  className="py-2.5 px-5 border-none rounded-md bg-accent-yellow text-bg-primary text-sm font-semibold uppercase tracking-wider cursor-pointer transition-all duration-200 hover:shadow-glow-yellow-lg"
                  onClick={() => {
                    const instructions = regenInstructions.trim() || undefined
                    setRegenInstructions('')
                    onRegenerate(chapter.number, instructions)
                  }}
                >
                  {t('chronicle.content.confirmRegenerate')}
                </button>
                <button
                  className="py-2.5 px-5 border border-border rounded-md bg-bg-tertiary text-text-primary text-sm font-medium cursor-pointer transition-all duration-200 hover:bg-bg-elevated hover:border-accent-cyan/30"
                  onClick={() => { setRegenInstructions(''); onCancelRegen() }}
                >
                  {t('chronicle.content.cancel')}
                </button>
                {regenInstructions.length > 0 && (
                  <span className="text-xs text-text-secondary ml-auto">{regenInstructions.length}/300</span>
                )}
              </div>
            </div>
          ) : (
            <details className="relative group/actions">
              <summary className="inline-flex cursor-pointer list-none items-center gap-2 rounded border border-border bg-bg-tertiary/50 px-4 py-2 text-xs text-text-secondary hover:border-accent-cyan/30 hover:text-accent-cyan">{t('continuity.chapterActions')} ▾</summary>
              <div className="mt-2 flex flex-wrap gap-2">
                {revision && onEdit && <button type="button" disabled={busy} className="rounded px-3 py-2 text-sm text-text-secondary hover:bg-white/5 disabled:opacity-40" onClick={() => {
                  setDraftTitle(chapter.title); setDraftNarrative(chapter.narrative); setEditStart({ revision, id: chapter.id, title: chapter.title, narrative: chapter.narrative }); setEditing(true)
                }}>{t('continuity.editText')}</button>}
                {chapter.can_regenerate && <button type="button" disabled={busy} className="rounded px-3 py-2 text-sm text-text-secondary hover:bg-white/5 disabled:opacity-40" onClick={() => onRegenerate(chapter.number)} title={t('chronicle.content.regenerateTitle')}>{t('chronicle.content.regenerateChapter')}</button>}
                {chapter.can_undo && revision && onUndo && <button type="button" disabled={busy} className="rounded px-3 py-2 text-sm text-text-secondary hover:bg-white/5 disabled:opacity-40" onClick={() => onUndo(chapter.number, revision)}>{t('continuity.undoChapter')}</button>}
              </div>
              {chapter.manual_edit_locked && <p className="mt-2 text-xs text-text-muted">{t('continuity.editedByYou')}</p>}
            </details>
          )}
        </div>
      )}

      {/* Chapter summary */}
      {chapter.summary && (
        <div className="mt-6 pt-4 border-t border-border">
          <h4 className="text-xs font-semibold text-text-secondary uppercase tracking-wider mb-2 flex items-center gap-2">
            <span className="text-accent-cyan/60">◇</span>
            {t('chronicle.content.summary')}
          </h4>
          <p className="text-sm text-text-secondary leading-relaxed">{chapter.summary}</p>
        </div>
      )}

      {/* Expandable recorded source events drawer (lazy-loaded on demand) */}
      {onLoadChapterEvents && saveId && !editing && !isRegenerating && (
        <div className="mt-4 pt-3 border-t border-border/60">
          <button
            type="button"
            aria-expanded={sourcesOpen}
            onClick={handleToggleSources}
            className="inline-flex items-center gap-2 text-xs text-text-secondary transition-colors hover:text-accent-cyan"
          >
            <span aria-hidden="true" className="text-accent-cyan/70">{sourcesOpen ? '▾' : '▸'}</span>
            <span>{t('chronicle.content.sourceEvents')}</span>
            {sourceData && (
              <span className="font-mono text-[11px] text-text-muted">({sourceData.total_event_count})</span>
            )}
          </button>
          {sourcesOpen && (
            <div className="mt-3 rounded-md border border-border/70 bg-bg-primary/45 p-3">
              {sourcesLoading ? (
                <div className="flex items-center gap-2 text-xs text-text-secondary">
                  <span className="h-3 w-3 animate-spin-loader rounded-full border border-accent-cyan border-t-transparent" />
                  <span>{t('common.loading')}</span>
                </div>
              ) : sourcesError ? (
                <div className="flex items-center justify-between gap-2 text-xs text-accent-red">
                  <span>{sourcesError}</span>
                  <button
                    type="button"
                    onClick={() => void loadSourceEvents()}
                    className="rounded border border-accent-red/40 px-2 py-1 text-[11px] hover:bg-accent-red/15"
                  >
                    {t('common.retry')}
                  </button>
                </div>
              ) : sourceData && sourceData.events.length > 0 ? (
                <>
                  {sourceData.source === 'history_range' && (
                    <p className="mb-2 text-[11px] text-text-muted">
                      {t('chronicle.content.sourceEventsReconstructed')}
                    </p>
                  )}
                  {sourceData.partial_coverage && (
                    <p className="mb-2 text-[11px] text-text-muted">
                      {t('chronicle.content.sourceEventsPartial', {
                        shown: sourceData.events.length,
                        total: sourceData.total_event_count,
                      })}
                    </p>
                  )}
                  <ul className="max-h-56 space-y-1.5 overflow-y-auto custom-scrollbar">
                    {sourceData.events.map((ev, index) => (
                      <li key={ev.id ?? `${ev.game_date}-${index}`} className="flex flex-wrap items-baseline gap-x-2.5 gap-y-1 text-xs leading-relaxed">
                        <span className="shrink-0 font-mono text-[11px] text-accent-cyan/80">
                          {ev.game_date || t('common.unknownDate')}
                        </span>
                        <span className="flex-1 min-w-[min(9rem,100%)] break-words text-text-secondary">{eventText(ev, i18n)}</span>
                        {onAskEvent && sourceData.save_id === saveId && sourceData.chapter_number === chapter.number &&
                          ev.game_date && /^\d+\.\d{1,2}\.\d{1,2}$/.test(ev.game_date) && ev.summary.trim() && ev.summary.length <= 1000 && (
                          <button
                            type="button"
                            data-ask-event
                            disabled={busy}
                            className="ml-auto rounded border border-accent-cyan/30 px-2 py-1 text-[11px] text-accent-cyan hover:bg-accent-cyan/10 disabled:opacity-50"
                            onClick={() => onAskEvent({
                              save_id: sourceData.save_id,
                              chapter_number: chapter.number,
                              chapter_id: sourceData.chapter_id ?? chapter.id,
                              game_date: ev.game_date!,
                              summary: ev.summary,
                            }, eventText(ev, i18n))}
                          >
                            {t('native.tray.askAdvisor')}
                          </button>
                        )}
                      </li>
                    ))}
                  </ul>
                </>
              ) : (
                <p className="text-xs text-text-muted">{t('chronicle.content.sourceEventsEmpty')}</p>
              )}
            </div>
          )}
        </div>
      )}
    </div>
  )
}

function isInView(chapterNumber: number): boolean {
  const chapter = document.getElementById(`chapter-${chapterNumber}`)
  const reader = chapter?.closest('[data-chronicle-scroll]')?.getBoundingClientRect()
  const box = chapter?.getBoundingClientRect()
  return Boolean(reader && box && box.top < reader.bottom && box.bottom > reader.top)
}

/**
 * Unsaved text, laid out like the finished block that will replace it
 */
function DraftBlock({ draft, writing }: { draft: ChronicleDraft; writing: boolean }) {
  const { t, i18n } = useTranslation()
  const isEra = draft.number === null
  return (
    <div data-chronicle-draft aria-busy={writing} className="chronicle-chapter stellaris-panel rounded-lg p-4 lg:p-8 relative mb-8">
      <div className="chapter-header flex justify-between items-start gap-3 mb-3 pb-3 lg:mb-6 lg:pb-4 border-b border-border">
        <div className="chapter-heading flex flex-col gap-1 lg:gap-2 min-w-0 flex-1">
          <span className={`text-xs font-semibold uppercase tracking-wider flex items-center gap-2 ${isEra ? 'text-accent-yellow' : 'text-accent-cyan'}`}>
            <span>{isEra ? '⏳' : '◇'}</span>
            {draft.number === null
              ? t('chronicle.content.currentEra')
              : t('chronicle.content.chapter', { number: chapterNumeral(draft.number, i18n.language) })}
          </span>
          <h2 className="chapter-title text-xl font-semibold text-text-primary m-0">
            {isEra ? t('chronicle.content.storyContinues') : cleanTitle(draft.title)}
          </h2>
          <span className="chapter-dates text-sm text-text-secondary font-mono">{draft.start_date} – {draft.end_date}</span>
        </div>
      </div>
      <div className="chronicle-narrative text-base leading-relaxed text-text-primary">
        {renderSections(draft.sections, draft.epigraph)}
      </div>
      {writing && (
        <div className="mt-6 pt-4 border-t border-border text-xs text-text-secondary flex items-center gap-2">
          <span className="h-3 w-3 animate-spin-loader rounded-full border border-accent-cyan border-t-transparent" />
          <span>{t('chronicle.page.retrieving')}</span>
        </div>
      )}
    </div>
  )
}

/**
 * Current era block at the bottom
 */
function CurrentEraBlock({ currentEra, onRefresh, busy }: {
  currentEra: CurrentEra
  onRefresh?: () => void
  busy: boolean
}) {
  const { t } = useTranslation()
  const [dismissed, setDismissed] = useState(false)
  const renderedNarrative = useMemo(
    () => {
      const sections = chapterSections(currentEra)
      if (sections) {
        return renderSections(sections)
      }
      return currentEra.narrative ? renderNarrative(currentEra.narrative) : []
    },
    [currentEra.narrative, currentEra.sections]
  )

  return (
    <div id="current-era" data-reading-id={currentEra.start_date} data-reading-version={readingVersion(currentEra.narrative)} className="chronicle-chapter stellaris-panel rounded-lg p-4 lg:p-8 mb-8">
      <div className="chapter-header flex justify-between items-start gap-3 mb-3 pb-3 lg:mb-6 lg:pb-4 border-b border-border">
        <div className="chapter-heading flex flex-col gap-1 lg:gap-2 min-w-0 flex-1">
          <span className="text-xs font-semibold text-accent-yellow uppercase tracking-wider flex items-center gap-2">
            <span>⏳</span>
            {t('chronicle.content.currentEra')}
          </span>
          <h2 className="chapter-title text-xl font-semibold text-text-primary m-0">{t('chronicle.content.storyContinues')}</h2>
          <span className="chapter-dates text-sm text-text-secondary font-mono">{currentEra.start_date} – {currentEra.coverage_date || t('continuity.coverageUnknown')}</span>
        </div>
      </div>

      {currentEra.context_stale && !dismissed && (
        <div role="status" className="mb-4 flex flex-wrap items-center gap-2 rounded border border-accent-yellow/25 bg-accent-yellow/5 px-3 py-2 text-xs leading-relaxed text-accent-yellow">
          <span className="flex-1 min-w-[min(12rem,100%)]">
            {t(currentEra.manual_edit_locked ? 'chronicle.content.eraProtected' : 'chronicle.content.eraReview')}
          </span>
          {currentEra.manual_edit_locked ? (
            <button type="button" onClick={() => setDismissed(true)} className="px-2 py-1 hover:underline">
              {t('common.dismiss')}
            </button>
          ) : onRefresh && (
            <button type="button" disabled={busy} onClick={onRefresh}
              className="rounded border border-accent-yellow/40 px-2 py-1 hover:bg-accent-yellow/10 disabled:opacity-50">
              {t('chronicle.content.refreshEra')}
            </button>
          )}
        </div>
      )}

      <div className="chronicle-narrative text-base leading-relaxed text-text-primary">
        {renderedNarrative}
      </div>

      <div className="mt-6 pt-4 border-t border-border text-xs text-text-secondary flex items-center gap-2">
        <span className="text-accent-cyan">◇</span>
        <span>{t('chronicle.content.eventsInEra', { count: currentEra.events_covered })}</span>
      </div>
    </div>
  )
}

function readingVersion(text: string): string {
  // A small content fingerprint prevents restoring into a rewritten paragraph.
  let hash = 0
  for (let i = 0; i < text.length; i += 1) hash = ((hash << 5) - hash + text.charCodeAt(i)) | 0
  return String(hash)
}

/**
 * Render structured sections with distinct visual treatment per type
 */
function renderSections(sections: NarrativeSection[], epigraph?: string): React.ReactNode[] {
  const elements: React.ReactNode[] = []
  let key = 0

  if (epigraph) {
    elements.push(
      <div key={key++} className="chronicle-epigraph text-center italic text-text-secondary mb-8 pb-6 border-b border-border/50">
        <p className="text-base leading-relaxed">{epigraph}</p>
      </div>
    )
  }

  let isFirstProse = true

  sections.forEach((section, i) => {
    if (i > 0) {
      elements.push(
        <div key={key++} className="chronicle-scene-break text-center text-text-secondary/40 my-6 text-sm tracking-[0.5em]">
          *
        </div>
      )
    }

    switch (section.type) {
      case 'prose': {
        const cls = isFirstProse ? 'chronicle-drop-cap mb-4' : 'mb-4'
        elements.push(
          <p key={key++} className={cls}>
            {renderInlineFormatting(section.text)}
          </p>
        )
        isFirstProse = false
        break
      }
      case 'quote':
        elements.push(<QuoteBlock key={key++} section={section} />)
        break
      case 'declaration':
        elements.push(<DeclarationBlock key={key++} text={section.text} />)
        break
    }
  })

  return elements
}

/**
 * Render plain chapter text, including the quotes and declarations kept by an edit
 */
function renderNarrative(text: string): React.ReactNode[] {
  return parseNarrative(text).map((block, i) => {
    switch (block.type) {
      case 'heading':
        if (block.level === 3) return (
          <h4 key={i} className="text-base font-semibold text-text-primary mt-6 mb-3 flex items-center gap-2">
            <span className="text-accent-cyan/40 text-sm">›</span>
            {block.text}
          </h4>
        )
        return block.level === 2
          ? <h3 key={i} className="text-lg font-semibold text-text-primary mt-8 mb-3">{block.text}</h3>
          : <h2 key={i} className="text-xl font-semibold text-text-primary mt-8 mb-4">{block.text}</h2>
      case 'divider':
        return <div key={i} className="energy-line my-8" />
      case 'quote':
        return <QuoteBlock key={i} section={block} />
      case 'declaration':
        return <DeclarationBlock key={i} text={block.text} />
      default:
        return <p key={i} className="mb-4 first:mt-0">{renderInlineFormatting(block.text)}</p>
    }
  })
}

function QuoteBlock({ section }: { section: NarrativeSection }) {
  return (
    <blockquote className="chronicle-quote border-l-[3px] border-accent-cyan/40 pl-4 my-4 italic text-text-secondary">
      <p className="mb-2">{renderInlineFormatting(section.text)}</p>
      {section.attribution && (
        <footer className="text-sm text-text-secondary/70 not-italic">
          — {section.attribution}
        </footer>
      )}
    </blockquote>
  )
}

function DeclarationBlock({ text }: { text: string }) {
  return (
    <div className="chronicle-declaration text-center my-6 py-4 border-y border-accent-yellow/30">
      <p className="text-sm uppercase tracking-[0.2em] text-accent-yellow font-semibold">{text}</p>
    </div>
  )
}

/**
 * Render inline markdown formatting (bold, italic, quotes)
 */
function renderInlineFormatting(text: string): React.ReactNode {
  // Handle bold (**text**) and italic (*text*)
  const parts: React.ReactNode[] = []
  let remaining = text
  let key = 0

  // Replace line breaks with spaces for continuous paragraphs
  remaining = remaining.replace(/\n/g, ' ')

  while (remaining.length > 0) {
    // Find bold
    const boldMatch = remaining.match(/\*\*([^*]+)\*\*/)
    // Find italic (single asterisk, not double)
    const italicMatch = remaining.match(/(?<!\*)\*([^*]+)\*(?!\*)/)
    // Find quoted text
    const quoteMatch = remaining.match(/"([^"]+)"/)

    // Find which comes first
    let nextMatch: { match: RegExpMatchArray; type: 'bold' | 'italic' | 'quote' } | null = null
    let nextIndex = Infinity

    if (boldMatch) {
      const idx = remaining.indexOf(boldMatch[0])
      if (idx < nextIndex) {
        nextIndex = idx
        nextMatch = { match: boldMatch, type: 'bold' }
      }
    }
    if (italicMatch) {
      const idx = remaining.indexOf(italicMatch[0])
      if (idx < nextIndex) {
        nextIndex = idx
        nextMatch = { match: italicMatch, type: 'italic' }
      }
    }
    if (quoteMatch) {
      const idx = remaining.indexOf(quoteMatch[0])
      if (idx < nextIndex) {
        nextIndex = idx
        nextMatch = { match: quoteMatch, type: 'quote' }
      }
    }

    if (!nextMatch || nextIndex === Infinity) {
      // No more matches
      if (remaining) parts.push(remaining)
      break
    }

    // Add text before match
    if (nextIndex > 0) {
      parts.push(remaining.slice(0, nextIndex))
    }

    // Add formatted element
    const content = nextMatch.match[1]
    switch (nextMatch.type) {
      case 'bold':
        parts.push(<strong key={key++} className="text-accent-cyan font-semibold">{content}</strong>)
        break
      case 'italic':
        parts.push(<em key={key++}>{content}</em>)
        break
      case 'quote':
        parts.push(<q key={key++} className="italic text-text-secondary">{content}</q>)
        break
    }

    remaining = remaining.slice(nextIndex + nextMatch.match[0].length)
  }

  return parts.length === 1 && typeof parts[0] === 'string' ? parts[0] : <>{parts}</>
}

function chapterNumeral(number: number, language: string): string | number {
  return /^(ja|zh)/.test(language) ? number : toRoman(number)
}

/**
 * Clean up chapter title (remove redundant "Chapter X:" prefix)
 */
function cleanTitle(title: string): string {
  return title.replace(/^Chapter\s+\w+:\s*/i, '')
}

export default ChronicleContent
