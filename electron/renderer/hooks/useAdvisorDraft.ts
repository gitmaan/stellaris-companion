import { useCallback, useLayoutEffect, useRef, useState } from 'react'
import type { ChronicleEventDraft, ChronicleEventReference } from './useBackend'

function sameEvent(a: ChronicleEventReference, b: ChronicleEventReference) {
  return a.save_id === b.save_id && a.chapter_number === b.chapter_number
    && (a.chapter_id ?? null) === (b.chapter_id ?? null)
    && a.language === b.language && a.game_date === b.game_date && a.summary === b.summary
}

interface Options {
  identityKey: string
  activeCampaignId: string | null
  preparedEvent?: ChronicleEventDraft | null
  consumedDraft?: { text: string; event?: ChronicleEventReference; campaignId: string | null } | null
  onSend: (message: string, event?: ChronicleEventReference) => Promise<boolean | undefined>
  disabled: boolean
  loading: boolean
}

interface PendingSubmission {
  campaignId: string | null
  identityKey: string
  text: string
  restored: boolean
}

/** Drop a question that was answered after all, but not a follow-up written below it. */
function withoutSent(draft: string, sent: string): string {
  if (draft.trim() === sent) return ''
  return draft.startsWith(`${sent}\n\n`) ? draft.slice(sent.length + 2) : draft
}

// One editor state for the full chat and the compact window. Ordinary drafts
// stay in memory with their campaign, including across a temporary loss of health.
export function useAdvisorDraft({
  identityKey, activeCampaignId, preparedEvent, consumedDraft, onSend, disabled, loading,
}: Options) {
  const [desktopRevision, bumpRevision] = useState(0)
  const [drafts, setDrafts] = useState(() => new Map<string | null, string>())
  const draft = drafts.get(activeCampaignId) ?? ''
  const setDraftFor = useCallback((campaignId: string | null, update: string | ((value: string) => string)) => {
    setDrafts(previous => {
      const value = previous.get(campaignId) ?? ''
      const next = typeof update === 'string' ? update : update(value)
      if (value === next) return previous
      const result = new Map(previous)
      if (next) result.set(campaignId, next)
      else result.delete(campaignId)
      return result
    })
  }, [])
  const setDraft = useCallback((update: string | ((value: string) => string)) => {
    setDraftFor(activeCampaignId, update)
  }, [activeCampaignId, setDraftFor])
  // Layer questions over the ordinary draft. Preparing or cancelling an event
  // must never discard text the player was already working on.
  const [eventDrafts, setEventDrafts] = useState<ChronicleEventDraft[]>([])
  const eventDraft = eventDrafts[eventDrafts.length - 1]
  const message = eventDraft?.text ?? draft
  const wrongCampaign = Boolean(eventDraft && eventDraft.event.save_id !== activeCampaignId)
  const sendingRef = useRef<symbol | null>(null)
  const pendingRef = useRef(new Map<symbol, PendingSubmission>())
  useLayoutEffect(() => {
    sendingRef.current = null
    // Keep any in-flight ordinary question with its original campaign when the
    // player switches campaigns or conversations before the stream settles.
    for (const entry of pendingRef.current.values()) {
      if (!entry.restored && (entry.campaignId !== activeCampaignId || entry.identityKey !== identityKey)) {
        entry.restored = true
        // The transcript is about to go, so this is the only copy left. Keep it above
        // a follow-up the player has already started.
        setDraftFor(entry.campaignId, current => current ? `${entry.text}\n\n${current}` : entry.text)
      }
    }
  }, [identityKey, activeCampaignId, setDraftFor])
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
    const { event } = consumedDraft
    const text = consumedDraft.text.trim()
    if (event) {
      setEventDrafts(current => current.filter(d => !sameEvent(d.event, event) || d.text.trim() !== text))
    } else {
      const targetCampaign = consumedDraft.campaignId
      for (const entry of pendingRef.current.values()) {
        if (entry.campaignId === targetCampaign && entry.text === text) {
          entry.restored = true
        }
      }
      setDraftFor(targetCampaign, current => withoutSent(current, text))
    }
  }, [consumedDraft, setDraftFor])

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
      const originCampaign = activeCampaignId
      const originIdentity = identityKey
      const sent = text.trim()
      // Keep an event in place until success, including during campaign changes.
      // Ordinary drafts clear for follow-ups while keeping a pending record with
      // their original campaign until reconciled.
      if (!eventDraft) {
        pendingRef.current.set(submission, {
          campaignId: originCampaign,
          identityKey: originIdentity,
          text: sent,
          restored: false,
        })
        setDraftFor(originCampaign, '')
      }
      try {
        const accepted = await onSend(sent, eventDraft?.event)
        const pending = pendingRef.current.get(submission)
        pendingRef.current.delete(submission)
        if (accepted === true) {
          if (eventDraft) {
            setEventDrafts(current => current.filter(d => !sameEvent(d.event, eventDraft.event) || d.text.trim() !== sent))
          } else if (pending?.restored) {
            setDraftFor(originCampaign, current => withoutSent(current, sent))
          }
        } else if (!eventDraft && !pending?.restored) {
          setDraftFor(originCampaign, current => current || sent)
        }
      } catch {
        const pending = pendingRef.current.get(submission)
        pendingRef.current.delete(submission)
        if (!eventDraft && !pending?.restored) {
          setDraftFor(originCampaign, current => current || sent)
        }
      } finally {
        if (sendingRef.current === submission) sendingRef.current = null
      }
    }
  }, [message, eventDraft, isDisabled, onSend, activeCampaignId, identityKey, setDraftFor])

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
