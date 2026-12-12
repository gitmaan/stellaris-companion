import type { TFunction } from 'i18next'

export function getAdvisorProviderName(provider: string | null, t: TFunction): string {
  switch (provider) {
    case 'chatgpt':
      return 'ChatGPT'
    case 'ollama':
      return 'Ollama'
    case 'lm_studio':
      return 'LM Studio'
    case 'openrouter':
      return 'OpenRouter'
    case 'deepseek':
      return 'DeepSeek'
    case 'custom':
      return String(t('chat.providers.custom'))
    default:
      return 'Gemini'
  }
}
