"""The board model: what the dashboard's board shows, as one piece of data (shape `board-1`).

`board()` is one pure function from what the CLI and the run model already give (the tracker's
cards from `tickets --board`, the ship notes from `handoffs`, `stack plan`, the runs' snapshots, and
for the newest run's tickets that need you their latest checks and their detail) to the board: the
columns and cards, each card's pipeline dots and status line, the job strip, the items that need a
person, the actions with what they will do or why they can't, and the past runs. It reads no files
and runs no processes; `gather()` is the one part that reads the run folders, through the run model
and, for a planner's open question, `runner.open_question`, so the CLI (`supersprint.py board`) and
the tests feed it the same way.

The wording of the card lines, the headline and the attention items lives here, so every view that
draws the board says the same thing. The actions come from `screens.ACTIONS`: the table stays the one
source of what can run when. Standard library only.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))
import runmodel  # noqa: E402
import runner  # noqa: E402
import screens  # noqa: E402
from runmodel import NOT_OPEN, _natural, parse_ms, ref_for, short  # noqa: E402

SHAPE = "board-1"
SHIPPED_CAP = 10
COLUMNS = ("backlog", "ready", "running", "needs-you", "to-ship", "shipped")
PIPELINE = ("plan", "build", "review", "handoff")
LIVE = ("running", "quiet")
# The tickets a sprint starts from, and the input that picks them.
TICKETS_INPUT = {"name": "tickets", "kind": "ticket-ids", "default": "column:ready"}


# --- gathering: the only part that reads files ----------------------------------------------------

_CHECKS = re.compile(r"(.+)\.checks(\d*)\.json")


def latest_checks(run_dir: Path, tid: str) -> list[dict]:
    """The latest check results of a ticket: the runner writes `<id>.checks.json` for the first
    review, then `checks1.json`, `checks2.json`, … after each fix round."""
    found = []
    try:
        for path in Path(run_dir).iterdir():
            m = _CHECKS.fullmatch(path.name)
            if m and m.group(1) == tid:
                found.append((int(m.group(2) or 0), path))
    except OSError:
        return []
    if not found:
        return []
    try:
        data = json.loads(max(found)[1].read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return []
    return [{"cmd": str(c.get("cmd") or ""), "ok": c.get("ok") is True, "tail": str(c.get("tail") or "")}
            for c in data if isinstance(c, dict)] if isinstance(data, list) else []


def gather(runs_dir: Path, now_ms: int, alive: Callable[[object], bool] | None = None,
           git: Callable[[list[str]], tuple[int, str]] | None = None, builder: runmodel.Builder | None = None,
           detailer: runmodel.Detailer | None = None) -> tuple[list[dict], dict, dict, dict]:
    """(snaps, checks, details, questions) for `board()`: every run's snapshot, the newest last, and for
    each ticket of the newest run that needs you its latest checks, its detail (runmodel.Detailer) and
    the planner's question it waits on (`question_of`). A long-lived reader passes its own `builder`
    and `detailer`, so a rebuild reuses what did not change; without them each call starts afresh."""
    builder = builder or runmodel.Builder(git)
    snaps = runmodel.snapshots(Path(runs_dir), now_ms, alive, builder)
    checks: dict[str, list[dict]] = {}
    details: dict[str, dict] = {}
    questions: dict[str, dict] = {}
    if snaps:
        newest = snaps[-1]
        run_dir = Path(runs_dir) / newest["runId"]
        detailer = detailer or runmodel.Detailer(builder=builder)
        for t in newest["tickets"]:
            if t["status"] != "needs-human":
                continue
            checks[t["id"]] = latest_checks(run_dir, t["id"])
            d = detailer.detail(run_dir, newest, t["id"], None, now_ms)
            if d is not None:
                details[t["id"]] = d
            q = question_of(run_dir, t["id"])
            if q is not None:
                questions[t["id"]] = q
    return snaps, checks, details, questions


def question_of(run_dir: Path, tid: str) -> dict | None:
    """{text, options, answer: {text, atMs} or None} of the planner's question a ticket waits on."""
    q = runner.open_question(run_dir, tid)
    if q is None:
        return None
    a = q["answer"]
    return {"text": q["text"], "options": q["options"],
            "answer": {"text": a["answer"], "atMs": parse_ms(a.get("at"))} if a else None}


# --- small readers -------------------------------------------------------------------------------

def _section(body: str, title: str) -> str:
    m = re.search(rf"^## {re.escape(title)}\n([\s\S]*?)(?=^## |\Z)", body or "", re.M)
    return m.group(1).strip() if m else ""


def _bullets(text: str) -> list[str]:
    items = [line[2:].strip() for line in text.split("\n") if line.startswith("- ")]
    return [] if items == ["None"] else items


def note_handoff(note: dict) -> dict | None:
    """{commitMessage, prTitle, prChanges} from a ship note, when it has them."""
    body = note.get("body") or ""
    out = {"commitMessage": _section(body, "Commit message"), "prTitle": _section(body, "PR title"),
           "prChanges": _bullets(_section(body, "PR changes"))}
    return out if out["commitMessage"] or out["prTitle"] or out["prChanges"] else None


_NEEDS_YOU = re.compile(r"^\*\*Needs you:\*\*\s*(.+?)\s*$", re.M)


def note_why(note: dict) -> str:
    """Why a ticket needs you, from its ship note's summary (the runner writes `**Needs you:** …`)."""
    m = _NEEDS_YOU.search(_section(note.get("body") or "", "Summary"))
    return m.group(1) if m else ""


_DIFF = re.compile(r"(\d+) files? \+(\d+) −(\d+)")
_NEW = re.compile(r"(\d+) new")


def diff_of(text: str) -> dict | None:
    """{files, added, removed} from the snapshot's diff text (`3 files +120 −4, 1 new`); new files
    count as files with no lines known."""
    m, fresh = _DIFF.search(text or ""), _NEW.search(text or "")
    if not m and not fresh:
        return None
    n = int(fresh.group(1)) if fresh else 0
    return {"files": (int(m.group(1)) if m else 0) + n, "added": int(m.group(2)) if m else 0,
            "removed": int(m.group(3)) if m else 0}


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _cap(text: str) -> str:
    return text[:1].upper() + text[1:]


def _sentence(text: str) -> str:
    """The text as a sentence: a capital first, a full stop last unless it ends in one already."""
    text = _cap(text.strip())
    return text if not text or text[-1] in ".!?" else text + "."


# --- what needs a person -------------------------------------------------------------------------

_CHECKS_WHY = re.compile(r"checks still failing after (\d+) fix round\(s\)(?:: (.*))?")


def kind_of(why: str, row: dict | None, question: dict | None = None) -> str:
    """The kind of a ticket that needs you: a planner's question when the run says it waits on one
    (`gather`), else from the runner's reason (runner.py)."""
    if question is not None:
        return "question"
    if _CHECKS_WHY.match(why):
        return "checks-failed"
    if why.startswith("still failing review after") or why.startswith("the same issue survived a fix"):
        return "findings"
    if screens._handoff_failed({"why": why}):
        return "handoff-failed"
    return "failed"  # the runner's own trouble ("the planner failed", "… was stopped"), or the build's


def findings_of(detail: dict | None) -> list[dict]:
    """The review findings of a ticket: fixed when a later round followed, refuted ones left out."""
    rounds = (detail or {}).get("rounds") or []
    last = max((r["round"] for r in rounds), default=None)
    out = []
    for r in rounds:
        for f in r["findings"]:
            if f.get("refuted"):
                continue
            out.append({"round": r["round"], "lens": f.get("lens") or "",
                        "severity": "minor" if f.get("severity") == "minor" else "major",
                        "status": "fixed" if r["round"] != last else "open",
                        "file": f.get("file") or "", "line": f.get("line"), "issue": f.get("issue") or "",
                        "evidence": None})
    return out


def attention_text(kind: str, ref: str, why: str, checks: list[dict], findings: list[dict],
                   question: dict | None = None) -> tuple[str, str]:
    """(title, detail) of an item that needs you."""
    if kind == "checks-failed":
        m = _CHECKS_WHY.match(why)
        n = int(m.group(1)) if m else 0
        failing = [c["cmd"] for c in checks if not c["ok"]] or [x for x in ((m.group(2) or "") if m else "").split(", ") if x]
        title = f"{ref} checks still fail after {_plural(n, 'fix round')}"
        return title, ("Failing: " + ", ".join(failing) + ".") if failing else _sentence(why)
    if kind == "findings":
        open_ = [f for f in findings if f["status"] == "open"]
        named = "; ".join(f"{f['file']}{':' + str(f['line']) if f['line'] else ''} {f['issue']}".strip() for f in open_)
        detail = f"{_plural(len(open_), 'open finding')}: {named}" if open_ else _sentence(why)
        return f"{ref} review did not converge", detail
    if kind == "handoff-failed":
        return f"{ref} handoff failed", _sentence(why)
    if kind == "question":
        answered = bool(question and question.get("answer"))
        return (f"{ref}: answer sent" if answered else f"{ref} has a question"), (question or {}).get("text") or why
    return f"{ref} needs you", _sentence(why) if why else "It needs a person; its handoff note says why."


# --- a ticket's run: the pipeline and the status line --------------------------------------------

_PHASE_INDEX = {"Plan": 0, "Build": 1, "Review": 2, "Handoff": 3, "Done": 4}


def _step_phase(name: str) -> int | None:
    kind = runmodel._kind_of_step(name)
    return {"plan": 0, "implement": 1, "fix": 1, "review": 2, "handoff": 3}.get(kind) if kind else None


def pipeline_of(row: dict, kind: str | None, liveness: str) -> dict:
    """One state per phase (todo, active, done, waiting, blocked or failed)."""
    status = row["status"]
    if status == "ready":
        return dict.fromkeys(PIPELINE, "done")
    if status == "needs-human" or row["phase"] == "Done":
        # A settled ticket is at Done whatever happened: where it stopped comes from its steps.
        reached = max((i for s in row["steps"] if (i := _step_phase(s["name"])) is not None), default=0)
        at = {"question": 0, "checks-failed": 1, "findings": 2, "handoff-failed": 3}.get(kind or "", reached)
        if status == "needs-human":
            state = "blocked" if kind == "question" else "failed"
        elif status == "planned":
            return {"plan": "done", "build": "todo", "review": "todo", "handoff": "todo"}
        else:  # deferred or stopped: what it finished is done, the rest still to do
            done = {i for s in row["steps"] if s["state"] == "done" and (i := _step_phase(s["name"])) is not None}
            return {p: "done" if i in done else "todo" for i, p in enumerate(PIPELINE)}
        return {p: "done" if i < at else state if i == at else "todo" for i, p in enumerate(PIPELINE)}
    at = _PHASE_INDEX[row["phase"]]
    if row["stage"] == "queued":
        return dict.fromkeys(PIPELINE, "todo")
    if row["stage"] == "waiting":
        current = "waiting"
    elif liveness not in LIVE:
        current = "waiting"  # a stopped run: nothing moves until it is resumed
    else:
        current = "active"
    return {p: "done" if i < at else current if i == at else "todo" for i, p in enumerate(PIPELINE)}


def run_line(row: dict, now_ms: int) -> str:
    """What a ticket of a live run is doing, in words."""
    stage = row["stage"]
    running = [s for s in row["steps"] if s["state"] == "running" and s["name"] != "waited"]
    step = running[-1] if running else None
    took = f" · {short(now_ms - step['startMs'])}" if step else ""
    if stage == "waiting":
        why = row["why"]
        return f"Waiting for {why[len('waits for '):]}" if why.startswith("waits for ") else "Waiting"
    if stage == "queued":
        return "Queued"
    if re.fullmatch(r"plan[0-9]*a[0-9]+", stage):
        return f"Planning with your answer{took}"
    if re.fullmatch(runmodel.PLAN_LABEL, stage):
        return f"Planning{took}"
    if stage == "implement":
        return f"Implementing{took}"
    if m := re.fullmatch(r"fix([0-9]+)", stage):
        return f"Fixing round {m.group(1)}"
    if re.fullmatch(r"resolve[0-9]*", stage):
        return f"Combining{took}"
    if re.fullmatch(r"handoff[0-9]*", stage):
        return "Handoff"
    if stage == "checks":
        return "Checks"
    review = next((s for s in reversed(row["steps"]) if s["name"].startswith("review")), None)
    if review is None:
        return "Review"
    m = re.fullmatch(r"review ([0-9]+)", review["name"])
    marks = review.get("marks") or {}
    lenses = f" · {marks['done']} of {marks['total']} lenses" if review["state"] == "running" and marks else ""
    return f"Review round {m.group(1) if m else 1}{lenses}"


def run_of(row: dict, snap: dict, kind: str | None) -> dict:
    """A ticket's run, from its row of the snapshot."""
    return {
        "jobId": snap["runId"],
        "phase": row["phase"].lower(),
        "stage": row["stage"],
        "pipeline": pipeline_of(row, kind, snap["liveness"]),
        "rounds": row["rounds"],
        "startedMs": row["steps"][0]["startMs"] if row["steps"] else None,
        "agents": [{"label": a["label"], "tool": a.get("tool"), "model": a.get("model"), "startedMs": a["startMs"],
                    "lastCall": a.get("action"),
                    "contextUsed": a["contextPct"] / 100 if runmodel.is_num(a.get("contextPct")) else None,
                    "tokens": None, "costUsd": None} for a in row["running"]],
        "steps": row["steps"],
        "diff": diff_of(row["diff"]),
    }


# --- actions ---------------------------------------------------------------------------------------

def _context(a: screens.Action, snap: dict | None, target: dict | None, ready: list[str], refs: str) -> screens.Context:
    if a.screens == screens.BOARD:
        return screens.Context("board", None, None, tuple(ready), refs)
    return screens.Context("run", snap, target)


def ticket_actions(snap: dict | None, target: dict | None, only: set[str] | None = None) -> list[str]:
    """The ids of the ticket actions that apply to `target` in the run of `snap`."""
    if snap is None or target is None:
        return []
    c = screens.Context("run", snap, target)
    return [a.id for a in screens.ACTIONS if a.on_ticket and (only is None or a.id in only) and a.applies(c)]


def board_action(a: screens.Action, c: screens.Context, enabled: bool) -> dict:
    inputs = [dict(TICKETS_INPUT)] if a.id in ("start", "plan") else [dict(a.input)] if a.input else []
    return {"id": a.id, "label": _cap(a.label(c).strip()), "scope": "ticket" if a.on_ticket else "board",
            "enabled": enabled, "reason": None if enabled else a.why_not(c),
            "confirm": a.sentence(c) if a.confirm else None, "inputs": inputs}


# --- a ticket's row and target: shared by the board and by running an action ---------------------

def run_rows(newest: dict | None, notes: list[dict] | None) -> dict[str, dict]:
    """The newest run's tickets by id, each as the board reads it: a needs-human ticket whose note a
    person marked ready or shipped since that run (`mark`) reads as ready, because the note is newer."""
    by_note = {str(n["id"]): n for n in notes or [] if n.get("id")}
    rows = {}
    for t in newest["tickets"] if newest else []:
        n = by_note.get(t["id"], {})
        if t["status"] == "needs-human" and n.get("status") in ("ready", "shipped") and n.get("run") == newest["runId"]:
            t = {**t, "status": "ready", "why": ""}
        rows[t["id"]] = t
    return rows


def ref_of(tid: str, by_card: dict[str, dict], rows: dict[str, dict]) -> str:
    """A ticket's ref: the tracker's, else the run's, else the usual one for its id."""
    return (by_card.get(tid) or {}).get("ref") or (rows.get(tid) or {}).get("ref") or ref_for(tid)


def ticket_target(tid: str, needs_you: bool, rows: dict[str, dict], note: dict, ref: str) -> tuple[dict | None, set[str] | None]:
    """(target, only) for the ticket actions of a ticket: its row of the newest run, or, when it
    needs you from its ship note alone, a target made from the note, which only `mark-ready` takes."""
    row = rows.get(tid)
    if not needs_you or (row is not None and row["status"] == "needs-human"):
        return row, None
    return {"id": tid, "ref": ref, "status": "needs-human", "why": note_why(note)}, {"mark-ready"}


def with_question(target: dict | None, question: dict | None) -> dict | None:
    """The target of the ticket actions, told whether it waits on a planner's question and whether an
    answer to it is waiting: what the answer action reads. A copy: the snapshot's rows are shared."""
    if target is None:
        return None
    return {**target, "question": question is not None, "answered": bool(question and question.get("answer"))}


# --- the board -------------------------------------------------------------------------------------

def _job(s: dict) -> dict:
    n = len(s["tickets"])
    title = f"{'Plan-only run' if s['planOnly'] else 'Sprint run'} · {_plural(n, 'ticket')}"
    by = lambda *st: [t["id"] for t in s["tickets"] if t["status"] in st]  # noqa: E731
    return {"id": s["runId"], "kind": "sprint", "title": title, "state": s["liveness"], "startedMs": s["startedMs"],
            "finishedMs": s["finishedMs"], "progress": s["progress"], "needsYou": s["counts"]["needsHuman"],
            "ticketIds": [t["id"] for t in s["tickets"]], "phases": s["phases"],
            "usage": {"tokens": s["usage"]["tokens"], "costUsd": s["usage"]["costUsd"]}, "log": s["log"][-4:],
            "output": ({"ready": by("ready", "planned"), "needsYou": by("needs-human"), "deferred": by("deferred")}
                       if s["liveness"] == "finished" else None)}


def board(cards: list[dict] | None, notes: list[dict] | None, stack: dict | None, snaps: list[dict],
          checks: dict[str, list[dict]], details: dict[str, dict], project: dict, now_ms: int,
          shipped_cap: int = SHIPPED_CAP, questions: dict[str, dict] | None = None) -> dict:
    """The board (`board-1`). `cards` are `tickets --board`, `notes` the ship notes, `stack` the stack
    plan (each None when it could not be read), `snaps` the runs' snapshots, the newest last, and
    `checks`, `details` and `questions` the latest checks, the detail and the planner's open question
    of the newest run's tickets that need you (`gather`)."""
    questions = questions or {}
    cards = [c for c in cards or [] if c.get("id")]
    notes = [n for n in notes or [] if n.get("id")]
    newest = snaps[-1] if snaps else None
    live = bool(newest) and newest["liveness"] in LIVE
    by_card = {str(c["id"]): c for c in cards}
    by_note = {str(n["id"]): n for n in notes}
    rows = run_rows(newest, notes)
    shipped_ids = {i for i, n in by_note.items() if n.get("status") == "shipped"}

    # The columns: the tracker, then the ship notes, then the newest run; later rules win.
    column: dict[str, str] = {}
    line: dict[str, str] = {}
    for tid, c in by_card.items():
        stage = c.get("stage")
        if stage == "backlog":
            column[tid] = "backlog"
        elif stage == "ready":
            column[tid] = "running" if c.get("status") == "in-flight" else "ready"
        elif stage == "doing":
            column[tid] = "running"
        elif stage == "review":
            column[tid] = "shipped"
        if column.get(tid) == "running":
            line[tid] = "In progress"
    tracked = dict(column)
    for tid, n in by_note.items():
        to = {"needs-human": "needs-you", "ready": "to-ship", "shipped": "shipped"}.get(n.get("status"))
        if to:
            column[tid] = to
            line.pop(tid, None)
    def stale(tid: str) -> bool:
        return tid in by_note and by_note[tid].get("run") != newest["runId"]

    for tid, row in rows.items():
        unsettled = row["phase"] != "Done" and row["status"] not in NOT_OPEN
        if row["status"] == "needs-human":
            column[tid] = "needs-you"
        elif unsettled and live:
            column[tid] = "running"
        elif row["status"] == "planned" and stale(tid):
            column[tid] = tracked.get(tid, "ready")
        elif (unsettled or row["status"] in ("stopped", "deferred")) and by_card.get(tid, {}).get("stage") != "done":
            if stale(tid):  # this run took it up again: an older run's note no longer says where it is
                column[tid] = tracked.get(tid, "ready")
            else:
                column.setdefault(tid, "ready")  # it keeps its tracker column
            if unsettled or row["status"] == "stopped":
                line[tid] = "Stopped · resume the run"
            else:
                line[tid] = f"Deferred · {row['why']}" if row["why"] else "Deferred"

    # The stack plan: where each ready ticket sits, and what is under it.
    stacks_in = stack.get("stacks") if isinstance(stack, dict) and isinstance(stack.get("stacks"), list) else []
    ship_stacks, where = [], {}
    for i, s in enumerate(stacks_in):
        members = [t for t in s.get("tickets") or [] if isinstance(t, dict) and t.get("id")]
        branch_of = {t.get("branch"): str(t["id"]) for t in members if t.get("branch")}
        anchor = (s.get("anchor") or {}).get("branch") or ""
        out = []
        for k, t in enumerate(members):
            tid = str(t["id"])
            below = branch_of.get(t.get("parent")) if t.get("parent") != t.get("branch") else None
            out.append({"id": tid, "branch": t.get("branch") or "", "commit": t.get("commit") or None, "below": below})
            where[tid] = (k + 1, len(members), below, re.sub(r"^origin/", "", anchor))
        ship_stacks.append({"id": f"stack-{i + 1}", "base": anchor, "tickets": out})

    def ref(tid: str) -> str:
        return ref_of(tid, by_card, rows)

    # What needs a person.
    attention, att_of = [], {}
    for tid in sorted((t for t, col in column.items() if col == "needs-you"), key=lambda t: _natural(ref(t))):
        row = rows.get(tid) if (rows.get(tid) or {}).get("status") == "needs-human" else None
        note = by_note.get(tid, {})
        why = row["why"] if row else note_why(note)
        question = questions.get(tid) if row else None
        kind = kind_of(why, row, question)
        found = findings_of(details.get(tid)) if row else []
        got = checks.get(tid, []) if row else []
        title, detail = attention_text(kind, ref(tid), why, got, found, question)
        ends = [s["endMs"] for s in (row or {}).get("steps", []) if s.get("endMs")]
        since = max(ends) if ends else parse_ms(note.get("updated")) or (newest["lastChangeMs"] if newest else now_ms)
        target, only = ticket_target(tid, True, rows, note, ref(tid))  # a note alone: only mark-ready
        acts = ticket_actions(newest, with_question(target, question), only)
        asks = {"options": list(question["options"]), "answer": question["answer"]} if question else {}
        item = {"id": f"att-{tid}", "ticketId": tid, "jobId": newest["runId"] if row else None, "kind": kind,
                "title": title, "detail": detail, "sinceMs": since, **asks, "actions": acts}
        attention.append(item)
        att_of[tid] = {"kind": kind, "sinceMs": since, "text": detail, **asks,
                       **({"checks": got} if kind == "checks-failed" else {})}
        line[tid] = title
    attention.sort(key=lambda a: a["sinceMs"])
    if newest and newest["liveness"] == "stopped":
        open_ = [t for t in newest["tickets"] if t["phase"] != "Done" and t["status"] not in NOT_OPEN]
        c = screens.Context("run", newest, None)
        attention.insert(0, {
            "id": f"att-stopped-{newest['runId']}", "ticketId": None, "jobId": newest["runId"], "kind": "stopped",
            "title": "The run stopped",
            "detail": f"The runner is no longer running, with {_plural(len(open_), 'ticket')} unfinished. Resume it to carry on.",
            "sinceMs": newest["lastChangeMs"],
            "actions": [a.id for a in screens.ACTIONS if a.id in ("resume", "stop-run") and a.applies(c)]})

    # The tickets.
    tickets = []
    for tid, col in column.items():
        card, note, row = by_card.get(tid, {}), by_note.get(tid, {}), rows.get(tid)
        if col == "to-ship" and tid in where:
            k, n, below, anchor = where[tid]
            on = ref(below) if below else anchor
            line[tid] = f"Stack {k} of {n}" + (f" · on {on}" if on else "")
        elif col == "to-ship":
            line[tid] = "Ready to ship"
        if col == "running" and row and live and row["phase"] != "Done":
            line[tid] = run_line(row, now_ms)
        blocked_by = [b for b in card.get("blockers") or [] if b not in shipped_ids and column.get(b) != "shipped"]
        if col in ("backlog", "ready") and blocked_by and tid not in line:
            line[tid] = "After " + ", ".join(ref(b) for b in blocked_by)
        pr = None
        if m := re.search(r"/pull/(\d+)", note.get("pr") or ""):
            pr = {"number": int(m.group(1)), "title": _section(note.get("body") or "", "PR title") or note.get("title") or "",
                  "state": "merged" if card.get("stage") == "done" else "open", "branch": note.get("branch") or ""}
        if col == "shipped":
            line[tid] = f"PR #{pr['number']} · {pr['state']}" if pr else "Shipped"
        kind = att_of.get(tid, {}).get("kind")
        risk = note.get("risk") if note.get("risk") in ("high", "normal") else (row or {}).get("risk") or "normal"
        t = {
            "id": tid,
            "title": card.get("name") or note.get("title") or (row or {}).get("name") or "",
            "labels": list(card.get("labels") or []),
            "blockedBy": blocked_by,
            "risk": risk,
            "description": card.get("desc") or "",
            "column": col,
            "statusLine": line.get(tid, ""),
            "actions": [],
            "attention": att_of.get(tid),
            "run": run_of(row, newest, kind) if row else None,
            "findings": findings_of(details.get(tid)) if row and tid in att_of else [],
            "pr": pr,
        }
        if tid in att_of:
            t["actions"] = next(a["actions"] for a in attention if a["ticketId"] == tid)
        elif row:
            t["actions"] = ticket_actions(newest, *ticket_target(tid, False, rows, note, ref(tid)))
        handoff = note_handoff(note) if note else None
        if handoff:
            t["handoff"] = handoff
        tickets.append(t)

    shipped = sorted((t for t in tickets if t["column"] == "shipped"), key=lambda t: _natural(ref(t["id"])))
    shipped.sort(key=lambda t: by_note.get(t["id"], {}).get("updated") or "", reverse=True)
    rest = sorted((t for t in tickets if t["column"] != "shipped"),
                  key=lambda t: (COLUMNS.index(t["column"]), _natural(ref(t["id"]))))
    tickets = rest + shipped[:shipped_cap]

    # The actions: the board's, and the ticket ones that apply to at least one ticket.
    ready = [t["id"] for t in tickets if t["column"] == "ready"]
    refs = " ".join(ref(i) for i in ready)
    actions = []
    for a in screens.ACTIONS:
        if a.on_ticket:
            c = screens.Context("run", newest, None)
            actions.append(board_action(a, c, any(a.id in t["actions"] for t in tickets)))
        else:
            c = _context(a, newest, None, ready, refs)
            actions.append(board_action(a, c, a.applies(c)))

    # The glance and the jobs.
    on_board = {t["id"]: t["column"] for t in tickets}
    waiting = [i for i in rows if on_board.get(i) in ("to-ship", "needs-you")]
    if newest is None or (newest["liveness"] == "finished" and not waiting):
        n = len(ready)
        glance = {"state": "idle", "headline": f"{_plural(n, 'ticket')} ready · nothing running", "progress": None,
                  "needsYou": len(attention), "etaMs": None, "jobId": None}
    else:
        state = newest["liveness"]
        if state == "running":
            headline = f"Sprint run · {_plural(len(newest['tickets']), 'ticket')}"
        elif state == "quiet":
            headline = f"Sprint run · {newest['livenessLabel'].split(' (')[0]}"
        elif state == "stopped":
            headline = "Run stopped · resume it to carry on"
        else:
            to_ship = sum(1 for i in rows if on_board.get(i) == "to-ship")
            needs = sum(1 for i in rows if on_board.get(i) == "needs-you")
            parts = [f"{to_ship} ready to ship" if to_ship else "", f"{needs} need{'s' if needs == 1 else ''} you" if needs else ""]
            headline = "Run finished · " + ", ".join(p for p in parts if p)
        glance = {"state": state, "headline": headline, "progress": newest["progress"], "needsYou": len(attention),
                  "etaMs": newest["estimateMs"], "jobId": newest["runId"]}
    jobs = [_job(s) for s in snaps if s is newest or s["liveness"] in LIVE]
    jobs.sort(key=lambda j: j["startedMs"], reverse=True)

    history = []
    for s in sorted(snaps, key=lambda s: s["startedMs"], reverse=True):
        past = runmodel.past_run(s)
        history.append({**past, "kind": "sprint", "title": _job(s)["title"], "finishedMs": s["finishedMs"],
                        "tickets": [t["id"] for t in s["tickets"]]})

    return {
        "shape": SHAPE,
        "nowMs": now_ms,
        "project": project,
        "glance": glance,
        "tickets": tickets,
        "attention": attention,
        "jobs": jobs,
        "ship": {"canShip": any(t["column"] == "to-ship" for t in tickets), "stacks": ship_stacks},
        "drafts": [],
        "actions": actions,
        "history": history,
        "errors": [],
    }


# --- running an action: what a request may run ----------------------------------------------------

def action_context(b: dict, inputs: dict, snap: dict | None, action_id: str,
                   tickets: list[str] | None) -> tuple[screens.Action, screens.Context] | str:
    """The action `action_id` and the context it runs in, from the board `b` just built, the inputs it
    was built from (`cards` and `notes`) and the newest run's snapshot; or, as a string, why it can't
    run. It runs only when the board offers it for those tickets: a board action on the ready tickets
    (all of them by default) or on the run, a ticket action on exactly one ticket whose card lists it.
    Ticket ids come back from the board's own tickets, never from the request."""
    action = next((a for a in screens.ACTIONS if a.id == action_id), None)
    offered = next((x for x in b.get("actions") or [] if x.get("id") == action_id), None)
    if action is None or offered is None:
        return f"There is no action “{action_id}”."
    if not offered.get("enabled"):
        return offered.get("reason") or "That can't run now."
    asked = list(dict.fromkeys(tickets or []))
    on_board = {t["id"]: t for t in b.get("tickets") or []}
    missing = [t for t in asked if t not in on_board]
    if missing:
        return f"{missing[0]} is not on the board."
    by_card = {str(c["id"]): c for c in inputs.get("cards") or [] if c.get("id")}
    rows = run_rows(snap, inputs.get("notes"))
    ref = lambda tid: ref_of(tid, by_card, rows)  # noqa: E731
    if action.screens == screens.BOARD:
        ready = [t["id"] for t in b["tickets"] if t["column"] == "ready"]
        not_ready = [t for t in asked if t not in ready]
        if not_ready:
            return f"{ref(not_ready[0])} is not ready."
        chosen = [t for t in ready if t in asked] if asked else ready
        c = _context(action, snap, None, chosen, " ".join(ref(t) for t in chosen))
    elif not action.on_ticket:
        if asked:
            return "This action takes no tickets."
        c = screens.Context("run", snap, None)
    else:
        if len(asked) != 1:
            return "Pick one ticket."
        tid = asked[0]
        if action_id not in on_board[tid].get("actions", []):
            return action.why_not(screens.Context("run", snap, None)) if action.why_not else "That can't run on this ticket."
        note = next((n for n in inputs.get("notes") or [] if str(n.get("id")) == tid), {})
        target, only = ticket_target(tid, on_board[tid]["column"] == "needs-you", rows, note, ref(tid))
        item = next((a for a in b.get("attention") or [] if a.get("ticketId") == tid), None)
        is_question = item and item.get("kind") == "question" and target is not None and target.get("status") == "needs-human"
        target = with_question(target, {"answer": item.get("answer")} if is_question else None)
        if only is not None and action_id not in only:
            return action.why_not(screens.Context("run", snap, target)) if action.why_not else "That can't run on this ticket."
        c = screens.Context("run", snap, target)
    if not action.applies(c):
        return action.why_not(c) if action.why_not else "That can't run now."
    return action, c
