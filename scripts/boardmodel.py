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
import stacking  # noqa: E402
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

def _context(a: screens.Action, snap: dict | None, target: dict | None, ready: list[str], refs: str,
             ship: dict | None = None, tracker: dict | None = None, planning: dict | None = None) -> screens.Context:
    """The context of an action: a board action on the chosen tickets, a ship on the tickets to ship
    (`ship`: {chosen, refs, squash, shown, running}, `running` the ship job running, as the board
    shows it), one of the board page's own (a new ticket, a move: `tracker` is the project's, and
    `target` the board's ticket; Plan tickets: the plan job still `planning`, as the board shows it),
    or a run action on the newest run."""
    ship = ship or {}
    if a.id == "plan-job":
        return screens.Context("page", None, planning, tracker=tracker)
    if a.screens == screens.PAGE:
        return screens.Context("page", None, target, tracker=tracker)
    if a.id == "ship":
        return screens.Context("board", None, ship.get("running"), tuple(ship.get("chosen") or ()), ship.get("refs") or "",
                               squash=tuple(ship.get("squash") or ()), shown=tuple(ship.get("shown") or ()),
                               confirmed=tuple(ship.get("confirmed") or ()))
    if a.screens == screens.BOARD:
        return screens.Context("board", None, None, tuple(ready), refs)
    return screens.Context("run", snap, target)


def ship_context(b_tickets: list[dict], ship_stacks: list[dict], squash: list[str], jobs: list[dict],
                 ref: Callable[[str], str], asked: list[str] | None = None) -> dict:
    """What the ship action reads: the tickets to ship (those `asked`, all by default) in stack order,
    then the rest of the To ship column; their refs; the ones to squash; `shown`, what its
    confirmation shows (`ship_shown`), and `confirmed`, each of its stacks' commands as a fingerprint
    (`stacking.digest`), which the job's build must match to publish; and the ship job the board
    shows running."""
    to_ship = [t["id"] for t in b_tickets if t["column"] == "to-ship"]
    order = [x["id"] for s in ship_stacks for x in s["tickets"] if x["id"] in to_ship]
    order += [i for i in to_ship if i not in order]
    chosen = [i for i in order if i in asked] if asked else order
    ships = [j for j in jobs if j.get("kind") == "ship"]
    shown = ship_shown(ship_stacks, chosen, ref)
    return {"chosen": chosen, "refs": " ".join(ref(i) for i in chosen), "squash": [i for i in squash if i in chosen],
            "shown": shown, "confirmed": [stacking.digest(s["commands"]) for s in ship_stacks] if shown else [],
            "running": next((j for j in ships if j["state"] == "running"), None)}


def ship_shown(ship_stacks: list[dict], chosen: list[str], ref: Callable[[str], str]) -> list[str]:
    """What the Ship confirmation shows, one line each: what `stack plan` says (each stack, its base
    and its tickets from the bottom up), a blank line, then each stack's push and PR commands as its
    build will run them. Nothing ([]) unless the plan covers exactly the tickets to ship and gives
    commands for each stack: then the ship can't run, because the person would not see what it pushes."""
    planned = [x["id"] for s in ship_stacks for x in s["tickets"]]
    if not chosen or sorted(planned) != sorted(chosen) or not all(s.get("commands") for s in ship_stacks):
        return []
    plan = [f"Stack {i} on {re.sub(r'^origin/', '', s['base']) or 'the base'}: " + ", then ".join(ref(x["id"]) for x in s["tickets"])
            for i, s in enumerate(ship_stacks, 1)]
    return plan + [""] + [cmd for s in ship_stacks for cmd in s["commands"]]


def ticket_actions(snap: dict | None, target: dict | None, only: set[str] | None = None) -> list[str]:
    """The ids of the ticket actions that apply to `target` in the run of `snap`."""
    if snap is None or target is None:
        return []
    c = screens.Context("run", snap, target)
    return [a.id for a in screens.ACTIONS if a.on_ticket and (only is None or a.id in only) and a.applies(c)]


def board_action(a: screens.Action, c: screens.Context, enabled: bool) -> dict:
    """An action as the board offers it. One the page alone offers (ship) has `confirms` too: what
    its confirmation shows (`shown`) as a fingerprint, which the page sends back with it, so that it
    runs only when the server still shows the same."""
    inputs = [dict(TICKETS_INPUT)] if a.id in ("start", "plan") else [dict(i) for i in a.inputs]
    return {"id": a.id, "label": _cap(a.label(c).strip()), "scope": a.scope or ("ticket" if a.on_ticket else "board"),
            "enabled": enabled, "reason": None if enabled else a.why_not(c),
            "confirm": a.sentence(c) if a.confirm else None, "inputs": inputs,
            **({"confirms": stacking.digest(c.shown) if c.shown else None} if a.page_only else {})}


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


def move_target(t: dict, ref: str) -> dict:
    """The target of a move between Backlog and Ready: the board's ticket, not a run's."""
    return {"id": t["id"], "ref": ref, "column": t["column"]}


def move_actions(t: dict, ref: str, tracker: dict | None) -> list[str]:
    """The ids of the moves that apply to a board ticket: only a Backlog or Ready card moves."""
    if t["column"] not in ("backlog", "ready"):
        return []
    c = screens.Context("page", None, move_target(t, ref), tracker=tracker)
    return [a.id for a in screens.ACTIONS if a.screens == screens.PAGE and a.on_ticket and not a.scope and a.applies(c)]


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


# --- a ship job ------------------------------------------------------------------------------------

def _ship_tickets(j: dict) -> list[dict]:
    return [x for s in j["stacks"] for x in s.get("tickets") or [] if isinstance(x, dict) and x.get("id")]


def _publishable(j: dict) -> list[str]:
    """The tickets a ship job's commands publish: the built ones of each stack that has commands."""
    return [str(x["id"]) for s in j["stacks"] if s.get("commands")
            for x in s.get("tickets") or [] if isinstance(x, dict) and x.get("status") == "built"]


def ship_job(j: dict) -> dict:
    """A ship job (`runmodel.jobs`) as a job of the board: its two phases, Build and Push and PRs,
    counted in tickets, and `commands`, each stack's exact publish commands, while it has them."""
    tickets = _ship_tickets(j)
    ids = [str(x["id"]) for x in tickets] or j["ids"]
    built = [x for x in tickets if x.get("status") == "built"]
    publish = _publishable(j)
    phases = [{"name": "Build", "done": len(built), "total": len(ids)},
              {"name": "Push and PRs", "done": sum(1 for i in publish if i in j["published"]), "total": len(publish)}]
    total = sum(p["total"] for p in phases)
    over = j["state"] in ("finished", "failed")
    return {"id": j["id"], "kind": "ship", "title": f"Ship · {_plural(len(ids), 'ticket')}" if ids else "Ship · every ready ticket",
            "state": j["state"], "startedMs": j["createdMs"], "finishedMs": j["finishedMs"],
            "progress": {"done": sum(p["done"] for p in phases), "total": total} if total else None,
            "needsYou": 0, "ticketIds": ids, "phases": phases,
            "usage": {"tokens": None, "costUsd": None}, "log": j["log"][-4:],
            "output": ({"shipped": [i for i in publish if i in j["published"]],
                        "stopped": [str(x["id"]) for x in tickets if x.get("status") != "built"]} if over else None),
            "commands": [list(s["commands"]) for s in j["stacks"] if s.get("commands")]}


def _stat_line(stat) -> str:
    lines = [line.strip() for line in str(stat or "").splitlines() if line.strip()]
    return lines[-1] if lines else ""


def ship_detail(j: dict, ref: Callable[[str], str]) -> str:
    """What the person reads about a ship that did not publish everything, as the ship skill says
    it: what stopped and why, what an agent changed after a rebase, the combine review's findings,
    each ticket's diff size and the warnings. One line each."""
    lines = []
    for x in _ship_tickets(j):
        r = x.get("ref") or ref(str(x["id"]))
        if x.get("status") in ("stopped", "waiting"):
            lines.append(f"{r} {x.get('status')}: {x.get('reason') or 'not built'}")
            continue
        if x.get("risk") == "high":
            lines.append(f"{r} is high risk: it needs a careful review"
                         + (f" (it changes {x['sensitive']})" if x.get("sensitive") else ""))
        resolved = x.get("resolved") or []  # a list from this build; a ticket it did not rebase keeps its note's line
        lines += [f"{r}: an agent {what}" for what in ([resolved] if isinstance(resolved, str) else resolved)
                  if isinstance(what, str) and what]
        for f in x.get("findings") or []:
            if isinstance(f, dict):
                at = f"{f.get('file') or ''}{':' + str(f['line']) if f.get('line') else ''}"
                lines.append(f"{r} combine finding: {at} {f.get('issue') or ''}".rstrip())
        if stat := _stat_line(x.get("stat")):
            lines.append(f"{r}: {stat}")
    return "\n".join(lines + j["warnings"])


def ship_attention(j: dict, ref: Callable[[str], str]) -> dict | None:
    """The needs-you item of the newest ship job: how it ended when it did not publish everything;
    None when it needs nothing. A job the ship skill holds (waiting) is the skill's to publish: the
    board asks nothing about it."""
    base = {"id": f"att-ship-{j['id']}", "ticketId": None, "jobId": j["id"]}
    if j["state"] == "stopped":
        title = "The ship stopped"
        why = f"Its process ended while it was at {j['phase']}. Run ship again."
    elif j["state"] == "failed":
        title, why = "Ship failed", j["error"] or "It failed."
    elif j["outcome"] == "partial":
        title = f"Ship published {len(j['published'])} of {_plural(len(_publishable(j)), 'PR')}"
        why = "; ".join(f"{ref(f['id']) if f.get('id') else 'The stack link'}: {str(f.get('error') or '').splitlines()[0]}"
                        for f in j["failed"]) or "Some tickets were not built."
    elif j["outcome"] == "stopped":
        title, why = "Ship built nothing to publish", ""
    else:
        return None
    detail = "\n".join(x for x in (why, ship_detail(j, ref)) if x)
    return {**base, "kind": "ship-failed", "title": title, "detail": detail, "sinceMs": j["finishedMs"] or j["createdMs"],
            "actions": []}


# --- a plan job and its drafts ---------------------------------------------------------------------

PLAN_TITLE = 60  # characters of the brief in a plan job's title


def _brief_title(brief: str) -> str:
    line = " ".join(str(brief or "").split())
    return line if len(line) <= PLAN_TITLE else line[:PLAN_TITLE - 1].rstrip() + "…"


def _accepted(j: dict) -> int:
    """How many of a plan job's drafts are accepted (or edited) and not added yet."""
    return sum(1 for d in j.get("drafts") or [] if d["status"] in ("accepted", "edited") and not d["ticket"])


def _asks(j: dict) -> bool:
    """Whether a plan job waits on its planner's question."""
    return j["state"] == "waiting" and bool(j.get("question"))


def job_target(j: dict) -> dict:
    """The target of an action on a plan job (`runmodel.jobs`): its question, and its accepted drafts."""
    q = j.get("question") if _asks(j) else None
    return {"kind": "job", "id": j["id"], "state": j["state"], "question": q is not None,
            "answered": bool(q and q.get("answer")), "accepted": _accepted(j) if j["state"] == "finished" else 0}


def draft_target(d: dict, job_id: str) -> dict:
    """The target of an action on a draft: the board's draft, never the request's."""
    return {"kind": "draft", "id": d["id"], "jobId": job_id, "status": d["status"], "title": d["title"], "ticket": d["ticket"]}


def job_actions(target: dict, tracker: dict | None) -> list[str]:
    """The ids of the job-scope actions that apply to a target (a draft, or a plan job)."""
    c = screens.Context("page", None, target, tracker=tracker)
    return [a.id for a in screens.ACTIONS if a.scope == "job" and a.applies(c)]


def plan_job(j: dict, tracker: dict | None = None) -> dict:
    """A plan job (`runmodel.jobs`) as a job of the board: no phases or progress, its brief as its
    input and its drafts as its output, and the job actions that apply to it (adding its accepted drafts)."""
    acts = [a for a in job_actions(job_target(j), tracker) if a != "answer-job"]  # the question's item offers that
    return {"id": j["id"], "kind": "plan", "title": f"Plan: {_brief_title(j.get('brief') or '')}", "state": j["state"],
            "startedMs": j["createdMs"], "finishedMs": j["finishedMs"], "progress": None,
            "needsYou": 1 if _asks(j) and not j["question"].get("answer") else 0, "ticketIds": [], "phases": [],
            "usage": dict(j.get("usage") or {"tokens": None, "costUsd": None}), "log": j["log"][-4:],
            "input": {"brief": j.get("brief") or ""},
            "output": {"drafts": [d["id"] for d in j.get("drafts") or []], "accepted": _accepted(j)}
            if j["state"] == "finished" else None,
            "actions": acts}


def plan_attention(j: dict, tracker: dict | None = None) -> dict | None:
    """The needs-you item of the newest plan job: its planner's question while it waits on it (answered
    in place, as a ticket's is), or how it ended when it failed or its process died; else None."""
    base = {"id": f"att-plan-{j['id']}", "ticketId": None, "jobId": j["id"]}
    ends = [s["endMs"] for s in j.get("steps") or [] if isinstance(s.get("endMs"), int)]
    since = max(ends) if ends else j["createdMs"]
    if _asks(j):
        q = j["question"]
        return {**base, "kind": "question",
                "title": "The planner has your answer" if q.get("answer") else "The planner has a question",
                "detail": q["text"], "sinceMs": since, "options": list(q.get("options") or []), "answer": q.get("answer"),
                "actions": job_actions(job_target(j), tracker)}
    if j["state"] == "failed":
        title, detail = "Planning failed", _sentence(j.get("error") or "The planner failed.")
    elif j["state"] == "stopped":
        title, detail = "The plan job stopped", "Its process ended while the planner was drafting. Plan the tickets again."
    else:
        return None
    return {**base, "kind": "plan-failed", "title": title, "detail": detail,
            "sinceMs": j["finishedMs"] or since, "actions": []}


def drafts_of(plans: list[dict], tracker: dict | None = None) -> tuple[list[dict], dict | None]:
    """(drafts, job): the drafts of the newest plan job that finished with drafts, while any of them is
    still to decide on or to add (neither dropped nor added), each with its `jobId`, its `ticket` once
    added, and the job actions that apply to it; and that job. ([], None) when there are none."""
    done = next((j for j in reversed(plans) if j["state"] == "finished" and j.get("drafts")), None)
    if done is None or all(d["status"] == "dropped" or d["ticket"] for d in done["drafts"]):
        return [], None
    out = [{**d, "jobId": done["id"], "actions": job_actions(draft_target(d, done["id"]), tracker)} for d in done["drafts"]]
    return out, done


def board(cards: list[dict] | None, notes: list[dict] | None, stack: dict | None, snaps: list[dict],
          checks: dict[str, list[dict]], details: dict[str, dict], project: dict, now_ms: int,
          shipped_cap: int = SHIPPED_CAP, questions: dict[str, dict] | None = None, jobs: list[dict] | None = None) -> dict:
    """The board (`board-1`). `cards` are `tickets --board`, `notes` the ship notes, `stack` the stack
    plan (each None when it could not be read), `snaps` the runs' snapshots, the newest last, and
    `checks`, `details` and `questions` the latest checks, the detail and the planner's open question
    of the newest run's tickets that need you (`gather`). `jobs` are the jobs that are not sprint runs
    (`runmodel.jobs`), oldest first: ships and plan jobs."""
    questions = questions or {}
    tracker = project.get("tracker") if isinstance(project, dict) else None
    ships = [j for j in jobs or [] if j.get("kind") == "ship"]
    plans = [j for j in jobs or [] if j.get("kind") == "plan"]
    newest_plan = plans[-1] if plans else None
    planning = next((j for j in reversed(plans) if j["state"] in ("running", "waiting")), None)
    drafts, drafted = drafts_of(plans, tracker)
    newest_ship = ships[-1] if ships else None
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
        # the push and PR commands its build will run, with placeholders for what the build fills in
        commands = [c for c in s.get("preview") or [] if isinstance(c, str)]
        ship_stacks.append({"id": f"stack-{i + 1}", "base": anchor, "tickets": out, "commands": commands})
    squash = [str(x["id"]) for x in (stack.get("squash") if isinstance(stack, dict) else None) or []
              if isinstance(x, dict) and x.get("id")]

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
        t["actions"] = t["actions"] + move_actions(t, ref(tid), tracker)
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
    # The ship jobs the board shows: the newest, and any still running.
    ship_jobs = [ship_job(j) for j in ships if j is newest_ship or j["state"] == "running"]
    ship = ship_context(tickets, ship_stacks, squash, ship_jobs, ref)
    # The plan jobs the board shows: the newest, any still running or waiting, and the one whose drafts it shows.
    plan_jobs = [plan_job(j, tracker) for j in plans if j is newest_plan or j is planning or j is drafted]
    plan_item = plan_attention(newest_plan, tracker) if newest_plan else None
    if plan_item and plan_item["kind"] == "plan-failed" and newest and (newest["startedMs"] or 0) > newest_plan["createdMs"]:
        plan_item = None  # a sprint run started since: that is what the board is about now
    planning_job = next((x for x in plan_jobs if planning and x["id"] == planning["id"]), None)
    offered_on = [*drafts, *plan_jobs, *([plan_item] if plan_item else [])]
    actions = []
    for a in screens.ACTIONS:
        if a.scope == "job":
            c = _context(a, newest, None, [], "", tracker=tracker)
            actions.append(board_action(a, c, any(a.id in x["actions"] for x in offered_on)))
        elif a.on_ticket:
            c = _context(a, newest, None, [], "", tracker=tracker)
            actions.append(board_action(a, c, any(a.id in t["actions"] for t in tickets)))
        else:
            c = _context(a, newest, None, ready, refs, ship, tracker, planning_job)
            actions.append(board_action(a, c, a.applies(c)))

    # What the newest ship needs: unless a sprint run started after it, which is what the board is about now.
    if newest_ship and (newest is None or newest_ship["createdMs"] >= newest["startedMs"]):
        item = ship_attention(newest_ship, ref)
        if item:
            attention.insert(1 if attention and attention[0]["kind"] == "stopped" else 0, item)
    if plan_item:
        attention.append(plan_item)

    # The glance and the jobs.
    on_board = {t["id"]: t["column"] for t in tickets}
    waiting = [i for i in rows if on_board.get(i) in ("to-ship", "needs-you")]
    active = newest_ship if newest_ship and newest_ship["state"] in ("running", "waiting") else None
    if active and (newest is None or newest["liveness"] not in LIVE or active["createdMs"] >= newest["startedMs"]):
        job = next(j for j in ship_jobs if j["id"] == active["id"])
        n = len(job["ticketIds"])
        if active["state"] == "waiting":
            headline = "Ship built · the ship skill confirms the push"
        elif active["phase"] == "publish":
            headline = f"Shipping · publishing {_plural(job['phases'][1]['total'], 'PR')}"
        else:
            headline = "Shipping · building the PR stacks" + (f" of {_plural(n, 'ticket')}" if n else "")
        glance = {"state": active["state"], "headline": headline, "progress": job["progress"], "needsYou": len(attention),
                  "etaMs": None, "jobId": active["id"]}
    elif planning and (newest is None or newest["liveness"] not in LIVE):
        headline = "Planning · the planner asks" if planning["state"] == "waiting" else "Planning · drafting tickets"
        glance = {"state": planning["state"], "headline": headline, "progress": None, "needsYou": len(attention),
                  "etaMs": None, "jobId": planning["id"]}
    elif newest is None or (newest["liveness"] == "finished" and not waiting):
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
    jobs_out = [_job(s) for s in snaps if s is newest or s["liveness"] in LIVE] + ship_jobs + plan_jobs
    jobs_out.sort(key=lambda j: j["startedMs"] or 0, reverse=True)

    history = []
    for s in snaps:
        past = runmodel.past_run(s)
        history.append({**past, "kind": "sprint", "title": _job(s)["title"], "finishedMs": s["finishedMs"],
                        "tickets": [t["id"] for t in s["tickets"]]})
    done = next((j for j in reversed(ships) if j["state"] in ("finished", "failed", "stopped")), None)
    if done:  # the newest ship that ended
        shown = ship_job(done)
        end = done["finishedMs"] or now_ms
        history.append({"id": done["id"], "outcome": done["outcome"] or done["state"], "startedMs": done["createdMs"],
                        "durationMs": max(0, end - done["createdMs"]), "costUsd": None, "tickets": shown["ticketIds"],
                        "ready": 0, "needsYou": 0, "kind": "ship", "title": shown["title"], "finishedMs": done["finishedMs"],
                        "prs": len(shown["output"]["shipped"]) if shown["output"] else 0})
    for ended in (j for j in plans if j["state"] in ("finished", "failed", "stopped")):  # the plan jobs that ended
        end = ended["finishedMs"] or now_ms
        history.append({"id": ended["id"], "outcome": ended["outcome"] or ended["state"], "startedMs": ended["createdMs"],
                        "durationMs": max(0, end - ended["createdMs"]), "costUsd": (ended.get("usage") or {}).get("costUsd"),
                        "tickets": [], "ready": 0, "needsYou": 0, "kind": "plan",
                        "title": f"Plan: {_brief_title(ended.get('brief') or '')}", "finishedMs": ended["finishedMs"],
                        "drafts": len(ended.get("drafts") or [])})
    history.sort(key=lambda h: h["startedMs"] or 0, reverse=True)

    return {
        "shape": SHAPE,
        "nowMs": now_ms,
        "project": project,
        "glance": glance,
        "tickets": tickets,
        "attention": attention,
        "jobs": jobs_out,
        "ship": {"canShip": any(t["column"] == "to-ship" for t in tickets), "stacks": ship_stacks, "squash": squash},
        "drafts": drafts,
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
    tracker = (b.get("project") or {}).get("tracker")
    if action.scope == "job":
        # On a draft or a plan job: exactly one id, found in the board's own lists, which give the target.
        if len(asked) != 1:
            return "Pick one draft or plan job."
        x = asked[0]
        draft = next((d for d in b.get("drafts") or [] if d.get("id") == x), None)
        job = next((j for j in b.get("jobs") or [] if j.get("kind") == "plan" and j.get("id") == x), None)
        item = next((a for a in b.get("attention") or [] if a.get("jobId") == x and a.get("ticketId") is None
                     and a.get("kind") == "question"), None)
        if draft is not None:
            target, offered_here = draft_target(draft, draft["jobId"]), draft.get("actions") or []
        elif job is not None:
            asks = item is not None
            target = {"kind": "job", "id": job["id"], "state": job["state"], "question": asks,
                      "answered": bool(asks and item.get("answer")), "accepted": (job.get("output") or {}).get("accepted") or 0}
            offered_here = [*(job.get("actions") or []), *((item or {}).get("actions") or [])]
        else:
            return f"{x} is not a draft or a plan job on the board."
        c = screens.Context("page", None, target, tracker=tracker)
        if action_id not in offered_here:
            return action.why_not(c) if action.why_not else "That can't run on this draft."
        if not action.applies(c):
            return action.why_not(c) if action.why_not else "That can't run now."
        return action, c
    on_board = {t["id"]: t for t in b.get("tickets") or []}
    missing = [t for t in asked if t not in on_board]
    if missing:
        return f"{missing[0]} is not on the board."
    by_card = {str(c["id"]): c for c in inputs.get("cards") or [] if c.get("id")}
    rows = run_rows(snap, inputs.get("notes"))
    ref = lambda tid: ref_of(tid, by_card, rows)  # noqa: E731
    if action.id == "ship":
        # The tickets to ship, and what the confirmation showed, come from the board's own lists.
        to_ship = [t["id"] for t in b["tickets"] if t["column"] == "to-ship"]
        not_ready = [t for t in asked if t not in to_ship]
        if not_ready:
            return f"{ref(not_ready[0])} is not ready to ship."
        got = b.get("ship") or {}
        ship = ship_context(b["tickets"], got.get("stacks") or [], got.get("squash") or [], b.get("jobs") or [], ref, asked)
        c = _context(action, snap, None, [], "", ship)
    elif action.screens == screens.PAGE:
        # The board page's own: a new ticket and Plan tickets take none; a move takes one ticket whose card lists it.
        if not action.on_ticket:
            if asked:
                return "This action takes no tickets."
            planning = next((j for j in b.get("jobs") or [] if j.get("kind") == "plan" and j.get("state") in ("running", "waiting")), None)
            c = _context(action, snap, None, [], "", tracker=tracker, planning=planning)
        else:
            if len(asked) != 1:
                return "Pick one ticket."
            t = on_board[asked[0]]
            if action_id not in t.get("actions", []):
                return action.why_not(_context(action, snap, move_target(t, ref(t["id"])), [], "", tracker=tracker))
            c = _context(action, snap, move_target(t, ref(t["id"])), [], "", tracker=tracker)
    elif action.screens == screens.BOARD:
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
