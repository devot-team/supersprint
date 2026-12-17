"""The run model: what a run folder means, as one snapshot.

The runner writes `<state>/runs/<id>/run.json`, `heartbeat.json` every few seconds while it is
alive, `log.txt`, and per agent call `<ticket>.<label>.prompt.md` when it starts,
`<ticket>.<label>.log` while it runs and `<ticket>.<label>.json` when it finishes. Git gives the
size of each ticket's change so far. This module turns that into the snapshot every view shows:
phases, pipeline steps, what each running agent is doing, usage, time left, and the wording all
views must agree on (the counts, the liveness label); and, on request, into the detail of one
opened ticket or agent (`Detailer`).

The runner rewrites the snapshot in the run folder as the run moves (`runner.SnapshotWriter`);
`read` returns that file, or builds one for a run without it. Standard library only.

This module is the only reader of a run folder's meaning. The panel reads the snapshot file and asks
`supersprint.py` for the rest (`snapshot`, `detail`, `factory`), and the dashboard reads it here.
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))
import runner  # noqa: E402

# The snapshot's shape. Bump it on every change to the keys or their meaning: a reader declines a
# shape it does not know rather than misreading it.
SHAPE = "run-snapshot-1"
FILE = "snapshot.json"

PHASES = ("Plan", "Build", "Review", "Handoff")
STALE_MS = runner.STALE_BEATS * runner.HEARTBEAT_SECONDS * 1000
QUIET_MS = runner.QUIET_SECONDS * 1000
DIFF_EVERY_MS = 10 * 1000
TAIL_BYTES = 64 * 1024  # of a running agent's log: enough for its last few events
LONG_TAIL_BYTES = 512 * 1024  # when one huge event (a big file read) fills the short tail
HEAD_BYTES = 512
MEDIAN_EVERY_MS = 10_000
GIT_TIMEOUT = 5  # seconds; the builder runs inside the runner and must never hang it


def clock() -> int:
    """Now, in epoch milliseconds. Patched in tests."""
    return int(time.time() * 1000)


def git_run(argv: list[str]) -> tuple[int, str]:
    """Run git; (exit code, stdout). A git that fails or hangs gives (1, '')."""
    try:
        out = subprocess.run(argv, capture_output=True, text=True, timeout=GIT_TIMEOUT)
        return out.returncode, out.stdout
    except (OSError, subprocess.SubprocessError, ValueError):
        return 1, ""


# --- small helpers with the TypeScript semantics -------------------------------------------------

def js_round(x: float) -> int:
    """Math.round: halves go up, unlike Python's round."""
    return math.floor(x + 0.5)


def is_num(x) -> bool:
    """typeof x === 'number' (a bool is not a number)."""
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def parse_ms(text) -> int | None:
    """Date.parse of the runner's timestamps (local ISO seconds), or None when it is not a date."""
    if not isinstance(text, str) or not text:
        return None
    try:
        d = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    try:
        return js_round(d.timestamp() * 1000)
    except (OverflowError, OSError, ValueError):
        return None


def nz(value, default):
    """value ?? default: only a missing value or null falls back."""
    return default if value is None else value


def _ticket(tickets: dict, tid: str) -> dict:
    t = tickets.get(tid)
    return t if isinstance(t, dict) else {}


def mtime_ms(st: os.stat_result) -> int:
    return st.st_mtime_ns // 1_000_000


def short(ms: float) -> str:
    """48s, 3m05s, 14m, 1h02m: the panel's short duration."""
    s = max(0, js_round(ms / 1000))
    if s < 60:
        return f"{s}s"
    m = s // 60
    if m < 10:
        return f"{m}m{s % 60:02d}s"
    if m < 60:
        return f"{m}m"
    return f"{m // 60}h{m % 60:02d}m"


def hhmm(ms: int) -> str:
    return time.strftime("%H:%M", time.localtime(ms / 1000))


# --- the activity parser: what a running agent is doing, from the tail of its streamed log --------
#
# The runner writes <ticket>.<label>.log as `$ <command>`, `--- stdout`, one JSON event per line
# while the agent runs, then `--- stderr` when it ends. Each tool streams its own event format. A
# line that is not an event of a known shape is skipped: an unknown format gives nothing, never an
# error.

ACTION_MAX = 60
_WS = re.compile(r"\s+")


def shorten(text: str) -> str:
    """One line, at most ACTION_MAX characters: the start of a long command tells it apart."""
    line = _WS.sub(" ", text).strip()
    return f"{line[:ACTION_MAX - 1]}…" if len(line) > ACTION_MAX else line


def _base(path: str) -> str:
    return "/".join(path.split("/")[-2:]) if len(path) > 40 else path


def target(inp) -> str:
    """What a tool call works on, from its input: the file, the command, the pattern."""
    if not isinstance(inp, dict):
        return ""
    for key in ("file_path", "path", "notebook_path"):
        if isinstance(inp.get(key), str):
            return _base(inp[key])
    for key in ("command", "pattern", "query", "url", "description", "prompt"):
        if isinstance(inp.get(key), str):
            return inp[key]
    return ""


def call(name: str, inp) -> str:
    return shorten(f"{name} {target(inp)}")


def _claude(evs: list[dict]) -> dict:
    got: dict = {}
    for e in evs:
        if e.get("type") == "system" and e.get("subtype") == "init" and isinstance(e.get("model"), str):
            got["model"] = e["model"]
        m = e.get("message")
        if e.get("type") != "assistant" or not m:
            continue
        if not isinstance(m, dict):
            continue
        if isinstance(m.get("model"), str):
            got["model"] = m["model"]
        u = m.get("usage")
        if isinstance(u, dict) and is_num(u.get("input_tokens")):
            got["contextTokens"] = (u["input_tokens"] + (u.get("cache_read_input_tokens") or 0)
                                    + (u.get("cache_creation_input_tokens") or 0))
        for part in m.get("content") if isinstance(m.get("content"), list) else []:
            if isinstance(part, dict) and part.get("type") == "tool_use" and isinstance(part.get("name"), str):
                got["action"] = "answering" if part["name"] == "StructuredOutput" else call(part["name"], part.get("input"))
    return got


def _changed_paths(item: dict) -> str:
    return ", ".join(str(c.get("path")) for c in item["changes"] if isinstance(c, dict) and c.get("path"))


def _codex(evs: list[dict]) -> dict:
    """Codex reports tokens only per turn, summed over its model calls: not a context size, so none."""
    got: dict = {}
    for e in evs:
        item = e.get("item")
        if e.get("type") in ("item.started", "item.completed") and item and isinstance(item, dict):
            kind = item.get("type")
            if kind == "command_execution" and isinstance(item.get("command"), str):
                got["action"] = call("$", {"command": item["command"]})
            elif kind == "file_change" and isinstance(item.get("changes"), list):
                got["action"] = call("Edit", {"path": _changed_paths(item)})
            elif kind == "mcp_tool_call" and isinstance(item.get("tool"), str):
                got["action"] = call(item["tool"], item.get("arguments"))
            elif kind == "web_search":
                got["action"] = call("Search", {"query": item.get("query")})
            elif kind == "agent_message" and e.get("type") == "item.completed":
                got["action"] = "answering"
    return got


def _cursor_call(tc) -> str | None:
    keys = list(tc.keys()) if isinstance(tc, dict) else [str(i) for i in range(len(tc))]
    if not keys or not keys[0]:
        return None
    kind = keys[0]
    value = tc[kind] if isinstance(tc, dict) else tc[0]
    name = re.sub(r"ToolCall\Z", "", kind)
    args = value.get("args") if isinstance(value, dict) else None
    return call("$" if name == "shell" else name[:1].upper() + name[1:], args)


def _cursor(evs: list[dict]) -> dict:
    got: dict = {}
    for e in evs:
        if e.get("type") == "system" and e.get("subtype") == "init" and isinstance(e.get("model"), str):
            got["model"] = e["model"]
        tc = e.get("tool_call")
        if e.get("type") == "tool_call" and e.get("subtype") == "started" and tc and isinstance(tc, (dict, list)):
            action = _cursor_call(tc)
            if action is not None:
                got["action"] = action
    return got


PARSERS: dict[str, Callable[[list[dict]], dict]] = {"claude": _claude, "codex": _codex, "cursor": _cursor}


def tool_of(header: str) -> str | None:
    """The tool a log belongs to, from its `$ <command>` header."""
    m = re.match(r"\$ (\S+)", header)
    if not m:
        return None
    binary = m.group(1).split("/")[-1]
    return "cursor" if binary == "cursor-agent" else binary if binary in PARSERS else None


def events(text: str, cut: bool) -> list[dict]:
    """The events in a piece of a log. `cut` says the piece starts mid-file: its first line is partial."""
    lines = text.split("\n")
    if cut:
        lines = lines[1:]
    out = []
    for line in lines:
        if line.startswith("--- stderr"):
            break  # what follows is the tool's stderr, not events
        if not line.startswith("{"):
            continue
        try:
            e = json.loads(line)
        except (ValueError, RecursionError):
            continue  # a line still being written, or not an event
        if isinstance(e, dict):
            out.append(e)
    return out


def parse(tool: str | None, evs: list[dict]) -> dict:
    """What the events say: action, model, contextTokens. An unknown format gives {}."""
    parser = PARSERS.get(tool) if tool else None
    if not parser:
        return {}
    try:
        return parser(evs)
    except Exception:  # noqa: BLE001 - a strange event must never break the snapshot
        return {}


# --- the feed: an agent's stream as lines to read, for its detail ----------------------------------

FEED_TEXT_MAX = 160


def _said(text) -> dict | None:
    if not isinstance(text, str) or not text.strip():
        return None
    line = _WS.sub(" ", text).strip()
    return {"kind": "text", "text": f"{line[:FEED_TEXT_MAX - 1]}…" if len(line) > FEED_TEXT_MAX else line}


def _claude_feed(evs: list[dict]) -> list[dict]:
    out = []
    for e in evs:
        if e.get("type") == "result":
            out.append({"kind": "result", "text": f"failed: {nz(e.get('subtype'), 'error')}" if e.get("is_error") else "answered"})
        m = e.get("message")
        if e.get("type") != "assistant" or not isinstance(m, dict) or not isinstance(m.get("content"), list):
            continue
        for part in m["content"]:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "text":
                line = _said(part.get("text"))
                if line:
                    out.append(line)
            elif part.get("type") == "tool_use" and isinstance(part.get("name"), str):
                out.append({"kind": "result", "text": "answering"} if part["name"] == "StructuredOutput"
                           else {"kind": "tool", "text": call(part["name"], part.get("input"))})
    return out


def _codex_feed(evs: list[dict]) -> list[dict]:
    out = []
    for e in evs:
        item = e.get("item")
        if e.get("type") == "turn.failed":
            err = e.get("error")
            out.append({"kind": "result", "text": f"failed: {nz(err.get('message') if isinstance(err, dict) else None, 'error')}"})
        if e.get("type") != "item.completed" or not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind == "command_execution" and isinstance(item.get("command"), str):
            out.append({"kind": "tool", "text": call("$", {"command": item["command"]})})
        elif kind == "file_change" and isinstance(item.get("changes"), list):
            out.append({"kind": "tool", "text": call("Edit", {"path": _changed_paths(item)})})
        elif kind == "mcp_tool_call" and isinstance(item.get("tool"), str):
            out.append({"kind": "tool", "text": call(item["tool"], item.get("arguments"))})
        elif kind == "web_search":
            out.append({"kind": "tool", "text": call("Search", {"query": item.get("query")})})
        elif kind == "agent_message":
            line = _said(item.get("text"))
            if line:
                out.append(line)
    return out


def _cursor_feed(evs: list[dict]) -> list[dict]:
    out = []
    for e in evs:
        if e.get("type") == "result":
            out.append({"kind": "result", "text": "failed" if e.get("is_error") else "answered"})
        m = e.get("message")
        if e.get("type") == "assistant" and isinstance(m, dict) and isinstance(m.get("content"), list):
            for part in m["content"]:
                line = _said(part.get("text")) if isinstance(part, dict) and part.get("type") == "text" else None
                if line:
                    out.append(line)
        tc = e.get("tool_call")
        if e.get("type") == "tool_call" and e.get("subtype") == "started" and tc and isinstance(tc, (dict, list)):
            action = _cursor_call(tc)
            if action is not None:
                out.append({"kind": "tool", "text": action})
    return out


FEEDS: dict[str, Callable[[list[dict]], list[dict]]] = {"claude": _claude_feed, "codex": _codex_feed, "cursor": _cursor_feed}


def feed(tool: str | None, evs: list[dict]) -> list[dict]:
    """What the agent did and said, oldest first: lines of kind tool, text or result. An unknown
    format gives nothing, never an error."""
    of = FEEDS.get(tool) if tool else None
    if not of:
        return []
    try:
        return of(evs)
    except Exception:  # noqa: BLE001 - a strange event must never break the detail
        return []

# Context windows of models no finished agent of the run has reported one for. Only figures a tool
# reported in a real run: a wrong window is worse than no bar.
WINDOWS = {"claude-opus-5-5": 1_000_000}


def window_of(model: str | None, learned: dict[str, int]) -> int | None:
    if not model:
        return None
    return learned.get(model) if learned.get(model) is not None else WINDOWS.get(model)


# --- the reader's rules ---------------------------------------------------------------------------

# A plan's label: `plan`, `plan2` after a move, `plana1` once a person answered its planner (runner.PLAN_LABEL).
PLAN_LABEL = r"plan[0-9]*(?:a[0-9]+)?"


def phase_of(stage: str) -> str:
    if stage in ("done", "planned", "stopped"):
        return "Done"
    if stage in ("queued", "waiting") or re.fullmatch(PLAN_LABEL, stage):
        return "Plan"
    if stage == "implement" or re.fullmatch(r"fix[0-9]*", stage) or re.fullmatch(r"resolve[0-9]*", stage):
        return "Build"
    if re.fullmatch(r"handoff[0-9]*", stage):
        return "Handoff"
    return "Review"  # review*, verify*, checks


def step_of(label: str) -> tuple[str, str]:
    """(key, name) of the step an agent label belongs to: one review round's agents are one step."""
    if re.fullmatch(PLAN_LABEL, label):
        return label, "plan" if label == "plan" else "re-plan"
    if m := re.match(r"(?:review|verify)([0-9]*)-", label):
        n = int(m.group(1) or 0)
        return f"review{n}", f"review {n + 1}" if n else "review"
    if m := re.fullmatch(r"fix([0-9]+)", label):
        return label, f"fix {m.group(1)}"
    if re.fullmatch(r"handoff[0-9]*", label):
        return "handoff", "handoff"
    if re.fullmatch(r"resolve[0-9]*", label):
        return "resolve", "resolve"
    return label, label


def is_result(name: str) -> bool:
    """An agent result file: <ticket>.<label>.json, not a round, checks or the run's own files."""
    return bool(re.fullmatch(r"[^.]+\.[^.]+\.json", name)) and not re.search(r"\.(round[0-9]+|checks|answers)\.json\Z", name)


def tokens_of(u: dict) -> int:
    return sum(u[k] for k in ("inputTokens", "outputTokens", "cacheReadTokens", "cacheWriteTokens") if is_num(u.get(k)))


def stage_tool(label: str, agents) -> str | None:
    """The tool the run gave a stage, for an agent whose log says nothing yet."""
    agents = agents if isinstance(agents, dict) else {}
    stage = ("plan" if label.startswith("plan") else "review" if re.match(r"review|verify", label)
             else "fix" if label.startswith("fix") else "handoff" if label.startswith("handoff")
             else "implement" if label == "implement" else "")
    return (agents.get(stage) if stage else None) or agents.get("default") or None


_FAILED = re.compile(r"(\S+) (\S+) (\S+) failed: (.*)")
_WAITS = re.compile(r"\S+ (\S+): waits for (.+)")


def _log_time(line: str) -> int | None:
    return parse_ms(line[:19])  # the runner logs local ISO seconds


def timeline(tid: str, ref: str, stage: str, entries: dict[str, dict], log: list[str], failed: dict[str, str],
             last_change: int, is_over: bool, summaries: dict[str, str], usage: dict[str, dict]) -> tuple[list, list]:
    """A ticket's steps and its agents still running, from its prompt and result files and the log."""
    groups: dict[str, dict] = {}
    running = []
    for name, entry in entries.items():
        if not name.startswith(f"{tid}.") or not name.endswith(".prompt.md"):
            continue
        label = name[len(tid) + 1:-len(".prompt.md")]
        result = entries.get(f"{tid}.{label}.json")
        key, step_name = step_of(label)
        g = groups.get(key) or {"name": step_name, "start": entry["mtimeMs"], "end": 0, "done": 0, "total": 0,
                                "failed": 0, "reason": None, "tokens": 0, "cost": 0, "costs": 0}
        g["start"] = min(g["start"], entry["mtimeMs"])
        g["total"] += 1
        why = failed.get(f"{ref} {label}")
        if result:
            g["done"] += 1
            g["end"] = max(g["end"], result["mtimeMs"])
            u = usage.get(result["name"])
            if u:
                g["tokens"] += tokens_of(u)
                if is_num(u.get("costUsd")):
                    g["cost"] += u["costUsd"]
                    g["costs"] += 1
        elif is_over or why is not None:
            g["failed"] += 1
            g["end"] = max(g["end"], entry["mtimeMs"])
            if g["reason"] is None:
                g["reason"] = why
        else:
            running.append({"label": label, "startMs": entry["mtimeMs"]})
        groups[key] = g

    steps = []
    for key, g in groups.items():
        is_open = g["done"] + g["failed"] < g["total"]
        state = "running" if is_open else "failed" if g["failed"] else "done"  # a failed reviewer fails its round
        round_ = re.fullmatch(r"review([0-9]+)", key)
        result = None
        if state == "done":
            result = summaries.get(f"{tid}.round{round_.group(1)}.json" if round_ else f"{tid}.{key}.json")
        step = {"name": g["name"], "state": state, "startMs": g["start"], "endMs": None if is_open else g["end"]}
        if key.startswith("review"):
            step["marks"] = {"done": g["done"], "total": g["total"]}
        if result:
            step["result"] = result
        if state == "failed" and g["reason"]:
            step["reason"] = g["reason"]
        if g["tokens"]:
            step["tokens"] = g["tokens"]
        if g["costs"]:
            step["costUsd"] = g["cost"]
        steps.append(step)

    # Waits come from the log: "<ref>: waits for X" until the ticket's next step starts.
    for line in log:
        m = _WAITS.fullmatch(line)
        if not m or m.group(1) != ref:
            continue
        start = _log_time(line)
        if start is None:
            continue
        later = sorted((s for s in steps if s["startMs"] >= start), key=lambda s: s["startMs"])
        nxt = later[0] if later else None
        waiting = not nxt and stage == "waiting" and not is_over
        steps.append({"name": "waited", "state": "waiting" if waiting else "done", "startMs": start,
                      "endMs": None if waiting else (nxt["startMs"] if nxt else last_change), "note": m.group(2)})
    steps.sort(key=lambda s: s["startMs"])
    running.sort(key=lambda a: a["label"])
    return steps, running


KINDS = ("plan", "implement", "review", "handoff")
SKIP_ESTIMATE = {"ready", "deferred", "stopped", "planned", "needs-human"}


def _kind_of_label(label: str) -> str | None:
    if re.fullmatch(PLAN_LABEL, label):
        return "plan"
    if label == "implement":
        return "implement"
    if re.match(r"review|verify", label):
        return "review"
    if re.fullmatch(r"fix[0-9]+", label):
        return "fix"
    if re.fullmatch(r"handoff[0-9]*", label):
        return "handoff"
    return None


def _kind_of_step(name: str) -> str | None:
    if name in ("plan", "re-plan"):
        return "plan"
    if name == "implement":
        return "implement"
    if name.startswith("review"):
        return "review"
    if name.startswith("fix"):
        return "fix"
    if name == "handoff":
        return "handoff"
    return None


def _median(xs: list[float]) -> float:
    s = sorted(xs)
    i = len(s) // 2
    return s[i] if len(s) % 2 else (s[i - 1] + s[i]) / 2


def time_left(tickets: list[dict], medians: dict[str, float], now: int) -> int | None:
    """The time the open tickets still need: the median of each stage they have not finished, and the
    remainder of the one they are in. The run's estimate is the longest of those, since tickets run
    together. No history for a stage a ticket still has to pass, and no estimate."""
    open_ = [t for t in tickets if t["phase"] != "Done" and t["status"] not in SKIP_ESTIMATE]
    if not open_ or not any(k in medians for k in KINDS):
        return None
    worst = 0.0
    for t in open_:
        done: set[str] = set()
        running = None
        for step in t["steps"]:
            kind = _kind_of_step(step["name"])
            if not kind or kind == "fix":
                continue
            if step["state"] == "done":
                done.add(kind)
            elif step["state"] == "running":
                running = (kind, now - step["startMs"])
        if re.fullmatch(r"fix[0-9]*", t["stage"]):
            done.discard("review")
        total = 0.0
        for kind in KINDS:
            if kind in done:
                continue
            med = medians.get(kind)
            if med is None:
                return None
            total += max(0, med - running[1]) if running and running[0] == kind else med
        worst = max(worst, total)
    return js_round(worst) if worst > 0 else None


def diff_text(stat: str, added_code: int, added: str) -> str:
    """How big the ticket's change is so far: `3 files +120 −4, 1 new`."""
    m = re.search(r"(\d+) files? changed(?:, (\d+) insertions?\(\+\))?(?:, (\d+) deletions?\(-\))?", stat)
    fresh = len([x for x in added.split("\n") if x]) if added_code == 0 else 0
    parts = [f"{m.group(1)} file{'' if m.group(1) == '1' else 's'} +{m.group(2) or 0} −{m.group(3) or 0}"] if m else []
    if fresh:
        parts.append(f"{fresh} new")
    return ", ".join(parts)


# --- the shared wording ----------------------------------------------------------------------------

def counts_text(counts: dict) -> str:
    """What the run came to: `1 ready · 1 needs you · 2 deferred`, zero parts left out."""
    n = counts.get("needsHuman", 0)
    parts = [f"{counts['ready']} ready" if counts.get("ready") else "",
             f"{n} need{'s' if n == 1 else ''} you" if n else "",
             f"{counts['deferred']} deferred" if counts.get("deferred") else ""]
    return " · ".join(p for p in parts if p)


def liveness_label(s: dict) -> str:
    live = s["liveness"]
    if live == "running":
        return "running"
    if live == "quiet":
        return f"quiet for {short(s['nowMs'] - s['lastChangeMs'])} (agents may still be working)"
    if live == "stopped":
        return f"stopped · resume: supersprint.py run --resume {s['runId']} --detach"
    head = f"finished {hhmm(s['finishedMs'])}" if s.get("finishedMs") else "finished"
    return " · ".join(p for p in (head, counts_text(s["counts"])) if p)


def _wording(s: dict) -> dict:
    s["countsText"] = counts_text(s["counts"])
    s["livenessLabel"] = liveness_label(s)
    s.pop("quietMinutes", None)
    if s["liveness"] == "quiet":
        s["quietMinutes"] = max(0, (s["nowMs"] - s["lastChangeMs"]) // 60_000)
    return s


# --- the builder -----------------------------------------------------------------------------------

def listing(run_dir: Path) -> dict[str, dict]:
    """The run folder's files, by name, sorted: the order steps that start together keep."""
    out = {}
    try:
        with os.scandir(run_dir) as it:
            found = sorted(it, key=lambda e: e.name)
    except OSError:
        return out
    for e in found:
        try:
            if not e.is_file():
                continue
            st = e.stat()
        except OSError:
            continue
        out[e.name] = {"name": e.name, "size": st.st_size, "mtimeMs": mtime_ms(st)}
    return out


def signature(entries: dict[str, dict]) -> str:
    """What the folder holds, for telling a change: the heartbeat, the snapshot itself and
    temporary files left out."""
    return "|".join(f"{e['name']}:{e['size']}:{e['mtimeMs']}" for e in entries.values()
                    if e["name"] not in (runner.Heartbeat.FILE, FILE) and not e["name"].endswith(".tmp"))


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError, RecursionError):
        return None


def _read_bytes(path: Path, offset: int, length: int) -> str:
    try:
        with open(path, "rb") as f:
            f.seek(offset)
            return f.read(max(0, length)).decode("utf-8", errors="replace")
    except OSError:
        return ""


def _last_change(entries: dict[str, dict]) -> int:
    """When run.json, the log or an agent's log was last written; 0 when none is there."""
    return max([0, *(e["mtimeMs"] for e in entries.values() if e["name"] in ("run.json", "log.txt") or e["name"].endswith(".log"))])


class Builder:
    """Builds snapshots of runs, keeping what a rebuild can reuse: the parsed run.json and log while
    the folder listing is the same, agent results and summaries by mtime, log tails by size, and each
    worktree's diff for DIFF_EVERY_MS. The runner's writer keeps one; a one-off read makes its own."""

    def __init__(self, git: Callable[[list[str]], tuple[int, str]] | None = None):
        self.git = git
        self.parsed: dict[str, tuple[str, dict, list[str]]] = {}
        self.results: dict[str, tuple[int, str]] = {}
        self.usage: dict[str, tuple[int, dict | None]] = {}
        self.tools: dict[str, str | None] = {}
        self.tails: dict[str, tuple[int, dict]] = {}
        self.diffs: dict[str, tuple[int, str]] = {}
        self.medians: tuple[int, str, dict] | None = None

    def run_git(self, argv: list[str]) -> tuple[int, str]:
        return (self.git or git_run)(argv)

    def read_run(self, run_dir: Path, entries: dict[str, dict]) -> tuple[dict, list[str]] | None:
        """run.json and log.txt of a run folder (its `listing`), read again only when the folder
        changed; None when run.json was never readable."""
        sig = signature(entries)
        key = str(run_dir)
        known = self.parsed.get(key)
        if known and known[0] == sig:
            return known[1], known[2]
        run = _read_json(run_dir / "run.json")
        if not isinstance(run, dict):
            return (known[1], known[2]) if known else None  # caught mid-write on an old runner
        try:
            text = (run_dir / "log.txt").read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        log = [line for line in text.split("\n") if line]
        self.parsed = {key: (sig, run, log)}  # one run at a time
        return run, log

    def _reported(self, run_dir: Path, entry: dict) -> dict | None:
        key = f"{run_dir}/{entry['name']}"
        known = self.usage.get(key)
        if known and known[0] == entry["mtimeMs"]:
            return known[1]
        data = _read_json(run_dir / entry["name"])
        u = data.get("usage") if isinstance(data, dict) else None
        usage = u if isinstance(u, dict) else ({} if isinstance(u, list) else None)
        self.usage[key] = (entry["mtimeMs"], usage)
        return usage

    def _summary(self, run_dir: Path, entry: dict) -> str:
        """What a finished step came to: a plan's files, a review round's findings."""
        key = f"{run_dir}/{entry['name']}"
        known = self.results.get(key)
        if known and known[0] == entry["mtimeMs"]:
            return known[1]
        data = _read_json(run_dir / entry["name"])
        summary = ""
        if data is not None:
            data = data if isinstance(data, dict) else {}
            if re.search(rf"\.{PLAN_LABEL}\.json\Z", entry["name"]):
                n = len(data["files"]) if isinstance(data.get("files"), list) else 0
                summary = f"{n} file{'' if n == 1 else 's'}"
            else:
                found = data["findings"] if isinstance(data.get("findings"), list) else []
                if None not in found:
                    by = [(sev, sum(1 for f in found if isinstance(f, dict) and f.get("severity") == sev))
                          for sev in ("blocker", "major", "minor")]
                    by = [(sev, n) for sev, n in by if n]
                    summary = ", ".join(f"{n} {sev}" for sev, n in by) if by else "no findings"
        self.results[key] = (entry["mtimeMs"], summary)
        return summary

    def _activity(self, run_dir: Path, entry: dict, learned: dict[str, int]) -> dict:
        """What a running agent is doing: its log's tool (from the header, read until it is there) and
        the tail's events. Only the tail is read, and again only when the log has grown."""
        key = f"{run_dir}/{entry['name']}"
        known = self.tails.get(key)
        if known and known[0] == entry["size"]:
            return known[1]
        path = run_dir / entry["name"]
        if self.tools.get(key) is None:
            self.tools[key] = tool_of(_read_bytes(path, 0, HEAD_BYTES))
        tool = self.tools[key]
        evs: list[dict] = []
        for size in (TAIL_BYTES, LONG_TAIL_BYTES):
            offset = max(0, entry["size"] - size)
            evs = events(_read_bytes(path, offset, entry["size"] - offset), offset > 0)
            if evs or offset == 0:
                break
        got = parse(tool, evs)
        window = got.get("contextWindow") or window_of(got.get("model"), learned)
        result: dict = {}
        if tool:
            result["tool"] = tool
        if got.get("model"):
            result["model"] = got["model"]
        if got.get("action"):
            result["action"] = got["action"]
        if is_num(got.get("contextTokens")):
            result["contextTokens"] = got["contextTokens"]
            if window:
                result["contextPct"] = min(100, js_round(got["contextTokens"] / window * 100))
        self.tails[key] = (entry["size"], result)
        return result

    def _diff(self, worktree: str, now: int) -> str:
        known = self.diffs.get(worktree)
        if known and now - known[0] < DIFF_EVERY_MS:
            return known[1]
        _, stat = self.run_git(["git", "-C", worktree, "diff", "HEAD", "--shortstat"])
        code, added = self.run_git(["git", "-C", worktree, "ls-files", "--others", "--exclude-standard"])
        value = diff_text(stat, code, added)
        self.diffs[worktree] = (now, value)
        return value

    def _medians(self, runs_dir: Path, skip: str, now: int) -> dict[str, float]:
        """How long the same stages took in the last ten finished runs, the live one left out."""
        known = self.medians
        if known and known[1] == str(runs_dir) and now - known[0] < MEDIAN_EVERY_MS:
            return known[2]
        samples: dict[str, list[float]] = {}
        dirs = []
        try:
            with os.scandir(runs_dir) as it:
                for e in it:
                    try:
                        if e.is_dir() and e.name != skip:
                            dirs.append((mtime_ms(e.stat()), e.name))
                    except OSError:
                        continue
        except OSError:
            pass
        dirs.sort(key=lambda d: (-d[0], d[1]))
        for _, name in dirs[:10]:
            state = _read_json(runs_dir / name / "run.json")
            if not isinstance(state, dict) or not state.get("finished"):
                continue
            files = listing(runs_dir / name)
            for fname, f in files.items():
                m = re.fullmatch(r"[^.]+\.([^.]+)\.json", fname)
                if not m or not is_result(fname):
                    continue
                prompt = files.get(fname[:-len(".json")] + ".prompt.md")
                if not prompt:
                    continue
                took = f["mtimeMs"] - prompt["mtimeMs"]
                kind = _kind_of_label(m.group(1))
                if not kind or kind == "fix" or took <= 0 or took > 6 * 60 * 60 * 1000:
                    continue
                samples.setdefault(kind, []).append(took)
        values = {kind: _median(xs) for kind, xs in samples.items()}
        self.medians = (now, str(runs_dir), values)
        return values

    def build(self, run_dir: Path, now_ms: int | None = None, alive: Callable[[object], bool] | None = None,
              liveness: str | None = None, pid: int | None = None) -> dict | None:
        """The snapshot of a run folder, or None when it has no readable run.json.

        `liveness` forces the run's state (the runner's last write after a stop: its own pid is still
        alive); `pid` is the runner writing it, else run.json's."""
        run_dir = Path(run_dir)
        now = clock() if now_ms is None else now_ms
        alive = alive or runner.pid_alive
        entries = listing(run_dir)
        got = self.read_run(run_dir, entries)
        if got is None:
            return None
        run, log = got
        name = run_dir.name
        tickets_state = run.get("tickets") if isinstance(run.get("tickets"), dict) else {}
        prepared = [p for p in run.get("prepared") or [] if isinstance(p, dict)] if isinstance(run.get("prepared"), list) else []

        last_change = _last_change(entries)
        started_text = run.get("started") if run.get("started") is not None else run.get("created")
        started = parse_ms(started_text) or (entries["run.json"]["mtimeMs"] if "run.json" in entries else 0) or last_change
        finished = (parse_ms(run["finished"]) or last_change) if run.get("finished") else None
        beat = entries.get(runner.Heartbeat.FILE, {}).get("mtimeMs")
        if liveness:
            live = liveness
        elif finished is not None:
            live = "finished"
        # a run just created has no heartbeat yet, and for a moment no pid: not stopped
        elif (beat is None or now - beat > STALE_MS) and now - started > STALE_MS and not alive(run.get("pid")):
            live = "stopped"
        else:
            live = "quiet" if now - last_change >= QUIET_MS else "running"

        # An agent call that failed leaves a prompt without a result: the log says so, and why.
        failed = {}
        for line in log:
            if m := _FAILED.fullmatch(line):
                failed[f"{m.group(2)} {m.group(3)}"] = m.group(4)

        # What the finished agents reported: per result file, the run's totals, and the context
        # windows they name, for the bars of running agents on the same model.
        usage: dict[str, dict] = {}
        learned: dict[str, int] = {}
        total = {"tokens": 0, "costUsd": None, "agents": 0}
        for entry in entries.values():
            if not is_result(entry["name"]):
                continue
            u = self._reported(run_dir, entry)
            if u is None:
                continue
            usage[entry["name"]] = u
            total["tokens"] += tokens_of(u)
            total["agents"] += 1
            if is_num(u.get("costUsd")):
                total["costUsd"] = (total["costUsd"] or 0) + u["costUsd"]
            if u.get("model") and is_num(u.get("contextWindow")):
                learned[u["model"]] = u["contextWindow"]

        order = [str(p.get("id")) for p in prepared]
        ids = [*order, *(i for i in tickets_state if i not in order)]
        refs = {i: nz(_ticket(tickets_state, i).get("ref"), f"#{i}") for i in ids}

        summaries = {e["name"]: self._summary(run_dir, e) for e in entries.values()
                     if re.search(rf"\.({PLAN_LABEL}|round[0-9]+)\.json\Z", e["name"])}

        tickets = []
        for tid in ids:
            t = _ticket(tickets_state, tid)
            stage = str(nz(t.get("stage"), "queued"))
            ref = refs[tid]
            phase = phase_of(stage)
            is_over = phase == "Done" or live in ("finished", "stopped")
            steps, started_agents = timeline(tid, ref, stage, entries, log, failed, last_change, is_over, summaries, usage)
            running = []
            for agent in started_agents:
                log_entry = entries.get(f"{tid}.{agent['label']}.log")
                seen = self._activity(run_dir, log_entry, learned) if log_entry else {}
                tool = seen.get("tool") or stage_tool(agent["label"], run.get("agents"))
                running.append({**agent, **({"tool": tool} if tool else {}), **{k: v for k, v in seen.items() if k != "tool"}})
            worktree = next((p.get("worktree") for p in prepared if str(p.get("id")) == tid), None)
            tickets.append({
                "id": tid,
                "ref": ref,
                "name": nz(t.get("name"), ""),
                "phase": phase,
                "stage": stage,
                "status": nz(t.get("status"), ""),
                "rounds": nz(t.get("rounds"), 0),
                "risk": "high" if t.get("risk") == "high" else "normal",
                "why": nz(t.get("why"), ""),
                "running": running,
                "steps": steps,
                "diff": self._diff(worktree, now) if worktree and phase not in ("Done", "Plan") else "",
            })

        # A ticket is in the batch once its implementer started; the later phases count only those.
        built = [t for t in tickets if f"{t['id']}.implement.prompt.md" in entries or (t["phase"] != "Plan" and t["status"] != "deferred")]

        def index(t: dict) -> int:
            return len(PHASES) if t["phase"] == "Done" else PHASES.index(t["phase"])

        phases = []
        for i, phase_name in enumerate(PHASES):
            pool = tickets if phase_name == "Plan" else built
            phases.append({"name": phase_name, "done": sum(1 for t in pool if index(t) > i), "total": len(pool)})
        counted = [t for t in tickets if t["status"] != "deferred"]
        progress = {"done": sum(index(t) for t in counted), "total": len(counted) * len(PHASES)}
        counts = {
            "ready": sum(1 for t in tickets if t["status"] in ("ready", "planned")),
            "needsHuman": sum(1 for t in tickets if t["status"] == "needs-human"),
            "deferred": sum(1 for t in tickets if t["status"] == "deferred"),
        }
        agents = run.get("agents") if isinstance(run.get("agents"), dict) else {}
        tools = " ".join(f"{stage}={tool}" for stage, tool in agents.items() if tool)
        is_live = live in ("running", "quiet")
        medians = self._medians(run_dir.parent, name, now)
        runner_pid = pid if pid is not None else run.get("pid")
        snap = {
            "shape": SHAPE,
            "runId": nz(run.get("id"), name),
            "liveness": live,
            "planOnly": run.get("planOnly") is True,
            "startedMs": started,
            "lastChangeMs": last_change,
            "finishedMs": finished,
            "nowMs": now if is_live else (finished if finished is not None else last_change),
            "tools": tools,
            "phases": phases,
            "progress": progress,
            "counts": counts,
            "tickets": tickets,
            "usage": total,
            "estimateMs": time_left(tickets, medians, now) if is_live else None,  # a run that is not moving has no time left
            "log": [re.sub(r"^\d{4}-\d\d-\d\dT", "", line) for line in log[-4:]],
            "writtenAtMs": now,
        }
        if is_num(runner_pid) and runner_pid:
            snap["pid"] = int(runner_pid)
        return _wording(snap)


# --- the detail: one opened ticket or agent, built on request ---------------------------------------
#
# A ticket: its plan, review rounds with their findings and fixes, agent calls, handoff note, the
# change (stat and full diff, from where it branched off its base), and where it lives. An agent:
# its prompt, its feed, its answer and what it reported. The fields are the panel's `Detail` type
# (panel/types), plus the full diff and the pull request of a ticket. Names given from outside (a
# ticket id, an agent label) only ever select among the snapshot's tickets and the folder's files.

PROMPT_MAX_LINES = 400  # of a prompt kept in the detail
ANSWER_MAX = 6000  # characters of an agent's answer
FEED_MAX = 200  # feed lines kept, newest last
DIFF_MAX = 256 * 1024  # characters of a ticket's full diff
_FRONT = re.compile(r"\A---\n[\s\S]*?\n---\n+")
_FAILED_CALL = re.compile(r"\S+ (\S+) (\S+) failed: (.*)")


def _text(value) -> str:
    """String(value ?? '')."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return value if isinstance(value, str) else json.dumps(value) if isinstance(value, (dict, list)) else str(value)


def _finding(f, refuted: bool) -> dict:
    f = f if isinstance(f, dict) else {}
    return {
        "severity": _text(nz(f.get("severity"), "minor")),
        "file": _text(f.get("file")),
        "line": f["line"] if is_num(f.get("line")) else None,
        "issue": _text(f.get("issue")),
        "lens": _text(f.get("lens")),
        "verified": f.get("verified") is True,
        "refuted": refuted,
    }


def _front_pr(note: str) -> str:
    """The pull request a handoff note's front matter names, once shipped."""
    m = _FRONT.match(note)
    if not m:
        return ""
    found = re.search(r"^pr:[ \t]*(\S+)[ \t]*$", m.group(0), re.M)
    return found.group(1) if found else ""


def _cut(text: str, limit: int) -> str:
    """At most `limit` characters, cut at a line's end, with a line that says so."""
    if len(text) <= limit:
        return text
    head = text[:limit]
    head = head[:head.rfind("\n") + 1] or head
    return f"{head}… {len(text) - len(head)} more characters: the whole diff is in the worktree\n"


def agent_calls(tid: str, entries: dict[str, dict], running: set[str]) -> list[dict]:
    """Each agent call of a ticket, from its prompt and result files, in the order they started."""
    out = []
    prefix = f"{tid}."
    for name, entry in entries.items():
        if not name.startswith(prefix) or not name.endswith(".prompt.md"):
            continue
        label = name[len(prefix):-len(".prompt.md")]
        result = entries.get(f"{tid}.{label}.json")
        state = "done" if result else "running" if label in running else "failed"
        out.append({"label": label, "state": state, "startMs": entry["mtimeMs"],
                    "endMs": result["mtimeMs"] if result else entry["mtimeMs"] if state == "failed" else None})
    return sorted(out, key=lambda c: (c["startMs"], c["label"]))


class Detailer:
    """Builds the detail of what a person opened. It keeps the last one, and builds it again only when
    one of its files changed, the ticket moved on, or (for a ticket) its diff is due: a view asks on
    every refresh while the item shows. A one-off read makes its own."""

    def __init__(self, git: Callable[[list[str]], tuple[int, str]] | None = None, builder: Builder | None = None):
        self.builder = builder or Builder(git)
        self.last: tuple[str, int, dict | None] | None = None  # (signature, when, detail)
        self.changes: dict[str, tuple[int, tuple[str, str]]] = {}  # worktree -> (when, (stat, diff))

    def detail(self, run_dir: Path, snap: dict, ticket: str, label: str | None = None, now_ms: int | None = None) -> dict | None:
        """The detail of ticket `ticket` (or its agent `label`) in the run of `snap`; None when the run
        has no such ticket or agent."""
        run_dir = Path(run_dir)
        now = clock() if now_ms is None else now_ms
        row = next((t for t in snap.get("tickets") or [] if t.get("id") == ticket), None)
        entries = listing(run_dir)
        got = self.builder.read_run(run_dir, entries)
        if row is None or got is None:
            return None
        run, log = got
        prefix = f"{ticket}." if label is None else f"{ticket}.{label}."
        files = sorted(f"{e['name']}:{e['size']}:{e['mtimeMs']}" for e in entries.values() if e["name"].startswith(prefix))
        sig = "|".join([str(run_dir), ticket, label or "", row.get("stage", ""), row.get("status", ""),
                        ",".join(a["label"] for a in row.get("running") or []), *files])
        known = self.last
        is_diff_due = label is None and (known is None or now - known[1] >= DIFF_EVERY_MS)
        if known and known[0] == sig and not is_diff_due:
            return known[2]
        if label is None:
            d = self._ticket(run_dir, entries, run, row, now)
        else:
            d = self._agent(run_dir, entries, log, row, label)
        self.last = (sig, now, d)
        return d

    def _change(self, worktree: str, base: str, now: int) -> tuple[str, str]:
        """The ticket's diff stat and full diff, against where it branched off its base, so a base that
        moved on adds nothing."""
        known = self.changes.get(worktree)
        if known and now - known[0] < DIFF_EVERY_MS:
            return known[1]
        git = self.builder.run_git
        start = base or "HEAD"
        if base:
            code, fork = git(["git", "-C", worktree, "merge-base", base, "HEAD"])
            if code == 0 and fork.strip():
                start = fork.strip()
        code, stat = git(["git", "-C", worktree, "diff", "--stat", start])
        dcode, diff = git(["git", "-C", worktree, "diff", start])
        value = (stat.rstrip() if code == 0 else "", _cut(diff, DIFF_MAX) if dcode == 0 else "")
        self.changes[worktree] = (now, value)
        return value

    def _ticket(self, run_dir: Path, entries: dict[str, dict], run: dict, row: dict, now: int) -> dict:
        tid = row["id"]
        plans = sorted((e for e in entries.values() if re.fullmatch(rf"{re.escape(tid)}\.{PLAN_LABEL}\.json", e["name"])),
                       key=lambda e: -e["mtimeMs"])
        data = _read_json(run_dir / plans[0]["name"]) if plans else None
        plan = None
        if isinstance(data, dict):
            plan = {"summary": _text(data.get("summary")),
                    "files": [_text(f) for f in data["files"]] if isinstance(data.get("files"), list) else []}

        rounds = []
        numbers = sorted(int(m.group(1)) for name in entries
                         if (m := re.fullmatch(rf"{re.escape(tid)}\.round(\d+)\.json", name)))
        for n in numbers:
            data = _read_json(run_dir / f"{tid}.round{n}.json")
            if not isinstance(data, dict):
                continue
            found = [*(_finding(f, False) for f in (data["findings"] if isinstance(data.get("findings"), list) else [])),
                     *(_finding(f, True) for f in (data["refuted"] if isinstance(data.get("refuted"), list) else []))]
            fix_label = f"fix{n + 1}"
            fix = _read_json(run_dir / f"{tid}.{fix_label}.json") if f"{tid}.{fix_label}.json" in entries else None
            r = {"round": n, "findings": found}
            if isinstance(fix, dict):
                r["fix"] = {"label": fix_label, "summary": _text(fix.get("summary"))}
            rounds.append(r)

        # The note in handoffs/ may be from an earlier run of the ticket: shown once this run handed off.
        note = ""
        if f"{tid}.handoff.json" in entries or f"{tid}.handoff2.json" in entries:
            try:
                note = (run_dir.parent.parent / "handoffs" / f"{tid}.md").read_text(encoding="utf-8", errors="replace")
            except OSError:
                note = ""

        prepared = run.get("prepared") if isinstance(run.get("prepared"), list) else []
        prep = next((p for p in prepared if isinstance(p, dict) and str(p.get("id")) == tid), {})
        worktree = _text(prep.get("worktree"))
        stat, diff = self._change(worktree, _text(prep.get("base")), now) if worktree else ("", "")
        tickets = run.get("tickets") if isinstance(run.get("tickets"), dict) else {}
        return {
            "kind": "ticket",
            "id": tid,
            "ref": row["ref"],
            "name": row["name"],
            "plan": plan,
            "rounds": rounds,
            "agents": agent_calls(tid, entries, {a["label"] for a in row.get("running") or []}),
            "handoff": _FRONT.sub("", note, count=1).strip(),
            "diffStat": stat,
            "branch": _text(prep.get("branch")),
            "worktree": worktree,
            "base": _text(prep.get("base")),
            "commit": _text(_ticket(tickets, tid).get("commit")),
            "diff": diff,
            "pr": _front_pr(note),
        }

    def _agent(self, run_dir: Path, entries: dict[str, dict], log: list[str], row: dict, label: str) -> dict | None:
        tid = row["id"]
        prompt_entry = entries.get(f"{tid}.{label}.prompt.md")
        if not prompt_entry:
            return None
        try:
            lines = (run_dir / prompt_entry["name"]).read_text(encoding="utf-8", errors="replace").split("\n")
        except OSError:
            lines = [""]
        result_entry = entries.get(f"{tid}.{label}.json")
        result = _read_json(run_dir / result_entry["name"]) if result_entry else None
        result = result if isinstance(result, dict) else None
        reported = result.get("usage") if result and isinstance(result.get("usage"), dict) else None
        running = next((a for a in row.get("running") or [] if a.get("label") == label), None)

        lines_fed: list[dict] = []
        tool = nz((reported or {}).get("tool"), (running or {}).get("tool"))
        model = nz((reported or {}).get("model"), (running or {}).get("model"))
        log_entry = entries.get(f"{tid}.{label}.log")
        if log_entry:
            path = run_dir / log_entry["name"]
            if tool is None:
                tool = tool_of(_read_bytes(path, 0, HEAD_BYTES))
            offset = max(0, log_entry["size"] - LONG_TAIL_BYTES)
            evs = events(_read_bytes(path, offset, log_entry["size"] - offset), offset > 0)
            lines_fed = feed(tool, evs)[-FEED_MAX:]
            if model is None:
                model = parse(tool, evs).get("model")

        answer = None
        if result is not None:
            rest = {k: v for k, v in result.items() if k != "usage"}
            text = json.dumps(rest, indent=2, ensure_ascii=False)
            answer = f"{text[:ANSWER_MAX]}\n…" if len(text) > ANSWER_MAX else text
        reason = None
        for line in log:
            m = _FAILED_CALL.fullmatch(line)
            if m and m.group(1) == row["ref"] and m.group(2) == label:
                reason = m.group(3)
                break
        state = "done" if result is not None else "running" if running else "failed"
        usage = None
        if reported is not None:
            usage = {}
            if tokens_of(reported):
                usage["tokens"] = tokens_of(reported)
            for key in ("costUsd", "durationMs", "exitCode"):
                if is_num(reported.get(key)):
                    usage[key] = reported[key]
        d = {
            "kind": "agent",
            "id": tid,
            "ref": row["ref"],
            "label": label,
            "state": state,
            "startMs": prompt_entry["mtimeMs"],
            "endMs": result_entry["mtimeMs"] if result_entry else prompt_entry["mtimeMs"] if state == "failed" else None,
        }
        if tool:
            d["tool"] = tool
        if model:
            d["model"] = model
        d.update({
            "prompt": "\n".join(lines[:PROMPT_MAX_LINES]),
            "promptLines": len(lines),
            "feed": lines_fed,
            "answer": answer,
            "usage": usage,
        })
        if reason:
            d["reason"] = reason
        return d


def detail(run_dir: Path, snap: dict, ticket: str, label: str | None = None, now_ms: int | None = None,
           git: Callable[[list[str]], tuple[int, str]] | None = None) -> dict | None:
    """The detail of a ticket or one of its agents in the run of `snap`, built now."""
    return Detailer(git).detail(run_dir, snap, ticket, label, now_ms)

# --- the factory: the board, past runs and what is ready to ship -----------------------------------
#
# What the panel's Board, Runs and Ship screens show. The board and the ship list come from the CLI's
# output (`tickets --all`, `handoffs`, `stack plan`), which `supersprint.py factory` gathers; a part
# that could not be read is None and leaves its part empty. Past runs come from the runs' snapshots.

COLUMNS = ("Ready", "Blocked", "In a run", "Needs you", "Ready to ship")
NOT_OPEN = {"ready", "deferred", "stopped", "planned", "needs-human"}


def _natural(ref: str) -> list:
    """A ref as a sort key that orders the numbers in it by value: #99 before #1000, ABC-9 before ABC-10."""
    return [(0, int(part), "") if part.isdigit() else (1, 0, part.lower()) for part in re.findall(r"\d+|\D+", ref)]


def commit_line(body: str) -> str:
    """The first line of a handoff note's commit message."""
    m = re.search(r"^## Commit message\n([\s\S]*?)(?=\n## |\Z)", body or "", re.M)
    return next((line.strip() for line in (m.group(1) if m else "").split("\n") if line.strip()), "")


def board(tickets: list[dict] | None, notes: list[dict] | None, snap: dict | None) -> list[dict]:
    """The board's cards {id, ref, name, column, reason}, by column, then by ref."""
    cards: dict[str, dict] = {}
    for t in tickets or []:
        tid = str(t.get("id") or "")
        status = t.get("status")
        column = {"ready": "Ready", "blocked": "Blocked", "in-flight": "In a run"}.get(status) if tid else None
        if column:
            cards[tid] = {"id": tid, "ref": t.get("ref") or ref_for(tid), "name": t.get("name") or "", "column": column,
                          "reason": t.get("reason") or ""}
    for n in notes or []:
        tid = str(n.get("id") or "")
        column = {"needs-human": "Needs you", "ready": "Ready to ship"}.get(n.get("status")) if tid else None
        if column:
            prev = cards.get(tid, {})
            cards[tid] = {"id": tid, "ref": prev.get("ref") or ref_for(tid), "name": n.get("title") or prev.get("name") or "",
                          "column": column, "reason": prev.get("reason", "") if column == "Needs you" else ""}
    for t in (snap or {}).get("tickets", []):
        if t["phase"] != "Done" and t["status"] not in NOT_OPEN:
            cards[t["id"]] = {"id": t["id"], "ref": t["ref"], "name": t["name"], "column": "In a run", "reason": t["why"]}
    return sorted(cards.values(), key=lambda c: (COLUMNS.index(c["column"]), _natural(c["ref"])))


def ref_for(tid: str) -> str:
    """A ticket's ref when no one gave it, as the tracker writes it: #812 for a number, ABC-12 as is."""
    return f"#{tid}" if tid.isdigit() else tid


def ship_list(notes: list[dict] | None, stack: dict | None, cards: list[dict]) -> list[dict]:
    """The ready and shipped tickets {id, ref, title, commit, risk, stack, pr, status}: `stack` is
    where a ready one sits in its stack ("2 of 3"), from the stack plan."""
    where: dict[str, str] = {}
    stacks = stack.get("stacks") if isinstance(stack, dict) else None
    for s in stacks if isinstance(stacks, list) else []:
        members = [t for t in (s.get("tickets") or []) if isinstance(t, dict) and t.get("id")]
        for i, t in enumerate(members):
            where[str(t["id"])] = f"{i + 1} of {len(members)}"
    by_id = {c["id"]: c for c in cards}
    out = []
    for n in notes or []:
        tid = str(n.get("id") or "")
        if not tid or n.get("status") not in ("ready", "shipped"):
            continue
        card = by_id.get(tid, {})
        out.append({"id": tid, "ref": card.get("ref") or ref_for(tid), "title": n.get("title") or card.get("name") or "",
                    "commit": commit_line(n.get("body") or ""), "risk": n.get("risk") or "normal",
                    "stack": where.get(tid, ""), "pr": n.get("pr") or "", "status": n["status"]})
    return out


def past_run(s: dict) -> dict:
    """A run as the Runs screen lists it: {id, outcome, startedMs, durationMs, costUsd, tickets, ready,
    needsYou}. The outcome is the run's liveness, with a quiet run counted as running."""
    outcome = {"quiet": "running"}.get(s["liveness"], s["liveness"])
    return {"id": s["runId"], "outcome": outcome, "startedMs": s["startedMs"],
            "durationMs": max(0, s["nowMs"] - s["startedMs"]), "costUsd": s["usage"]["costUsd"],
            "tickets": len(s["tickets"]), "ready": s["counts"]["ready"], "needsYou": s["counts"]["needsHuman"]}


def factory(tickets: list[dict] | None, notes: list[dict] | None, stack: dict | None, snaps: list[dict],
            now_ms: int) -> dict:
    """The factory view {board, runs, ship, at}. `snaps` are the runs' snapshots, the newest last:
    the newest one's open tickets are on the board as in a run."""
    cards = board(tickets, notes, snaps[-1] if snaps else None)
    runs_ = sorted((past_run(s) for s in snaps), key=lambda r: r["startedMs"], reverse=True)
    return {"board": cards, "runs": runs_, "ship": ship_list(notes, stack, cards), "at": now_ms}


def runs(runs_dir: Path) -> list[str]:
    """The run ids under `<state>/runs`, oldest first by their run.json's mtime, whatever the names
    (the CLI's rule): the last is the newest run. A folder without a run.json is not a run."""
    found = []
    try:
        with os.scandir(runs_dir) as it:
            for e in it:
                try:
                    if e.is_dir():
                        found.append((os.stat(os.path.join(e.path, "run.json")).st_mtime_ns, e.name))
                except OSError:
                    continue
    except OSError:
        return []
    return [name for _, name in sorted(found)]


JOB_PHASES_LIVE = ("plan", "build", "publish")  # a job's process works in these; it waits for the person in `waiting`
DRAFT_STATUSES = ("proposed", "accepted", "edited", "dropped")


def _read_list_or_dict(path: Path, kind: type):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError, RecursionError):
        return kind()
    return data if isinstance(data, kind) else kind()


def _texts(v) -> list[str]:
    return [str(x) for x in v if isinstance(x, str)] if isinstance(v, list) else []


def _plan_fields(job_dir: Path, state: dict) -> dict:
    """What a plan job adds to its entry in `jobs()`: its `brief`, its planner's open `question`
    ({text, options, plan, answer: {text, atMs} or None}, or None), its `drafts` (drafts.json with the
    person's decisions from decisions.json applied: `status` proposed, accepted, edited or dropped, the
    edited fields in place, and `ticket` {id, ref} once it was added), and its `usage` {tokens, costUsd}."""
    q = state.get("question")
    question = None
    if isinstance(q, dict) and isinstance(q.get("text"), str) and q["text"]:
        answer = next((a for a in reversed(runner.read_answers(job_dir, "plan")) if a.get("plan") == q.get("plan")), None)
        question = {"text": q["text"], "options": _texts(q.get("options")), "plan": str(q.get("plan") or ""),
                    "answer": {"text": answer["answer"], "atMs": parse_ms(answer.get("at"))} if answer else None}
    decisions = _read_list_or_dict(job_dir / "decisions.json", dict)
    drafts = []
    for d in _read_list_or_dict(job_dir / "drafts.json", list):
        if not isinstance(d, dict) or not isinstance(d.get("id"), str):
            continue
        x = decisions.get(d["id"]) if isinstance(decisions.get(d["id"]), dict) else {}
        ticket = x.get("ticket") if isinstance(x.get("ticket"), dict) and x["ticket"].get("id") else None
        drafts.append({
            "id": d["id"],
            "title": str(x["title"] if isinstance(x.get("title"), str) else d.get("title") or ""),
            "why": str(d.get("why") or ""),
            "description": str(x["description"] if isinstance(x.get("description"), str) else d.get("description") or ""),
            "labels": _texts(x["labels"] if isinstance(x.get("labels"), list) else d.get("labels")),
            "blockedBy": _texts(d.get("blockedBy")),
            "replaces": d["replaces"] if isinstance(d.get("replaces"), str) else None,
            "status": x.get("status") if x.get("status") in DRAFT_STATUSES else "proposed",
            "ticket": {"id": str(ticket["id"]), "ref": str(ticket.get("ref") or ticket["id"])} if ticket else None,
        })
    u = state.get("usage") if isinstance(state.get("usage"), dict) else {}
    return {"brief": str(state.get("brief") or ""), "question": question, "drafts": drafts,
            "summary": str(state.get("summary") or ""),
            "usage": {"tokens": u["tokens"] if is_num(u.get("tokens")) else None,
                      "costUsd": u["costUsd"] if is_num(u.get("costUsd")) else None}}


def jobs(runs_dir: Path, alive: Callable[[object], bool] | None = None) -> list[dict]:
    """The jobs under `<state>/runs` that are not sprint runs: every folder with a `job.json`
    (`runner.Job`), oldest first by when each started. A separate list from `runs()`, which they
    never join. Each is read as {id, kind, state, phase, createdMs, finishedMs, ids, squash, stacks,
    built, warnings, published, failed, outcome, error, log}, and for a plan job its brief, question,
    drafts and usage too (`_plan_fields`), where `state` is running (its process is alive in a working
    phase), stopped (the process is gone mid-phase), waiting, finished or failed. A folder without a
    kind is a ship's. A job.json that can't be read is left out."""
    alive = alive or runner.pid_alive
    found = []
    try:
        with os.scandir(runs_dir) as it:
            entries = [e for e in it if e.is_dir()]
    except OSError:
        return []
    for e in entries:
        path = Path(e.path) / runner.JOB_FILE
        try:
            st = path.stat()
            state = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError, RecursionError):
            continue
        if not isinstance(state, dict):
            continue
        phase = str(state.get("phase") or "")
        if phase in JOB_PHASES_LIVE:
            live = "running" if alive(state.get("pid")) else "stopped"
        else:
            live = {"waiting": "waiting", "failed": "failed"}.get(phase, "finished")
        try:
            log = (Path(e.path) / "log.txt").read_text(encoding="utf-8", errors="replace").splitlines()[-4:]
        except OSError:
            log = []
        listed = lambda key: [x for x in state.get(key) or [] if isinstance(x, (dict, str))]  # noqa: E731
        found.append({
            "id": e.name, "kind": str(state.get("kind") or "ship"), "state": live, "phase": phase,
            "createdMs": parse_ms(state.get("created")) or mtime_ms(st), "finishedMs": parse_ms(state.get("finished")),
            "ids": [str(x) for x in state.get("ids") or []], "squash": state.get("squash") is True,
            "stacks": [s for s in listed("stacks") if isinstance(s, dict)], "built": state.get("built") or None,
            "warnings": [w for w in listed("warnings") if isinstance(w, str)],
            "published": {str(k): str(v) for k, v in (state.get("published") or {}).items()}
            if isinstance(state.get("published"), dict) else {},
            "failed": [f for f in listed("failed") if isinstance(f, dict)],
            "outcome": state.get("outcome") or None, "error": state.get("error") or None, "log": log,
            "steps": [s for s in listed("steps") if isinstance(s, dict)],
            **(_plan_fields(Path(e.path), state) if state.get("kind") == "plan" else {}),
        })
    return sorted(found, key=lambda j: (j["createdMs"], j["id"]))


def snapshots(runs_dir: Path, now_ms: int, alive: Callable[[object], bool] | None = None,
              builder: Builder | None = None) -> list[dict]:
    """Every run's snapshot under `<state>/runs`, the newest last (`runs`), each with `runId` the
    folder's name: what a location opens. A run whose run.json can't be read is left out."""
    out = []
    for run_id in runs(Path(runs_dir)):
        snap = read(Path(runs_dir) / run_id, now_ms, alive, builder)
        if snap is not None:
            out.append({**snap, "runId": run_id})
    return out


def build(run_dir: Path, now_ms: int | None = None, alive: Callable[[object], bool] | None = None,
          git: Callable[[list[str]], tuple[int, str]] | None = None) -> dict | None:
    """The snapshot of a run folder, built now. None when the folder has no readable run.json."""
    return Builder(git).build(run_dir, now_ms, alive)


def refresh(snap: dict, run_dir: Path, now_ms: int, alive: Callable[[object], bool] | None = None,
            builder: Builder | None = None) -> dict | None:
    """A written snapshot, brought up to now. A file that says finished or stopped is final. One that
    says running or quiet may be from a runner that died since: its liveness is derived again from
    the heartbeat, the pid and the folder; when the run is no longer live, it is built again, so its
    agents read as ended."""
    if snap.get("liveness") not in ("running", "quiet"):
        return snap
    run_dir = Path(run_dir)
    alive = alive or runner.pid_alive
    state = _read_json(run_dir / "run.json")
    if not isinstance(state, dict) or state.get("finished"):
        return (builder or Builder()).build(run_dir, now_ms, alive)
    beat_ms = None
    try:
        beat_ms = mtime_ms((run_dir / runner.Heartbeat.FILE).stat())
    except OSError:
        pass
    changed = _last_change(listing(run_dir))
    last = changed or int(snap.get("lastChangeMs") or 0)  # the folder is the truth
    started = int(snap.get("startedMs") or 0)
    pid = state.get("pid") or snap.get("pid")
    if (beat_ms is None or now_ms - beat_ms > STALE_MS) and now_ms - started > STALE_MS and not alive(pid):
        return (builder or Builder()).build(run_dir, now_ms, alive)
    out = {**snap, "lastChangeMs": last, "nowMs": now_ms, "liveness": "quiet" if now_ms - last >= QUIET_MS else "running"}
    return _wording(out)


def read(run_dir: Path, now_ms: int | None = None, alive: Callable[[object], bool] | None = None,
         builder: Builder | None = None) -> dict | None:
    """The run's snapshot: the runner's file brought up to now, or built on demand when there is no
    file, it is damaged, or its shape is one this code does not know."""
    run_dir = Path(run_dir)
    now = clock() if now_ms is None else now_ms
    snap = _read_json(run_dir / FILE)
    if isinstance(snap, dict) and snap.get("shape") == SHAPE:
        return refresh(snap, run_dir, now, alive, builder)
    return (builder or Builder()).build(run_dir, now, alive)


def write(run_dir: Path, snap: dict) -> None:
    """Write the snapshot atomically: a temporary file, then a rename. A reader never sees half."""
    path = Path(run_dir) / FILE
    tmp = path.with_name(FILE + ".tmp")
    tmp.write_text(json.dumps(snap, indent=2, ensure_ascii=False), encoding="utf-8")
    replace(tmp, path)


def replace(src: Path, dst: Path) -> None:
    os.replace(src, dst)  # its own seam, so a test can fail the writer's rename alone
