import { useTranslation } from 'react-i18next'
import type { HealthResponse } from '../../hooks/useBackend'
import type { Settings } from '../../hooks/useSettings'
import type { ChatGPTStatus } from '../../global'
import { getAdvisorProviderName } from '../../lib/providerName'
import { hasProviderLogo, ProviderLogo } from '../ProviderLogo'
import { providerSummary } from '../../lib/providerSetup'
import { ProviderStorageNotice } from './ProviderStorageNotice'
import { HUDButton } from '../hud/HUDButton'

export default function ProviderSummary({ settings, health, chatgpt, onEdit }: {
  settings: Settings
  health: HealthResponse | null
  chatgpt: ChatGPTStatus | null
  onEdit: () => void
}) {
  const { t } = useTranslation()
  const provider = settings.advisorProvider
  const summary = providerSummary(settings, health, chatgpt)
  const model = summary.model || (provider === 'gemini' && t('settings.aiSetup.automatic'))
  const reconnect = summary.reconnect

  return (
    <div className="provider-summary flex flex-wrap items-center gap-3" data-testid="provider-summary">
      <div className="flex min-w-0 flex-1 basis-44 items-center gap-3">
        {hasProviderLogo(provider) && <ProviderLogo provider={provider} className="h-8 w-8" />}
        <div className="min-w-0">
          <div className="font-display text-sm">{getAdvisorProviderName(provider, t)}</div>
          {model && <div className="break-all font-mono text-xs text-text-secondary">{model}</div>}
          <div className={`mt-1 text-xs ${reconnect ? 'text-accent-yellow' : 'text-accent-cyan'}`}>
            {t(reconnect ? 'settings.aiSetup.needsAttention' : 'settings.aiSetup.configured')}
          </div>
        </div>
      </div>
      <HUDButton type="button" variant={reconnect ? 'primary' : 'secondary'} onClick={onEdit}>
        {t(reconnect ? 'settings.aiSetup.reconnect' : 'settings.aiSetup.change')}
      </HUDButton>
      {(!settings.secretStorageReadFailed || provider !== 'chatgpt' || !chatgpt?.ready) && (
        <ProviderStorageNotice provider={provider} settings={settings} />
      )}
    </div>
  )
}
