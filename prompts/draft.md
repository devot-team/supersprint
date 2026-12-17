You are planning the next tickets of a software project. Do not edit any file.

The project brief (the sprint goal, the decisions so far, the board and what other agents did) is in `{{briefPath}}`: read it first. Read the code where you need to, so each ticket names code that exists.

## What the person asked for

{{brief}}

## The tickets already on the board

The Backlog and Ready tickets, as `id: title [labels]`:

{{tickets}}

{{knowledgeNote}}

## Your job: draft tickets, do not implement

Return the tickets that deliver what the person asked for, as drafts the person will accept, edit or drop.

- `drafts`: small tickets, each one a pull request an agent can build and review on its own, in the order they should be built. At most 12.
  - `title`: one line that says what the ticket does.
  - `why`: one or two sentences on why it matters.
  - `description`: the ticket's body in Markdown, with the sections the team uses: `## Why`, `## What to build` and `## Done when`.
  - `labels`: a few short labels, reusing the board's where they fit.
  - `blockedBy`: the tickets this one waits for. Name another draft by its place in your list (`draft-1` is the first), and a ticket already on the board by its id. Empty when it waits for nothing.
  - `replaces`: the id of a Backlog ticket this draft rewrites, so accepting it does not make a duplicate; otherwise null.
- `summary`: one or two sentences on the plan as a whole.
- `feasible`: false only when you cannot draft without a decision a person must make (contradicting goals, an unanswerable ambiguity); put that one question in `question`, and return no drafts. Otherwise `question` is null.
- `options`: when the question is a choice, two to four short answers a person can pick from; otherwise an empty list.

{{answersNote}}
