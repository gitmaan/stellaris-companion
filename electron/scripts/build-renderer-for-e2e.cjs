#!/usr/bin/env node
// Builds the renderer for the Electron journeys. The report dialog only enables
// Submit when the build has a report endpoint (VITE_REPORT_ENDPOINT), which CI
// sets and a local build usually does not. Use a reserved host locally.
const { spawnSync } = require('node:child_process')
const fs = require('node:fs')
const path = require('node:path')

const env = { ...process.env }
const placeholder = 'https://report.invalid'
const renderer = path.join(__dirname, '..', 'renderer')
if (!env.VITE_REPORT_ENDPOINT) env.VITE_REPORT_ENDPOINT = placeholder

const result = spawnSync('npm', ['run', 'build'], {
  cwd: renderer,
  env,
  stdio: 'inherit',
  shell: process.platform === 'win32',
})
if (result.status === 0 && env.VITE_REPORT_ENDPOINT === placeholder) {
  // CSP runs before Playwright interception. Replace the allowed origin only
  // in this disposable build, keeping the source and shipping policy intact.
  const index = path.join(renderer, 'dist', 'index.html')
  const html = fs.readFileSync(index, 'utf8')
  fs.writeFileSync(index, html.replace('https://feedback.galacticfilingcabinet.com', placeholder))
}
process.exit(result.status ?? 1)
