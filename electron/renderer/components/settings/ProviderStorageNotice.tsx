import { useTranslation } from 'react-i18next'
import type { AdvisorProvider, Settings } from '../../hooks/useSettings'
import { providerKeyLocked } from '../../lib/providerSetup'
import { HUDMicro } from '../hud/HUDText'

export function ProviderStorageNotice({ provider, settings }: {
  provider: AdvisorProvider
  settings?: Partial<Settings> | null
}) {
  const { t } = useTranslation()
  const local = provider === 'ollama' || provider === 'lm_studio'
  if (local) return null
  if (settings?.secretStorageReadFailed && provider !== 'chatgpt' && !providerKeyLocked(provider, settings)) return null
  if (!settings?.secretStorageReadFailed && settings?.secretStorageAvailable !== false) return null
  const chatgpt = provider === 'chatgpt'
  const message = settings.secretStorageReadFailed
    ? chatgpt ? 'chatgpt.lockedSecrets' : 'settings.advisor.lockedSecrets'
    : chatgpt ? 'chatgpt.sessionOnly' : 'settings.advisor.sessionOnlySecrets'
  return <HUDMicro className="block text-accent-yellow">{t(message)}</HUDMicro>
}
