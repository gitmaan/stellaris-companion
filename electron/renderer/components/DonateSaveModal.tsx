import { useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import Modal from './Modal'
import { HUDButton } from './hud/HUDButton'
import { HUDCheckbox } from './hud/HUDForm'
import { HUDTextArea } from './hud/HUDInput'

interface Props {
  isOpen: boolean
  onClose: () => void
}

const PRIVACY_URL = 'https://galacticfilingcabinet.com/privacy#save-donations'

export default function DonateSaveModal({ isOpen, onClose }: Props) {
  const { t } = useTranslation()
  const [candidates, setCandidates] = useState<SaveDonationCandidates | null>(null)
  const [selected, setSelected] = useState<string[]>([])
  const [consent, setConsent] = useState(false)
  const [note, setNote] = useState('')
  const [busy, setBusy] = useState(false)
  const [loading, setLoading] = useState(false)
  const [status, setStatus] = useState('')
  const [progress, setProgress] = useState<number | null>(null)
  const [history, setHistory] = useState<SaveDonationRecord[]>([])
  const [revision, setRevision] = useState(0)
  const api = window.electronAPI?.saveDonations

  useEffect(() => {
    if (!isOpen) return
    let live = true
    setCandidates(null)
    setSelected([])
    setConsent(false)
    setNote('')
    setStatus('')
    setLoading(true)
    api?.candidates().then(result => {
      if (!live) return
      if (!result.ok) { setStatus(result.error); return }
      setCandidates(result.data)
      if (result.data.saves[0]) setSelected([result.data.saves[0].selectionId])
    }).catch(() => { if (live) setStatus(t('donate.failed')) })
      .finally(() => { if (live) setLoading(false) })
    return () => { live = false }
  }, [isOpen, api, t])

  useEffect(() => {
    if (!isOpen) return
    let live = true
    api?.list().then(result => { if (live && result.ok) setHistory([...result.data].reverse()) }).catch(() => {})
    return () => { live = false }
  }, [isOpen, api, revision])

  useEffect(() => api?.onProgress(event => setProgress(event.percent)), [api])

  const max = candidates?.maxSaves ?? 5
  const chosen = candidates?.saves.filter(save => selected.includes(save.selectionId)) ?? []
  const multiplayer = chosen.some(save => save.multiplayer)

  function toggle(id: string, checked: boolean) {
    setSelected(current => checked ? (current.length < max ? [...current, id] : current) : current.filter(value => value !== id))
  }

  // Each attempt uses up the listed selections, so fetch new ones before another.
  async function reloadCandidates(keep: SaveDonationCandidate[]) {
    const result = await api?.candidates()
    if (!result?.ok) { setCandidates(null); setSelected([]); return }
    setCandidates(result.data)
    setSelected(result.data.saves.filter(save => keep.some(old => old.filename === save.filename
      && old.modifiedAt === save.modifiedAt && old.sizeBytes === save.sizeBytes)).map(save => save.selectionId))
  }

  async function donate() {
    if (!api || !candidates) return
    setBusy(true)
    setProgress(null)
    setStatus('')
    try {
      const result = await api.donate({ selectionIds: selected, consent: true, consentVersion: candidates.consentVersion, note })
      if (!result.ok) { setStatus(result.error); await reloadCandidates(chosen); return }
      const sent = result.data.filter(outcome => outcome.ok).length
      const failed = result.data.find((outcome): outcome is { ok: false; id?: string; error: string } => !outcome.ok)
      setStatus(failed ? t('donate.partial', { sent, total: result.data.length, error: failed.error }) : t('donate.thanks'))
      if (!failed) { setCandidates(null); setSelected([]) }
      // Failed uploads have Retry below. Offer only the saves that were never prepared.
      else await reloadCandidates(chosen.filter(save => {
        const outcome = result.data[selected.indexOf(save.selectionId)]
        return outcome && !outcome.ok && !outcome.id
      }))
    } catch {
      setStatus(t('donate.failed'))
    } finally {
      setBusy(false)
      setConsent(false)
      setRevision(value => value + 1)
    }
  }

  async function retry(id: string) {
    if (!api) return
    setBusy(true)
    setProgress(null)
    try {
      const result = await api.retry(id)
      setStatus(result.ok ? t('donate.thanks') : result.error)
    } catch {
      setStatus(t('donate.failed'))
    } finally { setBusy(false); setRevision(value => value + 1) }
  }

  return (
    <Modal open={isOpen} onClose={busy ? undefined : onClose} labelledBy="donate-save-title" className="w-full max-w-lg p-6 overflow-y-auto custom-scrollbar">
      <div className="absolute top-0 left-0 w-4 h-4 border-l-2 border-t-2 border-accent-cyan/60" />
      <div className="absolute top-0 right-0 w-4 h-4 border-r-2 border-t-2 border-accent-cyan/60" />
      <div className="absolute bottom-0 left-0 w-4 h-4 border-l-2 border-b-2 border-accent-cyan/60" />
      <div className="absolute bottom-0 right-0 w-4 h-4 border-r-2 border-b-2 border-accent-cyan/60" />
      <h2 id="donate-save-title" className="text-lg font-semibold text-text-primary uppercase tracking-wider mb-3 flex items-center gap-2">
        <span className="text-accent-cyan">◈</span>
        {t('donate.title')}
      </h2>
      <div className="space-y-4">
        <p className="text-sm text-text-secondary">{t('donate.intro')}</p>

        {loading && <p role="status" className="text-xs text-text-secondary">{t('donate.loading')}</p>}

        {candidates && candidates.saves.length === 0 && <p className="text-xs text-text-secondary">{t('donate.none')}</p>}

        {candidates && candidates.saves.length > 0 && <fieldset disabled={busy} className="space-y-2">
          <legend className="font-display text-[10px] tracking-widest text-text-secondary uppercase pl-1 mb-1">{t('donate.choose', { count: max })}</legend>
          <div className="max-h-52 overflow-y-auto custom-scrollbar space-y-2 pr-1">
            {candidates.saves.map(save => <HUDCheckbox
              key={save.selectionId}
              checked={selected.includes(save.selectionId)}
              disabled={!selected.includes(save.selectionId) && selected.length >= max}
              onChange={event => toggle(save.selectionId, event.target.checked)}
              label={t('donate.saveLabel', { empire: save.empireName || t('report.saves.unknownEmpire'), date: save.gameDate, version: save.gameVersion, size: (save.sizeBytes / 1048576).toFixed(1) }) + (save.multiplayer ? ` · ${t('donate.multiplayerTag')}` : '')}
            />)}
          </div>
        </fieldset>}

        {chosen.length > 0 && <>
          {multiplayer && <p role="alert" className="text-xs text-accent-orange border border-accent-orange/40 rounded-sm p-2">{t('donate.multiplayerWarning')}</p>}
          <div className="flex flex-col gap-1.5">
            <label htmlFor="donate-save-note" className="font-display text-[10px] tracking-widest text-text-secondary uppercase pl-1">{t('donate.noteLabel')}</label>
            <HUDTextArea id="donate-save-note" disabled={busy} value={note} maxLength={500} rows={2} onChange={event => setNote(event.target.value)} placeholder={t('donate.notePlaceholder')} />
          </div>
          <p className="text-xs text-text-secondary">{t('donate.terms')}</p>
          <a className="text-accent-cyan underline text-xs" href={PRIVACY_URL} onClick={event => { event.preventDefault(); void window.electronAPI?.openExternal(PRIVACY_URL) }}>{t('donate.policy')}</a>
          <HUDCheckbox disabled={busy} label={t('donate.consent')} checked={consent} onChange={event => setConsent(event.target.checked)} />
        </>}

        {busy && progress !== null && <div role="status" className="text-xs text-text-secondary">
          <p>{t('donate.progress', { percent: progress })}</p>
          <progress className="w-full" max={100} value={progress} aria-label={t('donate.progressLabel')} />
        </div>}

        {status && <div role="status" className="p-3 bg-black/20 border border-white/10 rounded-sm text-xs text-text-secondary font-mono break-words">{status}</div>}

        <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
          <HUDButton variant="primary" className="w-full" disabled={busy || !consent || chosen.length === 0} onClick={() => void donate()}>
            {busy ? t('donate.sending') : t('donate.submit')}
          </HUDButton>
          <HUDButton variant="ghost" className="w-full" disabled={busy} onClick={onClose}>{t('donate.close')}</HUDButton>
        </div>

        {history.length > 0 && <div className="space-y-2 border-t border-white/10 pt-3">
          <p className="text-xs text-text-secondary">{t('donate.history')}</p>
          {history.slice(0, 10).map(record => <div key={record.id} className="flex items-center justify-between gap-2">
            <p className="text-xs text-text-primary break-words min-w-0">
              {t('donate.historyItem', { empire: record.empireName || t('report.saves.unknownEmpire'), date: record.gameDate, status: t(`donate.status.${record.status}`) })}
              <span className="block text-text-secondary break-all">{t('donate.reference', { id: record.id })}</span>
            </p>
            {record.status === 'failed' && <HUDButton variant="secondary" disabled={busy} onClick={() => void retry(record.id)}>{t('donate.retry')}</HUDButton>}
          </div>)}
        </div>}
      </div>
    </Modal>
  )
}
