"""Run folders for the run-model tests, built from a case: a dict (or a JSON file under
tests/fixtures/runs/) that names each file with its mtime and contents, the clock, the heartbeat's
age and whether the runner's pid is alive.

Times are local ISO seconds, as the runner writes them, read in UTC: `pinned_utc()` pins the zone
so the epoch milliseconds, and the HH:MM in the labels, are the same on every machine.
"""

from __future__ import annotations

import calendar
import contextlib
import copy
import json
import os
import time
from pathlib import Path

FIXTURES = Path(__file__).resolve().parent / "fixtures"
CASES = FIXTURES / "runs"
GOLDEN = Path(__file__).resolve().parent / "golden" / "snapshot"
RUN_ID = "20261027-113232"

SHORTSTAT = " 3 files changed, 120 insertions(+), 4 deletions(-)\n"  # what git diff --shortstat prints in a worktree
UNTRACKED = "app/new.py\n"


def ms(when) -> int:
    """Epoch ms of a local ISO time, read as UTC (see pinned_utc); an int passes through."""
    if isinstance(when, int):
        return when
    return calendar.timegm(time.strptime(when, "%Y-%m-%dT%H:%M:%S")) * 1000


@contextlib.contextmanager
def pinned_utc():
    before = os.environ.get("TZ")
    os.environ["TZ"] = "UTC"
    time.tzset()
    try:
        yield
    finally:
        if before is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = before
        time.tzset()


FORK = "f0rk000"  # where a ticket branched off its base: what the detail diffs against
STAT = " runs.ts | 12 ++++++++----\n api.ts  |  4 ++--\n 2 files changed, 10 insertions(+), 6 deletions(-)\n"
DIFF = ("diff --git a/api.ts b/api.ts\n--- a/api.ts\n+++ b/api.ts\n@@ -1,3 +1,3 @@\n"
        " export function api() {\n-  return load(true)\n+  return load(false)\n }\n")


def fake_git(argv: list[str]) -> tuple[int, str]:
    if "--shortstat" in argv:
        return 0, SHORTSTAT
    if "ls-files" in argv:
        return 0, UNTRACKED
    if "merge-base" in argv:
        return 0, FORK + "\n"
    if "--stat" in argv:
        return 0, STAT if argv[-1] == FORK else ""
    if "diff" in argv:
        return 0, DIFF if argv[-1] == FORK else ""
    return 1, ""


def stream_log(command: str, events: list) -> str:
    """An agent log as the runner writes it: the command, then one JSON event per line."""
    return f"$ {command}\n--- stdout\n" + "".join(json.dumps(e) + "\n" for e in events)


def recorded(command: str, fixture: str) -> str:
    """An agent log around a recorded stream from tests/fixtures."""
    return f"$ {command}\n--- stdout\n" + (FIXTURES / fixture).read_text()


def fixture() -> dict:
    """A run mid-build: #824 has two reviewers running, #825 is ready, #826 was deferred and #827
    waits for #824. The panel tests' fixture, one for one; each test changes what it needs."""
    return {
        "now": "2026-10-27T11:40:00",
        "state": ".supersprint",
        "run": {
            "id": RUN_ID,
            "started": "2026-10-27T11:32:32",
            "finished": None,
            "pid": 4242,
            "agents": {"default": "claude", "review": "codex"},
            "prepared": [{"id": i, "worktree": f"/w/{i}", "branch": f"feat/{i}", "base": "origin/main"}
                         for i in ("824", "825", "826", "827")],
            "tickets": {
                "824": {"ref": "#824", "name": "Show runs without reading their payload", "stage": "review-spec", "rounds": 1, "risk": "high"},
                "825": {"ref": "#825", "name": "Filter runs", "stage": "done", "status": "ready"},
                "826": {"ref": "#826", "name": "Export runs", "stage": "done", "status": "deferred", "why": "overlaps #824 on runs.ts"},
                "827": {"ref": "#827", "name": "Archive runs", "stage": "waiting", "why": "waits for #824"},
            },
        },
        "files": {
            "824.plan.prompt.md": "2026-10-27T11:32:32",
            "824.plan.json": "2026-10-27T11:33:40",
            "824.implement.prompt.md": "2026-10-27T11:33:41",
            "824.implement.json": "2026-10-27T11:38:00",
            "824.review-spec.prompt.md": "2026-10-27T11:39:58",
            "824.review-correctness.prompt.md": "2026-10-27T11:39:58",
            "824.review-standards.prompt.md": "2026-10-27T11:39:58",
            "824.review-standards.json": "2026-10-27T11:39:59",
            "825.implement.prompt.md": "2026-10-27T11:33:41",
            "825.implement.json": "2026-10-27T11:36:00",
            "run.json": "2026-10-27T11:39:58",
            "log.txt": "2026-10-27T11:39:58",
        },
        "log": [
            "2026-10-27T11:32:32 run 20261027-113232: 4 ticket(s)",
            "2026-10-27T11:33:40 #827: waits for #824",
            "2026-10-27T11:39:58 #824 review-spec (codex)",
            "2026-10-27T11:39:58 #824 review-correctness (codex)",
        ],
        "heartbeatAgeMs": 2000,
        "pidAlive": True,
        "contents": {"824.plan.json": json.dumps({"files": ["runs.ts", "api.ts", "runs.test.ts"]})},
        "streams": {},
        "history": [],
    }


def load_case(name: str) -> dict:
    """A case file: the fixture with the case's keys applied. `tickets`, `runChanges` (into
    run.json), `files`, `contents` and `streams` merge key by key, `logAppend` adds log lines, and
    any other key replaces the fixture's. `"base": "empty"` starts with no files."""
    raw = json.loads((CASES / f"{name}.json").read_text())
    case = fixture()
    if raw.get("base") == "empty":  # the case names every file itself
        case["files"], case["contents"] = {}, {}
    return apply(case, raw)


def apply(case: dict, raw: dict) -> dict:
    """The case with `raw`'s keys applied, as load_case describes; `handoffs` merges too."""
    for key, value in raw.items():
        if key == "tickets":
            case["run"]["tickets"].update(value)
        elif key == "runChanges":
            case["run"].update(value)
        elif key in ("files", "contents", "streams", "handoffs") and isinstance(value, dict):
            case.setdefault(key, {}).update(value)
        elif key == "logAppend":
            case["log"] += value
        else:
            case[key] = value
    return case


def detail_case(name: str) -> dict:
    """A case of tests/fixtures/details/: what is opened (`ticket`, `agent`), in `run`, the run case
    it names with its overlay applied."""
    raw = json.loads((FIXTURES / "details" / f"{name}.json").read_text())
    return {**raw, "run": apply(load_case(raw["case"]), raw["overlay"])}


def board_case(name: str) -> dict:
    """A case of tests/fixtures/boards/: the CLI's output the board reads (`cards` from `tickets
    --board`, `notes` from `handoffs`, `stack` from `stack plan`), the `project`, and in `run` the run
    case it names with its overlay applied; a case without one (`"case": null`) has no runs, and
    its own `now`. A case may carry `jobs` too: ship and plan jobs, written as job folders (`write_jobs`). A
    case with `from` is that board case with its own keys in place of the other's."""
    raw = json.loads((FIXTURES / "boards" / f"{name}.json").read_text())
    if raw.get("from"):
        base = json.loads((FIXTURES / "boards" / f"{raw['from']}.json").read_text())
        raw = {**base, **{k: v for k, v in raw.items() if k != "from"}}
    run = apply(load_case(raw["case"]), raw.get("overlay") or {}) if raw.get("case") else None
    return {**raw, "run": run}


def _write(path: Path, text: str, when) -> None:
    path.write_text(text)
    t = ms(when) * 1_000_000
    os.utime(path, ns=(t, t))


def write_at(path: Path, text: str, when) -> None:
    """Write a file of a run folder with the mtime of `when` (a local ISO time or epoch ms), as the
    runner would have at that moment: for a test that changes a folder after materialize."""
    _write(path, text, when)


# The factory view's CLI output, as the panel's board test has it: `tickets --all`, `handoffs` and
# `stack plan`.
TICKETS = [
    {"id": "900", "ref": "#900", "name": "Ready one", "status": "ready", "reason": ""},
    {"id": "901", "ref": "#901", "name": "Blocked one", "status": "blocked", "reason": "waiting on #900"},
]
NOTES = [
    {"id": "825", "status": "ready", "title": "Filter runs", "risk": "high",
     "body": "## Commit message\nfilter the runs list\n\n## Decisions\n- keep the index\n"},
    {"id": "826", "status": "needs-human", "title": "Export runs", "body": ""},
    {"id": "830", "status": "shipped", "title": "Old one", "pr": "https://github.com/acme/repo/pull/12", "body": ""},
]
STACK = {"stacks": [{"tickets": [{"id": "825"}]}]}


def write_jobs(runs_dir: Path, jobs: list[dict]):
    """Write a board case's `jobs` (each {id, job: job.json, log?: lines, files?: {name: JSON or text},
    mtime?, pidAlive?}) as job folders under `runs_dir`, the way `runner.Job` writes them, with a plan
    job's other files (drafts.json, decisions.json, plan.answers.json, `<label>.json`) beside job.json.
    Call inside pinned_utc(). The `alive` seam for `runmodel.jobs`: true for the pid of a job whose
    process is alive."""
    runs_dir.mkdir(parents=True, exist_ok=True)
    live = set()
    for j in jobs:
        d = runs_dir / j["id"]
        d.mkdir()
        when = j.get("mtime") or j["job"].get("created") or "2026-10-27T11:40:00"
        _write(d / "job.json", json.dumps({"id": j["id"], **j["job"]}), when)
        if j.get("log"):
            _write(d / "log.txt", "".join(line + "\n" for line in j["log"]), when)
        for name, data in (j.get("files") or {}).items():
            _write(d / name, data if isinstance(data, str) else json.dumps(data, indent=2), when)
        if j.get("pidAlive"):
            live.add(j["job"].get("pid"))
    return lambda pid: pid in live


def materialize(case: dict, root: Path) -> Path:
    """Write the case's state folder under `root`; returns the run folder. Call inside pinned_utc()."""
    case = copy.deepcopy(case)
    state = root / case.get("state", ".supersprint")
    runs = state / "runs"
    run_dir = runs / case["run"].get("id", RUN_ID)
    run_dir.mkdir(parents=True)
    (state / "config.json").write_text(json.dumps({"tracker": {"type": "file"}}))
    now = ms(case["now"])
    for name, when in case["files"].items():
        if name == "run.json":
            text = json.dumps(case["run"])
        elif name == "log.txt":
            text = "".join(line + "\n" for line in case["log"])
        elif name in case.get("streams", {}):
            s = case["streams"][name]
            text = recorded(s["command"], s["fixture"])
        else:
            text = case["contents"].get(name, "x")
        _write(run_dir / name, text, when)
    for tid, note in case.get("handoffs", {}).items():  # <state>/handoffs/<id>.md
        (state / "handoffs").mkdir(exist_ok=True)
        (state / "handoffs" / f"{tid}.md").write_text(note)
    if case.get("heartbeatAgeMs") is not None:
        _write(run_dir / "heartbeat.json", "{}", now - case["heartbeatAgeMs"])
    for past in case.get("history", []):
        d = runs / past["id"]
        d.mkdir()
        _write(d / "run.json", json.dumps({"id": past["id"], "started": past["started"], "finished": past["finished"], "tickets": {}}),
               past["mtime"])
        for name, when in past["files"].items():
            _write(d / name, past.get("contents", {}).get(name, "x"), when)
        t = ms(past["mtime"]) * 1_000_000
        os.utime(d, ns=(t, t))
    t = ms(case.get("runMtime", "2026-10-27T11:40:00")) * 1_000_000
    os.utime(run_dir, ns=(t, t))
    return run_dir
