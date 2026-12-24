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
  for (const paragraph of splitParagraphs(text)) {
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

/**
 * Split at blank lines, but keep a quote or declaration that contains blank lines
 * whole. Chapters saved by earlier versions mark only its first and last lines.
 */
function splitParagraphs(text: string): string[] {
  const parts = text.split(/\r?\n(?:[ \t]*\r?\n)+/).map(part => part.trim())
  const paragraphs: string[] = []
  for (let i = 0; i < parts.length; i += 1) {
    const isClosed = closingCheck(parts[i])
    let joined = parts[i]
    let end = i
    while (isClosed && !isClosed(joined) && end + 1 < parts.length && !/^(?:>|={3,}|#{1,3} )/.test(parts[end + 1])) {
      end += 1
      joined += `\n\n${parts[end]}`
    }
    // Without an ending, the opening mark was only text.
    if (isClosed?.(joined)) i = end
    else joined = parts[i]
    paragraphs.push(joined)
  }
  return paragraphs
}

function closingCheck(part: string): ((text: string) => boolean) | null {
  if (/^>\s*"/.test(part)) {
    return text => (text.match(/"/g) ?? []).length % 2 === 0 && /"(?:\n>?\s*[—–][^\n]*)?$/.test(text.replace(/\r/g, ''))
  }
  const first = part.split(/\r?\n/)[0].trim()
  if (/^={3,}\s+\S/.test(first) && !DECLARATION.test(first)) return text => DECLARATION.test(text)
  return null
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

// Limits for one published chapter.
const MAX_SECTIONS = 40
const MAX_SECTION_TEXT = 20000
const MAX_ATTRIBUTION = 200

/**
 * Turn marked-up plain text into sections, for readers that show prose as written.
 * Returns null when there is no markup, or when the result would not fit a section list.
 */
export function narrativeSections(text: string): NarrativeSection[] | null {
  const blocks = parseNarrative(text)
  if (blocks.every(block => block.type === 'prose')) return null
  const sections: NarrativeSection[] = []
  for (const block of blocks) {
    if (block.type === 'divider') continue
    const section: NarrativeSection = block.type === 'heading'
      ? { type: 'prose', text: block.text, attribution: '' }
      : block
    const previous = sections[sections.length - 1]
    if (section.type === 'prose' && previous?.type === 'prose'
      && previous.text.length + section.text.length + 2 <= MAX_SECTION_TEXT) {
      previous.text += `\n\n${section.text}`
    } else {
      sections.push({ ...section })
    }
  }
  const fits = sections.length > 0 && sections.length <= MAX_SECTIONS && sections.every(section =>
    section.text.trim() && section.text.length <= MAX_SECTION_TEXT && (section.attribution?.length ?? 0) <= MAX_ATTRIBUTION)
  return fits ? sections : null
}

/**
 * The sections to show for a chapter. An AI app can save only the plain text, which
 * is stored as one prose section with the markup still inside it.
 */
export function chapterSections({ narrative, sections }: {
  narrative: string
  sections?: NarrativeSection[] | null
}): NarrativeSection[] | null {
  if (!sections?.length) return null
  if (sections.length === 1 && sections[0].type === 'prose' && sections[0].text === narrative) {
    return narrativeSections(narrative) ?? sections
  }
  return sections
}
