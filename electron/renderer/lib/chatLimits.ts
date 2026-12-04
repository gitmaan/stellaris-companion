// Matches the backend's cap on POST /api/chat `message` (FastAPI returns 422 above it).
export const CHAT_MESSAGE_MAX_LENGTH = 32000
