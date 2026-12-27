import type { Components, Options } from 'react-markdown'
import remarkGfm from 'remark-gfm'

// "~5 fleets, ~10 planets" is an estimate, not text to cross out.
export const markdownPlugins: Options['remarkPlugins'] = [[remarkGfm, { singleTilde: false }]]

/** Wide tables scroll on their own, so the rest of the answer keeps its width. */
export const tableComponents: Components = {
  table: ({ children }) => <div className="markdown-table" tabIndex={0}><table>{children}</table></div>,
}
