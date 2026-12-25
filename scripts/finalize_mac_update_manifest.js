const crypto = require('node:crypto')
const fs = require('node:fs')
const path = require('node:path')
const zlib = require('node:zlib')

function parseArgs(argv) {
  const args = {}
  for (let index = 0; index < argv.length; index += 2) {
    const key = argv[index]
    const value = argv[index + 1]
    if (!key?.startsWith('--') || value === undefined) {
      throw new Error(`Invalid argument: ${key || ''}`)
    }
    args[key.slice(2)] = value
  }
  return args
}

function requireFile(filePath, label) {
  let stat
  try {
    stat = fs.statSync(filePath)
  } catch {
    throw new Error(`Missing ${label}: ${filePath}`)
  }
  if (!stat.isFile() || stat.size === 0) {
    throw new Error(`Invalid ${label}: ${filePath}`)
  }
  return stat
}

function sha512Base64(filePath) {
  return new Promise((resolve, reject) => {
    const hash = crypto.createHash('sha512')
    const stream = fs.createReadStream(filePath)
    stream.on('error', reject)
    stream.on('data', chunk => hash.update(chunk))
    stream.on('end', () => resolve(hash.digest('base64')))
  })
}

function indentBlock(value) {
  return value
    .trimEnd()
    .split('\n')
    .map(line => `  ${line}`)
    .join('\n')
}

function macZipNames(version) {
  return {
    arm64: `Stellaris-Companion-${version}-arm64-mac.zip`,
    x64: `Stellaris-Companion-${version}-mac.zip`,
  }
}

function requireMatchingBlockmap(blockmapPath, zipPath, architecture) {
  const label = `${architecture} macOS blockmap`
  requireFile(blockmapPath, label)
  let blockSizes
  try {
    const blockmap = JSON.parse(zlib.gunzipSync(fs.readFileSync(blockmapPath)))
    blockSizes = blockmap.files[0].sizes
  } catch {
    throw new Error(`Unreadable ${label}: ${blockmapPath}`)
  }
  const { size } = requireFile(zipPath, `${architecture} macOS ZIP`)
  const describedSize = Array.isArray(blockSizes)
    ? blockSizes.reduce((total, blockSize) => total + blockSize, 0)
    : 0
  if (describedSize !== size) {
    throw new Error(
      `The ${label} describes ${describedSize} bytes, but the ZIP has ${size}: ${blockmapPath}`,
    )
  }
}

// electron-updater downloads only the changed blocks when `<zip url>.blockmap`
// exists. electron-builder uploads that file with a space in the product name,
// which GitHub turns into a dot, so publish it again under the ZIP's own name.
function prepareMacBlockmaps({ assetsDir, version }) {
  return Object.entries(macZipNames(version)).map(([architecture, zipName]) => {
    const blockmapPath = path.join(assetsDir, `${zipName}.blockmap`)
    const uploadedPath = path.join(
      assetsDir,
      `${zipName.replace('Stellaris-Companion', 'Stellaris.Companion')}.blockmap`,
    )
    // The electron-builder upload wins: on a repeated run the copy may be stale.
    if (fs.existsSync(uploadedPath)) fs.copyFileSync(uploadedPath, blockmapPath)
    requireMatchingBlockmap(blockmapPath, path.join(assetsDir, zipName), architecture)
    return blockmapPath
  })
}

async function buildMacUpdateManifest({
  assetsDir,
  minimumSystemVersion,
  releaseDate,
  releaseNotes,
  version,
}) {
  if (!/^\d+\.\d+\.\d+(?:-beta\.\d+)?$/.test(version || '')) {
    throw new Error(`Invalid release version: ${version || ''}`)
  }
  if (
    minimumSystemVersion !== undefined
    && !/^\d+(?:\.\d+){1,2}$/.test(minimumSystemVersion)
  ) {
    throw new Error(`Invalid minimum system version: ${minimumSystemVersion || ''}`)
  }
  if (!releaseNotes?.trim()) {
    throw new Error('Release notes are required')
  }

  const normalizedDate = releaseDate || new Date().toISOString()
  if (Number.isNaN(Date.parse(normalizedDate))) {
    throw new Error(`Invalid release date: ${normalizedDate}`)
  }

  const assetNames = macZipNames(version)
  const assets = []
  for (const architecture of ['arm64', 'x64']) {
    const name = assetNames[architecture]
    const filePath = path.join(assetsDir, name)
    const stat = requireFile(filePath, `${architecture} macOS ZIP`)
    assets.push({
      name,
      sha512: await sha512Base64(filePath),
      size: stat.size,
    })
  }

  const x64Asset = assets.find(asset => asset.name === assetNames.x64)
  const fileEntries = assets
    .map(asset => [
      `  - url: ${asset.name}`,
      `    sha512: ${asset.sha512}`,
      `    size: ${asset.size}`,
    ].join('\n'))
    .join('\n')

  const lines = [
    `version: ${version}`,
    'files:',
    fileEntries,
    `path: ${x64Asset.name}`,
    `sha512: ${x64Asset.sha512}`,
  ]
  if (minimumSystemVersion) {
    lines.push(`minimumSystemVersion: ${minimumSystemVersion}`)
  }
  lines.push(
    'releaseNotes: |',
    indentBlock(releaseNotes),
    `releaseDate: '${new Date(normalizedDate).toISOString()}'`,
    '',
  )
  return lines.join('\n')
}

async function main() {
  const args = parseArgs(process.argv.slice(2))
  const assetsDir = path.resolve(args['assets-dir'] || '')
  const notesPath = path.resolve(args.notes || '')
  const outputPath = path.resolve(args.output || '')
  requireFile(notesPath, 'release notes')

  const manifest = await buildMacUpdateManifest({
    assetsDir,
    minimumSystemVersion: args['minimum-system-version'],
    releaseDate: args['release-date'],
    releaseNotes: fs.readFileSync(notesPath, 'utf8'),
    version: args.version,
  })
  const blockmapPaths = prepareMacBlockmaps({ assetsDir, version: args.version })
  fs.mkdirSync(path.dirname(outputPath), { recursive: true })
  fs.writeFileSync(outputPath, manifest, 'utf8')
  for (const writtenPath of [...blockmapPaths, outputPath]) {
    process.stdout.write(`Wrote ${writtenPath}\n`)
  }
}

if (require.main === module) {
  main().catch(error => {
    process.stderr.write(`${error.message}\n`)
    process.exitCode = 1
  })
}

module.exports = {
  buildMacUpdateManifest,
  parseArgs,
}
