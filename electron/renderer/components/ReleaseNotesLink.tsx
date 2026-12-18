import { useTranslation } from 'react-i18next'

export default function ReleaseNotesLink({ version, notes }: { version: string; notes?: string }) {
  const { t } = useTranslation()
  // Only open destinations we construct. A future illustrated release opts in
  // by including its canonical article URL after the bullets in the feed.
  if (!/^\d+\.\d+\.\d+(-beta\.\d+)?$/.test(version)) return null
  const article = 'https://galacticfilingcabinet.com/changelog/stellaris-companion-' + version.replace(/\./g, '-')
  const href = notes?.includes('(' + article + ')')
    ? article
    : 'https://github.com/gitmaan/stellaris-companion/releases/tag/v' + version
  return (
    <a href={href} target="_blank" rel="noopener noreferrer"
      className="inline-flex items-center gap-1 text-xs font-semibold text-accent-cyan hover:underline">
      {t('update.seeWhatsNew')} <span aria-hidden="true">↗</span>
    </a>
  )
}
