import { useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { HUDButton } from '../hud/HUDButton'
import { HUDInput } from '../hud/HUDInput'
import { HUDSelect } from '../hud/HUDForm'
import { PreferenceFeedback } from './PreferenceFeedback'

type Action = 'toggle' | 'ask'
type Shortcut = { accelerator: string; registered: boolean; errorCode: string | null }

const errors: Record<string, string> = {
  MODIFIER_REQUIRED: 'settings.window.hotkeyModifierRequired',
  RESERVED_SHORTCUT: 'settings.window.hotkeyReserved',
  SHORTCUT_IN_USE: 'settings.window.hotkeyInUse',
  INVALID_ACCELERATOR: 'settings.window.hotkeyInvalid',
}

function presets(action: Action) {
  const key = action === 'ask' ? 'A' : 'S'
  // Ctrl + Alt can be AltGr on Windows. Keep it out of the suggested bindings.
  const windows = window.electronAPI?.getPlatformInfo().platform === 'win32'
  return [
    { value: `CommandOrControl+Shift+${key}`, label: `Ctrl/Cmd + Shift + ${key}` },
    { value: `Alt+Shift+${key}`, label: `Alt + Shift + ${key}` },
    ...(windows ? [] : [{ value: `CommandOrControl+Alt+${key}`, label: `Ctrl/Cmd + Alt + ${key}` }]),
  ]
}

export function AskDestination() {
  const { t } = useTranslation()
  const [enabled, setEnabled] = useState<boolean | null>(null)
  const [saving, setSaving] = useState(false)
  useEffect(() => {
    void window.electronAPI?.compact.preference().then(setEnabled)
  }, [])
  const change = async (value: string) => {
    if (!window.electronAPI) return
    setSaving(true)
    try {
      setEnabled(await window.electronAPI.compact.preference(value === 'compact'))
    } finally {
      setSaving(false)
    }
  }
  return (
    <div className="space-y-2 pt-1">
      <HUDSelect label={t('window.askOpens')} value={enabled ? 'compact' : 'full'}
        disabled={enabled === null || saving}
        onChange={event => void change(event.target.value)}
        options={[
          { value: 'full', label: t('window.full') },
          { value: 'compact', label: t('window.compact') },
        ]} />
      <button type="button" className="text-sm text-accent-cyan hover:underline"
        onClick={() => void window.electronAPI?.compact.preview()}>{t('window.preview')}</button>
    </div>
  )
}

export function GlobalShortcutControl({ action }: { action: Action }) {
  const { t } = useTranslation()
  const [status, setStatus] = useState<Shortcut | null>(null)
  const [custom, setCustom] = useState<string | null>(null)
  const [saving, setSaving] = useState(false)
  const [saved, setSaved] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const label = t(action === 'ask' ? 'settings.window.askShortcut' : 'settings.window.globalHotkey')
  const options = [{ value: '', label: t('settings.window.hotkeyOff') }, ...presets(action)]

  useEffect(() => {
    let active = true
    void window.electronAPI?.windowControls.getHotkeyStatus(action).then(current => {
      if (!active) return
      setStatus(current)
      setError(current.errorCode)
      if (current.accelerator && !presets(action).some(item => item.value === current.accelerator)) {
        setCustom(current.accelerator)
      }
    }).catch(() => { if (active) setError('REGISTRATION_FAILED') })
    return () => { active = false }
  }, [action])

  async function apply(value: string) {
    const controls = window.electronAPI?.windowControls
    if (!controls || saving) return
    setSaving(true)
    setSaved(false)
    setError(null)
    try {
      const result = action === 'ask'
        ? await controls.setAskAdvisorHotkey(value)
        : await controls.setToggleHotkey(value)
      setStatus(result)
      if (!result.ok) {
        setError(result.errorCode || 'REGISTRATION_FAILED')
        return
      }
      setCustom(options.some(item => item.value === result.accelerator) ? null : result.accelerator)
      setSaved(true)
    } catch {
      setError('REGISTRATION_FAILED')
    } finally {
      setSaving(false)
    }
  }

  return (
    <div className="space-y-2 border-t border-white/10 pt-4" data-shortcut={action}>
      <HUDSelect
        label={label}
        value={custom === null ? status?.accelerator || '' : 'custom'}
        disabled={saving || !status}
        onChange={event => {
          const next = event.target.value
          if (next !== 'custom') return void apply(next)
          setCustom(status?.accelerator || '')
          setError(null)
          setSaved(false)
        }}
        options={[...options, { value: 'custom', label: t('settings.window.hotkeyCustom') }]}
      />
      {custom !== null && (
        <div className="flex flex-wrap items-end gap-2">
          <div className="min-w-0 flex-1 basis-32">
            <HUDInput
              label={t('settings.window.hotkeyCustomLabel')}
              value={custom}
              disabled={saving}
              onChange={event => { setCustom(event.target.value); setError(null); setSaved(false) }}
              placeholder="Alt+F9"
            />
          </div>
          <HUDButton type="button" variant="secondary" disabled={saving} onClick={() => void apply(custom)}>
            {t('common.apply')}
          </HUDButton>
        </div>
      )}
      <div className="flex items-start justify-between gap-2">
        <p className="text-xs text-text-secondary">
          {t(action === 'ask' ? 'settings.window.askHelp' : 'settings.window.globalHotkeyHelp')}
        </p>
        <PreferenceFeedback saving={saving} saved={saved} />
      </div>
      {status?.registered && status.accelerator && (
        <p className="break-all font-mono text-[11px] text-accent-green">
          {t('settings.window.hotkeyActive', { shortcut: status.accelerator })}
        </p>
      )}
      {error && <p role="alert" className="border-l-2 border-accent-red pl-2 text-xs text-accent-red">
        {t(errors[error] || 'settings.window.hotkeyConflict')}
      </p>}
    </div>
  )
}
