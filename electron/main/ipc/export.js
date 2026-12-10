const path = require('path')
const fs = require('fs')

function sanitizeExportFilename(rawFilename, fallbackFilename, extension) {
  const expectedSuffix = `.${extension}`
  if (typeof rawFilename !== 'string') {
    return fallbackFilename
  }
  const base = path
    .basename(rawFilename.replace(/\\/g, '/'))
    .replace(/[\x00-\x1f<>:"/\\|?*]/g, '_')
    .trim()
  if (!base || base === '.' || base === '..') {
    return fallbackFilename
  }
  return base.toLowerCase().endsWith(expectedSuffix) ? base : `${base}${expectedSuffix}`
}

function registerExportIpcHandlers({
  ipcMain,
  validateSender,
  dialog,
  getMainWindow,
  app,
  shell,
  callBackendApiEnvelope,
  translate,
}) {
  ipcMain.handle('export-chronicle', async (event, payload = {}) => {
    validateSender(event)

    const { content, html, defaultFilename, format } = payload || {}
    const normalizedFormat = format === 'markdown' ? 'markdown' : 'html'
    const text = typeof content === 'string' ? content : html
    if (typeof text !== 'string') {
      return { success: false, error: 'Missing export content' }
    }

    const documentsDir = app.getPath('documents')
    const ext = normalizedFormat === 'markdown' ? 'md' : 'html'
    const fallbackFilename = normalizedFormat === 'markdown' ? 'Chronicle.md' : 'Chronicle.html'
    const safeFilename = sanitizeExportFilename(defaultFilename, fallbackFilename, ext)
    const defaultPath = path.join(documentsDir, safeFilename)
    const filter = normalizedFormat === 'markdown'
      ? { name: translate('dialogs.markdownFile'), extensions: ['md'] }
      : { name: translate('dialogs.htmlFile'), extensions: ['html'] }

    const result = await dialog.showSaveDialog(getMainWindow(), {
      defaultPath,
      title: translate('dialogs.exportChronicle'),
      filters: [filter],
    })

    if (result.canceled || !result.filePath) {
      return null
    }

    try {
      await fs.promises.writeFile(result.filePath, text, 'utf-8')
      return { success: true, filePath: result.filePath }
    } catch (err) {
      return { success: false, error: err instanceof Error ? err.message : 'Failed to write file' }
    }
  })

  ipcMain.handle('history:reveal-data', async (event) => {
    validateSender(event)
    const dbPath = path.join(app.getPath('userData'), 'stellaris_history.db')
    shell.showItemInFolder(dbPath)
    return { success: true, path: dbPath }
  })

  ipcMain.handle('history:backup', async (event) => {
    validateSender(event)
    const defaultPath = path.join(
      app.getPath('documents'),
      `${translate('dialogs.historyBackup')} ${new Date().toISOString().slice(0, 10)}.db`,
    )
    const result = await dialog.showSaveDialog(getMainWindow(), {
      defaultPath,
      title: translate('dialogs.backupHistory'),
      filters: [{ name: translate('dialogs.sqliteFile'), extensions: ['db'] }],
    })
    if (result.canceled || !result.filePath) return null
    return await callBackendApiEnvelope('/api/history/backup', {
      method: 'POST',
      timeoutMs: 120_000,
      body: JSON.stringify({ destination: result.filePath }),
    })
  })
}

module.exports = {
  registerExportIpcHandlers,
}
