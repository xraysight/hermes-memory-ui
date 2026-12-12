import assert from 'node:assert/strict'
import fs from 'node:fs/promises'
import vm from 'node:vm'

// Hindsight documents arrive metadata-only; the full text must be fetched
// only when a row is expanded.
const source = await fs.readFile(process.argv[2], 'utf8')
const requests = []
let registered
let states = []
let effects = []
let index = 0
let queued = []
const hooks = {
  useState(initial) {
    const slot = index++
    if (!(slot in states)) states[slot] = initial
    return [states[slot], value => {
      states[slot] = typeof value === 'function' ? value(states[slot]) : value
    }]
  },
  useMemo: fn => fn(),
  useEffect(fn, deps) {
    const slot = index++
    const previous = effects[slot]
    if (!previous || deps.some((value, i) => value !== previous.deps[i])) {
      queued.push(() => {
        previous?.cleanup?.()
        effects[slot] = { deps, cleanup: fn() }
      })
    }
  }
}
const window = {
  location: { search: '' },
  __HERMES_PLUGIN_SDK__: {
    React: { Fragment: 'fragment', createElement: (type, props, ...children) => ({ type, props: { ...props, children } }) },
    hooks,
    components: new Proxy({}, { get: (_target, key) => key }),
    fetchJSON(url) {
      return new Promise((resolve, reject) => requests.push({ url, resolve, reject }))
    }
  },
  __HERMES_PLUGINS__: { register: (_name, page) => { registered = page } }
}
vm.runInNewContext(source, { window, URLSearchParams, setTimeout, Date, Math, Number, String, Promise })

function walk(node, predicate) {
  if (!node || typeof node !== 'object') return null
  if (Array.isArray(node)) return node.map(child => walk(child, predicate)).find(Boolean)
  if (predicate(node)) return node
  return walk(node.props?.children, predicate)
}
function walkAll(node, predicate, found = []) {
  if (!node || typeof node !== 'object') return found
  if (Array.isArray(node)) { node.forEach(child => walkAll(child, predicate, found)); return found }
  if (predicate(node)) found.push(node)
  return walkAll(node.props?.children, predicate, found)
}
function reset() { states = []; effects = []; queued = []; index = 0 }
function render(Component, props) {
  index = 0
  const tree = Component(props)
  queued.splice(0).forEach(effect => effect())
  return tree
}
async function flush() { await new Promise(resolve => setTimeout(resolve, 0)); await Promise.resolve() }
const hasClass = (node, name) => String(node.props?.className || '').split(' ').includes(name)

// Capture the nested components without exposing test-only exports.
states[0] = { hindsight: { provider_configured: true, bank_id: 'demo' } }
const page = registered()
const sectionNode = walk(page, node => node.type?.name === 'HindsightSection')
assert.ok(sectionNode, 'HindsightSection must be rendered for a configured provider')
const Section = sectionNode.type

reset()
let tree = render(Section, sectionNode.props)
await flush()
assert.equal(requests.length, 1)
assert.ok(requests[0].url.includes('/hindsight/contents?'), requests[0].url)
const longText = 'turn '.repeat(20000)
requests[0].resolve({
  memories: [{ id: 'm1', text: 'short memory', type: 'world', metadata: {} }],
  documents: [{
    id: 'chat/7', text: '', text_loaded: false, type: 'document', score: null,
    metadata: { text_length: 100000, memory_unit_count: 3, updated_at: '2026-12-10T00:00:00Z', matched_fields: ['original_text'] }
  }],
  memory_count: 1, total_memories: 1, document_count: 1, total_documents: 1
})
await flush()
tree = render(Section, sectionNode.props)
const rows = walkAll(tree, node => node.type?.name === 'HindsightResultRow')
assert.equal(rows.length, 2)
assert.equal(requests.length, 1, 'listing must not request document text')
const [memoryRow, documentRow] = rows
assert.notEqual(documentRow.props.key, memoryRow.props.key)
assert.ok(String(documentRow.props.key).includes('chat/7'), 'row key must follow the document id, not the position')
const Row = documentRow.type

reset()
let row = render(Row, documentRow.props)
assert.ok(!walk(row, node => hasClass(node, 'memory-ui-document-text')), 'full text must not be rendered up front')
assert.ok(walk(row, node => node.type === 'Badge' && node.props.children.includes('matched in text')))
const summary = walk(row, node => hasClass(node, 'memory-ui-muted'))
assert.ok(summary.props.children.join('').includes(`${(100_000).toLocaleString()} chars`), String(summary.props.children))
const button = walk(row, node => node.type === 'Button')
assert.deepEqual(button.props.children, ['Show full text'])
button.props.onClick()
await flush()
assert.equal(requests.length, 2)
const documentUrl = new URL(requests[1].url, 'http://test')
assert.equal(documentUrl.pathname, '/api/plugins/hermes-memory-ui/hindsight/document')
assert.equal(documentUrl.searchParams.get('document_id'), 'chat/7')
requests[1].resolve({ document: { id: 'chat/7', text: longText, text_loaded: true }, error: null })
await flush()
row = render(Row, documentRow.props)
const body = walk(row, node => hasClass(node, 'memory-ui-document-text'))
assert.ok(body, 'expanded row shows the full text in the scroll-clamped block')
assert.equal(body.props.children[0], longText)
walk(row, node => node.type === 'Button').props.onClick()
row = render(Row, documentRow.props)
assert.ok(!walk(row, node => hasClass(node, 'memory-ui-document-text')), 'collapsing hides the text')
walk(row, node => node.type === 'Button').props.onClick()
await flush()
assert.equal(requests.length, 2, 're-expanding must reuse the loaded text')

// A failed load surfaces the error and can be retried.
reset()
row = render(Row, documentRow.props)
walk(row, node => node.type === 'Button').props.onClick()
await flush()
requests[2].resolve({ document: null, error: 'document not found' })
await flush()
row = render(Row, documentRow.props)
assert.ok(walk(row, node => node.props?.error === 'document not found'))

// Retained chats are JSON message lists: expanded rows show a transcript, not raw JSON.
reset()
const chatProps = { result: { ...documentRow.props.result, id: 'chat/8' } }
row = render(Row, chatProps)
walk(row, node => node.type === 'Button').props.onClick()
await flush()
const rawJson = JSON.stringify([{ role: 'user', content: 'User: hi' }])
requests[3].resolve({
  document: {
    id: 'chat/8', text: rawJson, text_loaded: true,
    messages: [
      { role: 'user', content: 'User: hi', timestamp: '2026-12-10T23:02:02+11:00' },
      { role: 'assistant', content: 'Assistant: hello', timestamp: null }
    ]
  },
  error: null
})
await flush()
row = render(Row, chatProps)
const transcript = walk(row, node => hasClass(node, 'memory-ui-transcript'))
assert.ok(transcript, 'conversation documents render as a transcript')
assert.equal(walkAll(row, node => hasClass(node, 'memory-ui-message')).length, 2)
assert.deepEqual(walkAll(row, node => hasClass(node, 'memory-ui-fact-content')).map(node => node.props.children[0]), ['User: hi', 'Assistant: hello'])
assert.ok(!walkAll(row, node => String(node.props?.children?.[0] ?? '').startsWith('[{')).length, 'raw JSON must not be shown')

// The filter explains the document-search limits.
reset()
tree = render(Section, sectionNode.props)
const note = walk(tree, node => hasClass(node, 'memory-ui-filter-note'))
assert.ok(note, 'filter must carry a search-limits note')
const noteText = [].concat(note.props.children).join('')
assert.ok(noteText.includes('1.1'), noteText)
assert.ok(/tags or metadata/.test(noteText), noteText)

console.log('Dashboard Hindsight document previews: ok')
