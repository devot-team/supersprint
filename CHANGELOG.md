# Changelog

All notable changes. Versions follow [semantic versioning](https://semver.org/); before 1.0, a
minor version can change configuration keys, and its entry says how to update.

## 0.13.0 (2026-12-18)

The board: run, watch and ship a sprint from the browser. It opens by itself when a sprint starts.

### Added

- **The dashboard starts with a run.** `run --detach` (what the sprint skill runs, and the board's
  Start) starts the web dashboard when none is running, opens the board in the browser, and names
  its address in its output; the sprint skill gives it to you. A dashboard already running is
  reused, and no page opens again. Turn it off with `"dashboard": {"autostart": false}` in the
  config, or `SUPERSPRINT_DASHBOARD=off` (CI); `"open": false` starts it without opening the page.

- **`supersprint.py board`: the board as data for the dashboard.** It prints the whole board as one
  JSON document: six columns (backlog, ready, running, needs you, to ship, shipped), each card with
  four pipeline dots and one status line in words ("Review round 1 · 2 of 3 lenses", "Stack 2 of 2 ·
  on #825"), the job strip, what needs you (failing checks with their output, a review that won't
  converge, a failed handoff, a planner's question, a stopped run), and the actions with the
  sentence each asks before it runs or the reason it can't. `tickets --board` lists every card on the
  tracker with its column.
- **The dashboard serves the board live and runs its actions.** A tab opened with `?view=board` gets
  the board on its event stream whenever it changes, and the drawer of the ticket at its address,
  with the ticket's plan, review rounds, agents, handoff note and diff, which follows the ticket
  while it moves. `POST /act` runs one of the board's actions by its id (start or plan the ready
  tickets, stop or resume the run, build the plans, stop a ticket, retry its handoff, mark it
  ready), only when the board just built offers it for those tickets, under the same local-only
  rules as every other request. `supersprint.py board --inputs` prints what the board reads besides
  the runs.
- **The dashboard opens on the board.** `supersprint serve` now shows one calm page: a job strip
  with the run's progress, phase counts and time left (or "Nothing running" and the last outcome),
  an amber band for everything that needs you with its actions right there, and six columns of
  cards (backlog, ready, running, needs you, to ship, shipped) with pipeline dots and one status
  line each. A card opens a drawer with the ticket's pipeline, timeline, findings, failing checks,
  handoff and text; agents, the diff and the run's log sit behind disclosures. Every action asks
  first in one sentence, says why when it can't run, and has a key (`?` lists them). The screen
  page is still there at `/screens` ("Classic view").
- **Answer a planner's question from the board.** A planner that needs a decision may now offer two
  to four short options with its question. The needs-you band shows them as buttons beside a text
  field, and `supersprint.py answer <run> <ticket> <text>` records the reply in the run folder. The
  ticket is then planned again with every question and answer in the planner's prompt, so a resume
  never asks the same thing twice. A live run picks the answer up itself, a stopped run resumes, and a
  finished run runs that ticket alone again (`run --resume <run> --only <id>`), leaving the other
  tickets' handoff notes as they are. The band says when an answer was sent.
- **Ship from the board as a job.** `supersprint.py ship [ids] [--squash] [--detach]` ships the
  ready tickets as one job. It builds the PR stacks, checks that nothing moved since the build, then
  runs each stack's push and PR commands, stopping a stack at its first failure. It marks each
  ticket whose pull request opened as shipped with its link and moves it to review. It writes a
  default PR body from the template unless one was written after the build. On the board, **Ship**
  (`u`) asks once. Its confirmation shows what `stack plan` says and the push and PR commands, with
  the commit and the lease the build fills in. The job publishes only those: when the stacks
  changed since the confirmation, the page or the job refuses and nothing is pushed. The job shows
  in the strip. `stack plan` now gives
  each stack those commands as `preview`. With `--hold` the job stops after the build, with the
  exact commands, and `ship --publish <job>` publishes it. The ship skill calls `ship --hold`, so it
  still shows the built commands before it asks.
- **New ticket and Move on the board.** `supersprint.py create --title=T [--desc=D] [--label L]...
  [--blocker ID]...` adds a ticket to the tracker's backlog column and prints `{id, ref, column}` as
  one JSON line. The file tracker supports it first: a new ticket takes `tracker.idPrefix` if set,
  else the prefix of the file's last ticket, numbered one past the highest with that prefix, and the
  file is written whole each time. On the board, **New ticket** (`n`) opens a form for the title,
  description and labels, asks once, and opens the new ticket's drawer; on GitHub, Jira and Trello
  it is disabled with the reason. A Backlog card moves to Ready (`]`) and a Ready card to the
  Backlog (`[`), from its drawer or the buttons it shows on hover, through `move`.
- **Plan jobs that draft tickets.** `supersprint.py plan [--detach] -- "<brief>"` starts a plan job in
  `runs/plan-<time>`: one planner reads the project brief, the Backlog and Ready tickets and your
  brief, and drafts at most 12 small tickets (title, why, description, labels, what each waits for,
  and the backlog ticket it rewrites, if any), which are capped and checked before they are kept.
  When the planner needs a decision it asks one question, answered with `answer <job> -- "<text>"`
  as a ticket's is; the job then drafts again with the answer. `draft <job> <draft> accept|edit|drop`
  records your decision on a draft, and `draft <job> --add` adds the accepted ones to the backlog in
  the order they wait on each other, rewriting a backlog ticket in place where a draft says so, and
  recording each new ticket against its draft, so running it again adds nothing twice. On the board,
  **Plan tickets** (`d`) takes the brief, the planner's question is answered in the needs-you band,
  and the drafts are cards under it with Accept (`+`), Edit (`e`) and Drop (`-`), and **Add accepted
  to backlog** (`A`).
- **`tracker.columns.backlog`** names the column new tickets go to and `move <id> backlog` moves to.
  The file tracker defaults to `Backlog`; the other trackers have no default, so New ticket and
  moving to the backlog stay off until it is set.
- **`supersprint.py tui`: the dashboard's screens in the terminal**, for tmux and SSH. It shows the
  same screens as `serve`, with the same keys, live. In a narrow terminal it drops cost, then tokens,
  the context bar and the model before it cuts names. It needs Textual (run it with
  `uv run --with textual`); without it, it says how to run it, and that `serve` needs nothing.

### Changed

- **The board looks as designed.** A warm dark page with serif type: the header offers only what can
  run now, with one green call to action; Board and Drafts tabs; a job strip with a state pill,
  progress, the four stages' counts and the time left; amber needs-you cards; columns with dashed
  empty states; and cards with a four-part pipeline bar and a status line in the column's colour.
- **The panel reads a run only through the run model.** Its ticket and agent drill-down asks
  `supersprint.py detail`, and its Board, Runs and Ship screens ask `supersprint.py factory`, so the
  panel, the dashboard and the CLI show the same numbers and words. The panel reads no run file but
  `snapshot.json`.

### How to update

1. Update the plugin from `/plugin`.
2. A dashboard that an older version started keeps running the old page: end it with
   `supersprint.py serve --stop`. The next sprint starts the new one.
3. Optional config keys: `dashboard` (`{"autostart": false}` keeps the dashboard from starting with
   a run, `{"open": false}` starts it without opening the browser) and, for the file tracker,
   `tracker.columns.backlog` (the board's Backlog column).

## 0.12.1 (2026-12-08)

### Fixed

- **ship** finds a ticket's own commit after you amended it and the tickets below it in place. Each
  ticket still sits on the old commit of the one below it, which is no branch tip any more, so ship
  stopped with "its own commits are unknown". It now reads where the old handoff commit sat.

## 0.12.0 (2026-12-07)

agent-loop is now **supersprint**, a Devōt project.

### Changed

- **New name.** The plugin, its marketplace and its commands are `supersprint`: the skills are
  `/supersprint:setup`, `/supersprint:sprint`, `/supersprint:ship` and `/supersprint:ingest`, the
  panel opens with `/supersprint-panel`, and the CLI is `scripts/supersprint.py`.
- **New home.** The repository is `devot-team/supersprint`. It stays open source under MIT;
  the copyright holder is now Devōt solutions d.o.o.
- Agent processes get `SUPERSPRINT=1` in their environment. `AGENT_LOOP=1` is still set too.
- **The panel's band and notifications follow the newest run.** Opening a past run from the Runs
  screen changes only the pane: the band keeps showing the live run, and its tickets are still
  announced.
- **The one-line band names the run's state.** A quiet run reads `quiet for 20m`, a stopped run
  `stopped · resume: supersprint.py run --resume <id> --detach` (in the error colour), and a finished
  run `finished · 1 ready · 1 needs you · 2 deferred`. A field with no text is left out, so the line
  never shows an empty field between separators. The line is in the warning colour while a ticket
  needs you or the run is quiet.
- **The "finished" notification carries the counts:** `Run <id> finished · 1 ready · 1 needs you`.
  A count of zero is left out, here and in the pane header.
- **What the panel announced is kept in session state.** A reload of the panel repeats no
  notification, and announces a ticket that came to need you while it reloaded.

### How to update

1. Remove the old plugin and add the new marketplace:
   `/plugin uninstall agent-loop`, then `/plugin marketplace add devot-team/supersprint` and
   `/plugin install supersprint@supersprint`.
2. Nothing to do in your projects. A new project's state goes in `.git/supersprint` (or
   `.supersprint/`), but a project that already has `.git/agent-loop` (or `.agent-loop/`) keeps
   using it: the CLI and the panel look for the new name first, then the old one. To move to the
   new name, rename the folder.

## 0.11.0 (2026-12-07)

One engine and four skills. Released together with the reworked panel.

### Changed

- **One engine everywhere.** Claude Code now runs the sprint with `agentloop.py run --detach`,
  the same Python runner as Codex, Cursor and the terminal. The Claude Code Workflow engine
  (`workflows/sprint.js`) and the `wf` command are gone. Follow a run in the agent-loop panel or
  with `/agent-loop:sprint status`.
- **Four skills: `setup`, `sprint`, `ship`, `ingest`.**
  - `ticket` is `sprint` with one id. A ticket you name runs even when it is blocked.
  - `status` is `/agent-loop:sprint status [run]`.
  - `brief` is gone: the session hook gives the brief, and names the commands to refresh it and
    to report on a run.

### Added

- A running run refreshes `heartbeat.json` in its run folder every few seconds, even during a
  long agent call. `agentloop.py status` (text and `--json`) reports the run's `liveness`:
  `running`, `quiet` (alive, nothing written for 10 minutes), `stopped` (no heartbeat and the
  runner is gone; it says how to resume) or `finished`.
- Each agent's log (`<ticket>.<label>.log`) is written while the agent runs, one line at a time,
  instead of after it exits. Claude runs with `--output-format stream-json --verbose`, Codex with
  `--json`, and Cursor with `--output-format stream-json`, so the log holds one JSON event per line.
  A timed-out agent is killed together with anything it started, and its partial log stays.
- Each agent's result file (`<ticket>.<label>.json`) records a `usage` object: tool, model,
  duration, input, output and cache tokens, cost, context window and exit code. Only the fields
  the tool reports are recorded. Codex and Cursor report no cost, and when a tool reports no
  duration the measured wall time is used. The stages never see `usage`, so it never reaches
  prompts, handoffs or round files.
- A failed Codex run's error message now comes from its event stream, where Codex reports it.
- **The panel is live and honest about a run's state.** It refreshes every second while a run
  is alive and re-reads only what changed. It reads the heartbeat: a run shows `running`,
  `quiet for N min` (alive, nothing written), `stopped` (with the resume command) or
  `finished` (with the time and the ready / needs-you / deferred counts). The old guess,
  "no progress for 15 min (stopped?)", is gone, so one long agent call no longer looks dead.
- The panel draws a progress bar for the run and for each phase, and gives each ticket a strip
  of its steps with their durations: plan, a wait and for whom, a re-plan, implement, each review
  round with a dot per reviewer and verifier and what it found, each fix round, handoff. A plan
  says how many files it touches. A running agent shows how
  long it has run; a waiting ticket, whom it waits for and since when; a failed agent call no
  longer shows as running.
- A finished phase's bar is green and the phase a ticket is in now is blue. While nothing in
  that phase has finished yet, its bar runs instead of sitting empty at 0/1, so a live run never
  looks idle. A stopped run's bars stay still.
- **The panel shows what each agent is doing.** Under each ticket, one row per running agent: its
  tool and model, how long it has run, its latest tool call (`Bash pytest -k runs`, `Edit
  runs.ts`) and how full its context is, read from the tail of its streamed log. Claude, Codex and
  Cursor streams are understood; an agent whose stream says nothing readable still shows its tool
  and time. The run header totals the tokens and cost the finished agents reported, each step of
  the strip shows its own, and a failed step says why (for example a handoff that failed twice).
- **The panel is part of the plugin, and opens when a sprint starts.** Installing `agent-loop` in
  Claude Code now brings the band and the pane; there is no separate `agent-loop-panel` plugin. When a
  sprint starts (or a stopped or planned run is resumed) the pane opens by itself within a few seconds;
  the run already going when a session starts does not open it. Codex and Cursor read their own
  manifests and never load the panel.
- **The panel works from the keyboard, and opens a ticket or an agent.** `/agent-loop-panel`
  focuses the pane. `j`/`k` (or the arrows) move between tickets and their running agents, Enter
  opens one, Esc or `h` goes back to the row it came from, `/` filters tickets by id or name, and
  `?` lists the keys of the screen shown. A ticket shows its plan, every agent call (each opens),
  each review round's findings by severity with refuted ones marked, each fix round, the change
  against its base, its branch, worktree and commit (`b`, `w`, `c` copy them) and its handoff note.
  An agent shows its tool, model, time, tokens, cost and exit code, a live feed of its tool calls
  and messages, its answer and its prompt (`p` shows all of it). A narrow pane leaves out cost,
  then tokens, then the context bar, then the model, before it cuts a name.
- **`agentloop.py stop [run] [--ticket ID]`** stops the whole run, or one ticket's chain. The
  runner ends those agent processes, marks the tickets stopped, and does not finish the run, so
  `run --resume` continues it. Stopping one ticket lets the others finish.
- **The panel acts only through the CLI, and confirms first.** `x` stops the run, `s` the focused
  ticket, `r` resumes a stopped run, `g` builds a planned one, `t` retries a failed handoff, `m`
  marks a ticket ready, and `f` shows findings that recur (including where to fix them). The
  second press runs it. The panel never edits a run file.
- **The band is one line when it has one row:** progress, the busiest ticket, how many need you,
  and how long the run has gone. It turns warning when a ticket needs you, and keeps a line per
  ticket when it is given more rows. One notification when a ticket newly needs you, and one when
  the run finishes; a session that opens onto that state is not announced. A finished or stopped
  run leaves the band after half an hour.
- **Board, Runs and Ship.** `1`–`4` switch screens. The Board groups tickets into Ready, Blocked,
  In a run, Needs you and Ready to ship; `v` or Enter selects, `g` starts a sprint on the
  selection and `p` plans only. Runs lists past runs (outcome, duration, cost) and opens one.
  Ship lists ready tickets with the commit message, risk and stack order, and asks Claude to ship
  them (`ship #825`); shipped tickets show their pull request. The header and the one-line band
  show the time left: the longest open ticket, from the median duration of each stage in recent
  finished runs. With no history, no estimate.

### Fixed

- The runner gives a failed handoff agent a second try. After two failures the ticket needs you
  and nothing is committed. Before, it gave up after one try and committed the ticket under its
  name with no handoff note, so ship had nothing to read.
- The panel shows the size of each ticket's change for every run, not only Workflow runs.
- A ticket that waited for another no longer keeps its "waits for …" reason after it moves on.

### How to update

Nothing to change in `config.json`. Replace `/agent-loop:ticket <id>` with
`/agent-loop:sprint <id>`, and `/agent-loop:status` with `/agent-loop:sprint status`. A Workflow
run still in progress from 0.10 cannot be resumed; start the tickets again.

In Claude Code, remove the separate panel plugin, or you will see the band and the pane twice:
`/plugin uninstall agent-loop-panel@agent-loop`. Then update `agent-loop`; it brings the panel.
If a project's `checks` run `claude plugin test panel`, change that to `claude plugin test .`.

## 0.10.2 (2026-12-04)

### Fixed

- **ship** publishes exactly the commits `stack build` built.
- **ship** finds a hand-squashed ticket's commits after the ticket below it was rebuilt.

## 0.10.1 (2026-12-04)

### Fixed

- `/agent-loop:sprint` started the Workflow instead of the sprint skill, with the ticket ids as
  its arguments, because both were named `agent-loop:sprint`. The workflow is now
  `agent-loop:sprint-loop`. Started directly, it says to use the skill instead of failing with
  a JSON parse error.
- Workflow runs no longer depend on an agent copying the run data (often over 100 KB) into the
  tool call, which arrived broken and stopped the run before its first agent. `wf start` writes
  `runs/<run id>/workflow.js` with the arguments inside, and the skill starts it by path.
  `wf build <run>` carries a `--plan` run on into implementation.
- The panel showed a Workflow run that never attached as "running", with every ticket queued,
  forever. After 15 minutes without a sign of life it now reads as stalled ("never attached"),
  and it leaves the band 30 minutes after its last activity, like a finished run.

## 0.10.0 (2026-11-25)

The first public release.

### The loop

- A **session brief** at session start: the board, the sprint goal, decisions, project
  knowledge, open and merged pull requests, local worktrees and what earlier agents did.
- **Parallel tickets** in their own git worktrees: plan, implement, review, fix, handoff. Tickets
  that change the same files, or that the tracker says are blocked by another ticket in the run,
  wait. With `commitAtHandoff` (on by default) they then build on the finished ticket in the same
  run.
- In Claude Code, the loop runs as a **Workflow**, with Claude Code's own progress view.
  Codex, Cursor and terminal runs use the Python runner (experimental).
- Trackers: Trello, GitHub Projects, Jira and a local `tickets.json` file.

### Review

- Your **checks run first**. While a check fails, no reviewer runs: the fixer gets the check
  output, and the review starts once the checks pass.
- **Spec, correctness and standards** reviewers in parallel, and a skeptic for each blocking
  finding. Problems in code the change did not touch are listed as pre-existing and never block.
- A **scope check**: the staged files that the plan did not name go to the spec reviewer, who
  flags each one unless the ticket needs it. `review.scopeIgnore` leaves out lockfiles. The
  handoff note lists them (`outOfPlan:`).
- **Converging fix rounds**: the fixer answers each finding, a re-review reads only what the fix
  changed, and the loop stops when the same problem survives a fix.
- **High-risk paths** (`sensitivePaths`) get a security reviewer and three skeptics per finding.
- A `REVIEW.md` at the repository root tells the reviewers what matters.

### Shipping

- The **ship** skill builds pull request stacks locally (`pr.stack`: `chains` or `sprint`),
  resolves rebase conflicts with one agent and reviews that combine, then shows the push and
  `gh pr create` commands for one approval. Optional `gh stack` linking.
- Handoff notes carry testing, risk and how to revert, for the pull request body.

### Updating from an earlier version

Run `/agent-loop:setup` again to see the new settings (`pr.stack`, `pr.ghStack`,
`review.scopeIgnore`). Existing configuration keeps working: missing keys take their defaults.

## Before 0.10

The project was developed privately before 0.10, and its history was squashed into one commit for
the public release. In short: 0.2 added the Trello, GitHub Projects and Jira trackers; 0.4 the
project knowledge folder; 0.5 the review lenses and skeptics; 0.6 converging review and risk
levels; 0.8 the Claude Code Workflow; 0.9 stacking of waiting tickets.
