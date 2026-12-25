import type { i18n as I18n } from 'i18next'
import type { EventDisplay } from '../hooks/useBackend'

interface RecordedEvent {
  event_type: string | null
  summary: string
  display?: EventDisplay | null
}

function numberText(name: string, value: number, eventType: string | null, language: string): string {
  if (name === 'pct') {
    return new Intl.NumberFormat(language, { style: 'percent', maximumFractionDigits: 0, signDisplay: 'always' }).format(value)
  }
  const digits = eventType?.endsWith('_net_change') ? 1 : 0
  return new Intl.NumberFormat(language, {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
    signDisplay: name === 'delta' || (digits && (name === 'before' || name === 'after')) ? 'always' : 'auto',
  }).format(value)
}

/** The event line in the app's language, or its recorded English summary. */
export function eventText(event: RecordedEvent, i18n: I18n): string {
  const { display } = event
  const language = i18n.resolvedLanguage || i18n.language
  const count = display?.params.count
  if (!display || !i18n.exists(`events.${display.key}`, typeof count === 'number' ? { count } : {})) return event.summary
  const params = Object.fromEntries(Object.entries(display.params).map(([name, value]) => {
    // i18next needs the number itself to choose the plural form.
    if (name === 'count') return [name, value]
    if (typeof value === 'number') return [name, numberText(name, value, event.event_type, language)]
    if (typeof value === 'string') return [name, value]
    return [name, i18n.t(`events.terms.${value.term}.${value.id}`, { defaultValue: value.name })]
  }))
  return i18n.t(`events.${display.key}`, params)
}
