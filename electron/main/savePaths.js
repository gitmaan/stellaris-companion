const fs = require('fs')
const path = require('path')

const STELLARIS_STEAM_APP_ID = '281990'
const PARADOX_DIR = 'Paradox Interactive'
const SAVE_FOLDER = 'save games'
const FLATPAK_STEAM_SEGMENTS = ['.var', 'app', 'com.valvesoftware.Steam']
const PROTON_SAVE_SEGMENTS = [
  'steamapps',
  'compatdata',
  STELLARIS_STEAM_APP_ID,
  'pfx',
  'drive_c',
  'users',
  'steamuser',
  'Documents',
  PARADOX_DIR,
  'Stellaris',
  SAVE_FOLDER,
]

function distinct(items) {
  return Array.from(new Set(items.filter(Boolean)))
}

function parseSteamLibraryFolders(vdfText) {
  if (typeof vdfText !== 'string' || !vdfText) return []
  const matches = []
  const pattern = /"path"\s+"((?:[^"\\]|\\.)*)"/g
  let match
  while ((match = pattern.exec(vdfText)) !== null) {
    const rawPath = match[1].replace(/\\\\/g, '\\').replace(/\\"/g, '"').trim()
    if (rawPath) matches.push(rawPath)
  }
  return distinct(matches)
}

function resolveXdgDataHome(homedir, env) {
  const raw = typeof env?.XDG_DATA_HOME === 'string' ? env.XDG_DATA_HOME.trim() : ''
  if (!raw) return ''
  if (raw === '~') return homedir
  if (raw.startsWith('~/')) return path.join(homedir, raw.slice(2))
  return raw
}

function getLinuxSteamRoots(homedir, env = process.env) {
  const flatpakRoot = path.join(homedir, ...FLATPAK_STEAM_SEGMENTS)
  const xdgDataHome = resolveXdgDataHome(homedir, env)

  return distinct([
    path.join(homedir, '.steam', 'steam'),
    xdgDataHome ? path.join(xdgDataHome, 'Steam') : null,
    path.join(homedir, '.local', 'share', 'Steam'),
    path.join(flatpakRoot, 'data', 'Steam'),
    path.join(flatpakRoot, '.local', 'share', 'Steam'),
    path.join(homedir, 'snap', 'steam', 'common', '.local', 'share', 'Steam'),
  ])
}

function getLinuxSteamLibraries(homedir, { env = process.env, fsImpl = fs } = {}) {
  const libraries = []
  for (const root of getLinuxSteamRoots(homedir, env)) {
    libraries.push(root)
    const vdfPath = path.join(root, 'steamapps', 'libraryfolders.vdf')
    try {
      const content = fsImpl.readFileSync(vdfPath, 'utf8')
      libraries.push(...parseSteamLibraryFolders(content))
    } catch {
      // libraryfolders.vdf may not exist for unused Steam roots
    }
  }
  return distinct(libraries)
}

function getLinuxSaveDirCandidates(homedir, { env = process.env, fsImpl = fs } = {}) {
  const xdgDataHome = resolveXdgDataHome(homedir, env)
  const nativeShare = path.join(homedir, '.local', 'share', PARADOX_DIR)
  const flatpakRoot = path.join(homedir, ...FLATPAK_STEAM_SEGMENTS)

  const candidates = []
  if (xdgDataHome) {
    const xdgParadox = path.join(xdgDataHome, PARADOX_DIR)
    candidates.push(
      path.join(xdgParadox, 'Stellaris', SAVE_FOLDER),
      path.join(xdgParadox, 'Stellaris Plaza', SAVE_FOLDER),
    )
  }

  candidates.push(
    path.join(nativeShare, 'Stellaris', SAVE_FOLDER),
    path.join(nativeShare, 'Stellaris Plaza', SAVE_FOLDER),
    path.join(flatpakRoot, 'data', PARADOX_DIR, 'Stellaris', SAVE_FOLDER),
    path.join(flatpakRoot, '.local', 'share', PARADOX_DIR, 'Stellaris', SAVE_FOLDER),
    path.join(homedir, 'snap', 'steam', 'common', '.local', 'share', PARADOX_DIR, 'Stellaris', SAVE_FOLDER),
  )

  for (const library of getLinuxSteamLibraries(homedir, { env, fsImpl })) {
    candidates.push(path.join(library, ...PROTON_SAVE_SEGMENTS))
  }

  return distinct(candidates)
}

function getSaveDirCandidates({
  platform = process.platform,
  homedir,
  documentsDir = '',
  env = process.env,
  fsImpl = fs,
} = {}) {
  if (platform === 'linux') {
    return getLinuxSaveDirCandidates(homedir, { env, fsImpl })
  }

  const pathApi = platform === 'win32' ? path.win32 : path.posix
  const usualDocs = pathApi.join(homedir, 'Documents')
  const documentsDirs = distinct([documentsDir, usualDocs])
  const launchers = platform === 'win32'
    ? ['Stellaris', 'Stellaris Plaza', 'Stellaris GamePass']
    : ['Stellaris', 'Stellaris Plaza']

  const candidates = []
  for (const docsBase of documentsDirs) {
    const paradox = pathApi.join(docsBase, PARADOX_DIR)
    for (const launcher of launchers) {
      candidates.push(pathApi.join(paradox, launcher, SAVE_FOLDER))
    }
  }
  return distinct(candidates)
}

function directoryHasSaveFilesSync(dir, fsImpl = fs, maxDepth = 3) {
  const visited = new Set()

  const walk = (current, depth) => {
    let canonical = current
    try {
      canonical = fsImpl.realpathSync(current)
    } catch {
      // Fall back to original path when realpath is unavailable
    }
    if (visited.has(canonical)) return false
    visited.add(canonical)

    let entries
    try {
      entries = fsImpl.readdirSync(current, { withFileTypes: true })
    } catch {
      return false
    }

    const subdirs = []
    for (const entry of entries) {
      const name = typeof entry === 'string' ? entry : entry.name
      const fullPath = path.join(current, name)
      const isDir = typeof entry === 'string'
        ? (() => { try { return fsImpl.statSync(fullPath).isDirectory() } catch { return false } })()
        : entry.isDirectory()
      if (isDir) {
        if (depth < maxDepth) subdirs.push(fullPath)
        continue
      }
      if (name.toLowerCase().endsWith('.sav')) {
        return true
      }
    }

    for (const subdir of subdirs) {
      if (walk(subdir, depth + 1)) return true
    }
    return false
  }

  return walk(dir, 0)
}

function selectDefaultSaveDir(candidates, { fsImpl = fs } = {}) {
  let firstReadableDir = ''
  for (const dir of candidates) {
    try {
      fsImpl.accessSync(dir, fsImpl.constants.R_OK)
      const stat = fsImpl.statSync(dir)
      if (!stat.isDirectory()) continue
    } catch {
      continue
    }
    if (!firstReadableDir) firstReadableDir = dir
    if (directoryHasSaveFilesSync(dir, fsImpl)) {
      return dir
    }
  }
  return firstReadableDir
}

module.exports = {
  directoryHasSaveFilesSync,
  getLinuxSaveDirCandidates,
  getLinuxSteamLibraries,
  getSaveDirCandidates,
  parseSteamLibraryFolders,
  selectDefaultSaveDir,
}
