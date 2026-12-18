import { useTranslation } from 'react-i18next'
import type { ResourceEstimate } from '../hooks/useBackend'

export function ResourceEstimates({ estimates }: { estimates?: ResourceEstimate[] | null }) {
  if (!estimates?.length) return null
  return (
    <div className="resource-estimates mt-3 flex flex-col gap-1 border-l-2 border-accent-cyan/60 pl-3">
      {estimates.map(estimate => (
        <ResourceCalculation key={estimate.resource} estimate={estimate} />
      ))}
    </div>
  )
}

function ResourceCalculation({ estimate }: { estimate: ResourceEstimate }) {
  const { t, i18n } = useTranslation()
  const language = i18n.resolvedLanguage || i18n.language
  const amount = new Intl.NumberFormat(language, { maximumFractionDigits: 2 })
  const duration = new Intl.NumberFormat(language, {
    style: 'unit', unit: 'month', unitDisplay: 'long', maximumSignificantDigits: 4,
  })
  return (
    <span data-testid="resource-estimate" className="text-xs text-text-secondary">
      {t('chat.message.resourceEstimate', {
        resource: t(`chat.suggestions.resources.${estimate.resource}`),
        stock: amount.format(estimate.stockpile),
        deficit: amount.format(-estimate.net_monthly),
        duration: duration.format(estimate.months_at_current_rate),
      })}
    </span>
  )
}
