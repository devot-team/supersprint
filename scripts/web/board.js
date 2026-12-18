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
//
// Plan tickets (d) opens the same form for a brief and starts a plan job. Its planner's question is
// answered in the needs-you band, as a ticket's is (the answer-job action, sent with the job's id). Its
// drafts are cards of their own under the band, kept by draft id: accept (+), edit (e, the form, filled
// in) and drop (-) act on the focused draft, sent with its id; Add accepted to backlog (A) with the job's.

'use strict'

const COLUMNS = [
  ['backlog', 'Backlog', 'Nothing in the backlog'],
  ['ready', 'Ready', 'Nothing ready'],
  ['running', 'Running', 'Nothing running'],
  ['needs-you', 'Needs you', 'Nothing needs you'],
  ['to-ship', 'To ship', 'Nothing to ship'],
  ['shipped', 'Shipped', 'Nothing shipped yet'],
]
// a card's status line takes its column's colour, as drawn
const LINE_TONE = { running: 'accent', 'needs-you': 'warning', 'to-ship': 'ok', shipped: 'ok' }
// the job strip's pill: the glance's state in a word
const STATE_WORD = { idle: 'Idle', running: 'Running', quiet: 'Quiet', stopped: 'Stopped', finished: 'Finished', waiting: 'Waiting', failed: 'Failed' }
// the header's call to action, when it can run: the first of these is the green one
const PRIMARY = ['ship', 'start', 'build', 'resume']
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
  'plan-job': 'd',
  'answer-job': 'a',
  'accept-draft': '+',
  'drop-draft': '-',
  'edit-draft': 'e',
  'add-drafts': 'A',
}
// The form's fields, by input name: what each is called and how long it may be (as the server takes).
const FIELDS = {
  title: ['Title', 200],
  description: ['Description (Markdown)', 20000],
  labels: ['Labels, separated by commas', 0],
  brief: ['What should the tickets deliver?', 4000],
}
// The actions that open the form: its heading and its button.
const FORMS = {
  'new-ticket': ['New ticket', 'Add to the backlog'],
  'plan-job': ['Plan tickets', 'Start planning'],
  'edit-draft': ['Edit draft', 'Save'],
}
const DRAFT_STATUS = { proposed: 'Proposed', accepted: 'Accepted', edited: 'Edited', dropped: 'Dropped' }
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
let form = null // { actionId, target, key }: what the form is open for
let focusDraft = null // the draft card that has the keys
let focusArea = 'card' // where the keys were last: a ticket's card or a draft
const selected = new Set() // ready tickets picked for start and plan
let screen = 'board' // the tab shown: the board, or the plan job's drafts
const cards = new Map() // ticket id -> { node, json, column }
const drawn = new Map() // region -> the JSON it was drawn from, to skip what did not change
const replies = new Map() // reply key (a ticket id, or job:<id>) -> the answer being typed, kept across redraws of the band
const draftNodes = new Map() // draft id -> { node, json }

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

const draftById = id => list(board && board.drafts).find(d => d.id === id) || null
const draftsJob = () => (list(board && board.drafts)[0] || {}).jobId || null

// What a job-scope action can be offered on, by id: a draft, a plan job, the needs-you item of a job's question.
function jobThings(id) {
  return [
    draftById(id),
    list(board && board.jobs).find(j => j.id === id && j.kind === 'plan'),
    list(board && board.attention).find(a => a.jobId === id && !a.ticketId),
  ].filter(Boolean)
}

// A question's reply key: its ticket's id, or job:<id> for a plan job's; and back.
const replyKey = item => (item.ticketId ? item.ticketId : `job:${item.jobId}`)
const replyOf = key => (String(key).startsWith('job:') ? ['answer-job', key.slice(4)] : ['answer', key])

// The tickets an action is sent with: a ticket's own for a ticket action, the draft's or the plan job's
// id for a job action, the selected ready ones for an action that takes tickets (none selected: the
// server takes all of them), else none.
function ticketsFor(action, ticketId) {
  if (action.scope === 'ticket' || action.scope === 'job') return ticketId ? [ticketId] : []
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
  if (action.scope === 'job') {
    if (!ticketId) return action.enabled ? 'Pick a draft first.' : action.reason || 'It cannot run now.'
    if (jobThings(ticketId).some(x => list(x.actions).includes(action.id))) return null
    return action.enabled ? `Not for ${ticketId}.` : action.reason || 'It cannot run now.'
  }
  return action.enabled ? null : action.reason || 'It cannot run now.'
}

// The sentence the sheet asks: a ticket action's names its ticket; with some ready tickets
// selected, start and plan name those.
function sentence(action, tickets) {
  const text = action.confirm || `${action.label}?`
  if (action.scope === 'job') {
    const d = tickets.length === 1 ? draftById(tickets[0]) : null
    return d ? text.split('“the draft”').join(`“${d.title}”`) : text
  }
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
  if (action.id === 'answer-job') return focusReply(`job:${ticketId}`)
  if (busy) return toast({ text: 'The last action is still running.', tone: 'warning' })
  if (FORMS[action.id]) return openForm(action, ticketId)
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

// An answer to a planner (a ticket's, or a plan job's: `key` is job:<id>): the sheet quotes it, then it
// goes to /act as the action's input.
function sendReply(key, text) {
  const [actionId, id] = replyOf(key)
  const action = actionById(actionId)
  const why = whyNot(action, id)
  if (why) return toast({ text: why, tone: 'warning' })
  const reply = String(text || '').trim()
  if (!reply) return focusReply(key, 'Type an answer first.')
  if (busy) return toast({ text: 'The last action is still running.', tone: 'warning' })
  const input = textInput(action)
  ask(`“${reply}”\n\n${sentence(action, [id])}`, 'Send', async () => {
    replies.delete(key) // before the redraw the answer brings, so a field still on offer starts empty
    const answer = await act(action, [id], { [input ? input.name : 'answer']: reply })
    if (!(answer && answer.ok)) {
      replies.set(key, reply) // refused: the text is still there to fix
      drawn.delete('attention')
      drawAttention()
    }
  })
}

// The answer field of a question (by its reply key), focused; with a hint when there is one.
function focusReply(key, hint) {
  if (ticketOf(shownLoc)) closeDrawer()
  const field = key && document.querySelector(`#attention-list textarea[data-reply-for="${CSS.escape(key)}"]`)
  if (!field) return toast({ text: 'Pick a question in Needs you first.', tone: 'warning' })
  field.focus()
  field.scrollIntoView({ block: 'nearest' })
  if (hint) toast({ text: hint, tone: 'warning' })
}

// --- the form: a new ticket, a plan job's brief, an edited draft -----------------------------------

function fieldNode(input, value) {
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
  if (value !== undefined) field.value = Array.isArray(value) ? value.join(', ') : String(value || '')
  return add(label, field)
}

// The form, its fields built from the action's inputs. An edited draft's fields start from the draft;
// the others start empty, and what was typed stays until it is sent.
function openForm(action, target) {
  const draft = action.id === 'edit-draft' ? draftById(target) : null
  const key = JSON.stringify([action.id, target || null, list(action.inputs), draft])
  const box = $('form-fields')
  if (!form || form.key !== key || draft) {
    box.replaceChildren(...list(action.inputs).map(i => fieldNode(i, draft ? draft[i.name] : undefined)))
  }
  form = { actionId: action.id, target: target || null, key }
  const [title, ok] = FORMS[action.id]
  $('form-title').textContent = draft ? `${title} · ${draft.id}` : title
  $('form-ok').textContent = ok
  $('form').returnValue = ''
  $('form').showModal()
  const first = box.querySelector('input, textarea')
  if (first) first.focus()
}

function typedValues() {
  const out = {}
  for (const f of $('form-fields').querySelectorAll('input, textarea')) {
    out[f.name] = f.dataset.kind === 'labels' ? f.value.split(',').map(x => x.trim()).filter(Boolean) : f.value.trim()
  }
  return out
}

// Cancel is a plain button, so Enter in a field submits the form (and its required fields are checked).
$('form-cancel').addEventListener('click', () => $('form').close('cancel'))

$('form').addEventListener('close', () => {
  const action = form && actionById(form.actionId)
  if ($('form').returnValue !== 'ok' || !action) return restoreFocus()
  const typed = typedValues()
  const missing = list(action.inputs).find(i => i.required && !typed[i.name])
  if (missing) return toast({ text: `${(FIELDS[missing.name] || [missing.name])[0]} needs an answer first.`, tone: 'warning' })
  const tickets = ticketsFor(action, form.target)
  let text = sentence(action, tickets)
  if (typed.title) text = text.split('“the ticket”').join(`“${typed.title}”`).split('“the draft”').join(`“${typed.title}”`)
  const sent = form
  ask(text, FORMS[action.id][1], async () => {
    const answer = await act(action, tickets, typed)
    if (answer && answer.ok) {
      for (const f of $('form-fields').querySelectorAll('input, textarea')) f.value = ''
      form = null
      if (action.id === 'new-ticket' && answer.created && typeof answer.created.id === 'string') {
        pendingOpen = { id: answer.created.id, until: Date.now() + 60000 }
        openPending()
      }
    } else if (!busy) {
      form = sent
      $('form').returnValue = ''
      $('form').showModal() // refused: the form is back with what was typed, to fix
    }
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
  $('project').textContent = sprint.name || p.name || 'board'
  document.title = p.name ? `${p.name} · board` : 'supersprint board'
  const bits = [sprint.name && p.name ? p.name : '', sprint.start && sprint.end ? `${sprint.start} – ${sprint.end}` : '', sprint.goal]
  $('sprint').textContent = bits.filter(Boolean).join(' · ')
}

// The header offers what can run now, as drawn: the rest stay on their keys (and `?`), which say
// why they can't. The call to action (ship, start, build or resume) comes last, in green.
function drawActions() {
  const boardActions = list(board && board.actions).filter(a => a.scope === 'board' && !whyNot(a, null))
  if (changed('actions', [boardActions, [...selected], busy])) {
    const primary = PRIMARY.map(id => boardActions.find(a => a.id === id)).find(Boolean) || null
    const rest = boardActions.filter(a => a !== primary)
    $('actions').replaceChildren(...[...rest, ...(primary ? [primary] : [])].map(a => {
      const button = actionButton(a, null)
      if (a === primary) button.classList.add('primary')
      return button
    }))
  }
}

// --- Board and Drafts ---------------------------------------------------------------------------

function drawTabs() {
  const open = list(board.drafts).filter(d => !d.ticket && (d.status === 'proposed' || d.status === 'edited')).length
  const count = $('drafts-count')
  count.textContent = String(open)
  count.hidden = !open
  for (const b of $('tabs').querySelectorAll('button')) {
    if (b.dataset.screen === screen) b.setAttribute('aria-current', 'page')
    else b.removeAttribute('aria-current')
  }
  $('drafts').hidden = screen !== 'drafts'
  $('columns').hidden = screen !== 'board'
}

function showScreen(name) {
  if (name !== 'board' && name !== 'drafts') return
  screen = name
  if (board) drawTabs()
}

$('tabs').addEventListener('click', e => {
  const b = e.target.closest && e.target.closest('button[data-screen]')
  if (b) showScreen(b.dataset.screen)
})

// --- the job strip ------------------------------------------------------------------------------

function figure(name, value, cls = '') {
  const f = el('div', `figure ${cls}`)
  add(f, el('span', 'name', name), el('span', 'value', value))
  return f
}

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
  const kind = job && job.kind && job.kind !== 'sprint' ? job.kind[0].toUpperCase() + job.kind.slice(1) : ''
  const pill = el('div', 'pill')
  add(pill, el('span', 'light'), el('span', 'word', [kind, STATE_WORD[state] || 'Idle'].filter(Boolean).join(' · ')))
  const main = el('div', 'main')
  const titles = el('div', 'titles')
  if (g.state === 'idle' && !job) {
    add(titles, el('span', 'headline', 'Nothing running'))
    const bits = [String(g.headline || '').replace(/ · nothing running$/, '')] // the headline says it already
    if (last) {
      const when = last.finishedMs || last.startedMs
      bits.push(`last: ${last.title || last.id} · ${last.outcome}${when ? ` · ${day(when)}` : ''}`)
    }
    add(titles, el('span', 'meta', bits.filter(Boolean).join(' · ')))
  } else {
    add(titles, el('span', 'headline', (job && job.title) || g.headline || ''))
    const bits = []
    if (job && g.headline && g.headline !== job.title) bits.push(g.headline)
    if (job && typeof job.startedMs === 'number') {
      const end = typeof job.finishedMs === 'number' ? job.finishedMs : board.nowMs
      bits.push(`${typeof job.finishedMs === 'number' ? `finished ${clock(job.finishedMs)} · took` : `started ${clock(job.startedMs)} ·`} ${duration(end - job.startedMs)}`)
    }
    add(titles, el('span', 'meta', bits.join(' · ')))
    if (g.state === 'quiet') add(titles, el('span', 'hint', 'No progress for a while'))
    if (g.state === 'stopped') add(titles, el('span', 'hint', 'The runner stopped'))
  }
  add(main, titles)
  if (g.progress && g.progress.total) {
    const bar = el('div', 'progress')
    const fill = el('div', 'fill')
    fill.style.width = `${Math.max(0, Math.min(100, (100 * g.progress.done) / g.progress.total))}%`
    bar.setAttribute('role', 'progressbar')
    bar.setAttribute('aria-label', `${g.progress.done} of ${g.progress.total} steps`)
    bar.setAttribute('aria-valuemin', '0')
    bar.setAttribute('aria-valuemax', String(g.progress.total))
    bar.setAttribute('aria-valuenow', String(g.progress.done))
    bar.appendChild(fill)
    add(main, bar)
  }
  const kids = [pill, main]
  if (job && list(job.phases).length) {
    const figures = el('div', 'figures')
    for (const ph of job.phases) add(figures, figure(ph.name, `${ph.done}/${ph.total}`, ph.total && ph.done >= ph.total ? 'done' : ''))
    kids.push(figures)
  }
  if (typeof g.etaMs === 'number' && g.etaMs > 0) kids.push(figure('Time left', `about ${duration(g.etaMs)}`, 'eta'))
  if (g.needsYou) {
    const needs = el('div', 'needs-pill')
    add(needs, el('span', 'light'), el('span', 'word', `${g.needsYou} need${g.needsYou === 1 ? 's' : ''} you`))
    kids.push(needs)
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
  const key = replyKey(item)
  const [actionId] = replyOf(key)
  if (!list(item.actions).includes(actionId)) return out
  const action = actionById(actionId)
  const input = textInput(action)
  const box = el('div', 'reply')
  const options = list(item.options).filter(o => typeof o === 'string' && o)
  if (options.length) {
    const row = el('div', 'options')
    for (const o of options) {
      const b = el('button', 'option', o)
      b.type = 'button'
      b.dataset.reply = o
      b.dataset.replyKey = key
      row.appendChild(b)
    }
    box.appendChild(row)
  }
  const form = el('div', 'reply-field')
  const field = el('textarea')
  field.rows = 2
  field.maxLength = 2000
  field.placeholder = (input && input.placeholder) || 'Your answer'
  field.setAttribute('aria-label', item.ticketId ? `Answer ${refOf(item.ticketId)}` : 'Answer the planner')
  field.dataset.replyFor = key
  field.value = replies.get(key) || ''
  const go = el('button', 'primary', 'Send')
  go.type = 'button'
  go.dataset.send = key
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

// --- a plan job's drafts ------------------------------------------------------------------------

function draftContent(node, d) {
  const l1 = el('div', 'line1')
  add(l1, el('span', 'id', d.id))
  if (d.ticket && d.ticket.ref) add(l1, el('span', 'badge added', `Added as ${d.ticket.ref}`))
  else add(l1, el('span', `badge ${DRAFT_STATUS[d.status] ? d.status : ''}`, DRAFT_STATUS[d.status] || 'Proposed'))
  const kids = [l1, el('div', 'title', d.title)]
  if (d.why) kids.push(el('div', 'why', d.why))
  if (list(d.labels).length) {
    const labels = el('div', 'labels')
    for (const label of d.labels) labels.appendChild(el('span', 'label', label))
    kids.push(labels)
  }
  if (d.replaces) kids.push(el('div', 'rewrites', `Rewrites ${refOf(d.replaces)}`))
  if (list(d.blockedBy).length) kids.push(el('div', 'after', `After ${d.blockedBy.map(b => (/^draft-/.test(b) ? b : refOf(b))).join(', ')}`))
  const acts = list(d.actions).map(actionById).filter(Boolean)
  if (acts.length) kids.push(add(el('div', 'actions'), ...acts.map(a => actionButton(a, d.id))))
  node.replaceChildren(...kids)
}

// The drafts, kept by draft id like the cards: a changed one is drawn again in its own node.
function drawDrafts() {
  const drafts = list(board.drafts)
  const jobId = draftsJob()
  const job = list(board.jobs).find(j => j.id === jobId) || null
  $('drafts-none').hidden = drafts.length > 0
  if (changed('drafts-head', [job && job.title, job && job.actions, actionById('add-drafts'), busy])) {
    $('drafts-job').textContent = job ? job.title : ''
    const add_ = actionById('add-drafts')
    $('drafts-actions').replaceChildren(...(add_ && jobId ? [actionButton(add_, jobId)] : []))
  }
  const keep = new Set()
  const ul = $('drafts-list')
  drafts.forEach((d, i) => {
    keep.add(d.id)
    let entry = draftNodes.get(d.id)
    if (!entry) {
      const node = el('li', 'draft')
      node.tabIndex = 0
      node.dataset.draft = d.id
      entry = { node, json: '' }
      draftNodes.set(d.id, entry)
    }
    const json = JSON.stringify([d, busy, list(d.actions).map(actionById)])
    if (json !== entry.json) {
      entry.json = json
      draftContent(entry.node, d)
      entry.node.className = `draft status-${DRAFT_STATUS[d.status] ? d.status : 'proposed'}`
      entry.node.setAttribute('aria-label', `${d.id} ${d.title}, ${d.ticket ? `added as ${d.ticket.ref}` : d.status}`)
    }
    if (ul.children[i] !== entry.node) ul.insertBefore(entry.node, ul.children[i] || null)
  })
  for (const [id, entry] of draftNodes) {
    if (keep.has(id)) continue
    entry.node.remove()
    draftNodes.delete(id)
  }
}

// --- the columns --------------------------------------------------------------------------------

function columnsOnce() {
  if ($('columns').children.length) return
  for (const [key, name, none] of COLUMNS) {
    const col = el('section', 'column')
    col.dataset.col = key
    const h = el('h2')
    add(h, el('span', 'light'), el('span', 'name', name), el('span', 'count', '0'))
    const cards = el('ul', 'cards')
    cards.setAttribute('aria-label', name)
    add(col, h, cards, el('p', 'empty', none))
    $('columns').appendChild(col)
  }
}

// A card's pipeline: four bars, one per stage.
function bars(pipeline) {
  const box = el('span', 'bars')
  for (const [key] of STAGES) box.appendChild(el('span', `bar ${DOTS.has(pipeline[key]) ? pipeline[key] : 'todo'}`))
  box.setAttribute('role', 'img')
  box.setAttribute('aria-label', STAGES.map(([k, n]) => `${n} ${pipeline[k] || 'todo'}`).join(', '))
  return box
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
  const flags = el('span', 'flags')
  if (t.risk === 'high') add(flags, el('span', 'flag risk', 'High risk'))
  if (t.attention) add(flags, el('span', 'flag needs', 'Needs you'))
  if (selected.has(t.id)) add(flags, el('span', 'flag picked', 'Selected'))
  add(l1, el('span', 'id', refOf(t.id)), flags)
  const kids = [l1, el('div', 'title', t.title)]
  if (t.run && t.run.pipeline && t.column !== 'shipped') kids.push(bars(t.run.pipeline))
  let line = t.statusLine || ''
  if (t.pr && typeof t.pr.number === 'number' && !line.includes(`#${t.pr.number}`)) {
    line = [line, `PR #${t.pr.number} · ${t.pr.state || ''}`].filter(Boolean).join(' · ')
  }
  if (line) kids.push(el('div', `status ${toneClass(LINE_TONE[t.column] || '')}`, line))
  const row = el('div', 'labels')
  for (const label of list(t.labels)) row.appendChild(el('span', 'label', label))
  const waits = list(t.blockedBy).filter(b => !shipped.has(b))
  if (waits.length) row.appendChild(el('span', 'after', `After ${waits.map(refOf).join(', ')}`))
  if (row.children.length) kids.push(row)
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
    if (!KEYS[a.id] || (a.id === 'answer-job' && rows.some(r => r[0] === 'a'))) continue
    const what = a.scope === 'ticket' ? `${a.label} (the focused card)`
      : a.scope === 'job' && a.id !== 'add-drafts' && a.id !== 'answer-job' ? `${a.label} (the focused draft)` : labelOf(a)
    rows.push([KEYS[a.id], what])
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
  focusArea = 'card'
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
  drawTabs()
  drawStrip()
  drawErrors()
  drawAttention()
  drawDrafts()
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
  const entry = focusArea === 'draft' ? focusDraft && draftNodes.get(focusDraft) : focusId && cards.get(focusId)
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
  if (button && button.dataset.reply !== undefined && button.dataset.replyKey) {
    e.preventDefault()
    return sendReply(button.dataset.replyKey, button.dataset.reply)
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
  if (card) {
    focusId = card.dataset.id
    focusArea = 'card'
  }
  const draft = e.target.closest && e.target.closest('.draft')
  if (draft) {
    focusDraft = draft.dataset.draft
    focusArea = 'draft'
  }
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
  let target = card ? card.dataset.id : ticketOf(shownLoc) || focusId
  if (id === 'answer') {
    // the key goes to a question's field: the focused card's, else the first ticket question on offer, else a plan job's
    e.preventDefault()
    const asks = list(board.attention).filter(a => list(a.actions).includes(a.ticketId ? 'answer' : 'answer-job'))
    const item = asks.find(a => a.ticketId && a.ticketId === target) || asks.find(a => a.ticketId) || asks[0]
    if (!item) return press('answer', target) // says why
    return item.ticketId ? press('answer', item.ticketId) : press('answer-job', item.jobId)
  }
  const action = actionById(id)
  if (!action) return
  e.preventDefault()
  if (action.scope === 'job') {
    // a draft's key acts on the focused draft; Add accepted to backlog on the drafts' job
    const draft = t && t.closest ? t.closest('.draft') : null
    return press(id, id === 'add-drafts' ? draftsJob() : draft ? draft.dataset.draft : draftById(focusDraft) ? focusDraft : null)
  }
  press(id, action.scope === 'ticket' ? target : null)
})

connect()
