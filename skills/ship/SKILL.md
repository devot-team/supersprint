---
name: ship
description: Put the tickets the sprint loop left ready into pull request stacks, then push and open the pull requests after the user confirms the exact commands once, and move the tickets to the review column.
argument-hint: "[ticket ids...]"
disable-model-invocation: true
---

# Ship the ready tickets

The loop leaves each ready ticket staged, or committed locally on its branch when
`commitAtHandoff` is on. Nothing is pushed. This skill builds the pull request stacks locally,
then shows the user the exact push and PR commands and asks one time.

It runs the same `ship` command as the dashboard's Ship button, with `--hold`. The board shows
the stack plan and its commands, and one confirmation builds and publishes. Here, `ship --hold`
builds the stacks as a ship job and waits, so that you can show the user the built commands.
Then `ship --publish <job>` publishes what that job built. Both paths run the same steps.

The CLI is `scripts/supersprint.py` in this plugin, two directories above this file:
`AL="python3 <plugin root>/scripts/supersprint.py"`.

`pr.stack` in the configuration sets the shape:

- `sprint`: one stack for the whole sprint. Tickets that build on each other keep their order;
  independent tickets go on top, in the order they finished. When a ticket builds on a branch of
  the user's own open stack, the sprint's stack goes on top of that stack.
- `chains`: only tickets that build on another ticket are stacked. The rest target the trunk.

## 1. Build the stacks

```bash
$AL show-config                # repo, pr.template, pr.ticketLine, pr.draft, dir
$AL stack plan [ids...]        # the ids the user gave, else every ready ticket; changes nothing
```

Each stack's `preview` in the plan is for the dashboard's confirmation. Don't show it or run it:
the commands you show come from the build.

A handoff note's `base:` is what the loop wrote. Ship reads where each branch sits now from git,
because the user may have rebased a ticket onto another branch since. When the two differ, ship
uses git, and `warnings` says so ("its handoff says base `main`, but its branch sits on …").
Report that line. `ship` then corrects the note. Do not ask the user to edit the note.

If `squash` in its output lists tickets, warn the user before anything changes, for each one:
"<ref> has <commits> commits in its worktree. To go into the PR stack, supersprint squashes them
into one commit named after the handoff commit message (the other commit subjects go in its
body)." Ask once whether to continue. If yes, add `--squash` below. If no, leave those tickets out
of the ids.

```bash
$AL ship [ids...] [--squash] --hold
```

`ship --hold` builds the stacks as a ship job in a new `runs/ship-<time>` folder, and prints what
`stack build` prints plus `job`, its id. Keep that id for step 4. It changes only local
branches. It commits each staged ticket with its handoff commit message, and in `sprint` mode
it rebases each ticket, in its own worktree, onto the ticket below it. Each ticket is one commit,
so its rebase stops at most once. A conflict goes to one resolve agent. Then the checks run, and
when an agent changed code, one read-only combine review checks that neither ticket's behaviour
was dropped or changed. This can take a few minutes. It prints:

- `warnings`: report them (for example, `gh stack` is not installed, so the PRs are chained
  without a stack on GitHub).
- `stacks`, each with `anchor` (`trunk`, `own`: on top of the user's open stack, `foreign`:
  on someone else's branch, which is only the base), its `tickets` in stack order, and
  `commands`.
- each ticket's `status`:
  - `built`: ready to publish. `parent` is its PR base. `resolved` says what an agent changed
    after the rebase, and `stat` is its diff. `findings` on a `built` ticket are advisory.
    `relined` says the sprint moved it onto another ticket with a clean rebase after its review.
  - `stopped`: it could not be finished. `reason` says why and what to do. `conflicts` lists the
    files the resolve agent could not resolve.
  - `waiting`: above a stopped ticket. It is published when that ticket is fixed.
- `built`: the file recording each built ticket's commit. `commands` push exactly those commits.

A build holds only while its tickets stay as built. Any change in a ticket worktree after the
build (rebase, amend, fix, an edited lower branch) means **rebuild**: publish nothing and run ship
again from "1. Build the stacks". Only the newest ship job can be published, so a new build
replaces the one before it.

When a ticket stopped, give the user its `reason`, which names the commands, and say what to do
in its `worktree`:

- conflicts the agent could not resolve: the rebase was aborted, and the branch is as it was.
  Run the `--onto` rebase that `reason` gives (it moves only the ticket's own commit), finish it,
  then rebuild. Until then the ticket is not ready.
- failing checks: the branch is left rebased, with the conflicts resolved. Fix the problem and
  `git add` the fix; ship puts it into the ticket's one commit.
- the branch below it has local commits that are not on origin: the user changed the branch of an
  open pull request and did not push it. Ship pushes only the tickets it ships. Give the user the
  push command from the `reason`. Do not push that branch yourself without asking.
- its commits include another branch: the ticket sits on a branch that has no pull request and
  no ready ticket, so ship does not know it. Those commits are that branch's work. Never suggest
  squashing them or resetting the ticket to the trunk. Give the user the `reason`, which names
  the branch and the two ways forward.

When a ticket has more commits than its handoff describes, first look at what is under it
(`git -C <worktree> log --oneline --decorate <parent>..HEAD`). Commits that carry another branch's
name are a stack under the ticket, not noise in its history.

If something went wrong, the user can go back: `git -C <worktree> reflog` lists the earlier
states of the branch, and `git -C <worktree> reset --hard <commit>` returns to one. The `reason`
names the commit from before this ship.

Then run the ship skill again. It starts from the beginning: the tickets that already sit on the
one below do not move, and the fixed ticket gets its checks and, if an agent changed it, its
combine review again. Nothing in the stack is published until the stopped ticket is fixed, and
`commands` is empty for it.

### Offer the tickets below a stop

Tell the user, in plain text and with no commands: "Nothing is published while a ticket is
stopped. If you want the tickets below it in PRs now, say so and I'll build and publish only
those." If the user says yes, run `$AL ship --hold` for the ids of the tickets below the stop, in this
same chat, and continue with Prepare, Ask and Ship for that new job. Never print or run push or
`gh` commands for a stopped stack, and never offer to publish without the user saying yes.

## 2. Prepare

This step is optional. When the job publishes, it writes a default body for each new pull request
from the handoff note, following steps 1 to 4 below. A body you write here, after the build
started, is kept instead. Write one when the repository has PR conventions that the default body
can't follow (step 5).

For each built ticket, read its handoff note (`path`) and write its PR body to
`<dir>/plans/<id>.pr.md`, the file its `gh pr create` command reads:

1. Start from the worktree copy of `pr.template`, if the configuration names one.
2. Replace the first line with `pr.ticketLine`. Fill `{ref}`, `{id}`, `{url}` and `{name}` from the
   handoff (`card` is the URL).
3. Put the **PR changes** bullets of the handoff in the changes section.
4. If the template has Testing, Risk or revert sections, fill them from **Testing**, **Risk** and
   **How to revert**. If it does not, add these three below the changes for a high-risk ticket
   only.
5. Follow the PR conventions of the repository, for example a `/pr` skill or the git section of
   `AGENTS.md`.

Without a template, the body is the ticket line and the bullets.

## 3. Ask

Show the high-risk tickets first (`risk: high` in the handoff). For each one:

- Say that it needs a careful human review.
- Name the sensitive paths that it changes (`sensitive:`).
- Show the full diff of those files (`git -C <worktree> diff <parent> HEAD -- <paths>`).

Then show each stack, bottom to top: each ticket's ref, name, PR base and diff stat, what an agent
resolved after the rebase (show that diff too), its `relined` line when it has one ("moved after its
review: clean rebase, checks passed"), its `outOfPlan` files when it has them ("changes files outside
its plan: …"), and its combine `findings` right below that diff,
as plain text (file:line, what changed or was lost, evidence). These findings are advisory: the
user may fix them in the worktree and run ship again, or publish as is. Also show its **Open
review findings** and **Pre-existing issues** (offer to make tickets for them). Show the stack's
`commands` exactly.

Ask the user one time: publish these stacks? When the user wants to leave tickets out, run
`$AL ship <the other ids> --hold` again and ask again: the tickets above a left-out one move.

## 4. Ship

```bash
$AL ship --publish <job>       # the job of the build the user approved
```

It does the rest, and you run nothing else by hand:

1. It checks that no built ticket, or the branch below it, moved since the build (`stack verify`).
2. It runs each stack's `commands` in order, stopping a stack at its first failure while the other
   stacks go on.
3. For each pull request that opened, it marks the ticket shipped with its link and moves it to
   the review column.

It prints `outcome` (`shipped`, `partial` or `failed`), each stack's tickets with their `pr`
links, `failed` (the command that stopped a stack and its error) and `warnings` (a note it could
not mark, a ticket it could not move).

Rebuild when it refuses:

- a branch moved since the build (it lists what moved and pushes nothing);
- the job is not the newest ship;
- a push is rejected as `stale info`, which means the remote moved.

Report the PR links. The user reviews and merges. Tell the user, in one line: when a branch of the
stack changes, keep the stack in one straight line with **Rebase stack** on GitHub, or remove the
ticket worktrees and run `gh stack rebase` and `gh stack sync` from the main checkout. Those
commands check the branches out, and a branch that a worktree has checked out cannot be checked out
anywhere else.
