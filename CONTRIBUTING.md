# Contributing

Issues and pull requests are welcome.

## Before you start

- **Bugs:** open an issue with the bug form. Remove tokens, client data and private code from
  anything you paste.
- **Small fixes** (a bug, a doc, a prompt wording): open a pull request directly.
- **Larger features:** open an issue first, so that we agree on the approach before you spend the
  time.

## Making a change

1. Fork the repository and make a branch.
2. Keep one change per pull request, with a test that fails without it.
3. Run the tests and the plugin validation:

   ```bash
   python3 -m unittest discover -s tests
   claude plugin validate .
   claude plugin test .
   ```

   The tests need Python 3.10 or later and `git`. No test calls an agent tool. `claude plugin test .`
   runs the panel's tests (`panel/hooks/*.test.tsx`): the panel is part of the plugin, a hooks module
   only Claude Code loads, named in `.claude-plugin/plugin.json`. Codex and Cursor read their own
   manifests and never load it.
4. Start each commit message with `feat: `, `fix: ` or `chore: ` (only those three, with no scope
   in parentheses), then a short line in plain words. Give the pull request a short, readable
   title with no prefix, such as "Read the run snapshots": pull requests are squash-merged, so the
   title becomes the commit on `main`. `AGENTS.md` has the details.
5. In the pull request, say what changed, why, and how you tested it.

The loop lives in one place, `scripts/runner.py`, for every tool. `scripts/runmodel.py`, beside it,
is what a run folder means: the run snapshot the runner keeps in `snapshot.json` and `supersprint.py
snapshot` prints. Its golden files are `tests/golden/snapshot/`, built from the cases in
`tests/fixtures/runs/`; after a deliberate change to the snapshot, bump `runmodel.SHAPE` and write
them again with `UPDATE_GOLDEN=1 python3 -m unittest tests.test_runmodel`. Its `Detailer` builds the
detail of one opened ticket or agent (plan, review rounds, agents, handoff note, diff; prompt, feed,
answer), which `supersprint.py detail` prints; its golden files are `tests/golden/detail/`, built
from the cases in `tests/fixtures/details/`, and written again with `UPDATE_GOLDEN=1 python3 -m
unittest tests.test_detail`. `scripts/supersprint.py`
is the CLI the skills call; `scripts/stacking.py` builds the pull request stacks for the ship skill.

`supersprint.py ship [ids]` runs the ship skill's steps as one job in a `runs/ship-<time>` folder.
It builds the stacks, runs `stack verify`, runs that build's commands, then marks the tickets
shipped and moves them to review. Nothing is published that the person has not seen first. The
board's Ship confirmation shows what `stack plan` says and each stack's commands, from
`stacking.commands(..., preview=True)`. Those are the commands the build writes, with placeholders
for the commit it makes and the lease it reads. Two checks bind that confirmation to what runs.
The ship action carries `confirms`, a fingerprint of what its sheet shows (`stacking.digest`); the
page sends it back with `/act`, and the server refuses (409) when its board now shows something
else. The action then passes each shown stack's fingerprint as `--confirmed`. The job's build gives
each stack `preview` too, its own commands with the placeholders put back, and when one of them is
not a confirmed stack (`stacking.unconfirmed`) the job fails at its `confirm` step and pushes
nothing. The ship skill runs `ship --hold`, which stops
after the build with the exact commands, and then `ship --publish <job>`. A job folder holds
`job.json` (`runner.Job`) and no run.json, so every reader that takes the newest run.json for the
newest run reads past it. `runmodel.jobs` is its only reader. `screens.Action.page_only` keeps Ship
on the board page: the screens and the TUI never offer it on a key.

`supersprint.py plan "<brief>"` is a plan job, a job like ship in a `runs/plan-<time>` folder with a
`job.json` of kind `plan` and no run.json. One planner agent (the `drafts` schema, `prompts/draft.md`)
writes its drafts to `drafts.json` ({id `draft-<n>`, title, why, description, labels, blockedBy,
replaces}). The planner's text is untrusted, so `normalize_drafts` caps every field and keeps only
blockers that are other drafts or tickets on the board, and a `replaces` that is a Backlog ticket. Its
question uses the tickets' machinery: `answer <job> -- <text>` adds the reply to `plan.answers.json`
(`runner.add_answer` with the id `plan`) and starts the job again, which plans under `plana<k>` and
replays a cached `<label>.json`. The person's decisions live in `decisions.json`, which only `draft`
writes (atomically), and only once the job finished, so a new plan after an answer never invalidates a
decision. `draft <job> --add` checks every accepted draft with `check_ticket` (the rules `create`
uses) before it adds any, orders them by the drafts they wait for (refusing a cycle), and records each
new ticket on its draft right after the tracker creates it, so a rerun never adds one twice; a draft
whose `replaces` is still in the Backlog goes through the tracker's `rewrite` instead. `runmodel.jobs`
reads a plan job's brief, question, drafts (with the decisions applied) and usage. On the board, the
drafts and the plan job's actions have the scope `job` (`screens.Action.scope`): `accept-draft`,
`drop-draft`, `edit-draft`, `add-drafts` and `answer-job`. `/act` sends them a draft's id or the plan
job's id, and `boardmodel.action_context` builds the target from the board's own drafts, jobs and
needs-you items, never from the request. `plan-job` is a board action on `screens.PAGE`, like
`new-ticket`. Their keys on the page are `d`, `+`, `-`, `e`, `A`, and `a` for the question.

`scripts/boardmodel.py` is the board model: what the dashboard's board shows, as one piece of data
(shape `board-1`), which `supersprint.py board` prints. Its `board()` is a pure function of the
tracker's cards (`tickets --board`), the ship notes, the stack plan and the runs' snapshots, plus the
latest checks, the detail and the planner's open question of the newest run's tickets that need
you. `gather()` is the only part that reads run folders, through the run model and
`runner.open_question`, and it returns the questions as its fourth value. The model works out the
columns, each card's pipeline dots and status line, the job strip, what needs a person, and the
actions, which come from `screens.ACTIONS` (each action's `sentence` and `why_not` give the question
it asks and why it can't run). The card wording lives here, so every view of the board says the
same. The board page reads nothing but `board-1` and the drawer's detail. Its golden files are
`tests/golden/board/`, built from the cases in `tests/fixtures/boards/` (each names a run case and
the CLI output beside it), and written again with `UPDATE_GOLDEN=1 python3 -m unittest
tests.test_board`.

`scripts/boardview.py` serves the board in the dashboard: a tab opened with `?view=board` gets a
`BoardSession`, which builds `board-1` on every refresh from the runs (read in process, through the
session's `RunReader`) and from `supersprint.py board --inputs` (the tracker's cards, the ship notes
and the stack plan, read through a shared `FactoryFeed` because the tracker is slow), and the drawer
from the Detailer's detail of the ticket at the tab's location (`ticket/<id>`), in the run its card
names or, for a ticket built in an earlier run, the run its ship note names. `POST /act`
{action, tickets?, input?} names an action by its id; it runs only when the board just built offers
it for those tickets (`boardmodel.action_context`), with ticket ids taken from that board, and the
command runs through `screens.run_action`, as the screens' keys do. The page's confirmation is the
only ask. `input` is refused except for an action with `inputs` in the table, and then only the
names it lists (`boardview.typed_values` checks each and its cap): `answer` takes `{"answer":
"<text>"}` (at most 2000 characters, not empty), passed to the command as `Context.given`;
`new-ticket` takes `{"title", "description", "labels"}`, passed as `Context.typed`.
`Session.offered()` hides an action with inputs, so the screens and the TUI never offer it on a key.
The board page's own actions, `new-ticket` and the moves between Backlog and Ready
(`move-to-ready`, `move-to-backlog`), are on the screen set `screens.PAGE`, which no screen is:
they read `project.tracker` from `board --inputs` ({kind, create, backlog}), and a move's target is
the board's ticket, not a run's. `supersprint.py create` is the tracker's `create`; only the file
tracker has it today, and the others give the reason the board shows on New ticket. Its tests are
`tests/test_boardview.py` (the session over the board cases, with a fake clock and command runner)
and `tests/test_dashboard.py` (in process, with the route's safety rules).

A planner's question lives in the run folder. The planner answers with a `feasible: false` plan that
has a `question` and `options`, and the runner records the label of the plan that asked as the
ticket's `asked` in run.json. `supersprint.py answer RUN ID -- TEXT` adds the reply to
`<run>/<id>.answers.json` (a list of {question, options, answer, at, plan}, written atomically; the
CLI never writes run.json while a runner is alive). Plan labels follow `plan[n][a<k>]`: a ticket
with k answers plans under `plana1`, `plan2a1` and so on, with every question and answer in its
prompt, so the label depends only on the saved answers and a resume replays it.
`runmodel.PLAN_LABEL` and the runner's regex must change together. A live runner picks the answer
up within a second and plans the ticket again; a stopped run is resumed; a finished run runs only
that ticket again with `run --resume RUN --only ID`, which merges its summary into the saved one and
leaves the other tickets' handoff notes alone. The `only` set is kept in run.json until the run
finishes, so resuming a stopped `--only` run never replays the whole run. `runner.open_question` is
the one reader: the board shows a question only when the plan that asked it asked exactly the
ticket's reason.

The board page is `scripts/web/board.html`, `board.css` and `board.js`, hand-written for `board-1`
(HTML, CSS and plain JavaScript, no build step). `/` serves it. The old page is at `/screens`,
linked from the board as "Classic view"; `/dashboard.css` and `/dashboard.js` keep their paths,
because `is_ours()` HEADs `/dashboard.css` to find a live server. Its look follows the design canvas
(warm dark ground, serif type, the colours as tokens at the top of `board.css`); fonts come from
the system only. The page draws the header, the Board and Drafts tabs, the job strip, the needs-you
band (a planner's question shows its options as buttons beside a text field), the columns, a plan
job's drafts on the Drafts tab, the drawer of the card at `#/ticket/<id>`, the confirmation sheet,
the New ticket form, notices, and the help overlay on `?`.

- **Keys** come from `KEYS` in `board.js`, by action id: x stop-run, s stop-ticket, r resume,
  t retry-handoff, m mark-ready, g start, p plan, b build, a answer (or answer-job), u ship,
  n new-ticket, ] move-to-ready, [ move-to-backlog, d plan-job, + accept-draft, - drop-draft,
  e edit-draft, A add-drafts. Moving between cards comes from `NAV`. The help overlay lists only the
  keys of the actions the board offers.
- **Buttons** come only from the board. The header shows the board-scope actions that can run now;
  the first of ship, start, build and resume is the green call to action and comes last. An action
  that can't run has no header button, and its key shows the reason as a toast instead of running.
  A ticket action gets a button only when its id is in the ticket's or the needs-you item's
  `actions`; a draft's only when it is in the draft's.
- **What `/act` is sent:** `[id]` for a ticket action; the draft's id or the plan job's id for a
  job action; for an action that takes `ticket-ids`, the selected Ready tickets, or `[]` for all of
  them.
- **Live updates:** `changed(key, value)` redraws a region only when its JSON changed, and elapsed
  times are redrawn at most once a minute. Cards and drafts are kept by id and moved between
  columns with an arrive animation, never rebuilt wholesale.
- **The drawer** never shows worktree paths or prompt files. The agents, the diff and the run's
  usage and log sit behind `<details>`.

The page's safety rules, and what enforces them:

- Text is set only with `textContent`: there is no `innerHTML`, no inline `style=` and no
  `onclick`. The smoke test in `tests/test_dashboard.py` checks this.
- There is no `url(` or `@import`, and nothing is loaded from the internet.
  `tests/test_packaging.py` checks this.
- Only `https?://` addresses become links, and the server's Content Security Policy is
  `default-src 'self'`, so nothing inline runs.

To add a field or an action to the board:

1. Change `boardmodel.board()` or `screens.ACTIONS`.
2. Write the board goldens again (`UPDATE_GOLDEN=1 python3 -m unittest tests.test_board`).
3. Draw it in `board.js`: the page draws only the fields it knows.
4. For a new action, add its key to `KEYS`.
5. Check it by hand in a browser: there is no browser test.

`scripts/screens.py` is the screen model, which the screen page at `/screens` and the TUI share:
the panel's screens as plain data (rows of cells with tones, bars, drop priorities and blocks
of long text), behind a `Session` that takes keys, clicks and locations and refreshes; what is open
(a ticket, then one of its agents) is a location the page keeps in its address, so reload and the
browser's back and forward work. Keys 1-4 show the Board, Runs, the Run screen and Ship, as in the
panel; the Board and Ship come from `supersprint.py factory` (built by `runmodel.factory`, read
through a `FactoryFeed` every 10 s in the background, so a slow tracker never holds up the Run
screen). Its actions (stop, resume, build, retry a handoff, mark ready, and start or plan a sprint
from the Board) come from one table, `ACTIONS`, which also builds the keys on offer and the help;
they run `supersprint.py` through the session's command runner. It never reads files or runs
processes itself; its tests (`tests/test_screens.py`) drive a session over fixture run folders with
a fake clock. `scripts/dashboard.py` is `supersprint.py serve`: a standard-library HTTP server on
127.0.0.1 with a per-start token, which serves the hand-written pages in `scripts/web/` (HTML, CSS
and plain JavaScript, no build step, nothing loaded from the internet). A run started with
`--detach` starts it when none is running (`autostart_dashboard`, config `dashboard.autostart`).

Two renderers draw any screen generically: the screen page at `/screens` (`web/index.html` and
`web/dashboard.js`) and the TUI. A new screen is built in `screens.py`, not in either of them. The
panel has its own views (`panel/hooks/views.tsx`); keep the wording in `screens.py` in step with
them. The board page is not generic: a new board field is drawn by changing the page.

`scripts/tui.py` is `supersprint.py tui`, the second generic renderer: it draws the same screens in a
terminal with Textual and knows nothing but the screen's shape, so it, too, needs no change for a new
screen. It is the only script that may import a package (Textual and Rich, and only inside
`make_app`, when `tui` runs); `tests/test_packaging.py` checks that. Its drop rule, key names and
worker run in the usual tests; its Textual pilot test is skipped without Textual, so run it with
`uv run --with textual python3 -m unittest tests.test_tui`.

AI-assisted contributions are fine. You are responsible for what you submit: read it, test it,
and be ready to explain it.

## Security

Please do not open a public issue for a security problem. See [SECURITY.md](SECURITY.md).
