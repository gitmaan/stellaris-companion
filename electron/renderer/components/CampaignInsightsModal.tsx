import { useCallback, useEffect, useId, useMemo, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import Modal from './Modal'
import { HUDButton } from './hud/HUDButton'
import { HUDMicro } from './hud/HUDText'
import {
  useBackend,
  type CampaignCatchupMetrics,
  type CampaignCatchupResponse,
  type CampaignMilestone,
  type CampaignTimelinePoint,
  type CampaignTimelineResponse,
} from '../hooks/useBackend'
import { eventText } from '../lib/eventText'

type InsightsTab = 'catchup' | 'telemetry'

type MetricKey =
  | 'military_power'
  | 'colony_count'
  | 'energy_net'
  | 'alloys_net'
  | 'research_total'
  | 'total_pops'
  | 'tech_power'
  | 'economy_power'

interface MetricConfig {
  key: MetricKey
  labelKey: string
  signed?: boolean
  decimals?: number
  perMonth?: boolean
}

const TELEMETRY_METRICS: MetricConfig[] = [
  { key: 'military_power', labelKey: 'insights.metrics.fleetPower' },
  { key: 'colony_count', labelKey: 'insights.metrics.colonies' },
  { key: 'energy_net', labelKey: 'insights.metrics.energyNet', signed: true, decimals: 1, perMonth: true },
  { key: 'alloys_net', labelKey: 'insights.metrics.alloysNet', signed: true, decimals: 1, perMonth: true },
  { key: 'research_total', labelKey: 'insights.metrics.research', decimals: 1, perMonth: true },
  { key: 'total_pops', labelKey: 'insights.metrics.pops' },
  { key: 'tech_power', labelKey: 'insights.metrics.techPower' },
  { key: 'economy_power', labelKey: 'insights.metrics.economyPower' },
]

const CATCHUP_CARD_METRICS: Array<{
  key: keyof CampaignCatchupMetrics
  labelKey: string
  signed?: boolean
  decimals?: number
  perMonth?: boolean
  invertDeltaColor?: boolean
}> = [
  { key: 'military_power', labelKey: 'insights.metrics.fleetPower' },
  { key: 'colony_count', labelKey: 'insights.metrics.colonies' },
  { key: 'total_pops', labelKey: 'insights.metrics.pops' },
  { key: 'research_total', labelKey: 'insights.metrics.research', decimals: 1, perMonth: true },
  { key: 'energy_net', labelKey: 'insights.metrics.energyNet', signed: true, decimals: 1, perMonth: true },
  { key: 'alloys_net', labelKey: 'insights.metrics.alloysNet', signed: true, decimals: 1, perMonth: true },
  { key: 'economy_power', labelKey: 'insights.metrics.economyPower' },
  { key: 'wars_count', labelKey: 'insights.metrics.activeWars', invertDeltaColor: true },
]

function parseGameDateDays(value: string | null | undefined): number | null {
  if (!value) return null
  const parts = value.split('.').map(Number)
  if (parts.length !== 3 || parts.some(n => !Number.isFinite(n))) return null
  return parts[0] * 365 + (parts[1] - 1) * 30.4375 + (parts[2] - 1)
}

function formatMetricValue(
  value: number,
  locale: string,
  opts?: { signed?: boolean; decimals?: number; compact?: boolean },
): string {
  const decimals = opts?.decimals ?? 0
  const abs = Math.abs(value)
  let formatted: string
  if (opts?.compact && abs >= 10_000) {
    formatted = new Intl.NumberFormat(locale, {
      notation: 'compact',
      maximumFractionDigits: 1,
    }).format(abs)
  } else {
    formatted = new Intl.NumberFormat(locale, {
      maximumFractionDigits: decimals,
      minimumFractionDigits: decimals > 0 && abs < 1000 && !Number.isInteger(abs) ? 1 : 0,
    }).format(abs)
  }
  if (value < 0) return `−${formatted}`
  if (value > 0 && opts?.signed) return `+${formatted}`
  return formatted
}

interface CampaignInsightsModalProps {
  isOpen: boolean
  onClose: () => void
  saveId: string | null
  empireName?: string | null
  isCurrentCampaign?: boolean
  initialTab?: InsightsTab
  onAskAdvisor?: (prompt: string) => void
}

export default function CampaignInsightsModal({
  isOpen,
  onClose,
  saveId,
  empireName,
  isCurrentCampaign = false,
  initialTab = 'catchup',
  onAskAdvisor,
}: CampaignInsightsModalProps) {
  const { t, i18n } = useTranslation()
  const backend = useBackend()
  const titleId = useId()
  const [activeTab, setActiveTab] = useState<InsightsTab>(initialTab)
  const [selectedMetric, setSelectedMetric] = useState<MetricKey>('military_power')
  const [catchup, setCatchup] = useState<CampaignCatchupResponse | null>(null)
  const [timeline, setTimeline] = useState<CampaignTimelineResponse | null>(null)
  const [loading, setLoading] = useState(false)
  const [catchupError, setCatchupError] = useState<string | null>(null)
  const [timelineError, setTimelineError] = useState<string | null>(null)
  const [activePointIndex, setActivePointIndex] = useState<number | null>(null)
  const [hoveredMilestoneId, setHoveredMilestoneId] = useState<number | null>(null)
  const [pinnedMilestoneId, setPinnedMilestoneId] = useState<number | null>(null)
  const requestTokenRef = useRef(0)

  const locale = i18n.resolvedLanguage || i18n.language || 'en'

  useEffect(() => {
    if (isOpen) {
      setActiveTab(initialTab)
      setActivePointIndex(null)
      setHoveredMilestoneId(null)
      setPinnedMilestoneId(null)
    }
  }, [isOpen, initialTab, saveId])

  const loadData = useCallback(async () => {
    if (!saveId) return
    const token = ++requestTokenRef.current
    setLoading(true)
    setCatchupError(null)
    setTimelineError(null)
    const [catchupRes, timelineRes] = await Promise.all([
      backend.campaignCatchup(saveId),
      backend.campaignTimeline(saveId, 120),
    ])
    if (token !== requestTokenRef.current) return
    setLoading(false)
    if (catchupRes.error) setCatchupError(catchupRes.error)
    else if (catchupRes.data) setCatchup(catchupRes.data)
    if (timelineRes.error) setTimelineError(timelineRes.error)
    else if (timelineRes.data) setTimeline(timelineRes.data)
  }, [backend, saveId])

  useEffect(() => {
    if (!isOpen || !saveId) return
    setCatchup(null)
    setTimeline(null)
    setCatchupError(null)
    setTimelineError(null)
    void loadData()
  }, [isOpen, saveId, locale, loadData])

  const handleAskAdvisor = useCallback(() => {
    if (!onAskAdvisor) return
    const prompt = t('insights.catchup.advisorPrompt')
    onClose()
    onAskAdvisor(prompt)
  }, [onAskAdvisor, onClose, t])

  const displayEmpire = catchup?.empire_name || empireName || t('chronicle.page.unknownEmpire')

  return (
    <Modal
      open={isOpen}
      onClose={onClose}
      labelledBy={titleId}
      placement="center"
      className="flex w-full max-w-3xl flex-col overflow-hidden"
    >
      {/* Header */}
      <div className="flex items-start justify-between gap-4 border-b border-border px-5 py-4">
        <div className="min-w-0">
          <HUDMicro className="text-accent-cyan/80">{t('insights.eyebrow')}</HUDMicro>
          <h2 id={titleId} className="mt-1 truncate font-display text-lg uppercase tracking-wider text-text-primary">
            {displayEmpire}
          </h2>
        </div>
        <button
          type="button"
          onClick={onClose}
          aria-label={t('common.close')}
          className="rounded border border-border px-2.5 py-1.5 text-xs text-text-secondary transition-colors hover:border-accent-cyan/40 hover:text-accent-cyan"
        >
          ✕
        </button>
      </div>

      {/* Tabs */}
      <div role="tablist" aria-label={t('insights.tabsLabel')} className="flex gap-2 border-b border-border bg-bg-primary/40 px-5 pt-3">
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === 'catchup'}
          onClick={() => setActiveTab('catchup')}
          className={`border-b-2 px-3 pb-2.5 text-xs font-display uppercase tracking-wider transition-colors ${
            activeTab === 'catchup'
              ? 'border-accent-cyan text-accent-cyan'
              : 'border-transparent text-text-secondary hover:text-text-primary'
          }`}
        >
          {t('insights.tabs.catchup')}
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === 'telemetry'}
          onClick={() => setActiveTab('telemetry')}
          className={`border-b-2 px-3 pb-2.5 text-xs font-display uppercase tracking-wider transition-colors ${
            activeTab === 'telemetry'
              ? 'border-accent-cyan text-accent-cyan'
              : 'border-transparent text-text-secondary hover:text-text-primary'
          }`}
        >
          {t('insights.tabs.telemetry')}
        </button>
      </div>

      {/* Body */}
      <div className="min-h-0 flex-1 overflow-y-auto px-5 py-4 custom-scrollbar">
        {loading && !(activeTab === 'catchup' ? catchup : timeline) ? (
          <div className="flex flex-col items-center justify-center gap-3 py-14 text-text-secondary">
            <div className="h-8 w-8 animate-spin-loader rounded-full border-2 border-accent-cyan border-t-transparent" />
            <p className="text-xs uppercase tracking-wider">{t('common.loading')}</p>
          </div>
        ) : activeTab === 'catchup' ? (
          catchupError && !catchup ? (
            <div className="flex flex-col items-center justify-center gap-3 py-12 text-center">
              <p className="text-sm text-accent-red">{catchupError}</p>
              <HUDButton type="button" variant="secondary" onClick={() => void loadData()}>
                {t('common.retry')}
              </HUDButton>
            </div>
          ) : (
            <CatchupView
              catchup={catchup}
              locale={locale}
              isCurrentCampaign={isCurrentCampaign}
              onAskAdvisor={onAskAdvisor ? handleAskAdvisor : undefined}
            />
          )
        ) : timelineError && !timeline ? (
          <div className="flex flex-col items-center justify-center gap-3 py-12 text-center">
            <p className="text-sm text-accent-red">{timelineError}</p>
            <HUDButton type="button" variant="secondary" onClick={() => void loadData()}>
              {t('common.retry')}
            </HUDButton>
          </div>
        ) : (
          <TelemetryView
            timeline={timeline}
            selectedMetric={selectedMetric}
            onSelectMetric={(metric) => {
              setSelectedMetric(metric)
              setActivePointIndex(null)
            }}
            activePointIndex={activePointIndex}
            onActivePointChange={setActivePointIndex}
            hoveredMilestoneId={hoveredMilestoneId}
            pinnedMilestoneId={pinnedMilestoneId}
            onHoverMilestone={setHoveredMilestoneId}
            onTogglePinMilestone={(id) => setPinnedMilestoneId(prev => (prev === id ? null : id))}
            locale={locale}
          />
        )}
      </div>
    </Modal>
  )
}

function CatchupView({
  catchup,
  locale,
  isCurrentCampaign,
  onAskAdvisor,
}: {
  catchup: CampaignCatchupResponse | null
  locale: string
  isCurrentCampaign: boolean
  onAskAdvisor?: () => void
}) {
  const { t, i18n } = useTranslation()

  if (!catchup || !catchup.current) {
    return (
      <div className="py-10 text-center text-sm text-text-secondary">
        {t('insights.catchup.noHistory')}
      </div>
    )
  }

  const basisLabelKey = `insights.catchup.basis.${catchup.comparison_basis}`
  const visibleCards = CATCHUP_CARD_METRICS.filter(cfg => catchup.current?.[cfg.key] !== null && catchup.current?.[cfg.key] !== undefined)

  return (
    <div className="space-y-5">
      {/* Span banner */}
      <div className="flex flex-wrap items-center justify-between gap-3 rounded-md border border-border bg-bg-tertiary/40 px-4 py-3">
        <div>
          <span className="inline-block rounded border border-accent-cyan/30 bg-accent-cyan/10 px-2 py-0.5 text-[10px] font-display uppercase tracking-wider text-accent-cyan">
            {t(basisLabelKey)}
          </span>
          <p className="mt-1.5 font-mono text-sm text-text-primary">
            {catchup.from_date && catchup.to_date
              ? `${catchup.from_date} → ${catchup.to_date}`
              : catchup.to_date || t('common.unknownDate')}
            {catchup.years_elapsed !== null && catchup.years_elapsed > 0 && (
              <span className="ml-2 text-xs text-text-secondary">
                ({t('insights.catchup.yearsElapsed', { years: formatMetricValue(catchup.years_elapsed, locale, { decimals: 1 }) })})
              </span>
            )}
          </p>
        </div>
        {isCurrentCampaign && onAskAdvisor && (
          <HUDButton type="button" onClick={onAskAdvisor} className="px-3.5 py-2 text-[10px]">
            {t('insights.catchup.askAdvisor')}
          </HUDButton>
        )}
      </div>

      {/* Metric deltas */}
      {visibleCards.length > 0 && (
        <div className="grid grid-cols-2 gap-2.5 sm:grid-cols-4">
          {visibleCards.map(cfg => {
            const currentVal = catchup.current?.[cfg.key]
            const deltaVal = catchup.deltas?.[cfg.key]
            if (currentVal === null || currentVal === undefined) return null
            let deltaColor = 'text-text-muted'
            if (deltaVal !== null && deltaVal !== undefined && deltaVal !== 0) {
              const positiveIsGood = !cfg.invertDeltaColor
              const isGood = positiveIsGood ? deltaVal > 0 : deltaVal < 0
              deltaColor = isGood ? 'text-accent-green' : 'text-accent-red'
            }
            return (
              <div
                key={cfg.key}
                className="rounded-md border border-border bg-bg-primary/50 p-3"
              >
                <div className="text-[10px] uppercase tracking-wider text-text-secondary">
                  {t(cfg.labelKey)}
                </div>
                <div className="mt-1 font-mono text-base font-semibold text-text-primary">
                  {formatMetricValue(currentVal, locale, {
                    signed: cfg.signed,
                    decimals: cfg.decimals,
                    compact: !cfg.perMonth,
                  })}
                  {cfg.perMonth && <span className="ml-0.5 text-[10px] text-text-muted">{t('insights.perMonth')}</span>}
                </div>
                {deltaVal !== null && deltaVal !== undefined ? (
                  <div className={`mt-0.5 font-mono text-xs ${deltaColor}`}>
                    {deltaVal === 0
                      ? '±0'
                      : formatMetricValue(deltaVal, locale, {
                        signed: true,
                        decimals: cfg.decimals,
                        compact: !cfg.perMonth,
                      })}
                  </div>
                ) : (
                  <div className="mt-0.5 font-mono text-[11px] text-text-muted">—</div>
                )}
              </div>
            )
          })}
        </div>
      )}

      {/* Recent notable events */}
      <section>
        <h3 className="mb-2 text-xs font-semibold uppercase tracking-wider text-text-secondary">
          {t('insights.catchup.recentEvents')}
        </h3>
        {catchup.recent_events.length > 0 ? (
          <ul className="max-h-52 space-y-1.5 overflow-y-auto rounded-md border border-border bg-bg-primary/40 p-3 custom-scrollbar">
            {catchup.recent_events.map(event => (
              <li key={event.id} className="flex items-baseline gap-2.5 text-xs leading-relaxed">
                <span className="shrink-0 font-mono text-[11px] text-accent-cyan/80">
                  {event.game_date}
                </span>
                <span className="text-text-primary">{eventText(event, i18n)}</span>
              </li>
            ))}
          </ul>
        ) : (
          <p className="rounded-md border border-border/60 bg-bg-primary/30 px-3 py-2.5 text-xs text-text-secondary">
            {catchup.has_history
              ? t('insights.catchup.noEventsInSpan')
              : t('insights.catchup.singleSnapshotHelp')}
          </p>
        )}
      </section>

      {/* Latest chronicle blurb */}
      {(catchup.latest_chapter || catchup.current_era_excerpt) && (
        <section className="rounded-md border border-border bg-bg-tertiary/30 p-3.5">
          <h3 className="text-xs font-semibold uppercase tracking-wider text-text-secondary">
            {catchup.latest_chapter
              ? t('insights.catchup.latestChapter', {
                number: catchup.latest_chapter.number,
                title: catchup.latest_chapter.title,
              })
              : t('insights.catchup.currentEraSummary')}
          </h3>
          {catchup.latest_chapter?.start_date && catchup.latest_chapter?.end_date && (
            <p className="mt-0.5 font-mono text-[11px] text-text-muted">
              {catchup.latest_chapter.start_date} – {catchup.latest_chapter.end_date}
            </p>
          )}
          <p className="mt-2 text-xs leading-relaxed text-text-primary">
            {catchup.latest_chapter
              ? (catchup.latest_chapter.summary || catchup.latest_chapter.excerpt)
              : catchup.current_era_excerpt}
          </p>
        </section>
      )}
    </div>
  )
}

function TelemetryView({
  timeline,
  selectedMetric,
  onSelectMetric,
  activePointIndex,
  onActivePointChange,
  hoveredMilestoneId,
  pinnedMilestoneId,
  onHoverMilestone,
  onTogglePinMilestone,
  locale,
}: {
  timeline: CampaignTimelineResponse | null
  selectedMetric: MetricKey
  onSelectMetric: (metric: MetricKey) => void
  activePointIndex: number | null
  onActivePointChange: (index: number | null) => void
  hoveredMilestoneId: number | null
  pinnedMilestoneId: number | null
  onHoverMilestone: (id: number | null) => void
  onTogglePinMilestone: (id: number) => void
  locale: string
}) {
  const { t, i18n } = useTranslation()
  const metricConfig = TELEMETRY_METRICS.find(m => m.key === selectedMetric) || TELEMETRY_METRICS[0]

  const points = timeline?.points || []
  const milestones = timeline?.milestones || []

  const availableMetrics = useMemo(() => {
    const set = new Set<MetricKey>()
    for (const metric of TELEMETRY_METRICS) {
      if (points.some(pt => pt[metric.key] !== null && pt[metric.key] !== undefined)) {
        set.add(metric.key)
      }
    }
    return set
  }, [points])

  const series = useMemo(() => {
    return points
      .map((pt, rawIndex) => {
        const value = pt[selectedMetric]
        if (value === null || value === undefined || !Number.isFinite(value)) return null
        return {
          point: pt,
          rawIndex,
          value,
          days: parseGameDateDays(pt.game_date),
        }
      })
      .filter((item): item is { point: CampaignTimelinePoint; rawIndex: number; value: number; days: number | null } => item !== null)
  }, [points, selectedMetric])

  // SVG layout geometry
  const width = 640
  const height = 228
  const padLeft = 58
  const padRight = 18
  const padTop = 18
  const padBottom = 32
  const plotW = width - padLeft - padRight
  const plotH = height - padTop - padBottom

  const chart = useMemo(() => {
    if (series.length === 0) return null

    const values = series.map(item => item.value)
    const rawMin = Math.min(...values)
    const rawMax = Math.max(...values)

    // Anchor counts/power metrics at 0 so growth is proportional; signed nets include 0.
    let minVal = metricConfig.signed ? Math.min(0, rawMin) : Math.min(0, rawMin)
    let maxVal = metricConfig.signed ? Math.max(0, rawMax) : Math.max(1, rawMax)
    if (maxVal === minVal) {
      maxVal = minVal + 1
    }
    const padSpan = (maxVal - minVal) * 0.08
    if (metricConfig.signed && rawMin < 0) minVal -= padSpan
    maxVal += padSpan

    const allDays = series.map(s => s.days).filter((d): d is number => d !== null)
    const minDay = allDays.length >= 2 ? Math.min(...allDays) : null
    const maxDay = allDays.length >= 2 ? Math.max(...allDays) : null
    const daySpan = minDay !== null && maxDay !== null ? maxDay - minDay : 0

    const xFor = (days: number | null, idx: number, total: number): number => {
      if (total <= 1) return padLeft + plotW / 2
      if (days !== null && minDay !== null && daySpan > 0) {
        return padLeft + ((days - minDay) / daySpan) * plotW
      }
      return padLeft + (idx / (total - 1)) * plotW
    }

    const yFor = (val: number): number => {
      const ratio = (val - minVal) / (maxVal - minVal)
      return padTop + plotH - ratio * plotH
    }

    const coords = series.map((item, idx) => ({
      ...item,
      x: xFor(item.days, idx, series.length),
      y: yFor(item.value),
    }))

    const linePath = coords
      .map((pt, idx) => `${idx === 0 ? 'M' : 'L'} ${pt.x.toFixed(1)} ${pt.y.toFixed(1)}`)
      .join(' ')

    const zeroY = yFor(0)
    const baselineY = Math.min(padTop + plotH, Math.max(padTop, zeroY))
    const areaPath = coords.length >= 2
      ? `${linePath} L ${coords[coords.length - 1].x.toFixed(1)} ${baselineY.toFixed(1)} L ${coords[0].x.toFixed(1)} ${baselineY.toFixed(1)} Z`
      : ''

    const yTicks = [0, 0.25, 0.5, 0.75, 1].map(frac => {
      const val = minVal + frac * (maxVal - minVal)
      return { val, y: yFor(val) }
    })

    const milestonePins = milestones
      .map(m => {
        const days = parseGameDateDays(m.game_date)
        if (days === null || minDay === null || daySpan <= 0) return null
        if (days < minDay || days > (maxDay ?? minDay)) return null
        return {
          milestone: m,
          x: padLeft + ((days - minDay) / daySpan) * plotW,
        }
      })
      .filter((pin): pin is { milestone: CampaignMilestone; x: number } => pin !== null)

    return {
      coords,
      linePath,
      areaPath,
      yTicks,
      showZeroLine: minVal < 0 && maxVal > 0,
      zeroY,
      milestonePins,
    }
  }, [series, milestones, metricConfig.signed, plotW, plotH])

  const inspectedIndex = activePointIndex !== null && activePointIndex < series.length
    ? activePointIndex
    : series.length > 0 ? series.length - 1 : null
  const inspected = inspectedIndex !== null ? series[inspectedIndex] : null
  const previousInspected = inspectedIndex !== null && inspectedIndex > 0 ? series[inspectedIndex - 1] : null
  const inspectedDelta = inspected && previousInspected ? inspected.value - previousInspected.value : null

  const displayMilestoneId = hoveredMilestoneId ?? pinnedMilestoneId
  const activeMilestone = displayMilestoneId !== null
    ? milestones.find(m => m.id === displayMilestoneId) || null
    : null

  const handleChartKeyDown = (event: React.KeyboardEvent<HTMLDivElement>) => {
    if (series.length === 0) return
    const current = inspectedIndex ?? series.length - 1
    if (event.key === 'ArrowLeft') {
      event.preventDefault()
      onActivePointChange(Math.max(0, current - 1))
    } else if (event.key === 'ArrowRight') {
      event.preventDefault()
      onActivePointChange(Math.min(series.length - 1, current + 1))
    } else if (event.key === 'Home') {
      event.preventDefault()
      onActivePointChange(0)
    } else if (event.key === 'End') {
      event.preventDefault()
      onActivePointChange(series.length - 1)
    }
  }

  return (
    <div className="space-y-4">
      {/* Metric selector pills */}
      <div className="flex flex-wrap gap-1.5" role="group" aria-label={t('insights.telemetry.selectMetric')}>
        {TELEMETRY_METRICS.map(metric => {
          const isSelected = metric.key === selectedMetric
          const hasData = availableMetrics.has(metric.key)
          return (
            <button
              key={metric.key}
              type="button"
              aria-pressed={isSelected}
              onClick={() => onSelectMetric(metric.key)}
              className={`rounded border px-2.5 py-1.5 text-[11px] uppercase tracking-wider transition-colors ${
                isSelected
                  ? 'border-accent-cyan bg-accent-cyan/15 text-accent-cyan'
                  : hasData
                    ? 'border-border bg-bg-primary/40 text-text-secondary hover:border-accent-cyan/40 hover:text-text-primary'
                    : 'border-border/50 bg-bg-primary/20 text-text-muted opacity-70 hover:opacity-100'
              }`}
            >
              {t(metric.labelKey)}
            </button>
          )
        })}
      </div>

      {/* Readout strip */}
      {inspected && (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border bg-bg-tertiary/35 px-3.5 py-2 text-xs">
          <div className="flex items-center gap-3">
            <span className="font-mono text-accent-cyan">{inspected.point.game_date}</span>
            <span className="font-mono text-sm font-semibold text-text-primary">
              {formatMetricValue(inspected.value, locale, {
                signed: metricConfig.signed,
                decimals: metricConfig.decimals,
              })}
              {metricConfig.perMonth && <span className="ml-0.5 text-[11px] text-text-muted">{t('insights.perMonth')}</span>}
            </span>
            {inspectedDelta !== null && (
              <span
                className={`font-mono text-xs ${
                  inspectedDelta > 0
                    ? 'text-accent-green'
                    : inspectedDelta < 0
                      ? 'text-accent-red'
                      : 'text-text-muted'
                }`}
              >
                ({inspectedDelta === 0
                  ? '±0'
                  : formatMetricValue(inspectedDelta, locale, {
                    signed: true,
                    decimals: metricConfig.decimals,
                  })})
              </span>
            )}
          </div>
          {timeline && (
            <span className="font-mono text-[11px] text-text-muted">
              {t('insights.telemetry.snapshotCount', { count: timeline.total_snapshots })}
            </span>
          )}
        </div>
      )}

      {/* SVG chart */}
      {chart ? (
        <div
          tabIndex={0}
          onKeyDown={handleChartKeyDown}
          aria-label={t('insights.telemetry.chartLabel', { metric: t(metricConfig.labelKey) })}
          className="rounded-md border border-border bg-bg-primary/60 p-3 outline-none focus:border-accent-cyan/60"
        >
          <svg
            viewBox={`0 0 ${width} ${height}`}
            role="img"
            aria-label={t('insights.telemetry.chartLabel', { metric: t(metricConfig.labelKey) })}
            className="h-auto w-full select-none"
          >
            {/* Horizontal grid lines & Y axis labels */}
            {chart.yTicks.map((tick, idx) => (
              <g key={idx}>
                <line
                  x1={padLeft}
                  y1={tick.y}
                  x2={width - padRight}
                  y2={tick.y}
                  stroke="rgb(var(--color-border) / 0.45)"
                  strokeWidth="1"
                />
                <text
                  x={padLeft - 8}
                  y={tick.y + 3.5}
                  textAnchor="end"
                  fill="rgb(var(--color-text-secondary))"
                  fontSize="10"
                  fontFamily="JetBrains Mono, monospace"
                >
                  {formatMetricValue(tick.val, locale, {
                    signed: metricConfig.signed,
                    decimals: metricConfig.decimals && Math.abs(tick.val) < 10 ? 1 : 0,
                    compact: true,
                  })}
                </text>
              </g>
            ))}

            {/* Zero reference line for signed metrics crossing 0 */}
            {chart.showZeroLine && (
              <line
                x1={padLeft}
                y1={chart.zeroY}
                x2={width - padRight}
                y2={chart.zeroY}
                stroke="rgb(var(--color-accent-yellow) / 0.65)"
                strokeDasharray="4 4"
                strokeWidth="1.25"
              />
            )}

            {/* Area fill */}
            {chart.areaPath && (
              <path
                d={chart.areaPath}
                fill="rgb(var(--color-accent-cyan) / 0.14)"
              />
            )}

            {/* Series line */}
            {chart.coords.length >= 2 && (
              <path
                d={chart.linePath}
                fill="none"
                stroke="rgb(var(--color-accent-cyan))"
                strokeWidth="2"
                strokeLinejoin="round"
                strokeLinecap="round"
              />
            )}

            {/* Milestone pins along bottom axis */}
            {chart.milestonePins.map(({ milestone, x }) => {
              const selected = milestone.id === displayMilestoneId
              return (
                <g
                  key={milestone.id}
                  className="cursor-pointer"
                  onMouseEnter={() => onHoverMilestone(milestone.id)}
                  onMouseLeave={() => onHoverMilestone(null)}
                  onClick={() => onTogglePinMilestone(milestone.id)}
                >
                  <line
                    x1={x}
                    y1={padTop}
                    x2={x}
                    y2={padTop + plotH}
                    stroke={selected ? 'rgb(var(--color-accent-yellow) / 0.7)' : 'rgb(var(--color-accent-yellow) / 0.22)'}
                    strokeDasharray="2 3"
                    strokeWidth={selected ? '1.5' : '1'}
                  />
                  <polygon
                    points={`${x},${padTop + plotH + 2} ${x + 4},${padTop + plotH + 6} ${x},${padTop + plotH + 10} ${x - 4},${padTop + plotH + 6}`}
                    fill="rgb(var(--color-accent-yellow))"
                  />
                </g>
              )
            })}

            {/* Interactive data points (pointer hover; keyboard scrubbing handled on chart container) */}
            {chart.coords.map((pt, idx) => {
              const isActive = idx === inspectedIndex
              const showDot = isActive || chart.coords.length <= 24
              return (
                <g key={pt.point.snapshot_id}>
                  {showDot && (
                    <circle
                      cx={pt.x}
                      cy={pt.y}
                      r={isActive ? 4.5 : 2.5}
                      fill={isActive ? 'rgb(var(--color-bg-primary))' : 'rgb(var(--color-accent-cyan))'}
                      stroke="rgb(var(--color-accent-cyan))"
                      strokeWidth={isActive ? 2 : 1}
                    />
                  )}
                  <circle
                    cx={pt.x}
                    cy={pt.y}
                    r={10}
                    fill="transparent"
                    className="cursor-pointer"
                    onMouseEnter={() => onActivePointChange(idx)}
                  />
                </g>
              )
            })}

            {/* X-axis boundary dates */}
            <text
              x={padLeft}
              y={height - 6}
              textAnchor="start"
              fill="rgb(var(--color-text-secondary))"
              fontSize="10"
              fontFamily="JetBrains Mono, monospace"
            >
              {chart.coords[0].point.game_date}
            </text>
            {chart.coords.length >= 2 && (
              <text
                x={width - padRight}
                y={height - 6}
                textAnchor="end"
                fill="rgb(var(--color-text-secondary))"
                fontSize="10"
                fontFamily="JetBrains Mono, monospace"
              >
                {chart.coords[chart.coords.length - 1].point.game_date}
              </text>
            )}
          </svg>
          {series.length === 1 && (
            <p className="mt-2 text-center text-xs text-text-secondary">
              {t('insights.telemetry.singlePointHelp')}
            </p>
          )}
        </div>
      ) : (
        <div className="rounded-md border border-border/60 bg-bg-primary/40 px-4 py-10 text-center text-xs text-text-secondary">
          {points.length === 0
            ? t('insights.telemetry.noSnapshots')
            : t('insights.telemetry.metricPending')}
        </div>
      )}

      {/* Selected milestone detail or milestone strip */}
      {milestones.length > 0 && (
        <section>
          <div className="mb-2 flex items-baseline justify-between gap-2">
            <h3 className="text-xs font-semibold uppercase tracking-wider text-text-secondary">
              {t('insights.telemetry.milestones')}
            </h3>
            {timeline?.milestones_truncated && timeline.total_milestones && (
              <span className="text-[11px] text-text-muted">
                {t('insights.telemetry.milestonesTruncated', {
                  shown: milestones.length,
                  total: timeline.total_milestones,
                })}
              </span>
            )}
          </div>
          {activeMilestone && (
            <div className="mb-2 rounded border border-accent-yellow/40 bg-accent-yellow/10 px-3 py-2 text-xs text-text-primary">
              <span className="mr-2 font-mono text-accent-yellow">{activeMilestone.game_date}</span>
              <span>{eventText(activeMilestone, i18n)}</span>
            </div>
          )}
          <div className="max-h-36 space-y-1 overflow-y-auto rounded-md border border-border bg-bg-primary/35 p-2.5 custom-scrollbar">
            {milestones.map(m => (
              <button
                key={m.id}
                type="button"
                onMouseEnter={() => onHoverMilestone(m.id)}
                onMouseLeave={() => onHoverMilestone(null)}
                onClick={() => onTogglePinMilestone(m.id)}
                className={`flex w-full items-baseline gap-2.5 rounded px-2 py-1 text-left text-xs transition-colors ${
                  m.id === displayMilestoneId
                    ? 'bg-accent-yellow/15 text-text-primary'
                    : 'text-text-secondary hover:bg-white/5 hover:text-text-primary'
                }`}
              >
                <span className="shrink-0 font-mono text-[11px] text-accent-yellow">◆ {m.game_date}</span>
                <span className="truncate">{eventText(m, i18n)}</span>
              </button>
            ))}
          </div>
        </section>
      )}
    </div>
  )
}
