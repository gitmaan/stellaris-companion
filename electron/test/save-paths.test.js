const assert = require('node:assert/strict')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const test = require('node:test')

const {
  getLinuxSaveDirCandidates,
  getSaveDirCandidates,
  parseSteamLibraryFolders,
  selectDefaultSaveDir,
} = require('../main/savePaths')

const protonSuffix = path.join(
  'steamapps',
  'compatdata',
  '281990',
  'pfx',
  'drive_c',
  'users',
  'steamuser',
  'Documents',
  'Paradox Interactive',
  'Stellaris',
  'save games',
)

test('includes native, Flatpak, Snap, and common Proton save locations on Linux', () => {
  const homedir = path.join(path.sep, 'home', 'commander')
  const candidates = getLinuxSaveDirCandidates(homedir, { env: {} })

  assert.deepEqual(candidates, [
    path.join(homedir, '.local', 'share', 'Paradox Interactive', 'Stellaris', 'save games'),
    path.join(homedir, '.local', 'share', 'Paradox Interactive', 'Stellaris Plaza', 'save games'),
    path.join(
      homedir,
      '.var',
      'app',
      'com.valvesoftware.Steam',
      'data',
      'Paradox Interactive',
      'Stellaris',
      'save games',
    ),
    path.join(
      homedir,
      '.var',
      'app',
      'com.valvesoftware.Steam',
      '.local',
      'share',
      'Paradox Interactive',
      'Stellaris',
      'save games',
    ),
    path.join(
      homedir,
      'snap',
      'steam',
      'common',
      '.local',
      'share',
      'Paradox Interactive',
      'Stellaris',
      'save games',
    ),
    path.join(homedir, '.steam', 'steam', protonSuffix),
    path.join(homedir, '.local', 'share', 'Steam', protonSuffix),
    path.join(
      homedir,
      '.var',
      'app',
      'com.valvesoftware.Steam',
      'data',
      'Steam',
      protonSuffix,
    ),
    path.join(
      homedir,
      '.var',
      'app',
      'com.valvesoftware.Steam',
      '.local',
      'share',
      'Steam',
      protonSuffix,
    ),
    path.join(
      homedir,
      'snap',
      'steam',
      'common',
      '.local',
      'share',
      'Steam',
      protonSuffix,
    ),
  ])
})

test('parses Steam libraryfolders.vdf secondary libraries and honors XDG_DATA_HOME on Linux', t => {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'stellaris-save-paths-'))
  t.after(() => fs.rmSync(tempRoot, { recursive: true, force: true }))

  const homedir = path.join(tempRoot, 'home')
  const xdgData = path.join(tempRoot, 'xdg-data')
  const secondaryLib = path.join(tempRoot, 'mnt', 'games', 'SteamLibrary')
  const steamAppsDir = path.join(homedir, '.local', 'share', 'Steam', 'steamapps')
  fs.mkdirSync(steamAppsDir, { recursive: true })
  fs.writeFileSync(
    path.join(steamAppsDir, 'libraryfolders.vdf'),
    `"libraryfolders"\n{\n  "0" { "path" "${path.join(homedir, '.local', 'share', 'Steam')}" }\n  "1" { "path" "${secondaryLib}" }\n}\n`,
  )

  assert.deepEqual(
    parseSteamLibraryFolders('"libraryfolders" { "0" { "path" "/a" } "1" { "path" "/b" } }'),
    ['/a', '/b'],
  )

  const candidates = getLinuxSaveDirCandidates(homedir, {
    env: { XDG_DATA_HOME: xdgData },
  })
  assert.ok(candidates.includes(path.join(xdgData, 'Paradox Interactive', 'Stellaris', 'save games')))
  assert.ok(candidates.includes(path.join(xdgData, 'Paradox Interactive', 'Stellaris Plaza', 'save games')))
  const xdgSteamProton = path.join(xdgData, 'Steam', protonSuffix)
  const defaultSteamProton = path.join(homedir, '.local', 'share', 'Steam', protonSuffix)
  assert.ok(candidates.includes(xdgSteamProton))
  assert.ok(
    candidates.indexOf(xdgSteamProton) < candidates.indexOf(defaultSteamProton),
    'XDG_DATA_HOME/Steam should be tried ahead of ~/.local/share/Steam',
  )
  assert.ok(candidates.includes(path.join(secondaryLib, protonSuffix)))
})

test('aligns Windows and macOS save discovery with moved Documents fallback', () => {
  const winCandidates = getSaveDirCandidates({
    platform: 'win32',
    homedir: 'C:\\Users\\Commander',
    documentsDir: 'C:\\Users\\Commander\\OneDrive\\Documents',
  })
  assert.deepEqual(winCandidates, [
    'C:\\Users\\Commander\\OneDrive\\Documents\\Paradox Interactive\\Stellaris\\save games',
    'C:\\Users\\Commander\\OneDrive\\Documents\\Paradox Interactive\\Stellaris Plaza\\save games',
    'C:\\Users\\Commander\\OneDrive\\Documents\\Paradox Interactive\\Stellaris GamePass\\save games',
    'C:\\Users\\Commander\\Documents\\Paradox Interactive\\Stellaris\\save games',
    'C:\\Users\\Commander\\Documents\\Paradox Interactive\\Stellaris Plaza\\save games',
    'C:\\Users\\Commander\\Documents\\Paradox Interactive\\Stellaris GamePass\\save games',
  ])

  const macCandidates = getSaveDirCandidates({
    platform: 'darwin',
    homedir: '/Users/commander',
    documentsDir: '/Users/commander/Documents',
  })
  assert.deepEqual(macCandidates, [
    '/Users/commander/Documents/Paradox Interactive/Stellaris/save games',
    '/Users/commander/Documents/Paradox Interactive/Stellaris Plaza/save games',
  ])
})

test('selectDefaultSaveDir prefers candidate folders containing .sav files over empty folders', t => {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'stellaris-default-save-'))
  t.after(() => fs.rmSync(tempRoot, { recursive: true, force: true }))

  const emptyNative = path.join(tempRoot, 'native-empty')
  const protonWithSave = path.join(tempRoot, 'proton-saves')
  const campaignDir = path.join(protonWithSave, 'united_nations_12345')
  fs.mkdirSync(emptyNative, { recursive: true })
  fs.mkdirSync(campaignDir, { recursive: true })

  // When all existing dirs are empty, falls back to the first readable dir
  assert.equal(
    selectDefaultSaveDir([path.join(tempRoot, 'missing'), emptyNative, protonWithSave]),
    emptyNative,
  )

  // Once a later candidate actually holds a .sav file, prefer it over emptyNative
  fs.writeFileSync(path.join(campaignDir, 'autosave_2200.01.01.sav'), 'PK\x03\x04')
  assert.equal(
    selectDefaultSaveDir([path.join(tempRoot, 'missing'), emptyNative, protonWithSave]),
    protonWithSave,
  )
})
