function assertValidChapterNumber(chapterNumber) {
  if (!Number.isInteger(chapterNumber) || chapterNumber < 1) {
    throw new Error('Invalid chapter_number: expected a positive integer')
  }
  return chapterNumber
}

function normalizeSaveId(rawSaveId) {
  return typeof rawSaveId === 'string' ? rawSaveId.trim() : ''
}

const LLM_REQUEST_TIMEOUT_MS = 390_000
const CHRONICLE_REQUEST_TIMEOUT_MS = 1_200_000
const DIAGNOSTICS_REQUEST_TIMEOUT_MS = 60_000

function registerBackendIpcHandlers({
  ipcMain,
  validateSender,
  callBackendApiEnvelope,
  getResolvedLanguage,
  restartBackend,
}) {
  const withLanguage = (body = {}) => ({
    ...body,
    language: typeof getResolvedLanguage === 'function' ? getResolvedLanguage() : 'en',
  })

  const safeHandle = (channel, handler) => {
    ipcMain.handle(channel, async (event, ...args) => {
      try {
        validateSender(event)
      } catch (error) {
        return {
          ok: false,
          error: error instanceof Error ? error.message : 'IPC error',
          code: 'IPC_SENDER_INVALID',
        }
      }
      try {
        return await handler(...args)
      } catch (error) {
        return {
          ok: false,
          error: error instanceof Error ? error.message : 'IPC handler error',
          code: 'IPC_HANDLER_ERROR',
        }
      }
    })
  }

  safeHandle('backend:health', async () => {
    return await callBackendApiEnvelope('/api/health')
  })

  safeHandle('backend:diagnostics', async () => {
    return await callBackendApiEnvelope('/api/diagnostics', {
      timeoutMs: DIAGNOSTICS_REQUEST_TIMEOUT_MS,
    })
  })

  safeHandle('backend:chat', async ({ message, session_key, model, model_routing_mode, conversation_id, save_id, request_id } = {}) => {
    return await callBackendApiEnvelope('/api/chat', {
      method: 'POST',
      timeoutMs: LLM_REQUEST_TIMEOUT_MS,
      body: JSON.stringify(withLanguage({
        message,
        session_key,
        conversation_id,
        save_id,
        request_id,
        model: model || null,
        model_routing_mode: model_routing_mode || null,
      })),
    })
  })

  safeHandle('backend:restart', async () => {
    if (typeof restartBackend !== 'function') {
      return { ok: false, error: 'Backend restart is unavailable', code: 'RESTART_UNAVAILABLE' }
    }
    await restartBackend()
    return { ok: true, data: { restarted: true } }
  })

  safeHandle('backend:sessions', async () => {
    return await callBackendApiEnvelope('/api/sessions')
  })

  safeHandle('backend:retry-ingestion', async () => {
    return await callBackendApiEnvelope('/api/ingestion/retry', {
      method: 'POST',
    })
  })

  safeHandle('backend:playthroughs', async ({ include_trashed } = {}) => {
    const language = typeof getResolvedLanguage === 'function' ? getResolvedLanguage() : 'en'
    const query = new URLSearchParams({
      language,
      include_trashed: include_trashed === false ? 'false' : 'true',
    })
    return await callBackendApiEnvelope(`/api/playthroughs?${query.toString()}`)
  })

  safeHandle('backend:conversations', async ({ save_id } = {}) => {
    return await callBackendApiEnvelope(`/api/playthroughs/${encodeURIComponent(save_id)}/conversations`)
  })

  safeHandle('backend:story', async ({ save_id } = {}) => {
    const query = new URLSearchParams(withLanguage())
    return await callBackendApiEnvelope(`/api/playthroughs/${encodeURIComponent(save_id)}/story?${query}`)
  })

  safeHandle('backend:set-story', async ({ save_id, predecessor_save_id, expected_revision } = {}) => {
    return await callBackendApiEnvelope(`/api/playthroughs/${encodeURIComponent(save_id)}/story`, {
      method: 'POST', body: JSON.stringify(withLanguage({ predecessor_save_id, expected_revision })),
    })
  })

  safeHandle('backend:create-conversation', async ({ save_id } = {}) => {
    return await callBackendApiEnvelope(`/api/playthroughs/${encodeURIComponent(save_id)}/conversations`, { method: 'POST', body: '{}' })
  })

  safeHandle('backend:conversation', async ({ save_id, conversation_id, before_turn_id } = {}) => {
    const query = new URLSearchParams({ limit: '150' })
    if (before_turn_id) query.set('before_turn_id', before_turn_id)
    return await callBackendApiEnvelope(`/api/playthroughs/${encodeURIComponent(save_id)}/conversations/${encodeURIComponent(conversation_id)}?${query}`)
  })

  safeHandle('backend:edit-chapter', async ({ save_id, chapter_number, expected_revision, title, narrative } = {}) => {
    const validChapter = assertValidChapterNumber(chapter_number)
    return await callBackendApiEnvelope(`/api/playthroughs/${encodeURIComponent(save_id)}/chronicle/chapters/${validChapter}`, {
      method: 'PUT', body: JSON.stringify(withLanguage({ expected_revision, title, narrative })),
    })
  })

  safeHandle('backend:undo-chapter', async ({ save_id, chapter_number, expected_revision } = {}) => {
    const validChapter = assertValidChapterNumber(chapter_number)
    return await callBackendApiEnvelope(`/api/playthroughs/${encodeURIComponent(save_id)}/chronicle/chapters/${validChapter}/undo`, {
      method: 'POST', body: JSON.stringify(withLanguage({ expected_revision })),
    })
  })

  safeHandle('backend:cached-chronicle', async ({ save_id } = {}) => {
    const language = typeof getResolvedLanguage === 'function' ? getResolvedLanguage() : 'en'
    const query = new URLSearchParams({ language })
    return await callBackendApiEnvelope(`/api/playthroughs/${encodeURIComponent(save_id)}/chronicle?${query.toString()}`)
  })

  safeHandle('backend:set-playthrough-label', async ({ save_id, display_label } = {}) => {
    return await callBackendApiEnvelope(`/api/playthroughs/${encodeURIComponent(save_id)}/label`, {
      method: 'POST',
      body: JSON.stringify({ display_label }),
    })
  })

  safeHandle('backend:trash-playthrough', async ({ save_id } = {}) => {
    return await callBackendApiEnvelope(`/api/playthroughs/${encodeURIComponent(save_id)}/trash`, {
      method: 'POST',
    })
  })

  safeHandle('backend:restore-playthrough', async ({ save_id } = {}) => {
    return await callBackendApiEnvelope(`/api/playthroughs/${encodeURIComponent(save_id)}/restore`, {
      method: 'POST',
    })
  })

  safeHandle('backend:reset-chronicle', async ({ save_id, expected_revision } = {}) => {
    return await callBackendApiEnvelope(`/api/playthroughs/${encodeURIComponent(save_id)}/reset-chronicle`, {
      method: 'POST',
      body: JSON.stringify(withLanguage({ confirm: true, expected_revision })),
    })
  })

  safeHandle('backend:undo-chronicle-reset', async ({ save_id } = {}) => {
    return await callBackendApiEnvelope(`/api/playthroughs/${encodeURIComponent(save_id)}/undo-reset`, {
      method: 'POST',
      body: JSON.stringify(withLanguage()),
    })
  })

  safeHandle('backend:delete-playthrough', async ({ save_id } = {}) => {
    return await callBackendApiEnvelope(`/api/playthroughs/${encodeURIComponent(save_id)}?confirm=true`, {
      method: 'DELETE',
    })
  })

  safeHandle('backend:history-storage', async () => {
    return await callBackendApiEnvelope('/api/history/storage')
  })

  safeHandle('backend:session-events', async ({ session_id, limit } = {}) => {
    const hasValidSessionId = (typeof session_id === 'string' && session_id.trim().length > 0)
      || Number.isInteger(session_id)
    if (!hasValidSessionId) {
      throw new Error('Invalid session_id')
    }
    const query = new URLSearchParams()
    if (limit !== undefined && limit !== null && limit !== '') {
      const parsedLimit = Number(limit)
      if (!Number.isInteger(parsedLimit) || parsedLimit < 1) {
        throw new Error('Invalid limit: expected a positive integer')
      }
      query.set('limit', String(parsedLimit))
    }
    const qs = query.toString()
    const url = `/api/sessions/${encodeURIComponent(String(session_id))}/events${qs ? `?${qs}` : ''}`
    return await callBackendApiEnvelope(url)
  })

  safeHandle('backend:recap', async ({ session_id, style, model_routing_mode } = {}) => {
    return await callBackendApiEnvelope('/api/recap', {
      method: 'POST',
      timeoutMs: LLM_REQUEST_TIMEOUT_MS,
      body: JSON.stringify(withLanguage({
        session_id,
        style: style || 'summary',
        model_routing_mode: model_routing_mode || null,
      })),
    })
  })

  safeHandle('backend:chronicle', async ({ session_id, force_refresh, chapter_only, refresh_mode, model_routing_mode } = {}) => {
    return await callBackendApiEnvelope('/api/chronicle', {
      method: 'POST',
      timeoutMs: CHRONICLE_REQUEST_TIMEOUT_MS,
      body: JSON.stringify(withLanguage({
        session_id,
        force_refresh: force_refresh || false,
        chapter_only: chapter_only || false,
        refresh_mode: refresh_mode || 'balanced',
        model_routing_mode: model_routing_mode || null,
      })),
    })
  })

  safeHandle('backend:regenerate-chapter', async ({ session_id, chapter_number, confirm, regeneration_instructions, model_routing_mode, expected_revision } = {}) => {
    const validChapter = assertValidChapterNumber(chapter_number)
    return await callBackendApiEnvelope('/api/chronicle/regenerate-chapter', {
      method: 'POST',
      timeoutMs: LLM_REQUEST_TIMEOUT_MS,
      body: JSON.stringify(withLanguage({
        session_id,
        chapter_number: validChapter,
        expected_revision,
        confirm: confirm || false,
        regeneration_instructions: regeneration_instructions || null,
        model_routing_mode: model_routing_mode || null,
      })),
    })
  })

  safeHandle('backend:end-session', async () => {
    return await callBackendApiEnvelope('/api/end-session', {
      method: 'POST',
    })
  })

  safeHandle('backend:get-chronicle-custom', async (payload) => {
    let rawSaveId
    if (typeof payload === 'string') {
      rawSaveId = payload
    } else if (payload && typeof payload === 'object') {
      rawSaveId = payload.save_id !== undefined ? payload.save_id : payload.saveId
    }
    const saveId = normalizeSaveId(rawSaveId)
    const endpoint = saveId
      ? `/api/chronicle-custom-instructions?save_id=${encodeURIComponent(saveId)}`
      : '/api/chronicle-custom-instructions'
    return await callBackendApiEnvelope(endpoint)
  })

  safeHandle('backend:set-chronicle-custom', async (payload, maybeSaveId) => {
    let customInstructions
    let rawSaveId
    if (typeof payload === 'string') {
      customInstructions = payload
      rawSaveId = maybeSaveId
    } else if (payload && typeof payload === 'object') {
      customInstructions = payload.custom_instructions !== undefined
        ? payload.custom_instructions
        : payload.customInstructions
      rawSaveId = payload.save_id !== undefined ? payload.save_id : payload.saveId
    }
    const saveId = normalizeSaveId(rawSaveId)
    return await callBackendApiEnvelope('/api/chronicle-custom-instructions', {
      method: 'POST',
      body: JSON.stringify({
        custom_instructions: customInstructions,
        ...(saveId ? { save_id: saveId } : {}),
      }),
    })
  })

  safeHandle('backend:get-session-advisor-custom', async () => {
    return await callBackendApiEnvelope('/api/session-advisor-custom')
  })

  safeHandle('backend:set-session-advisor-custom', async (payload, maybeSaveId) => {
    let customInstructions
    let rawSaveId
    if (typeof payload === 'string') {
      customInstructions = payload
      rawSaveId = maybeSaveId
    } else if (payload && typeof payload === 'object') {
      customInstructions = payload.custom_instructions !== undefined
        ? payload.custom_instructions
        : payload.customInstructions
      rawSaveId = payload.save_id !== undefined ? payload.save_id : payload.saveId
    }
    const saveId = normalizeSaveId(rawSaveId)
    return await callBackendApiEnvelope('/api/session-advisor-custom', {
      method: 'POST',
      body: JSON.stringify({
        custom_instructions: customInstructions,
        ...(saveId ? { save_id: saveId } : {}),
      }),
    })
  })
}

module.exports = {
  registerBackendIpcHandlers,
}
