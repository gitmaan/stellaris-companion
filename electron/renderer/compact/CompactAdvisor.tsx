import { memo, useLayoutEffect, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import ReactMarkdown from 'react-markdown'
import { ResourceEstimates } from '../components/ResourceEstimates'
import { isCompositionKey } from '../lib/compositionKey'
import { CHAT_MESSAGE_MAX_LENGTH } from '../lib/chatLimits'
import { markdownPlugins, tableComponents } from '../components/markdownTables'
import type { PanelAction, PanelState } from './protocol'
import './compact.css'

type Props = {
  state: PanelState
  action: (message: PanelAction) => void
}

// Preserve link labels without allowing provider content to navigate or load assets.
const CompactAnswer = memo(function CompactAnswer({ text }: { text: string }) {
  return (
    <ReactMarkdown skipHtml remarkPlugins={markdownPlugins} components={tableComponents} disallowedElements={['a', 'img']} unwrapDisallowed>
      {text}
    </ReactMarkdown>
  )
})

export function CompactAdvisor({ state, action }: Props) {
  const { t } = useTranslation()
  const input = useRef<HTMLTextAreaElement>(null)
  const body = useRef<HTMLElement>(null)
  const reply = useRef<HTMLElement>(null)
  const [pending, setPending] = useState<{ text: string; seq: number; revision: string }>()
  const sequence = useRef(0)
  // Do not move the caret backwards when a previous edit is acknowledged.
  const { revision, loading, blocked } = state
  const draftRevision = state.draftRevision ?? revision
  const value = pending && pending.revision === draftRevision && pending.seq > state.ack
    ? pending.text : state.draft
  const showAnswer = Boolean(state.question || state.answer || loading || state.notice)
  const disabled = Boolean(blocked)
  const change = (type: 'edit' | 'send', text: string) => {
    const seq = ++sequence.current
    if (type === 'edit') {
      const edit = { text, revision: draftRevision, seq }
      setPending(edit)
      action({ type, ...edit })
    } else {
      action({ type, text, revision, seq })
    }
  }
  const submit = () => {
    if (disabled || loading || !value.trim()) return
    change('send', value)
  }

  useLayoutEffect(() => {
    if (!disabled) {
      if (document.activeElement !== input.current) input.current?.focus({ preventScroll: true })
    } else {
      body.current?.querySelector<HTMLButtonElement>('[data-full]')?.focus()
    }
  }, [state.focus, state.summon, disabled])

  useLayoutEffect(() => {
    const root = body.current!
    const resize = () => {
      const text = input.current
      if (text) {
        text.style.height = 'auto'
        text.style.height = Math.min(88, text.scrollHeight + 2) + 'px'
      }
      const chrome = Array.from(root.children).reduce((height, el) =>
        height + (el === reply.current ? 0 : el.getBoundingClientRect().height), 0)
      action({ type: 'resize', height: Math.ceil(chrome + 2 + (reply.current ? Math.min(245, reply.current.scrollHeight) : 0)) })
    }
    resize()
    const observer = new ResizeObserver(resize)
    observer.observe(root.querySelector('header')!)
    document.fonts.ready.then(() => { if (root.isConnected) resize() })
    return () => observer.disconnect()
  }, [action, value, state.answer, state.resourceEstimates, state.question, state.notice, state.event, state.hasPriorDraft, blocked, loading, state.language])

  useLayoutEffect(() => {
    action({ type: 'presented', focus: state.focus })
  }, [action, state.focus])

  const following = useRef(true)
  const wasLoading = useRef(false)
  useLayoutEffect(() => {
    following.current = true
    if (reply.current) reply.current.scrollTop = 0
  }, [state.question])
  useLayoutEffect(() => {
    // The final update can append the reserve calculation after the last delta.
    if (reply.current && following.current && (loading || wasLoading.current)) {
      reply.current.scrollTop = reply.current.scrollHeight
    }
    wasLoading.current = loading
  }, [state.answer, state.resourceEstimates, loading])

  useLayoutEffect(() => {
    const escape = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !isCompositionKey(e)) {
        e.preventDefault()
        action({ type: 'dismiss' })
      }
    }
    document.addEventListener('keydown', escape)
    return () => document.removeEventListener('keydown', escape)
  }, [action])

  return (
    <main ref={body}>
      <header>
        <h1><span aria-hidden>◇</span> {t('app.tabs.chat')}</h1>
        <div className="controls">
          <button aria-pressed={state.pinned} title={state.pinned ? t('window.unpinAria') : t('window.keepOpen')}
            aria-label={state.pinned ? t('window.unpinAria') : t('window.pinAria')} onClick={() => action({ type: 'pin' })}>
            <svg viewBox="0 0 24 24" aria-hidden><path d="M8 4h8m-7 0v6l-4 5h14l-4-5V4m-3 11v6" /></svg>
          </button>
          <button data-full title={t('window.openFull')} aria-label={t('window.openFull')} onClick={() => action({ type: 'full' })}>
            <svg viewBox="0 0 24 24" aria-hidden><path d="M13 4h7v7m0-7-10 10M9 5H4v15h15v-5" /></svg>
          </button>
          <button aria-label={t('common.close')} title={t('common.close') + ' (Esc)'} onClick={() => action({ type: 'dismiss' })}>
            <svg viewBox="0 0 24 24" aria-hidden><path d="M6 6l12 12M18 6 6 18" /></svg>
          </button>
        </div>
        <small><span title={state.empire}>{state.empire}</span>{state.date && <time>{state.date}</time>}</small>
      </header>
      {showAnswer && <article ref={reply} tabIndex={0}
        onScroll={e => {
          const el = e.currentTarget
          following.current = el.scrollHeight - el.clientHeight - el.scrollTop < 20
        }}>
        <h2>{state.question}</h2>
        <div className="answer" aria-busy={loading} aria-live="polite">
          {state.answer ? <CompactAnswer text={state.answer} /> : loading && t('chat.input.transmitting')}
          <ResourceEstimates estimates={state.resourceEstimates} />
        </div>
        {state.notice && <p role="status">{state.notice}</p>}
        {state.retry && !disabled && !loading && <button onClick={() => action({ type: 'retry', revision })}>{t('common.retry')}</button>}
      </article>}
      {state.event && <div className="event">{state.event}
        <button onClick={() => action({ type: 'back', revision: draftRevision })}>
          {t(state.hasPriorDraft ? 'chat.input.returnToDraft' : 'common.cancel')}
        </button>
      </div>}
      {disabled ? <div className="blocked" role="status">{state.event && blocked === t('chat.input.returnToCampaign') ? null : blocked}
        <button onClick={() => action({ type: 'full' })}>{t('window.full')}</button>
      </div> :
        <form onSubmit={e => { e.preventDefault(); submit() }}>
          <textarea ref={input} autoFocus rows={1} value={value} aria-label={t('chat.input.label')}
            placeholder={t('chat.input.compact')} maxLength={CHAT_MESSAGE_MAX_LENGTH}
            onChange={e => change('edit', e.target.value)}
            onKeyDown={e => {
              if (e.key === 'Enter' && !e.shiftKey && !isCompositionKey(e)) {
                e.preventDefault()
                submit()
              }
            }} />
          {loading
            ? <button type="button" key="stop" className="stop" onClick={() => action({ type: 'stop', revision })}>{t('chat.input.stop')}</button>
            : <button type="submit" key="send" disabled={!value.trim()}>{t('chat.input.send')}</button>}
        </form>}
    </main>
  )
}
