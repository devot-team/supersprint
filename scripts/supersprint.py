#!/usr/bin/env python3
"""supersprint CLI: project brief, ticket selection, worktrees, handoffs and board moves.

The skills call it for everything: setup, the brief, the sprint loop (`run`, in `runner.py`),
its status, and the pull request stacks the ship skill builds (`stack`, in `stacking.py`).

A project's state lives in a supersprint directory holding `config.json`, found from the
current directory in this order:

1. `.supersprint/` in the current directory or any parent (a bare repo whose worktrees are
   sibling folders, like `<root>/.git` + `<root>/main` + `<root>/812`);
2. `supersprint/` inside the repository's shared git directory (`<clone>/.git/supersprint`),
   which every worktree of the clone resolves to and which git never shows as untracked.

Before 0.12.0 the plugin was called agent-loop, and so was this folder (`.agent-loop/`,
`.git/agent-loop`). A project that still has one keeps using it: see `state_dir`.

Trackers: Trello, GitHub Projects and Jira. Credentials come from the environment or from
`gh auth`, never from a file:

    Trello  TRELLO_KEY, TRELLO_TOKEN
    Jira    JIRA_EMAIL, JIRA_API_TOKEN
    GitHub  `gh auth login` with the `project` scope (`gh auth refresh -s project`)

Commands:

    detect [--tracker-url URL]      what the repo looks like, and a suggested config (JSON)
    init [--config FILE] [--store root|git] [--root DIR]
                                    install a config (default: the template) and scaffold the rest
    doctor                          check config, credentials, tracker columns, repo and checks
    statuses [--config FILE]        the tracker's column names
    show-config                     the resolved config plus root and dir (JSON)
    brief [--hook] [--json]         the project brief (--hook: SessionStart JSON, silent outside a project)
    tickets [ID ...] [--all]        ticket objects as JSON (default: the ready ones)
    tickets --board                 every card on the tracker, with its column (the board's input)
    prepare ID [ID ...] [--force]   internal, for debugging: create or reuse each ticket's worktree
                                    and run setup (--force: also for blocked tickets)
    run [ID ...] [--plan] [--force] [--detach] [--resume RUN [--build] [--only ID]]
                                    the loop over the ids (default: every ready ticket); --plan stops
                                    after planning (--resume RUN --build carries on with those plans);
                                    --only runs those tickets of the run again and leaves the rest;
                                    --detach runs it in the background and starts the dashboard
                                    (`serve`) when none is running (config `dashboard.autostart`)
    answer RUN TICKET [--] TEXT     answer the planner's question a ticket waits on; the ticket is
                                    planned again with it (a live run picks it up, a stopped one resumes,
                                    a finished one runs that ticket again)
    answer JOB [--] TEXT            answer a plan job's question; the job plans again with it
    stop [RUN] [--ticket ID]        stop a run, or one ticket's chain. The runner ends those agents
                                    and the run stays resumable (`run --resume`)
    status [RUN] [--json]           where a run is (default: the latest)
    factory [--json]                the board, past runs and the ship list as JSON
    board [--json]                  the board-1 data for the dashboard
    serve [--port N] [--no-open] [--detach] [--stop]
                                    the live dashboard in the browser, served from this machine only;
                                    a second serve opens the one running; --stop ends it
    tui                             the same live screens in the terminal (needs Textual: run it with
                                    `uv run --with textual`)
    findings [--runs N] [--json]    review findings that recur across recent runs, to fix at the source
    ingest PATH ... [--kind K] [--title T] [--date D] [--id ID]
                                    copy a file or folder into the project knowledge, with text versions
    knowledge [--json]              the knowledge index
    annotate ID [--summary S] [--use U] [--title T] [--kind K] [--date D] [--status new|distilled]
    handoffs [--status S]           internal, for debugging: handoff notes as JSON
    mark ID STATUS [--pr URL]       set a handoff's status: ready (after the user fixed a ticket that
                                    needed them, so ship takes it), needs-human, shipped
    stack plan|build [IDS] [--squash]  internal, for the ship skill: the PR stacks of the ready tickets
    ship [ID ...] [--squash] [--detach]
                                    build the PR stacks of the ready tickets as a ship job, check
                                    nothing moved, run the push and PR commands, then mark the
                                    tickets shipped and move them to review
    ship [ID ...] [--squash] --hold only build: the job waits with the exact push and PR commands
    ship --publish JOB [--detach]   publish a held job
    move ID COLUMN_KEY              move a ticket to a configured column (ready, doing, review, backlog) or a named one
    plan [--detach] -- BRIEF        a plan job: a planner drafts tickets for the brief in runs/plan-<time>;
                                    its question is answered with `answer JOB -- TEXT`
    draft JOB ID accept|drop|edit [--title=T] [--desc=D] [--label=L]...
                                    decide on a finished plan job's draft
    draft JOB --add                 add the accepted drafts to the tracker's backlog (a draft that
                                    rewrites a backlog ticket changes it in place)
    create --title=T [--desc=D] [--label L]... [--blocker ID]...
                                    add a ticket to the tracker's backlog column; prints {id, ref, column}
                                    as one JSON line (the file tracker only, for now)
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import os
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
import knowledge  # noqa: E402
NET_TIMEOUT = 15

DEFAULT_CONFIG = {
    "name": "",
    "repo": "",
    "base": "origin/main",
    "mainWorktree": ".",
    "worktreePath": "{root}/../{repo}-worktrees/{id}",
    "branch": "{type}/{slug}",
    "typeByLabel": {"bug": "fix", "chore": "chore"},
    "defaultType": "feat",
    "setup": [],
    "checks": [],
    "exclusive": [],
    "contextFiles": [],
    "maxParallel": 10,
    "maxFixRounds": 2,
    "agents": {"default": "claude", "plan": None, "implement": None, "review": None, "fix": None, "handoff": None},
    "agentModels": {},
    "agentArgs": {},
    "agentTimeoutMinutes": 30,
    "review": {"lenses": ["spec", "correctness", "standards"], "verify": True, "votes": 3, "file": "REVIEW.md",
               "scopeIgnore": ["*.lock", "package-lock.json", "pnpm-lock.yaml", "poetry.lock", "uv.lock"]},
    "sensitivePaths": [],
    "commitAtHandoff": True,
    "tracker": {
        "type": "trello",
        "columns": {"ready": "Sprint Backlog", "doing": "In Progress", "review": "Code Review"},
        "show": ["Sprint Backlog", "In Progress", "Code Review"],
        "done": ["Done"],
        "blockerSection": "Blockers",
    },
    "pr": {
        "template": ".github/PULL_REQUEST_TEMPLATE.md",
        "ticketLine": "#### Ticket [{ref}]({url})",
        "draft": False,
        "stack": "chains",
        "ghStack": True,
    },
}


# --- config and project -----------------------------------------------------------

def merged(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in over.items():
        out[k] = merged(base[k], v) if isinstance(v, dict) and isinstance(base.get(k), dict) else v
    return out


def normalize(cfg: dict) -> dict:
    """Accept the 0.1 config shape (top-level `trello`, `prDraft`)."""
    cfg = dict(cfg)
    if "trello" in cfg and "tracker" not in cfg:
        t = cfg.pop("trello")
        cfg["tracker"] = {"type": "trello", "board": t.get("board", ""), "columns": t.get("lists", {}),
                          **{k: t[k] for k in ("show", "done") if k in t}}
        cfg.setdefault("worktreePath", "{root}/{id}")
        cfg.setdefault("mainWorktree", "main")
    if "prDraft" in cfg:
        cfg.setdefault("pr", {})["draft"] = cfg.pop("prDraft")
    return merged(DEFAULT_CONFIG, cfg)


@dataclass
class Project:
    root: Path
    dir: Path
    config: dict

    @property
    def repo_name(self) -> str:
        return (self.config["repo"].rsplit("/", 1)[-1] if self.config["repo"] else "") or self.root.name

    @property
    def main(self) -> Path:
        return (self.root / self.config["mainWorktree"]).resolve()

    def worktree(self, ticket_id: str) -> Path:
        path = self.config["worktreePath"].format(root=self.root, id=ticket_id, repo=self.repo_name)
        return Path(os.path.normpath(path))


def git_common_dir(start: Path) -> Path | None:
    out = subprocess.run(["git", "-C", str(start), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                         capture_output=True, text=True)
    return Path(out.stdout.strip()) if out.returncode == 0 and out.stdout.strip() else None


def main_worktree(start: Path) -> Path | None:
    """The checkout a ticket worktree was cut from: a git-excluded `.supersprint/` lives only there."""
    out = subprocess.run(["git", "-C", str(start), "worktree", "list", "--porcelain"],
                         capture_output=True, text=True)
    if out.returncode != 0:
        return None
    for entry in out.stdout.split("\n\n"):
        lines = entry.splitlines()
        if lines and lines[0].startswith("worktree ") and "bare" not in lines[1:]:
            return Path(lines[0].removeprefix("worktree "))
    return None


STATE_NAMES = ("supersprint", "agent-loop")  # newest first; agent-loop is the plugin's name before 0.12.0


def state_dir(parent: Path, hidden: bool) -> Path | None:
    """The state folder with a `config.json` right under `parent`, or None.

    `hidden` picks `.supersprint/` (a project root) over `supersprint/` (a git directory). A folder
    under the old agent-loop name counts too, so projects set up before the rename keep their state.
    """
    for name in STATE_NAMES:
        d = parent / (f".{name}" if hidden else name)
        if (d / "config.json").is_file():
            return d
    return None


def find_project(start: Path | None = None, config_file: Path | None = None) -> Project | None:
    here = (start or Path.cwd()).resolve()
    if config_file:
        common = git_common_dir(here)
        root = common.parent if common else here
        return Project(root, config_file.resolve().parent, normalize(json.loads(config_file.read_text())))
    def load(root: Path, d: Path) -> Project:
        return Project(root, d, normalize(json.loads((d / "config.json").read_text())))

    for d in (here, *here.parents):
        if found := state_dir(d, hidden=True):
            return load(d, found)
    main = main_worktree(here) if here.exists() else None
    if main and (found := state_dir(main, hidden=True)):
        return load(main, found)
    common = git_common_dir(here) if here.exists() else None
    if common and (found := state_dir(common, hidden=False)):
        return load(common.parent, found)
    return None


def require_project(config_file: str | None = None) -> Project:
    p = find_project(config_file=Path(config_file) if config_file else None)
    if not p:
        raise SystemExit("No supersprint config for this directory; run /supersprint:setup (or `supersprint.py init`).")
    return p


# --- outside world (patched in tests) -------------------------------------------

def http_json(method: str, url: str, headers: dict | None = None, data: bytes | None = None):
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=NET_TIMEOUT) as r:
            body = r.read()
            return json.loads(body) if body else None
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code} on {method} {url.split('?')[0]}: {e.read().decode()[:200]}") from e


def gh(*args: str) -> str:
    out = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=60)
    if out.returncode:
        raise RuntimeError(f"gh {' '.join(args[:3])}: {out.stderr.strip()[:300]}")
    return out.stdout


def gh_json(*args: str):
    return json.loads(gh(*args) or "null")


def git(root: Path, *args: str, check: bool = True) -> str:
    out = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
    if check and out.returncode:
        raise RuntimeError(f"git {' '.join(args)}: {out.stderr.strip()}")
    return out.stdout


# --- trackers ---------------------------------------------------------------

@dataclass
class Board:
    """Tickets normalized across trackers: {id, name, url, status, labels, desc, blockers}."""

    cards: list[dict] = field(default_factory=list)
    resolved: set[str] = field(default_factory=set)      # known done/closed/archived, on the board or not
    open_elsewhere: set[str] = field(default_factory=set)  # known open but not on the board


def text_blockers(desc: str, section: str | None) -> list[str]:
    found: list[str] = []
    if section:
        m = re.search(rf"#+\s*{re.escape(section)}\s*\n(.*?)(?=\n#+\s|\Z)", desc or "", re.S | re.I)
        if m:
            found += re.findall(r"#(\d+)", m.group(1))
    for m in re.finditer(r"(?:blocked by|depends on)\s*:?\s*((?:#\d+(?:\s*,\s*|\s+and\s+|\s*))+)", desc or "", re.I):
        found += re.findall(r"#(\d+)", m.group(1))
    return list(dict.fromkeys(found))


class Tracker:
    kind = ""
    id_pattern = r"\d+"

    def __init__(self, cfg: dict, repo: str, state_dir: Path | None = None):
        self.cfg, self.repo, self.state_dir = cfg, repo, state_dir

    def ref(self, ticket_id: str) -> str:
        return f"#{ticket_id}" if ticket_id.isdigit() else ticket_id

    def norm_id(self, raw: str) -> str:
        return raw.lstrip("#").upper()

    def missing_creds(self) -> str | None:
        return None

    def fetch(self) -> Board:
        raise NotImplementedError

    def columns(self) -> list[str]:
        raise NotImplementedError

    def move(self, ticket_id: str, column: str) -> str:
        raise NotImplementedError

    def cannot_create(self) -> str | None:
        """Why this tracker can't add a ticket (`create`), or None when it can."""
        return f"The {self.label} tracker can't add tickets from the board yet."

    def create(self, title: str, desc: str, labels: list[str], blockers: list[str], column: str) -> dict:
        """Add a ticket to `column`: {id, ref, url}. `blockers` are ticket ids it waits on."""
        raise NotImplementedError

    def rewrite(self, ticket_id: str, title: str, desc: str, labels: list[str], blockers: list[str]) -> dict:
        """Replace a ticket's title, text, labels and blockers in place (a draft that rewrites a backlog
        ticket): {id, ref, url}. Only a tracker that can `create` can."""
        raise NotImplementedError

    @property
    def label(self) -> str:
        return {"trello": "Trello", "github": "GitHub", "jira": "Jira"}.get(self.kind, self.kind)


class TrelloTracker(Tracker):
    kind = "trello"
    BASE = "https://api.trello.com/1"

    def missing_creds(self):
        if not (os.environ.get("TRELLO_KEY") and os.environ.get("TRELLO_TOKEN")):
            return "export TRELLO_KEY and TRELLO_TOKEN before starting the session"
        return None

    def api(self, method: str, path: str, **params):
        """`path` must NOT carry a query string: params are encoded here, once."""
        params.update(key=os.environ["TRELLO_KEY"], token=os.environ["TRELLO_TOKEN"])
        qs = urllib.parse.urlencode(params)
        if method == "GET":
            return http_json("GET", f"{self.BASE}/{path}?{qs}")
        return http_json(method, f"{self.BASE}/{path}", data=qs.encode())

    def columns(self):
        return [x["name"] for x in self.api("GET", f"boards/{self.cfg['board']}/lists", fields="name")]

    def fetch(self):
        b = self.cfg["board"]
        names = {x["id"]: x["name"] for x in self.api("GET", f"boards/{b}/lists", fields="name")}
        raw = self.api("GET", f"boards/{b}/cards", fields="name,idShort,idList,desc,labels,url", limit=1000)
        closed = self.api("GET", f"boards/{b}/cards/closed", fields="idShort", limit=1000)
        cards = [{
            "id": str(c["idShort"]), "name": c["name"], "url": c.get("url", ""),
            "status": names.get(c["idList"], "?"), "desc": c.get("desc", ""),
            "labels": [lab["name"] for lab in c.get("labels", []) if lab.get("name")],
            "blockers": text_blockers(c.get("desc", ""), self.cfg.get("blockerSection")),
        } for c in raw]
        return Board(cards, {str(c["idShort"]) for c in closed})

    def move(self, ticket_id, column):
        b = self.cfg["board"]
        lists = {x["name"]: x["id"] for x in self.api("GET", f"boards/{b}/lists", fields="name")}
        if column not in lists:
            raise RuntimeError(f"No list named {column!r} on the board")
        card = self.api("GET", f"boards/{b}/cards/{ticket_id}", fields="id,name")
        self.api("PUT", f"cards/{card['id']}", idList=lists[column])
        return card["name"]


class GitHubTracker(Tracker):
    """A GitHub Projects (v2) board whose single-select Status field is the column."""

    kind = "github"

    @property
    def status_field(self) -> str:
        return self.cfg.get("statusField") or "Status"

    def project_args(self) -> list[str]:
        return [str(self.cfg["project"]), "--owner", self.cfg["owner"]]

    def columns(self):
        fields = gh_json("project", "field-list", *self.project_args(), "--format", "json", "--limit", "100")
        for f in fields.get("fields", []):
            if f.get("name") == self.status_field:
                return [o["name"] for o in f.get("options", [])]
        raise RuntimeError(f"The project has no field named {self.status_field!r}")

    def fetch(self):
        data = gh_json("project", "item-list", *self.project_args(), "--format", "json", "--limit", "1000")
        key = self.status_field.lower()
        cards = []
        for item in data.get("items", []):
            c = item.get("content") or {}
            repo = c.get("repository") or ""
            if c.get("type") != "Issue" or (self.repo and not repo.endswith(self.repo)):
                continue
            body = c.get("body") or ""
            labels = item.get("labels") or c.get("labels") or []
            cards.append({
                "id": str(c["number"]), "name": c.get("title") or item.get("title", ""), "url": c.get("url", ""),
                "status": item.get(key) or "No status", "desc": body,
                "labels": [lab["name"] if isinstance(lab, dict) else lab for lab in labels],
                "blockers": text_blockers(body, self.cfg.get("blockerSection")),
            })
        board = Board(cards)
        if self.repo:
            closed = gh_json("issue", "list", "-R", self.repo, "--state", "closed", "--limit", "1000", "--json", "number")
            board.resolved = {str(i["number"]) for i in closed}
            on_board = {c["id"] for c in cards}
            opened = gh_json("issue", "list", "-R", self.repo, "--state", "open", "--limit", "1000", "--json", "number")
            board.open_elsewhere = {str(i["number"]) for i in opened} - on_board
            ready = self.cfg["columns"].get("ready")
            for c in cards:
                if c["status"] != ready:
                    continue
                try:  # native "blocked by" dependencies, where the repo has them
                    deps = gh_json("api", f"repos/{self.repo}/issues/{c['id']}/dependencies/blocked_by")
                    for dep in deps:
                        n = str(dep["number"])
                        if n not in c["blockers"]:
                            c["blockers"].append(n)
                        if n not in on_board:
                            (board.resolved if dep.get("state") == "closed" else board.open_elsewhere).add(n)
                except (RuntimeError, TypeError, KeyError):
                    pass
        return board

    def move(self, ticket_id, column):
        url = f"https://github.com/{self.repo}/issues/{ticket_id}"
        gh("project", "item-edit", *self.project_args(), "--url", url, "--field", self.status_field, "--value", column)
        return url


def adf_text(node) -> str:
    """Flatten Atlassian Document Format to markdown-ish text: paragraphs, headings, list items."""
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return "".join(adf_text(n) for n in node)
    t, kids = node.get("type"), adf_text(node.get("content", []))
    if t == "text":
        return node.get("text", "")
    if t == "heading":
        return "#" * node.get("attrs", {}).get("level", 3) + " " + kids + "\n\n"
    if t == "paragraph":
        return kids + "\n\n"
    if t == "listItem":
        return "- " + kids.strip() + "\n"
    if t in ("bulletList", "orderedList"):
        return kids + "\n"
    if t == "hardBreak":
        return "\n"
    if t == "inlineCard":
        return node.get("attrs", {}).get("url", "")
    return kids


class JiraTracker(Tracker):
    kind = "jira"
    id_pattern = r"[A-Za-z][A-Za-z0-9_]*-\d+"

    def missing_creds(self):
        if not (os.environ.get("JIRA_EMAIL") and os.environ.get("JIRA_API_TOKEN")):
            return "export JIRA_EMAIL and JIRA_API_TOKEN before starting the session"
        return None

    @property
    def site(self) -> str:
        return self.cfg["site"].rstrip("/")

    def api(self, method: str, path: str, body: dict | None = None, **params):
        auth = base64.b64encode(f"{os.environ['JIRA_EMAIL']}:{os.environ['JIRA_API_TOKEN']}".encode()).decode()
        headers = {"Authorization": f"Basic {auth}", "Accept": "application/json", "Content-Type": "application/json"}
        url = f"{self.site}/rest/api/3/{path}" + (f"?{urllib.parse.urlencode(params)}" if params else "")
        return http_json(method, url, headers, json.dumps(body).encode() if body is not None else None)

    def jql(self) -> str:
        return self.cfg.get("jql") or f"project = {self.cfg['project']} AND sprint in openSprints() ORDER BY Rank"

    def columns(self):
        names: list[str] = []
        for issue_type in self.api("GET", f"project/{self.cfg['project']}/statuses"):
            names += [s["name"] for s in issue_type.get("statuses", []) if s["name"] not in names]
        return names

    def fetch(self):
        board, token = Board(), None
        fields = "summary,status,labels,description,issuelinks,issuetype"
        for _ in range(20):
            params = {"jql": self.jql(), "fields": fields, "maxResults": 100}
            if token:
                params["nextPageToken"] = token
            page = self.api("GET", "search/jql", **params)
            for issue in page.get("issues", []):
                f = issue["fields"]
                blockers = []
                for link in f.get("issuelinks", []):
                    other = link.get("inwardIssue")
                    if not other or link.get("type", {}).get("inward", "").lower() != "is blocked by":
                        continue
                    blockers.append(other["key"])
                    category = other.get("fields", {}).get("status", {}).get("statusCategory", {}).get("key")
                    (board.resolved if category == "done" else board.open_elsewhere).add(other["key"])
                labels = list(f.get("labels") or [])
                if f.get("issuetype", {}).get("name"):
                    labels.append(f["issuetype"]["name"])
                board.cards.append({
                    "id": issue["key"], "name": f.get("summary", ""), "url": f"{self.site}/browse/{issue['key']}",
                    "status": f.get("status", {}).get("name", "?"), "desc": adf_text(f.get("description")).strip(),
                    "labels": labels, "blockers": blockers,
                })
            token = page.get("nextPageToken")
            if not token or page.get("isLast"):
                break
        on_board = {c["id"] for c in board.cards}
        board.open_elsewhere -= on_board
        return board

    def move(self, ticket_id, column):
        options = self.api("GET", f"issue/{ticket_id}/transitions").get("transitions", [])
        match = next((t for t in options if t.get("to", {}).get("name") == column or t.get("name") == column), None)
        if not match:
            raise RuntimeError(f"{ticket_id} has no transition to {column!r}; available: "
                               + ", ".join(t.get("to", {}).get("name", t.get("name", "?")) for t in options))
        self.api("POST", f"issue/{ticket_id}/transitions", {"transition": {"id": match["id"]}})
        return ticket_id


class FileTracker(Tracker):
    """Tickets in a JSON file in the supersprint folder: for trying the loop out, and for teams without a board.

    `tickets.json` is a list of {id, name, status, desc?, labels?, blockers?, url?}.

    `create` gives a new ticket the next id: `idPrefix` from the tracker config if set, else the
    prefix of the file's last ticket (`BRD` of `BRD-12`), numbered one past the highest id with that
    prefix; a file of plain numbers (or an empty one) gets plain numbers. Every write replaces the
    file whole (a temporary file, then `os.replace`), so a reader never sees half of it; two writers
    at once can still lose one's change.
    """

    kind = "file"
    id_pattern = r"[A-Za-z][A-Za-z0-9_]*-\d+|\d+"

    @property
    def path(self) -> Path:
        return (self.state_dir or Path.cwd()) / self.cfg.get("file", "tickets.json")

    def load(self) -> list[dict]:
        if not self.path.is_file():
            raise RuntimeError(f"No tickets file at {self.path}")
        return json.loads(self.path.read_text(encoding="utf-8"))

    def columns(self):
        c = self.cfg
        return list(dict.fromkeys([*c["columns"].values(), *c["show"], *c["done"]]))

    def fetch(self):
        cards = [{
            "id": self.norm_id(str(t["id"])), "name": t["name"], "url": t.get("url", ""),
            "status": t.get("status", ""), "desc": t.get("desc", ""), "labels": t.get("labels", []),
            "blockers": [self.norm_id(str(b)) for b in t.get("blockers", [])]
                        or text_blockers(t.get("desc", ""), self.cfg.get("blockerSection")),
        } for t in self.load()]
        return Board(cards)

    def save(self, tickets: list[dict]) -> None:
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(tickets, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)

    def move(self, ticket_id, column):
        tickets = self.load()
        for t in tickets:
            if self.norm_id(str(t["id"])) == ticket_id:
                t["status"] = column
                self.save(tickets)
                return t["name"]
        raise RuntimeError(f"No ticket {ticket_id} in {self.path}")

    def cannot_create(self):
        return None

    def next_id(self, tickets: list[dict]) -> str:
        """The id a new ticket gets (see the class)."""
        ids = [str(t.get("id", "")) for t in tickets]
        prefix = str(self.cfg.get("idPrefix") or "").strip().rstrip("-")
        if not prefix and ids and (m := re.fullmatch(r"([A-Za-z][A-Za-z0-9_]*)-\d+", ids[-1])):
            prefix = m.group(1)
        if prefix:
            nums = [int(m.group(1)) for i in ids if (m := re.fullmatch(rf"{re.escape(prefix)}-(\d+)", i, re.I))]
            return f"{prefix.upper()}-{max(nums, default=0) + 1}"
        return str(max((int(i) for i in ids if i.isdigit()), default=0) + 1)

    def create(self, title, desc, labels, blockers, column):
        tickets = self.load() if self.path.is_file() else []
        known = {self.norm_id(str(t.get("id", ""))) for t in tickets}
        wanted = [self.norm_id(b) for b in blockers]
        unknown = [b for b in wanted if b not in known]
        if unknown:
            raise RuntimeError("No such ticket to wait on: " + ", ".join(self.ref(b) for b in unknown))
        tid = self.next_id(tickets)
        tickets.append({"id": tid, "name": title, "status": column, "desc": desc, "labels": list(labels),
                        "blockers": list(dict.fromkeys(wanted))})
        self.save(tickets)
        return {"id": tid, "ref": self.ref(tid), "url": ""}

    def rewrite(self, ticket_id, title, desc, labels, blockers):
        tickets = self.load()
        known = {self.norm_id(str(t.get("id", ""))) for t in tickets}
        wanted = [self.norm_id(b) for b in blockers]
        unknown = [b for b in wanted if b not in known or b == ticket_id]
        if unknown:
            raise RuntimeError("No such ticket to wait on: " + ", ".join(self.ref(b) for b in unknown))
        for t in tickets:
            if self.norm_id(str(t.get("id", ""))) == ticket_id:
                t.update(name=title, desc=desc, labels=list(labels), blockers=list(dict.fromkeys(wanted)))
                self.save(tickets)
                return {"id": ticket_id, "ref": self.ref(ticket_id), "url": t.get("url", "")}
        raise RuntimeError(f"No ticket {ticket_id} in {self.path}")


TRACKERS = {t.kind: t for t in (TrelloTracker, GitHubTracker, JiraTracker, FileTracker)}


def tracker_for(p: Project) -> Tracker:
    kind = p.config["tracker"]["type"]
    if kind not in TRACKERS:
        raise SystemExit(f"Unknown tracker type {kind!r}; use one of {', '.join(TRACKERS)}")
    return TRACKERS[kind](p.config["tracker"], p.config["repo"], p.dir)


def parse_tracker_url(url: str) -> dict:
    u = urllib.parse.urlparse(url.strip())
    parts = [x for x in u.path.split("/") if x]
    if u.netloc.endswith("trello.com") and len(parts) >= 2 and parts[0] == "b":
        return {"type": "trello", "board": parts[1]}
    if u.netloc == "github.com" and len(parts) >= 4 and parts[0] in ("orgs", "users") and parts[2] == "projects":
        return {"type": "github", "owner": parts[1], "project": int(parts[3])}
    if u.netloc.endswith(".atlassian.net"):
        site = f"{u.scheme or 'https'}://{u.netloc}"
        if "projects" in parts and parts.index("projects") + 1 < len(parts):
            return {"type": "jira", "site": site, "project": parts[parts.index("projects") + 1]}
        if "browse" in parts and parts.index("browse") + 1 < len(parts):
            return {"type": "jira", "site": site, "project": parts[parts.index("browse") + 1].split("-")[0]}
        return {"type": "jira", "site": site}
    raise SystemExit(f"Not a Trello board, GitHub project or Jira URL: {url}")


# --- snapshot and classification ---------------------------------------------

@dataclass
class Snapshot:
    """Everything the brief and the ticket selection read, fetched once."""

    tracker: Tracker
    board: Board
    open_prs: list[dict]
    merged_prs: list[dict]
    worktrees: dict[str, str]      # branch -> path
    errors: list[str]

    def by_id(self) -> dict[str, dict]:
        return {c["id"]: c for c in self.board.cards}

    def branch_id(self, branch: str) -> str | None:
        m = re.match(rf"^(?:[\w.-]+/)?({self.tracker.id_pattern})(?:[-_]|$)", branch or "")
        return self.tracker.norm_id(m.group(1)) if m else None

    def pr_for(self, ticket_id: str) -> dict | None:
        return next((p for p in self.open_prs if self.branch_id(p["headRefName"]) == ticket_id), None)

    def merged_ids(self) -> set[str]:
        return {i for p in self.merged_prs if (i := self.branch_id(p["headRefName"])) is not None}

    def worktree_for(self, ticket_id: str) -> tuple[str, str] | None:
        return next(((b, path) for b, path in self.worktrees.items() if self.branch_id(b) == ticket_id), None)


def snapshot(p: Project) -> Snapshot:
    t = tracker_for(p)
    s = Snapshot(t, Board(), [], [], {}, [])
    missing = t.missing_creds()
    if missing:
        s.errors.append(f"Board unavailable: {missing}.")
    else:
        try:
            s.board = t.fetch()
        except (RuntimeError, OSError, KeyError, subprocess.TimeoutExpired) as e:
            hint = " (run `gh auth refresh -s project`)" if "scope" in str(e) else ""
            s.errors.append(f"Board unavailable: {e}{hint}")
    if p.config["repo"]:
        try:
            fields = "number,title,headRefName,baseRefName,isDraft,reviewDecision,url"
            s.open_prs = gh_json("pr", "list", "-R", p.config["repo"], "--state", "open", "--limit", "50", "--json", fields)
            s.merged_prs = gh_json("pr", "list", "-R", p.config["repo"], "--state", "merged", "--limit", "30", "--json", "number,title,headRefName,mergedAt")
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
            s.errors.append(f"GitHub unavailable: {e}")
    try:
        path = None
        for line in git(p.root, "worktree", "list", "--porcelain").splitlines():
            if line.startswith("worktree "):
                path = line[9:]
            elif line.startswith("branch refs/heads/") and path:
                s.worktrees[line[18:]] = path
    except RuntimeError as e:
        s.errors.append(str(e))
    return s


def slug_of(card: dict) -> str:
    """The Trello card URL's own slug (`816-every-step-belongs-to-an-agent`), else id plus the name's words."""
    tail = (card.get("url") or "").rstrip("/").rsplit("/", 1)[-1]
    if "trello.com" in (card.get("url") or "") and tail.startswith(f"{card['id']}-"):
        return tail[:70].rstrip("-")
    words = re.sub(r"[^a-z0-9]+", "-", card["name"].lower()).strip("-")
    return f"{card['id'].lower()}-{words}"[:70].rstrip("-")


def worktree_in_use(p: Project, ticket_id: str, path: str, base: str = "") -> bool:
    """A ticket's worktree holds work when it has changes, commits past its base, or a handoff note.
    An untouched one (prepared, then deferred) is reused rather than blocking the ticket. `base` is
    the branch it sits on: a worktree made on another ticket's branch is ahead of the trunk from
    the start."""
    if (p.dir / "handoffs" / f"{ticket_id}.md").is_file():
        return True
    wt = Path(path)
    if not wt.is_dir():
        return False
    if git(wt, "status", "--porcelain", "--untracked-files=no", check=False).strip():
        return True  # untracked files alone (a copied .env, caches) are setup, not work
    ahead = git(wt, "rev-list", "--count", f"{base or p.config['base']}..HEAD", check=False).strip()
    return ahead not in ("", "0")


def worktree_base(p: Project, s: Snapshot, card: dict, branch: str, path: str) -> str:
    """The base of a ticket that already has a worktree: the branch its work sits on, read from git.

    Its blockers' branches come first, then every other open PR and ticket worktree. A branch
    that builds on this ticket (a PR onto its branch, a ticket it blocks) is above it, never its base."""
    import stacking
    cid, cards = card["id"], s.by_id()
    note = p.dir / "handoffs" / f"{cid}.md"
    h = read_handoff(note) if note.is_file() else {}
    above = {x["headRefName"] for x in s.open_prs if x["baseRefName"] == branch}
    above |= {b for b in s.worktrees if cid in (cards.get(s.branch_id(b) or "") or {}).get("blockers", [])}
    first = [x["headRefName"] for b in card["blockers"] if (x := s.pr_for(b))]
    rest = [x["headRefName"] for x in s.open_prs] + [b for b in s.worktrees if s.branch_id(b)]
    branches = [b for b in dict.fromkeys(first + rest) if b != branch and b not in above]
    return stacking.sits_on(path, branches, p.config["base"], noted=h.get("base", ""), own=h.get("commit", ""))


def stack_top(p: Project, s: Snapshot, blockers: list[str]) -> tuple[dict | None, list[dict]]:
    """The top pull request of the one open stack that holds the pull requests of all `blockers`
    (each has one). A ticket that needs them starts there, not on a blocker's own branch: a pull
    request stacked above a blocker is part of what it builds on, and its own goes on top.

    (None, the top of each stack) when the blockers are on separate stacks."""
    import stacking
    trunk = stacking.trunk_of(p.config["base"])
    prs = [s.pr_for(b) for b in blockers]
    chains = [stacking.chain_of(s.open_prs, pr, trunk) for pr in prs]
    for chain in chains:
        if {pr["number"] for pr in prs} <= {x["number"] for x in chain}:
            return chain[-1], []
    return None, list({c[-1]["number"]: c[-1] for c in chains}.values())


def open_blockers_of(p: Project, s: Snapshot, card: dict) -> list[str]:
    """The card's blockers that are still open: not done, closed or merged, and not a dead reference."""
    cards = s.by_id()
    done = set(p.config["tracker"]["done"])
    merged_ids = s.merged_ids()
    found = []
    for b in card["blockers"]:
        other = cards.get(b)
        if b in s.board.resolved or b in merged_ids or (other and other["status"] in done):
            continue
        if other is None and b not in s.board.open_elsewhere:
            continue  # a dead reference blocks nothing; the brief flags it
        found.append(b)
    return found


def classify(p: Project, s: Snapshot, card: dict, running: set[str] | frozenset[str] = frozenset()) -> dict:
    """One ticket object: what it is, whether an agent may start it, and on which base.

    `running` are the tickets a run has prepared. A blocker among them needs no pull request: the
    ticket waits for it in that run (`waitFor`) and is moved onto its commit then."""
    cid = card["id"]
    by_label = {k.lower(): v for k, v in p.config["typeByLabel"].items()}
    kind = next((by_label[lab.lower()] for lab in card["labels"] if lab.lower() in by_label), p.config["defaultType"])

    open_blockers = open_blockers_of(p, s, card)

    base, status, reason = p.config["base"], "ready", ""
    waiting_for: list[str] = []
    wt, pr = s.worktree_for(cid), s.pr_for(cid)
    ref = s.tracker.ref
    # Started work keeps the base it really has: a second run of a stacked ticket must not see the
    # trunk, or its diff, its risk paths and its handoff `base:` take in the branch below it.
    if wt and Path(wt[1]).is_dir():
        base = worktree_base(p, s, card, *wt)
    elif pr:
        base = f"origin/{pr['baseRefName']}"
    if pr:
        status, reason = "in-flight", f"PR #{pr['number']} open"
    elif wt and worktree_in_use(p, cid, wt[1], base):
        status, reason = "in-flight", f"worktree {wt[1]}"
    elif open_blockers:
        waits = [b for b in open_blockers if b in running]
        built = [b for b in open_blockers if b not in running]
        missing = [b for b in built if not s.pr_for(b)]
        if missing:  # no branch to build on, and it is not made in this run
            status, reason = "blocked", "waiting on " + ", ".join(ref(b) for b in missing)
        elif built:
            numbers = {b: s.pr_for(b)["number"] for b in built}
            named = ", ".join(f"{ref(b)} (PR #{n})" for b, n in numbers.items())
            top, tops = stack_top(p, s, built)
            if top:
                base, reason = f"origin/{top['headRefName']}", f"stacked on {named}"
                if top["number"] not in numbers.values():
                    reason += f", at the top of that stack (PR #{top['number']})"
            else:
                status, reason = "blocked", (f"waiting on {named}: they are on separate stacks, "
                                             + " and ".join(f"`{x['headRefName']}` (PR #{x['number']})" for x in tops))
        if waits:
            waiting_for = waits
            if status != "blocked":
                reason = "; ".join(x for x in (reason, "waits for " + ", ".join(ref(b) for b in waits)) if x)

    branch = wt[0] if wt else p.config["branch"].format(type=kind, slug=slug_of(card), id=cid)
    return {
        "id": cid,
        "ref": ref(cid),
        "name": card["name"],
        "url": card["url"],
        "list": card["status"],
        "labels": card["labels"],
        "desc": card["desc"],
        "status": status,
        "reason": reason,
        "blockers": open_blockers,
        "branch": branch,
        "base": base,
        "worktree": wt[1] if wt else str(p.worktree(cid)),
        **({"waitFor": waiting_for} if waiting_for else {}),
    }


# --- handoffs ----------------------------------------------------------------

def read_handoff(path: Path) -> dict:
    text = path.read_text()
    meta, body = {}, text
    if text.startswith("---\n") and "\n---" in text[4:]:
        head, body = text[4:].split("\n---", 1)
        for line in head.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                meta[k.strip()] = v.strip()
    return {**meta, "id": meta.get("id") or path.stem, "path": str(path), "body": body.strip()}


def handoffs(p: Project) -> list[dict]:
    d = p.dir / "handoffs"
    if not d.is_dir():
        return []
    notes = [read_handoff(f) for f in d.glob("*.md")]
    return sorted(notes, key=lambda h: h.get("updated", ""), reverse=True)


def section(body: str, title: str) -> str:
    import runner
    return runner.section(body, title)


# --- brief -------------------------------------------------------------------

def read_capped(path: Path, cap: int, optional: bool = False) -> str:
    """The file without HTML comments, capped; a pointer instead when it is still the template
    (nothing at all for an optional file)."""
    if not path.is_file():
        return ""
    strip = lambda s: re.sub(r"<!--.*?-->", "", s, flags=re.S).strip()  # noqa: E731
    text = strip(path.read_text())
    template = PLUGIN_ROOT / "templates" / path.name
    if not text or (template.is_file() and text == strip(template.read_text())):
        return "" if optional else f"(not filled in yet: edit `{path}`)"
    return text if len(text) <= cap else text[:cap].rstrip() + f"\n\n… (truncated; read {path} for the rest)"


def brief(p: Project, s: Snapshot) -> str:
    cfg, ref = p.config, s.tracker.ref
    out = [f"# Project brief: {cfg['name'] or p.repo_name}", ""]
    out += [f"Main checkout `{p.main}`; ticket worktrees at `{p.worktree('<id>')}`; supersprint state in `{p.dir}`."]
    if cfg["contextFiles"]:
        out += ["Domain and conventions: " + ", ".join(f"`{f}`" for f in cfg["contextFiles"]) + " (in any worktree)."]
    for e in s.errors:
        out += [f"> {e}"]

    for title, name, cap, optional in (("Sprint goal", "sprint.md", 4000, False),
                                       ("Client requirements", "requirements.md", 6000, True)):
        text = read_capped(p.dir / name, cap, optional)
        if text:
            out += ["", f"## {title}", "", text]

    log = p.dir / "decisions.md"
    if log.is_file():
        entries = log.read_text().split("\n## ", 1)[1] if "\n## " in log.read_text() else ""
        if entries:
            text = "## " + entries.strip()
            if len(text) > 3000:
                text = text[:3000].rsplit("\n## ", 1)[0] + f"\n\n… older decisions in `{log}`"
            out += ["", "## Decisions log (newest first)", "", text.replace("\n## ", "\n### ").replace("## ", "### ", 1)]

    items = knowledge.load(p.dir)
    if items:
        out += ["", "## Project knowledge", "",
                f"Client transcripts, documents and test files, indexed in `{knowledge.kdir(p.dir) / 'INDEX.md'}` "
                "(file paths and readable text versions there). Confidential: read what a task needs, never copy it "
                "into code, commits or PR text.", ""]
        out += [knowledge.index_line(it) for it in sorted(items, key=lambda i: i["date"], reverse=True)]

    if s.board.cards:
        out += ["", f"## Board ({s.tracker.kind})"]
        ready = cfg["tracker"]["columns"].get("ready")
        for name in cfg["tracker"]["show"]:
            cards = [c for c in s.board.cards if c["status"] == name]
            if not cards:
                continue
            out += ["", f"### {name} ({len(cards)})", ""]
            for c in cards:
                t = classify(p, s, c)
                tag = "" if name != ready else f" [{t['status']}{': ' + t['reason'] if t['reason'] else ''}]"
                labels = f" ({', '.join(t['labels'])})" if t["labels"] else ""
                out.append(f"- {ref(c['id'])} {c['name']}{labels}{tag}")
        known = set(s.by_id()) | s.board.resolved | s.board.open_elsewhere
        dead = sorted({b for c in s.board.cards for b in c["blockers"] if b not in known})
        if dead:
            out += ["", "Dead blocker references: " + ", ".join(ref(b) for b in dead)]

    if s.open_prs or s.merged_prs:
        out += ["", "## Pull requests", ""]
        for pr in s.open_prs:
            state = "draft" if pr.get("isDraft") else (pr.get("reviewDecision") or "awaiting review").lower().replace("_", " ")
            base = "" if pr["baseRefName"] == p.config["base"].split("/", 1)[-1] else f", onto `{pr['baseRefName']}`"
            out.append(f"- #{pr['number']} {pr['title']} (`{pr['headRefName']}`{base}, {state})")
        if s.merged_prs:
            out += ["", "Recently merged: " + "; ".join(f"#{pr['number']} {pr['title']}" for pr in s.merged_prs[:8])]

    if s.worktrees:
        out += ["", "## Local worktrees", ""]
        out += [f"- `{b}` at `{path}`" for b, path in s.worktrees.items()]

    notes = handoffs(p)
    if notes:
        out += ["", "## Agent handoffs (newest first)", ""]
        for h in notes[:12]:
            out.append(f"### {ref(h['id'])} {h.get('title', '')} [{h.get('status', '?')}]")
            for part in ("Summary", "Decisions", "Follow-ups"):
                text = section(h["body"], part)
                if text:
                    out += [f"{part}: {text}" if "\n" not in text else f"{part}:\n{text}"]
            out.append("")
    return "\n".join(out).rstrip() + "\n"


# --- detect --------------------------------------------------------------------

def session_host() -> str:
    """Which tool is running this session: cursor, claude, codex, or "" when none of the markers is set."""
    if os.environ.get("CURSOR_AGENT"):
        return "cursor"
    if os.environ.get("CLAUDECODE"):
        return "claude"
    if os.environ.get("CODEX_SANDBOX") or os.environ.get("CODEX_THREAD_ID"):
        return "codex"
    return ""


def make_targets(path: Path) -> list[str]:
    if not path.is_file():
        return []
    return re.findall(r"^([A-Za-z][\w-]*):", path.read_text(), re.M)


def detect(start: Path, tracker_url: str | None) -> dict:
    """Facts about the repo and a config suggested from them; the setup wizard confirms the rest."""
    import stacking
    common = git_common_dir(start)
    if not common:
        raise SystemExit("Not inside a git repository.")
    bare = git(common, "rev-parse", "--is-bare-repository", check=False).strip() == "true"
    root = common.parent
    worktrees: dict[str, str] = {}
    path = None
    for line in git(common, "worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            path = line[9:]
        elif line.startswith("branch refs/heads/") and path:
            worktrees[line[18:]] = path
    head = git(common, "symbolic-ref", "-q", "refs/remotes/origin/HEAD", check=False).strip()
    default = head.rsplit("/", 1)[-1] if head else "main"
    main = root
    if bare:
        # The folder named after the default branch, else the worktree on it, else any not under .claude/
        paths = [Path(x) for x in worktrees.values()]
        candidates = [x for x in paths if x.name == default]
        if default in worktrees:
            candidates.append(Path(worktrees[default]))
        candidates += [x for x in paths if ".claude" not in x.parts] + paths
        main = candidates[0] if candidates else root
    remote = git(common, "remote", "get-url", "origin", check=False).strip()
    m = re.search(r"github\.com[:/]([^/]+/[^/.]+?)(?:\.git)?$", remote)
    repo = m.group(1) if m else ""

    checks, setup, exclusive, context = [], [], [], []
    targets = make_targets(main / "Makefile")
    for t in ("lint", "typecheck", "test-unit"):
        if t in targets:
            checks.append(f"make {t}")
    if "test-unit" not in targets and "test" in targets:
        checks.append("make test")
    pkg = main / "package.json"
    if pkg.is_file() and not checks:
        scripts = json.loads(pkg.read_text()).get("scripts", {})
        runner = "pnpm" if (main / "pnpm-lock.yaml").exists() else "yarn" if (main / "yarn.lock").exists() else "npm run"
        checks += [f"{runner} {s}" for s in ("lint", "typecheck", "test") if s in scripts]
    if (main / ".env").exists():
        setup.append("test -f .env || cp {main}/.env .env")
    for lock, cmd in (("uv.lock", "uv sync -q"), ("poetry.lock", "poetry install -q"), ("pnpm-lock.yaml", "pnpm install --frozen-lockfile"),
                      ("yarn.lock", "yarn install --frozen-lockfile"), ("package-lock.json", "npm ci"), ("Gemfile.lock", "bundle install")):
        if (main / lock).exists():
            setup.append(cmd)
            exclusive.append(lock)
    for manifest in ("pyproject.toml", "package.json", "Gemfile"):
        if (main / manifest).exists():
            exclusive.append(manifest)
    for d in ("alembic/versions", "migrations", "prisma/migrations", "db/migrate", "src/migrations"):
        if (main / d).is_dir():
            exclusive.append(d + "/")
    for f in ("AGENTS.md", "CLAUDE.md", "CONTEXT.md", "CONTRIBUTING.md", "docs/adr", "docs/notes"):
        if (main / f).exists():
            context.append(f + ("/" if (main / f).is_dir() else ""))
    sensitive = [d + "/**" for d in (".github/workflows", ".gitlab", "alembic/versions", "migrations", "prisma/migrations", "db/migrate")
                 if (main / d).is_dir()]
    sensitive += [f for f in (".gitlab-ci.yml", "Dockerfile", "Procfile", "fly.toml", "render.yaml", "vercel.json") if (main / f).is_file()]
    tracked = git(main, "ls-files", check=False).splitlines()
    sensitive += sorted(f for f in tracked if re.search(r"(^|/)(auth|security|permissions?|billing|payments?)[^/]*\.\w+$", f)
                        and not re.search(r"(^|/)tests?/", f))[:10]
    template = next((t for t in (".github/PULL_REQUEST_TEMPLATE.md", ".github/pull_request_template.md",
                                 "docs/pull_request_template.md", "PULL_REQUEST_TEMPLATE.md") if (main / t).is_file()), "")

    config = merged(DEFAULT_CONFIG, {
        "name": repo.rsplit("/", 1)[-1] if repo else root.name,
        "repo": repo,
        "base": f"origin/{default}",
        "mainWorktree": os.path.relpath(main, root),
        "worktreePath": "{root}/{id}" if bare else "{root}/../{repo}-worktrees/{id}",
        "setup": setup, "checks": checks, "exclusive": exclusive, "contextFiles": context, "sensitivePaths": sensitive,
        "pr": {"template": template},
    })
    if tracker_url:
        config["tracker"] = merged(config["tracker"], parse_tracker_url(tracker_url))
    agents_md = (main / "AGENTS.md").read_text() if (main / "AGENTS.md").is_file() else ""
    return {
        "facts": {
            "layout": "bare repo with sibling worktrees" if bare else "clone",
            "root": str(root), "main": str(main), "gitDir": str(common), "remote": remote,
            "defaultBranch": default, "store": str(state_dir(root, hidden=True) or root / ".supersprint") if bare
                     else str(state_dir(common, hidden=False) or common / "supersprint"),
            "makeTargets": targets, "prTemplate": template,
            "reviewFile": (main / "REVIEW.md").is_file(),
            "agentsForbidCommits": bool(re.search(r"(?i)git commit.{0,120}(confirm|only after)", agents_md)),
            "host": session_host(),
            "ghStack": stacking.gh_stack_installed(),
            "credentials": {
                "trello": bool(os.environ.get("TRELLO_KEY") and os.environ.get("TRELLO_TOKEN")),
                "jira": bool(os.environ.get("JIRA_EMAIL") and os.environ.get("JIRA_API_TOKEN")),
            },
            "existingConfig": str(p.dir / "config.json") if (p := find_project(start)) else "",
        },
        "config": config,
    }


# --- commands ----------------------------------------------------------------

def scaffold(d: Path) -> None:
    (d / "handoffs").mkdir(parents=True, exist_ok=True)
    (d / "plans").mkdir(exist_ok=True)
    for name in ("sprint.md",):  # requirements.md is optional: most projects keep that in tickets and repo docs
        target = d / name
        if not target.exists():
            target.write_text((PLUGIN_ROOT / "templates" / name).read_text())
            print(f"created {target}")


def cmd_init(a) -> None:
    start = Path(a.root or Path.cwd()).resolve()
    if a.config:
        cfg = json.loads(Path(a.config).read_text())
    else:
        cfg = json.loads((PLUGIN_ROOT / "templates" / "config.json").read_text())
    common = git_common_dir(start)
    store = a.store or ("git" if common and not a.root and
                        git(common, "rev-parse", "--is-bare-repository", check=False).strip() == "false" else "root")
    if store == "git":
        if not common:
            raise SystemExit("--store git needs a git repository")
        d = state_dir(common, hidden=False) or common / "supersprint"
    else:
        parent = Path(a.root).resolve() if a.root else common.parent if common else start
        d = state_dir(parent, hidden=True) or parent / ".supersprint"
    d.mkdir(parents=True, exist_ok=True)
    target = d / "config.json"
    if target.exists() and not a.config:
        print(f"kept {target}")
    else:
        target.write_text(json.dumps(cfg, indent=2) + "\n")
        print(f"wrote {target}")
    scaffold(d)


def cmd_detect(a) -> None:
    print(json.dumps(detect(Path.cwd(), a.tracker_url), indent=2))


def cmd_statuses(a) -> None:
    p = require_project(a.config)
    t = tracker_for(p)
    if (missing := t.missing_creds()):
        raise SystemExit(f"Cannot read the board: {missing}")
    print(json.dumps(t.columns()))


def cmd_show_config(a) -> None:
    p = require_project(a.config)
    print(json.dumps({**p.config, "root": str(p.root), "dir": str(p.dir), "main": str(p.main)}, indent=2))


AGENT_LOGIN = {"claude": "install Claude Code and run `claude` once to log in",
               "codex": "codex login", "cursor": "cursor-agent login"}


def agent_ready(tool: str) -> tuple[bool, str]:
    """Whether a headless agent tool is installed and logged in."""
    cmd = {"claude": ["claude", "--version"], "codex": ["codex", "login", "status"], "cursor": ["cursor-agent", "status"]}.get(tool)
    if not cmd:
        return False, f"unknown tool (use {', '.join(AGENT_LOGIN)})"
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False, "not installed"
    text = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", out.stdout + out.stderr).strip()
    if out.returncode or "not logged in" in text.lower():
        return False, text.splitlines()[-1] if text else f"exit {out.returncode}"
    return True, ""


def cmd_doctor(a) -> None:
    p = require_project(a.config)
    cfg, results = p.config, []

    def check(ok: bool, what: str, fix: str = "") -> None:
        results.append(ok)
        print(f"{'ok  ' if ok else 'FAIL'} {what}" + (f"\n     fix: {fix}" if fix and not ok else ""))

    print(f"config {p.dir / 'config.json'}")
    for tool in sorted({v for v in cfg["agents"].values() if v}):
        ok, detail = agent_ready(tool)
        check(ok, f"agent tool {tool}{': ' + detail if detail else ''}", AGENT_LOGIN.get(tool, ""))
    t = tracker_for(p)
    missing = t.missing_creds()
    check(not missing, f"{t.kind} credentials", missing or "")
    if not missing:
        try:
            cols = t.columns()
            check(True, f"{t.kind} board readable ({len(cols)} columns: {', '.join(cols)})")
            wanted = list(cfg["tracker"]["columns"].values()) + cfg["tracker"]["show"] + cfg["tracker"]["done"]
            unknown = sorted({c for c in wanted if c not in cols})
            check(not unknown, "configured columns exist on the board", "rename in config: " + ", ".join(unknown))
        except (RuntimeError, OSError, KeyError, subprocess.TimeoutExpired) as e:
            fix = "gh auth refresh -s project" if "scope" in str(e) else "check the board id and credentials"
            check(False, f"{t.kind} board readable: {e}", fix)
    if cfg["repo"]:
        try:
            gh_json("repo", "view", cfg["repo"], "--json", "name")
            check(True, f"GitHub repo {cfg['repo']} readable")
        except RuntimeError as e:
            check(False, f"GitHub repo {cfg['repo']}: {e}", "gh auth login")
    else:
        check(False, "repo is set", "set \"repo\": \"owner/name\"")
    check(bool(git(p.root, "rev-parse", "--verify", "-q", cfg["base"], check=False).strip()),
          f"base {cfg['base']} exists", f"git -C {p.root} fetch origin")
    check(p.main.is_dir(), f"main checkout {p.main}", "fix mainWorktree")
    parent = p.worktree("X").parent
    check(parent.is_dir() or os.access(parent.parent, os.W_OK), f"worktree folder {parent} usable", "fix worktreePath")
    for cmd in cfg["checks"] + cfg["setup"]:
        word = shlex.split(cmd)[0]
        ok = word in ("test", "cp", "[") or bool(shutil.which(word))
        if ok and word == "make":
            target = shlex.split(cmd)[1] if len(shlex.split(cmd)) > 1 else ""
            ok = not target or target in make_targets(p.main / "Makefile")
        check(ok, f"command `{cmd}`", "install it or change checks/setup")
    stack = cfg["pr"].get("stack") or "chains"
    check(stack in ("chains", "sprint"), f"pr.stack is {stack}", "set pr.stack to \"chains\" or \"sprint\"")
    if stack == "sprint" and cfg["pr"].get("ghStack", True):
        import stacking
        check(stacking.gh_stack_installed(), "gh stack installed (links each sprint's PRs into a GitHub stack)",
              "gh extension install github/gh-stack, or set pr.ghStack to false for chained PRs without a GitHub stack")
    tpl = cfg["pr"].get("template")
    check(not tpl or (p.main / tpl).is_file(), f"PR template {tpl or '(none)'}", "fix pr.template or set it to \"\"")
    if not all(results):
        raise SystemExit(1)


def trim_brief(text: str, limit: int) -> str:
    """Fit the brief under `limit` characters, dropping the least useful parts first."""
    if not limit or len(text) <= limit:
        return text
    head, _, notes = text.partition("\n## Agent handoffs (newest first)\n")
    blocks = [b for b in re.split(r"\n(?=### )", notes) if b.strip()]
    while blocks and len(head) + sum(len(b) for b in blocks) + 60 > limit:
        blocks.pop()  # oldest handoff first
    if blocks:
        head += "\n## Agent handoffs (newest first)\n" + "\n".join(blocks)
    for pattern in (r"\n## Local worktrees\n.*?(?=\n## |\Z)", r"\nRecently merged: [^\n]*"):
        if len(head) > limit:
            head = re.sub(pattern, "", head, flags=re.S)
    if len(head) > limit:
        head = head[:limit].rsplit("\n", 1)[0]
    return head.rstrip() + "\n\n(Brief shortened to fit; `brief.md` in the supersprint folder has all of it.)\n"


def hook_input() -> dict:
    """The JSON a session hook gets on stdin (Claude Code, Codex and Cursor all send one), if any."""
    stdin = sys.stdin
    if stdin is None or stdin.isatty():
        return {}
    try:
        if not select.select([stdin], [], [], 2.0)[0]:
            return {}  # an open pipe nobody writes to: never hang session start
    except (ValueError, OSError, io.UnsupportedOperation):
        pass  # not a real file (tests); just read it
    try:
        return json.loads(stdin.read() or "{}")
    except ValueError:
        return {}


def cmd_brief(a) -> None:
    event = hook_input() if a.hook else {}
    start = event.get("cwd") or next(iter(event.get("workspace_roots") or []), None)
    p = find_project(Path(start) if start else None) if a.hook else require_project(a.config)
    if not p:
        return
    text = brief(p, snapshot(p))
    try:
        (p.dir / "brief.md").write_text(text)
    except OSError:
        pass
    if a.hook:
        al = f"python3 {Path(__file__).resolve()}"
        intro = ("The supersprint plugin generated this brief for the project this session runs in. It is current as of "
                 f"session start: to refresh it, run `{al} brief`. When the user asks how a sprint run is going, run "
                 f"`{al} status` (the latest run; add a run id for another, `--json` for all the data) and answer from it.\n\n")
        context = intro + trim_brief(text, a.max_chars)
        if "cursor_version" in event:
            print(json.dumps({"additional_context": context}))
        else:
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": context}}))
    elif a.json:
        print(json.dumps({"brief": text, "path": str(p.dir / "brief.md")}))
    else:
        print(trim_brief(text, a.max_chars) if a.max_chars else text)


def picked_ids(s: Snapshot, raw: list[str]) -> list[str]:
    return [s.tracker.norm_id(x) for x in raw]


def cmd_tickets(a) -> None:
    p = require_project(a.config)
    s = snapshot(p)
    if not s.board.cards:
        raise SystemExit("\n".join(s.errors) or "The board has no tickets.")
    if a.ids:
        by = s.by_id()
        ids = picked_ids(s, a.ids)
        missing = [i for i in ids if i not in by]
        if missing:
            raise SystemExit("Not on the board: " + ", ".join(s.tracker.ref(i) for i in missing))
        picked = [classify(p, s, by[i]) for i in ids]
    elif a.board:
        picked = [board_card(p, s, c) for c in s.board.cards]
    else:
        ready = p.config["tracker"]["columns"]["ready"]
        picked = [classify(p, s, c) for c in s.board.cards if c["status"] == ready]
        if not a.all:
            picked = [t for t in picked if t["status"] == "ready"]
    print(json.dumps(picked, indent=2))


def backlog_column(p: Project) -> str | None:
    """The column new tickets go to and `move ID backlog` moves to: `tracker.columns.backlog`, else
    "Backlog" on the file tracker, else None (the other trackers have no such default)."""
    tcfg = p.config["tracker"]
    named = (tcfg.get("columns") or {}).get("backlog")
    if named:
        return named
    return "Backlog" if tcfg.get("type") == "file" else None


def stage_of(p: Project, list_name: str) -> str:
    """Where a tracker list sits on the board: one of the configured columns (ready, doing, review),
    done, or backlog for any other list."""
    tcfg = p.config["tracker"]
    for key in ("ready", "doing", "review"):
        if tcfg["columns"].get(key) and tcfg["columns"][key] == list_name:
            return key
    return "done" if list_name in tcfg["done"] else "backlog"


def board_card(p: Project, s: Snapshot, card: dict) -> dict:
    """A card of `tickets --board`: {id, ref, name, url, list, stage, labels, desc, blockers}, with
    `blockers` the open ones; a ready-column card also has classify's status and reason."""
    stage = stage_of(p, card["status"])
    out = {"id": card["id"], "ref": s.tracker.ref(card["id"]), "name": card["name"], "url": card["url"],
           "list": card["status"], "stage": stage, "labels": card["labels"], "desc": card["desc"]}
    if stage == "ready":
        t = classify(p, s, card)
        return {**out, "blockers": t["blockers"], "status": t["status"], "reason": t["reason"]}
    return {**out, "blockers": open_blockers_of(p, s, card)}


def run_setup(p: Project, wt: Path) -> list[dict]:
    results = []
    for cmd in p.config["setup"]:
        cmd = cmd.format(root=p.root, main=p.main, worktree=wt)
        r = subprocess.run(cmd, shell=True, cwd=wt, capture_output=True, text=True)
        results.append({"cmd": cmd, "ok": r.returncode == 0, "tail": (r.stdout + r.stderr).strip()[-300:]})
    return results


def prepare(p: Project, s: Snapshot, ids: list[str], force: bool = False,
            waiting: dict[str, list[str]] | None = None) -> tuple[list[dict], list[dict]]:
    """Create or reuse each ticket's worktree and run setup; returns (prepared tickets, skipped ones).

    `waiting` maps a ticket to the tickets of this same run it waits for: it is prepared like a
    ready one and carries `waitFor`, so the run can start it once those are done. That holds only
    for the blockers that really are prepared here. A ticket stays out of the run unless each of
    its blockers is prepared in it or has a pull request on the one stack the ticket starts on:
    without its blocker in the run, nothing would hold it back from starting on the trunk."""
    waiting = waiting or {}
    by, ref = s.by_id(), s.tracker.ref
    ids = list(dict.fromkeys(ids))
    git(p.root, "fetch", "-q", "origin")
    order: list[str] = []  # a ticket comes after its blockers: whether they were prepared decides if it runs
    seen: set[str] = set()

    def visit(cid: str) -> None:
        if cid in seen:
            return
        seen.add(cid)
        for b in (by.get(cid) or {}).get("blockers", []):
            if b in ids:
                visit(b)
        order.append(cid)

    for cid in ids:
        visit(cid)
    done: dict[str, dict] = {}     # id -> the prepared ticket
    out: dict[str, dict] = {}      # id -> the skipped one, with `error`
    for cid in order:
        if cid not in by:
            out[cid] = {"id": cid, "error": "not on the board"}
            continue
        t = classify(p, s, by[cid], {b for b in waiting.get(cid, []) if b in done})
        wt = Path(t["worktree"])
        if t["status"] == "blocked" and not force:
            gone = [f"{ref(b)} is not in this run ({out[b]['error'].split('; ')[0]})" for b in t["blockers"] if b in out]
            out[cid] = {**t, "error": "; ".join([t["reason"], *gone])}
            continue
        if not wt.exists():
            wt.parent.mkdir(parents=True, exist_ok=True)
            exists = git(p.root, "rev-parse", "--verify", "-q", f"refs/heads/{t['branch']}", check=False).strip()
            if exists:
                git(p.root, "worktree", "add", str(wt), t["branch"])
            else:
                git(p.root, "worktree", "add", "--no-track", "-b", t["branch"], str(wt), t["base"])
            t["created"] = True
        t["setup"] = run_setup(p, wt)
        failed = [x for x in t["setup"] if not x["ok"]]
        if failed:
            out[cid] = {**t, "error": f"setup failed: {failed[0]['cmd']}: {failed[0]['tail']}"}
        else:
            done[cid] = t
    return [done[cid] for cid in ids if cid in done], [out[cid] for cid in ids if cid in out]


def run_project(p: Project) -> dict:
    """The project settings a run needs."""
    cfg = p.config
    return {"root": str(p.root), "dir": str(p.dir), "briefPath": str(p.dir / "brief.md"),
            "knowledgeIndex": str(knowledge.kdir(p.dir) / "INDEX.md") if knowledge.load(p.dir) else "",
            **{k: cfg[k] for k in ("checks", "exclusive", "maxParallel", "maxFixRounds", "review", "sensitivePaths", "commitAtHandoff")}}


def cmd_prepare(a) -> None:
    p = require_project(a.config)
    s = snapshot(p)
    tickets, skipped = prepare(p, s, picked_ids(s, a.ids), a.force)
    print(json.dumps({"project": run_project(p), "tickets": tickets, "skipped": skipped}, indent=2))


def runs_dir(p: Project) -> Path:
    return p.dir / "runs"


def select_tickets(p: Project, s: Snapshot, wanted: list[str]) -> tuple[list[str], dict[str, list[str]]]:
    """The tickets of a new run: (ids, waiting). Without `wanted`, every ready ticket of the Ready
    column. When the project commits at handoff, also the tickets with a blocker that runs in this
    run: `waiting` maps each of them to those blockers, and it starts when they are done. Each
    other blocker of such a ticket must have a pull request, all on one stack (`classify`).

    A ticket runs here only if it is ready, or was asked for and is not blocked, or waits for
    tickets that run here. So a blocked ticket never counts as a running blocker: `prepare` would
    skip it, and the ticket that waits for it would start without it."""
    ready = p.config["tracker"]["columns"]["ready"]
    by = s.by_id()
    ids = list(dict.fromkeys(picked_ids(s, wanted))) if wanted else [
        c["id"] for c in s.board.cards if c["status"] == ready and classify(p, s, c)["status"] == "ready"]
    waiting: dict[str, list[str]] = {}
    if p.config["commitAtHandoff"]:
        pool = [cid for cid in ids if cid in by] if wanted else [c["id"] for c in s.board.cards if c["status"] == ready]
        runs = {cid for cid in ids if cid in by and classify(p, s, by[cid])["status"] != "blocked"}
        more = True
        while more:  # a ticket that joins lets the tickets it blocks join in turn
            more = False
            for cid in pool:
                if cid in runs:
                    continue
                c = classify(p, s, by[cid], runs)
                if c["status"] != "blocked" and c.get("waitFor"):
                    waiting[cid] = c["waitFor"]
                    runs.add(cid)
                    more = True
        ids = list(dict.fromkeys(ids + [cid for cid in pool if cid in waiting]))
    return ids, waiting


def new_run(p: Project, wanted: list[str], force: bool = False, plan_only: bool = False):
    """Select and prepare the tickets, refresh the brief and create the run folder. Skipped tickets
    go to stderr with the reason; nothing to run exits with the reason."""
    import runner
    s = snapshot(p)
    if not s.board.cards:
        raise SystemExit("\n".join(s.errors) or "The board has no tickets.")
    ids, waiting = select_tickets(p, s, wanted)
    if not ids:
        raise SystemExit("No ready tickets.")
    tickets, skipped = prepare(p, s, ids, force, waiting)
    for x in skipped:
        print(f"skipped {s.tracker.ref(x['id'])}: {x['error']}", file=sys.stderr)
    if not tickets:
        raise SystemExit("Nothing to run.")
    (p.dir / "brief.md").write_text(brief(p, s))
    run_dir = runs_dir(p) / time.strftime("%Y%m%d-%H%M%S")
    run_dir.mkdir(parents=True)
    run = runner.Run(run_dir, run_project(p), tickets, p.config["agents"], p.config["agentModels"],
                     p.config["agentTimeoutMinutes"], p.config["agentArgs"], plan_only)
    run.save()
    run.update(skipped=[{"id": x["id"], "error": x["error"]} for x in skipped])
    return run


def detach(p: Project, argv: list[str], folder: Path) -> int:
    """Run this CLI with `argv` in the background, in its own session, logging to `folder`'s
    detached.log: the one place that spawns a detached job. The child's pid."""
    cmd = [sys.executable, str(Path(__file__).resolve()), "--config", str(p.dir / "config.json"), *argv]
    with open(folder / "detached.log", "a") as out:
        proc = subprocess.Popen(cmd, cwd=p.root, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                start_new_session=True)
    return proc.pid


def detach_run(p: Project, run, extra: list[str] | None = None) -> dict:
    """Run `run --resume RUN` (with `extra`) in the background (`detach`), and record the child as the
    run's runner: {run, pid, log, tickets, dashboard}. The dashboard comes up with it
    (`autostart_dashboard`)."""
    pid = detach(p, ["run", "--resume", run.id, *(extra or [])], run.dir)
    run.update(pid=pid)
    out = {"run": run.id, "pid": pid, "log": str(run.dir / "log.txt"), "tickets": [t["ref"] for t in run.tickets]}
    board = autostart_dashboard(p)
    if board:
        out["dashboard"] = board
    return out


def start_dashboard(p: Project, port: int | None = None, open_page: bool = True) -> dict:
    """This project's dashboard: the one already running, or a new one in the background.
    {url, pid, started}; it opens the page only when `open_page`. SystemExit when it cannot start."""
    import dashboard
    rec = dashboard.live_record(p.dir)
    if rec:
        url = dashboard.address(rec)
        if open_page:
            dashboard.open_browser(url)
        return {"url": url, "pid": rec["pid"], "started": False}
    cmd = [sys.executable, str(Path(__file__).resolve()), "--config", str(p.dir / "config.json"), "serve", "--no-open", "--detached"]
    if port is not None:
        cmd += ["--port", str(port)]
    with dashboard.open_log(p.dir) as out:
        proc = subprocess.Popen(cmd, cwd=p.root, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                start_new_session=True)
    rec = dashboard.wait_for_record(p.dir, proc.pid)
    if rec is None:
        raise SystemExit(f"The dashboard did not start; see {p.dir / dashboard.LOG}")
    url = dashboard.address(rec)
    if open_page:
        dashboard.open_browser(url)
    return {"url": url, "pid": proc.pid, "started": True}


def autostart_dashboard(p: Project) -> dict | None:
    """The dashboard a background run brings up: the live one, or a new one whose page opens in the
    browser (`dashboard.open: false` keeps it closed). None when `dashboard.autostart` is false or
    SUPERSPRINT_DASHBOARD=off (CI, tests). A dashboard that fails to start never stops the run:
    {error} says why."""
    cfg = p.config.get("dashboard") or {}
    if cfg.get("autostart") is False or os.environ.get("SUPERSPRINT_DASHBOARD", "").lower() == "off":
        return None
    try:
        import dashboard
        live = dashboard.live_record(p.dir)
        return start_dashboard(p, open_page=not live and cfg.get("open") is not False)
    except (SystemExit, OSError) as e:
        return {"error": str(e) or "The dashboard did not start."}


def cmd_run(a) -> None:
    """Start a run (prepare the tickets, then the loop), or resume one."""
    import runner
    p = require_project(a.config)
    only = [tracker_for(p).norm_id(i) for i in a.only or []]
    if only and not a.resume:
        raise SystemExit("--only goes with --resume RUN.")
    if a.resume:
        run_dir = runs_dir(p) / a.resume
        if not (run_dir / "run.json").is_file():
            raise SystemExit(f"No run {a.resume} in {runs_dir(p)}")
        run = runner.Run.load(run_dir)
        if a.build and run.plan_only:
            run.plan_only = False
            run.update(planOnly=False, finished=None)
        unknown = [i for i in only if i not in {t["id"] for t in run.tickets}]
        if unknown:
            raise SystemExit(f"Ticket {unknown[0]} is not in run {run.id}.")
        saved = run.state()
        if not saved.get("finished") and isinstance(saved.get("only"), list):
            # a run that ran some tickets only was stopped: it carries on with those, never the whole run
            only = list(dict.fromkeys([*map(str, saved["only"]), *only]))
    else:
        run = new_run(p, a.ids, a.force, a.plan)
    if a.detach:
        print(json.dumps(detach_run(p, run, [x for i in only for x in ("--only", i)])))
        return
    import adapters
    summary = runner.Loop(run, adapters.run_agent, stack=lambda tid, onto, needs: stack_ticket(p, run, tid, onto, needs),
                          only=set(only) or None).execute()
    print(json.dumps({"run": run.id, **summary}, indent=2))


def reline(p: Project, run, x: dict, below: dict) -> dict | None:
    """Put finished ticket `x` on top of finished ticket `below`, in `x`'s own worktree, so that a
    ticket that needs both can build on one branch. None when it is there; else what stops it:
    {"resolve": {...}} for an agent (call again after it), or {"reason": ...}.

    A conflict, or a check that fails on top of `below`, gets one resolve agent; the handoff then
    says `resolved:`, and the ship skill reviews that change before it publishes it."""
    import runner
    import stacking
    wt, ref = x["worktree"], tracker_for(p).ref
    st = ((run.state().get("tickets") or {}).get(x["id"]) or {}).get("reline") or {}
    handoff = p.dir / "handoffs" / f"{x['id']}.md"
    note = {**(read_handoff(handoff) if handoff.is_file() else {}), "id": x["id"], "title": x["name"],
            "worktree": wt, "branch": x["branch"], "path": str(handoff)}
    save = lambda: run.update(ticket=(x["id"], {"reline": st}))  # noqa: E731

    def agent_for(why: str, problem: str) -> dict:
        save()
        return {"resolve": {"id": x["id"], "ref": x["ref"], "why": why, "prompt": stacking.resolve_prompt(
            p.dir, p.config, str(p.dir / "brief.md"), ref, note, below["branch"], below["id"], problem)}}

    below_commit = stacking.rev(wt, below["branch"])
    if stacking.rebasing(wt):
        files = stacking.unmerged(wt) or stacking.has_markers(wt, st.get("files") or [])
        if files:
            if st.get("tries", 0) >= 2:
                return {"reason": f"{x['ref']} conflicts with {below['ref']} in {', '.join(files)}; the rebase is left in progress in {wt}"}
            st["tries"] = st.get("tries", 0) + 1
            return agent_for(f"conflicts with {below['ref']}", stacking.conflict_problem(files))
        stacking.git(wt, "rebase", "--continue", env=stacking.NO_EDITOR)
        st["resolved"] = True
        if stacking.rebasing(wt):
            st.update(files=stacking.unmerged(wt), tries=st.get("tries", 0) + 1)
            return agent_for(f"conflicts with {below['ref']}", stacking.conflict_problem(st["files"]))
        st["phase"] = "checks"
    elif st.get("phase") != "checks" and not stacking.is_ancestor(wt, below_commit, "HEAD"):
        fork = stacking.out(wt, "merge-base", "HEAD", x["base"])
        if not fork:
            return {"reason": f"cannot tell where {x['ref']}'s own commits start"}
        stacking.git(wt, "rebase", "--onto", below_commit, fork, env=stacking.NO_EDITOR)
        st.update(phase="checks", tries=0)
        if stacking.rebasing(wt):
            st.update(phase="rebase", files=stacking.unmerged(wt), tries=1)
            return agent_for(f"conflicts with {below['ref']}", stacking.conflict_problem(st["files"]))
    if st.get("phase") == "rebase":  # the rebase was finished outside reline (by hand, after it gave up)
        st.update(phase="checks", resolved=True)
    if st.get("phase") == "checks":
        if stacking.git(wt, "diff", "--cached", "--quiet").returncode:
            stacking.git(wt, "commit", "-q", "--amend", "--no-edit")
            st["resolved"] = True
        failing = [c for c in runner.run_checks(wt, p.config["checks"]) if not c["ok"]]
        if failing:
            if st.get("checkTries", 0) >= 1:
                return {"reason": f"{x['ref']} fails {', '.join(c['cmd'] for c in failing)} on top of {below['ref']}"}
            st["checkTries"] = 1
            return agent_for(f"fails its checks on top of {below['ref']}", stacking.checks_problem(failing))
        st["phase"] = "done"
    commit = stacking.out(wt, "rev-parse", "HEAD")
    x["base"] = below["branch"]
    run.tickets = [x if t["id"] == x["id"] else t for t in run.tickets]
    run.update(prepared=run.tickets, ticket=(x["id"], {"commit": commit, "reline": st}))
    if handoff.is_file():
        stacking.set_meta(handoff, "base", below["branch"])
        stacking.set_meta(handoff, "commit", commit)
        if st.get("resolved"):
            stacking.set_meta(handoff, "resolved", f"moved onto {below['ref']} during the sprint, and an agent combined the two")
        else:  # a clean rebase: nothing to review, but its reviewed commit changed
            stacking.set_meta(handoff, "relined", f"moved onto {below['ref']} during the sprint (clean rebase, checks passed)")
    return None


def stack_ticket(p: Project, run, tid: str, onto: str, needs: list[str]) -> dict:
    """Move a waiting ticket's worktree onto a finished ticket's commit, so it builds on that work.

    The waiting ticket has only been planned: its worktree must hold no tracked change and no
    commit past its base. When it needs finished tickets that are on separate branches, they are
    put in a line first, each on the one before (`reline`), and it goes on the top one. A branch
    that another ticket of the run builds on is never moved. A ticket that an earlier call already
    moved there is left alone. A conflict or a failing check answers
    `resolve`: the caller runs that agent, then calls this again, which carries on."""
    def fail(reason: str) -> dict:
        return {"ok": False, "reason": reason, "base": "", "resolve": None}

    by = {t["id"]: t for t in run.tickets}
    state = run.state().get("tickets") or {}
    t, blocker = by.get(tid), by.get(onto)
    if not t or not blocker:
        return fail(f"#{tid} or #{onto} is not in this run")
    for need in [onto, *needs]:
        if (state.get(need) or {}).get("status") != "ready" or not (state.get(need) or {}).get("commit"):
            return fail(f"{(by.get(need) or {}).get('ref', '#' + need)} is not committed and ready; "
                        f"finish it first (its handoff note says what it needs), then run {t['ref']} again")
    wt = Path(t["worktree"])
    import stacking
    contains = lambda a, b: stacking.is_ancestor(wt, b, a)  # noqa: E731
    members = list(dict.fromkeys(n for n in [*needs, onto] if n in by))
    if t["base"] in {x["branch"] for x in run.tickets if x["id"] != tid} and all(contains("HEAD", by[m]["branch"]) for m in members):
        # An earlier call moved it there (a resumed run asks again): it may hold work by now, so it stays as it is.
        return {"ok": True, "reason": "", "base": t["base"], "resolve": None}
    if git(wt, "status", "--porcelain", "--untracked-files=no", check=False).strip():
        return fail(f"{t['ref']} has changes in its worktree ({wt}); commit or discard them, then run it again")
    ahead = git(wt, "rev-list", "--count", f"{t['base']}..HEAD", check=False).strip()
    if ahead not in ("", "0"):
        return fail(f"{t['ref']} has commits of its own: its branch is {ahead} ahead of {t['base']} "
                    f"(`git -C {wt} log {t['base']}..HEAD`); if they are not this ticket's work, run "
                    f"`git -C {wt} reset --hard {t['base']}`, then run it again")
    tips = [m for m in members if not any(o != m and contains(by[o]["branch"], by[m]["branch"]) for o in members)]
    for below, x in zip(tips, tips[1:]):
        users = [u["ref"] for u in run.tickets if u["id"] not in (tid, x) and u.get("base") == by[x]["branch"]]
        if users:
            return fail(f"{by[x]['ref']} cannot move onto {by[below]['ref']}: {', '.join(users)} build on it; "
                        f"ship those first, then run {t['ref']} again")
        stop = reline(p, run, by[x], by[below])
        if stop:
            return {**fail(stop.get("reason", "")), "resolve": stop.get("resolve")}
        by = {u["id"]: u for u in run.tickets}
    top = by[tips[-1]]
    for must in [t["base"], *(by[n]["branch"] for n in members)]:
        if not contains(top["branch"], must):
            if must == t["base"]:
                behind = git(wt, "rev-list", "--count", f"{top['branch']}..{must}", check=False).strip() or "some"
                return fail(f"{top['ref']}'s branch is {behind} commit(s) behind {must}; rebase it "
                            f"(`git -C {top['worktree']} rebase {must}`), then run {t['ref']} again")
            return fail(f"{top['ref']}'s branch does not contain {must}: the work is on separate branches; "
                        f"rebase {top['branch']} onto {must}, then run {t['ref']} again")
    target = top["branch"]
    git(wt, "reset", "-q", "--hard", target)
    t["base"] = target
    run.tickets = [t if x["id"] == tid else x for x in run.tickets]
    run.update(prepared=run.tickets, ticket=(tid, {"stage": f"stacked on {top['ref']}"}))
    return {"ok": True, "reason": "", "base": target, "resolve": None}


def cmd_stack(a) -> None:
    """Internal, for the ship skill: the PR stacks of the ready tickets.

    plan    which tickets go into which stack, in what order, on which base (changes nothing);
            `squash` lists the rebased tickets with more than one commit
    build   commit each staged ticket locally, rebase it onto the one below (with --squash,
            squash a ticket with more commits into one first), resolve a conflict with one agent,
            run the checks and one combine review, and print the push, PR and `gh stack link`
            commands, and `built`: the file that records what was built
    verify  <built file>: whether every built branch, and the one below it, is still what build
            built and checked, and no worktree has uncommitted tracked changes (changes nothing;
            exits non-zero when one moved)
    """
    import stacking
    if a.action == "verify":
        if len(a.ids) != 1:
            raise SystemExit("usage: supersprint.py stack verify <the `built` file of stack build>")
        problems = stacking.verify(json.loads(Path(a.ids[0]).read_text()))
        print("\n".join(problems) or "ok")
        if problems:
            raise SystemExit(1)
        return
    print(json.dumps(stack_report(require_project(a.config), a.action, a.ids, a.squash), indent=2))


def stack_report(p: Project, action: str, ids: list[str], squash: bool = False, run_dir: Path | None = None) -> dict:
    """What `stack plan` or `stack build` prints: the stacks of the ready tickets `ids` (default:
    every ready one). A build commits and rebases local branches only, in `run_dir` (default: a new
    `runs/ship-<time>` folder) it keeps the agents' files and `built.json`, and each stack gets its
    exact publish `commands` (and, in `publish`, which ticket each one is for). A plan gives each
    stack `preview` instead: those commands as the build will write them, with placeholders for the
    commit it makes and the remote tip it reads (`stacking.commands`). Only a build's commands run."""
    import stacking
    cfg = p.config
    t = tracker_for(p)
    wanted = {t.norm_id(x) for x in ids}
    ready = [h for h in handoffs(p) if h.get("status") == "ready" and (not wanted or h["id"] in wanted)]
    if not ready:
        raise SystemExit("No ready tickets to ship.")
    prs, me, warnings = [], "", []
    if cfg["repo"]:
        try:
            prs = gh_json("pr", "list", "-R", cfg["repo"], "--state", "open", "--limit", "100",
                          "--json", "number,headRefName,baseRefName,author,url")
            me = gh("api", "user", "--jq", ".login").strip()
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
            warnings.append(f"GitHub unavailable, so no open stack is joined: {e}")
    mode = cfg["pr"].get("stack") or "chains"
    link = mode == "sprint" and bool(cfg["pr"].get("ghStack", True))
    if link and not stacking.gh_stack_installed():
        warnings.append("`gh stack` is not installed: the PRs are chained, but GitHub gets no stack "
                        "(gh extension install github/gh-stack)")
        link = False
    if action == "build":
        git(p.root, "fetch", "-q", "origin")
    # A handoff's `base:` is what the loop wrote. Where the branch sits now comes from git: the
    # developer may have rebased the ticket onto another branch since.
    trunk = stacking.trunk_of(cfg["base"])
    for h in ready:
        if not Path(h.get("worktree") or "").is_dir():
            continue
        above = {x["headRefName"] for x in prs if x["baseRefName"] == h["branch"]} | {x["branch"] for x in ready if x.get("base") == h["branch"]}
        branches = [b for b in dict.fromkeys([x["headRefName"] for x in prs] + [x["branch"] for x in ready])
                    if b != h["branch"] and b not in above]
        noted = h.get("base") or trunk
        h["sitsOn"] = stacking.sits_on(h["worktree"], branches, cfg["base"], noted=noted, own=h.get("commit", ""))
        real = stacking.trunk_of(h["sitsOn"])
        if real != noted:
            pr = next((f" (PR #{x['number']})" for x in prs if x["headRefName"] == real), "")
            warnings.append(f"{t.ref(h['id'])}: its handoff says base `{noted}`, but its branch sits on `{real}`{pr}; ship uses `{real}`")
            h["base"] = real
            if action == "build":
                stacking.set_meta(Path(h["path"]), "base", real)
    stacks = stacking.plan(ready, trunk, mode, prs, me, link)
    to_squash = []
    for s in stacks:
        for x in s["tickets"]:
            onto = stacking.onto_for(x, stacking.trunk_of(cfg["base"]), s["anchor"]) if Path(x["worktree"]).is_dir() else ""
            own = stacking.own_commits(x["worktree"], x, onto) if x["rebase"] and onto else []
            if own and len(own) > 1:
                to_squash.append({"ref": t.ref(x["id"]), "id": x["id"], "worktree": x["worktree"], "commits": len(own)})
    if action == "build":
        import adapters
        builder = stacking.Builder(run_project(p), cfg, p.dir, run_dir or stacking.run_dir_for(p.dir), adapters.run_agent, ref=t.ref,
                                   squash=squash)
        stacks = builder.build(stacks)
        stacking.commands(stacks, cfg["repo"], str(p.root), p.dir, prs, bool(cfg["pr"].get("draft")))
        builder.run_dir.mkdir(parents=True, exist_ok=True)
        built = builder.run_dir / "built.json"
        built.write_text(json.dumps(stacking.built_record(stacks, t.ref), indent=2))
    else:
        stacking.commands(stacks, cfg["repo"], str(p.root), p.dir, prs, bool(cfg["pr"].get("draft")), preview=True)
    keep = ("id", "title", "branch", "base", "parent", "worktree", "risk", "sensitive", "path", "rebase", "status", "reason",
            "rebased", "resolved", "relined", "outOfPlan", "checks", "findings", "conflicts", "commit", "stat", "prUrl")
    return {"mode": mode, "link": link, "warnings": warnings, "squash": to_squash,
            **({"built": str(built)} if action == "build" else {}), "stacks": [
        {**{k: v for k, v in s.items() if k != "tickets"},
         "tickets": [{"ref": t.ref(x["id"]), **{k: x[k] for k in keep if k in x}} for x in s["tickets"]]} for s in stacks]}


# --- ship: the ship skill's steps as a job ----------------------------------------------------------

# The template's sections a PR body fills, by what their heading says.
PR_SECTIONS = (("changes", r"change"), ("testing", r"test"), ("risk", r"risk"), ("revert", r"revert|roll ?back"))
PR_EXTRA = (("testing", "Testing"), ("risk", "Risk"), ("revert", "How to revert"))
SHIP_COMMAND_TIMEOUT = 600  # seconds one push or gh command may take
_PR_URL = re.compile(r"https?://\S+/pull/\d+")


def _note_bullets(text: str) -> list[str]:
    items = [line[2:].strip() for line in text.splitlines() if line.startswith("- ")]
    return [] if items == ["None"] else items


def pr_body(p: Project, note: dict) -> str:
    """A ticket's default PR body, from its handoff note: the worktree's copy of `pr.template` with
    its first line replaced by `pr.ticketLine` ({ref}, {id}, {url}, {name}), the PR changes in its
    changes section, and its Testing, Risk and revert sections filled from the note. A high-risk
    ticket gets those three below the changes when the template has none. Without a template: the
    ticket line and the changes."""
    cfg = p.config["pr"]
    body = note.get("body") or ""
    line = cfg.get("ticketLine") or ""
    for key, value in (("ref", tracker_for(p).ref(note["id"])), ("id", note["id"]), ("url", note.get("card") or ""),
                       ("name", note.get("title") or "")):
        line = line.replace("{" + key + "}", value)
    said = lambda title: "" if section(body, title) in ("", "Not stated.") else section(body, title)  # noqa: E731
    filled = {"changes": "\n".join(f"- {x}" for x in _note_bullets(section(body, "PR changes"))),
              "testing": said("Testing"), "risk": said("Risk"), "revert": said("How to revert")}
    where = Path(note.get("worktree") or p.root) / cfg["template"] if cfg.get("template") else None
    template = where.read_text() if where and where.is_file() else ""
    has: set[str] = set()
    if template:
        lines = template.splitlines()
        out, skip = [line or lines[0]], False
        for ln in lines[1:]:
            m = re.match(r"^#{1,6}\s+(.+?)\s*$", ln)
            if m:
                key = next((k for k, pattern in PR_SECTIONS if re.search(pattern, m.group(1), re.I)), None)
                skip = bool(key and key not in has and filled[key])
                out.append(ln)
                if key and key not in has:
                    has.add(key)
                    if skip:
                        out += ["", filled[key], ""]  # the template's placeholder under it goes
                continue
            if not skip:
                out.append(ln)
    else:
        out = [line, "", filled["changes"]]
    if note.get("risk") == "high":
        for key, title in PR_EXTRA:
            if key not in has:
                out += ["", f"## {title}", "", filled[key] or "Not stated."]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip() + "\n"


def run_shell(cmd: str, cwd: Path) -> subprocess.CompletedProcess:
    """Run one publish command, through a shell: the commands are quoted for one, and `gh stack
    link` runs after a `cd`. The seam the tests replace."""
    try:
        return subprocess.run(cmd, shell=True, cwd=cwd, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                              timeout=SHIP_COMMAND_TIMEOUT)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, 124, "", f"timed out after {SHIP_COMMAND_TIMEOUT} s")


def ship_jobs(p: Project) -> list[dict]:
    import runmodel
    return [j for j in runmodel.jobs(runs_dir(p)) if j["kind"] == "ship"]


def _why(e: BaseException) -> str:
    if isinstance(e, SystemExit):
        return e.code if isinstance(e.code, str) else f"exited {e.code}"
    return f"{type(e).__name__}: {e}"


def _step(job, name: str, state: str, result: str | None = None) -> None:
    """Start a step of a job (`running`), or end its running one as done or failed, with `result`."""
    now = int(time.time() * 1000)
    steps = list(job.state().get("steps") or [])
    if state == "running":
        steps.append({"name": name, "state": "running", "startMs": now, "endMs": None, "result": None})
    else:
        for s in reversed(steps):
            if s.get("name") == name and s.get("state") == "running":
                s.update(state=state, endMs=now, result=result)
                break
    job.update(steps=steps)


def _fail(job, step: str, why: str) -> None:
    import runner
    _step(job, step, "failed", why.splitlines()[0])
    job.update(phase="failed", outcome="failed", error=why, finished=runner.now())
    job.log(f"{step} failed: {why.splitlines()[0]}")


def ship_build(p: Project, job) -> dict:
    """The build phase of a ship job: `stack build` for its tickets, in the job's folder. When a
    stack has commands it goes on to `publish`, or, for a job that `hold`s, waits for the person to
    confirm the exact commands (`ship --publish`); else it ends finished with what stopped. A job
    started with what the person `confirmed` (the board's Ship: each stack's commands as its plan
    showed them, `stacking.digest`) fails, pushing nothing, when a stack's built commands are not
    one of those. What `stack build` prints."""
    import runner
    import stacking
    st = job.state()
    _step(job, "build", "running")
    job.log("building the PR stacks")
    try:
        report = stack_report(p, "build", st.get("ids") or [], bool(st.get("squash")), job.dir)
    except BaseException as e:  # noqa: BLE001 - SystemExit too: the job says why it ended
        _fail(job, "build", _why(e))
        raise
    stacks = report["stacks"]
    tickets = [x for s in stacks for x in s["tickets"]]
    built = [x for x in tickets if x.get("status") == "built"]
    held = [x for x in tickets if x.get("status") != "built"]
    _step(job, "build", "done", f"{len(built)} built" + (f", {len(held)} not" if held else ""))
    changes = {"stacks": stacks, "built": report["built"], "warnings": report["warnings"], "mode": report["mode"],
               "link": report["link"]}
    confirmed = st.get("confirmed")
    if confirmed is not None and any(s.get("commands") for s in stacks):
        _step(job, "confirm", "running")
        changed = stacking.unconfirmed(stacks, list(confirmed))
        if changed:
            why = ("The stacks changed since the confirmation showed them, so nothing was pushed: "
                   + "; ".join(changed) + " would not run the commands it showed. Look at the plan and ship again.")
            job.update(**changes)
            _fail(job, "confirm", why)
            raise SystemExit(why)
        _step(job, "confirm", "done", "as confirmed")
    if any(s.get("commands") for s in stacks) and st.get("hold"):
        job.update(**changes, phase="waiting")
        job.log("built: confirm the push to publish")
    elif any(s.get("commands") for s in stacks):
        job.update(**changes, phase="publish")
        job.log("built: publishing")
    else:
        why = "Nothing can be published: " + "; ".join(f"{x['ref']} {x.get('reason') or x.get('status')}" for x in held)
        job.update(**changes, phase="finished", outcome="stopped", error=why, finished=runner.now())
        job.log("built nothing to publish")
    return report


def ship_publish(p: Project, job) -> dict:
    """The publish phase of a ship job the person confirmed: check that nothing moved since the
    build (`stacking.verify`), write each new pull request's body unless one was written after the
    build started, run each stack's commands in order (a stack stops at its first failure, the
    others go on), and mark every ticket whose pull request is open shipped and move it to review.
    {job, outcome (shipped, partial or failed), stacks [{tickets [{id, ref, pr}]}], failed, warnings}."""
    import stacking
    st = job.state()
    _step(job, "verify", "running")
    try:
        record = json.loads(Path(st["built"]).read_text())
    except (OSError, ValueError, KeyError, TypeError):
        record = None
    problems = stacking.verify(record) if isinstance(record, dict) else ["the build's record is gone; run ship again"]
    if problems:
        why = "Something changed since the build, so nothing was pushed:\n" + "\n".join(problems)
        _fail(job, "verify", why)
        raise SystemExit(why)
    _step(job, "verify", "done", "ok")
    try:
        return _publish(p, job, st)
    except BaseException as e:  # noqa: BLE001 - the job says why it ended
        _fail(job, "publish", _why(e))
        raise


def _publish(p: Project, job, st: dict) -> dict:
    import runner
    t = tracker_for(p)
    since = float(st.get("createdTs") or 0)
    plans = p.dir / "plans"
    plans.mkdir(parents=True, exist_ok=True)
    for s in st["stacks"]:
        for step in s.get("publish") or []:
            path = plans / f"{step['id']}.pr.md"
            if step["kind"] != "pr-create" or (path.is_file() and path.stat().st_mtime >= since):
                continue  # a body written after the build started (the ship skill's) wins
            note = p.dir / "handoffs" / f"{step['id']}.md"
            path.write_text(pr_body(p, read_handoff(note)) if note.is_file() else t.ref(step["id"]) + "\n")
    published: dict[str, str] = dict(st.get("published") or {})
    failed, warnings, out = [], [], []
    for n, s in enumerate(st["stacks"], 1):
        steps = s.get("publish") or []
        by_id = {x["id"]: x for x in s["tickets"]}
        if steps:
            _step(job, f"stack {n}", "running")
        for step in steps:
            job.log(f"$ {step['cmd']}")
            r = run_shell(step["cmd"], p.root)
            if r.returncode != 0:
                said = ((r.stderr or "") + (r.stdout or "")).strip()
                error = said[-1000:] or f"exited {r.returncode}"
                if "stale info" in said:
                    error += "\nThe remote branch moved since the build: run ship again."
                failed.append({"stack": n, "id": step["id"], "cmd": step["cmd"], "error": error})
                job.log(f"failed: {error.splitlines()[0]}")
                break
            if step["kind"] in ("pr-create", "pr-edit"):
                tid = step["id"]
                found = _PR_URL.search(r.stdout or "")
                url = found.group(0) if found else by_id.get(tid, {}).get("prUrl") or ""
                published[tid] = url
                job.update(published=published)
                ref = t.ref(tid)
                try:
                    for line in mark_note(p, tid, "shipped", url or None):
                        job.log(line)
                except SystemExit as e:
                    warnings.append(f"{ref}: its handoff note was not marked shipped: {_why(e)}")
                try:
                    job.log(move_ticket(p, tid, "review"))
                except (SystemExit, RuntimeError, OSError) as e:
                    warnings.append(f"{ref}: it was not moved to review: {_why(e) if isinstance(e, SystemExit) else e}")
        if steps:
            broke = next((f for f in failed if f["stack"] == n), None)
            _step(job, f"stack {n}", "failed" if broke else "done", broke["error"].splitlines()[0] if broke else "published")
        out.append({"tickets": [{"id": x["id"], "ref": x.get("ref") or t.ref(x["id"]), "pr": published.get(x["id"])}
                                for x in s["tickets"] if x.get("status") == "built"]})
    held = [x for s in st["stacks"] for x in s["tickets"] if x.get("status") != "built"]
    outcome = "failed" if not published else "partial" if failed or held else "shipped"
    job.update(phase="failed" if outcome == "failed" else "finished", outcome=outcome, failed=failed,
               warnings=list(st.get("warnings") or []) + warnings, finished=runner.now(),
               error=("; ".join(f["error"].splitlines()[0] for f in failed) or None))
    job.log(f"ship {outcome}: {len(published)} pull request(s)")
    return {"job": job.id, "outcome": outcome, "stacks": out, "failed": failed, "warnings": warnings}


def ship_through(p: Project, job) -> dict:
    """A ship job from its build to its end: the build, then, unless the job holds or nothing built,
    the publish. What the publish prints (with the build's warnings too), else what the build did."""
    report = ship_build(p, job)
    if job.state().get("phase") != "publish":
        return {**report, "job": job.id}
    result = ship_publish(p, job)
    return {**result, "warnings": list(report["warnings"]) + list(result["warnings"])}


def cmd_ship(a) -> None:
    """The ship skill's steps as a job: plan and build the stacks, then push and open the pull
    requests. Nothing is pushed that the person did not confirm: the board's Ship confirmation shows
    the stack plan and its commands (`stack plan`), and the ship skill holds the build to show the
    built commands before it publishes.

    ship [IDS] [--squash] [--detach]   build the PR stacks of the ready tickets (default: all) in a
                                       new `runs/ship-<time>` job, then check nothing moved and run
                                       each stack's exact commands; mark the tickets shipped and
                                       move them to review.
    ship [IDS] [--squash] --hold       only the build: it ends waiting, with each stack's exact
                                       commands.
    ship [IDS] ... --confirmed DIGEST  (repeated) the board's Ship: publish only when each stack the
                                       build gives commands for is one the person confirmed.
    ship --publish JOB [--detach]      publish a held job, the newest ship, as above.

    --detach starts the job in the background and prints {job, pid, log} at once."""
    import runner
    import stacking
    p = require_project(a.config)
    if a.job:  # the background half of --detach
        d = runs_dir(p) / a.job
        if not (d / runner.JOB_FILE).is_file():
            raise SystemExit(f"No ship job {a.job}.")
        job = runner.Job(d)
        _wait(lambda: job.state().get("pid") == os.getpid())  # the parent records this process first
        job.update(pid=os.getpid())
        phase = job.state().get("phase")
        if phase == "build":
            ship_through(p, job)
        elif phase == "publish":
            ship_publish(p, job)
        else:
            raise SystemExit(f"Ship job {a.job} has nothing to do ({phase}).")
        return
    if a.publish:
        if a.ids or a.squash or a.hold or a.confirmed:
            raise SystemExit("--publish takes only the job: its tickets and squash were set by its build.")
        jobs = ship_jobs(p)
        found = next((j for j in jobs if j["id"] == a.publish), None)
        if found is None:
            raise SystemExit(f"No ship job {a.publish}.")
        if found is not jobs[-1]:
            raise SystemExit(f"Ship job {a.publish} is not the newest ship ({jobs[-1]['id']}); run ship again.")
        if found["state"] != "waiting":
            raise SystemExit(f"Ship job {a.publish} is not waiting to be published ({found['state']}).")
        job = runner.Job(runs_dir(p) / a.publish)
        job.update(phase="publish", pid=os.getpid())  # claimed: a second publish is refused
        if a.detach:
            pid = detach(p, ["ship", "--job", job.id], job.dir)
            job.update(pid=pid)
            print(json.dumps({"job": job.id, "pid": pid, "log": str(job.dir / "log.txt")}))
            return
        result = ship_publish(p, job)
        print_json(result)
        if result["outcome"] == "failed":
            raise SystemExit(1)
        return
    t = tracker_for(p)
    wanted = list(dict.fromkeys(t.norm_id(x) for x in a.ids))
    ready = {h["id"] for h in handoffs(p) if h.get("status") == "ready"}
    if not ready:
        raise SystemExit("No ready tickets to ship.")
    not_ready = [i for i in wanted if i not in ready]
    if not_ready:
        raise SystemExit(f"{t.ref(not_ready[0])} is not ready to ship.")
    if any(j["state"] == "running" for j in ship_jobs(p)):
        raise SystemExit("A ship is already running; wait for it to finish.")
    job = runner.Job(stacking.new_job_dir(p.dir))
    job.update(id=job.id, kind="ship", created=runner.now(), createdTs=time.time(), ids=wanted, squash=bool(a.squash),
               hold=bool(a.hold), confirmed=a.confirmed, pid=os.getpid(), phase="build", steps=[], published={}, failed=[])
    job.log(f"ship {job.id}: " + (" ".join(t.ref(i) for i in wanted) or "every ready ticket"))
    if a.detach:
        pid = detach(p, ["ship", "--job", job.id], job.dir)
        job.update(pid=pid)
        print(json.dumps({"job": job.id, "pid": pid, "log": str(job.dir / "log.txt")}))
        return
    result = ship_through(p, job)
    print_json(result)
    if result.get("outcome") == "failed":
        raise SystemExit(1)


def _write_stop(run_dir: Path, tickets: list[str] | None) -> None:
    """The request the runner's watcher reads. A whole-run stop replaces a ticket stop; a second
    ticket is added. The file is replaced atomically, and the watcher renames it away as it reads."""
    path = run_dir / "stop.json"
    prev = None
    if path.is_file():
        try:
            prev = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            prev = None
    if tickets is None or (isinstance(prev, dict) and prev.get("tickets") is None and prev):
        req: dict = {"tickets": None}
    else:
        have = prev.get("tickets") if isinstance(prev, dict) else None
        req = {"tickets": sorted({*(str(t) for t in (have or [])), *tickets})}
    tmp = path.with_name("stop.json.tmp")
    tmp.write_text(json.dumps(req))
    tmp.replace(path)


def cmd_stop(a) -> None:
    """Stop a run, or one ticket's chain, by asking the runner. It ends those agent processes,
    marks the tickets stopped, and leaves the run resumable. It does not edit a run whose runner
    is already gone: that run is already stopped."""
    import runner
    p = require_project(a.config)
    d = runs_dir(p)
    runs = [x.name for x in sorted((x for x in d.iterdir() if (x / "run.json").is_file()) if d.is_dir() else [],
                                   key=lambda x: (x / "run.json").stat().st_mtime)]
    if not runs:
        raise SystemExit("No runs yet.")
    run_id = a.run or runs[-1]
    path = d / run_id / "run.json"
    if not path.is_file():
        raise SystemExit(f"No run {run_id}; runs: {', '.join(runs[-5:])}")
    state = json.loads(path.read_text())
    live = runner.liveness(path.parent, state)
    if live == "finished":
        raise SystemExit(f"Run {run_id} has finished.")
    if live == "stopped" or not runner.pid_alive(state.get("pid")):
        raise SystemExit(f"Run {run_id} is already stopped. Resume with `supersprint.py run --resume {run_id} --detach`.")
    tickets = None
    if a.ticket:
        tid = tracker_for(p).norm_id(a.ticket)
        known = state.get("tickets") or {}
        if tid not in known:
            raise SystemExit(f"Ticket {a.ticket} is not in run {run_id}.")
        st = known[tid]
        if st.get("stage") in ("done", "stopped", "planned") and st.get("status") in ("ready", "needs-human", "deferred", "stopped", "planned"):
            raise SystemExit(f"{st.get('ref', tid)} has already finished ({st.get('status') or st.get('stage')}).")
        tickets = [tid]
    _write_stop(path.parent, tickets)
    try:
        os.kill(int(state["pid"]), signal.SIGUSR1)  # wakes the watcher; the file is what it acts on
    except OSError as e:
        raise SystemExit(f"Could not signal the runner ({state.get('pid')}): {e}") from e
    print(json.dumps({"run": run_id, "stopping": "all" if tickets is None else tickets[0]}))


MAX_ANSWER = 2000  # characters in an answer to a planner
ANSWER_WAIT = 5.0  # seconds `answer` waits for a live runner to take the answer, or an old one to leave


def _wait(until, seconds: float = ANSWER_WAIT, step: float = 0.1) -> bool:
    end = time.monotonic() + seconds
    while True:
        if until():
            return True
        if time.monotonic() >= end:
            return False
        time.sleep(step)


def cmd_answer(a) -> None:
    """Answer the planner's question a ticket of a run waits on. The answer goes into the run folder
    (`<id>.answers.json`), and the ticket is planned again with it: a live runner picks it up itself;
    a stopped run is resumed; a finished run runs that ticket alone again (`run --only`), so the other
    tickets' handoff notes stay as they are. The ticket id must be one of the run's."""
    import runner
    p = require_project(a.config)
    d = runs_dir(p)
    if _is_plan_job(d, a.run):
        return answer_plan_job(p, a)
    if a.ticket is None:
        raise SystemExit("Name the ticket whose question this answers: answer RUN TICKET -- TEXT.")
    runs = {x.name for x in d.iterdir() if (x / "run.json").is_file()} if d.is_dir() else set()
    if a.run not in runs:
        raise SystemExit(f"No run {a.run}.")
    run_dir = d / a.run
    state = json.loads((run_dir / "run.json").read_text())
    tid = tracker_for(p).norm_id(a.ticket)
    known = state.get("tickets") or {}
    if tid not in known:
        raise SystemExit(f"Ticket {a.ticket} is not in run {a.run}.")
    ref = known[tid].get("ref") or tid
    text = _answer_text(a.text)
    question = runner.open_question(run_dir, tid, state)
    if question is None:
        raise SystemExit(f"{ref} has no planner's question to answer.")
    live = runner.liveness(run_dir, state)
    if question["answer"] and live in ("running", "quiet"):
        raise SystemExit(f"{ref} is answered already; its planner picks the answer up.")
    runner.add_answer(run_dir, tid, question, text)
    read = lambda: json.loads((run_dir / "run.json").read_text())  # noqa: E731
    status = lambda st: ((st.get("tickets") or {}).get(tid) or {}).get("status")  # noqa: E731
    if live in ("running", "quiet"):
        if _wait(lambda: status(read()) != "needs-human" or bool(read().get("finished"))
                 or not runner.pid_alive(read().get("pid"))):
            state = read()
            if status(state) != "needs-human":
                print(json.dumps({"run": a.run, "ticket": tid, "answered": True, "taken": True}))
                return
            live = "finished" if state.get("finished") else "stopped"  # it ended before it saw the answer
        else:
            print(json.dumps({"run": a.run, "ticket": tid, "answered": True, "taken": False}))
            return
    run = runner.Run.load(run_dir)
    _wait(lambda: not runner.pid_alive(read().get("pid")))  # a runner that just finished may still be leaving
    if live == "finished":
        run.update(finished=None, only=[tid])  # it runs again: the board must not offer the answer twice
        started = detach_run(p, run, ["--only", tid])
    else:
        started = detach_run(p, run, ["--only", tid] if isinstance(read().get("only"), list) else [])
    print(json.dumps({**started, "ticket": tid, "answered": True, "taken": False}))


def _answer_text(raw: str | None) -> str:
    text = (raw or "").strip()
    if not text:
        raise SystemExit("Type an answer first.")
    if "\x00" in text or len(text) > MAX_ANSWER:
        raise SystemExit(f"An answer is plain text of at most {MAX_ANSWER} characters.")
    return text


# --- plan jobs: a planner drafts tickets, the person decides on each ----------------------------------
#
# `plan BRIEF` starts a job in `runs/plan-<time>/` (job.json, `runner.Job`, of kind plan; never a
# run.json). One planner agent reads the project brief, the Backlog and Ready tickets and the person's
# brief, and its drafts go to `drafts.json` ({id: draft-N, title, why, description, labels, blockedBy,
# replaces}), capped and checked here: the agent's text is untrusted. A planner that needs a decision
# asks one question (job.json's `question`, phase `waiting`); `answer JOB -- TEXT` records the reply in
# `plan.answers.json` (`runner.add_answer`, as for a ticket) and starts the job again, which plans under
# `plana<k>` with every answer in its prompt, so a replay reads the cached result. Once the job has
# finished, `draft JOB ID accept|edit|drop` records the person's decision in `decisions.json`, which only
# this CLI writes, and `draft JOB --add` adds the accepted drafts to the tracker's backlog, recording each
# new ticket against its draft as it goes, so a rerun adds nothing twice.

MAX_DRAFTS = 12
MAX_WHY = 500
MAX_OPTIONS = 4
DRAFT_ID = re.compile(r"draft-([0-9]+)")
DRAFT_VERBS = ("accept", "drop", "edit")


def _is_plan_job(d: Path, job_id: str | None) -> bool:
    import runner
    if not job_id or "/" in job_id or job_id in (".", ".."):
        return False
    return runner.Job(d / job_id).state().get("kind") == "plan" if (d / job_id / runner.JOB_FILE).is_file() else False


def plan_jobs(p: Project) -> list[dict]:
    import runmodel
    return [j for j in runmodel.jobs(runs_dir(p)) if j["kind"] == "plan"]


def _line(text, cap: int) -> str:
    """Untrusted text as one line of at most `cap` characters."""
    return " ".join(str(text or "").replace("\x00", "").split())[:cap]


def normalize_drafts(raw, on_board: set[str], backlog: set[str], norm: Callable[[str], str]) -> list[dict]:
    """The planner's drafts as the job keeps them: at most MAX_DRAFTS, each `draft-<its place>`, with a
    one-line title (a draft without one is left out), capped text and labels, `blockedBy` only other
    drafts it kept or tickets on the board, and `replaces` only a Backlog ticket no earlier draft took."""
    items = [x for x in (raw if isinstance(raw, list) else [])[:MAX_DRAFTS]]
    kept = {f"draft-{i}" for i, x in enumerate(items, 1) if isinstance(x, dict) and _line(x.get("title"), MAX_TITLE)}
    out, taken = [], set()
    for i, x in enumerate(items, 1):
        did = f"draft-{i}"
        if did not in kept:
            continue
        blockers = []
        for b in x.get("blockedBy") if isinstance(x.get("blockedBy"), list) else []:
            if not isinstance(b, str) or not b.strip():
                continue
            m = DRAFT_ID.fullmatch(b.strip().lower())
            if m:
                bid = f"draft-{int(m.group(1))}"
                if bid in kept and bid != did:
                    blockers.append(bid)
            elif norm(b.strip()) in on_board:
                blockers.append(norm(b.strip()))
        replaces = x.get("replaces")
        replaces = norm(replaces.strip()) if isinstance(replaces, str) and replaces.strip() else None
        if replaces not in backlog or replaces in taken:
            replaces = None
        if replaces:
            taken.add(replaces)
        labels = [_line(lb, MAX_LABEL) for lb in (x.get("labels") if isinstance(x.get("labels"), list) else [])
                  if isinstance(lb, str)]
        out.append({"id": did, "title": _line(x.get("title"), MAX_TITLE), "why": _line(x.get("why"), MAX_WHY),
                    "description": str(x.get("description") or "").replace("\x00", "")[:MAX_DESC],
                    "labels": list(dict.fromkeys(lb for lb in labels if lb))[:MAX_LABELS],
                    "blockedBy": list(dict.fromkeys(blockers)), "replaces": replaces})
    return out


def _write_json(path: Path, data) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path, kind: type):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return kind()
    return data if isinstance(data, kind) else kind()


def draft_tickets(p: Project, s: Snapshot) -> tuple[str, set[str], set[str]]:
    """What a planner reads of the board: the Backlog and Ready tickets, one line each; every id on
    the board; and the Backlog's ids, which a draft may rewrite."""
    t = s.tracker
    ready = p.config["tracker"]["columns"]["ready"]
    backlog = backlog_column(p)
    shown = [c for c in s.board.cards if c["status"] in (ready, backlog)]
    lines = [f"- {t.ref(c['id'])}: {_line(c['name'], MAX_TITLE)}"
             + (f" [{', '.join(_line(x, MAX_LABEL) for x in c.get('labels') or [])}]" if c.get("labels") else "")
             + (" (Backlog)" if c["status"] == backlog else " (Ready)") for c in shown]
    return ("\n".join(lines) or "(none)", {c["id"] for c in s.board.cards},
            {c["id"] for c in s.board.cards if backlog and c["status"] == backlog})


def plan_through(p: Project, job) -> dict:
    """A plan job's planner call, and what follows from its answer: the job waits on its question, or
    its drafts go to drafts.json and it finishes. The job's state at the end."""
    import adapters
    import runmodel
    import runner
    st = job.state()
    answers = runner.read_answers(job.dir, "plan")
    label = f"plana{len(answers)}" if answers else "plan"
    _step(job, label, "running")
    try:
        s = snapshot(p)
        (p.dir / "brief.md").write_text(brief(p, s))
        tickets, on_board, backlog = draft_tickets(p, s)
        cached = job.dir / f"{label}.json"
        if cached.is_file():
            result = json.loads(cached.read_text())
            result.pop("usage", None)
        else:
            tool = p.config["agents"].get("plan") or p.config["agents"].get("default") or "claude"
            prompt = runner.render("draft", briefPath=str(p.dir / "brief.md"), brief=st.get("brief") or "", tickets=tickets,
                                   knowledgeNote=runner.knowledge_index_note(run_project(p)["knowledgeIndex"]),
                                   answersNote=runner.answers_note(answers, "drafting these tickets"))
            (job.dir / f"{label}.prompt.md").write_text(prompt)
            job.log(f"{label} ({tool})")
            result = adapters.run_agent(tool=tool, prompt=prompt, schema=runner.SCHEMAS["drafts"], cwd=p.root, mode="read",
                                        model=p.config["agentModels"].get(tool), extra_args=p.config["agentArgs"].get(tool),
                                        timeout=p.config["agentTimeoutMinutes"] * 60, log_path=job.dir / f"{label}.log")
            usage = result.pop("usage", None)
            cached.write_text(json.dumps({**result, "usage": usage} if usage else result, indent=2))
            if isinstance(usage, dict):
                had = job.state().get("usage") or {}
                cost = usage.get("costUsd") if runmodel.is_num(usage.get("costUsd")) else None
                job.update(usage={"tokens": (had.get("tokens") or 0) + runmodel.tokens_of(usage),
                                  "costUsd": (had.get("costUsd") or 0) + cost if cost is not None else had.get("costUsd")})
        if not isinstance(result, dict):
            raise RuntimeError("The planner gave no answer.")
        if result.get("feasible") is False:
            text = str(result.get("question") or result.get("summary") or "").replace("\x00", "").strip()[:MAX_ANSWER]
            if not text:
                raise RuntimeError("The planner could not draft and asked nothing.")
            options = [_line(o, 200) for o in result.get("options") or [] if isinstance(o, str) and _line(o, 200)][:MAX_OPTIONS]
            _step(job, label, "done", "asked a question")
            job.log(f"{label} asks: {text.splitlines()[0]}")
            return job.update(phase="waiting", question={"text": text, "options": options, "plan": label})
        drafts = normalize_drafts(result.get("drafts"), on_board, backlog, s.tracker.norm_id)
        _write_json(job.dir / "drafts.json", drafts)
        _step(job, label, "done", f"{len(drafts)} draft{'' if len(drafts) == 1 else 's'}")
        job.log(f"{label}: {len(drafts)} draft(s)")
        return job.update(phase="finished", outcome="drafted", finished=runner.now(), question=None,
                          summary=_line(result.get("summary"), MAX_WHY))
    except BaseException as e:  # noqa: BLE001 - SystemExit too: whatever went wrong is the job's error
        _fail(job, label, _why(e))
        if not isinstance(e, Exception):
            raise
        return job.state()


def cmd_plan(a) -> None:
    """A plan job: one planner drafts the tickets that deliver a brief, for the person to accept, edit
    or drop on the board (`draft`).

    plan [--detach] -- BRIEF   start a plan job in a new `runs/plan-<time>` folder; --detach runs it
                               in the background and prints {job, pid, log} at once"""
    import runner
    import stacking
    p = require_project(a.config)
    if a.job:  # the background half of --detach, and of an answer
        d = runs_dir(p)
        if not _is_plan_job(d, a.job):
            raise SystemExit(f"No plan job {a.job}.")
        job = runner.Job(d / a.job)
        _wait(lambda: job.state().get("pid") == os.getpid())  # the parent records this process first
        job.update(pid=os.getpid())
        if job.state().get("phase") != "plan":
            raise SystemExit(f"Plan job {a.job} has nothing to do ({job.state().get('phase')}).")
        plan_through(p, job)
        return
    text = (a.brief or "").strip()
    if not text or len(text) > MAX_BRIEF or "\x00" in text:
        raise SystemExit(f"A brief is text of 1 to {MAX_BRIEF} characters.")
    busy = next((j for j in plan_jobs(p) if j["state"] in ("running", "waiting")), None)
    if busy:
        raise SystemExit(f"Plan job {busy['id']} is still {busy['state']}; " +
                         ("answer its question first." if busy["state"] == "waiting" else "wait for it to finish."))
    job = runner.Job(stacking.new_job_dir(p.dir, "plan"))
    job.update(id=job.id, kind="plan", created=runner.now(), createdTs=time.time(), brief=text, pid=os.getpid(),
               phase="plan", steps=[], usage={"tokens": 0, "costUsd": None}, outcome=None, finished=None, error=None,
               question=None)
    job.log(f"plan {job.id}: {_line(text, 120)}")
    if a.detach:
        pid = detach(p, ["plan", "--job", job.id], job.dir)
        job.update(pid=pid)
        print(json.dumps({"job": job.id, "pid": pid, "log": str(job.dir / "log.txt")}))
        return
    st = plan_through(p, job)
    print_json({"job": job.id, "phase": st.get("phase"), "outcome": st.get("outcome"), "question": st.get("question"),
                "drafts": _read_json(job.dir / "drafts.json", list), "error": st.get("error")})
    if st.get("phase") == "failed":
        raise SystemExit(1)


def answer_plan_job(p: Project, a) -> None:
    """`answer JOB -- TEXT` for a plan job waiting on its planner's question: record the answer and
    start the job again, which plans with it."""
    import runner
    if a.ticket is not None:
        raise SystemExit(f"Plan job {a.run} has no tickets: answer {a.run} -- TEXT.")
    text = _answer_text(a.text)
    job = runner.Job(runs_dir(p) / a.run)
    st = job.state()
    q = st.get("question")
    if st.get("phase") != "waiting" or not isinstance(q, dict) or not q.get("text") or not q.get("plan"):
        raise SystemExit(f"Plan job {a.run} has no question to answer.")
    runner.add_answer(job.dir, "plan", q, text)
    job.update(phase="plan", pid=os.getpid())  # claimed: a second answer is refused
    job.log(f"answered: {_line(text, 120)}")
    pid = detach(p, ["plan", "--job", job.id], job.dir)
    job.update(pid=pid)
    print(json.dumps({"job": job.id, "pid": pid, "answered": True}))


def _drafts_of(job) -> tuple[list[dict], dict]:
    """A finished plan job's drafts and the decisions on them, or SystemExit when it has none yet."""
    st = job.state()
    if st.get("phase") != "finished" or st.get("outcome") != "drafted":
        raise SystemExit(f"Plan job {job.id} has no drafts to decide on yet ({st.get('phase') or 'unknown'}).")
    drafts = [d for d in _read_json(job.dir / "drafts.json", list) if isinstance(d, dict) and d.get("id")]
    return drafts, _read_json(job.dir / "decisions.json", dict)


def _decided(d: dict, decision: dict) -> dict:
    """A draft with the person's edits in place."""
    return {**d, **{k: decision[k] for k in ("title", "description", "labels") if k in decision}}


def add_drafts(p: Project, job) -> dict:
    """Add a plan job's accepted drafts to the tracker's backlog, those a draft blocks after the drafts
    it waits for; a draft that `replaces` a ticket still in the Backlog rewrites it instead. Each new
    ticket is recorded on its draft as soon as it exists. {added, rewritten, warnings}."""
    drafts, decisions = _drafts_of(job)
    t, column = creating(p)
    by = {d["id"]: d for d in drafts}
    status = lambda did: (decisions.get(did) or {}).get("status") or "proposed"  # noqa: E731
    made = {did: x["ticket"]["id"] for did, x in decisions.items()
            if isinstance(x, dict) and isinstance(x.get("ticket"), dict) and x["ticket"].get("id")}
    todo = [d for d in drafts if status(d["id"]) in ("accepted", "edited") and d["id"] not in made]
    if not todo:
        raise SystemExit("No accepted drafts to add.")
    cards = t.fetch().cards
    on_board = {c["id"] for c in cards}
    in_backlog = {c["id"] for c in cards if c.get("status") == column}
    warnings: list[str] = []
    final = {}
    for d in todo:
        title, desc, labels = check_ticket(*(_decided(d, decisions.get(d["id"]) or {})[k] for k in ("title", "description", "labels")))
        final[d["id"]] = {"title": title, "desc": desc, "labels": labels}
    going = {d["id"] for d in todo}
    waits: dict[str, list[str]] = {}
    for d in todo:
        waits[d["id"]] = []
        for b in d.get("blockedBy") or []:
            if b in going:
                waits[d["id"]].append(b)
            elif DRAFT_ID.fullmatch(b) and b not in made:
                warnings.append(f"{d['id']} waits for {b}, which is not accepted: it is added without that blocker.")
            elif not DRAFT_ID.fullmatch(b) and b not in on_board:
                warnings.append(f"{d['id']} waits for {t.ref(b)}, which is no longer on the board: it is left out.")
    order: list[str] = []
    left = [d["id"] for d in todo]
    while left:
        free = [did for did in left if all(b in order for b in waits[did])]
        if not free:
            raise SystemExit("These drafts wait for each other: " + ", ".join(left) + ". Edit or drop one first.")
        order += free
        left = [did for did in left if did not in free]
    added, rewritten = [], []
    for did in order:
        d, f = by[did], final[did]
        blockers = []
        for b in d.get("blockedBy") or []:
            if DRAFT_ID.fullmatch(b):
                if b in made:
                    blockers.append(made[b])
            elif b in on_board:
                blockers.append(b)
        blockers = list(dict.fromkeys(blockers))
        replaces = d.get("replaces")
        if replaces and replaces in in_backlog:
            got = t.rewrite(replaces, f["title"], f["desc"], f["labels"], [b for b in blockers if b != replaces])
            rewritten.append({"draft": did, "id": got["id"], "ref": got["ref"]})
        else:
            if replaces:
                warnings.append(f"{did} rewrites {t.ref(replaces)}, which left the Backlog: it is added as a new ticket.")
            got = t.create(f["title"], f["desc"], f["labels"], blockers, column)
            added.append({"draft": did, "id": got["id"], "ref": got["ref"]})
        made[did] = got["id"]
        decisions = _read_json(job.dir / "decisions.json", dict)
        decisions[did] = {**(decisions.get(did) or {"status": "accepted"}), "ticket": {"id": got["id"], "ref": got["ref"]}}
        _write_json(job.dir / "decisions.json", decisions)
    job.log(f"added {len(added)} ticket(s), rewrote {len(rewritten)}")
    return {"job": job.id, "added": added, "rewritten": rewritten, "warnings": warnings, "column": column}


def cmd_draft(a) -> None:
    """Decide on a finished plan job's drafts, or add the accepted ones to the tracker.

    draft JOB ID accept|drop             accept or drop a draft
    draft JOB ID edit [--title=T] [--desc=D] [--label=L]...
                                         change it (an edited draft is accepted); `--label=` alone clears its labels
    draft JOB --add                      add the accepted drafts to the backlog; prints {added, rewritten, warnings}"""
    import runner
    p = require_project(a.config)
    d = runs_dir(p)
    if not _is_plan_job(d, a.job):
        raise SystemExit(f"No plan job {a.job}.")
    job = runner.Job(d / a.job)
    if a.add:
        if a.draft or a.verb or a.title is not None or a.desc is not None or a.label is not None:
            raise SystemExit("--add takes only the job.")
        print(json.dumps(add_drafts(p, job), ensure_ascii=False))
        return
    if not a.draft or a.verb not in DRAFT_VERBS:
        raise SystemExit("Say what to do with which draft: draft JOB ID accept|drop|edit, or draft JOB --add.")
    if a.verb != "edit" and (a.title is not None or a.desc is not None or a.label is not None):
        raise SystemExit("Only edit takes --title, --desc and --label.")
    drafts, decisions = _drafts_of(job)
    draft = next((x for x in drafts if x["id"] == a.draft), None)
    if draft is None:
        raise SystemExit(f"Plan job {a.job} has no draft {a.draft}.")
    have = decisions.get(draft["id"]) if isinstance(decisions.get(draft["id"]), dict) else {}
    if have.get("ticket"):
        raise SystemExit(f"{draft['id']} was added as {have['ticket'].get('ref')} already.")
    edits = {k: have[k] for k in ("title", "description", "labels") if k in have}
    if a.verb == "edit":
        if a.title is None and a.desc is None and a.label is None:
            raise SystemExit("Edit takes --title, --desc or --label.")
        merged_ = _decided(draft, edits)
        title, desc, labels = check_ticket(merged_["title"] if a.title is None else a.title,
                                           merged_["description"] if a.desc is None else a.desc,
                                           merged_["labels"] if a.label is None else a.label)
        edits = {"title": title, "description": desc, "labels": labels}
        decision = {"status": "edited", **edits}
    elif a.verb == "accept":
        decision = {"status": "edited" if edits else "accepted", **edits}
    else:
        decision = {"status": "dropped", **edits}
    decisions[draft["id"]] = decision
    _write_json(job.dir / "decisions.json", decisions)
    print(json.dumps({"job": job.id, "draft": draft["id"], **decision}, ensure_ascii=False))


def cmd_status(a) -> None:
    import runner
    p = require_project(a.config)
    d = runs_dir(p)
    runs = [x.name for x in sorted((x for x in d.iterdir() if (x / "run.json").is_file()) if d.is_dir() else [],
                                   key=lambda x: (x / "run.json").stat().st_mtime)]  # newest last, whatever the names
    if not runs:
        raise SystemExit("No runs yet.")
    run_id = a.run or runs[-1]
    path = d / run_id / "run.json"
    if not path.is_file():
        raise SystemExit(f"No run {run_id}; runs: {', '.join(runs[-5:])}")
    state = json.loads(path.read_text())
    state["liveness"] = runner.liveness(d / run_id, state)
    if state["liveness"] == "quiet":
        state["quietMinutes"] = int((time.time() - (runner.last_change(d / run_id) or time.time())) // 60)
    if a.json:
        state.pop("prepared", None)
        print(json.dumps(state, indent=2))
    else:
        print(runner.status_text(state))


def cmd_snapshot(a) -> None:
    """The run's snapshot as JSON (runmodel): the newest run by default. The runner's file when it
    has one, brought up to now; built on demand otherwise."""
    import runmodel
    p = require_project(a.config)
    d = runs_dir(p)
    runs = [x.name for x in sorted((x for x in d.iterdir() if (x / "run.json").is_file()) if d.is_dir() else [],
                                   key=lambda x: (x / "run.json").stat().st_mtime)]  # newest last, whatever the names
    if not runs:
        raise SystemExit("No runs yet.")
    run_id = a.run or runs[-1]
    if not (d / run_id / "run.json").is_file():
        raise SystemExit(f"No run {run_id}; runs: {', '.join(runs[-5:])}")
    snap = runmodel.read(d / run_id, runmodel.clock())
    if snap is None:
        raise SystemExit(f"Run {run_id} cannot be read: its run.json is damaged.")
    try:
        print(json.dumps(snap, indent=2, ensure_ascii=False))
    except UnicodeEncodeError:  # a stdout that is not UTF-8: the same JSON, escaped
        print(json.dumps(snap, indent=2))


FACTORY_PART_TIMEOUT = 30  # seconds for each CLI call the factory and board views make: the tracker, gh
# What `tickets --all` and `stack plan` exit with when there is simply nothing: an empty part, not an error.
FACTORY_EMPTY = {"The board has no tickets.": [], "No ready tickets to ship.": {"stacks": []}}


def cli_parts(p: Project, argvs: list[list[str]]) -> list[tuple[object, str | None]]:
    """This CLI's own commands, run side by side: (the JSON each printed, None) or (None, why it
    failed). One that fails or takes too long only loses its own part; one that says there is
    simply nothing (FACTORY_EMPTY) gives an empty part."""
    from concurrent.futures import ThreadPoolExecutor
    base = [sys.executable, str(Path(__file__).resolve()), "--config", str(p.dir / "config.json")]

    def part(argv: list[str]):
        try:
            done = subprocess.run([*base, *argv], cwd=p.root, capture_output=True, text=True,
                                  timeout=FACTORY_PART_TIMEOUT, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired) as e:
            return None, f"`{' '.join(argv)}`: {e}"
        if done.returncode != 0:
            said = (done.stderr or done.stdout).strip()
            if said in FACTORY_EMPTY:
                return FACTORY_EMPTY[said], None
            if said.startswith("Traceback"):  # a crash: its last line says what went wrong
                said = said.splitlines()[-1].strip()
            return None, f"`{' '.join(argv)}`: {said or 'failed'}"
        try:
            return json.loads(done.stdout), None
        except ValueError:
            return None, f"`{' '.join(argv)}`: not JSON"

    with ThreadPoolExecutor(len(argvs)) as pool:
        return list(pool.map(part, argvs))


def print_json(data) -> None:
    try:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    except UnicodeEncodeError:  # a stdout that is not UTF-8: the same JSON, escaped
        print(json.dumps(data, indent=2))


def cmd_factory(a) -> None:
    """The factory view as JSON (runmodel.factory): the board, past runs and the ship list. The board
    and the ship list come from this CLI's own `tickets --all`, `handoffs` and `stack plan`, run side
    by side; one that fails or takes too long leaves its part empty and is named in `errors`."""
    import runmodel
    p = require_project(a.config)
    tickets, notes, stack = cli_parts(p, [["tickets", "--all"], ["handoffs"], ["stack", "plan"]])
    now = runmodel.clock()
    snaps = runmodel.snapshots(runs_dir(p), now)
    out = runmodel.factory(tickets[0] if isinstance(tickets[0], list) else None,
                           notes[0] if isinstance(notes[0], list) else None,
                           stack[0] if isinstance(stack[0], dict) else None, snaps, now)
    out["errors"] = [e for _, e in (tickets, notes, stack) if e]
    print(json.dumps(out, indent=2, ensure_ascii=False))


SPRINT_LINE = re.compile(r"^\*\*Sprint:\*\*\s*(.+?)\s*\((\d{4}-\d\d-\d\d)\s+to\s+(\d{4}-\d\d-\d\d)\)\s*$", re.M)
GOAL_LINE = re.compile(r"^\*\*Goal:\*\*\s*(.+?)\s*$", re.M)


def sprint_of(p: Project) -> dict:
    """The sprint sprint.md names: {name, start, end, goal}, each null when it says nothing (or is
    still the template)."""
    text = read_capped(p.dir / "sprint.md", 100_000, optional=True)
    m, goal = SPRINT_LINE.search(text), GOAL_LINE.search(text)
    name = m.group(1) if m else None
    return {"name": (f"Sprint {name}" if name and name.isdigit() else name),
            "start": m.group(2) if m else None, "end": m.group(3) if m else None,
            "goal": goal.group(1) if goal else None}


def board_inputs(p: Project) -> dict:
    """What the board reads besides the runs: {cards, notes, stack, project, errors}. The tracker's
    cards, the ship notes and the stack plan come from this CLI's own `tickets --board`, `handoffs`
    and `stack plan`, run side by side; one that fails is None and is named in `errors`."""
    cards, notes, stack = cli_parts(p, [["tickets", "--board"], ["handoffs"], ["stack", "plan"]])
    cfg = p.config
    return {"cards": cards[0] if isinstance(cards[0], list) else None,
            "notes": notes[0] if isinstance(notes[0], list) else None,
            "stack": stack[0] if isinstance(stack[0], dict) else None,
            "project": {"name": cfg["name"] or p.repo_name, "repo": cfg["repo"], "base": cfg["base"],
                        "sprint": sprint_of(p), "checks": list(cfg["checks"]), "tracker": tracker_info(p)},
            "errors": [e for _, e in (cards, notes, stack) if e]}


def tracker_info(p: Project) -> dict:
    """What the board knows of the tracker: {kind, create, backlog}. `create` is why it can't add a
    ticket (None: it can), `backlog` the column new tickets go to (None: none is set)."""
    kind = p.config["tracker"].get("type") or ""
    try:
        reason = tracker_for(p).cannot_create()
    except SystemExit as e:
        reason = str(e)
    return {"kind": kind, "create": reason, "backlog": backlog_column(p)}


def cmd_board(a) -> None:
    """The board as JSON (boardmodel, shape board-1): what the dashboard's board draws, from
    `board_inputs` and the runs, read from their folders with the checks and review rounds of the
    newest run's tickets that need you. With --inputs, only what it reads besides the runs: the
    dashboard reads that on a slow cadence and the runs itself."""
    import boardmodel
    import runmodel
    p = require_project(a.config)
    got = board_inputs(p)
    if a.inputs:
        print_json(got)
        return
    now = runmodel.clock()
    snaps, checks, details, questions = boardmodel.gather(runs_dir(p), now)
    out = boardmodel.board(got["cards"], got["notes"], got["stack"], snaps, checks, details, got["project"], now,
                           questions=questions, jobs=runmodel.jobs(runs_dir(p)))
    out["errors"] = got["errors"]
    print_json(out)


def cmd_detail(a) -> None:
    """The detail of a ticket of a run, or of one of its agents, as JSON (runmodel.Detailer): what
    the drill-down shows. The names only select among the run's tickets and files."""
    import runmodel
    p = require_project(a.config)
    d = runs_dir(p)
    runs = runmodel.runs(d)
    if a.run not in runs:
        raise SystemExit(f"No run {a.run}; runs: {', '.join(runs[-5:]) or 'none yet'}")
    snap = runmodel.read(d / a.run, runmodel.clock())
    if snap is None:
        raise SystemExit(f"Run {a.run} cannot be read: its run.json is damaged.")
    row = next((t for t in snap["tickets"] if t["id"] == a.ticket), None)
    if row is None:
        raise SystemExit(f"No ticket {a.ticket} in run {a.run}; tickets: {', '.join(t['id'] for t in snap['tickets'])}")
    found = runmodel.detail(d / a.run, snap, a.ticket, a.agent, snap["nowMs"])
    if found is None:
        raise SystemExit(f"No agent {a.agent} for {row['ref']} in run {a.run}.")
    try:
        print(json.dumps(found, indent=2, ensure_ascii=False))
    except UnicodeEncodeError:  # a stdout that is not UTF-8: the same JSON, escaped
        print(json.dumps(found, indent=2))


def cmd_serve(a) -> None:
    """The web dashboard for this project (dashboard.py): the one already running, or a new one in
    the foreground (--detach: in the background). --stop ends it."""
    import dashboard
    p = require_project(a.config)
    if a.stop:
        print(dashboard.stop(p.dir))
        return
    if a.detach or dashboard.live_record(p.dir):
        got = start_dashboard(p, a.port, open_page=not a.no_open)
        print(f"supersprint dashboard (pid {got['pid']}, stop it with `supersprint.py serve --stop`): {got['url']}"
              if got["started"] else f"supersprint dashboard (already running, pid {got['pid']}): {got['url']}")
        return
    dashboard.serve(p.dir, p.root, a.port, open_page=not a.no_open, show_token=not a.detached)


def cmd_tui(a) -> None:
    """The live screens in the terminal (tui.py), with Textual; without it, how to run it anyway."""
    import dashboard
    import tui
    p = require_project(a.config)
    tui.require_textual()
    tui.run(dashboard.sessions(p.dir, dashboard.cli_runner(p.dir, p.root))())


def cmd_handoffs(a) -> None:
    p = require_project(a.config)
    notes = [h for h in handoffs(p) if not a.status or h.get("status") == a.status]
    print(json.dumps(notes, indent=2))


def mark_note(p: Project, ticket_id: str, status: str, pr: str | None = None) -> list[str]:
    """Set a handoff note's status (and its PR); a shipped ticket's decisions go into the decisions
    log. What it did, one line each."""
    path = p.dir / "handoffs" / f"{tracker_for(p).norm_id(ticket_id)}.md"
    if not path.is_file():
        raise SystemExit(f"No handoff for {ticket_id}")
    text = path.read_text()
    text = re.sub(r"^status:.*$", f"status: {status}", text, count=1, flags=re.M)
    if pr:
        text = re.sub(r"^pr:.*$\n?", "", text, flags=re.M)
        text = text.replace("\n---", f"\npr: {pr}\n---", 1)
    path.write_text(text)
    said = [f"{ticket_id} -> {status}"]
    if status == "shipped":
        note = read_handoff(path)
        decisions = [line[2:].strip() for line in section(note["body"], "Decisions").splitlines() if line.startswith("- ")]
        ref = tracker_for(p).ref(note["id"])
        if knowledge.log_decisions(p.dir, ref, note.get("title", ""), decisions, pr or note.get("pr")):
            said.append(f"logged {len(decisions)} decision(s) in {p.dir / 'decisions.md'}")
    return said


def cmd_mark(a) -> None:
    for line in mark_note(require_project(a.config), a.id, a.status, a.pr):
        print(line)


SUGGEST = {
    "standards": "a REVIEW.md or AGENTS.md rule, or a lint rule if it is mechanical",
    "correctness": "an AGENTS.md note on the pattern, or a shared helper or test that makes it impossible",
    "spec": "the ticket template: acceptance criteria that state this explicitly",
    "security": "REVIEW.md, and sensitivePaths for the files involved",
}


def cmd_findings(a) -> None:
    """What the reviewers keep finding across recent runs, so it can be fixed at the source."""
    p = require_project(a.config)
    d = runs_dir(p)
    runs = sorted((x for x in d.iterdir() if x.is_dir()), key=lambda x: x.stat().st_mtime) if d.is_dir() else []
    groups: dict[str, dict] = {}
    for run in runs[-a.runs:]:
        for f in [*run.glob("*.round*.json"), *run.glob("*.review.json")]:
            ticket = f.name.split(".")[0]
            result = json.loads(f.read_text())
            for kind, items in (("confirmed", result.get("findings", [])), ("pre-existing", result.get("preExisting", []))):
                for it in items:
                    if kind == "confirmed" and it.get("severity") == "minor":
                        continue
                    key = (it.get("class") or it["issue"][:60]).strip().lower()
                    g = groups.setdefault(key, {"class": key, "tickets": set(), "files": set(), "lenses": set(), "kinds": set(),
                                                "example": it["issue"]})
                    g["tickets"].add(f"{run.name}/{ticket}")
                    g["lenses"].update(x.strip() for x in str(it.get("lens", "")).split(",") if x.strip())
                    g["kinds"].add(kind)
                    if it.get("file"):
                        g["files"].add(it["file"])
    recurring = sorted((g for g in groups.values() if len(g["tickets"]) >= 2), key=lambda g: -len(g["tickets"]))
    if a.json:
        print(json.dumps([{**g, "tickets": sorted(g["tickets"]), "files": sorted(g["files"]), "lenses": sorted(g["lenses"]),
                           "kinds": sorted(g["kinds"])} for g in recurring], indent=2))
        return
    if not recurring:
        print(f"No finding recurred across the last {min(a.runs, len(runs))} run(s).")
        return
    print(f"Findings that recur across the last {min(a.runs, len(runs))} run(s), most frequent first:\n")
    for g in recurring:
        lens = sorted(g["lenses"])[0] if g["lenses"] else "correctness"
        print(f"- {g['class']}: {len(g['tickets'])} tickets ({', '.join(sorted(g['kinds']))}; {', '.join(sorted(g['lenses']))})")
        print(f"  e.g. {g['example'][:160]}")
        if g["files"]:
            print(f"  files: {', '.join(sorted(g['files'])[:5])}")
        print(f"  fix at the source: {SUGGEST.get(lens, SUGGEST['correctness'])}")


def cmd_ingest(a) -> None:
    p = require_project(a.config)
    for raw in a.paths:
        try:
            it = knowledge.ingest(p.dir, Path(raw), a.kind, a.title if len(a.paths) == 1 else None, a.date,
                                  a.id if len(a.paths) == 1 else None)
        except (FileNotFoundError, ValueError) as e:
            print(f"skipped {raw}: {e}", file=sys.stderr)
            continue
        dup = f", {len(it['duplicates'])} duplicate(s) skipped" if it["duplicates"] else ""
        texts = sum(1 for f in it["files"] if f.get("text"))
        print(json.dumps({"id": it["id"], "kind": it["kind"], "date": it["date"], "files": len(it["files"]),
                          "textVersions": texts, "note": f"{len(it['files'])} file(s) copied{dup}",
                          "dir": str(knowledge.kdir(p.dir) / "items" / it["id"])}))


def cmd_knowledge(a) -> None:
    p = require_project(a.config)
    items = knowledge.load(p.dir)
    if a.json:
        print(json.dumps(items, indent=2))
    elif not items:
        print("No knowledge yet; add some with `supersprint.py ingest <file or folder>`.")
    else:
        print((knowledge.kdir(p.dir) / "INDEX.md").read_text())


def cmd_annotate(a) -> None:
    p = require_project(a.config)
    try:
        it = knowledge.annotate(p.dir, a.id, title=a.title, kind=a.kind, date=a.date, summary=a.summary,
                                useFor=a.use, status=a.status)
    except KeyError as e:
        raise SystemExit(str(e))
    print(knowledge.index_line(it))


def move_ticket(p: Project, ticket_id: str, column: str) -> str:
    """Move a ticket to a configured column (ready, doing, review) or a named one; what it did."""
    t = tracker_for(p)
    if column == "backlog":
        target = backlog_column(p)
        if not target:
            raise SystemExit("Cannot move to the backlog: set tracker.columns.backlog in the config.")
    else:
        target = p.config["tracker"]["columns"].get(column, column)
    if (missing := t.missing_creds()):
        raise SystemExit(f"Cannot move: {missing}")
    tid = t.norm_id(ticket_id)
    return f"{t.ref(tid)} {t.move(tid, target)} -> {target}"


def cmd_move(a) -> None:
    print(move_ticket(require_project(a.config), a.id, a.column))


MAX_TITLE = 200
MAX_DESC = 20000
MAX_LABELS = 20
MAX_LABEL = 50
MAX_BRIEF = 4000  # characters in a plan job's brief


def check_ticket(title: str, desc: str, labels: list[str]) -> tuple[str, str, list[str]]:
    """A new ticket's title, description and labels as the tracker gets them (stripped, labels
    deduplicated), or SystemExit with what is wrong: `create`'s rules, which an added draft follows too."""
    title = (title or "").strip()
    if not title or len(title) > MAX_TITLE or "\n" in title or "\r" in title or "\x00" in title:
        raise SystemExit(f"A title is one line of 1 to {MAX_TITLE} characters.")
    desc = desc or ""
    if len(desc) > MAX_DESC or "\x00" in desc:
        raise SystemExit(f"A description is text of at most {MAX_DESC} characters.")
    labels = list(dict.fromkeys(x.strip() for x in labels or [] if x.strip()))
    if len(labels) > MAX_LABELS or any(len(x) > MAX_LABEL or "\n" in x or "\r" in x or "\x00" in x for x in labels):
        raise SystemExit(f"Labels are at most {MAX_LABELS}, each one line of at most {MAX_LABEL} characters.")
    return title, desc, labels


def creating(p: Project) -> tuple[Tracker, str]:
    """The tracker and its backlog column, when it can add tickets; else SystemExit with why not."""
    t = tracker_for(p)
    if (reason := t.cannot_create()):
        raise SystemExit(reason)
    column = backlog_column(p)
    if not column:
        raise SystemExit("New tickets go to the backlog column: set tracker.columns.backlog in the config.")
    if (missing := t.missing_creds()):
        raise SystemExit(f"Cannot create: {missing}")
    return t, column


def cmd_create(a) -> None:
    """Add a ticket to the tracker's backlog column and print {id, ref, column} as one JSON line."""
    p = require_project(a.config)
    t, column = creating(p)
    title, desc, labels = check_ticket(a.title, a.desc, a.label)
    got = t.create(title, desc, labels, [b.strip() for b in a.blocker or [] if b.strip()], column)
    print(json.dumps({"id": got["id"], "ref": got["ref"], "column": column}, ensure_ascii=False))


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="supersprint")
    ap.add_argument("--config", help="use this config file instead of looking one up")
    sub = ap.add_subparsers(dest="cmd", required=True)
    x = sub.add_parser("detect"); x.add_argument("--tracker-url"); x.set_defaults(fn=cmd_detect)
    x = sub.add_parser("init"); x.add_argument("--root"); x.add_argument("--store", choices=["root", "git"]); x.set_defaults(fn=cmd_init)
    x = sub.add_parser("doctor"); x.set_defaults(fn=cmd_doctor)
    x = sub.add_parser("statuses"); x.set_defaults(fn=cmd_statuses)
    x = sub.add_parser("show-config"); x.set_defaults(fn=cmd_show_config)
    x = sub.add_parser("brief"); x.add_argument("--hook", action="store_true"); x.add_argument("--json", action="store_true")
    x.add_argument("--max-chars", type=int, default=None, help="cap the brief (default with --hook: 9000, about 2,300 tokens)")
    x.set_defaults(fn=cmd_brief)
    x = sub.add_parser("tickets"); x.add_argument("ids", nargs="*"); x.add_argument("--all", action="store_true")
    x.add_argument("--board", action="store_true", help="every card the tracker has, with its column and open blockers")
    x.set_defaults(fn=cmd_tickets)
    x = sub.add_parser("prepare"); x.add_argument("ids", nargs="+"); x.add_argument("--force", action="store_true"); x.set_defaults(fn=cmd_prepare)
    x = sub.add_parser("run"); x.add_argument("ids", nargs="*"); x.add_argument("--plan", action="store_true")
    x.add_argument("--force", action="store_true"); x.add_argument("--resume"); x.add_argument("--detach", action="store_true")
    x.add_argument("--build", action="store_true", help="with --resume: carry a --plan run on into implementation")
    x.add_argument("--only", action="append", metavar="ID", help="with --resume: run only this ticket of the run again")
    x.set_defaults(fn=cmd_run)
    x = sub.add_parser("answer", help="answer the planner's question a ticket of a run, or a plan job, waits on; it plans again with it")
    x.add_argument("run", help="the run, or the plan job"); x.add_argument("ticket", nargs="?", help="the ticket (not for a plan job)")
    x.add_argument("text"); x.set_defaults(fn=cmd_answer)
    x = sub.add_parser("plan", help="start a plan job: a planner drafts tickets for a brief, to accept, edit or drop (draft)")
    x.add_argument("brief", nargs="?", help="what the tickets should deliver (put -- before it)")
    x.add_argument("--detach", action="store_true", help="run the job in the background")
    x.add_argument("--job", help=argparse.SUPPRESS)  # the child of --detach: the job to carry on
    x.set_defaults(fn=cmd_plan)
    x = sub.add_parser("draft", help="accept, edit or drop a plan job's draft, or add the accepted ones to the backlog")
    x.add_argument("job"); x.add_argument("draft", nargs="?"); x.add_argument("verb", nargs="?", metavar="accept|drop|edit")
    x.add_argument("--title"); x.add_argument("--desc"); x.add_argument("--label", action="append", metavar="L")
    x.add_argument("--add", action="store_true", help="add the accepted drafts to the tracker's backlog")
    x.set_defaults(fn=cmd_draft)
    x = sub.add_parser("stop", help="stop a run, or one ticket's chain; the run stays resumable")
    x.add_argument("run", nargs="?"); x.add_argument("--ticket", help="stop this ticket only"); x.set_defaults(fn=cmd_stop)
    x = sub.add_parser("stack", help="internal, for the ship skill: build the PR stacks of the ready tickets")
    x.add_argument("action", choices=["plan", "build", "verify"])
    x.add_argument("ids", nargs="*", help="the tickets; for verify, the `built` file of stack build")
    x.add_argument("--squash", action="store_true", help="the user confirmed: squash a ticket with more than one commit into one")
    x.set_defaults(fn=cmd_stack)
    x = sub.add_parser("ship", help="build the PR stacks of the ready tickets as a job, then push and open the PRs")
    x.add_argument("ids", nargs="*", help="the tickets (default: every ready one)")
    x.add_argument("--squash", action="store_true", help="the user confirmed: squash a ticket with more than one commit into one")
    x.add_argument("--hold", action="store_true", help="only build: wait with the exact commands for --publish")
    x.add_argument("--confirmed", action="append", metavar="DIGEST",
                   help="a stack the person confirmed, as its commands' fingerprint: publish only stacks that match")
    x.add_argument("--publish", metavar="JOB", help="push and open the pull requests a held ship job built, after checking nothing moved")
    x.add_argument("--detach", action="store_true", help="run the job in the background")
    x.add_argument("--job", help=argparse.SUPPRESS)  # the child of --detach: the job to carry on
    x.set_defaults(fn=cmd_ship)
    x = sub.add_parser("status"); x.add_argument("run", nargs="?"); x.add_argument("--json", action="store_true"); x.set_defaults(fn=cmd_status)
    x = sub.add_parser("snapshot", help="the run's snapshot as JSON: phases, tickets, agents, usage, liveness")
    x.add_argument("run", nargs="?"); x.add_argument("--json", action="store_true", help="the default; accepted for symmetry with status")
    x.set_defaults(fn=cmd_snapshot)
    x = sub.add_parser("detail", help="an opened ticket or agent as JSON: plan, findings, agents, note, diff; prompt, feed, answer")
    x.add_argument("run"); x.add_argument("ticket"); x.add_argument("agent", nargs="?")
    x.add_argument("--json", action="store_true", help="the default; accepted for symmetry with status")
    x.set_defaults(fn=cmd_detail)
    x = sub.add_parser("factory", help="the board, past runs and the ship list as JSON")
    x.add_argument("--json", action="store_true", help="the default; accepted for symmetry with status")
    x.set_defaults(fn=cmd_factory)
    x = sub.add_parser("board", help="the board as JSON (board-1): columns, cards, jobs, what needs you, actions")
    x.add_argument("--json", action="store_true", help="the default; accepted for symmetry with status")
    x.add_argument("--inputs", action="store_true", help="only what the board reads besides the runs: cards, notes, stack, project")
    x.set_defaults(fn=cmd_board)
    x = sub.add_parser("serve", help="the live dashboard in the browser, on this machine only")
    x.add_argument("--port", type=int, help="this port, or fail (default: the usual one, else any free one)")
    x.add_argument("--no-open", action="store_true", help="print the address, don't open the browser")
    x.add_argument("--detach", action="store_true", help="run in the background")
    x.add_argument("--stop", action="store_true", help="end the dashboard of this project")
    x.add_argument("--detached", action="store_true", help=argparse.SUPPRESS)  # the child of --detach: no token in its log
    x.set_defaults(fn=cmd_serve)
    x = sub.add_parser("tui", help="the live screens in the terminal (needs Textual)"); x.set_defaults(fn=cmd_tui)
    x = sub.add_parser("handoffs"); x.add_argument("--status"); x.set_defaults(fn=cmd_handoffs)
    x = sub.add_parser("mark"); x.add_argument("id"); x.add_argument("status", choices=["ready", "needs-human", "shipped"]); x.add_argument("--pr"); x.set_defaults(fn=cmd_mark)
    x = sub.add_parser("findings"); x.add_argument("--runs", type=int, default=10); x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_findings)
    x = sub.add_parser("ingest"); x.add_argument("paths", nargs="+"); x.add_argument("--kind", choices=knowledge.KINDS)
    x.add_argument("--title"); x.add_argument("--date"); x.add_argument("--id"); x.set_defaults(fn=cmd_ingest)
    x = sub.add_parser("knowledge"); x.add_argument("--json", action="store_true"); x.set_defaults(fn=cmd_knowledge)
    x = sub.add_parser("annotate"); x.add_argument("id"); x.add_argument("--title"); x.add_argument("--kind", choices=knowledge.KINDS)
    x.add_argument("--date"); x.add_argument("--summary"); x.add_argument("--use"); x.add_argument("--status", choices=["new", "distilled"])
    x.set_defaults(fn=cmd_annotate)
    x = sub.add_parser("move"); x.add_argument("id"); x.add_argument("column"); x.set_defaults(fn=cmd_move)
    x = sub.add_parser("create", help="add a ticket to the tracker's backlog column; prints {id, ref, column}")
    x.add_argument("--title", required=True); x.add_argument("--desc", default="")
    x.add_argument("--label", action="append", metavar="L"); x.add_argument("--blocker", action="append", metavar="ID")
    x.set_defaults(fn=cmd_create)
    a = ap.parse_args(argv)
    if getattr(a, "hook", False) and a.max_chars is None:
        a.max_chars = 9000
    try:
        a.fn(a)
    except RuntimeError as e:
        if getattr(a, "hook", False):
            return  # never break session start
        raise SystemExit(str(e))


if __name__ == "__main__":
    main(sys.argv[1:])
