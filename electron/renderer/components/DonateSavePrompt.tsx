import { useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { HUDButton } from './hud/HUDButton'

const DISMISSED_KEY = 'saveDonationPrompt.dismissed'
// A campaign with this many recorded saves has been played long enough to be useful.
const MIN_SNAPSHOTS = 3

interface Props {
  enabled: boolean
  onDonate: () => void
}

function dismissed(): boolean {
  try { return window.localStorage.getItem(DISMISSED_KEY) === '1' } catch { return true }
}

/** A one-time invitation to donate saves, shown once a campaign has a few saves. */
export default function DonateSavePrompt({ enabled, onDonate }: Props) {
  const { t } = useTranslation()
  const [eligible, setEligible] = useState(false)
  const [hidden, setHidden] = useState(dismissed)

  useEffect(() => {
    if (!enabled || hidden || !window.electronAPI?.onBackendStatus || !window.electronAPI?.saveDonations) return
    return window.electronAPI.onBackendStatus(status => {
      if (status.save_loaded && (status.snapshot_count ?? 0) >= MIN_SNAPSHOTS) setEligible(true)
    })
  }, [enabled, hidden])

  if (!enabled || hidden || !eligible) return null

  function close(donate: boolean) {
    try { window.localStorage.setItem(DISMISSED_KEY, '1') } catch { /* The prompt then shows again next session. */ }
    setHidden(true)
    if (donate) onDonate()
  }

  return (
    <aside aria-labelledby="donate-prompt-title" className="fixed bottom-14 right-4 z-[8000] w-[min(22rem,calc(100vw-2rem))] bg-bg-secondary border border-accent-cyan/40 rounded-sm shadow-2xl p-4 space-y-3">
      <p id="donate-prompt-title" className="text-sm font-semibold text-text-primary">{t('donate.prompt.title')}</p>
      <p className="text-xs text-text-secondary">{t('donate.prompt.body')}</p>
      <div className="flex gap-2 justify-end">
        <HUDButton variant="ghost" onClick={() => close(false)}>{t('donate.prompt.later')}</HUDButton>
        <HUDButton variant="primary" onClick={() => close(true)}>{t('donate.prompt.action')}</HUDButton>
      </div>
    </aside>
  )
}
