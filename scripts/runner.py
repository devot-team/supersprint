"""The sprint loop: plan every ticket, batch the ones that do not overlap, then implement ->
independent review -> fix (bounded rounds) -> handoff per ticket, in parallel. When the project
commits at handoff, a ticket that overlaps a running one, or that waits for one, starts when that
one is ready, on top of its commit.

Each agent call goes through an adapter (`adapters.run_agent` by default), which runs Claude
Code, Codex or Cursor headless in the ticket's worktree and returns the stage's JSON. Every
finished call is saved under `<supersprint dir>/runs/<run id>/`, so a resumed run skips it.
Agents never write outside their worktree: the runner writes the plan and handoff files.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import signal
import subprocess
import tempfile
import threading
import sys
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))
import adapters  # noqa: E402
import knowledge  # noqa: E402

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
PROMPTS = PLUGIN_ROOT / "prompts"
SCHEMAS = json.loads((PROMPTS / "schemas.json").read_text())
STAGES = ("plan", "implement", "review", "fix", "handoff")
MODES = {"plan": "read", "implement": "write", "review": "check", "fix": "write", "handoff": "read"}

Adapter = Callable[..., dict]
Stacker = Callable[[str, str, list], dict]  # supersprint.stack_ticket for one run: (ticket, onto, needs)
RESOLVE_ROUNDS = 6
HEARTBEAT_SECONDS = 5   # how often a live run refreshes heartbeat.json
STALE_BEATS = 3         # a heartbeat older than this many intervals is stale
QUIET_SECONDS = 600     # a live run with no run.json or log change for this long is quiet
SNAPSHOT_SECONDS = 1.0  # how often a live run looks for changes to write into snapshot.json
SNAPSHOT_REBUILD_SECONDS = 10  # and rebuilds it anyway: the diff sizes live in the worktrees
ANSWER_POLL_SECONDS = 1.0  # how often a live run with an open question looks for its answer
# A plan's label: `plan`, `plan2` after the ticket moved onto other work, and an `a<k>` suffix once a
# person answered k of its planner's questions (`plana1`, `plan2a1`).
PLAN_LABEL = re.compile(r"plan([0-9]*)(?:a([0-9]+))?")


def render(template: str, /, **values) -> str:
    text = (PROMPTS / f"{template}.md").read_text()
    text = re.sub(r"\{\{(\w+)\}\}", lambda m: str(values.get(m.group(1), "")), text)
    return re.sub(r"\n{3,}", "\n\n", text).strip() + "\n"


def checks_line(checks: list[str]) -> str:
    if checks:
        return "The checks are: " + ", ".join(f"`{c}`" for c in checks) + ". Run them from the worktree."
    return "No checks are configured; run whatever the repository instructions name for linting and tests."


def claims(plan: dict, exclusive: list[str]) -> set[str]:
    out = set()
    for f in plan.get("files") or []:
        area = next((prefix for prefix in exclusive if f.startswith(prefix)), None)
        out.add(f"area:{area}" if area else f"file:{f}")
    return out


LENSES = ("spec", "correctness", "standards", "security")
DEFAULT_LENSES = ("spec", "correctness", "standards")
SEVERITY = {"blocker": 0, "major": 1, "minor": 2}


SANDBOX_CACHE = "cursor-sandbox-cache"


def writable(directory: Path) -> bool:
    """Whether a file can really be created in `directory` (made if missing). A sandbox can deny the
    write even when access(2) says yes, so this tries it."""
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=directory):
            return True
    except OSError:
        return False


def check_env(env: dict | None = None) -> dict:
    """The environment a check runs with. Cursor's sandbox points UV_CACHE_DIR at a private copy under
    cursor-sandbox-cache, and the variable outlives the sandbox: a command allowed out of it still
    inherits it, and that copy can hold metadata uv cannot read (uvx then fails with no output). Drop
    it then, so uv uses its default cache, but only when that cache is writable from here: inside the
    sandbox it is not, and unsetting would only trade the problem for a permission error. A cache
    path set anywhere else (by a person or CI) is kept."""
    env = dict(os.environ if env is None else env)
    cache = env.get("UV_CACHE_DIR", "")
    if SANDBOX_CACHE in Path(cache).parts:
        base = Path(env["XDG_CACHE_HOME"]) if env.get("XDG_CACHE_HOME") else Path.home() / ".cache"
        if writable(base / "uv"):
            del env["UV_CACHE_DIR"]
    return env


def run_checks(worktree: str, checks: list[str], timeout: int = 900) -> list[dict]:
    """Run the configured checks in the worktree: objective, so the runner runs them, not an agent."""
    results = []
    env = check_env()
    for cmd in checks:
        try:
            r = subprocess.run(cmd, shell=True, cwd=worktree, capture_output=True, text=True, timeout=timeout,
                               env=env)
            results.append({"cmd": cmd, "ok": r.returncode == 0, "tail": (r.stdout + r.stderr).strip()[-1500:]})
        except subprocess.TimeoutExpired:
            results.append({"cmd": cmd, "ok": False, "tail": f"timed out after {timeout // 60} min"})
    return results


def dedupe(findings: list[dict]) -> list[dict]:
    """One finding per place: the same file and line from two reviewers keeps the more severe one."""
    out: dict = {}
    for f in sorted(findings, key=lambda f: SEVERITY.get(f["severity"], 3)):
        key = (f.get("file"), f.get("line")) if f.get("file") and f.get("line") else ("text", f["issue"].strip().lower())
        if key in out:
            out[key]["lens"] = ", ".join(dict.fromkeys(out[key]["lens"].split(", ") + [f["lens"]]))
        else:
            out[key] = dict(f)
    return list(out.values())


def finding_text(f: dict) -> str:
    where = f"{f['file']}{':' + str(f['line']) if f.get('line') else ''}: " if f.get("file") else ""
    return f"{where}{f['issue']}" + (f"\nEvidence: {f['evidence']}" if f.get("evidence") else "") + (f"\nSuggested fix: {f['fix']}" if f.get("fix") else "")


def blocking(review: dict) -> bool:
    """Confirmed blocker or major findings the change introduced, or a failing check."""
    return (any(f["severity"] != "minor" for f in review["findings"])
            or any(not c["ok"] for c in review["checks"]))


def class_key(f: dict) -> tuple[str, str]:
    return ((f.get("class") or f["issue"][:60]).strip().lower(), f.get("file") or "")


def sensitive_matches(paths: list[str], globs: list[str]) -> list[str]:
    return sorted({p for p in paths for g in globs if fnmatch.fnmatch(p, g) or fnmatch.fnmatch(p, g.rstrip("/") + "/*")})


DEFAULT_SCOPE_IGNORE = ["*.lock", "package-lock.json", "pnpm-lock.yaml", "poetry.lock", "uv.lock"]


def out_of_plan(changed: list[str], planned: list[str], ignore: list[str]) -> list[str]:
    """The changed files the plan did not list, leaving out the ones `ignore` matches (lockfiles)."""
    listed = set(planned)
    ignored = lambda f: any(fnmatch.fnmatch(f, g) or fnmatch.fnmatch(Path(f).name, g) for g in ignore)  # noqa: E731
    return sorted(f for f in set(changed) if f and f not in listed and not ignored(f))


def scope_files_note(files: list[str]) -> str:
    """For the spec reviewer: the staged files outside the plan, to judge one by one."""
    if not files:
        return ""
    return "\n".join([
        "", "## Files outside the plan", "",
        "The plan did not list these staged files:", "", *(f"- `{f}`" for f in files), "",
        "For each one, report a `major` finding with class `scope` and that file, unless the ticket clearly needs the "
        "change there (say why in the finding). Do not report them otherwise.",
    ])


def section(body: str, title: str) -> str:
    """The text under a `## title` heading of a handoff note or plan."""
    m = re.search(rf"^## {re.escape(title)}\s*\n(.*?)(?=^## |\Z)", body, re.S | re.M)
    return m.group(1).strip() if m else ""


def git_out(worktree: str, *args: str) -> str:
    r = subprocess.run(["git", "-C", worktree, *args], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else ""


def fingerprint(worktree: str) -> str:
    """The worktree's tracked and staged content. Untracked files are left out: running tests
    creates caches (`__pycache__`, coverage files) that are not an edit."""
    out = []
    for args in (["status", "--porcelain", "--untracked-files=no"], ["diff"], ["diff", "--cached"]):
        r = subprocess.run(["git", "-C", worktree, *args], capture_output=True, text=True)
        out.append(r.stdout)
    return "\n".join(out)


def last_review_text(review: dict | None, last_ran: dict | None) -> str:
    """What the handoff agent hears about the review. A ticket that ended on failing checks had no
    review of its final version: then it hears the last review that ran, or that none did."""
    lines = lambda r: "\n".join(f"- [{f['severity']}] {f.get('file') or ''} {f['issue']}" for f in r["findings"])  # noqa: E731
    if review and review.get("skipped"):
        if last_ran and last_ran["findings"]:
            return ("The checks still fail, so the last fix was not reviewed. Findings of the last review that ran, "
                    "not checked again:\n" + lines(last_ran))
        return "No review of the final version ran: the checks still fail." if not last_ran else \
            "The checks still fail, so the last fix was not reviewed; the last review that ran raised nothing."
    return "Last review findings:\n" + lines(review) if review and review["findings"] else "The last review raised nothing."


def commit_ticket(worktree: str, message: str, base: str = "") -> tuple[str, str]:
    """Commit a ready ticket's staged change on its branch, locally: (commit, error).

    A Python step makes this commit, not an agent, so a ticket waiting on this one can build on
    it. Signing and commit hooks run as configured; push and the pull request wait for the ship
    skill and the user's approval."""
    wt = str(worktree)
    if subprocess.run(["git", "-C", wt, "diff", "--cached", "--quiet"]).returncode == 0:
        # Already committed by an earlier handoff of this ticket (a resumed run): keep that commit.
        if base and git_out(wt, "rev-list", "--count", f"{base}..HEAD") not in ("", "0"):
            return git_out(wt, "rev-parse", "HEAD"), ""
        return "", "nothing is staged"
    try:
        out = subprocess.run(["git", "-C", wt, "commit", "-q", "-m", message], capture_output=True, text=True,
                             stdin=subprocess.DEVNULL, timeout=300)
    except subprocess.TimeoutExpired:
        return "", "git commit timed out after 5 min"
    if out.returncode:
        return "", (out.stderr or out.stdout).strip()[-500:] or f"exit {out.returncode}"
    return git_out(wt, "rev-parse", "HEAD"), ""


def write_handoff_file(state_dir: Path, run_id: str, t: dict, res: dict, h: dict | None,
                       sensitive: list[str] | None = None, out_of_plan: list[str] | None = None) -> Path:
    """The handoff note the brief, the ship skill and the decisions log read. `res` is the
    ticket's result (status, why, preExisting findings); `h` the handoff agent's answer."""
    h = h or {"summary": f"Handoff agent failed. {res.get('why', '')}".strip(), "decisions": [], "followUps": [],
              "openFindings": [], "commitMessage": "", "prTitle": t["name"], "prChanges": [], "testing": "", "risk": "", "revert": ""}
    bullets = lambda xs: "\n".join(f"- {x}" for x in xs or []) or "- None"  # noqa: E731
    pre = [finding_text(f).splitlines()[0] + (f" [{f['class']}]" if f.get("class") else "") for f in res.get("preExisting") or []]
    front = ["---", f"id: {t['id']}", f"title: {t['name']}", f"status: {res['status']}", f"branch: {t['branch']}",
             f"base: {re.sub(r'^origin/', '', t['base'])}", f"worktree: {t['worktree']}", f"card: {t.get('url', '')}",
             f"updated: {now()}", f"run: {run_id}", f"risk: {'high' if sensitive else 'normal'}"]
    if sensitive:
        front.append(f"sensitive: {', '.join(sensitive)}")
    if out_of_plan:
        front.append(f"outOfPlan: {', '.join(out_of_plan)}")
    if h.get("commit") or res.get("commit"):
        front.append(f"commit: {h.get('commit') or res['commit']}")
    d = state_dir / "handoffs"
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{t['id']}.md"
    if path.is_file():  # a replayed handoff keeps the stacking step's note that an agent combined this ticket with another
        front += re.findall(r"^resolved:.*$", path.read_text().split("\n---", 1)[0], re.M)[:1]
    text = "\n".join(front + ["---", "",
        "## Summary", (f"**Needs you:** {res['why']}\n\n" if res.get("why") and res.get("status") != "ready" else "")
        + (h.get("summary") or "").strip(), "",
        "## Decisions", bullets(h.get("decisions")), "",
        "## Follow-ups", bullets(h.get("followUps")), "",
        "## Open review findings", bullets(h.get("openFindings")), "",
        "## Pre-existing issues", bullets(pre), "",
        "## Testing", (h.get("testing") or "Not stated.").strip(), "",
        "## Risk", (h.get("risk") or "Not stated.").strip(), "",
        "## How to revert", (h.get("revert") or "Not stated.").strip(), "",
        "## Commit message", (h.get("commitMessage") or "").strip(), "",
        "## PR title", (h.get("prTitle") or "").strip(), "",
        "## PR changes", bullets(h.get("prChanges")), "",
    ])
    path.write_text(text)
    return path


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


# --- a planner's question and the person's answers ---------------------------------------------------
#
# A planner that cannot plan without a person's decision returns `feasible: false` with a question (and
# maybe options); the ticket then needs a person, its `why` is the question, and run.json's `asked`
# names the plan that asked. `supersprint.py answer` adds the reply to `<run>/<id>.answers.json`, a list
# of {question, options, answer, at, plan}. The next plan of that ticket reads every answer, so a resume
# never asks the same question again.

def answers_path(run_dir: Path, tid: str) -> Path:
    return Path(run_dir) / f"{tid}.answers.json"


def read_answers(run_dir: Path, tid: str) -> list[dict]:
    try:
        data = json.loads(answers_path(run_dir, tid).read_text())
    except (OSError, ValueError):
        return []
    return [a for a in data if isinstance(a, dict) and isinstance(a.get("answer"), str)] if isinstance(data, list) else []


def add_answer(run_dir: Path, tid: str, question: dict, answer: str) -> dict:
    """Record a person's answer to an open question (`open_question`), atomically: the runner may be
    reading the file."""
    entry = {"question": question["text"], "options": list(question.get("options") or []), "answer": answer,
             "at": now(), "plan": question["plan"]}
    answers = read_answers(run_dir, tid)
    if answers and answers[-1].get("plan") == question["plan"]:
        answers[-1] = entry  # a new answer to the same question, before any plan read the last: it replaces it
    else:
        answers.append(entry)
    path = answers_path(run_dir, tid)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(answers, indent=2))
    tmp.replace(path)
    return entry


def _asked_label(run_dir: Path, tid: str, st: dict) -> str | None:
    """The label of the plan that asked: run.json says, and a run written before it did has its newest plan."""
    if "asked" in st:
        return st["asked"] if isinstance(st["asked"], str) and PLAN_LABEL.fullmatch(st["asked"]) else None
    found = []
    for path in Path(run_dir).glob(f"{tid}.plan*.json"):
        label = path.name[len(tid) + 1:-len(".json")]
        if PLAN_LABEL.fullmatch(label):
            found.append((path.stat().st_mtime, label))
    return max(found)[1] if found else None


def open_question(run_dir: Path, tid: str, state: dict | None = None) -> dict | None:
    """The planner's question a ticket that needs a person waits on, or None when it needs a person
    for another reason: {text, options, plan (the label that asked), answer (the answer given to it,
    or None)}. It is a question only when that plan said it was infeasible with exactly the ticket's
    reason, so the runner's own trouble ("the planner failed") never reads as one."""
    run_dir = Path(run_dir)
    if state is None:
        try:
            state = json.loads((run_dir / "run.json").read_text())
        except (OSError, ValueError):
            return None
    st = (state.get("tickets") or {}).get(tid) or {}
    if st.get("status") != "needs-human" or not st.get("why"):
        return None
    label = _asked_label(run_dir, tid, st)
    if not label:
        return None
    try:
        plan = json.loads((run_dir / f"{tid}.{label}.json").read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(plan, dict) or plan.get("feasible") is not False:
        return None
    text = plan.get("question") or plan.get("summary") or ""
    if text != st["why"]:
        return None
    options = [o for o in plan.get("options") or [] if isinstance(o, str) and o.strip()]
    answer = next((a for a in reversed(read_answers(run_dir, tid)) if a.get("plan") == label), None)
    return {"text": text, "options": options, "plan": label, "answer": answer}


def answers_note(answers: list[dict], what: str = "planning this ticket") -> str:
    """For the planner: the questions it asked before (`what` it was doing) and the person's answers."""
    if not answers:
        return ""
    lines = ["## Your earlier questions", "", f"You asked a person these before {what}; their answers follow.", ""]
    for n, a in enumerate(answers, 1):
        lines += [f"{n}. Question: {a.get('question') or ''}", f"   Answer: {a['answer']}"]
    return "\n".join([*lines, "", "Plan with these answers; do not ask again."])


def knowledge_index_note(index: str) -> str:
    """For a planner: where the project knowledge's index is, or '' when the project has none."""
    return (f"## Project knowledge\n\nClient transcripts, documents and test files are indexed in `{index}`, "
            "with paths to readable text versions. Read the index, then only the items this ticket needs.") if index else ""


@dataclass
class Run:
    """One run: its folder, the prepared tickets and project settings, and the tool per stage."""

    dir: Path
    project: dict
    tickets: list[dict]
    agents: dict
    models: dict = field(default_factory=dict)
    timeout_minutes: int = 30
    agent_args: dict = field(default_factory=dict)
    plan_only: bool = False
    lock: threading.RLock = field(default_factory=threading.RLock)
    heartbeat_seconds: float = field(default_factory=lambda: HEARTBEAT_SECONDS)  # read at build time, so tests can patch it
    snapshot_seconds: float = field(default_factory=lambda: SNAPSHOT_SECONDS)

    @property
    def id(self) -> str:
        return self.dir.name

    def tool(self, stage: str) -> str:
        return self.agents.get(stage) or self.agents.get("default") or "claude"

    def log(self, message: str) -> None:
        line = f"{now()} {message}"
        print(line, flush=True)
        with self.lock, open(self.dir / "log.txt", "a") as f:
            f.write(line + "\n")

    def state(self) -> dict:
        path = self.dir / "run.json"
        with self.lock:
            return json.loads(path.read_text()) if path.is_file() else {}

    def update(self, **changes) -> None:
        with self.lock:
            state = self.state()
            for k, v in changes.items():
                if k == "ticket":
                    tid, fields = v
                    state.setdefault("tickets", {}).setdefault(tid, {}).update(fields)
                else:
                    state[k] = v
            tmp = self.dir / "run.json.tmp"
            tmp.write_text(json.dumps(state, indent=2))
            tmp.replace(self.dir / "run.json")  # atomic: a reader never sees half a file

    def save(self) -> None:
        """Write everything needed to resume this run."""
        self.update(id=self.id, created=now(), project=self.project, prepared=self.tickets, agents=self.agents,
                    models=self.models, timeoutMinutes=self.timeout_minutes, agentArgs=self.agent_args, planOnly=self.plan_only,
                    tickets={t["id"]: {"ref": t["ref"], "name": t["name"], "stage": "queued"} for t in self.tickets})

    @classmethod
    def load(cls, run_dir: Path) -> "Run":
        s = json.loads((run_dir / "run.json").read_text())
        return cls(run_dir, s["project"], s["prepared"], s["agents"], s.get("models", {}),
                   s.get("timeoutMinutes", 30), s.get("agentArgs", {}), s.get("planOnly", False))


JOB_FILE = "job.json"


class Job:
    """A job that is not a sprint run (a ship, or a plan), in its own folder under `runs/`: `job.json` holds its
    kind and where it is, and `log.txt` what it did. It writes no run.json, so every reader that takes
    the newest run.json for the newest run reads past it; `runmodel.jobs` reads these.

    job.json: {id, kind, created, createdTs, ids, squash, hold, pid, phase (build, then publish, or
    waiting for `ship --publish` when it holds; finished or failed), steps [{name, state, startMs, endMs, result}], stacks, built, warnings,
    published {ticket: pr url}, failed [{cmd, error}], outcome, finished, error}. A plan job's (kind
    plan) is {id, kind, created, createdTs, brief, pid, phase (plan, waiting on its `question` {text,
    options, plan}, finished or failed), steps, usage {tokens, costUsd}, outcome (drafted), summary,
    finished, error, question}; see `supersprint.py plan`."""

    def __init__(self, job_dir: Path):
        self.dir = Path(job_dir)
        self.lock = threading.RLock()

    @property
    def id(self) -> str:
        return self.dir.name

    def state(self) -> dict:
        path = self.dir / JOB_FILE
        with self.lock:
            try:
                data = json.loads(path.read_text()) if path.is_file() else {}
            except (OSError, ValueError):
                data = {}
            return data if isinstance(data, dict) else {}

    def update(self, **changes) -> dict:
        """Change some fields, atomically: a reader never sees half a file. The new state."""
        with self.lock:
            state = {**self.state(), **changes}
            tmp = self.dir / (JOB_FILE + ".tmp")
            tmp.write_text(json.dumps(state, indent=2))
            tmp.replace(self.dir / JOB_FILE)
            return state

    def log(self, message: str) -> None:
        with self.lock, open(self.dir / "log.txt", "a") as f:
            f.write(f"{now()} {message}\n")


class Heartbeat:
    """While the loop runs, a background thread rewrites `heartbeat.json` in the run folder every
    `interval` seconds, whatever the agents are doing. It is its own file, so it never races the
    run.json updates. Leaving the block stops the thread."""

    FILE = "heartbeat.json"

    def __init__(self, run_dir: Path, interval: float):
        self.path, self.interval = Path(run_dir) / self.FILE, interval
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._beat, name="supersprint-heartbeat", daemon=True)

    def write(self) -> None:
        tmp = self.path.with_name(self.FILE + ".tmp")
        try:
            tmp.write_text(json.dumps({"pid": os.getpid(), "at": now(), "time": time.time()}))
            tmp.replace(self.path)
        except OSError:
            pass  # a missed beat must not stop the run

    def _beat(self) -> None:
        while True:
            self.write()
            if self.stop.wait(self.interval):
                return

    def __enter__(self) -> "Heartbeat":
        self.write()  # the first beat is there before any agent starts
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.stop.set()
        self.thread.join()


class SnapshotWriter:
    """While the loop runs, a background thread keeps `snapshot.json` in the run folder: what the run
    means (runmodel), for every view. Each tick it looks at the folder; when anything changed (or
    every SNAPSHOT_REBUILD_SECONDS, for the diff sizes) it builds the snapshot again, and writes it
    when more than its write time differs, atomically. Leaving the block writes the final state:
    finished, or stopped when the run ends without a finish time.

    A snapshot that cannot be built or written is logged once and skipped: it never slows or stops
    the run. The build never holds the run's lock."""

    FILE = "snapshot.json"
    FINAL_WAIT = 10  # seconds the final write waits for a tick still building

    def __init__(self, run: "Run"):
        self.run, self.interval = run, run.snapshot_seconds
        self.stop = threading.Event()
        self.writing = threading.Lock()  # one write at a time: the thread's tick and the final write share the tmp file
        self.thread = threading.Thread(target=self._loop, name="supersprint-snapshot", daemon=True)
        self.builder = None
        self.sig: str | None = None
        self.built_at = 0.0
        self.written: dict | None = None  # the last snapshot written, without its write time
        self.failing = False

    def tick(self, liveness: str | None = None) -> None:
        """Build and write the snapshot if the folder changed, or always for the final write."""
        try:
            import runmodel  # here, not at the top: runmodel imports this module
            if self.builder is None:
                self.builder = runmodel.Builder()
            sig = runmodel.signature(runmodel.listing(self.run.dir))
            final = liveness is not None or self.stop.is_set()
            if not final and sig == self.sig and time.monotonic() - self.built_at < SNAPSHOT_REBUILD_SECONDS:
                return
            snap = self.builder.build(self.run.dir, liveness=liveness, pid=os.getpid())
            self.sig, self.built_at = sig, time.monotonic()
            if snap is None:
                return
            body = {k: v for k, v in snap.items() if k != "writtenAtMs"}
            if body == self.written:
                return
            runmodel.write(self.run.dir, snap)
            self.written, self.failing = body, False
        except Exception as e:  # noqa: BLE001 - a missed snapshot must not stop the run
            if not self.failing:
                self.failing = True
                try:
                    self.run.log(f"snapshot not written: {e}")
                except Exception:  # noqa: BLE001
                    pass

    def _loop(self) -> None:
        while True:
            with self.writing:
                if self.stop.is_set():
                    return
                self.tick()
            if self.stop.wait(self.interval):
                return

    def final(self) -> None:
        """The last write: finished when run.json says so, else stopped (this process is still alive,
        so the usual rule would say running)."""
        try:
            finished = bool(self.run.state().get("finished"))
        except Exception:  # noqa: BLE001
            finished = False
        self.tick(liveness="finished" if finished else "stopped")

    def __enter__(self) -> "SnapshotWriter":
        self.thread.start()  # its first tick writes the snapshot, so a resumed run never shows the old one
        return self

    def __exit__(self, *exc) -> None:
        self.stop.set()
        self.thread.join(timeout=self.FINAL_WAIT)
        if self.writing.acquire(timeout=self.FINAL_WAIT):
            try:
                self.final()
            finally:
                self.writing.release()


class TicketStopped(Exception):
    """This ticket's chain was stopped. Not a failure: a resume runs the unfinished stage again."""


class _StoppedPlan:
    """A plan that did not finish because the ticket was stopped. Not a failed plan."""


STOPPED = _StoppedPlan()


# Set by SIGUSR1. The stop watcher also polls stop.json, so a missed signal only costs one poll.
_STOP_WAKE = threading.Event()


def _on_stop_signal(signum, frame) -> None:
    _STOP_WAKE.set()


def arm_stop_signal():
    """Catch SIGUSR1 on the main thread. The default would kill the process, and `stop` sends it
    to wake the watcher. Returns the previous handler, or None when it cannot be armed (not the
    main thread)."""
    if threading.current_thread() is not threading.main_thread():
        return None
    return signal.signal(signal.SIGUSR1, _on_stop_signal)


class StopWatch:
    """While the loop runs, watch `stop.json`. The CLI writes it and signals the runner; this ends
    the named agents. The file is renamed away as it is read, so a resume does not stop again and
    a second request can land beside the one being handled."""

    FILE = "stop.json"
    POLL = 0.1

    def __init__(self, loop: "Loop"):
        self.loop = loop
        self.done = threading.Event()
        self.thread = threading.Thread(target=self._run, name="supersprint-stop", daemon=True)

    def _run(self) -> None:
        while not self.done.is_set():
            try:
                self.loop.consume_stop()
            except Exception:  # noqa: BLE001 - a bad request must not kill the run
                pass
            _STOP_WAKE.wait(self.POLL)  # a signal wakes it; otherwise it polls
            _STOP_WAKE.clear()

    def __enter__(self) -> "StopWatch":
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.done.set()
        _STOP_WAKE.set()  # don't wait out the poll to leave
        self.thread.join(timeout=1)


def pid_alive(pid) -> bool:
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # it exists, under another user
    except (OSError, ValueError, OverflowError):
        return False
    return True


def mtime(path: Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def last_change(run_dir: Path) -> float | None:
    """When run.json or a log of the run last changed (the heartbeat does not count)."""
    times = [mtime(p) for p in [run_dir / "run.json", run_dir / "log.txt", *run_dir.glob("*.log")]]
    return max((t for t in times if t is not None), default=None)


def liveness(run_dir: Path, state: dict, now_ts: float | None = None, interval: float | None = None) -> str:
    """`finished`, `stopped` (stale heartbeat and the runner's pid is gone), `quiet` (alive, but no
    run.json or log change for QUIET_SECONDS) or `running`. The panel uses the same rules."""
    if state.get("finished"):
        return "finished"
    run_dir = Path(run_dir)
    t = time.time() if now_ts is None else now_ts
    beat = mtime(run_dir / Heartbeat.FILE)
    stale = beat is None or t - beat > STALE_BEATS * (HEARTBEAT_SECONDS if interval is None else interval)
    if stale and not pid_alive(state.get("pid")):
        return "stopped"
    changed = last_change(run_dir)
    if changed is not None and t - changed >= QUIET_SECONDS:
        return "quiet"
    return "running"


class Loop:
    def __init__(self, run: Run, adapter: Adapter, checker: Callable[[str, list[str]], list[dict]] = run_checks,
                 stack: Stacker | None = None, only: set[str] | None = None):
        self.run, self.adapter, self.checker, self.stack = run, adapter, checker, stack
        self.only = {str(i) for i in only} if only else None  # run these tickets only (a finished run, answered)
        self._planned: dict[str, tuple[str, dict | None]] = {}  # id -> (label, plan) of its latest plan
        self.p = run.project
        review = self.p.get("review") or {}
        self.lenses = [x for x in review.get("lenses", DEFAULT_LENSES) if x in LENSES] or list(DEFAULT_LENSES)
        self.verify = review.get("verify", True)
        self.votes = max(1, int(review.get("votes", 3)))
        self.review_file = review.get("file", "REVIEW.md")
        self.sensitive = self.p.get("sensitivePaths") or []
        self.scope_ignore = review.get("scopeIgnore", DEFAULT_SCOPE_IGNORE)
        self.checks = checks_line(self.p.get("checks") or [])
        self.parallel = max(1, min(int(self.p.get("maxParallel") or 10), 16))
        self.max_fix = max(0, min(int(self.p.get("maxFixRounds", 2)), 4))
        self.commits = bool(self.p.get("commitAtHandoff"))
        self.stacking = self.commits and stack is not None  # without a commit nothing can build on a finished ticket
        self._stop_lock = threading.Lock()
        self._stop_run = False
        self._stop_ids: set[str] = set()

    # --- stop: the CLI writes stop.json; the watcher ends the agents -----------------

    WHY_RUN = "the run was stopped"
    WHY_TICKET = "stopped"
    _DONE = {"ready", "needs-human", "deferred", "stopped", "planned"}

    def run_halted(self) -> bool:
        with self._stop_lock:
            return self._stop_run

    def halted(self, tid: str) -> bool:
        with self._stop_lock:
            return self._stop_run or str(tid) in self._stop_ids

    def stop_why(self, tid: str) -> str:
        with self._stop_lock:
            return self.WHY_RUN if self._stop_run else self.WHY_TICKET

    def consume_stop(self) -> None:
        """Take stop.json if it is there. Renaming it aside lets the next request land as a new file."""
        path = self.run.dir / StopWatch.FILE
        if not path.is_file():
            return
        held = path.with_name(f"stop.{time.time_ns()}.json")
        try:
            path.replace(held)
        except OSError:
            return
        try:
            req = json.loads(held.read_text())
        except (OSError, json.JSONDecodeError):
            req = {}
        finally:
            held.unlink(missing_ok=True)
        tickets = req.get("tickets") if isinstance(req, dict) else None
        self.request_stop(None if not tickets else [str(t) for t in tickets])

    def request_stop(self, tickets: list[str] | None) -> None:
        with self._stop_lock:
            if not tickets:
                self._stop_run = True
                scope = None
            else:
                self._stop_ids.update(tickets)
                scope = None if self._stop_run else set(self._stop_ids)
        what = "" if scope is None else " for " + ", ".join(sorted(scope))
        self.run.log(f"stop requested{what}")
        adapters.live.kill(scope)

    def mark_stopped(self, t: dict, why: str | None = None) -> bool:
        """Mark a ticket stopped, unless it already finished. A resume runs its unfinished stage again."""
        st = self.ticket_state(t)
        if st.get("stage") in ("done", "stopped", "planned") and st.get("status") in self._DONE:
            return False
        why = why or self.stop_why(t["id"])
        self.run.update(ticket=(t["id"], {"stage": "stopped", "status": "stopped", "why": why}))
        self.run.log(f"{t['ref']} stopped: {why}")
        return True

    def abort(self) -> dict:
        """The whole run was stopped: mark whatever is still open and leave, without a finish time,
        so the run stays resumable."""
        for t in self.run.tickets:
            self.mark_stopped(t, self.WHY_RUN)
        self.run.log(f"run {self.run.id} stopped")
        stopped = []
        for t in self.run.tickets:
            st = self.ticket_state(t)
            if st.get("status") == "stopped":
                stopped.append({"id": t["id"], "ref": t["ref"], "reason": st.get("why") or ""})
        return {"stopped": True, "tickets": stopped}

    # --- one agent call, cached -------------------------------------------------

    def call(self, t: dict, label: str, stage: str, prompt: str, schema: str) -> dict | None:
        cached = self.run.dir / f"{t['id']}.{label}.json"
        if cached.is_file():
            data = json.loads(cached.read_text())
            data.pop("usage", None)
            return data
        if self.halted(t["id"]):
            raise TicketStopped()
        tool = self.run.tool(stage)
        self.run.update(ticket=(t["id"], {"stage": label, "why": ""}))  # a wait reason ends when the ticket moves on
        self.run.log(f"{t['ref']} {label} ({tool})")
        mode = MODES[stage]
        (self.run.dir / f"{t['id']}.{label}.prompt.md").write_text(prompt)  # what the agent was asked, for anyone debugging a run
        before = fingerprint(t["worktree"]) if mode == "check" else None
        try:
            result = self.adapter(
                tool=tool, prompt=prompt, schema=SCHEMAS[schema], cwd=Path(t["worktree"]), mode=mode,
                model=self.run.models.get(tool), extra_args=self.run.agent_args.get(tool),
                timeout=self.run.timeout_minutes * 60, log_path=self.run.dir / f"{t['id']}.{label}.log",
            )
        except adapters.AgentStopped:
            raise TicketStopped()
        except TicketStopped:
            raise
        except Exception as e:  # noqa: BLE001 - one failed agent must not stop the other tickets
            self.run.log(f"{t['ref']} {label} failed: {e}")
            return None
        usage = result.pop("usage", None)  # saved on the result file for the panel; the stages never see it
        if before is not None and fingerprint(t["worktree"]) != before:
            self.run.log(f"{t['ref']} {label}: the reviewer changed files in the worktree")
            result.setdefault("findings", []).append({"severity": "major", "file": None, "line": None, "fix": None,
                                                      "issue": "The reviewer edited the worktree; re-check its changes."})
        cached.write_text(json.dumps({**result, "usage": usage} if usage else result, indent=2))
        return result

    def knowledge_note(self, picked: dict | None) -> str:
        """For the planner: where the index is. For later stages: the items the planner picked."""
        if picked is None:
            return knowledge_index_note(self.p.get("knowledgeIndex") or "")
        return knowledge.ticket_note(knowledge.resolve(Path(self.p["dir"]), picked.get("knowledge") or []))

    def values(self, t: dict, picked: dict | None = None, **extra) -> dict:
        base = {k: t.get(k, "") for k in ("ref", "name", "url", "worktree", "branch", "base")}
        base.update(desc=t.get("desc") or "(no description)", briefPath=self.p.get("briefPath", ""),
                    checksLine=self.checks, knowledgeNote=self.knowledge_note(picked))
        base["header"] = render("header", **base)
        base.update(extra)
        return base

    # --- stages ---------------------------------------------------------------

    def plan(self, t: dict, label: str = "plan") -> dict | None:
        """Plan a ticket. Once a person answered k of its planner's questions, the label is
        `<label>a<k>` and the prompt holds every question and answer: it depends only on the saved
        answers, so a resume replays it."""
        answers = read_answers(self.run.dir, t["id"])
        if answers:
            label = f"{label}a{len(answers)}"
            if not (self.run.dir / f"{t['id']}.{label}.json").is_file():
                # it no longer waits on a person: planning with the answer is its next step
                self.run.update(ticket=(t["id"], {"status": "", "why": "", "asked": None}))
        plan = self.call(t, label, "plan", render("plan", **self.values(t, answersNote=answers_note(answers))), "plan")
        self._planned[t["id"]] = (label, plan)
        if plan and plan.get("planMarkdown"):
            plans = Path(self.p["dir"]) / "plans"
            plans.mkdir(parents=True, exist_ok=True)
            (plans / f"{t['id']}.md").write_text(plan["planMarkdown"].strip() + "\n")
        return plan

    def check_results(self, t: dict, round_: int) -> list[dict]:
        cached = self.run.dir / f"{t['id']}.checks{round_ or ''}.json"
        if cached.is_file():
            return json.loads(cached.read_text())
        results = self.checker(t["worktree"], self.p.get("checks") or [])
        cached.write_text(json.dumps(results, indent=2))
        failed = [c["cmd"] for c in results if not c["ok"]]
        self.run.log(f"{t['ref']} checks: " + (f"failing {', '.join(failed)}" if failed else f"{len(results)} passing"))
        return results

    # --- review ---------------------------------------------------------------

    def ticket_state(self, t: dict) -> dict:
        return (self.run.state().get("tickets") or {}).get(t["id"], {})

    def tree(self, t: dict, step: str) -> str:
        """The staged tree after a build step, recorded once so a resumed run sees the same one."""
        trees = self.ticket_state(t).get("trees", {})
        if step not in trees:
            trees[step] = git_out(t["worktree"], "write-tree")
            self.run.update(ticket=(t["id"], {"trees": trees}))
        return trees[step]

    def risk(self, t: dict, plan: dict, round_: int = 0) -> list[str]:
        """The sensitive paths the ticket's plan or staged change touches (empty: normal risk).

        Looked at again in every review round, since a fix can touch one; each round's answer is
        recorded, so a resumed run asks the same reviewers."""
        if not self.sensitive:
            return []
        state = self.ticket_state(t)
        rounds = state.get("sensitiveRounds")
        if rounds is None and "sensitive" in state:
            return state["sensitive"]  # a run saved before rounds were recorded
        rounds = rounds or {}
        if str(round_) not in rounds:
            changed = git_out(t["worktree"], "diff", "--cached", "--name-only", t["base"]).splitlines()
            hits = sensitive_matches(list(plan.get("files") or []) + changed, self.sensitive)
            if hits and hits != state.get("sensitive"):
                self.run.log(f"{t['ref']} high risk: touches {', '.join(hits)}")
            rounds[str(round_)] = hits
            self.run.update(ticket=(t["id"], {"risk": "high" if hits else "normal", "sensitive": hits, "sensitiveRounds": rounds}))
        return rounds[str(round_)]

    def review_file_note(self, t: dict) -> str:
        if self.review_file and (Path(t["worktree"]) / self.review_file).is_file():
            return (f"`{self.review_file}` at the worktree root is the code owners' guidance for review: what matters, "
                    "what not to flag, which paths to skip. Where it differs from the defaults below, it wins.")
        return ""

    def scope_note(self, round_: int, prev_tree: str, cur_tree: str, prior: list[dict], responses: list[dict]) -> str:
        if not round_ or not prev_tree:  # the first review that runs reads the whole change
            return ""
        answers = {r["n"]: r for r in responses or []}
        lines = []
        for n, f in enumerate(prior, 1):
            a = answers.get(n)
            reply = f" -- fixer: {a['action']}: {a['note']}" if a else " -- fixer: no answer"
            lines.append(f"{n}. [{f['severity']}, {f.get('class') or 'unclassified'}] {finding_text(f).splitlines()[0]}{reply}")
        return "\n".join([
            "", f"## Scope: re-review round {round_}", "",
            f"The previous round's findings went to a fixer. Review only what the fix changed: `git diff {prev_tree} {cur_tree}`. "
            "Report (a) earlier findings that are still unresolved, keeping their class, and (b) problems the fix itself introduced. "
            "Report nothing else: no new findings in code the fix did not touch, nothing already settled. When the fixer disputed "
            "a finding with a reason, report it again only if the reason is wrong.", "",
            "Earlier findings and the fixer's answers:", "", *lines,
        ])

    def verdict(self, t: dict, plan: dict, label: str, f: dict, votes: int) -> dict | None:
        """Ask `votes` skeptics to refute the finding; a majority of those who answered decides."""
        prompt = render("verify", **self.values(t, plan, lens=f["lens"], severity=f["severity"], finding=finding_text(f),
                                                reviewFileNote=self.review_file_note(t)))
        labels = [label] if votes == 1 else [f"{label}-v{k + 1}" for k in range(votes)]
        with ThreadPoolExecutor(len(labels)) as pool:
            answers = [v for v in pool.map(lambda lab: self.call(t, lab, "review", prompt, "verify"), labels) if v]
        if not answers:
            return None
        confirmed = [v for v in answers if v["verdict"] == "confirmed"]
        if len(confirmed) * 2 <= len(answers):
            return {"verdict": "refuted", "reason": next(v["reason"] for v in answers if v["verdict"] == "refuted"),
                    "votes": f"{len(confirmed)}/{len(answers)}"}
        severity = sorted((v["severity"] for v in confirmed), key=SEVERITY.get)[len(confirmed) // 2]  # the median grade
        return {"verdict": "confirmed", "severity": severity, "reason": confirmed[0]["reason"],
                "votes": f"{len(confirmed)}/{len(answers)}"}

    def review(self, t: dict, plan: dict, round_: int, prior: list[dict] | None = None,
               responses: list[dict] | None = None, trees: tuple[str, str] = ("", "")) -> dict | None:
        """Independent reviewers, one per angle, in parallel; then skeptics per blocking finding.

        Round 0 reviews the whole change. Later rounds review only what the last fix changed,
        against the earlier findings and the fixer's answers, so the loop converges.
        """
        suffix = str(round_) if round_ else ""
        checks = self.check_results(t, round_)
        sensitive = self.risk(t, plan, round_)
        planned = list(plan.get("files") or [])
        changed = git_out(t["worktree"], "diff", "--cached", "--name-only", t["base"]).splitlines()
        outside = out_of_plan(changed, planned, self.scope_ignore)
        failing = [c["cmd"] for c in checks if not c["ok"]]
        if failing:  # red checks: the fixer gets their output first; reviewers read code that passes
            self.run.log(f"{t['ref']} review{suffix}: checks failing ({', '.join(failing)}): fixing before review")
            result = {"round": round_, "findings": [], "preExisting": [], "checks": checks,
                      "refuted": [], "sensitive": sensitive, "outOfPlan": outside, "skipped": "checks"}
            (self.run.dir / f"{t['id']}.round{round_}.json").write_text(json.dumps(result, indent=2))
            return result
        if round_ and trees[0]:  # a re-review judges only the files this fix touched
            since = set(git_out(t["worktree"], "diff", "--cached", "--name-only", trees[0]).splitlines())
            scope_files = [f for f in outside if f in since]
        else:
            scope_files = outside
        scope_block = scope_files_note(scope_files)
        lenses = self.lenses + (["security"] if sensitive and "security" not in self.lenses else [])
        scope_lens = "spec" if "spec" in lenses else lenses[0]  # who judges the files outside the plan
        votes = self.votes if sensitive else 1
        scope = self.scope_note(round_, trees[0], trees[1], prior or [], responses or [])
        checks_note = ("" if self.p.get("checks") else
                       "\nNo checks are configured: run the ones the repository instructions name, and report a failing one as a blocker.")
        review_note = self.review_file_note(t)

        def lens_call(lens: str):
            brief = render(f"lenses/{lens}", checksNote=checks_note, sensitive=", ".join(sensitive))
            if lens == scope_lens:
                brief += scope_block
            prompt = render("review", **self.values(t, plan, lens=lens, lensBrief=brief, scopeNote=scope, reviewFileNote=review_note))
            return self.call(t, f"review{suffix}-{lens}", "review", prompt, "findings")

        with ThreadPoolExecutor(len(lenses)) as pool:
            results = list(pool.map(lens_call, lenses))
        if all(r is None for r in results):
            return None
        found = dedupe([dict(f, lens=lens) for lens, r in zip(lenses, results) if r for f in r["findings"]])
        pre_existing = [f for f in found if f.get("introduced") is False]
        found = [f for f in found if f.get("introduced") is not False]
        to_check = [f for f in found if f["severity"] != "minor"]
        refuted = []
        if self.verify and to_check:
            with ThreadPoolExecutor(min(len(to_check), 8)) as pool:
                verdicts = list(pool.map(lambda i_f: self.verdict(t, plan, f"verify{suffix}-{i_f[0] + 1}", i_f[1], votes),
                                         enumerate(to_check)))
            for f, v in zip(to_check, verdicts):
                if v is None:
                    f["verified"] = False  # every skeptic failed: keep the finding, unconfirmed
                elif v["verdict"] == "refuted":
                    f.update(refuted=v["reason"], votes=v["votes"])
                    refuted.append(f)
                else:
                    f.update(severity=v["severity"], verified=True, reason=v["reason"], votes=v["votes"])
            found = [f for f in found if "refuted" not in f]
            if refuted:
                self.run.log(f"{t['ref']} review{suffix}: {len(refuted)} finding(s) refuted by the skeptics")
        result = {"round": round_, "findings": found, "preExisting": pre_existing, "checks": checks,
                  "refuted": refuted, "sensitive": sensitive, "outOfPlan": outside}
        (self.run.dir / f"{t['id']}.round{round_}.json").write_text(json.dumps(result, indent=2))
        return result

    # --- build: implement, then review and fix until clean -------------------------

    def fix_list(self, review: dict) -> tuple[list[dict], str]:
        todo = [f for f in review["findings"] if f["severity"] != "minor"]
        lines = (["The checks fail, so no reviewer has read this version of the change. Make them pass; the review follows."]
                 if review.get("skipped") else [])
        lines += [f"{n}. [{f['severity']}, {f.get('class') or 'unclassified'}; {f['lens']} review] " + finding_text(f).replace("\n", "\n   ")
                 for n, f in enumerate(todo, 1)]
        lines += [f"- [failing check] `{c['cmd']}`" + (f"\n  Output (tail):\n  " + c.get("tail", "").replace("\n", "\n  ") if c.get("tail") else "")
                  for c in review["checks"] if not c["ok"]]
        return todo, "\n".join(lines)

    def build(self, t: dict, plan: dict) -> dict:
        plan_md = plan.get("planMarkdown") or plan.get("summary", "")
        built = self.call(t, "implement", "implement", render("implement", **self.values(t, plan, plan=plan_md)), "build")
        if not built:
            return {"status": "needs-human", "why": "implementer failed", "rounds": 0}
        if built.get("stuck"):
            return {"status": "needs-human", "why": built["stuck"], "rounds": 0}
        prev_tree = self.tree(t, "implement")
        review = self.review(t, plan, 0)
        ran = review if review and not review.get("skipped") else None  # the last review whose reviewers ran
        pre_existing = list(review["preExisting"]) if review else []
        rounds = 0
        last = None  # the last review that ran: (the tree it read, its findings for the fixer, the fixer's answers)
        while review and blocking(review) and rounds < self.max_fix:
            rounds += 1
            todo, lines = self.fix_list(review)
            fixed = self.call(t, f"fix{rounds}", "fix", render("fix", **self.values(t, plan, round=rounds, findings=lines)), "build")
            cur_tree = self.tree(t, f"fix{rounds}")
            if not review.get("skipped"):
                last = (prev_tree, todo, (fixed or {}).get("responses"))
            # Scoped to what changed since the last review that ran; with none yet, the whole change.
            review = self.review(t, plan, rounds, prior=last[1] if last else None, responses=last[2] if last else None,
                                 trees=(last[0], cur_tree) if last else ("", cur_tree))
            prev_tree = cur_tree
            if not review:
                break
            if review.get("skipped"):
                continue
            ran = review
            pre_existing += review["preExisting"]
            last_keys = {class_key(f) for f in last[1]} if last else set()
            repeated = [f for f in review["findings"] if f["severity"] != "minor" and class_key(f) in last_keys]
            if repeated and blocking(review):
                f = repeated[0]
                self.run.update(ticket=(t["id"], {"rounds": rounds}))
                return {"status": "needs-human", "rounds": rounds, "review": review, "preExisting": pre_existing,
                        "why": f"the same issue survived a fix ({f.get('class') or f['issue'][:60]}"
                               f"{' in ' + f['file'] if f.get('file') else ''}); rethink the approach"}
        self.run.update(ticket=(t["id"], {"rounds": rounds}))
        if not review:
            return {"status": "needs-human", "why": "reviewer failed", "rounds": rounds, "preExisting": pre_existing}
        if review.get("skipped"):
            failing = ", ".join(c["cmd"] for c in review["checks"] if not c["ok"])
            return {"status": "needs-human", "why": f"checks still failing after {rounds} fix round(s): {failing}",
                    "rounds": rounds, "review": review, "preExisting": pre_existing, "lastRan": ran}
        if blocking(review):
            return {"status": "needs-human", "why": f"still failing review after {rounds} fix round(s)", "rounds": rounds,
                    "review": review, "preExisting": pre_existing}
        return {"status": "ready", "why": "", "rounds": rounds, "review": review, "preExisting": pre_existing}

    # --- handoff --------------------------------------------------------------

    def handoff(self, t: dict, plan: dict, res: dict) -> dict:
        review = res.get("review")
        last = last_review_text(review, res.get("lastRan"))
        status = res["status"] + (f" ({res['why']})" if res["why"] else "")
        pre = dedupe(res.get("preExisting") or [])
        res["preExisting"] = pre
        sensitive = self.ticket_state(t).get("sensitive") or []
        diff = git_out(t["worktree"], "diff", "--cached", t["base"])
        if len(diff) > 40000:
            diff = diff[:40000] + "\n… (diff truncated; read the rest with git if you can)"
        prompt = render(
            "handoff", **self.values(t, status=status, plan=plan.get("planMarkdown") or plan.get("summary", ""),
                                     stat=git_out(t["worktree"], "diff", "--cached", "--stat", t["base"]), diff=diff,
                                     lastReview=last, whyNote=f"Why it needs a human: {res['why']}." if res["why"] else "",
                                     summaryNote="; when it needs a human, say why first" if res["why"] else "",
                                     preExistingNote=("Problems the reviewers found in code this change did not touch (listed "
                                                      "separately as pre-existing; do not repeat them in openFindings):\n"
                                                      + "\n".join(f"- {finding_text(f).splitlines()[0]}" for f in pre)) if pre else "",
                                     riskNote=(f"This change touches sensitive paths ({', '.join(sensitive)}); say in `risk` what a "
                                               "human reviewer must check there.") if sensitive else ""))
        # The handoff writes the note that ship reads and the commit that waiting tickets build on:
        # a failed agent gets a second try, and two failures leave nothing to ship or build on.
        retried = (self.run.dir / f"{t['id']}.handoff2.json").is_file()  # a resume reuses the retry's answer
        h = (None if retried else self.call(t, "handoff", "handoff", prompt, "handoff")) or self.call(t, "handoff2", "handoff", prompt, "handoff")
        if not h and res["status"] == "ready":
            res.update(status="needs-human", why=f"the handoff step failed twice; `supersprint.py run --resume {self.run.id}` "
                                                 "tries only the handoff again")
        if res["status"] == "ready" and self.commits:
            res["commit"], error = commit_ticket(t["worktree"], ((h or {}).get("commitMessage") or "").strip() or t["name"], t["base"])
            if error:
                res.update(status="needs-human", why=f"the handoff commit failed: {error}")
        self.write_handoff(t, res, h, sensitive, (review or {}).get("outOfPlan"))
        return h or {}

    def write_handoff(self, t: dict, res: dict, h: dict | None, sensitive: list[str] | None = None,
                      out_of_plan: list[str] | None = None) -> None:
        write_handoff_file(Path(self.p["dir"]), self.run.id, t, res, h, sensitive, out_of_plan)

    def chain(self, t: dict, plan: dict) -> dict:
        try:
            if self.halted(t["id"]):
                raise TicketStopped()
            res = self.build(t, plan)
        except TicketStopped:
            self.mark_stopped(t)
            return {"t": t, "status": "stopped", "why": self.stop_why(t["id"]),
                    "rounds": self.ticket_state(t).get("rounds") or 0, "handoff": {}}
        except Exception as e:  # noqa: BLE001
            self.run.log(f"{t['ref']} build crashed: {e}")
            res = {"status": "needs-human", "why": f"build crashed: {e}", "rounds": 0}
        return self.finish(t, plan, res)

    def finish(self, t: dict, plan: dict, res: dict) -> dict:
        """The handoff (note and commit), then the ticket is done in run.json."""
        h = self.handoff(t, plan, res)
        self.run.update(ticket=(t["id"], {"stage": "done", "status": res["status"], "why": res["why"],
                                          **({"commit": res.get("commit") or ""} if self.commits else {})}))
        self.run.log(f"{t['ref']} {res['status']}{': ' + res['why'] if res['why'] else ''}")
        return {"t": t, **res, "handoff": h}

    # --- stacking: a waiting ticket moves onto the finished ones it waits on -------

    def restack(self, t: dict, on: set, order: list[str], n: int) -> tuple[dict, dict | None, str]:
        """Move waiting ticket `t` onto the finished tickets `on` and plan it there:
        (ticket, plan, why it needs a human). `n` counts the ticket's moves in this run. The stack
        step leaves alone a ticket that a stopped run already moved, so a resume is safe."""
        by = {x["id"]: x for x in self.run.tickets}
        onto = max(on, key=order.index)  # the one that finished last
        needs = sorted(on - {onto})
        moved: dict = {}
        for _ in range(RESOLVE_ROUNDS):
            try:
                moved = self.stack(t["id"], onto, needs) or {}
            except Exception as e:  # noqa: BLE001
                moved = {"ok": False, "reason": str(e)}
            ask = moved.get("resolve")
            if not ask:
                break
            # Blockers on separate branches go in a line first; a conflict or a failing check
            # there gets a resolve agent, then the stack step carries on from where it stopped.
            x = by[ask["id"]]
            k = self.ticket_state(x).get("resolves", 0) + 1  # a new label each time: a resume never reuses an old answer
            self.run.update(ticket=(x["id"], {"resolves": k}))
            self.run.log(f"{x['ref']}: {ask['why']}; a resolve agent combines them for {t['ref']}")
            try:
                self.call(x, f"resolve{k}", "fix", ask["prompt"], "build")
            except TicketStopped:
                self.mark_stopped(x)
                if self.halted(t["id"]):
                    raise  # the ticket being moved was stopped too
                return t, None, f"{x['ref']} was stopped"
            self.run.update(ticket=(x["id"], {"stage": "done"}))
        if not moved.get("ok"):
            why = moved.get("reason") or (f"{moved['resolve']['ref']} still {moved['resolve']['why']}" if moved.get("resolve")
                                          else "the stack step failed")
            return t, None, f"cannot build on {by[onto]['ref']}: {why}"
        t = next((x for x in self.run.tickets if x["id"] == t["id"]), t)
        t["base"] = moved["base"]
        self.run.log(f"{t['ref']}: moved onto {by[onto]['ref']} ({t['base']}); planning it on the new code")
        plan = self.plan(t, f"plan{n + 1}")  # a new label per move: any earlier plan was made on another base
        if not plan or not plan["feasible"]:
            return t, None, (plan.get("question") or plan["summary"]) if plan else "the planner failed"
        return t, plan, ""

    # --- the run --------------------------------------------------------------

    def execute(self) -> dict:
        """Run the loop with a heartbeat. run.json records this process as the runner, so a resume
        from a new process starts a fresh heartbeat under its own pid.

        A stop request (stop.json, nudged by SIGUSR1) ends the named agents and, for the whole
        run, returns without a finish time so `run --resume` can carry on."""
        self._stop_run = False
        self._stop_ids = set()
        prev = arm_stop_signal()
        try:
            # `only` is saved, so a resume of this run after a stop runs the same tickets
            self.run.update(started=now(), finished=None, pid=os.getpid(), only=sorted(self.only) if self.only else None)
            with Heartbeat(self.run.dir, self.run.heartbeat_seconds), SnapshotWriter(self.run), StopWatch(self):
                return self._execute()
        finally:
            if prev is not None:
                signal.signal(signal.SIGUSR1, prev)
                _STOP_WAKE.clear()

    def asked_label(self, t: dict, why: str) -> str | None:
        """The label of the plan whose question `why` is, when the ticket's latest plan asked it."""
        label, plan = self._planned.get(t["id"], ("", None))
        if plan and plan.get("feasible") is False and (plan.get("question") or plan.get("summary")) == why:
            return label
        return None

    def answered_base(self, t: dict) -> str:
        """The label a first plan of this run takes: `plan`, or once answered, the base of the plan the
        last answer replied to (`plan2` for a ticket that asked after it moved), so a ticket run alone
        (`only`) plans where it asked."""
        answers = read_answers(self.run.dir, t["id"])
        m = PLAN_LABEL.fullmatch(str(answers[-1].get("plan") or "")) if answers else None
        return f"plan{m.group(1)}" if m else "plan"

    def answered_waiting(self) -> list[tuple[str, str]]:
        """(id, the label of the plan that asked) of the run's tickets that wait on a planner's question
        a person has answered since. Read from the run folder, so it finds a ticket this process did
        not plan as well (a finished run's other question, answered while one ticket runs `only`)."""
        ids = {t["id"] for t in self.run.tickets}
        waiting = [path.name[:-len(".answers.json")] for path in self.run.dir.glob("*.answers.json")]
        waiting = [tid for tid in waiting if tid in ids]
        if not waiting:
            return []
        state = self.run.state()
        out = []
        for tid in sorted(waiting):
            q = open_question(self.run.dir, tid, state)
            if q and q["answer"]:
                out.append((tid, q["plan"]))
        return out

    def _execute(self) -> dict:
        tickets = [t for t in self.run.tickets if self.only is None or t["id"] in self.only]
        self.run.log(f"run {self.run.id}: {len(tickets)} ticket(s), tools " +
                     ", ".join(f"{s}={self.run.tool(s)}" for s in STAGES))

        refs = {t["id"]: t["ref"] for t in tickets}
        # A ticket that waits for others of this run is planned once, after it is moved onto their
        # code: a plan made before that code exists is thrown away, and a false "infeasible" would stop it.
        blockers_of = lambda t: {i for i in t.get("waitFor") or [] if i in refs} if self.stacking else set()  # noqa: E731
        def one_plan(t: dict):
            if blockers_of(t):
                return None  # planned later, once it has been moved onto the tickets it waits for
            try:
                return self.plan(t, self.answered_base(t))
            except TicketStopped:
                self.mark_stopped(t)
                return STOPPED

        with ThreadPoolExecutor(self.parallel) as pool:
            plans = list(pool.map(one_plan, tickets))

        batch, deferred, needs_human, taken = [], [], [], {}
        later = []  # {t, plan, on}: tickets that wait for others of this run (when it stacks)
        exclusive = self.p.get("exclusive") or []
        names = lambda ids: ", ".join(refs.get(i, f"#{i}") for i in sorted(ids))  # noqa: E731
        place = lambda claim: claim.split(":", 1)[1]  # noqa: E731

        def defer(t: dict, reason: str) -> None:
            deferred.append({"id": t["id"], "ref": t["ref"], "reason": reason})
            self.run.update(ticket=(t["id"], {"stage": "done", "status": "deferred", "why": reason}))

        def human(t: dict, question: str) -> None:
            needs_human.append({"id": t["id"], "ref": t["ref"], "name": t["name"], "question": question})
            asked = self.asked_label(t, question)  # a planner's question, which `answer` can reply to
            self.run.update(ticket=(t["id"], {"stage": "done", "status": "needs-human", "why": question, "asked": asked}))

        def hold(t: dict, plan: dict, on: set) -> None:
            later.append({"t": t, "plan": plan, "on": on})
            why = f"waits for {names(on) if on else 'a free slot'}"
            self.run.update(ticket=(t["id"], {"stage": "waiting", "why": why}))
            self.run.log(f"{t['ref']}: {why}")

        for t, plan in zip(tickets, plans):
            if plan is STOPPED:
                continue
            if blockers_of(t):
                hold(t, None, blockers_of(t))  # restack plans it
                continue
            if not plan:
                defer(t, "planner failed; run it again")
                continue
            if not plan["feasible"]:
                human(t, plan.get("question") or plan["summary"])
                continue
            mine = claims(plan, exclusive)
            clashes = [c for c in sorted(mine) if c in taken]
            if clashes and self.stacking:
                hold(t, plan, {taken[c]["id"] for c in clashes})
            elif clashes:
                defer(t, f"overlaps {taken[clashes[0]]['ref']} on {place(clashes[0])}")
            elif len(batch) >= self.parallel and self.stacking:
                hold(t, plan, set())
            elif len(batch) >= self.parallel:
                defer(t, f"over maxParallel ({self.parallel})")
            else:
                for c in mine:
                    taken[c] = t
                batch.append((t, plan))
        self.run.log("batch: " + (", ".join(t["ref"] for t, _ in batch) or "none"))
        if deferred:
            self.run.log("deferred: " + "; ".join(f"{d['ref']} ({d['reason']})" for d in deferred))
        if needs_human:
            self.run.log("needs a human: " + ", ".join(n["ref"] for n in needs_human))

        if self.run_halted():
            return self.abort()

        if self.run.plan_only:
            for t in [t for t, _ in batch] + [w["t"] for w in later]:
                if self.ticket_state(t).get("status") == "stopped":
                    continue
                self.run.update(ticket=(t["id"], {"stage": "planned", "status": "planned"}))
            summary = {"stoppedAfter": "plan", "plans": [{"id": t["id"], "ref": t["ref"], **plan} for t, plan in batch],
                       "waiting": [{"id": w["t"]["id"], "ref": w["t"]["ref"], "waitsFor": sorted(w["on"])} for w in later],
                       "deferred": deferred, "needsHuman": needs_human}
            summary = self.merged(summary)
            self.run.update(summary=summary, finished=now(), only=None)
            self.run.log(f"run {self.run.id} finished")
            return summary

        # Tickets run with no barrier between them. Each time one finishes, the tickets that waited
        # for it wake: moved onto its commit, planned on the new code, and started unless they
        # now overlap another running ticket.
        results = {n["id"]: {"status": "needs-human"} for n in needs_human}  # id -> the finished ticket's result
        results.update({d["id"]: {"status": "deferred"} for d in deferred})
        order: list[str] = []        # ids in the order they finished
        holding: dict = {}           # claim -> the running ticket that holds it
        running: dict = {}           # future -> (ticket, its claims, "chain" or "replan")
        stacks: dict = {}            # id -> how many times it was moved onto other tickets

        with ThreadPoolExecutor(self.parallel) as pool:
            def stopped_result(t: dict) -> None:
                self.mark_stopped(t)
                results[t["id"]] = {"t": t, "status": "stopped", "why": self.stop_why(t["id"]), "rounds": 0, "handoff": {}}
                order.append(t["id"])

            def start(t: dict, plan: dict) -> None:
                if self.halted(t["id"]):
                    stopped_result(t)
                    return
                mine = claims(plan, exclusive)
                for c in mine:
                    holding[c] = t
                running[pool.submit(self.chain, t, plan)] = (t, mine, "chain")

            def replan(t: dict, base: str):
                try:
                    return self.plan(t, base)
                except TicketStopped:
                    return STOPPED

            def pick_up(tid: str, asked: str) -> None:
                """A person answered this ticket's planner: plan it again with the answer, in this process."""
                base = PLAN_LABEL.fullmatch(asked)
                t = next(x for x in self.run.tickets if x["id"] == tid)  # as moved, when it was stacked
                busy = {w["t"]["id"] for w in later} | {v[0]["id"] for v in running.values()}
                if self.halted(tid) or tid in busy:
                    return  # it waits or runs here already (run.json still says what an earlier process saw)
                if tid not in refs:  # a ticket of the run this process left alone (`only`): it runs here now
                    tickets.append(t)
                    refs[tid] = t["ref"]
                    self.only.add(tid)
                    self.run.update(only=sorted(self.only))
                needs_human[:] = [n for n in needs_human if n["id"] != tid]
                results.pop(tid, None)
                self.run.update(ticket=(tid, {"status": "", "stage": "queued", "why": "", "asked": None}))
                self.run.log(f"{t['ref']}: answered; planning it again")
                running[pool.submit(replan, t, f"plan{base.group(1)}")] = (t, set(), "replan")

            def planned(t: dict, plan) -> None:
                """A plan made after an answer goes the way a first plan goes."""
                if plan is STOPPED:
                    stopped_result(t)
                elif not plan:
                    results[t["id"]] = {"status": "deferred"}
                    defer(t, "planner failed; run it again")
                elif not plan["feasible"]:
                    results[t["id"]] = {"status": "needs-human"}
                    human(t, plan.get("question") or plan["summary"])
                else:
                    hold(t, plan, set())

            def wake() -> None:
                if self.run_halted():
                    return
                for w in list(later):
                    if self.halted(w["t"]["id"]):
                        later.remove(w)
                        stopped_result(w["t"])
                        continue
                    if len(running) >= self.parallel:
                        break
                    if not all(i in results for i in w["on"]):
                        continue
                    later.remove(w)
                    t, plan = w["t"], w["plan"]
                    failed = {i for i in w["on"] if results[i]["status"] != "ready"}
                    if failed:
                        results[t["id"]] = {"status": "deferred"}
                        defer(t, f"waits on {names(failed)}, which did not finish ready")
                        continue
                    if w["on"]:
                        n = stacks[t["id"]] = stacks.get(t["id"], 0) + 1
                        try:
                            t, plan, why = self.restack(t, w["on"], order, n)
                        except TicketStopped:
                            stopped_result(w["t"])
                            continue
                        if why:
                            results[t["id"]] = {"status": "needs-human"}
                            human(t, why)
                            continue
                    clashes = [c for c in sorted(claims(plan, exclusive)) if c in holding]
                    if clashes:
                        on = {holding[c]["id"] for c in clashes}
                        self.run.log(f"{t['ref']}: overlaps {names(on)} on {place(clashes[0])}")
                        hold(t, plan, on)
                        continue
                    start(t, plan)

            for t, plan in batch:
                start(t, plan)
            wake()
            while True:
                if not self.run_halted():
                    for tid, asked in self.answered_waiting():
                        pick_up(tid, asked)
                if not running:
                    break  # nothing runs and no answer waits: the run is over
                for f in wait(running, timeout=ANSWER_POLL_SECONDS, return_when=FIRST_COMPLETED)[0]:
                    t, mine, kind = running.pop(f)
                    if kind == "replan":
                        try:
                            plan = f.result()
                        except Exception as e:  # noqa: BLE001
                            self.run.log(f"{t['ref']} plan crashed: {e}")
                            plan = None
                        planned(t, plan)
                        continue
                    try:
                        r = f.result()
                    except TicketStopped:
                        r = {"t": t, "status": "stopped", "why": self.stop_why(t["id"]), "rounds": 0, "handoff": {}}
                        self.mark_stopped(t)
                    except Exception as e:  # noqa: BLE001 - one crashed ticket must not stop the others
                        r = {"t": t, "status": "needs-human", "why": f"crashed: {e}", "rounds": 0, "handoff": {}}
                        self.run.update(ticket=(t["id"], {"stage": "done", "status": r["status"], "why": r["why"]}))
                        self.run.log(f"{t['ref']} crashed: {e}")
                    results[t["id"]] = r
                    order.append(t["id"])
                    for c in mine:
                        if holding.get(c) is t:
                            del holding[c]
                wake()
        if self.run_halted():
            for w in later:
                self.mark_stopped(w["t"])
            return self.abort()
        for w in later:
            defer(w["t"], f"waits on {names(w['on'])}, which did not finish")

        position = {t["id"]: i for i, t in enumerate(tickets)}
        base = {t["id"]: t["base"] for t in self.run.tickets}  # a finished ticket may have been put on another since
        done = sorted((r for r in results.values() if "t" in r), key=lambda r: position[r["t"]["id"]])
        stopped = [{"id": r["t"]["id"], "ref": r["t"]["ref"], "reason": r.get("why") or ""} for r in done if r["status"] == "stopped"]
        seen = {item["id"] for item in stopped}
        for t in tickets:  # stopped during planning, before it had a result
            if t["id"] in seen:
                continue
            st = self.ticket_state(t)
            if st.get("status") == "stopped":
                stopped.append({"id": t["id"], "ref": t["ref"], "reason": st.get("why") or ""})
        summary = {
            "ready": [{"id": r["t"]["id"], "ref": r["t"]["ref"], "name": r["t"]["name"], "branch": r["t"]["branch"],
                       "base": base.get(r["t"]["id"], r["t"]["base"]),
                       "rounds": r["rounds"], "risk": "high" if (r.get("review") or {}).get("sensitive") else "normal",
                       "preExisting": len(r.get("preExisting") or []),
                       **{k: r["handoff"].get(k) for k in ("commitMessage", "prTitle", "prChanges")}}
                      for r in done if r["status"] == "ready"],
            "needsHuman": needs_human + [{"id": r["t"]["id"], "ref": r["t"]["ref"], "name": r["t"]["name"], "question": r["why"]}
                                         for r in done if r["status"] not in ("ready", "stopped")],
            "deferred": deferred,
            "stopped": stopped,
        }
        summary = self.merged(summary)
        self.run.update(summary=summary, finished=now(), only=None)
        self.run.log(f"run {self.run.id} finished")
        return summary

    def merged(self, summary: dict) -> dict:
        """The run's summary: this one, or with `only`, the saved one with those tickets' entries
        replaced by this run's."""
        if self.only is None:
            return summary
        old = self.run.state().get("summary") or {}
        out = dict(old)
        for key, value in summary.items():
            if isinstance(value, list) and isinstance(old.get(key), list):
                out[key] = [x for x in old[key] if not (isinstance(x, dict) and x.get("id") in self.only)] + value
            else:
                out[key] = value
        return out


def run_state(state: dict) -> str:
    """The header's word for the run: its liveness when status added it."""
    if state.get("finished"):
        return "finished " + state["finished"]
    live = state.get("liveness")
    if live == "stopped":
        return f"stopped; resume with `supersprint.py run --resume {state.get('id')} --detach`"
    if live == "quiet":
        return f"quiet: no change for {state['quietMinutes']} min" if state.get("quietMinutes") else "quiet"
    return "running"


def status_text(state: dict) -> str:
    """A short human report of a run, finished or not."""
    out = [f"Run {state.get('id')} ({run_state(state)}; started {state.get('started') or state.get('created')})"]
    for tid, t in (state.get("tickets") or {}).items():
        extra = (f", {t['rounds']} fix round(s)" if t.get("rounds") else "") + (", HIGH RISK" if t.get("risk") == "high" else "")
        out.append(f"- {t.get('ref', tid)} {t.get('name', '')}: {t.get('status') or t.get('stage')}{extra}"
                   + (f" ({t['why']})" if t.get("why") else ""))
    s = state.get("summary")
    if s and "ready" in s:
        out += ["", "Ready to ship: " + (", ".join(r["ref"] for r in s["ready"]) or "none")]
    return "\n".join(out)
