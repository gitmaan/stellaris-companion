import chatgpt from '../assets/chatgpt-logo-white.svg'
import claude from '../assets/providers/claude-color.svg'
import cursor from '../assets/providers/cursor.svg'
import deepseek from '../assets/providers/deepseek-color.svg'
import gemini from '../assets/providers/gemini-color.svg'
import lmStudio from '../assets/providers/lmstudio.svg'
import ollama from '../assets/providers/ollama.svg'
import openrouter from '../assets/providers/openrouter.svg'

// Local images only. The adjacent provider label supplies the accessible name.
const logos = { chatgpt, claude, cursor, deepseek, gemini, lm_studio: lmStudio, ollama, openrouter }

export function hasProviderLogo(provider: string): provider is keyof typeof logos {
  return Object.prototype.hasOwnProperty.call(logos, provider)
}

export function ProviderLogo({ provider, className = 'h-6 w-6' }: {
  provider: keyof typeof logos
  className?: string
}) {
  const mono = provider === 'ollama' || provider === 'lm_studio' || provider === 'cursor'
  return <img src={logos[provider]} alt="" className={`shrink-0 object-contain ${className} ${mono ? 'invert' : ''}`} />
}
