---
name: sprint
description: Plan, implement, review and fix every ready ticket on the board (or the ones named) in parallel, one agent chain per ticket in its own worktree, ending with a reviewed change (committed locally by default) and a handoff note per ticket. Runs in the background. `/supersprint:sprint status [run]` reports on a run.
argument-hint: "[ticket ids...] [--plan] | status [run id]"
disable-model-invocation: true
---

# The sprint loop

The loop stops at reviewed changes. With `commitAtHandoff` on (the default), it commits each
ready ticket locally on its branch; otherwise the change stays staged. It never pushes or opens a
PR. The ship skill does that, after the user approves.

The CLI is `scripts/supersprint.py` in this plugin, two directories above this file:
`AL="python3 <plugin root>/scripts/supersprint.py"`.

If the user's argument is `status` (with or without a run id), skip to **Report on a run**.

## 1. Select the tickets

```bash
$AL tickets --all          # each ticket in the Ready column, with its status and the reason
```

Use the ids that the user gave (`812`, `#812` or `ABC-12`). Without ids, the run takes each
ticket with the status `ready`. In one line, tell the user which tickets will run, which will
not, and why (blocked, already in progress). Then continue. Do not wait. If no ticket is ready,
say so and stop.

A ticket the user named that the CLI reports as `blocked` still runs: say in one line what it
waits on, and add `--force` below.

## 2. Start the run

```bash
$AL run <ids...> --detach            # add --plan if the user asked for --plan, --force for a named blocked ticket
```

The command prepares a worktree for each ticket, runs the setup commands and refreshes the brief.
Then it starts the loop in the background and prints `{run, pid, log, tickets, dashboard}`. It writes
skipped tickets to stderr: report them. Asking for this skill is the user's approval to run it.

`dashboard` is the web dashboard: the run started it, or found it running, and a new one opens in
the browser by itself. Give the user its `url` in one line: the board shows the run live and runs
its actions. When `dashboard` has an `error` instead, say so in one line and that
`$AL serve` starts it by hand. With no `dashboard` it is turned off: say nothing.

A run takes from a few minutes to an hour. Do not wait for it in this turn. Tell the user the run
id and that `/supersprint:sprint status` reports on it. In Claude Code, the supersprint pane opens by
itself within a few seconds to show its progress (in a narrow terminal it waits for more room), and
`/supersprint-panel` opens it again.

## Report on a run

```bash
$AL status [run id]          # the latest run if you give no id; --json for all the data
```

The report starts with the run's `liveness`: `running`, `quiet`, `stopped` or `finished`.

**While the run continues:** the stage of each ticket and how long it has run. The last lines of
the log show this. `quiet` means the runner is alive but nothing has written to `run.json` or a
log for 10 minutes or more: an agent may be hung, so check the newest stage log in the run folder.

**When `finished` has a value,** report:

- **Ready to ship:** ref, name, commit message, number of fix rounds. High-risk tickets first.
- **Needs you:** ref, and the exact question or blocker. The handoff note (`handoffs/<id>.md` in
  the state folder) and the stage logs in the run folder say what happened. When the user fixes
  the ticket by hand in its worktree, `$AL mark <id> ready` hands it to ship. When the planner
  asked a question, `$AL board` lists it under `attention` with kind `question` and the `options`
  the planner offered. Give the user the question and the options, then pass their reply on with
  `$AL answer <run id> <id> -- "<their answer>"`. The ticket is planned again with it, and the run
  resumes or carries on by itself.
- **Deferred:** ref and the reason. These tickets run in a later sprint. With `commitAtHandoff`
  on, a ticket that overlaps another, waits for one, or is over `maxParallel` is not deferred: it
  waits in the same run and builds on the finished ticket's commit. It is deferred only when the
  ticket it waits on did not finish ready. With `commitAtHandoff` off, an overlap or a ticket over
  `maxParallel` is deferred.

For a run of one ticket, also give the plan's summary in one line (`plans/<id>.md` in the state
folder), so the user sees the approach the code took.

Then run `$AL findings`. If a finding occurs on more than one ticket, tell the user what it is and
where to fix it at the source: a `REVIEW.md` line, an `AGENTS.md` rule, a lint rule or the ticket
template. A fix at the source saves a review round on each future ticket.

Refer the user to the ship skill for the ready tickets.

**After a `--plan` run,** show the summary and the files of each plan (`summary.plans`). Ask if
the user wants to continue. If yes, run `$AL run --resume <run> --build --detach`: it reuses the
plans and starts the implementation.

**If a run stopped** before it finished (`liveness: stopped`: its heartbeat is stale and its
runner no longer runs), continue it with `$AL run --resume <run> --detach`. It reuses the agent
results it already has.

**To stop a run,** run `$AL stop [run]`. To stop one ticket and let the others finish, run
`$AL stop [run] --ticket <id>`. The runner ends those agents, marks the tickets stopped, and
leaves the run resumable. Resume it the same way.
