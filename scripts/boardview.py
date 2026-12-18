"""The dashboard's board session: one browser tab's view of the board (`boardmodel`, shape `board-1`),
the drawer open on one of its tickets, and the board's actions.

The tracker's cards, the ship notes and the stack plan are slow to read, so they come from a shared
`screens.FactoryFeed` over `supersprint.py board --inputs`; the runs are read in process on every
refresh, through the session's `screens.RunReader`, whose builder and detailer keep what did not
change. The drawer is the Detailer's detail of the open ticket, built again on every refresh so it
follows the ticket live. An action is named by its id and runs only when the board just built offers
it for those tickets (`boardmodel.action_context`), through the same command runner and wording as
the screens (`screens.run_action`). Standard library only.
"""

from __future__ import annotations

import dataclasses
import json
import sys
from pathlib import Path
from typing import Callable
from urllib.parse import quote, unquote

sys.path.insert(0, str(Path(__file__).resolve().parent))
import boardmodel  # noqa: E402
import runmodel  # noqa: E402
import screens  # noqa: E402
import stacking  # noqa: E402


MAX_ANSWER = 2000  # characters in an answer to a planner (as `supersprint.py answer` takes)
# What each typed input may be, as `supersprint.py create` takes it: (what it is called, its cap).
TYPED = {"answer": ("an answer", MAX_ANSWER), "title": ("a title", 200), "description": ("a description", 20000),
         "brief": ("a brief", 4000)}
MAX_LABELS, MAX_LABEL = 20, 50


def typed_values(inputs: tuple[dict, ...], given: dict | None) -> dict | str:
    """What the person typed for an action's `inputs`, checked: {name: value} (text stripped, labels a
    list of short strings), or why it can't be taken. An unknown name, a required text that is empty,
    text with a NUL or over its cap, and labels that are not a short list of short strings are refused."""
    given = given if isinstance(given, dict) else {}
    names = [i["name"] for i in inputs]
    if not inputs:
        return "This action takes no input." if given else {}
    if set(given) - set(names):
        return "This action takes only " + ", ".join(TYPED.get(n, (n, 0))[0] for n in names) + "."
    out: dict = {}
    for i in inputs:
        name, raw = i["name"], given.get(i["name"])
        if i["kind"] == "labels":
            raw = raw or []
            if not (isinstance(raw, list) and len(raw) <= MAX_LABELS and all(
                    isinstance(x, str) and len(x.strip()) <= MAX_LABEL and not set(x) & {"\x00", "\n", "\r"} for x in raw)):
                return f"Labels are at most {MAX_LABELS}, each one line of at most {MAX_LABEL} characters."
            out[name] = list(dict.fromkeys(x.strip() for x in raw if x.strip()))
            continue
        what, cap = TYPED.get(name, (name, MAX_ANSWER))
        text = raw.strip() if isinstance(raw, str) else ""
        if i.get("required") and not text:
            return f"Type {what} first."
        if "\x00" in text or len(text) > cap or (name == "title" and "\n" in text):
            return f"{what[0].upper()}{what[1:]} is plain text of at most {cap} characters" + (
                " on one line." if name == "title" else ".")
        out[name] = text
    return out


def parse_location(at: str) -> str | None:
    """The ticket a drawer location names ("ticket/<id>", percent-encoded), or None: "" and anything
    malformed open no drawer. The id is only compared with the board's tickets, never joined into a path."""
    raw = (at or "").strip().strip("/")
    if not raw:
        return None
    parts = [unquote(p) for p in raw.split("/")]
    if len(parts) != 2 or parts[0] != "ticket" or not parts[1]:
        return None
    return parts[1]


def location_of(tid: str | None) -> str:
    return f"ticket/{quote(tid, safe='')}" if tid else ""


class Details:
    """The Detailer's details for one session, with one `runmodel.Detailer` for each item asked for,
    all on the reader's builder: a Detailer keeps only its last detail, and the board asks for every
    ticket that needs you and then the drawer's on each refresh. Items not asked for in a refresh are
    let go (`prune`)."""

    def __init__(self, builder: runmodel.Builder):
        self.builder = builder
        self.by: dict[tuple[str, str, str], runmodel.Detailer] = {}
        self.used: set[tuple[str, str, str]] = set()

    def detail(self, run_dir: Path, snap: dict, ticket: str, label: str | None = None, now_ms: int | None = None) -> dict | None:
        key = (str(run_dir), ticket, label or "")
        self.used.add(key)
        if key not in self.by:
            self.by[key] = runmodel.Detailer(builder=self.builder)
        return self.by[key].detail(run_dir, snap, ticket, label, now_ms)

    def prune(self) -> None:
        self.by = {k: v for k, v in self.by.items() if k in self.used}
        self.used = set()


def created_of(out: str) -> dict | None:
    """The ticket `supersprint.py create` added ({id, ref}), from its JSON line, or None."""
    try:
        got = json.loads(out.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return None
    if isinstance(got, dict) and isinstance(got.get("id"), str) and isinstance(got.get("ref"), str):
        return {"id": got["id"], "ref": got["ref"]}
    return None


class BoardSession:
    """One tab's board: rebuilt on `refresh()`, with the drawer at `goto()`'s location and the notice
    of the last action. `inputs` is the shared feed of `board --inputs` (None: this view has no
    tracker, only the runs); `run_command` runs the actions' commands (None: it can't)."""

    def __init__(self, state_dir: Path, clock: Callable[[], int] = runmodel.clock,
                 run_command: screens.Runner | None = None, reader: screens.RunReader | None = None,
                 inputs: screens.FactoryFeed | None = None):
        self.state_dir = Path(state_dir)
        self.clock = clock
        self.run_command = run_command
        self.reader = reader or screens.RunReader(self.state_dir)
        self.inputs = inputs
        self.details = Details(self.reader.builder)
        self.board: dict = {}
        self.data: dict = {}
        self.read = inputs is None  # whether the tracker inputs were read at least once
        self.snap: dict | None = None  # the newest run's
        self.snaps: dict[str, dict] = {}  # every run's, by run id
        self.ticket: str | None = None  # the drawer's ticket
        self.drawer: dict | None = None
        self.notice: dict | None = None
        self._state = ""
        self._ships: dict[str, tuple[str, str]] | None = None  # each ship job's state at the last refresh
        self.refresh()

    # --- building ------------------------------------------------------------------------------

    def refresh(self) -> bool:
        """Build the board and the drawer again; True when what a tab shows changed (the clock alone
        moving `nowMs` is no change)."""
        now = self.clock()
        data, errors = {}, []
        jobs = runmodel.jobs(self.reader.runs_dir, self.reader.alive)
        ships = {j["id"]: (j["state"], j["phase"]) for j in jobs if j["kind"] == "ship"}
        if self.inputs is not None and self._ships is not None and ships != self._ships:
            self.inputs.stale()  # a ship built or published: its tickets' notes and the stack plan moved
        self._ships = ships
        if self.inputs is not None:
            got, at, error = self.inputs.get()
            if isinstance(got, dict):
                data = got
            self.read = self.read or at is not None or bool(error)  # a failed read: no use waiting for it
            errors = [e for e in (got or {}).get("errors") or [] if isinstance(e, str)] if isinstance(got, dict) else []
            if error:
                errors.append(error)
        snaps, checks, details, questions = boardmodel.gather(self.reader.runs_dir, now, self.reader.alive,
                                                   builder=self.reader.builder, detailer=self.details)
        project = data.get("project") if isinstance(data.get("project"), dict) else {}
        listed = lambda key: data.get(key) if isinstance(data.get(key), list) else None  # noqa: E731
        stack = data.get("stack") if isinstance(data.get("stack"), dict) else None
        self.data = {"cards": listed("cards"), "notes": listed("notes")}
        self.board = boardmodel.board(self.data["cards"], self.data["notes"], stack, snaps, checks, details, project, now,
                                      questions=questions, jobs=jobs)
        self.board["errors"] = errors
        self.snap = snaps[-1] if snaps else None
        self.snaps = {snap["runId"]: snap for snap in snaps}
        self.drawer = self._drawer(now)
        self.details.prune()
        state = self.state()
        changed = state != self._state
        self._state = state
        return changed

    def _drawer(self, now: int) -> dict | None:
        if self.ticket is None:
            return None
        t = next((t for t in self.board["tickets"] if t["id"] == self.ticket), None)
        if t is None:
            if self.read:  # not on the board that was read: it names nothing
                self.ticket = None
            return None  # else the tracker is not read yet: keep it until it is
        run_id = (t.get("run") or {}).get("jobId") or self._note_run(t["id"])
        snap = self.snaps.get(run_id) if run_id else None
        detail = self.details.detail(self.reader.runs_dir / run_id, snap, t["id"], None, now) if snap else None
        return {"ticketId": t["id"], "runId": run_id, "detail": detail}

    def _note_run(self, tid: str) -> str | None:
        """The run a ticket's ship note names, when that run's folder is still there: a ticket built in
        an earlier run (waiting to ship, or needing you from its note) has no card run on a newer board."""
        note = next((n for n in self.data.get("notes") or [] if isinstance(n, dict) and str(n.get("id")) == tid), {})
        run = note.get("run")
        return run if isinstance(run, str) and run in self.snaps else None

    def state(self) -> str:
        """What a tab shows, to compare: the board without its clock, the drawer, the notice and the location."""
        board = {k: v for k, v in self.board.items() if k != "nowMs"}
        return json.dumps({"board": board, "drawer": self.drawer, "notice": self.notice, "location": self.location()},
                          sort_keys=True, ensure_ascii=False)

    def payload(self) -> dict:
        return {"board": self.board, "drawer": self.drawer, "notice": self.notice, "location": self.location()}

    def live(self) -> bool:
        """Whether to look again soon: a job is moving (a run, or a ship, whichever the glance shows), or
        the tracker is not read yet."""
        return (self.board.get("glance", {}).get("state") in boardmodel.LIVE or not self.read
                or any(j.get("state") in boardmodel.LIVE for j in self.board.get("jobs") or []))

    def location(self) -> str:
        return location_of(self.ticket)

    # --- moving and acting ---------------------------------------------------------------------

    def goto(self, at: str) -> None:
        """Open the drawer at a location ("ticket/<id>"), or close it ("" or anything it can't read)."""
        self.ticket = parse_location(at)
        self.notice = None
        self.refresh()

    def act(self, action_id: str, tickets: list[str] | None = None, given: dict | None = None,
            confirms: str | None = None) -> tuple[int, dict]:
        """Run an action of the board just built: (HTTP status, answer). An unknown id is 404; one the
        board does not offer for those tickets is 409 with the reason, and runs nothing. `given` is
        what the person typed, by the action's input names ({"answer": "…"}, or a new ticket's
        {"title", "description", "labels"}); a name it does not take, or text that is empty or too
        long, is 400 (`typed_values`). `confirms` is the action's `confirms` the page showed
        (ship): when the board just built shows something else, it is 409 and runs nothing."""
        known = next((a for a in screens.ACTIONS if a.id == action_id), None)
        if known is None:
            return 404, {"ok": False, "notice": {"text": f"There is no action “{action_id}”.", "tone": "error"}}
        typed = typed_values(known.inputs, given)
        if isinstance(typed, str):
            return 400, {"ok": False, "notice": {"text": typed, "tone": "error"}}
        self.refresh()
        got = boardmodel.action_context(self.board, self.data, self.snap, action_id, tickets)
        if isinstance(got, str):
            return 409, {"ok": False, "notice": {"text": got, "tone": "error"}}
        action, c = got
        if action.page_only and (not confirms or confirms != stacking.digest(c.shown)):
            return 409, {"ok": False, "notice": {"text": "What it runs changed since the confirmation showed it: "
                                                         "look at it again.", "tone": "error"}}
        if typed:
            c = dataclasses.replace(c, typed=typed, given=typed.get("answer", ""))
        out: list[str] = []

        def run(argv: list[str]) -> tuple[int, str, str]:
            got = self.run_command(argv)
            out.append(got[1])
            return got

        text, tone, ok = screens.run_action(run if self.run_command else None, action, c)
        if ok and self.inputs is not None:
            self.inputs.stale()  # a started, marked, moved or new ticket moves on the board
        self.notice = {"text": text, "tone": tone}
        self.refresh()
        created = created_of(out[-1]) if ok and out and action.id == "new-ticket" else None
        return 200, {"ok": ok, **self.payload(), **({"created": created} if created else {})}
