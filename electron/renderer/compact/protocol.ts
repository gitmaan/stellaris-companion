import type { ResourceEstimate } from '../hooks/useBackend'
import type { ResolvedLanguage } from '../hooks/useSettings'

// The primary renderer owns the chat. No provider settings, API tokens, save
// paths or transcript collection are needed by the presentation window.
export interface CompactSnapshot {
  revision: string
  draftRevision: string
  ack: number
  language: ResolvedLanguage
  empire: string
  date: string
  question: string
  answer: string
  resourceEstimates?: ResourceEstimate[] | null
  notice: string
  event: string
  hasPriorDraft: boolean
  draft: string
  blocked: string
  loading: boolean
  retry: boolean
}

export type ChatAction =
  | { type: 'edit' | 'send'; text: string; revision: string; seq: number }
  | { type: 'retry' | 'stop' | 'back'; revision: string }

export type OwnerCommand =
  | { type: 'open' | 'close'; focus: number }
  | { type: 'action'; focus: number; command: ChatAction }

export type PanelAction = ChatAction
  | { type: 'presented'; focus: number }
  | { type: 'dismiss' | 'full' | 'pin' | 'ready' }
  | { type: 'resize'; height: number }

export type PanelState = CompactSnapshot & { pinned: boolean; focus: number; summon?: number }

export interface CompactBridge {
  subscribe: (receive: (state: PanelState) => void) => () => void
  action: (action: PanelAction) => void
}
