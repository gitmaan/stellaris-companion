import { useLayoutEffect, useMemo, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import type { AdvisorDraft } from '../hooks/useAdvisorDraft'
import type { ResolvedLanguage } from '../hooks/useSettings'
import type { CompactSnapshot } from './protocol'

interface Options {
  composer: AdvisorDraft
  session: string
  campaign: string | null
  turn?: string
  empire: string | null
  date: string | null
  question: string
  answer: string
  resourceEstimates?: CompactSnapshot['resourceEstimates']
  notice: string
  loading: boolean
  blocked: string
  stop: () => void
  retry?: () => void
}

// Run once inside the primary chat, even when its tab is not visible. A panel
// cannot choose a campaign, conversation, request ID, model or backend method.
export function useCompactOwner({
  composer, session, campaign, turn, empire, date, question, answer, resourceEstimates, notice, loading, blocked, stop, retry,
}: Options) {
  const { t, i18n } = useTranslation()
  const [focus, setFocus] = useState(0)
  const [ack, setAck] = useState(0)
  const lastSeq = useRef(0)
  const event = composer.eventDraft?.event
  // Keep draft edits tied to campaign, event scope, blocked state and desktop
  // edits so an answer finishing or turn changing never discards in-flight typing.
  const draftRevision = useMemo(() => crypto.randomUUID(), [
    focus, campaign, event, blocked, composer.desktopRevision,
  ])
  const revision = useMemo(() => crypto.randomUUID(), [
    draftRevision, session, turn, loading,
  ])
  const eventLabel = event
    ? [
      composer.eventDraft?.empire,
      event.game_date,
      t(composer.wrongCampaign ? 'chat.input.returnToCampaign' : 'chat.input.eventScope'),
    ].filter(Boolean).join(' · ')
    : ''
  const hasPriorDraft = composer.hasPriorDraft
  const draft = composer.message
  const canRetry = Boolean(retry)

  useLayoutEffect(() => {
    if (!focus) return
    const state: CompactSnapshot = {
      revision, draftRevision, ack, language: i18n.language as ResolvedLanguage,
      empire: empire || '', date: date || '', question, answer, resourceEstimates, notice, event: eventLabel,
      hasPriorDraft, draft, blocked, loading, retry: canRetry,
    }
    window.electronAPI?.compact.snapshot(focus, state)
  }, [focus, revision, draftRevision, ack, i18n.language, empire, date, question, answer, resourceEstimates, notice,
    eventLabel, hasPriorDraft, draft, blocked, loading, canRetry])

  useLayoutEffect(() => window.electronAPI?.compact.onCommand(message => {
    if (message.type === 'open') {
      if (document.querySelector('[role="dialog"], [role="alertdialog"], dialog[open]')) {
        window.electronAPI?.compact.snapshot(message.focus, null)
        return
      }
      lastSeq.current = 0
      setAck(0)
      setFocus(message.focus)
    } else if (message.type === 'close') {
      setFocus(0)
    } else if (message.type === 'action' && message.focus === focus) {
      const command = message.command
      const expected = command.type === 'edit' || command.type === 'back' ? draftRevision : revision
      if (command.revision !== expected) return
      if (command.type === 'stop') {
        if (loading) stop()
      } else if (command.type === 'back') {
        if (event) composer.dismissEvent()
      } else if (!blocked) {
        if (command.type === 'retry' && !loading) retry?.()
        if (command.type === 'edit' || command.type === 'send') {
          if (command.type === 'send' && loading) return
          if (command.seq <= lastSeq.current) return
          lastSeq.current = command.seq
          setAck(command.seq)
          if (command.type === 'edit') composer.editFromPanel(command.text)
          else void composer.send(command.text)
        }
      }
    }
  }), [composer, focus, loading, revision, draftRevision, blocked, event, stop, retry])
}
