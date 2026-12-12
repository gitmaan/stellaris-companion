import type { ChronicleEventDraft, ChronicleEventReference } from '../hooks/useBackend'
import { useMediaQuery } from '../hooks/useMediaQuery'
import { useState, useCallback, useLayoutEffect, useEffect, useRef, KeyboardEvent } from 'react'
import { useTranslation } from 'react-i18next'
import Tooltip from './Tooltip'
import PersonIcon from './PersonIcon'
import { isCompositionKey } from '../lib/compositionKey'
import { CHAT_MESSAGE_MAX_LENGTH } from '../lib/chatLimits'

interface ChatInputProps {
  identityKey?: string
  activeCampaignId?: string | null
  preparedEvent?: ChronicleEventDraft | null
  consumedDraft?: { text: string; event?: ChronicleEventReference } | null
  onSend: (message: string, event?: ChronicleEventReference) => void | Promise<boolean | void>
  onStop?: () => void
  onOpenAdvisorPanel?: () => void
  disabled?: boolean
  loading?: boolean
}

function sameEvent(a: ChronicleEventReference, b: ChronicleEventReference) {
  return a.save_id === b.save_id && a.chapter_number === b.chapter_number
    && (a.chapter_id ?? null) === (b.chapter_id ?? null)
    && a.game_date === b.game_date && a.summary === b.summary
}

const MIN_TEXTAREA_HEIGHT = 40
const BASE_MAX_TEXTAREA_HEIGHT = 220
const MIN_MAX_TEXTAREA_HEIGHT = 64

function getViewportAwareMaxHeight() {
  if (typeof window === 'undefined') return BASE_MAX_TEXTAREA_HEIGHT
  const viewportCap = Math.floor(window.innerHeight * (window.innerHeight < 500 && window.innerWidth <= 560 ? 0.2 : 0.32))
  return Math.max(MIN_MAX_TEXTAREA_HEIGHT, Math.min(BASE_MAX_TEXTAREA_HEIGHT, viewportCap))
}

/**
 * ChatInput - Text input with Cinematic HUD design
 */
function ChatInput({
  identityKey, activeCampaignId, preparedEvent, consumedDraft, onSend, onStop, onOpenAdvisorPanel, disabled, loading,
}: ChatInputProps) {
  const { t } = useTranslation()
  const narrow = useMediaQuery('(max-width: 420px)')
  const [draft, setDraft] = useState('')
  // Layer questions over the ordinary draft. Preparing or cancelling an event
  // must never discard text the player was already working on.
  const [eventDrafts, setEventDrafts] = useState<ChronicleEventDraft[]>([])
  const eventDraft = eventDrafts[eventDrafts.length - 1]
  const message = eventDraft?.text ?? draft
  const wrongCampaign = Boolean(eventDraft && eventDraft.event.save_id !== activeCampaignId)
  const [maxTextareaHeight, setMaxTextareaHeight] = useState(() => getViewportAwareMaxHeight())
  const textareaRef = useRef<HTMLTextAreaElement>(null)
  const sendingRef = useRef<symbol | null>(null)
  useLayoutEffect(() => { sendingRef.current = null }, [identityKey])
  useLayoutEffect(() => {
    if (!preparedEvent) return
    setEventDrafts(current => {
      const existing = current.find(d => sameEvent(d.event, preparedEvent.event))
      if (!existing) return [...current, preparedEvent]
      // Reopening a source should surface any edits, including an empty draft.
      if (existing === current[current.length - 1]) return current
      return [...current.filter(d => d !== existing), existing]
    })
    const focus = requestAnimationFrame(() => textareaRef.current?.focus({ preventScroll: true }))
    return () => cancelAnimationFrame(focus)
  }, [preparedEvent])
  useLayoutEffect(() => {
    if (!consumedDraft) return
    const { event, text } = consumedDraft
    if (event) {
      setEventDrafts(current => current.filter(d => !sameEvent(d.event, event) || d.text.trim() !== text))
    } else {
      setDraft(current => current.trim() === consumedDraft.text ? '' : current)
    }
  }, [consumedDraft])

  const isDisabled = disabled || loading || wrongCampaign

  const resizeTextarea = useCallback(() => {
    const textarea = textareaRef.current
    if (!textarea) return

    textarea.style.height = 'auto'
    const nextHeight = Math.min(Math.max(textarea.value ? textarea.scrollHeight : 0, MIN_TEXTAREA_HEIGHT), maxTextareaHeight)
    textarea.style.height = `${nextHeight}px`
    textarea.style.overflowY = textarea.value && textarea.scrollHeight > maxTextareaHeight ? 'auto' : 'hidden'
  }, [maxTextareaHeight])

  useEffect(() => {
    const handleResize = () => {
      setMaxTextareaHeight(getViewportAwareMaxHeight())
    }

    window.addEventListener('resize', handleResize)
    return () => window.removeEventListener('resize', handleResize)
  }, [])

  useLayoutEffect(() => {
    resizeTextarea()
  }, [message, maxTextareaHeight, resizeTextarea, t])

  useLayoutEffect(() => {
    const container = textareaRef.current?.parentElement
    if (!container) return
    let width = container.getBoundingClientRect().width
    const observer = new ResizeObserver(([entry]) => {
      if (entry.contentRect.width === width) return
      width = entry.contentRect.width
      resizeTextarea()
    })
    observer.observe(container)
    return () => observer.disconnect()
  }, [resizeTextarea])

  const send = useCallback(async () => {
    if (message.trim() && !isDisabled && !sendingRef.current) {
      const submission = Symbol()
      sendingRef.current = submission
      const sent = message.trim()
      // Keep an event in place until success, including during campaign changes.
      // Someone typing during a reply can still keep their edits.
      if (!eventDraft) setDraft('')
      textareaRef.current?.focus({ preventScroll: true })
      try {
        const accepted = await onSend(sent, eventDraft?.event)
        if (sendingRef.current !== submission) return
        if (accepted === false) {
          if (!eventDraft) setDraft(current => current || sent)
        } else if (eventDraft) {
          setEventDrafts(current => current.filter(d => d !== eventDraft))
        }
      } catch {
        if (!eventDraft && sendingRef.current === submission) setDraft(current => current || sent)
      } finally {
        if (sendingRef.current === submission) sendingRef.current = null
      }
    }
  }, [message, eventDraft, isDisabled, onSend])

  const handleSubmit = useCallback((e: React.FormEvent) => {
    e.preventDefault(); void send()
  }, [send])

  const handleKeyDown = useCallback((e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === 'Enter' && !e.shiftKey && !isCompositionKey(e)) {
      e.preventDefault()
      void send()
    }
  }, [send])

  const canSend = !isDisabled && message.trim()

  return (
    <>
    {eventDraft && (
      <div data-event-draft className="flex flex-wrap items-center gap-x-3 gap-y-1 border-l-2 border-accent-cyan/60 bg-accent-cyan/5 px-3 py-1.5 text-xs leading-relaxed">
        <span role="status" className="min-w-0 break-words text-text-secondary">
          <strong className={wrongCampaign ? 'text-accent-yellow' : 'text-accent-cyan'}>
            {eventDraft.empire} · {eventDraft.event.game_date}
          </strong>
          {' · '}{t(wrongCampaign ? 'chat.input.returnToCampaign' : 'chat.input.eventScope')}
        </span>
        <button type="button" className="ml-auto text-accent-cyan hover:underline"
          onClick={() => {
            setEventDrafts(current => current.slice(0, -1))
            textareaRef.current?.focus({ preventScroll: true })
          }}>
          {t(draft || eventDrafts.length > 1 ? 'chat.input.returnToDraft' : 'common.cancel')}
        </button>
      </div>
    )}
    <form
      className="chat-composer relative rounded-lg border border-white/15 bg-bg-primary/80 backdrop-blur-sm px-2 py-[7px] flex items-end gap-2 transition-colors duration-200 focus-within:border-accent-cyan/45 focus-within:shadow-focus-cyan"
      onSubmit={handleSubmit}
    >
      <div className="relative group flex-1 min-w-0">
        <textarea
          ref={textareaRef}
          value={message}
          onChange={e => {
            const text = e.target.value
            if (eventDraft) setEventDrafts(current => current.map(d => d === eventDraft ? { ...d, text } : d))
            else setDraft(text)
          }}
          onKeyDown={handleKeyDown}
          maxLength={CHAT_MESSAGE_MAX_LENGTH}
          placeholder={narrow ? t('chat.input.compact') : loading ? t('visualQuality.nextQuestion') : t('chat.input.placeholder')}
          aria-label={t('chat.input.label')}
          disabled={disabled}
          autoFocus
          rows={1}
          className="block w-full px-3 py-2 bg-transparent text-text-primary font-mono text-sm leading-6 outline-none transition-[background-color] duration-150 disabled:opacity-50 placeholder:text-text-secondary resize-none min-h-[40px] composer-scrollbar"
        />
      </div>

      <div className="composer-actions shrink-0 flex items-center gap-2">
        <Tooltip content={t('chat.input.advisorInfo')} position="top">
          <button
            type="button"
            onClick={onOpenAdvisorPanel}
            disabled={!onOpenAdvisorPanel}
            aria-label={t('chat.input.advisorInfo')}
            className={`h-10 w-10 rounded-sm border border-white/15 flex items-center justify-center text-accent-cyan/80 hover:text-accent-cyan hover:border-accent-cyan/50 hover:bg-accent-cyan/10 transition-colors duration-150 ${
              !onOpenAdvisorPanel ? 'opacity-30 cursor-not-allowed' : ''
            }`}
          >
            <PersonIcon className="w-4 h-4" />
          </button>
        </Tooltip>

        {loading && onStop && (
          <button
            type="button"
            onClick={onStop}
            aria-label={t('chat.input.stopGenerating')}
            title={t('chat.input.stopGenerating')}
            className="composer-stop relative h-10 px-3 inline-flex items-center justify-center gap-1.5 rounded-sm border border-accent-red/60 bg-accent-red/10 text-accent-red font-display text-xs tracking-wide uppercase transition-colors duration-150 hover:bg-accent-red/20 hover:border-accent-red"
          >
            <span aria-hidden="true" className="h-2.5 w-2.5 rounded-[1px] bg-current" />
            <span>{t('chat.input.stop')}</span>
          </button>
        )}
        <button
          type="submit"
          disabled={!canSend}
          aria-label={loading ? t('chat.input.sending') : t('chat.input.send')}
          aria-busy={loading}
          className={`composer-send relative h-10 min-w-16 px-3 grid place-items-center rounded-sm border font-display text-xs tracking-wide uppercase transition-colors duration-150 ${
            canSend
              ? 'border-accent-cyan/45 text-accent-cyan hover:bg-accent-cyan/12 hover:shadow-glow-sm'
              : 'border-white/10 text-white/25 cursor-not-allowed'
          }`}
        >
          <span className={loading ? 'invisible' : ''} aria-hidden="true">{t('chat.input.send')}</span>
          {!loading && <svg aria-hidden="true" className="hidden" width="18" height="18" viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinejoin="round">
            <path d="M10 17V3m-6 6 6-6 6 6" />
          </svg>}
          {loading && <span aria-hidden="true" className="absolute h-4 w-4 rounded-full border-2 border-current border-t-transparent animate-spin-loader" />}
        </button>
      </div>
    </form>
    </>
  )
}

export default ChatInput
