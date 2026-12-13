import { useCallback, useLayoutEffect, useRef, useState } from 'react'
import type { ChronicleEventDraft, ChronicleEventReference } from './useBackend'

function sameEvent(a: ChronicleEventReference, b: ChronicleEventReference) {
  return a.save_id === b.save_id && a.chapter_number === b.chapter_number
    && (a.chapter_id ?? null) === (b.chapter_id ?? null)
    && a.game_date === b.game_date && a.summary === b.summary
}

interface Options {
  identityKey: string
  activeCampaignId: string | null
  preparedEvent?: ChronicleEventDraft | null
  consumedDraft?: { text: string; event?: ChronicleEventReference } | null
  onSend: (message: string, event?: ChronicleEventReference) => Promise<boolean | undefined>
  disabled: boolean
  loading: boolean
}

// One editor state for the full chat and the compact window. Ordinary drafts
// stay in memory with their campaign, including across a temporary loss of health.
export function useAdvisorDraft({
  identityKey, activeCampaignId, preparedEvent, consumedDraft, onSend, disabled, loading,
}: Options) {
  const [desktopRevision, bumpRevision] = useState(0)
  const [drafts, setDrafts] = useState(() => new Map<string | null, string>())
  const draft = drafts.get(activeCampaignId) ?? ''
  const setDraft = useCallback((update: string | ((value: string) => string)) => {
    setDrafts(previous => {
      const value = previous.get(activeCampaignId) ?? ''
      const next = typeof update === 'string' ? update : update(value)
      if (value === next) return previous
      const result = new Map(previous)
      if (next) result.set(activeCampaignId, next)
      else result.delete(activeCampaignId)
      return result
    })
  }, [activeCampaignId])
  // Layer questions over the ordinary draft. Preparing or cancelling an event
  // must never discard text the player was already working on.
  const [eventDrafts, setEventDrafts] = useState<ChronicleEventDraft[]>([])
  const eventDraft = eventDrafts[eventDrafts.length - 1]
  const message = eventDraft?.text ?? draft
  const wrongCampaign = Boolean(eventDraft && eventDraft.event.save_id !== activeCampaignId)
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
  }, [preparedEvent])
  const lastConsumed = useRef<typeof consumedDraft>()
  useLayoutEffect(() => {
    if (!consumedDraft || consumedDraft === lastConsumed.current) return
    lastConsumed.current = consumedDraft
    const { event, text } = consumedDraft
    if (event) {
      setEventDrafts(current => current.filter(d => !sameEvent(d.event, event) || d.text.trim() !== text))
    } else {
      setDraft(current => current.trim() === consumedDraft.text ? '' : current)
    }
  }, [consumedDraft, setDraft])

  const isDisabled = disabled || loading || wrongCampaign
  const edit = (text: string) => {
    if (eventDraft) {
      setEventDrafts(current => current.map(d => sameEvent(d.event, eventDraft.event) ? { ...d, text } : d))
    } else setDraft(text)
  }

  const send = useCallback(async (text = message) => {
    if (text.trim() && !isDisabled && !sendingRef.current) {
      const submission = Symbol()
      sendingRef.current = submission
      const sent = text.trim()
      // Keep an event in place until success, including during campaign changes.
      // Someone typing during a reply can still keep their edits.
      if (!eventDraft) setDraft('')
      try {
        const accepted = await onSend(sent, eventDraft?.event)
        if (sendingRef.current !== submission) return
        if (accepted === false) {
          if (!eventDraft) setDraft(current => current || sent)
        } else if (eventDraft) {
          setEventDrafts(current => current.filter(d => !sameEvent(d.event, eventDraft.event) || d.text.trim() !== sent))
        }
      } catch {
        if (!eventDraft && sendingRef.current === submission) setDraft(current => current || sent)
      } finally {
        if (sendingRef.current === submission) sendingRef.current = null
      }
    }
  }, [message, eventDraft, isDisabled, onSend, setDraft])

  return {
    message, wrongCampaign, eventDraft, disabled, isDisabled, send, desktopRevision,
    editFromPanel: edit,
    edit: (text: string) => {
      bumpRevision(value => value + 1)
      edit(text)
    },
    hasPriorDraft: Boolean(draft || eventDrafts.length > 1),
    dismissEvent: () => setEventDrafts(current => current.slice(0, -1)),
  }
}

export type AdvisorDraft = ReturnType<typeof useAdvisorDraft>
