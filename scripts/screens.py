"""The screen model: the panel's screens as plain data, for every renderer but the panel.

A `Session` is one window's view of a project's state folder: the web dashboard keeps one per
browser tab, the terminal UI one per terminal. It returns the current screen, takes key presses,
clicks, the filter's text and locations, and refreshes. As in the panel, 1-4 show the Board, Runs,
the Run screen (the newest run) and Ship. Enter (or a click) opens the focused ticket, agent or run,
or selects a ticket on the Board and Ship; Esc undoes one layer at a time, and what is open is read
again on every refresh while it shows. An action's key asks first and runs on its second press; the
actions, and with them the keys on offer and the help, come from one table (`ACTIONS`). It draws
nothing, and it never reads files or runs processes itself: runs come from its reader (`RunReader`,
over `runmodel`; the Board and Ship from the reader's `FactoryFeed`, read slowly and in the
background), the time from its clock, and actions go through its command runner. Tests replace any
of them.

A screen is JSON-able data:

    screen  = {shape, title, header: [line], sections: [section], aside: [section],
               focus: key | None, notice, noticeTone, keys: [key], pending: action id | None,
               filter, filtering, help: {title, rows: [key]} | None, live, location, trail: [location]}
    key     = {key, label, press}
    line    = [cell]
    cell    = {text, tone?, bold?, drop?}
    section = {key, title, rows: [row]}
    row     = {key, cells: [cell], bar?: {done, total, tone?, running?}, block?: {kind, text},
               children: [row], focusable, link: {href?, go?, copy?} | None, actions, current?}

`block` is long text each renderer shows its own way, by kind: plan, stat (a diff stat), diff,
handoff (Markdown), answer (JSON) and prompt. A `link` goes to `href` (http or https only), or to
another `go` location of the same session, and offers `copy`, a value to copy. `aside` is what sits
beside an opened item when there is room: the run's tickets. `location` names what is shown, so a
renderer can keep it in its address and come back to it (`Session.goto`); `trail` is the locations
back leads through, the shown one last.

A `key` is one the person can press here: how it is written, what it does, and `press`, the key a
click on it sends, so a click and a key press reach the same place. `notice` is the question of an
action waiting for its second press (tone warning), else the last action's result (ok, or error),
else a note that the run can't be read right now. `filtering` says the filter field is open. The
locations of the factory screens are `board`, `runs` and `ship`; a past run's trail starts at `runs`.

Tones are a fixed set: accent, ok, warning, error, dim. `drop` says what a narrow view leaves out
first: 1 cost, 2 tokens, 3 the context bar, 4 the model; a cell without it always shows. A cell
that can drop carries its own separator, so the cells left always read as one line.

The wording is the panel's (`panel/hooks/views.tsx`), ported one for one: keep the two in step until
the panel renders these screens too. Standard library only.
"""

from __future__ import annotations

import json
import re
import sys
import threading
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Callable
from urllib.parse import quote, unquote

sys.path.insert(0, str(Path(__file__).resolve().parent))
import runmodel  # noqa: E402
from runmodel import js_round, short  # noqa: E402

SHAPE = "screen-2"
RUNS_EVERY_MS = 3000  # how often a session looks for a newer run
FACTORY_EVERY_MS = 10_000  # how often the board, past runs and ship list are read: slow, the tracker is

# What a narrow view drops, first to last.
DROP_COST, DROP_TOKENS, DROP_CONTEXT, DROP_MODEL = 1, 2, 3, 4

LIVENESS_TONE = {"running": "accent", "quiet": "warning", "stopped": "error", "finished": "ok"}

EMPTY_TEXT = ("No supersprint run in this project yet. Start one with the sprint skill or "
              "`supersprint.py run --detach`; this page updates when one starts.")

DOWN = {"j", "ArrowDown", "Down", "Tab", "down"}
UP = {"k", "ArrowUp", "Up", "Shift+Tab", "BackTab", "up"}
OPEN = {"Enter", "enter"}
ESCAPE = {"Escape", "escape"}  # one layer at a time
BACK = {"h"}  # the panel's keys: esc h


# --- the cells -----------------------------------------------------------------------------------

def cell(text: str, tone: str | None = None, drop: int | None = None, bold: bool = False) -> dict:
    c = {"text": text}
    if tone:
        c["tone"] = tone
    if drop:
        c["drop"] = drop
    if bold:
        c["bold"] = True
    return c


def row(key: str, cells: list[dict], children: list[dict] | None = None, focusable: bool = False, bar: dict | None = None) -> dict:
    r = {"key": key, "cells": cells, "children": children or [], "focusable": focusable, "link": None, "actions": []}
    if bar is not None:
        r["bar"] = bar
    return r


def text_of(cells: list[dict]) -> str:
    """The cells as one line, nothing dropped."""
    return "".join(c["text"] for c in cells)


# --- the panel's wording (views.tsx) -------------------------------------------------------------

def elapsed(s: dict) -> str:
    """The run's elapsed time in the header: 7m28s, 36m20s, 1h02m."""
    end = s.get("finishedMs") or (s["lastChangeMs"] if s["liveness"] == "stopped" else s["nowMs"])
    sec = max(0, js_round((end - s["startedMs"]) / 1000))
    m = sec // 60
    if m >= 60:
        return f"{m // 60}h{m % 60:02d}m"
    return f"{sec}s" if sec < 60 else f"{m}m{sec % 60:02d}s"


def tokens(n: float) -> str:
    """840, 41k, 1.2M."""
    if n < 1000:
        return str(int(n))
    if n < 1_000_000:
        return f"{js_round(n / 1000)}k"
    text = fixed(n / 1_000_000, 1)
    return (text[:-2] if text.endswith(".0") else text) + "M"


def fixed(x: float, digits: int) -> str:
    """Number.toFixed: an exact tie rounds up (0.125 -> 0.13), where Python's format rounds to even."""
    return str(Decimal(x + 0.0).quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP))


def cost(usd: float) -> str:
    return "<$0.01" if 0 < usd < 0.01 else f"${fixed(usd, 2)}"


def spend(u: dict) -> list[dict]:
    """The run's reported spend as cells, each with its leading separator: ` · 1.2M tok`, ` · $3.41`.
    None before any agent reported."""
    if not u.get("agents"):
        return []
    out = [cell(f" · {tokens(u['tokens'])} tok", "dim", DROP_TOKENS)]
    if u.get("costUsd") is not None:
        out.append(cell(f" · {cost(u['costUsd'])}", "dim", DROP_COST))
    return out


def context_bar(pct: float) -> str:
    """How full an agent's context is: `▓▓▓░░ 61%`."""
    cells = 5
    full = max(0, min(cells, js_round((pct / 100) * cells)))
    return f"{'▓' * full}{'░' * (cells - full)} {pct}%"


def icon(t: dict) -> str:
    status = t["status"]
    if status == "stopped":
        return "■"
    if status in ("ready", "planned"):
        return "✔"
    if status == "needs-human":
        return "✖"
    if status == "deferred":
        return "↷"
    return "⏸" if t["stage"] == "waiting" else "●"


def tone(t: dict) -> str:
    status = t["status"]
    if status == "stopped":
        return "warning"
    if status in ("ready", "planned"):
        return "ok"
    if status == "needs-human":
        return "error"
    if status == "deferred" or t["stage"] == "waiting":
        return "warning"
    return "accent"


def detail(t: dict, s: dict) -> str:
    """What the ticket is doing now: the agents running with how long, whom it waits for, or its
    outcome; then the size of its change and its fix rounds."""
    if t["phase"] == "Done":
        now = t["why"] or t["status"]
    elif t["stage"] == "waiting":
        wait = next((x for x in t["steps"] if x["state"] == "waiting"), None)
        now = (t["why"] or "waiting") + (f" · {short(s['nowMs'] - wait['startMs'])}" if wait else "")
    elif t["running"]:
        now = ", ".join(f"{a['label']} {short(s['nowMs'] - a['startMs'])}" for a in t["running"])
    else:
        now = f"stopped at {t['stage']}" if s["liveness"] == "stopped" else t["stage"]
    rounds = t.get("rounds") or 0
    return (now + (f" · {t['diff']}" if t.get("diff") else "")
            + (f" · {rounds} fix round{'s' if rounds > 1 else ''}" if rounds else ""))


GLYPH = {"done": "✔", "running": "●", "waiting": "⏸", "failed": "✖"}


def strip(t: dict, s: dict) -> list[dict]:
    """The ticket's strip: each step with its duration, the current one counting up, as cells. Its
    tokens and cost can drop; the parentheses go with the last part that shows inside them."""
    out: list[dict] = []
    for i, step in enumerate(t["steps"]):
        end = step["endMs"] if step.get("endMs") is not None else s["nowMs"]
        marks = f" {'●' * step['marks']['done']}{'○' * (step['marks']['total'] - step['marks']['done'])}" if step.get("marks") else ""
        name = f"{step['name']} for {step['note']}" if step.get("note") else step["name"]
        head = f"{' → ' if i else ''}{GLYPH[step['state']]} {name}{marks} {short(end - step['startMs'])}"
        about = step.get("reason") if step["state"] == "failed" else step.get("result")
        inner: list[tuple[str, int | None]] = [(about, None)] if about else []
        if step.get("tokens"):
            inner.append((f"{tokens(step['tokens'])} tok", DROP_TOKENS))
        if step.get("costUsd") is not None:
            inner.append((cost(step["costUsd"]), DROP_COST))
        out.append(cell(head, "dim"))
        if inner:
            closing = None if any(d is None for _, d in inner) else max(d for _, d in inner)
            for j, (text, drop) in enumerate(inner):
                out.append(cell(f"{' (' if j == 0 else ' · '}{text}", "dim", drop))
            out.append(cell(")", "dim", closing))
    return out


def agent_line(a: dict, s: dict) -> list[dict]:
    """One running agent under its ticket: label, tool and model, how long, what it does, its
    context. The model and the context bar can drop."""
    out = [cell(a["label"])]
    if a.get("tool"):
        out.append(cell(f" · {a['tool']}"))
        if a.get("model"):
            out.append(cell(f" {a['model']}", drop=DROP_MODEL))
    elif a.get("model"):
        out.append(cell(f" · {a['model']}", drop=DROP_MODEL))
    out.append(cell(f" · {short(s['nowMs'] - a['startMs'])}"))
    if a.get("action"):
        out.append(cell(f" · {a['action']}"))
    if a.get("contextPct") is not None:
        out.append(cell(f" · ctx {context_bar(a['contextPct'])}", drop=DROP_CONTEXT))
    elif a.get("contextTokens") is not None:
        out.append(cell(f" · ctx {tokens(a['contextTokens'])}", drop=DROP_CONTEXT))
    return out


def phase_mark(p: dict, s: dict) -> dict:
    """A finished phase is ok. The phase a ticket is in right now is accent, and when nothing in it
    has finished yet its bar runs, so an empty 0/1 does not look idle. A stopped run stays still."""
    is_done = p["total"] > 0 and p["done"] == p["total"]
    live = s["liveness"] in ("running", "quiet")
    is_active = not is_done and live and any(t["phase"] == p["name"] for t in s["tickets"])
    bar = {"done": p["done"], "total": p["total"]}
    if is_done:
        bar["tone"] = "ok"
    elif is_active:
        bar["tone"] = "accent"
    if is_active and p["done"] == 0:
        bar["running"] = True
    return bar


# --- the screens ---------------------------------------------------------------------------------

def ticket_key(tid: str) -> str:
    return f"t:{tid}"


def agent_key(tid: str, label: str) -> str:
    return f"a:{tid}:{label}"


def ticket_of(key: str | None) -> str | None:
    """The ticket a row key belongs to: `t:<id>` or `a:<id>:<label>`; None for any other row."""
    if key and key.startswith("t:"):
        return key[2:]
    if key and key.startswith("a:"):
        return key.split(":")[1]
    return None


def ticket_row(t: dict, s: dict) -> dict:
    cells = [cell(f"{icon(t)} ", tone(t)), cell(t["ref"], bold=True), cell(f" {t['name']} "), cell(f"· {detail(t, s)}", "dim")]
    if t["risk"] == "high":
        cells.append(cell(" · high risk", "warning"))
    children = []
    if t["steps"]:
        children.append(row(f"{ticket_key(t['id'])}:strip", strip(t, s)))
    n = len(t["running"])
    for i, a in enumerate(t["running"]):
        children.append(row(agent_key(t["id"], a["label"]),
                            [cell("└ " if i == n - 1 else "├ ", "dim"), cell("● ", "accent"), *agent_line(a, s)], focusable=True))
    return row(ticket_key(t["id"]), cells, children, focusable=True)


def matches(query: str, *texts: str) -> bool:
    """Whether the filter lets a ticket through: by id, ref or name, case ignored."""
    q = query.strip().lower()
    return not q or any(q in x.lower() for x in texts)


def no_match(query: str) -> dict:
    return row("none", [cell(f"No ticket matches “{query}”. Esc clears the filter.", "dim")])


def tickets_section(s: dict, query: str) -> dict:
    shown = [t for t in s["tickets"] if matches(query, t["id"], t["ref"], t["name"])]
    rows = [ticket_row(t, s) for t in shown]
    if not query:
        return {"key": "tickets", "title": f"Tickets · {len(s['tickets'])}", "rows": rows}
    rows = rows or [no_match(query)]
    return {"key": "tickets", "title": f"Tickets · {len(shown)} of {len(s['tickets'])} matching “{query}”", "rows": rows}


def run_screen(s: dict, query: str = "") -> dict:
    header = [cell(s["livenessLabel"], LIVENESS_TONE.get(s["liveness"])), cell(f" · {elapsed(s)}", "dim")]
    if s.get("estimateMs"):
        header.append(cell(f" · ~{short(s['estimateMs'])} left", "dim"))
    header += spend(s["usage"])
    if s.get("tools"):
        header.append(cell(f" · {s['tools']}", "dim"))
    progress = s["progress"]
    sections = [
        {"key": "run", "title": "", "rows": [
            row("run", [cell("Run"), cell(f" {progress['done']}/{progress['total']} steps", "dim")],
                bar={"done": progress["done"], "total": progress["total"]})]},
        {"key": "phases", "title": "Phases", "rows": [
            row(f"p:{p['name']}", [cell(p["name"]), cell(f" {p['done']}/{p['total']}", "dim")], bar=phase_mark(p, s))
            for p in s["phases"]]},
        tickets_section(s, query),
    ]
    if s["log"]:
        sections.append({"key": "log", "title": "", "rows": [row(f"l:{i}", [cell(line, "dim")]) for i, line in enumerate(s["log"])]})
    return screen(f"run {s['runId']}", [header], sections, live=s["liveness"] in ("running", "quiet"))


def screen(title: str, header: list[list[dict]], sections: list[dict], live: bool = False) -> dict:
    return {"shape": SHAPE, "title": title, "header": header, "sections": sections, "focus": None, "notice": "",
            "noticeTone": None, "keys": [], "pending": None, "filter": "", "filtering": False, "help": None, "live": live}


def message_screen(title: str, text: str) -> dict:
    return screen(title, [], [{"key": "message", "title": "", "rows": [row("message", [cell(text, "dim")])]}])


def focusable(rows: list[dict]) -> list[str]:
    """The keys the focus moves over, in the order they are drawn."""
    out = []
    for r in rows:
        if r["focusable"]:
            out.append(r["key"])
        out += focusable(r["children"])
    return out


# --- the factory screens: Board, Runs and Ship -------------------------------------------------------
#
# Their rows are keyed b:<id> (a board card), r:<run> (a run), s:<id> (a ticket ready to ship) and
# x:<id> (a shipped one, not focusable). The
# board and the ship list come from the factory view (`runmodel.factory`, through a FactoryFeed); the
# runs from the runs' snapshots.

OUTCOME_TONE = {"running": "accent", "stopped": "error", "finished": "ok"}


def mark(selected: bool) -> dict:
    return cell("● ", "accent") if selected else cell("  ")


def board_screen(f: dict, selected: list[str], query: str) -> dict:
    cards = [c for c in f["board"] if matches(query, c["id"], c["ref"], c["name"])]
    sections = []
    for column in runmodel.COLUMNS:
        here = [c for c in cards if c["column"] == column]
        if here:
            sections.append({"key": "col-" + column.lower().replace(" ", "-"), "title": f"{column} · {len(here)}", "rows": [
                row(f"b:{c['id']}", [mark(c["id"] in selected), cell(c["ref"], bold=True), cell(f" {c['name']}"),
                                     *([cell(f" · {c['reason']}", "dim")] if c["reason"] else [])], focusable=True)
                for c in here]})
    if not sections:
        sections = [{"key": "board", "title": "", "rows": [no_match(query) if query else row("none", [cell("The board is empty.", "dim")])]}]
    return screen("board", [], sections)


def runs_screen(runs: list[dict]) -> dict:
    rows = []
    for r in runs:
        counts = f" · {short(r['durationMs'])} · {r['tickets']} tickets · {r['ready']} ready"
        counts += f" · {r['needsYou']} need you" if r["needsYou"] else ""
        rows.append(row(f"r:{r['id']}", [cell(r["id"], bold=True), cell(f" {r['outcome']}", OUTCOME_TONE.get(r["outcome"])),
                                          cell(counts, "dim"),
                                          *([cell(f" · {cost(r['costUsd'])}", "dim", drop=1)] if r["costUsd"] is not None else [])],
                        focusable=True))
    return screen("runs", [], [{"key": "runs", "title": f"Runs · {len(runs)}", "rows": rows or [row("none", [cell("No runs yet.", "dim")])]}])


def ready_to_ship(f: dict) -> list[dict]:
    return [t for t in f["ship"] if t["status"] == "ready"]


def ship_request(f: dict, selected: list[str]) -> str:
    """The request to give the agent for the chosen tickets, else every ready one: the ship skill's
    slash command, since that skill runs only when the person asks for it."""
    ready = ready_to_ship(f)
    chosen = [t for t in ready if t["id"] in selected] or ready
    return "/supersprint:ship " + " ".join(t["ref"] for t in chosen)


def ship_screen(f: dict, selected: list[str], query: str) -> dict:
    ready = ready_to_ship(f)
    shown = [t for t in ready if matches(query, t["id"], t["ref"], t["title"])]
    shipped = [t for t in f["ship"] if t["status"] == "shipped"]
    sections = []
    if ready:
        request = ship_request(f, selected)
        r = row("request", [cell(request, bold=True)])
        r["link"] = {"copy": request}
        sections.append({"key": "request", "title": "To ship, ask your agent", "rows": [r]})
    rows = [row(f"s:{t['id']}", [mark(t["id"] in selected), cell(t["ref"], bold=True), cell(f" {t['title']}"),
                                 *([cell(f" · {t['stack']}", "dim")] if t["stack"] else []),
                                 *([cell(" · high risk", "warning")] if t["risk"] == "high" else []),
                                 *([cell(f" · {t['commit']}", "dim")] if t["commit"] else [])], focusable=True)
            for t in shown]
    empty = no_match(query) if query and ready else row("none", [cell("Nothing is ready to ship.", "dim")])
    sections.append({"key": "ready", "title": f"Ready to ship · {len(shown)}", "rows": rows or [empty]})
    if shipped:
        done = []
        for t in shipped:
            r = row(f"x:{t['id']}", [cell(f"{t['ref']} {t['title']}" + (f" · {t['pr']}" if t["pr"] else ""), "dim")])
            if web_url(t["pr"]):
                r["link"] = {"href": web_url(t["pr"])}
            done.append(r)
        sections.append({"key": "shipped", "title": f"Shipped · {len(shipped)}", "rows": done})
    return screen("ship", [], sections)


class FactoryFeed:
    """The factory view, read through `source` on a slow cadence (FACTORY_EVERY_MS) and shared by every
    session of a dashboard. A read runs in the background, one at a time, so a slow tracker never
    holds up a screen; a failed read keeps the last good view and says why. `source` is what reads
    it (the dashboard runs `supersprint.py factory`); tests pass `background=False`."""

    def __init__(self, source: Callable[[], dict], clock: Callable[[], int] = runmodel.clock, background: bool = True):
        self.source = source
        self.clock = clock
        self.background = background
        self.lock = threading.Lock()
        self.data: dict | None = None
        self.at: int | None = None  # when the last good read ended
        self.error = ""  # why the last read failed
        self.asked_at: int | None = None
        self.thread: threading.Thread | None = None

    def get(self) -> tuple[dict | None, int | None, str]:
        """The last good view, when it was read, and why the last read failed; a read starts when one is due."""
        with self.lock:
            due = (self.thread is None or not self.thread.is_alive()) and (
                self.asked_at is None or self.clock() - self.asked_at >= FACTORY_EVERY_MS)
            if due:
                self.asked_at = self.clock()
                if self.background:
                    self.thread = threading.Thread(target=self._read, daemon=True)
                    self.thread.start()  # under the lock: the next look sees it alive
        if due and not self.background:
            self._read()
        with self.lock:
            return self.data, self.at, self.error

    def stale(self) -> None:
        """Read again at the next look: something was just started."""
        with self.lock:
            self.asked_at = None

    def wait(self, timeout: float) -> None:
        thread = self.thread
        if thread is not None and thread.is_alive():
            thread.join(timeout)

    def _read(self) -> None:
        try:
            data, error = self.source(), ""
        except Exception as e:  # noqa: BLE001 - whatever went wrong is shown
            data, error = None, str(e) or type(e).__name__
        with self.lock:
            if isinstance(data, dict):
                self.data, self.at = data, self.clock()
            self.error = error


# --- where a screen is: its location ----------------------------------------------------------------
#
# A location names what is open, so a renderer can keep it in its address: "" is the run screen of
# the newest run; "run/<id>" a run; "run/<id>/ticket/<ticket>" a ticket of it, and
# ".../agent/<label>" one of its agents. Each part is percent-encoded.

def item_location(run_id: str, item: dict) -> str:
    at = f"run/{quote(run_id, safe='')}/ticket/{quote(item['id'], safe='')}"
    return at + (f"/agent/{quote(item['label'], safe='')}" if item["kind"] == "agent" else "")


def parse_location(at: str, runs: list[str]) -> tuple[str | None, list[dict]] | None:
    """(run, stack) of a location; None when it names nothing: a malformed one, or a run that is not
    there. Names are only parsed here, never joined into a path."""
    raw = (at or "").strip().strip("/")
    if not raw:
        return None, []
    parts = [unquote(p) for p in raw.split("/")]
    if len(parts) not in (2, 4, 6) or parts[0] != "run" or parts[1] not in runs or not all(parts):
        return None
    if len(parts) == 2:
        return parts[1], []
    if parts[2] != "ticket":
        return None
    stack = [{"kind": "ticket", "id": parts[3]}]
    if len(parts) == 6:
        if parts[4] != "agent":
            return None
        stack.append({"kind": "agent", "id": parts[3], "label": parts[5]})
    return parts[1], stack


def screen_key(stack: list[dict]) -> str:
    """The screen shown, for the focus kept on each: 'run', 'ticket:<id>' or 'agent:<id>:<label>'."""
    if not stack:
        return "run"
    item = stack[-1]
    return f"ticket:{item['id']}" if item["kind"] == "ticket" else f"agent:{item['id']}:{item['label']}"


# --- an opened ticket or agent ----------------------------------------------------------------------

CALL_GLYPH = {"done": "✔", "running": "●", "failed": "✖"}
CALL_TONE = {"done": "ok", "running": "accent", "failed": "error"}
SEVERITY_TONE = {"blocker": "error", "major": "warning", "minor": "dim"}
SEVERITIES = ("blocker", "major", "minor")
FEED_GLYPH = {"tool": "⚙", "text": "›", "result": "✔"}
_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


def block(key: str, kind: str, text: str) -> dict:
    """Long text a renderer shows its own way: plan, stat, diff, handoff (Markdown), answer, prompt."""
    r = row(key, [])
    r["block"] = {"kind": kind, "text": text}
    return r


def note(key: str, text: str) -> dict:
    return row(key, [cell(text, "dim")])


def web_url(url: str) -> str | None:
    """An address a page may link to: http(s) only."""
    return url if isinstance(url, str) and re.match(r"https?://[^\s]+\Z", url) else None


def section(key: str, title: str, rows: list[dict]) -> dict:
    return {"key": key, "title": title, "rows": rows}


def finding_row(key: str, f: dict) -> dict:
    tag = " · refuted" if f["refuted"] else " · confirmed" if f["verified"] else ""
    where = f"{f['file']}:{f['line']}" if f["file"] and f["line"] is not None else f["file"]
    dim = "dim" if f["refuted"] else None
    cells = [cell(f["severity"], SEVERITY_TONE.get(f["severity"], "dim"))]
    if f["lens"] or tag:
        cells.append(cell(f" ({f['lens']}{tag})" if f["lens"] else tag, "dim"))
    if where:
        cells.append(cell(f" {where}", dim))
    cells.append(cell(f" {f['issue']}", dim))
    return row(key, cells)


def review_section(r: dict) -> dict:
    live = [f for f in r["findings"] if not f["refuted"]]
    by = [(sev, sum(1 for f in live if f["severity"] == sev)) for sev in SEVERITIES]
    by = [(sev, n) for sev, n in by if n]
    number = f" {r['round'] + 1}" if r["round"] else ""
    counts = ", ".join(f"{n} {sev}" for sev, n in by) if by else "no findings"
    title = f"Review{number} · {counts}"
    order = sorted(r["findings"], key=lambda f: (f["refuted"], SEVERITIES.index(f["severity"]) if f["severity"] in SEVERITIES else -1))
    rows = [finding_row(f"f:{i}", f) for i, f in enumerate(order)]
    if r.get("fix"):
        rows.append(row("fix", [cell(f"→ {r['fix']['label'].replace('fix', 'fix ', 1)}: ", "accent"), cell(r["fix"]["summary"])]))
    return section(f"review-{r['round']}", title, rows)


def place_row(key: str, label: str, value: str, href: str | None = None, copy: bool = True) -> dict:
    """Where a ticket lives: a branch, worktree, commit or pull request, as a link and a value to copy."""
    r = row(key, [cell(f"{label} ", "dim"), cell(value)])
    link = {}
    if web_url(href or ""):
        link["href"] = href
    if copy:
        link["copy"] = value
    r["link"] = link
    return r


def ticket_screen(s: dict, t: dict, d: dict, repo: str | None) -> tuple[dict, list[str]]:
    """A ticket: its line and strip; its plan, agents (each opens), review rounds and fixes, change,
    where it lives, full diff and handoff note."""
    header = [ticket_row(t, s)["cells"]]
    if t["steps"]:
        header.append(strip(t, s))
    plan_rows = []
    if d["plan"]:
        if d["plan"]["summary"]:
            plan_rows.append(block("plan-text", "plan", d["plan"]["summary"]))
        files = d["plan"]["files"]
        if files:
            plan_rows.append(note("plan-files", f"{len(files)} file{'' if len(files) == 1 else 's'}: {', '.join(files)}"))
    sections = [section("plan", "Plan", plan_rows or [note("plan-none", "No plan yet.")])]

    agent_rows = []
    for a in d["agents"]:
        took = short((a["endMs"] if a["endMs"] is not None else s["nowMs"]) - a["startMs"])
        when = f"running {took}" if a["state"] == "running" else "failed" if a["state"] == "failed" else took
        agent_rows.append(row(agent_key(d["id"], a["label"]), [cell(f"{CALL_GLYPH[a['state']]} ", CALL_TONE[a["state"]]),
                                                             cell(a["label"]), cell(f" · {when}", "dim")], focusable=True))
    sections.append(section("agents", f"Agents · {len(d['agents'])}", agent_rows))
    sections += [review_section(r) for r in d["rounds"]]

    base = f"https://github.com/{repo}" if repo else None
    change = [block("stat", "stat", d["diffStat"])] if d["diffStat"] else [note("stat-none", "No change yet.")]
    if d["branch"]:
        change.append(place_row("branch", "branch", d["branch"], base and f"{base}/tree/{quote(d['branch'], safe='/')}"))
    if d["worktree"]:
        change.append(place_row("worktree", "worktree", d["worktree"]))  # a browser will not open a folder from a page
    if d["commit"]:
        change.append(place_row("commit", "commit", d["commit"], base and f"{base}/commit/{quote(d['commit'], safe='')}"))
    if web_url(d.get("pr", "")):
        change.append(place_row("pr", "pull request", d["pr"], d["pr"], copy=False))
    against = f" · against {d['base']}" if d["base"] else ""
    sections.append(section("change", f"Change{against}", change))
    sections.append(section("diff", "Diff", [block("diff-text", "diff", d["diff"])] if d.get("diff") else [note("diff-none", "No change yet.")]))
    sections.append(section("handoff", "Handoff note",
                            [block("handoff-text", "handoff", d["handoff"])] if d["handoff"] else [note("handoff-none", "Not handed off yet.")]))
    sc = screen(f"run {s['runId']} › {t['ref']} {t['name']}", header, sections)
    return sc, [r["key"] for r in agent_rows]


def agent_screen(s: dict, d: dict) -> dict:
    """One agent call: who, how long and what it cost; what it did (live); its answer; its prompt."""
    took = short((d["endMs"] if d["endMs"] is not None else s["nowMs"]) - d["startMs"])
    u = d["usage"] or {}
    if d["state"] == "running":
        state = f"running {took}"
    elif d["state"] == "failed":
        state = f"failed after {took}"
    else:
        state = f"done in {short(u['durationMs']) if u.get('durationMs') else took}"
    facts = [" ".join(x for x in (d.get("tool"), d.get("model")) if x), state,
             f"{tokens(u['tokens'])} tok" if u.get("tokens") else "",
             cost(u["costUsd"]) if u.get("costUsd") is not None else "",
             f"exit {u['exitCode']}" if u.get("exitCode") is not None else ""]
    header = [[cell(f"{CALL_GLYPH[d['state']]} ", CALL_TONE[d["state"]]), cell(f"{d['ref']} {d['label']}", bold=True),
               cell(f" · {' · '.join(f for f in facts if f)}", "dim")]]
    if d.get("reason"):
        header.append([cell(f"failed: {d['reason']}", "error")])
    feed_rows = [row(f"feed:{i}", [cell(f"{FEED_GLYPH[x['kind']]} ", "ok" if x["kind"] == "result" else "accent"),
                                   cell(x["text"], "dim" if x["kind"] == "text" else None)])
                 for i, x in enumerate(d["feed"])]
    if not feed_rows:
        feed_rows = [note("feed-none", "Nothing streamed yet." if d.get("tool") else "This tool streams nothing the panel can read.")]
    shown = len(d["prompt"].split("\n"))
    lines = f"first {shown} of {d['promptLines']} lines" if shown < d["promptLines"] else f"{d['promptLines']} lines"
    sections = [
        section("activity", f"Activity{' · live' if d['state'] == 'running' else ''}", feed_rows),
        section("answer", "Answer", [block("answer-text", "answer", d["answer"])] if d["answer"]
                else [note("answer-none", "Not answered yet." if d["state"] == "running" else "No answer.")]),
        section("prompt", f"Prompt · {lines}", [block("prompt-text", "prompt", d["prompt"])]),
    ]
    return screen(f"run {s['runId']} › {d['ref']} › {d['label']}", header, sections)


def aside(s: dict, current: str) -> list[dict]:
    """The run's tickets, beside an opened one when there is room: each links to its ticket."""
    rows = []
    for t in s["tickets"]:
        r = row(f"side:{t['id']}", [cell(f"{icon(t)} ", tone(t)), cell(t["ref"], bold=True), cell(f" {t['name']}")])
        r["link"] = {"go": item_location(s["runId"], {"kind": "ticket", "id": t["id"]})}
        if t["id"] == current:
            r["current"] = True
        rows.append(r)
    return [section("aside", f"Tickets · {len(rows)}", rows)]


# --- the reader: the run model, behind one seam ----------------------------------------------------

class RunReader:
    """A session's way to the project's runs: `runmodel` over `<state>/runs`, with one builder kept
    across refreshes so a rebuild reuses what did not change, and one detailer for what is open.
    `alive` and `git` are the run model's seams. A run whose run.json does not parse reads as None,
    so the session can say so, even when the builder still remembers its last good parse."""

    def __init__(self, state_dir: Path, alive: Callable[[object], bool] | None = None,
                 git: Callable[[list[str]], tuple[int, str]] | None = None, factory: FactoryFeed | None = None):
        self.state_dir = Path(state_dir)
        self.runs_dir = self.state_dir / "runs"
        self.alive = alive
        self.factory = factory  # the board, past runs and ship list; None: this view has none
        self.builder = runmodel.Builder(git)
        self.detailer = runmodel.Detailer(builder=self.builder)
        self._checked: dict[str, tuple[tuple[int, int], bool]] = {}
        self._repo: tuple[tuple[int, int], str | None] | None = None

    def runs(self) -> list[str]:
        return runmodel.runs(self.runs_dir)

    def _readable(self, path: Path) -> bool:
        try:
            st = path.stat()
        except OSError:
            return False
        sig = (st.st_mtime_ns, st.st_size)
        known = self._checked.get(str(path))
        if known and known[0] == sig:
            return known[1]
        try:
            ok = isinstance(json.loads(path.read_text(encoding="utf-8")), dict)
        except (OSError, ValueError, UnicodeDecodeError, RecursionError):
            ok = False
        self._checked[str(path)] = (sig, ok)
        return ok

    def snapshot(self, run_id: str, now_ms: int) -> dict | None:
        run_dir = self.runs_dir / run_id
        if not self._readable(run_dir / "run.json"):
            return None
        return runmodel.read(run_dir, now_ms, self.alive, self.builder)

    def detail(self, run_id: str, snap: dict, ticket: str, label: str | None, now_ms: int) -> dict | None:
        """The opened ticket or agent of the run (runmodel.Detailer), read again only when it changed."""
        return self.detailer.detail(self.runs_dir / run_id, snap, ticket, label, now_ms)

    def repo(self) -> str | None:
        """The project's GitHub repository (`owner/name` in config.json), for links; None without one."""
        path = self.state_dir / "config.json"
        try:
            st = path.stat()
        except OSError:
            return None
        sig = (st.st_mtime_ns, st.st_size)
        if self._repo is None or self._repo[0] != sig:
            try:
                value = json.loads(path.read_text(encoding="utf-8")).get("repo")
            except (OSError, ValueError, UnicodeDecodeError, AttributeError, RecursionError):
                value = None
            self._repo = (sig, value if isinstance(value, str) and _REPO.fullmatch(value) else None)
        return self._repo[1]


# --- acting: the action table ---------------------------------------------------------------------
#
# The panel's table (`panel/hooks/actions.ts`), ported one for one for the run and its opened items;
# the Board and Ship come with their screens. The keys on offer and the help are built from it, so a
# key, its label and what it runs cannot drift apart. Each action is a CLI call, through the session's
# command runner: nothing here writes a run file.

LIVE = {"running", "quiet"}
SETTLED = {"ready", "deferred", "stopped", "planned", "needs-human"}
RUN_SCREENS = frozenset({"run", "ticket", "agent"})


@dataclass(frozen=True)
class Context:
    """What an action reads: the screen shown (run, ticket, agent, board, runs or ship), the shown run's
    snapshot, the ticket an action on a ticket is for (the open one, else the focused row's), and on
    the Board the tickets chosen (the selected ones, else the focused card) with their refs, and what the
    person typed for an action that takes text: `given` for the board's answer to a planner, `typed`
    by input name for the rest (a new ticket's title, description and labels). On the board page,
    `tracker` is what the board knows of the tracker ({kind, create, backlog}: `board --inputs`)."""
    screen: str
    snap: dict | None
    target: dict | None
    chosen: tuple[str, ...] = ()
    refs: str = ""
    given: str = ""
    squash: tuple[str, ...] = ()  # of the chosen tickets, those the person agreed to squash into one commit
    shown: tuple[str, ...] = ()  # what a ship's confirmation shows: the stack plan and its commands, one per line
    confirmed: tuple[str, ...] = ()  # each shown stack's commands as a fingerprint: the ship publishes only those
    typed: dict | None = None  # what the person typed, by input name
    tracker: dict | None = None  # the board page's tracker: {kind, create, backlog}


@dataclass(frozen=True)
class Action:
    id: str
    key: str
    screens: frozenset[str]  # where it is offered
    on_ticket: bool  # it needs a target ticket
    when: Callable[[Context], bool]
    label: Callable[[Context], str]
    confirm: Callable[[Context], str] | None  # None: it changes nothing, so it runs on the first press
    argv: Callable[[Context], list[str]]
    done: Callable[[Context, str], str]  # the notice after it ran, from its output
    # The board's wording (boardmodel): the one sentence that says what will happen, asked before it
    # runs, and why it can't run here. Both are safe to call when the action does not apply.
    sentence: Callable[[Context], str] | None = None
    why_not: Callable[[Context], str] | None = None
    # What the person types for it, each {name, kind, placeholder?, required?}. An action that takes
    # text runs only from the board, which has the fields: the screens never offer it on a key.
    inputs: tuple[dict, ...] = ()
    # Offered only on the board page, whose confirmation shows what the person must see first (a
    # ship's stack plan and commands); the screens and the TUI keep their own way (the Ship screen's
    # request).
    page_only: bool = False
    # Where the board offers it, when that is neither the board nor a ticket: "job", for an action on a
    # plan job's draft or on the plan job itself (its question, adding its drafts).
    scope: str = ""

    def applies(self, c: Context) -> bool:
        if c.screen not in self.screens or (c.screen in RUN_SCREENS and c.snap is None):
            return False
        return (c.target is not None or not self.on_ticket) and self.when(c)


def _run(c: Context) -> str:
    return c.snap["runId"] if c.snap else "the run"


def _ref(c: Context) -> str:
    return c.target["ref"] if c.target else "the ticket"


def _live(c: Context) -> bool:
    return bool(c.snap) and c.snap["liveness"] in LIVE


def _handoff_failed(t: dict) -> bool:
    return bool(re.search("handoff", t["why"], re.I) and re.search("fail", t["why"], re.I))


BOARD = frozenset({"board"})
# The board page's own screen: no screen of the panel, the screens page or the TUI is it, so its
# actions (a new ticket, a move between Backlog and Ready) are offered on the board page alone.
PAGE = frozenset({"page"})


def _tracker_why(c: Context) -> str:
    """Why the board can't add a ticket, or ''."""
    t = c.tracker
    if not t:
        return "The tracker is not read yet."
    if t.get("create"):
        return str(t["create"])
    if not t.get("backlog"):
        return "Set tracker.columns.backlog in the config."
    return ""


def _title(c: Context) -> str:
    return str((c.typed or {}).get("title") or "").strip()


def _new_ticket_argv(c: Context) -> list[str]:
    typed = c.typed or {}
    # `--name=value`, so that text starting with "-" is never read as a flag
    return ["create", f"--title={_title(c)}", f"--desc={typed.get('description') or ''}",
            *[f"--label={label}" for label in typed.get("labels") or []]]


def _created(out: str) -> str:
    try:
        got = json.loads(out.strip().splitlines()[-1])
        return f"Added {got['ref']} to the {got['column']}"
    except (ValueError, IndexError, KeyError, TypeError):
        return out.strip() or "Added the ticket"


def _column(c: Context) -> str:
    return (c.target or {}).get("column") or ""


# A plan job and its drafts, on the board page. A draft action's target is the board's draft ({kind:
# "draft", id, jobId, status, title, ticket}); a job action's is the board's plan job ({kind: "job", id,
# question, answered, accepted}); Plan tickets' is the plan job still running or waiting, if any.

def _is(c: Context, kind: str) -> bool:
    return (c.target or {}).get("kind") == kind


def _open_draft(c: Context) -> bool:
    return _is(c, "draft") and not c.target.get("ticket")


def _draft_title(c: Context) -> str:
    return str((c.target or {}).get("title") or "the draft")


def _edit_draft_argv(c: Context) -> list[str]:
    typed = c.typed or {}
    labels = typed.get("labels") or []
    # `--name=value`, so that text starting with "-" is never read as a flag; `--label=` alone clears them
    return ["draft", c.target["jobId"], c.target["id"], "edit", f"--title={_title(c)}",
            f"--desc={typed.get('description') or ''}", *([f"--label={x}" for x in labels] or ["--label="])]


def _drafts_added(out: str) -> str:
    try:
        got = json.loads(out.strip().splitlines()[-1])
        added, rewritten = len(got.get("added") or []), len(got.get("rewritten") or [])
        column = got.get("column") or "Backlog"
    except (ValueError, IndexError, AttributeError, TypeError):
        return out.strip() or "Added the drafts"
    text = f"Added {added} ticket{'' if added == 1 else 's'} to the {column}"
    return text + (f" · rewrote {rewritten}" if rewritten else "")


def _plan_job_why(c: Context) -> str:
    if c.target:
        return ("The planner's question is waiting for you." if c.target.get("state") == "waiting"
                else "A plan job is already drafting tickets.")
    return _tracker_why(c)

ACTIONS: tuple[Action, ...] = (
    Action("stop-run", "x", RUN_SCREENS, False,
           when=lambda c: c.snap["liveness"] in LIVE,
           label=lambda c: "stop the run",
           confirm=lambda c: "press x again to stop the run",
           argv=lambda c: ["stop", _run(c)],
           done=lambda c, out: "Stopping the run",
           sentence=lambda c: "Stop the run? Agents stop now; every ticket can be resumed later.",
           why_not=lambda c: "Nothing is running."),
    Action("stop-ticket", "s", RUN_SCREENS, True,
           when=lambda c: c.snap["liveness"] in LIVE and c.target["status"] not in SETTLED,
           label=lambda c: f"stop {_ref(c)}",
           confirm=lambda c: f"press s again to stop {_ref(c)}",
           argv=lambda c: ["stop", _run(c), "--ticket", c.target["id"]],
           done=lambda c, out: f"Stopping {_ref(c)}",
           sentence=lambda c: f"Stop {_ref(c)}? Its agents stop now; it can be resumed later.",
           why_not=lambda c: "Only a ticket of a live run can be stopped."),
    Action("resume", "r", RUN_SCREENS, False,
           when=lambda c: c.snap["liveness"] == "stopped",
           label=lambda c: "resume",
           confirm=lambda c: f"press r again to resume {_run(c)}",
           argv=lambda c: ["run", "--resume", _run(c), "--detach"],
           done=lambda c, out: f"Resuming {_run(c)}",
           sentence=lambda c: f"Resume {_run(c)}? Its unfinished tickets carry on where they stopped.",
           why_not=lambda c: "Only a stopped run can be resumed."),
    Action("build", "g", RUN_SCREENS, False,
           when=lambda c: c.snap["planOnly"] and c.snap["liveness"] == "finished",
           label=lambda c: "build the plans",
           confirm=lambda c: "press g again to build the planned run",
           argv=lambda c: ["run", "--resume", _run(c), "--build", "--detach"],
           done=lambda c, out: "Building the planned run",
           sentence=lambda c: f"Build the plans of {_run(c)}? Each planned ticket goes on to be built and reviewed.",
           why_not=lambda c: "Only a finished plan-only run can be built."),
    Action("retry-handoff", "t", RUN_SCREENS, True,
           when=lambda c: _handoff_failed(c.target) and c.snap["liveness"] in ("stopped", "finished"),
           label=lambda c: f"retry handoff {_ref(c)}",
           confirm=lambda c: f"press t again to retry the handoff of {_ref(c)}",
           argv=lambda c: ["run", "--resume", _run(c), "--detach"],
           done=lambda c, out: f"Retrying the handoff of {_ref(c)}",
           sentence=lambda c: f"Retry the handoff of {_ref(c)}? Only its handoff runs again.",
           why_not=lambda c: "Only a failed handoff of a run that is over can be retried."),
    Action("mark-ready", "m", RUN_SCREENS, True,
           when=lambda c: c.target["status"] == "needs-human",
           label=lambda c: f"mark {_ref(c)} ready",
           confirm=lambda c: f"press m again to mark {_ref(c)} ready",
           argv=lambda c: ["mark", c.target["id"], "ready"],
           done=lambda c, out: out.strip() or "Marked ready",
           sentence=lambda c: f"Mark {_ref(c)} ready? Ship takes it as it is.",
           why_not=lambda c: "Only a ticket that needs you can be marked ready."),
    # The board's answer to a planner's question: the target carries `question` (it waits on one) and
    # `answered` (an answer is waiting for the runner). A run that is over takes a new answer, in case
    # the run it started did not.
    Action("answer", "a", RUN_SCREENS, True,
           when=lambda c: bool(c.target.get("question")) and (not c.target.get("answered") or not _live(c)),
           label=lambda c: f"answer {_ref(c)}",
           confirm=lambda c: f"press a again to send this answer to {_ref(c)}",
           argv=lambda c: ["answer", _run(c), c.target["id"], "--", c.given],
           done=lambda c, out: f"Answered {_ref(c)} · the planner picks it up",
           sentence=lambda c: f"Send this answer to {_ref(c)}'s planner? It plans the ticket again with it"
                              + ("; the run resumes." if c.snap and c.snap["liveness"] == "stopped" else "."),
           why_not=lambda c: "Only a planner's question can be answered.",
           inputs=({"name": "answer", "kind": "text", "placeholder": "Your answer", "required": True},)),
    # the sprint skill's own command: `run <ids> --detach`
    Action("start", "g", BOARD, False,
           when=lambda c: bool(c.chosen),
           label=lambda c: f"start {c.refs}",
           confirm=lambda c: f"press g again to start {c.refs}",
           argv=lambda c: ["run", *c.chosen, "--detach"],
           done=lambda c, out: f"Starting {c.refs}",
           sentence=lambda c: f"Start {c.refs or 'the ready tickets'}? Agents plan, build, review and hand them off.",
           why_not=lambda c: "No ticket is ready to start."),
    Action("plan", "p", BOARD, False,
           when=lambda c: bool(c.chosen),
           label=lambda c: f"plan {c.refs}",
           confirm=lambda c: f"press p again to plan {c.refs} without building",
           argv=lambda c: ["run", *c.chosen, "--plan", "--detach"],
           done=lambda c, out: f"Planning {c.refs}",
           sentence=lambda c: f"Plan {c.refs or 'the ready tickets'} without building? You can build the plans later.",
           why_not=lambda c: "No ticket is ready to plan."),
    # The ship skill's own command as one job: `ship` builds the stacks, then pushes and opens the
    # pull requests. On the board, `chosen` is the tickets to ship in stack order, `shown` what
    # `stack plan` says and its push and PR commands (the confirmation shows them, and without them
    # nothing ships), `confirmed` those commands as the job checks its build's against, and `target`
    # a ship job that is running.
    Action("ship", "u", BOARD, False,
           when=lambda c: bool(c.chosen) and bool(c.shown) and bool(c.confirmed) and not c.target,
           label=lambda c: "ship",
           confirm=lambda c: f"press u again to ship {c.refs}",
           argv=lambda c: ["ship", *c.chosen, *(["--squash"] if c.squash else []),
                           *[x for d in c.confirmed for x in ("--confirmed", d)], "--detach"],
           done=lambda c, out: "Shipping",
           sentence=lambda c: f"Ship {c.refs or 'the tickets to ship'}? This builds their PR stacks, then runs the push "
                              "and PR commands below; the build fills in each commit and the remote tip it read."
                              + _squashed(c) + ("\n\n" + "\n".join(c.shown) if c.shown else ""),
           why_not=lambda c: ("A ship is already running." if c.target else "Nothing is ready to ship." if not c.chosen
                              else "The stack plan's commands for these tickets could not be read, so there is nothing to confirm."),
           page_only=True),
    # The tracker's `create` (`supersprint.py create`): a new ticket in the backlog column.
    Action("new-ticket", "n", PAGE, False,
           when=lambda c: not _tracker_why(c),
           label=lambda c: "new ticket",
           confirm=lambda c: "press n again to add the ticket",
           argv=_new_ticket_argv,
           done=lambda c, out: _created(out),
           sentence=lambda c: f"Add “{_title(c) or 'the ticket'}” to the {(c.tracker or {}).get('backlog') or 'Backlog'}?",
           why_not=lambda c: _tracker_why(c) or "The ticket can't be added now.",
           inputs=({"name": "title", "kind": "text", "placeholder": "Title", "required": True},
                   {"name": "description", "kind": "markdown", "placeholder": "Why, and what to build"},
                   {"name": "labels", "kind": "labels", "placeholder": "Labels"})),
    # Choosing what the next sprint takes: the target is the board's ticket ({id, ref, column}).
    Action("move-to-ready", "]", PAGE, True,
           when=lambda c: _column(c) == "backlog",
           label=lambda c: f"move {_ref(c)} to Ready",
           confirm=lambda c: f"press ] again to move {_ref(c)} to Ready",
           argv=lambda c: ["move", c.target["id"], "ready"],
           done=lambda c, out: f"Moved {_ref(c)} to Ready",
           sentence=lambda c: f"Move {_ref(c)} to Ready? The next sprint can start it.",
           why_not=lambda c: "Only a ticket in the Backlog can move to Ready."),
    Action("move-to-backlog", "[", PAGE, True,
           when=lambda c: _column(c) == "ready" and bool((c.tracker or {}).get("backlog")),
           label=lambda c: f"move {_ref(c)} to the Backlog",
           confirm=lambda c: f"press [ again to move {_ref(c)} to the Backlog",
           argv=lambda c: ["move", c.target["id"], "backlog"],
           done=lambda c, out: f"Moved {_ref(c)} to the Backlog",
           sentence=lambda c: f"Move {_ref(c)} to the Backlog? The next sprint leaves it.",
           why_not=lambda c: ("Only a ready ticket that is not running can move to the Backlog."
                              if (c.tracker or {}).get("backlog") else "Set tracker.columns.backlog in the config.")),
    # A plan job (`supersprint.py plan`): one planner drafts tickets for a brief; the target is the plan job
    # still running or waiting, when there is one.
    Action("plan-job", "d", PAGE, False,
           when=lambda c: not c.target and not _tracker_why(c),
           label=lambda c: "plan tickets",
           confirm=lambda c: "press d again to start planning",
           argv=lambda c: ["plan", "--detach", "--", str((c.typed or {}).get("brief") or "")],
           done=lambda c, out: "Planning · the drafts appear on the board",
           sentence=lambda c: "Start a plan job for this brief? A planner drafts tickets for you to accept, edit or drop.",
           why_not=lambda c: _plan_job_why(c) or "Tickets can't be planned now.",
           inputs=({"name": "brief", "kind": "markdown", "placeholder": "What should the next sprint deliver?",
                    "required": True},)),
    Action("answer-job", "a", PAGE, True,
           when=lambda c: _is(c, "job") and bool(c.target.get("question")) and not c.target.get("answered"),
           label=lambda c: "answer the planner",
           confirm=lambda c: "press a again to send this answer to the planner",
           argv=lambda c: ["answer", c.target["id"], "--", c.given],
           done=lambda c, out: "Answered · the planner drafts again with it",
           sentence=lambda c: "Send this answer to the planner? It drafts the tickets again with it.",
           why_not=lambda c: "Only a plan job's open question can be answered.",
           inputs=({"name": "answer", "kind": "text", "placeholder": "Your answer", "required": True},),
           scope="job"),
    Action("accept-draft", "+", PAGE, True,
           when=lambda c: _open_draft(c) and c.target.get("status") not in ("accepted", "edited"),
           label=lambda c: "accept",
           confirm=lambda c: "press + again to accept the draft",
           argv=lambda c: ["draft", c.target["jobId"], c.target["id"], "accept"],
           done=lambda c, out: f"Accepted “{_draft_title(c)}”",
           sentence=lambda c: f"Accept “{_draft_title(c)}”? Add accepted to backlog makes it a ticket.",
           why_not=lambda c: "Only a draft that is not accepted or added yet can be accepted.",
           scope="job"),
    Action("drop-draft", "-", PAGE, True,
           when=lambda c: _open_draft(c) and c.target.get("status") != "dropped",
           label=lambda c: "drop",
           confirm=lambda c: "press - again to drop the draft",
           argv=lambda c: ["draft", c.target["jobId"], c.target["id"], "drop"],
           done=lambda c, out: f"Dropped “{_draft_title(c)}”",
           sentence=lambda c: f"Drop “{_draft_title(c)}”? It is not added; you can accept it again later.",
           why_not=lambda c: "Only a draft that is not dropped or added yet can be dropped.",
           scope="job"),
    Action("edit-draft", "e", PAGE, True,
           when=_open_draft,
           label=lambda c: "edit",
           confirm=lambda c: "press e again to save the draft",
           argv=_edit_draft_argv,
           done=lambda c, out: f"Saved “{_title(c) or _draft_title(c)}” · it is accepted",
           sentence=lambda c: f"Save your changes to “{_title(c) or _draft_title(c)}”? An edited draft is accepted.",
           why_not=lambda c: "Only a draft that is not added yet can be edited.",
           inputs=({"name": "title", "kind": "text", "placeholder": "Title", "required": True},
                   {"name": "description", "kind": "markdown", "placeholder": "Why, and what to build"},
                   {"name": "labels", "kind": "labels", "placeholder": "Labels"}),
           scope="job"),
    Action("add-drafts", "A", PAGE, True,
           when=lambda c: _is(c, "job") and bool(c.target.get("accepted")) and not _tracker_why(c),
           label=lambda c: "add accepted to backlog",
           confirm=lambda c: "press A again to add the accepted drafts",
           argv=lambda c: ["draft", c.target["id"], "--add"],
           done=lambda c, out: _drafts_added(out),
           sentence=lambda c: (f"Add {(c.target or {}).get('accepted') or 'the'} accepted draft{'' if (c.target or {}).get('accepted') == 1 else 's'}"
                               f" to the {(c.tracker or {}).get('backlog') or 'Backlog'}? Each becomes a ticket; "
                               "a draft that rewrites a backlog ticket changes it in place."),
           why_not=lambda c: _tracker_why(c) or "Accept or edit a draft first.",
           scope="job"),
)


def _squashed(c: Context) -> str:
    """What the ship's question says about the tickets it squashes, or ''."""
    if not c.squash:
        return ""
    refs = c.refs.split()
    named = [refs[c.chosen.index(t)] if t in c.chosen and len(refs) == len(c.chosen) else f"#{t}" for t in c.squash]
    if len(named) == 1:
        return f" {named[0]} is squashed into one commit."
    return f" {' '.join(named)} are each squashed into one commit."


Runner = Callable[[list[str]], tuple[int, str, str]]  # argv for supersprint.py -> (exit code, stdout, stderr)

def run_action(run_command: Runner | None, action: Action, c: Context) -> tuple[str, str, bool]:
    """Run an action's command in its context: (the notice, its tone, whether it worked). A failed
    command says why; what a command that worked warned about (a ticket `run` skipped) shows with
    its result. Every view that runs an action runs it here."""
    if run_command is None:
        return "This view can't run commands.", "error", False
    argv = action.argv(c)
    try:
        code, out, err = run_command(argv)
    except Exception as e:  # noqa: BLE001 - whatever went wrong is the notice
        code, out, err = 1, "", str(e)
    if code != 0:
        return (err or out).strip() or "the command failed", "error", False
    # what `run` skipped, which it says on stderr and still exits 0
    warned = "; ".join(x.strip() for x in err.splitlines() if x.strip()) if argv[0] == "run" else ""
    return action.done(c, out) + (f" · {warned}" if warned else ""), "ok", True


PLACES = {"1": "board", "2": "runs", "3": "run", "4": "ship"}  # the panel's keys
FACTORY_PLACES = ("board", "runs", "ship")
FILTERED = {"run", "board", "ship"}  # the screens `/` filters
STARTABLE = {"Ready", "Blocked"}  # the board's columns a sprint starts from; `run` says why it skips a blocked one
SELECTED_ROW = {"board": "b:", "ship": "s:"}  # the screens whose rows are selected, by their key's prefix


def key_entry(key: str, label: str, press: str) -> dict:
    """A key on offer: how it is written, what it does, and the key a click on it presses."""
    return {"key": key, "label": label, "press": press}


# --- the session ---------------------------------------------------------------------------------

class Session:
    """One window's view: the place shown (the Board, Runs, the Run screen or Ship), the run it follows,
    what is open there (a stack: a ticket, then one of its agents), the focus on each screen, the
    tickets selected, the filter, the help overlay, and an action waiting for its second press."""

    def __init__(self, state_dir: Path, clock: Callable[[], int] = runmodel.clock,
                 run_command: Runner | None = None, reader: RunReader | None = None):
        self.state_dir = Path(state_dir)
        self.clock = clock
        self.run_command = run_command
        self.reader = reader or RunReader(self.state_dir)
        self.place = "run"  # board, runs, run or ship
        self.run_id: str | None = None  # the newest run
        self.picked_at: int | None = None
        self.last_good: dict[str, dict] = {}  # by run: its last snapshot that could be read
        self.view_run: str | None = None  # a past run opened from Runs or by its location
        self.stack: list[dict] = []  # what is open, the last shown
        self.stack_run: str | None = None  # the run what is open belongs to
        self.focus_by: dict[str, str] = {}
        self.rows: list[str] = []
        self.snap: dict | None = None  # the shown run's snapshot, which the actions read
        self.cards: dict[str, dict] = {}  # the board's cards by id, for the refs of the chosen tickets
        self.selectable: set[str] = set()  # the tickets the Board or Ship lists, filtered or not
        self.selected: list[str] = []  # tickets marked on the Board or Ship
        self.filter = ""
        self.filtering = False  # the filter field is open
        self.help = False
        self.pending: tuple[str, str | None, str] | None = None  # (action, what it is aimed at, the question)
        self.said: tuple[str, str] = ("", "ok")  # the last action's result: (notice, tone)
        self.stale = ""  # the shown run can't be read; this is its last good view
        self._screen: dict = {}
        self._json = ""
        self.refresh()

    def _focus_key(self) -> str:
        return screen_key(self.stack) if self.place == "run" else self.place

    @property
    def focus(self) -> str | None:
        return self.focus_by.get(self._focus_key())

    @focus.setter
    def focus(self, key: str | None) -> None:
        if key is None:
            self.focus_by.pop(self._focus_key(), None)
        else:
            self.focus_by[self._focus_key()] = key

    def kind(self) -> str:
        """The screen shown: run, ticket, agent, board, runs or ship."""
        if self.place != "run":
            return self.place
        return self.stack[-1]["kind"] if self.stack else "run"

    def shown_run(self) -> str | None:
        return self.stack_run if self.stack else (self.view_run or self.run_id)

    def location(self) -> str:
        return self.trail()[-1]

    def trail(self) -> list[str]:
        """The locations from the bottom of the stack to what is shown: where back leads, in order. A
        past run leads back to Runs, and what is open in it to that run, so a location alone says where
        back leads, and a reload goes back the same way."""
        if self.place != "run":
            return [self.place]
        run = (self.stack_run if self.stack_run != self.run_id else None) if self.stack else self.view_run
        root = ["runs", f"run/{quote(run, safe='')}"] if run else [""]
        return [*root, *(item_location(self.stack_run, item) for item in self.stack)]

    def screen(self) -> dict:
        return self._screen

    def refresh(self) -> bool:
        """Read again, through the reader, what changed; True when the screen changed."""
        now = self.clock()
        if self.picked_at is None or now - self.picked_at >= RUNS_EVERY_MS or self.run_id is None:
            self.picked_at = now
            runs = self.reader.runs()
            self.run_id = runs[-1] if runs else None
        shown = self.shown_run() if self.place == "run" else None
        self.last_good = {k: v for k, v in self.last_good.items() if k in (shown, self.run_id)}
        self.stale = ""
        snap = None
        rows: list[str] | None = None
        if self.place == "runs":
            base = runs_screen(self._runs(now))
        elif self.place != "run":
            base = self._factory(now)
        elif shown is None:
            base = message_screen("supersprint", EMPTY_TEXT)
        else:
            snap = self.reader.snapshot(shown, now)
            if snap is not None:
                self.last_good[shown] = snap
            elif shown in self.last_good:
                snap = self.last_good[shown]
                self.stale = f"Run {shown} can't be read right now; this is the last good view."
            if snap is None:
                base = message_screen(f"run {shown}", f"Run {shown} can't be read: its run.json is damaged.")
            elif not self.stack:
                base = run_screen(snap, self.filter)
            else:
                base, rows = self._opened(snap, shown, now)
        self.snap = snap
        base["location"], base["trail"] = self.location(), self.trail()
        self.rows = rows if rows is not None else focusable([r for sec in base["sections"] for r in sec["rows"]])
        focus = self.focus
        if focus not in self.rows:
            fallback = ticket_key(ticket_of(focus)) if focus and focus.startswith("a:") else None
            self.focus = fallback if fallback in self.rows else None
        # what the board no longer lists is no longer selected; what the filter hides still is
        self.selected = [i for i in self.selected if self.place in SELECTED_ROW and i in self.selectable]
        if self.pending and self._asked() is None:
            self.pending = None  # what it asked about changed: the second press must not run something else
        return self._show(base)

    def _runs(self, now: int) -> list[dict]:
        """The runs, newest first, as the Runs screen lists them; each by its folder's name."""
        out = []
        for run_id in self.reader.runs():
            snap = self.reader.snapshot(run_id, now)
            if snap is not None:
                out.append(runmodel.past_run({**snap, "runId": run_id}))
        return sorted(out, key=lambda r: r["startedMs"], reverse=True)

    def _factory(self, now: int) -> dict:
        """The Board or Ship, from the factory feed: its last good read, and when that was."""
        feed = self.reader.factory
        data, at, error = feed.get() if feed else (None, None, "this view has no board")
        if data is None:
            if error:
                return message_screen(self.place, f"The board can't be read: {error}")
            sc = message_screen(self.place, "Reading the board…")
            sc["live"] = True  # a renderer looks again soon, so the board shows as soon as it is read
            return sc
        self.cards = {c["id"]: c for c in data["board"]}
        self.selectable = set(self.cards) if self.place == "board" else {t["id"] for t in ready_to_ship(data)}
        sc = board_screen(data, self.selected, self.filter) if self.place == "board" else ship_screen(data, self.selected, self.filter)
        line = [cell(f"read {short(max(0, now - at))} ago", "dim")]
        if error:
            line.append(cell(f" · the last read failed: {error}", "warning"))
        # what the factory could not read (a tracker that is down, no git): its first line each
        sc["header"] = [line, *([cell(e.strip().splitlines()[0], "warning")] for e in data.get("errors") or [] if e.strip())]
        return sc

    def _opened(self, s: dict, run_id: str, now: int) -> tuple[dict, list[str]]:
        """The screen of what is open, with the run's tickets beside it."""
        item = self.stack[-1]
        t = next((x for x in s["tickets"] if x["id"] == item["id"]), None)
        rows: list[str] = []
        if t is None:
            sc = message_screen(f"run {s['runId']}", f"This ticket is not in run {s['runId']}.")
        else:
            d = self.reader.detail(run_id, s, item["id"], item.get("label"), now)
            if d is None:
                missing = f"{t['ref']} has no agent {item.get('label')} in this run." if item["kind"] == "agent" else f"{t['ref']} can't be read right now."
                sc = message_screen(f"run {s['runId']} › {t['ref']}", missing)
            elif item["kind"] == "ticket":
                sc, rows = ticket_screen(s, t, d, self.reader.repo())
            else:
                sc = agent_screen(s, d)
        sc["aside"] = aside(s, item["id"])
        sc["live"] = s["liveness"] in ("running", "quiet")
        return sc, rows

    # --- the actions -------------------------------------------------------------------------------

    def _context(self) -> Context:
        if self.place == "board":
            # the tickets that can start (Ready, Blocked), in the board's order, whatever the order
            # they were selected in; else the focused one
            order = [i for i, c in self.cards.items() if c["column"] in STARTABLE]
            focused = self.focus[2:] if self.focus and self.focus.startswith("b:") else None
            chosen = tuple(i for i in order if i in self.selected) or ((focused,) if focused in order else ())
            refs = " ".join(self.cards[i]["ref"] if i in self.cards else runmodel.ref_for(i) for i in chosen)
            return Context("board", None, None, chosen, refs)
        if self.place != "run" or self.snap is None:
            return Context(self.kind(), None, None)
        tid = self.stack[0]["id"] if self.stack else ticket_of(self.focus)
        target = next((t for t in self.snap["tickets"] if t["id"] == tid), None) if tid else None
        return Context(self.kind(), self.snap, target)

    def offered(self) -> list[Action]:
        """The actions that apply to what is shown and focused."""
        c = self._context()
        return [a for a in ACTIONS if not a.inputs and not a.page_only and a.applies(c)]

    @staticmethod
    def _aim(c: Context) -> str | None:
        """What an action is aimed at, which its question holds for: the target ticket, or the chosen ones."""
        return c.target["id"] if c.target else ",".join(c.chosen) or None

    def _asked(self) -> Action | None:
        """The pending action, while it still applies to the same target."""
        if not self.pending:
            return None
        action = next((a for a in self.offered() if a.id == self.pending[0]), None)
        return action if action and self.pending[1] == self._aim(self._context()) else None

    def _act(self, action: Action) -> None:
        """The first press asks; the second runs it. A failed command says why; what a command that
        worked warned about (a ticket `run` skipped) shows with its result."""
        c = self._context()
        if action.confirm and self._asked() is not action:
            self.pending = (action.id, self._aim(c), action.confirm(c))
            self._show(self._screen)
            return
        self.pending = None
        text, tone, ok = run_action(self.run_command, action, c)
        self.said = (text, tone)
        if ok:
            self.selected = []
            if self.reader.factory:
                self.reader.factory.stale()  # a started ticket moves on the board
        self.picked_at = None  # a resumed or started run may be a new one
        self.refresh()

    # --- keys on offer, and the screen -------------------------------------------------------------

    def _keys(self) -> list[dict]:
        """The keys that work here, as the panel's `keysFor` lists them: the key bar and the help."""
        kind = self.kind()
        places = [key_entry(k, place, k) for k, place in PLACES.items()]
        help_key = key_entry("?", "hide keys" if self.help else "keys", "?")
        if self.place == "run" and self.snap is None and not self.stack:
            return [*places, help_key]  # no run yet, or one that can't be read: only the other screens
        keys: list[dict] = []
        if self.rows or (kind in FILTERED and self.filter):
            opens = {"board": "select", "ship": "select", "runs": "open run", "run": "open ticket or agent"}.get(kind, "open agent")
            keys += [key_entry("j ↓", "next", "j"), key_entry("k ↑", "previous", "k"), key_entry("enter", opens, "Enter")]
        if kind in SELECTED_ROW and self.rows:
            keys.append(key_entry("v", "select", "v"))
        if kind in ("ticket", "agent"):
            keys.append(key_entry("esc h", "back", "Escape"))
        if kind in FILTERED:
            keys.append(key_entry("/", f"filter: {self.filter}" if self.filter else "filter tickets", "/"))
        keys += places
        c = self._context()
        keys += [key_entry(a.key, a.label(c), a.key) for a in self.offered()]
        keys.append(help_key)
        if kind in FILTERED and (self.filter or self.view_run):
            keys.append(key_entry("esc", "clear filter" if self.filter else "back to runs", "Escape"))
        return keys

    def _show(self, base: dict) -> bool:
        base["focus"] = self.focus
        keys = self._keys()
        base["keys"] = keys
        base["help"] = {"title": f"Keys · {self.kind()}", "rows": keys} if self.help else None
        base["pending"] = self.pending[0] if self.pending else None
        if self.pending:
            base["notice"], base["noticeTone"] = self.pending[2], "warning"
        elif self.said[0]:
            base["notice"], base["noticeTone"] = self.said
        else:
            base["notice"], base["noticeTone"] = self.stale, ("warning" if self.stale else None)
        base["filter"], base["filtering"] = self.filter, self.filtering
        base.setdefault("aside", [])
        text = json.dumps(base, sort_keys=True, ensure_ascii=False)
        changed = text != self._json
        self._screen, self._json = base, text
        return changed

    # --- input -------------------------------------------------------------------------------------

    def press(self, key: str) -> dict:
        """A key, as the browser names it (`j`, `ArrowDown`, `Shift+Tab`, `Enter`, `Escape`, `x`, `1`);
        the screen after it. An action's key asks, then runs it; any other key drops the question."""
        if self.filtering:  # its letters are the person's text, which comes through set_filter
            if key in OPEN or key in ESCAPE:
                self.filtering = False
                self._show(self._screen)
            return self._screen
        action = next((a for a in self.offered() if a.key == key), None)
        if action:
            self._act(action)
            return self._screen
        asked, self.pending = self.pending, None
        delta = 1 if key in DOWN else -1 if key in UP else 0
        if delta and self.rows:
            focus = self.focus
            at = self.rows.index(focus) if focus in self.rows else -1
            if at < 0:
                self.focus = self.rows[0] if delta > 0 else self.rows[-1]
            else:
                self.focus = self.rows[max(0, min(len(self.rows) - 1, at + delta))]
        elif key in OPEN:
            self._enter(self.focus)
            return self._screen
        elif key == "v" and self.place in SELECTED_ROW:
            self._enter(self.focus)
            return self._screen
        elif key in PLACES:
            self._go(PLACES[key])
            return self._screen
        elif key in ESCAPE:
            if asked:
                self.said = ("", "ok")
            else:
                self._escape()
        elif key in BACK:
            self._back()
        elif key == "?":
            self.help = not self.help
        elif key == "/" and self.kind() in FILTERED and (self.place != "run" or self.snap is not None):
            self.filtering, self.help = True, False
        self._show(self._screen)
        return self._screen

    def _escape(self) -> None:
        """Escape, one layer at a time, as in the panel: the question (in `press`), the help, the
        screen, the filter, then back from a past run to Runs. It also clears the last action's notice."""
        self.said = ("", "ok")
        if self.help:
            self.help = False
        elif self.stack:
            self._back()
        elif self.filter:
            self.set_filter("", done=True)
        elif self.view_run:
            self._back()

    def set_filter(self, text: str, done: bool) -> dict:
        """The filter's text as it is typed (`done`: the field closes)."""
        self.filter, self.filtering = text.strip(), not done and self.kind() in FILTERED
        self.pending = None
        self.refresh()
        return self._screen

    def click(self, key: str) -> dict:
        """A click on a row: it takes the focus and acts as Enter would (open, or select)."""
        if key in self.rows:
            self.pending = None
            self.focus = key
            self._enter(key)
        return self._screen

    def goto(self, at: str) -> dict:
        """Show the place a location names (the address bar, the browser's back and forward); the run
        screen when it names nothing. The row each item is opened from keeps the focus below it."""
        self.pending = None
        if at != self.location():
            self._moved()
        raw = (at or "").strip().strip("/")
        if raw in FACTORY_PLACES:
            self._enter_place(raw)
            self.refresh()
            return self._screen
        got = parse_location(at, self.reader.runs())
        run, stack = got if got is not None else (None, [])
        self._enter_place("run")
        if stack:
            self.stack_run, self.view_run = run, None
            for i, item in enumerate(stack):
                below = screen_key(stack[:i])
                self.focus_by[below] = ticket_key(item["id"]) if item["kind"] == "ticket" else agent_key(item["id"], item["label"])
        else:
            self.view_run = run
            if run:
                self.focus_by["runs"] = f"r:{run}"  # back leads to Runs, onto this run
        self.stack = stack
        self.refresh()
        return self._screen

    def _go(self, place: str) -> None:
        """1-4: the Board, Runs, the Run screen (the newest run) or Ship."""
        self._moved()
        self._enter_place(place)
        self.refresh()

    def _enter_place(self, place: str) -> None:
        if place != self.place:
            self.selected, self.filter = [], ""
        self.place, self.stack, self.view_run = place, [], None

    def _enter(self, key: str | None) -> None:
        """Enter on a row: open a ticket, an agent or a run; select a ticket on the Board or Ship."""
        prefix = SELECTED_ROW.get(self.place)
        if key and prefix and key.startswith(prefix):
            tid = key[len(prefix):]
            self.selected = [i for i in self.selected if i != tid] if tid in self.selected else [*self.selected, tid]
            self.refresh()
        elif key and self.place == "runs" and key.startswith("r:"):
            self._moved()
            self.place, self.view_run, self.stack = "run", key[2:], []
            self.refresh()
        else:
            self._open(key)

    def _open(self, key: str | None) -> None:
        if not key:
            self._show(self._screen)
            return
        if key.startswith("t:"):
            items = [{"kind": "ticket", "id": key[2:]}]
        elif (m := re.fullmatch(r"a:([^:]+):(.+)", key)):
            items = [{"kind": "agent", "id": m.group(1), "label": m.group(2)}]
            if not self.stack:
                # An agent opened from the run screen sits on its ticket, as its location says: back
                # leads through the ticket, with the agent focused there.
                items.insert(0, {"kind": "ticket", "id": m.group(1)})
                self.focus_by[screen_key(items[:1])] = key
        else:
            self._show(self._screen)
            return
        if not self.stack:
            self.stack_run = self.shown_run()
        self.stack = [*self.stack, *items]
        self._moved()
        self.refresh()

    def _back(self) -> None:
        if self.stack:
            self.stack = self.stack[:-1]
            if not self.stack:
                self.view_run = self.stack_run if self.stack_run != self.run_id else None
        elif self.view_run:
            self.view_run, self.place = None, "runs"  # as in the panel: a past run leads back to Runs
        else:
            return
        self._moved()
        self.refresh()

    def _moved(self) -> None:
        """Another screen shows: the last result, the help and the filter field belong to the one left."""
        self.said, self.help, self.filtering = ("", "ok"), False, False
