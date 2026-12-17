// The supersprint board page. It reads the board (shape board-1) from the dashboard's event stream
// (/events?view=board) and draws it: the job strip, what needs you, six columns of cards, the drawer
// of one ticket, the confirmation sheet, notices and the help overlay. It moves the drawer with
// POST /go and runs the board's actions, by their id, with POST /act after the person confirms.
//
// Plain JavaScript, no build step, nothing from the internet. Text from the run is only ever set
// with textContent, and only http(s) addresses become links. Cards are kept by ticket id and updated
// in place, so a live board never jumps.
//
// The open drawer lives in the address (#/ticket/<id>), so a reload, a second tab and the browser's
// back and forward buttons work: back closes the drawer, as Esc does.
//
// A planner's question is answered in the needs-you band: a button per option and a text field. The
// answer is the one input sent to /act ({answer: text}), after the sheet quotes it.
//
// Ship runs as a job: it builds the PR stacks of every ticket to ship, then opens their pull
// requests. Its sheet shows the stack plan and the exact commands, and confirming once runs them.
//
// New ticket opens a form built from the action's inputs (title, description, labels); after the
// sheet asks, they go to /act as its input, and the new ticket's drawer opens once the board has it.
// A Backlog or Ready card moves to the other column from its drawer, from the buttons it shows on
// hover, or with ] and [.

'use strict'

const COLUMNS = [
  ['backlog', 'Backlog'],
  ['ready', 'Ready'],
  ['running', 'Running'],
  ['needs-you', 'Needs you'],
  ['to-ship', 'To ship'],
  ['shipped', 'Shipped'],
]
const STAGES = [['plan', 'Plan'], ['build', 'Build'], ['review', 'Review'], ['handoff', 'Handoff']]
const DOTS = new Set(['todo', 'active', 'done', 'waiting', 'blocked', 'failed'])
const TONES = new Set(['accent', 'ok', 'warning', 'error', 'dim'])
// Each action's key, by its id: the panel's letters where it has one (build is b here: g starts).
const KEYS = {
  'stop-run': 'x',
  'stop-ticket': 's',
  resume: 'r',
  'retry-handoff': 't',
  'mark-ready': 'm',
  start: 'g',
  plan: 'p',
  build: 'b',
  answer: 'a',
  ship: 'u',
  'new-ticket': 'n',
  'move-to-ready': ']',
  'move-to-backlog': '[',
}
// The new ticket's fields, by input name: what each is called and how long it may be (as the server takes).
const FIELDS = {
  title: ['Title', 200],
  description: ['Description (Markdown)', 20000],
  labels: ['Labels, separated by commas', 0],
}
// The short words of a card's move buttons.
const MOVE_WORDS = { 'move-to-ready': 'To Ready →', 'move-to-backlog': '← To Backlog' }
const NAV = [
  ['j / ↓', 'Next card'],
  ['k / ↑', 'Previous card'],
  ['h / ←, l / →', 'Card in the next column'],
  ['Enter', 'Open the card'],
  ['Space', 'Select a ready card'],
  ['Esc', 'Close the drawer or the sheet'],
  ['?', 'These keys'],
]

let tab = '' // this page's session; a reload or a duplicated tab starts its own, at the address
let lastSeq = 0
let source = null
let retry = null
let board = null
let drawerData = null
let shownLoc = '' // the location the server said last
let going = 0 // /go requests on their way: the address is the person's until they land
let lastNotice = '' // the notice drawn last, so a stream that repeats it does not show it again
let noticeTimer = null
let busy = false // an action on its way: a `start` may take minutes
let confirmed = null // what the confirmation sheet runs on OK
let focusId = null // the card that has the keys
let pendingOpen = null // { id, until }: a ticket just added, whose drawer opens once the board has it
const selected = new Set() // ready tickets picked for start and plan
const cards = new Map() // ticket id -> { node, json, column }
const drawn = new Map() // region -> the JSON it was drawn from, to skip what did not change
const replies = new Map() // ticket id -> the answer being typed, kept across redraws of the band

const $ = id => document.getElementById(id)

function el(tag, cls, text) {
  const node = document.createElement(tag)
  if (cls) node.className = cls
  if (text !== undefined && text !== null) node.textContent = String(text)
  return node
}

function add(parent, ...kids) {
  for (const k of kids) if (k) parent.appendChild(k)
  return parent
}

const isWeb = href => typeof href === 'string' && /^https?:\/\/\S+$/.test(href)
const hashOf = loc => `#/${loc || ''}`
const hashLoc = () => (location.hash.startsWith('#/') ? location.hash.slice(2) : '')
const refOf = id => (/^\d+$/.test(id) ? `#${id}` : id)
const list = v => (Array.isArray(v) ? v : [])
const toneClass = tone => (TONES.has(tone) ? `tone-${tone}` : '')

// The ticket id a location names ("ticket/<percent-encoded id>"), or null.
function ticketOf(loc) {
  const m = /^ticket\/([^/]+)$/.exec(String(loc || '').replace(/^\/+|\/+$/g, ''))
  if (!m) return null
  try {
    return decodeURIComponent(m[1])
  } catch {
    return null
  }
}
const locOf = id => (id ? `ticket/${encodeURIComponent(id)}` : '')

// Draw a region only when what it shows changed.
function changed(key, value) {
  const json = JSON.stringify(value)
  if (drawn.get(key) === json) return false
  drawn.set(key, json)
  return true
}

// --- time ---------------------------------------------------------------------------------------

function duration(ms) {
  if (typeof ms !== 'number' || !isFinite(ms) || ms < 0) return ''
  const s = Math.round(ms / 1000)
  if (s < 60) return `${s} s`
  const m = Math.round(s / 60)
  if (m < 60) return `${m} min`
  const h = Math.floor(m / 60)
  return m % 60 ? `${h} h ${m % 60} min` : `${h} h`
}

function clock(ms) {
  if (typeof ms !== 'number') return ''
  return new Date(ms).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
}

function day(ms) {
  if (typeof ms !== 'number') return ''
  return new Date(ms).toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' })
}

const waited = since => (typeof since === 'number' && board ? `waiting ${duration(board.nowMs - since)}` : '')

// --- actions ------------------------------------------------------------------------------------

const actionById = id => list(board && board.actions).find(a => a.id === id) || null
const ticketById = id => list(board && board.tickets).find(t => t.id === id) || null
const takesTickets = a => list(a.inputs).some(i => i && i.kind === 'ticket-ids')
const textInput = a => list(a && a.inputs).find(i => i && i.kind === 'text') || null

// The tickets an action is sent with: a ticket's own for a ticket action, the selected ready ones
// for an action that takes tickets (none selected: the server takes all of them), else none.
function ticketsFor(action, ticketId) {
  if (action.scope === 'ticket') return ticketId ? [ticketId] : []
  if (takesTickets(action)) return [...selected]
  return []
}

// Why an action can't run now, or null.
function whyNot(action, ticketId) {
  if (!action) return 'That action is not on this board.'
  if (action.scope === 'ticket') {
    if (!ticketId) return 'Pick a card first.'
    const t = ticketById(ticketId)
    const item = list(board.attention).find(a => a.ticketId === ticketId && list(a.actions).includes(action.id))
    if ((t && list(t.actions).includes(action.id)) || item) return null
    return action.enabled ? `Not for ${refOf(ticketId)}.` : action.reason || 'It cannot run now.'
  }
  return action.enabled ? null : action.reason || 'It cannot run now.'
}

// The sentence the sheet asks: a ticket action's names its ticket; with some ready tickets
// selected, start and plan name those.
function sentence(action, tickets) {
  const text = action.confirm || `${action.label}?`
  if (action.scope === 'ticket') return tickets.length === 1 ? text.split('the ticket').join(refOf(tickets[0])) : text
  if (!takesTickets(action) || !tickets.length) return text
  const q = text.indexOf('?')
  const verb = String(action.label || action.id).split(' ')[0]
  return `${verb} ${tickets.map(refOf).join(' ')}?${q >= 0 ? text.slice(q + 1) : ''}`
}

function labelOf(action) {
  if (action.scope !== 'ticket' && takesTickets(action) && selected.size) {
    return `${String(action.label).split(' ')[0]} ${selected.size} selected`
  }
  return action.label
}

function actionButton(action, ticketId) {
  // a ticket action's label names its ticket ("Move the ticket to Ready" → "Move #902 to Ready")
  const label = ticketId ? String(labelOf(action)).split('the ticket').join(refOf(ticketId)) : labelOf(action)
  const button = el('button', 'act', label)
  button.type = 'button'
  button.dataset.action = action.id
  if (ticketId) button.dataset.ticket = ticketId
  const why = whyNot(action, ticketId)
  const key = KEYS[action.id]
  if (why) {
    button.setAttribute('aria-disabled', 'true')
    button.title = why
  } else if (key) button.title = `${label} (${key})`
  if (busy) button.setAttribute('aria-busy', 'true')
  return button
}

// A press: ask first, then run. A press that can't run says why.
function press(actionId, ticketId) {
  const action = actionById(actionId)
  const why = whyNot(action, ticketId)
  if (why) return toast({ text: why, tone: 'warning' })
  if (action.id === 'answer') return focusReply(ticketId) // it needs the text first: the field has it
  if (busy) return toast({ text: 'The last action is still running.', tone: 'warning' })
  if (action.id === 'new-ticket') return openNewTicket(action)
  const tickets = ticketsFor(action, ticketId)
  // A question followed by a blank line and more (ship: the stack plan and its commands) shows the rest as is.
  const text = sentence(action, tickets)
  const cut = text.indexOf('\n\n')
  ask(cut < 0 ? text : text.slice(0, cut), labelOf(action), () => act(action, tickets), cut < 0 ? '' : text.slice(cut + 2))
}

// The sheet: the question, and under it, when there is one, what it will run exactly.
function ask(text, ok, run, detail = '') {
  $('confirm-text').textContent = text
  $('confirm-detail').textContent = detail
  $('confirm-detail').hidden = !detail
  $('confirm-ok').textContent = ok
  confirmed = run
  $('confirm').returnValue = ''
  $('confirm').showModal()
  $('confirm-ok').focus()
}

// An answer to a ticket's planner: the sheet quotes it, then it goes to /act as the action's input.
function sendReply(ticketId, text) {
  const action = actionById('answer')
  const why = whyNot(action, ticketId)
  if (why) return toast({ text: why, tone: 'warning' })
  const reply = String(text || '').trim()
  if (!reply) return focusReply(ticketId, 'Type an answer first.')
  if (busy) return toast({ text: 'The last action is still running.', tone: 'warning' })
  const input = textInput(action)
  ask(`“${reply}”\n\n${sentence(action, [ticketId])}`, 'Send', async () => {
    replies.delete(ticketId) // before the redraw the answer brings, so a field still on offer starts empty
    const answer = await act(action, [ticketId], { [input ? input.name : 'answer']: reply })
    if (!(answer && answer.ok)) {
      replies.set(ticketId, reply) // refused: the text is still there to fix
      drawn.delete('attention')
      drawAttention()
    }
  })
}

// The answer field of a ticket's question, focused; with a hint when there is one.
function focusReply(ticketId, hint) {
  if (ticketOf(shownLoc)) closeDrawer()
  const field = ticketId && document.querySelector(`#attention-list textarea[data-reply-for="${CSS.escape(ticketId)}"]`)
  if (!field) return toast({ text: 'Pick a question in Needs you first.', tone: 'warning' })
  field.focus()
  field.scrollIntoView({ block: 'nearest' })
  if (hint) toast({ text: hint, tone: 'warning' })
}

// --- a new ticket ---------------------------------------------------------------------------------

function fieldNode(input) {
  const [name, cap] = FIELDS[input.name] || [input.name, 0]
  const label = el('label', '', name)
  const field = el(input.kind === 'markdown' ? 'textarea' : 'input')
  if (field.tagName === 'INPUT') field.type = 'text'
  field.name = input.name
  field.dataset.kind = input.kind
  field.autocomplete = 'off'
  if (input.placeholder) field.placeholder = input.placeholder
  if (input.required) field.required = true
  if (cap) field.maxLength = cap
  return add(label, field)
}

// The form, its fields built from the action's inputs; what was typed stays until it is added.
function openNewTicket(action) {
  const box = $('new-ticket-fields')
  if (changed('new-ticket-fields', list(action.inputs))) box.replaceChildren(...list(action.inputs).map(fieldNode))
  $('new-ticket').returnValue = ''
  $('new-ticket').showModal()
  const first = box.querySelector('input, textarea')
  if (first) first.focus()
}

function typedValues() {
  const out = {}
  for (const f of $('new-ticket-fields').querySelectorAll('input, textarea')) {
    out[f.name] = f.dataset.kind === 'labels' ? f.value.split(',').map(x => x.trim()).filter(Boolean) : f.value.trim()
  }
  return out
}

// Cancel is a plain button, so Enter in a field submits the form (and its required title is checked).
$('new-ticket-cancel').addEventListener('click', () => $('new-ticket').close('cancel'))

$('new-ticket').addEventListener('close', () => {
  const action = actionById('new-ticket')
  if ($('new-ticket').returnValue !== 'ok' || !action) return restoreFocus()
  const typed = typedValues()
  if (!typed.title) return toast({ text: 'Type a title first.', tone: 'warning' })
  const text = String(action.confirm || `${action.label}?`).split('“the ticket”').join(`“${typed.title}”`)
  ask(text, 'Add', async () => {
    const answer = await act(action, [], typed)
    if (answer && answer.ok) {
      for (const f of $('new-ticket-fields').querySelectorAll('input, textarea')) f.value = ''
      if (answer.created && typeof answer.created.id === 'string') {
        pendingOpen = { id: answer.created.id, until: Date.now() + 60000 }
        openPending()
      }
    } else if (!busy) openNewTicket(action) // refused: the form is back with what was typed, to fix
  })
})

// The drawer of the ticket just added, once the board has it (the tracker is read again after a create).
function openPending() {
  if (!pendingOpen) return
  if (Date.now() > pendingOpen.until) pendingOpen = null
  else if (ticketById(pendingOpen.id)) {
    const id = pendingOpen.id
    pendingOpen = null
    openTicket(id)
  }
}

$('confirm').addEventListener('close', () => {
  const run = confirmed
  confirmed = null
  if ($('confirm').returnValue === 'ok' && run) run()
  restoreFocus()
})

async function act(action, tickets, input) {
  busy = true
  drawActions()
  toast({ text: `${action.label}…`, tone: 'dim' }, true)
  // ship: what its sheet showed, so that the server runs it only if it still shows the same
  const body = action.confirms ? { action: action.id, tickets, confirms: action.confirms } : { action: action.id, tickets }
  const answer = await send('/act', input ? { ...body, input } : body)
  busy = false
  if (answer.data && answer.data.board) apply(answer.data, true)
  const notice = answer.data && answer.data.notice
  // a refusal carries its own reason as the notice; a failed fetch or a plain-text answer says why in words
  if (notice && notice.text) toast(notice)
  else toast({ text: answer.text || 'The action did not answer.', tone: 'error' })
  if (answer.data && answer.data.ok) selected.clear()
  drawAll()
  return answer.data || null
}

// --- the header ---------------------------------------------------------------------------------

function drawHeader() {
  const p = (board && board.project) || {}
  const sprint = p.sprint || {}
  if (!changed('header', p)) return
  $('project').textContent = p.name || 'supersprint'
  document.title = p.name ? `${p.name} · board` : 'supersprint board'
  const bits = [sprint.name, sprint.start && sprint.end ? `${sprint.start} – ${sprint.end}` : '', sprint.goal]
  $('sprint').textContent = bits.filter(Boolean).join(' · ')
}

function drawActions() {
  const boardActions = list(board && board.actions).filter(a => a.scope === 'board')
  if (changed('actions', [boardActions, [...selected], busy])) {
    $('actions').replaceChildren(...boardActions.map(a => actionButton(a, null)))
  }
}

// --- the job strip ------------------------------------------------------------------------------

function drawStrip() {
  const g = board.glance || {}
  const jobs = list(board.jobs)
  const job = jobs.find(j => j.id === g.jobId) || null
  const last = list(board.history)[0] || null
  const minute = Math.floor((board.nowMs || 0) / 60000)
  if (!changed('strip', [g, job && { ...job, log: null, usage: null }, last, minute])) return
  const strip = $('strip')
  const state = String(g.state || 'idle').replace(/[^a-z-]/g, '')
  strip.className = `strip state-${state}`
  const main = el('div', 'main')
  const side = el('div', 'side')
  if (g.state === 'idle' && !job) {
    add(main, el('p', 'headline', 'Nothing running'))
    const meta = el('div', 'meta')
    add(meta, el('span', '', g.headline))
    if (last) {
      const when = last.finishedMs || last.startedMs
      add(meta, el('span', '', `Last: ${last.title || last.id} · ${last.outcome}${when ? ` · ${day(when)}` : ''}`))
    }
    add(main, meta)
  } else {
    add(main, el('p', 'headline', g.headline || (job && job.title) || ''))
    const meta = el('div', 'meta')
    if (job) {
      let line = job.kind ? job.kind[0].toUpperCase() + job.kind.slice(1) : 'Job'
      if (typeof job.startedMs === 'number') {
        const end = typeof job.finishedMs === 'number' ? job.finishedMs : board.nowMs
        line += ` · ${typeof job.finishedMs === 'number' ? 'took' : 'for'} ${duration(end - job.startedMs)}`
      }
      add(meta, el('span', '', line))
    }
    if (g.state === 'quiet') add(meta, el('span', 'hint', 'No progress for a while'))
    if (g.state === 'stopped') add(meta, el('span', 'hint', 'The runner stopped'))
    add(main, meta)
    if (job && list(job.phases).length) {
      const phases = el('div', 'phases')
      for (const ph of job.phases) {
        const span = el('span', `phase${ph.total && ph.done >= ph.total ? ' done' : ''}`)
        add(span, el('span', 'quiet', `${ph.name} `), el('b', '', `${ph.done}/${ph.total}`))
        phases.appendChild(span)
      }
      add(main, phases)
    }
  }
  if (g.needsYou) add(side, el('span', 'needs', `${g.needsYou} need${g.needsYou === 1 ? 's' : ''} you`))
  if (typeof g.etaMs === 'number' && g.etaMs > 0) add(side, el('span', 'eta', `about ${duration(g.etaMs)} left`))
  if (g.progress && g.progress.total) add(side, el('span', 'quiet', `${g.progress.done} of ${g.progress.total} steps`))
  const kids = [main, side]
  if (g.progress && g.progress.total) {
    const bar = el('div', 'progress')
    const fill = el('div', 'fill')
    fill.style.width = `${Math.max(0, Math.min(100, (100 * g.progress.done) / g.progress.total))}%`
    bar.setAttribute('role', 'progressbar')
    bar.setAttribute('aria-valuemin', '0')
    bar.setAttribute('aria-valuemax', String(g.progress.total))
    bar.setAttribute('aria-valuenow', String(g.progress.done))
    bar.appendChild(fill)
    kids.push(bar)
  }
  strip.replaceChildren(...kids)
}

function drawErrors() {
  const errors = list(board.errors).filter(e => typeof e === 'string' && e)
  if (!changed('errors', errors)) return
  $('errors').replaceChildren(...errors.map(e => el('div', '', e)))
  $('errors').hidden = !errors.length
}

// --- needs you ----------------------------------------------------------------------------------

// The first failing check's first failing line, for checks that still fail.
function failingLine(ticketId) {
  const t = ticketById(ticketId)
  const check = list(t && t.attention && t.attention.checks).find(c => c && !c.ok)
  if (!check) return ''
  const lines = String(check.tail || '').split('\n').map(s => s.trim()).filter(Boolean)
  return lines.find(s => /fail|error|assert/i.test(s)) || lines[lines.length - 1] || check.cmd || ''
}

// A question's answer: a button per option and a text field with Send, while the board offers the
// answer; the answer already sent, when there is one.
function replyNodes(item) {
  const out = []
  const sent = item.answer && typeof item.answer.text === 'string' ? item.answer : null
  if (sent) out.push(el('div', 'sent', `Answer sent: “${sent.text}” · the planner picks it up`))
  if (!item.ticketId || !list(item.actions).includes('answer')) return out
  const action = actionById('answer')
  const input = textInput(action)
  const box = el('div', 'reply')
  const options = list(item.options).filter(o => typeof o === 'string' && o)
  if (options.length) {
    const row = el('div', 'options')
    for (const o of options) {
      const b = el('button', 'option', o)
      b.type = 'button'
      b.dataset.reply = o
      b.dataset.ticket = item.ticketId
      row.appendChild(b)
    }
    box.appendChild(row)
  }
  const form = el('div', 'reply-field')
  const field = el('textarea')
  field.rows = 2
  field.maxLength = 2000
  field.placeholder = (input && input.placeholder) || 'Your answer'
  field.setAttribute('aria-label', `Answer ${refOf(item.ticketId)}`)
  field.dataset.replyFor = item.ticketId
  field.value = replies.get(item.ticketId) || ''
  const go = el('button', 'primary', 'Send')
  go.type = 'button'
  go.dataset.send = item.ticketId
  if (busy) go.setAttribute('aria-busy', 'true')
  add(form, field, go)
  box.appendChild(form)
  out.push(box)
  return out
}

function drawAttention() {
  const items = list(board.attention)
  const minute = Math.floor((board.nowMs || 0) / 60000)
  if (!changed('attention', [items, minute, busy, items.map(i => i.ticketId && ticketById(i.ticketId))])) return
  $('attention').hidden = !items.length
  // the band is rebuilt on every change and every minute: the answer being typed, and its focus, stay
  const active = document.activeElement
  const typing = active && active.dataset && active.dataset.replyFor
  const caret = typing ? [active.selectionStart, active.selectionEnd] : null
  $('attention-list').replaceChildren(...items.map(item => {
    const li = el('li')
    li.dataset.kind = String(item.kind || '')
    add(li, el('div', 'title', item.title))
    const buttons = el('div', 'actions')
    for (const id of list(item.actions)) {
      const action = actionById(id)
      if (action && !textInput(action)) buttons.appendChild(actionButton(action, item.ticketId || null))
    }
    if (item.ticketId) {
      const open = el('button', 'open', 'Open')
      open.type = 'button'
      open.dataset.open = item.ticketId
      buttons.appendChild(open)
    }
    add(li, buttons)
    if (item.detail) add(li, el('div', 'detail', item.detail))
    if (item.kind === 'checks-failed' && item.ticketId) {
      const line = failingLine(item.ticketId)
      if (line) add(li, el('div', 'failing', line))
    }
    if (item.kind === 'question') add(li, ...replyNodes(item))
    add(li, el('div', 'since', waited(item.sinceMs)))
    return li
  }))
  if (typing) {
    const field = document.querySelector(`#attention-list textarea[data-reply-for="${CSS.escape(typing)}"]`)
    if (field) {
      field.focus({ preventScroll: true })
      field.setSelectionRange(caret[0], caret[1])
    }
  }
}

// --- the columns --------------------------------------------------------------------------------

function columnsOnce() {
  if ($('columns').children.length) return
  for (const [key, name] of COLUMNS) {
    const col = el('section', 'column')
    col.dataset.col = key
    const h = el('h2')
    add(h, el('span', '', name), el('span', 'count', '0'))
    const cards = el('ul', 'cards')
    cards.setAttribute('aria-label', name)
    add(col, h, cards, el('p', 'empty', 'Nothing here'))
    $('columns').appendChild(col)
  }
}

function dots(pipeline, labelled) {
  const box = el('span', labelled ? 'pipeline' : 'dots')
  for (const [key, name] of STAGES) {
    const state = DOTS.has(pipeline[key]) ? pipeline[key] : 'todo'
    const dot = el('span', `dot ${state}`)
    dot.title = `${name}: ${state}`
    if (labelled) {
      const stage = el('span', 'stage')
      add(stage, dot, el('span', '', name), el('span', 'quiet', state))
      box.appendChild(stage)
    } else box.appendChild(dot)
  }
  if (!labelled) box.setAttribute('aria-label', STAGES.map(([k, n]) => `${n} ${pipeline[k] || 'todo'}`).join(', '))
  return box
}

function cardContent(node, t, shipped) {
  const l1 = el('div', 'line1')
  add(l1, el('span', 'id', refOf(t.id)))
  if (t.risk === 'high') add(l1, el('span', 'flag risk', 'High risk'))
  if (t.attention) add(l1, el('span', 'flag needs', 'Needs you'))
  if (selected.has(t.id)) add(l1, el('span', 'flag picked', 'Selected'))
  if (t.run && t.run.pipeline) add(l1, dots(t.run.pipeline, false))
  const kids = [l1, el('div', 'title', t.title)]
  if (list(t.labels).length) {
    const labels = el('div', 'labels')
    for (const label of t.labels) labels.appendChild(el('span', 'label', label))
    kids.push(labels)
  }
  if (t.statusLine) kids.push(el('div', 'status', t.statusLine))
  if (t.pr && typeof t.pr.number === 'number' && !String(t.statusLine || '').includes(`#${t.pr.number}`)) {
    kids.push(el('div', 'status', `PR #${t.pr.number} · ${t.pr.state || ''}`))
  }
  const waits = list(t.blockedBy).filter(b => !shipped.has(b))
  if (waits.length) kids.push(el('div', 'after', `after ${waits.map(refOf).join(', ')}`))
  const moves = list(t.actions).filter(id => MOVE_WORDS[id]).map(actionById).filter(Boolean)
  if (moves.length) {
    kids.push(add(el('div', 'moves'), ...moves.map(a => {
      const button = actionButton(a, t.id)
      button.setAttribute('aria-label', button.textContent)
      button.textContent = MOVE_WORDS[a.id]
      return button
    })))
  }
  node.replaceChildren(...kids)
}

function cardNode(t) {
  const node = el('li', 'card')
  node.tabIndex = 0
  node.dataset.id = t.id
  return node
}

// The cards, kept by ticket id: a changed card is drawn again in its own node, a card that changed
// column is moved (and marked, so it arrives visibly), and the rest stay where they are.
function drawColumns() {
  columnsOnce()
  const tickets = list(board.tickets)
  const shipped = new Set(tickets.filter(t => t.column === 'shipped').map(t => t.id))
  const open = ticketOf(shownLoc)
  const active = document.activeElement
  const keep = new Set()
  const byColumn = new Map(COLUMNS.map(([key]) => [key, []]))
  for (const t of tickets) {
    if (!byColumn.has(t.column)) continue
    keep.add(t.id)
    let entry = cards.get(t.id)
    if (!entry) {
      entry = { node: cardNode(t), json: '', column: t.column }
      cards.set(t.id, entry)
    } else if (entry.column !== t.column) {
      entry.node.classList.remove('moved')
      void entry.node.offsetWidth // restart the arrival
      entry.node.classList.add('moved')
      entry.column = t.column
    }
    const blockersShipped = list(t.blockedBy).map(b => shipped.has(b))
    const json = JSON.stringify([t, selected.has(t.id), blockersShipped])
    if (json !== entry.json) {
      entry.json = json
      cardContent(entry.node, t, shipped)
      entry.node.setAttribute('aria-label', `${refOf(t.id)} ${t.title}${t.statusLine ? `, ${t.statusLine}` : ''}`)
    }
    entry.node.classList.toggle('selected', selected.has(t.id))
    entry.node.classList.toggle('needs', !!t.attention)
    entry.node.classList.toggle('open', t.id === open)
    byColumn.get(t.column).push(entry.node)
  }
  for (const [id, entry] of cards) {
    if (keep.has(id)) continue
    entry.node.remove()
    cards.delete(id)
  }
  for (const col of $('columns').children) {
    const nodes = byColumn.get(col.dataset.col) || []
    const ul = col.querySelector('.cards')
    nodes.forEach((node, i) => {
      if (ul.children[i] !== node) ul.insertBefore(node, ul.children[i] || null)
    })
    col.querySelector('.count').textContent = String(nodes.length)
    col.querySelector('.empty').hidden = nodes.length > 0
  }
  if (active && active.classList && active.classList.contains('card') && document.activeElement !== active && active.isConnected) {
    active.focus({ preventScroll: true }) // a moved node loses the focus
  }
}

// --- the drawer ---------------------------------------------------------------------------------

function section(title, ...kids) {
  const sec = el('section')
  add(sec, el('h3', '', title), ...kids)
  return sec
}

function diffPre(text) {
  const pre = el('pre', 'diff')
  for (const line of String(text).split('\n')) {
    let cls = ''
    if (line.startsWith('+++') || line.startsWith('---') || line.startsWith('diff --git') || line.startsWith('index ')) cls = 'meta'
    else if (line.startsWith('+')) cls = 'add'
    else if (line.startsWith('-')) cls = 'del'
    else if (line.startsWith('@@')) cls = 'hunk'
    pre.appendChild(el('span', cls, `${line}\n`))
  }
  return pre
}

function webLink(href, text) {
  if (!isWeb(href)) return el('span', '', text)
  const a = el('a', '', text)
  a.href = href
  a.target = '_blank'
  a.rel = 'noopener noreferrer'
  return a
}

function table(head, rows) {
  const tbl = el('table')
  const tr = el('tr')
  for (const h of head) tr.appendChild(el('th', '', h))
  tbl.appendChild(tr)
  for (const r of rows) {
    const row = el('tr')
    for (const c of r) row.appendChild(c instanceof Node ? add(el('td'), c) : el('td', '', c ?? ''))
    tbl.appendChild(row)
  }
  return tbl
}

function stepNode(s) {
  const li = el('li')
  const mark = { done: '✓', failed: '✕', running: '●', waiting: '…' }[s.state] || '·'
  add(li, el('span', `state-${String(s.state).replace(/[^a-z]/g, '')}`, mark))
  const name = el('span', '', s.name)
  if (s.marks && typeof s.marks.total === 'number') name.textContent += ` · ${s.marks.done} of ${s.marks.total}`
  add(li, name)
  let when = clock(s.startMs)
  if (typeof s.startMs === 'number' && typeof s.endMs === 'number') when += ` · ${duration(s.endMs - s.startMs)}`
  else if (s.state === 'running' && typeof s.startMs === 'number') when = `since ${when}`
  add(li, el('span', 'when', when))
  const more = [s.result, s.reason, s.note].filter(Boolean).join(' · ')
  if (more) add(li, el('span', 'more', more))
  return li
}

function findingNode(f) {
  const div = el('div', 'finding')
  const head = el('div', 'head')
  add(head, el('span', `sev-${String(f.severity).replace(/[^a-z]/g, '')}`, f.severity),
    el('span', '', f.lens), el('span', 'mono', f.file ? `${f.file}${f.line ? `:${f.line}` : ''}` : ''),
    el('span', `st-${String(f.status).replace(/[^a-z]/g, '')}`, f.status))
  add(div, head, el('div', '', f.issue))
  if (f.evidence) add(div, el('div', 'evidence', f.evidence))
  return div
}

function drawerSections(t, detail) {
  const out = []
  const run = t.run || null
  const flags = el('div', 'flags')
  add(flags, el('span', 'label', (COLUMNS.find(c => c[0] === t.column) || [0, t.column])[1]))
  if (t.risk === 'high') add(flags, el('span', 'flag risk', 'High risk'))
  for (const label of list(t.labels)) add(flags, el('span', 'label', label))
  if (t.statusLine) add(flags, el('span', 'quiet', t.statusLine))
  out.push(flags)

  if (t.attention) {
    const box = el('div', 'attn')
    add(box, el('div', 'text', t.attention.text), el('div', 'quiet', waited(t.attention.sinceMs)))
    for (const c of list(t.attention.checks)) {
      const head = el('div', 'mono')
      add(head, el('span', c.ok ? 'check-ok' : 'check-failed', c.ok ? '✓ ' : '✕ '), el('span', '', c.cmd))
      add(box, head)
      if (c.tail) add(box, el('pre', '', c.tail))
    }
    out.push(section('Needs you', box))
  }
  if (run && run.pipeline) out.push(section('Pipeline', dots(run.pipeline, true)))
  if (run && list(run.steps).length) {
    const ol = el('ol', 'timeline')
    for (const s of run.steps) ol.appendChild(stepNode(s))
    out.push(section('Timeline', ol))
  }
  if (list(t.findings).length) {
    const box = el('div')
    for (const f of t.findings) box.appendChild(findingNode(f))
    out.push(section('Findings', box))
  }
  if (t.handoff) {
    const box = el('div')
    if (t.handoff.prTitle) add(box, el('div', '', `PR title: ${t.handoff.prTitle}`))
    if (t.handoff.commitMessage) add(box, el('div', 'mono', t.handoff.commitMessage))
    if (list(t.handoff.prChanges).length) {
      const ul = el('ul')
      for (const c of t.handoff.prChanges) ul.appendChild(el('li', '', c))
      add(box, ul)
    }
    out.push(section('Handoff', box))
  }
  if (detail && detail.handoff) out.push(section('Handoff note', el('div', 'text', detail.handoff)))
  if (detail && detail.plan && (detail.plan.summary || list(detail.plan.files).length)) {
    const box = el('div')
    if (detail.plan.summary) add(box, el('div', 'text', detail.plan.summary))
    if (list(detail.plan.files).length) add(box, el('div', 'mono quiet', detail.plan.files.join('  ')))
    out.push(section('Plan', box))
  }
  if (detail && list(detail.rounds).length) {
    const ul = el('ul')
    for (const r of detail.rounds) {
      const fs = list(r.findings)
      const kept = fs.filter(f => !f.refuted).length
      let text = `Round ${Number(r.round) + 1}: ${kept} finding${kept === 1 ? '' : 's'}`
      if (fs.length > kept) text += `, ${fs.length - kept} refuted`
      if (r.fix && r.fix.summary) text += ` · fix: ${r.fix.summary}`
      ul.appendChild(el('li', '', text))
    }
    out.push(section('Review rounds', ul))
  }
  if (t.description) out.push(section('Ticket', el('div', 'text', t.description)))
  const pr = t.pr
  const prUrl = detail && isWeb(detail.pr) ? detail.pr : null
  if (pr || prUrl) {
    const text = pr ? `#${pr.number} ${pr.title || ''} · ${pr.state || ''}` : prUrl
    const box = el('div')
    add(box, webLink(prUrl, text))
    if (pr && pr.branch) add(box, el('div', 'mono quiet', pr.branch))
    out.push(section('Pull request', box))
  }
  if (detail && (detail.branch || detail.commit || detail.diffStat)) {
    const box = el('div')
    const where = [detail.branch, detail.commit].filter(Boolean).join(' @ ')
    if (where) add(box, el('div', 'mono', where))
    if (detail.diffStat) add(box, el('pre', '', detail.diffStat))
    out.push(section('Changes', box))
  } else if (run && run.diff) {
    out.push(section('Changes', el('div', '', `${run.diff.files} files · +${run.diff.added} −${run.diff.removed}`)))
  }

  if (run && list(run.agents).length) {
    const rows = run.agents.map(a => [a.label, a.tool, a.model || '',
      typeof a.contextUsed === 'number' ? `${Math.round(a.contextUsed * 100)}%` : '',
      typeof a.tokens === 'number' ? a.tokens.toLocaleString() : '',
      typeof a.costUsd === 'number' ? `$${a.costUsd.toFixed(2)}` : ''])
    out.push(details('agents', 'Agents', table(['Agent', 'Tool', 'Model', 'Context', 'Tokens', 'Cost'], rows)))
  }
  if (detail && detail.diff) out.push(details('diff', 'Diff', diffPre(detail.diff)))
  const job = run && list(board.jobs).find(j => j.id === run.jobId)
  if (job && (job.usage || list(job.log).length)) {
    const box = el('div')
    if (job.usage) {
      const bits = [typeof job.usage.tokens === 'number' ? `${job.usage.tokens.toLocaleString()} tokens` : '',
        typeof job.usage.costUsd === 'number' ? `$${job.usage.costUsd.toFixed(2)}` : '']
      if (bits.some(Boolean)) add(box, el('div', '', bits.filter(Boolean).join(' · ')))
    }
    if (list(job.log).length) add(box, el('pre', '', job.log.join('\n')))
    out.push(details('job', `The run: ${job.title || job.id}`, box))
  }
  return out
}

function details(key, title, body) {
  const d = el('details')
  d.dataset.key = key
  add(d, el('summary', '', title), body)
  return d
}

function drawDrawer() {
  const id = ticketOf(shownLoc)
  const t = id ? ticketById(id) : null
  const drawer = $('drawer')
  if (!t) {
    drawer.hidden = true
    drawn.delete('drawer')
    return
  }
  const detail = drawerData && drawerData.ticketId === t.id ? drawerData.detail : null
  const job = t.run && list(board.jobs).find(j => j.id === t.run.jobId)
  const minute = t.attention ? Math.floor((board.nowMs || 0) / 60000) : 0
  if (changed('drawer-actions', [t.id, list(t.actions).map(actionById), busy])) {
    $('drawer-actions').replaceChildren(...list(t.actions).map(actionById).filter(Boolean).map(a => actionButton(a, t.id)))
  }
  const wasHidden = drawer.hidden
  drawer.hidden = false
  if (!changed('drawer', [t, detail, job && { log: job.log, usage: job.usage, title: job.title }, minute])) return
  $('drawer-id').textContent = refOf(t.id)
  $('drawer-title').textContent = t.title
  const body = $('drawer-body')
  const open = new Set([...body.querySelectorAll('details[open]')].map(d => d.dataset.key))
  const scroll = drawer.scrollTop
  body.replaceChildren(...drawerSections(t, detail))
  for (const d of body.querySelectorAll('details')) if (open.has(d.dataset.key)) d.open = true
  if (!wasHidden) drawer.scrollTop = scroll
  else drawer.scrollTop = 0
}

// --- notices ------------------------------------------------------------------------------------

function toast(notice, stay = false) {
  const n = $('notice')
  clearTimeout(noticeTimer)
  n.textContent = notice.text || ''
  n.className = `notice ${toneClass(notice.tone)}`
  n.hidden = !notice.text
  if (!stay) noticeTimer = setTimeout(() => (n.hidden = true), notice.tone === 'error' ? 12000 : 6000)
}
$('notice').addEventListener('click', () => ($('notice').hidden = true))

// --- help ---------------------------------------------------------------------------------------

function drawHelp() {
  const rows = NAV.map(([k, what]) => [k, what])
  for (const a of list(board && board.actions)) {
    if (KEYS[a.id]) rows.push([KEYS[a.id], a.scope === 'ticket' ? `${a.label} (the focused card)` : labelOf(a)])
  }
  $('help-keys').replaceChildren(...rows.map(([k, what]) => {
    const tr = el('tr')
    add(tr, add(el('td'), el('kbd', '', k)), el('td', '', what))
    return tr
  }))
}

function toggleHelp() {
  const help = $('help')
  if (help.open) help.close()
  else {
    drawHelp()
    help.showModal()
  }
}
$('help-button').addEventListener('click', toggleHelp)
$('help').addEventListener('close', restoreFocus)

// --- the drawer's place in the address ----------------------------------------------------------

async function go(loc) {
  going++
  const answer = await send('/go', { at: loc })
  going--
  if (answer.data) apply(answer.data, true)
}

function openTicket(id) {
  const loc = locOf(id)
  if (ticketOf(shownLoc) === id && ticketOf(hashLoc()) === id) return
  focusId = id
  // One entry for the drawer: from one open card to another it is replaced, so back and Esc close it.
  if (ticketOf(hashLoc())) history.replaceState(history.state, '', hashOf(loc))
  else history.pushState({ opened: true }, '', hashOf(loc))
  shownLoc = loc
  drawAll()
  go(loc)
}

function closeDrawer() {
  if (!ticketOf(shownLoc) && !ticketOf(hashLoc())) return
  if (history.state && history.state.opened) {
    history.back() // the entry beneath is the board: back and Esc agree
    return
  }
  history.replaceState(null, '', hashOf(''))
  shownLoc = ''
  drawAll()
  go('')
}

window.addEventListener('popstate', () => {
  const loc = hashLoc()
  if (ticketOf(loc) === ticketOf(shownLoc)) return
  shownLoc = ticketOf(loc) ? loc : ''
  drawAll()
  go(loc)
})

// The server's location is the truth (a ticket that left the board closes its drawer); the address
// follows it, unless the person moved meanwhile.
function syncAddress(loc) {
  if (going) return
  shownLoc = loc
  if (ticketOf(loc) !== ticketOf(hashLoc())) history.replaceState(history.state, '', hashOf(loc))
}

// --- talking to the server ----------------------------------------------------------------------

function apply(data, force = false) {
  if (!data || typeof data.seq !== 'number' || !data.board) return
  if (data.seq < lastSeq || (data.seq === lastSeq && !force)) return
  lastSeq = data.seq
  board = data.board
  drawerData = data.drawer || null
  for (const id of [...selected]) {
    const t = ticketById(id)
    if (!t || t.column !== 'ready') selected.delete(id) // started, or gone: no longer picked
  }
  if (typeof data.location === 'string') syncAddress(data.location)
  const notice = data.notice && data.notice.text ? JSON.stringify(data.notice) : ''
  if (notice && notice !== lastNotice) toast(data.notice)
  lastNotice = notice
  drawAll()
  openPending()
}

function drawAll() {
  if (!board) return
  drawHeader()
  drawActions()
  drawStrip()
  drawErrors()
  drawAttention()
  drawColumns()
  drawDrawer()
}

function setStatus(text) {
  $('status').textContent = text
}

function connect() {
  clearTimeout(retry)
  const at = shownLoc || hashLoc()
  const query = ['view=board', tab ? `tab=${encodeURIComponent(tab)}` : '', `at=${encodeURIComponent(at)}`].filter(Boolean).join('&')
  source = new EventSource(`/events?${query}`)
  source.onmessage = e => {
    let data
    try {
      data = JSON.parse(e.data)
    } catch {
      return
    }
    if (data.tab && data.tab !== tab) {
      tab = data.tab
      lastSeq = 0 // a new session counts from the start
    }
    apply(data)
    setStatus('live')
  }
  source.onerror = () => {
    source.close()
    setStatus('reconnecting…')
    retry = setTimeout(connect, 1000)
  }
}

// A POST to the tab's session: { data } for a JSON answer (refusals with a notice too), else { text }.
async function send(path, body) {
  if (!tab) return { text: 'Not connected yet.' }
  try {
    const res = await fetch(path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      credentials: 'same-origin',
      body: JSON.stringify({ tab, ...body }),
    })
    if ((res.headers.get('Content-Type') || '').startsWith('application/json')) return { data: await res.json() }
    return { text: (await res.text()).trim() || `The server answered ${res.status}.` }
  } catch {
    setStatus('reconnecting…')
    return { text: 'The dashboard did not answer.' }
  }
}

// --- the person ---------------------------------------------------------------------------------

function restoreFocus() {
  const entry = focusId && cards.get(focusId)
  if (entry && entry.node.isConnected) entry.node.focus({ preventScroll: true })
}

document.addEventListener('input', e => {
  const id = e.target && e.target.dataset && e.target.dataset.replyFor
  if (id) replies.set(id, e.target.value)
})

document.addEventListener('keydown', e => {
  // in an answer field, Enter sends and Shift+Enter starts a new line
  const id = e.target && e.target.dataset && e.target.dataset.replyFor
  if (id && e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
    e.preventDefault()
    sendReply(id, e.target.value)
  }
})

document.addEventListener('click', e => {
  const button = e.target.closest('button')
  if (button && button.dataset.reply !== undefined && button.dataset.ticket) {
    e.preventDefault()
    return sendReply(button.dataset.ticket, button.dataset.reply)
  }
  if (button && button.dataset.send) {
    e.preventDefault()
    const field = document.querySelector(`#attention-list textarea[data-reply-for="${CSS.escape(button.dataset.send)}"]`)
    return sendReply(button.dataset.send, field ? field.value : '')
  }
  if (button && button.dataset.action) {
    e.preventDefault()
    return press(button.dataset.action, button.dataset.ticket || null)
  }
  if (button && button.dataset.open) return openTicket(button.dataset.open)
  if (e.target.closest('#drawer-close')) return closeDrawer()
  if (button || e.target.closest('a')) return
  const card = e.target.closest('.card')
  if (card && e.button === 0) {
    const sel = window.getSelection()
    if (sel && !sel.isCollapsed) return // selecting a card's text does not open it
    if (e.shiftKey || e.metaKey || e.ctrlKey) return pick(card.dataset.id)
    openTicket(card.dataset.id)
  }
})

document.addEventListener('focusin', e => {
  const card = e.target.closest && e.target.closest('.card')
  if (card) focusId = card.dataset.id
})

function pick(id) {
  const t = ticketById(id)
  if (!t || t.column !== 'ready') return toast({ text: 'Only a ready card can be selected.', tone: 'warning' })
  if (selected.has(id)) selected.delete(id)
  else selected.add(id)
  drawAll()
}

// Every card in reading order, column by column.
function cardGrid() {
  return [...$('columns').children].map(col => [...col.querySelectorAll('.card')])
}

function move(key) {
  const grid = cardGrid()
  const flat = grid.flat()
  if (!flat.length) return
  const current = focusId && cards.get(focusId) ? cards.get(focusId).node : null
  let next = null
  if (!current || !current.isConnected) next = flat[0]
  else if (key === 'next' || key === 'prev') {
    const i = flat.indexOf(current)
    next = flat[Math.max(0, Math.min(flat.length - 1, i + (key === 'next' ? 1 : -1)))]
  } else {
    const c = grid.findIndex(col => col.includes(current))
    const row = grid[c].indexOf(current)
    const step = key === 'right' ? 1 : -1
    for (let j = c + step; j >= 0 && j < grid.length; j += step) {
      if (grid[j].length) {
        next = grid[j][Math.min(row, grid[j].length - 1)]
        break
      }
    }
  }
  if (next) {
    focusId = next.dataset.id
    next.focus()
    next.scrollIntoView({ block: 'nearest', inline: 'nearest' })
  }
}

const MOVES = { j: 'next', ArrowDown: 'next', k: 'prev', ArrowUp: 'prev', h: 'left', ArrowLeft: 'left', l: 'right', ArrowRight: 'right' }

document.addEventListener('keydown', e => {
  if (e.key === '?' && $('help').open) {
    e.preventDefault()
    return $('help').close()
  }
  if (document.querySelector('dialog[open]')) return // a sheet has the keys; Esc closes it
  const t = e.target
  if (t && (t.isContentEditable || ['INPUT', 'TEXTAREA', 'SELECT'].includes(t.tagName))) return
  if (e.ctrlKey || e.metaKey || e.altKey) return
  if (t && ['BUTTON', 'A', 'SUMMARY'].includes(t.tagName) && (e.key === 'Enter' || e.key === ' ')) return
  const key = e.key
  const card = t && t.closest ? t.closest('.card') : null
  if (key === '?') {
    e.preventDefault()
    return toggleHelp()
  }
  if (key === 'Escape') {
    if (ticketOf(shownLoc)) {
      e.preventDefault()
      closeDrawer()
    }
    return
  }
  if (MOVES[key]) {
    e.preventDefault()
    return move(MOVES[key])
  }
  if (key === 'Enter' && card) {
    e.preventDefault()
    return openTicket(card.dataset.id)
  }
  if (key === ' ' && card) {
    e.preventDefault()
    return pick(card.dataset.id)
  }
  const id = Object.keys(KEYS).find(a => KEYS[a] === key)
  if (!id || !board) return
  const action = actionById(id)
  if (!action) return
  e.preventDefault()
  let target = card ? card.dataset.id : ticketOf(shownLoc) || focusId
  if (id === 'answer') {
    // the key goes to a question's field: the focused card's, else the first question on offer
    const asks = list(board.attention).filter(a => a.ticketId && list(a.actions).includes(id))
    if (!asks.some(a => a.ticketId === target)) target = asks.length ? asks[0].ticketId : target
  }
  press(id, action.scope === 'ticket' ? target : null)
})

connect()
