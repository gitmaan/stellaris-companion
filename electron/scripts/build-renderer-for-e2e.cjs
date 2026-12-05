#!/usr/bin/env node
// Builds the renderer for the Electron journeys. The report dialog only enables
// Submit when the build has a report endpoint (VITE_REPORT_ENDPOINT), which CI
// sets and a local build usually does not. The journeys block every outbound
// request, so an unroutable placeholder is enough; a set value is kept.
const { spawnSync } = require('node:child_process')
const path = require('node:path')

const env = { ...process.env }
if (!env.VITE_REPORT_ENDPOINT) env.VITE_REPORT_ENDPOINT = 'https://report.invalid'

const result = spawnSync('npm', ['run', 'build'], {
  cwd: path.join(__dirname, '..', 'renderer'),
  env,
  stdio: 'inherit',
  shell: process.platform === 'win32',
})
process.exit(result.status ?? 1)
