const {
  getAdvisorProviderBaseUrl,
  isFixedPresetProvider,
  normalizeAdvisorProvider,
  resolveBoundCustomApiKey,
} = require('../advisorProviders')
const { normalizeModelRoutingMode } = require('../settingsStore')

function registerSettingsIpcHandlers({
  ipcMain,
  validateSender,
  dialog,
  getMainWindow,
  getSettings,
  getPreferences,
  saveSettings,
  getSettingsWithSecrets,
  onSettingsSaved,
  discoverAdvisorModels,
  testAdvisorModel,
  openRouterOAuth,
  translate,
}) {
  ipcMain.handle('load-settings', async (event) => {
    validateSender(event)
    return getSettings()
  })

  ipcMain.handle('load-preferences', (event) => {
    validateSender(event)
    return getPreferences()
  })

  ipcMain.handle('save-settings', async (event, settings) => {
    validateSender(event)
    const values = { ...settings }
    // Older renderers submitted every form field on provider switch. Ignore
    // hidden drafts here as well. Key-only patches handle explicit removal.
    const provider = settings.advisorProvider === undefined
      ? null : normalizeAdvisorProvider(settings.advisorProvider)
    if (provider) {
      const credentialFields = {
        googleApiKey: ['gemini'], openRouterApiKey: ['openrouter'],
        deepSeekApiKey: ['deepseek'], customProviderApiKey: ['custom', 'ollama', 'lm_studio'],
      }
      for (const [field, allowed] of Object.entries(credentialFields)) {
        const key = values[field]
        if (!allowed.includes(provider) || !key?.trim() || key.includes('...')) delete values[field]
        else values[field] = key.trim()
      }
    }
    const pendingCredential = !provider || provider === 'openrouter' ? values.openRouterCredentialId : null
    delete values.openRouterCredentialId
    if (pendingCredential) {
      values.openRouterApiKey = openRouterOAuth.getKey(pendingCredential)
    }
    await saveSettings(values)
    if (pendingCredential) openRouterOAuth.discard(pendingCredential)

    const fullSettings = await getSettingsWithSecrets()
    await onSettingsSaved(fullSettings, values)

    const saved = await getSettings()
    return { success: true, language: saved.language, resolvedLanguage: saved.resolvedLanguage }
  })

  ipcMain.handle('select-folder', async (event) => {
    validateSender(event)
    const result = await dialog.showOpenDialog(getMainWindow(), {
      properties: ['openDirectory'],
      title: translate('dialogs.selectSaveFolder'),
    })

    if (result.canceled || !result.filePaths.length) {
      return null
    }

    return result.filePaths[0]
  })

  const resolveKey = (payload, settings, provider, effectiveBaseUrl) => {
    if (provider === 'openrouter' && payload.credentialId) {
      return openRouterOAuth.getKey(payload.credentialId)
    }
    const submitted = payload.apiKey
    if (typeof submitted === 'string' && !submitted.includes('...')) return submitted.trim()
    if (provider === 'gemini') return settings.googleApiKey
    if (provider === 'openrouter') return settings.openRouterApiKey
    if (provider === 'deepseek') return settings.deepSeekApiKey
    if (['custom', 'ollama', 'lm_studio'].includes(provider)) {
      let targetBaseUrl = ''
      try {
        targetBaseUrl = getAdvisorProviderBaseUrl(provider, effectiveBaseUrl)
      } catch {
        targetBaseUrl = ''
      }
      return resolveBoundCustomApiKey({
        provider,
        targetBaseUrl,
        storedApiKey: settings.customProviderApiKey,
      })
    }
    return ''
  }

  for (const [channel, operation] of [
    ['advisor-provider:list-models', discoverAdvisorModels],
    ['advisor-provider:test-model', testAdvisorModel],
  ]) {
    ipcMain.handle(channel, async (event, payload = {}) => {
      validateSender(event)
      const settings = await getSettingsWithSecrets()
      const savedProvider = normalizeAdvisorProvider(settings.advisorProvider)
      const provider = normalizeAdvisorProvider(payload.provider || savedProvider)
      const effectiveBaseUrl = isFixedPresetProvider(provider)
        ? undefined
        : (payload.baseUrl !== undefined
          ? payload.baseUrl
          : (provider === savedProvider ? settings.advisorBaseUrl : undefined))
      const modelRoutingMode = provider === 'gemini'
        ? normalizeModelRoutingMode(payload.modelRoutingMode ?? settings.modelRoutingMode)
        : undefined
      try {
        return await operation({
          provider,
          baseUrl: effectiveBaseUrl,
          apiKey: resolveKey(payload, settings, provider, effectiveBaseUrl),
          model: payload.model,
          ...(modelRoutingMode ? { modelRoutingMode } : {}),
        })
      } catch {
        return { ok: false, errorCode: 'PROVIDER_AUTH_FAILED', error: 'Connect your provider again.' }
      }
    })
  }

  ipcMain.handle('advisor-provider:connect-openrouter', async event => {
    validateSender(event)
    return openRouterOAuth.connect()
  })
  ipcMain.handle('advisor-provider:cancel-openrouter', event => {
    validateSender(event)
    openRouterOAuth.cancel()
    return { ok: true }
  })
}

module.exports = { registerSettingsIpcHandlers }
