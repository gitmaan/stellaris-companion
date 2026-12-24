import type { NarrativeSection } from '../hooks/useBackend'

export type NarrativeBlock =
  | { type: 'heading'; level: 1 | 2 | 3; text: string }
  | { type: 'divider' }
  | NarrativeSection

const DIVIDER = /^(?:={3,}|-{3,})$/
const DECLARATION = /^={3,}\s+(\S(?:[\s\S]*\S)?)\s+={3,}$/

/**
 * Read a chapter's plain text. Editing a chapter leaves only this form, where
 * quotes are written as "> " lines and declarations as "=== text ===".
 */
export function parseNarrative(text: string): NarrativeBlock[] {
  const blocks: NarrativeBlock[] = []
  for (const paragraph of text.split(/\r?\n(?:[ \t]*\r?\n)+/)) {
    let rest = paragraph.trim()
    while (rest) {
      const [first, ...others] = rest.split(/\r?\n/)
      const line = first.trim()
      const declaration = line.match(DECLARATION)
      if (!DIVIDER.test(line) && !declaration) break
      blocks.push(declaration
        ? { type: 'declaration', text: declaration[1], attribution: '' }
        : { type: 'divider' })
      rest = others.join('\n').trim()
    }
    if (!rest) continue

    const heading = rest.match(/^(#{1,3}) ([\s\S]+)$/)
    const declaration = rest.match(DECLARATION)
    if (heading) {
      blocks.push({ type: 'heading', level: heading[1].length as 1 | 2 | 3, text: heading[2] })
    } else if (declaration) {
      blocks.push({ type: 'declaration', text: declaration[1], attribution: '' })
    } else if (/^>\s/.test(rest)) {
      blocks.push(parseQuote(rest))
    } else {
      blocks.push({ type: 'prose', text: rest, attribution: '' })
    }
  }
  return blocks
}

function parseQuote(paragraph: string): NarrativeSection {
  const lines = paragraph.split(/\r?\n/).map(line => line.replace(/^\s*>\s?/, '').trim())
  const attribution = lines.length > 1 ? lines[lines.length - 1].match(/^[—–]\s*(.+)$/)?.[1] : undefined
  if (attribution) lines.pop()
  const text = lines.join('\n').trim()
  // The backend adds one pair of quotation marks. Keep any that belong to the text.
  const unwrapped = text.match(/^"([^"]+)"$/)?.[1]
  return { type: 'quote', text: unwrapped ?? text, attribution: attribution ?? '' }
}
