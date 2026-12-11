import { useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { HUDButton } from './hud/HUDButton'

// A campaign with this many recorded saves has been played long enough to be useful.
const MIN_SNAPSHOTS = 3

interface Props {
  enabled: boolean
  onDonate: () => void
}

/** A one-time invitation to donate saves, shown once a campaign has a few saves. */
export default function DonateSavePrompt({ enabled, onDonate }: Props) {
  const { t } = useTranslation()
  const [allowed, setAllowed] = useState(false)
  const [eligible, setEligible] = useState(false)
  const api = window.electronAPI?.saveDonations

  useEffect(() => {
    let live = true
    api?.promptState().then(result => { if (live && result.ok) setAllowed(result.data.show) }).catch(() => {})
    return () => { live = false }
  }, [api])

  useEffect(() => {
    if (!enabled || !allowed || !window.electronAPI?.onBackendStatus) return
    return window.electronAPI.onBackendStatus(status => {
      if (status.save_loaded && (status.snapshot_count ?? 0) >= MIN_SNAPSHOTS) setEligible(true)
    })
  }, [enabled, allowed])

  if (!enabled || !allowed || !eligible) return null

  function close(donate: boolean) {
    setAllowed(false)
    void api?.dismissPrompt().catch(() => {})
    if (donate) onDonate()
  }

  // Not a landmark: it is a passing notice, not a region of the page.
  return (
    <div role="group" aria-labelledby="donate-prompt-title" data-donate-prompt className="fixed bottom-14 right-4 z-[8000] w-[min(22rem,calc(100vw-2rem))] bg-bg-secondary border border-accent-cyan/40 rounded-sm shadow-2xl p-4 space-y-3">
      <p id="donate-prompt-title" className="text-sm font-semibold text-text-primary">{t('donate.prompt.title')}</p>
      <p className="text-xs text-text-secondary">{t('donate.prompt.body')}</p>
      <div className="flex gap-2 justify-end">
        <HUDButton variant="ghost" onClick={() => close(false)}>{t('donate.prompt.later')}</HUDButton>
        <HUDButton variant="primary" onClick={() => close(true)}>{t('donate.prompt.action')}</HUDButton>
      </div>
    </div>
  )
}
