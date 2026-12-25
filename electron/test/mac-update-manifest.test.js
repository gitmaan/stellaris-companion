const assert = require('node:assert/strict')
const { spawnSync } = require('node:child_process')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const test = require('node:test')
const zlib = require('node:zlib')

const { Provider } = require('electron-updater/out/providers/Provider')
const { buildMacUpdateManifest } = require('../../scripts/finalize_mac_update_manifest')

const FINALIZE_SCRIPT = path.join(__dirname, '../../scripts/finalize_mac_update_manifest.js')
const VERSION = '0.9.0-beta.2'

function writeBlockmap(filePath, sizes) {
  const blockmap = { version: '2', files: [{ name: 'file', offset: 0, checksums: [], sizes }] }
  fs.writeFileSync(filePath, zlib.gzipSync(JSON.stringify(blockmap)))
}

// The files the release holds after both macOS builds: GitHub turned the space
// in electron-builder's blockmap names into a dot.
function createMacAssets(t) {
  const assetsDir = fs.mkdtempSync(path.join(os.tmpdir(), 'stellaris-mac-update-'))
  t.after(() => fs.rmSync(assetsDir, { recursive: true, force: true }))
  for (const [suffix, sizes] of [['arm64-mac', [4, 9]], ['mac', [5, 6]]]) {
    const size = sizes[0] + sizes[1]
    fs.writeFileSync(path.join(assetsDir, `Stellaris-Companion-${VERSION}-${suffix}.zip`), 'z'.repeat(size))
    writeBlockmap(path.join(assetsDir, `Stellaris.Companion-${VERSION}-${suffix}.zip.blockmap`), sizes)
  }
  fs.writeFileSync(path.join(assetsDir, 'notes.md'), '- Release note.')
  return assetsDir
}

function finalize(assetsDir) {
  return spawnSync(process.execPath, [
    FINALIZE_SCRIPT,
    '--version', VERSION,
    '--assets-dir', assetsDir,
    '--notes', path.join(assetsDir, 'notes.md'),
    '--output', path.join(assetsDir, 'beta-mac.yml'),
  ], { encoding: 'utf8' })
}

test('builds one architecture-complete and OS-gated macOS update manifest', async (t) => {
  const assetsDir = fs.mkdtempSync(path.join(os.tmpdir(), 'stellaris-mac-update-'))
  t.after(() => fs.rmSync(assetsDir, { recursive: true, force: true }))

  fs.writeFileSync(
    path.join(assetsDir, 'Stellaris-Companion-0.9.0-arm64-mac.zip'),
    'arm64 archive',
  )
  fs.writeFileSync(
    path.join(assetsDir, 'Stellaris-Companion-0.9.0-mac.zip'),
    'x64 archive',
  )

  const manifest = await buildMacUpdateManifest({
    assetsDir,
    minimumSystemVersion: '21.0.0',
    releaseDate: '2026-07-29T12:00:00.000Z',
    releaseNotes: '- Adds model providers.\n- Improves release safety.',
    version: '0.9.0',
  })

  assert.match(manifest, /url: Stellaris-Companion-0\.9\.0-arm64-mac\.zip/)
  assert.match(manifest, /url: Stellaris-Companion-0\.9\.0-mac\.zip/)
  assert.match(manifest, /minimumSystemVersion: 21\.0\.0/)
  assert.match(manifest, /releaseNotes: \|\n  - Adds model providers\./)
  assert.match(manifest, /releaseDate: '2026-07-29T12:00:00\.000Z'/)
})

test('refuses to publish a partial macOS update manifest', async (t) => {
  const assetsDir = fs.mkdtempSync(path.join(os.tmpdir(), 'stellaris-mac-update-'))
  t.after(() => fs.rmSync(assetsDir, { recursive: true, force: true }))
  fs.writeFileSync(
    path.join(assetsDir, 'Stellaris-Companion-0.9.0-arm64-mac.zip'),
    'arm64 archive',
  )

  await assert.rejects(buildMacUpdateManifest({
    assetsDir,
    releaseNotes: '- Release note.',
    version: '0.9.0',
  }), /Missing x64 macOS ZIP/)
})

test('names macOS blockmaps as electron-updater requests them', (t) => {
  const assetsDir = createMacAssets(t)
  // Left over from an earlier run: the current build's blockmap must replace it.
  writeBlockmap(path.join(assetsDir, `Stellaris-Companion-${VERSION}-mac.zip.blockmap`), [1])

  const result = finalize(assetsDir)
  assert.equal(result.status, 0, result.stderr)

  const manifest = fs.readFileSync(path.join(assetsDir, 'beta-mac.yml'), 'utf8')
  const zipNames = [...manifest.matchAll(/url: (.+)/g)].map(match => match[1])
  assert.equal(zipNames.length, 2)
  for (const zipName of zipNames) {
    const zipUrl = new URL(`https://github.com/o/r/releases/download/v${VERSION}/${zipName}`)
    const [oldUrl, newUrl] = Provider.prototype.getBlockMapFiles(zipUrl, '0.9.0-beta.1', VERSION)
    // The updater derives the installed version's blockmap from the same name.
    assert.equal(oldUrl.href, newUrl.href.replaceAll(VERSION, '0.9.0-beta.1'))
    assert.deepEqual(
      fs.readFileSync(path.join(assetsDir, path.basename(newUrl.pathname))),
      fs.readFileSync(path.join(assetsDir, `${zipName.replace('-', '.')}.blockmap`)),
    )
  }
})

test('refuses to finalize a macOS release without matching blockmaps', (t) => {
  const arm64Blockmap = `Stellaris.Companion-${VERSION}-arm64-mac.zip.blockmap`
  const cases = [
    [filePath => fs.rmSync(filePath), /Missing arm64 macOS blockmap/],
    [filePath => fs.writeFileSync(filePath, 'not gzip'), /Unreadable arm64 macOS blockmap/],
    [filePath => writeBlockmap(filePath, [5, 6]), /describes 11 bytes, but the ZIP has 13/],
  ]
  for (const [damage, expectedError] of cases) {
    const assetsDir = createMacAssets(t)
    damage(path.join(assetsDir, arm64Blockmap))
    const result = finalize(assetsDir)
    assert.equal(result.status, 1)
    assert.match(result.stderr, expectedError)
    assert.equal(fs.existsSync(path.join(assetsDir, 'beta-mac.yml')), false)
  }
})
