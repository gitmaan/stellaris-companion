import { createRoot } from 'react-dom/client'
import i18n, { loadLanguage } from '../i18n'
import { CompactAdvisor } from './CompactAdvisor'
import type { CompactBridge } from './protocol'

declare global {
  interface Window { compactAdvisor?: CompactBridge }
}

const bridge = window.compactAdvisor
if (!bridge) throw new Error('Compact Advisor requires the isolated panel preload')
const root = createRoot(document.getElementById('root')!)
let update = 0
bridge.subscribe(async state => {
  const id = ++update
  if (state.language !== i18n.language) {
    await loadLanguage(state.language)
    if (update !== id) return
    await i18n.changeLanguage(state.language)
    document.documentElement.lang = state.language
  }
  if (update === id) root.render(<CompactAdvisor state={state} action={bridge.action} />)
})
bridge.action({ type: 'ready' })
