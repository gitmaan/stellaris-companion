const assert = require('node:assert/strict')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const test = require('node:test')

const {
  classifyReleaseVersion,
  getReleaseMetadata,
} = require('../../scripts/classify_release')
const {
  buildMacUpdateManifest,
} = require('../../scripts/finalize_mac_update_manifest')

test('classifies stable and beta versions into separate update feeds', () => {
  assert.deepEqual(classifyReleaseVersion('0.8.5'), {
    channel: 'latest',
    prerelease: false,
  })
  assert.deepEqual(classifyReleaseVersion('0.9.0-beta.1'), {
    channel: 'beta',
    prerelease: true,
  })
  assert.throws(() => classifyReleaseVersion('0.9.0-alpha.1'), /Unsupported release version/)
})

test('requires the pushed tag to match the package version exactly', () => {
  assert.deepEqual(getReleaseMetadata({
    version: '0.8.5',
    tag: 'v0.8.5',
  }), {
    version: '0.8.5',
    tag: 'v0.8.5',
    channel: 'latest',
    prerelease: false,
  })
  assert.throws(
    () => getReleaseMetadata({ version: '0.8.5', tag: 'v0.8.6' }),
    /does not match package version/,
  )
})

test('builds one architecture-complete macOS manifest for a stable release', async (t) => {
  const assetsDir = fs.mkdtempSync(path.join(os.tmpdir(), 'stellaris-mac-update-'))
  t.after(() => fs.rmSync(assetsDir, { recursive: true, force: true }))

  fs.writeFileSync(
    path.join(assetsDir, 'Stellaris-Companion-0.8.5-arm64-mac.zip'),
    'arm64 archive',
  )
  fs.writeFileSync(
    path.join(assetsDir, 'Stellaris-Companion-0.8.5-mac.zip'),
    'x64 archive',
  )

  const manifest = await buildMacUpdateManifest({
    assetsDir,
    releaseDate: '2026-07-30T12:00:00.000Z',
    releaseNotes: '- Publish your Chronicle.',
    version: '0.8.5',
  })

  assert.match(manifest, /url: Stellaris-Companion-0\.8\.5-arm64-mac\.zip/)
  assert.match(manifest, /url: Stellaris-Companion-0\.8\.5-mac\.zip/)
  assert.doesNotMatch(manifest, /minimumSystemVersion/)
  assert.match(manifest, /releaseNotes: \|\n  - Publish your Chronicle\./)
})

test('does not offer updates to Macs older than the packaged app supports', () => {
  const root = path.join(__dirname, '..', '..')
  const builder = fs.readFileSync(path.join(root, 'electron/electron-builder.yml'), 'utf8')
  const workflow = fs.readFileSync(path.join(root, '.github/workflows/electron-release.yml'), 'utf8')
  const macos = Number(builder.match(/minimumSystemVersion: "(\d+)\.0"/)[1])
  const darwin = Number(workflow.match(/--minimum-system-version (\d+)\.0\.0/)[1])
  // The updater compares Darwin kernel versions: macOS 13 is Darwin 22.
  assert.equal(darwin, macos + 9)
})

test('uploads both renamed macOS blockmaps with the update feeds', () => {
  const root = path.join(__dirname, '..', '..')
  const workflow = fs.readFileSync(path.join(root, '.github/workflows/electron-release.yml'), 'utf8')
  const upload = workflow.match(/gh release upload "\$TAG" \/tmp\/update-feed\/\*\.yml[\s\S]*?--clobber/)[0]
  for (const suffix of ['arm64-mac', 'mac']) {
    assert.ok(upload.includes(`"/tmp/update-feed/Stellaris-Companion-\${VERSION}-${suffix}.zip.blockmap"`))
  }
})

test('supports beta asset names and refuses a partial macOS manifest', async (t) => {
  const assetsDir = fs.mkdtempSync(path.join(os.tmpdir(), 'stellaris-mac-update-'))
  t.after(() => fs.rmSync(assetsDir, { recursive: true, force: true }))
  fs.writeFileSync(
    path.join(assetsDir, 'Stellaris-Companion-0.9.0-beta.1-arm64-mac.zip'),
    'arm64 archive',
  )

  await assert.rejects(buildMacUpdateManifest({
    assetsDir,
    releaseNotes: '- Provider beta.',
    version: '0.9.0-beta.1',
  }), /Missing x64 macOS ZIP/)
})
