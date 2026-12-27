const assert = require('node:assert/strict')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const test = require('node:test')
const { registerBackendIpcHandlers } = require('../main/ipc/backend')
const { registerExportIpcHandlers } = require('../main/ipc/export')

function createBackendHarness() {
  const handlers = new Map()
  const calls = []
  registerBackendIpcHandlers({
    ipcMain: {
      handle(channel, handler) {
        handlers.set(channel, handler)
      },
    },
    validateSender: () => {},
    getResolvedLanguage: () => 'fr',
    callBackendApiEnvelope: async (url, options) => {
      calls.push({ url, options })
      return { ok: true, data: {} }
    },
  })
  return {
    calls,
    invoke: (channel, ...args) => handlers.get(channel)({}, ...args),
  }
}

test('campaign insights and chapter source-events IPC routes validate and encode arguments', async () => {
  const { calls, invoke } = createBackendHarness()
  const saveId = 'empire/alpha 1'

  await invoke('backend:campaign-timeline', { save_id: saveId, max_points: 80 })
  await invoke('backend:campaign-catchup', { save_id: saveId })
  await invoke('backend:chapter-events', { save_id: saveId, chapter_number: 3, expected_chapter_id: 'chapter_abc' })

  assert.equal(calls[0].url, '/api/playthroughs/empire%2Falpha%201/timeline?max_points=80')
  assert.equal(calls[1].url, '/api/playthroughs/empire%2Falpha%201/catchup?language=fr')
  assert.equal(calls[2].url, '/api/playthroughs/empire%2Falpha%201/chronicle/chapters/3/events?language=fr&expected_chapter_id=chapter_abc')

  const badSave = await invoke('backend:campaign-timeline', { save_id: '   ' })
  assert.equal(badSave.ok, false)
  assert.equal(badSave.code, 'IPC_HANDLER_ERROR')

  const badPoints = await invoke('backend:campaign-timeline', { save_id: 'save-1', max_points: 1 })
  assert.equal(badPoints.ok, false)
  assert.equal(badPoints.code, 'IPC_HANDLER_ERROR')

  const badChapter = await invoke('backend:chapter-events', { save_id: 'save-1', chapter_number: 0 })
  assert.equal(badChapter.ok, false)
  assert.equal(badChapter.code, 'IPC_HANDLER_ERROR')

  assert.equal(calls.length, 3)
})

test('export-chronicle IPC supports both HTML and Markdown formats and preserves backward compatibility', async () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'stellaris-export-'))
  try {
    const handlers = new Map()
    const dialogCalls = []
    let nextDialogResult = null

    registerExportIpcHandlers({
      ipcMain: {
        handle(channel, handler) {
          handlers.set(channel, handler)
        },
      },
      validateSender: () => {},
      dialog: {
        showSaveDialog: async (_win, opts) => {
          dialogCalls.push(opts)
          return nextDialogResult
        },
      },
      getMainWindow: () => ({}),
      app: {
        getPath: () => tmpDir,
      },
      shell: { showItemInFolder: () => {} },
      callBackendApiEnvelope: async () => ({ ok: true, data: {} }),
      translate: (key) => `tr:${key}`,
    })

    const invoke = (payload) => handlers.get('export-chronicle')({}, payload)

    // 1. Legacy HTML call ({ html, defaultFilename })
    const htmlDest = path.join(tmpDir, 'out.html')
    nextDialogResult = { canceled: false, filePath: htmlDest }
    const htmlRes = await invoke({ html: '<h1>Chronicle</h1>', defaultFilename: 'Chronicle.html' })
    assert.deepEqual(htmlRes, { success: true, filePath: htmlDest })
    assert.equal(fs.readFileSync(htmlDest, 'utf8'), '<h1>Chronicle</h1>')
    assert.deepEqual(dialogCalls[0].filters, [{ name: 'tr:dialogs.htmlFile', extensions: ['html'] }])

    // 2. Markdown export ({ content, defaultFilename, format: 'markdown' })
    const mdDest = path.join(tmpDir, 'out.md')
    nextDialogResult = { canceled: false, filePath: mdDest }
    const mdRes = await invoke({
      content: '# Chronicle of UNE\n\n## Chapter I\n',
      defaultFilename: 'Chronicle - UNE.md',
      format: 'markdown',
    })
    assert.deepEqual(mdRes, { success: true, filePath: mdDest })
    assert.equal(fs.readFileSync(mdDest, 'utf8'), '# Chronicle of UNE\n\n## Chapter I\n')
    assert.deepEqual(dialogCalls[1].filters, [{ name: 'tr:dialogs.markdownFile', extensions: ['md'] }])

    // 3. Canceled dialog returns null
    nextDialogResult = { canceled: true }
    const canceled = await invoke({ content: '# Test', format: 'markdown' })
    assert.equal(canceled, null)

    // 4. Path traversal and non-string defaultFilename are sanitized safely
    const safeDest = path.join(tmpDir, 'safe.md')
    nextDialogResult = { canceled: false, filePath: safeDest }
    await invoke({
      content: '# Safe',
      defaultFilename: '../../outside/evil',
      format: 'markdown',
    })
    assert.equal(dialogCalls[3].defaultPath, path.join(tmpDir, 'evil.md'))

    await invoke({
      content: '# NonString',
      defaultFilename: { bad: true },
      format: 'markdown',
    })
    assert.equal(dialogCalls[4].defaultPath, path.join(tmpDir, 'Chronicle.md'))

    // 5. Missing content returns error without opening dialog
    const missing = await invoke({ format: 'markdown' })
    assert.equal(missing.success, false)
    assert.equal(dialogCalls.length, 5)
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true })
  }
})

function loadChronicleExport() {
  const ts = require('../renderer/node_modules/typescript')
  const load = (name, modules = {}) => {
    const { outputText } = ts.transpileModule(fs.readFileSync(path.join(__dirname, `../renderer/lib/${name}.ts`), 'utf8'), {
      compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
    })
    const mod = { exports: {} }
    new Function('require', 'module', 'exports', outputText)(id => modules[id], mod, mod.exports)
    return mod.exports
  }
  const narrative = load('chronicleNarrative')
  return { ...load('chronicleExport', { './roman': load('roman'), './chronicleNarrative': narrative }), ...narrative }
}

test('plain chapter text becomes sections for the public page only when it holds markup', () => {
  const { narrativeSections, chapterSections, generateChronicleMarkdown } = loadChronicleExport()
  const narrative = '# Dawn\n\nThe fleets\ngathered.\n\n---\n\n=== WAR IS OVER ===\n\n> "We won\'t kneel."\n> \u2014 Admiral Kira'
  const expected = [
    { type: 'prose', text: 'Dawn\n\nThe fleets\ngathered.', attribution: '' },
    { type: 'declaration', text: 'WAR IS OVER', attribution: '' },
    { type: 'quote', text: "We won't kneel.", attribution: 'Admiral Kira' },
  ]
  assert.deepEqual(narrativeSections(narrative), expected)
  assert.equal(narrativeSections('Quiet years.\n\nMore quiet years.'), null)
  assert.equal(narrativeSections('---'), null)
  assert.equal(narrativeSections('=== LAW ===\n\nPeace.\n\n'.repeat(21)), null)

  // An AI app that saves only text stores it as a single prose section.
  assert.deepEqual(chapterSections({ narrative, sections: [{ type: 'prose', text: narrative }] }), expected)
  const kept = [{ type: 'prose', text: 'Generated.' }]
  assert.equal(chapterSections({ narrative, sections: kept }), kept)
  assert.equal(chapterSections({ narrative, sections: null }), null)
  const chapter = { number: 1, title: 'One', start_date: '2200.01.01', end_date: '2210.01.01', narrative, summary: '', sections: [{ type: 'prose', text: narrative }] }
  const markdown = generateChronicleMarkdown('Empire', [chapter], null, { locale: 'en', labels: { chronicle: 'C', chapter: 'Ch', summary: 'S', currentEra: 'E', storyContinues: 'SC', events: '{count}', title: 'T', stardateRange: 'R', exported: 'X' } })
  assert.ok(!markdown.includes('=== WAR'))
})

test('quotes and declarations keep blank lines inside them', () => {
  const { parseNarrative, narrativeSections } = loadChronicleExport()
  // Outer quotation marks stay when the text has its own.
  const quote = { type: 'quote', text: '"He said "no".\n\nThen he left."', attribution: 'Kira' }
  const declaration = { type: 'declaration', text: 'FIRST DECREE\n\nSECOND DECREE', attribution: '' }
  const prose = { type: 'prose', text: 'Peace.', attribution: '' }
  const after = '\n\n=== FIRST DECREE\n\nSECOND DECREE ===\n\nPeace.'

  // Earlier versions marked only the first line of a quote.
  for (const text of ['> "He said "no".\n\nThen he left."\n> \u2014 Kira', '> "He said "no".\n>\n> Then he left."\n> \u2014 Kira']) {
    assert.deepEqual(narrativeSections(text + after), [quote, declaration, prose])
    assert.deepEqual(parseNarrative((text + after).replace(/\n/g, '\r\n')).map(block => block.type), ['quote', 'declaration', 'prose'])
  }

  // A mark that is never closed must not swallow the text after it.
  assert.deepEqual(parseNarrative('> "Open.\n\nPeace.').map(block => block.type), ['quote', 'prose'])
  assert.deepEqual(parseNarrative('=== Open\n\nPeace.\n\n=== LAW ===').map(block => block.type), ['prose', 'prose', 'declaration'])
})

test('generateChronicleMarkdown escapes literal metadata, block markers, and multi-line quotes cleanly', () => {
  const { generateChronicleMarkdown } = loadChronicleExport()
  const md = generateChronicleMarkdown(
    'Sternenbund & <Nova> *Prime*',
    [
      {
        number: 1,
        title: 'Age of <Stars>\nLine2',
        start_date: '2200.01.01',
        end_date: '2220.01.01',
        epigraph: 'Line one\n\nLine two',
        narrative: '',
        summary: 'Summary line\n---',
        is_finalized: true,
        context_stale: false,
        can_regenerate: true,
        sections: [
          { type: 'prose', text: '# Forged heading\nRegular prose with <tag>.' },
          { type: 'quote', text: '"Already quoted"', attribution: 'Admiral <Kira>\nFleet Command' },
          { type: 'declaration', text: 'First decree\n\nSecond decree' },
        ],
      },
    ],
    null,
    {
      locale: 'en',
      labels: {
        title: 'Chronicle of {empire}',
        chapter: 'Chapter {number}',
        summary: 'Summary',
        currentEra: 'The Current Era',
        storyContinues: 'The story continues…',
        present: 'Present',
        events: '{count} events',
        footer: 'Exported from Stellaris Companion',
      },
    },
  )

  assert.match(md, /# Chronicle of Sternenbund & \\<Nova\\> \\\*Prime\\\*/)
  assert.match(md, /## Chapter I: Age of \\<Stars\\> Line2/)
  assert.match(md, /> \*Line one\*\n>\n> \*Line two\*/)
  assert.match(md, /\\# Forged heading/)
  assert.match(md, /> "Already quoted"\n> — Admiral \\<Kira\\>\n> Fleet Command/)
  assert.doesNotMatch(md, /""Already quoted""/)
  assert.match(md, /> \*\*First decree\*\*\n>\n> \*\*Second decree\*\*/)
  assert.match(md, /\\---/)
})

test('exports keep the quotes and declarations of a chapter saved as plain text', () => {
  const { generateChronicleHtml, generateChronicleMarkdown } = loadChronicleExport()
  const narrative = [
    '"A proverb."',
    '=== THE WAR IS OVER ===',
    '> "We won\'t kneel."\n> — Admiral Kira',
    '---',
    '--- not a divider',
    '=== PEACE ===\nThe fleets went home.',
    '2208. A quiet year.',
    '"We won\'t kneel," she said. "Never."',
  ].join('\n\n')
  const chapter = { number: 1, title: 'Peace', start_date: '2200.01.01', end_date: '2210.01.01', narrative, summary: '', sections: null }
  const labels = { title: '{empire}', chapter: 'Chapter {number}', summary: 'Summary', currentEra: 'Now', storyContinues: 'More', present: 'Present', events: '{count}', footer: 'End' }

  const html = generateChronicleHtml('UNE', [chapter], null, { locale: 'en', labels })
  assert.match(html, /<div class="declaration"><p>THE WAR IS OVER<\/p><\/div>/)
  assert.match(html, /<blockquote class="chronicle-quote">\s*<p>We won&#039;t kneel\.<\/p>\s*<footer>&mdash; Admiral Kira<\/footer>/)
  assert.match(html, /<p>--- not a divider<\/p>/)
  assert.match(html, /<p>PEACE<\/p><\/div>\s*<p>The fleets went home\.<\/p>/)
  assert.match(html, /<q>We won&#039;t kneel,<\/q> she said\. <q>Never\.<\/q>/)
  assert.doesNotMatch(html, /===|&gt; /)

  const md = generateChronicleMarkdown('UNE', [chapter], null, { locale: 'en', labels })
  assert.match(md, /> \*\*THE WAR IS OVER\*\*/)
  assert.match(md, /> "We won't kneel\."\n> — Admiral Kira/)
  assert.match(md, /^2208\\\. A quiet year\.$/m)
  assert.doesNotMatch(md, /===|\\>/)
})

test('an exported chapter title does not repeat its chapter number in any app language', () => {
  const { generateChronicleMarkdown } = loadChronicleExport()
  const labels = { chronicle: 'C', chapter: 'Ch', summary: 'S', currentEra: 'E', storyContinues: 'SC', events: '{count}', title: 'T', stardateRange: 'R', exported: 'X' }
  const exported = title => generateChronicleMarkdown('Empire', [{ number: 1, title, start_date: '2200.01.01', end_date: '2210.01.01', narrative: 'Text.', summary: '', sections: null }], null, { locale: 'en', labels })
  const plain = exported('Dawn')
  for (const prefix of ['Chapter I: ', 'Kapitel 1: ', 'Chapitre II : ', 'Cap\u00edtulo 3: ', '\u7b2c\u4e00\u7ae0\uff1a', '\u7b2c 1 \u7ae0 ']) {
    assert.equal(exported(`${prefix}Dawn`), plain, prefix)
  }
  assert.notEqual(exported('Chapter of Ash'), exported('Ash'))
})
