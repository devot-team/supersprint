"""Tests for supersprint.py against fake trackers, a fake gh and real git repositories.

    python3 -m unittest discover -s tests
"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import urllib.parse
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
sys.stdin = io.StringIO("")  # hooks read stdin; never block on the runner's
import supersprint as al  # noqa: E402

LISTS = [{"id": "L1", "name": "Sprint Backlog"}, {"id": "L2", "name": "In Progress"},
         {"id": "L3", "name": "Code Review"}, {"id": "L9", "name": "Done"}]


def card(n, name, lst, blockers="", labels=()):
    desc = f"### Context\n\nWhy.\n\n### Acceptance Criteria\n\n- It works.\n\n### Blockers\n\n{blockers or 'None.'}"
    slug = name.lower().replace(" ", "-")
    return {"id": f"c{n}", "idShort": n, "idList": lst, "name": name, "desc": desc,
            "url": f"https://trello.com/c/x{n}/{n}-{slug}", "labels": [{"name": x} for x in labels]}


CARDS = [
    card(901, "List the runs", "L1"),
    card(902, "Show the run detail", "L1", "#901."),          # blocker open, no PR -> blocked
    card(903, "Export the run", "L1", "#904."),               # blocker has an open PR -> stacked
    card(904, "Store run files", "L3"),
    card(905, "Fix the crash", "L1", "#900, #899.", ["Bug"]),  # #900 done, #899 archived -> ready
    card(900, "Old work", "L9"),
    card(906, "Already started", "L1"),                       # has a worktree -> in-flight
    card(907, "Dead ref", "L1", "#123."),                     # dead reference -> ready
]
OPEN_PRS = [{"number": 40, "title": "Store run files", "headRefName": "feat/904-store-run-files",
             "baseRefName": "main", "isDraft": False, "reviewDecision": "", "url": "u"}]


def fake_http(method, url, headers=None, data=None):
    if "api.trello.com" in url:
        path = url.split("/1/", 1)[1].split("?")[0]
        if path.endswith("/lists"):
            return LISTS
        if path.endswith("/cards/closed"):
            return [{"idShort": 899}]
        if path.endswith("/cards"):
            return CARDS
    raise AssertionError(url)


ME = ("-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false")


def sh(*cmd, cwd=None):
    subprocess.run(cmd, cwd=cwd, check=True, capture_output=True)


def make_origin(tmp: Path) -> Path:
    seed, origin = tmp / "seed", tmp / "origin.git"
    sh("git", "init", "-q", "-b", "main", str(seed))
    (seed / "AGENTS.md").write_text("rules\n")
    (seed / "Makefile").write_text("lint:\n\techo ok\ntest-unit:\n\techo ok\ntest:\n\techo ok\n")
    (seed / "uv.lock").write_text("")
    (seed / "pyproject.toml").write_text("")
    (seed / "alembic" / "versions").mkdir(parents=True)
    (seed / "alembic" / "versions" / ".keep").write_text("")
    (seed / ".github").mkdir()
    (seed / ".github" / "PULL_REQUEST_TEMPLATE.md").write_text("#### Ticket [XXX]()\n\n## Changes\n- \n")
    sh("git", "-C", str(seed), "add", "-A")
    sh("git", "-C", str(seed), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    sh("git", "clone", "-q", "--bare", str(seed), str(origin))
    return origin


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.origin = make_origin(self.tmp)
        self.cwd = os.getcwd()
        self._orig = al.http_json, al.gh_json, al.gh
        self._env = dict(os.environ)
        al.http_json = fake_http
        al.gh_json = self.fake_gh
        al.gh = lambda *a: self.gh_calls.append(a) or ""
        self.gh_calls = []
        for k in ("TRELLO_KEY", "TRELLO_TOKEN", "JIRA_EMAIL", "JIRA_API_TOKEN"):
            os.environ.pop(k, None)

    def tearDown(self):
        al.http_json, al.gh_json, al.gh = self._orig
        os.environ.clear()
        os.environ.update(self._env)
        os.chdir(self.cwd)

    def fake_gh(self, *args):
        if args[:2] == ("pr", "list"):
            return OPEN_PRS if "open" in args else []
        if args[:2] == ("repo", "view"):
            return {"name": "x"}
        raise AssertionError(args)

    def run_cli(self, *argv):
        buf = io.StringIO()
        with redirect_stdout(buf):
            al.main(list(argv))
        return buf.getvalue()


class TrelloBareLayoutTest(Base):
    """A bare repo whose worktrees are siblings named by ticket id."""

    def setUp(self):
        super().setUp()
        self.root = self.tmp / "proj"
        sh("git", "clone", "-q", "--bare", str(self.origin), str(self.root / ".git"))
        sh("git", "-C", str(self.root / ".git"), "config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*")
        sh("git", "-C", str(self.root / ".git"), "fetch", "-q", "origin")
        sh("git", "-C", str(self.root / ".git"), "worktree", "add", "-q", str(self.root / "main"), "main")
        sh("git", "-C", str(self.root / ".git"), "worktree", "add", "-q", "-b", "feat/906-already-started", str(self.root / "906"), "origin/main")
        (self.root / "906" / "work.py").write_text("x = 1\n")   # a worktree with work in it
        sh("git", "-C", str(self.root / "906"), "add", "work.py")
        (self.root / "main" / ".env").write_text("X=1\n")
        # The 0.1 config shape: must keep working.
        legacy = {"name": "proj", "repo": "o/proj", "setup": ["test -f .env || cp {main}/.env .env"],
                  "exclusive": ["alembic/versions/"], "mainWorktree": "main",
                  "trello": {"board": "B", "lists": {"ready": "Sprint Backlog", "doing": "In Progress", "review": "Code Review"},
                             "show": ["Sprint Backlog", "In Progress", "Code Review"], "done": ["Done"]}}
        (self.root / ".supersprint").mkdir()
        (self.root / ".supersprint" / "config.json").write_text(json.dumps(legacy))
        with redirect_stdout(io.StringIO()):
            al.scaffold(self.root / ".supersprint")
        os.chdir(self.root / "main")
        os.environ.update(TRELLO_KEY="k", TRELLO_TOKEN="t")

    def test_project_found_from_any_worktree(self):
        os.chdir(self.root / "906")
        p = al.find_project()
        self.assertEqual(p.root, self.root)
        self.assertEqual(p.worktree("12"), self.root / "12")   # legacy configs keep sibling worktrees

    def test_ticket_classification(self):
        got = {t["id"]: t for t in json.loads(self.run_cli("tickets", "--all"))}
        self.assertEqual(got["901"]["status"], "ready")
        self.assertEqual(got["901"]["branch"], "feat/901-list-the-runs")
        self.assertEqual(got["901"]["ref"], "#901")
        self.assertEqual((got["902"]["status"], got["902"]["blockers"]), ("blocked", ["901"]))
        self.assertEqual((got["903"]["status"], got["903"]["base"]), ("ready", "origin/feat/904-store-run-files"))
        self.assertEqual((got["905"]["status"], got["905"]["branch"]), ("ready", "fix/905-fix-the-crash"))
        self.assertEqual(got["906"]["status"], "in-flight")
        self.assertEqual(got["907"]["status"], "ready")
        ready = [t["id"] for t in json.loads(self.run_cli("tickets"))]
        self.assertEqual(ready, ["901", "903", "905", "907"])

    def test_brief_contents(self):
        text = self.run_cli("brief")
        self.assertIn("### Sprint Backlog (6)", text)
        self.assertIn("#902 Show the run detail [blocked: waiting on #901]", text)
        self.assertIn("stacked on #904 (PR #40)", text)
        self.assertIn("#40 Store run files", text)
        self.assertIn("Dead blocker references: #123", text)
        self.assertIn("feat/906-already-started", text)
        self.assertIn("(not filled in yet", text)
        self.assertTrue((self.root / ".supersprint" / "brief.md").is_file())

    def test_hook_output_and_silence_outside_project(self):
        out = json.loads(self.run_cli("brief", "--hook"))
        context = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Project brief: proj", context)
        self.assertIn("supersprint.py status`", context)   # how to answer "how is the run going?" with no skill
        self.assertIn("supersprint.py brief`", context)    # and how to refresh the brief
        os.chdir(self.tmp)
        self.assertEqual(self.run_cli("brief", "--hook"), "")

    def test_brief_without_credentials(self):
        del os.environ["TRELLO_TOKEN"]
        text = self.run_cli("brief")
        self.assertIn("Board unavailable: export TRELLO_KEY and TRELLO_TOKEN", text)
        self.assertIn("#40 Store run files", text)

    def test_prepare_creates_worktree_and_prints_the_run_settings(self):
        out = json.loads(self.run_cli("prepare", "901", "#902"))
        [t] = out["tickets"]
        self.assertTrue(t["created"])
        self.assertEqual(out["project"]["dir"], str(self.root / ".supersprint"))
        self.assertEqual(out["project"]["exclusive"], ["alembic/versions/"])
        wt = self.root / "901"
        self.assertEqual((wt / ".env").read_text(), "X=1\n")
        self.assertEqual(al.git(wt, "branch", "--show-current").strip(), "feat/901-list-the-runs")
        self.assertIn("waiting on #901", out["skipped"][0]["error"])
        again = json.loads(self.run_cli("prepare", "901"))["tickets"][0]
        self.assertEqual(again["status"], "ready")      # untouched worktree: reused, not "in flight"
        self.assertNotIn("created", again)
        (wt / "new.py").write_text("")
        al.git(wt, "add", "new.py")
        self.assertEqual(json.loads(self.run_cli("tickets", "901"))[0]["status"], "in-flight")
        forced = json.loads(self.run_cli("prepare", "902", "--force"))["tickets"][0]
        self.assertTrue(forced["created"])

    def push_904(self):
        """The branch of PR #40, one commit ahead of the trunk, on the remote."""
        wt = self.root / "904"
        sh("git", "-C", str(self.root / ".git"), "worktree", "add", "-q", "-b", "feat/904-store-run-files", str(wt), "origin/main")
        (wt / "store.py").write_text("s = 1\n")
        sh("git", "-C", str(wt), "add", "store.py")
        sh("git", "-C", str(wt), *ME, "commit", "-qm", "feat: store run files")
        sh("git", "-C", str(wt), "push", "-q", "origin", "feat/904-store-run-files")
        sh("git", "-C", str(self.root / ".git"), "fetch", "-q", "origin")

    def test_a_started_ticket_keeps_the_branch_it_is_stacked_on(self):
        self.push_904()
        stacked = "origin/feat/904-store-run-files"
        self.assertEqual(json.loads(self.run_cli("prepare", "903"))["tickets"][0]["base"], stacked)
        again = json.loads(self.run_cli("tickets", "903"))[0]
        # made on #904's branch, so ahead of the trunk from the start: still untouched, not "in flight"
        self.assertEqual((again["status"], again["base"]), ("ready", stacked))
        (self.root / "903" / "export.py").write_text("")
        al.git(self.root / "903", "add", "export.py")
        started = json.loads(self.run_cli("prepare", "903"))["tickets"][0]   # a second run of the ticket
        self.assertEqual((started["status"], started["base"]), ("in-flight", stacked))

    def test_a_ticket_rebased_by_hand_reports_the_branch_it_sits_on(self):
        self.push_904()
        wt = self.root / "906"
        self.assertEqual(json.loads(self.run_cli("tickets", "906"))[0]["base"], "origin/main")
        sh("git", "-C", str(wt), *ME, "commit", "-qm", "feat: already started")
        sh("git", "-C", str(wt), *ME, "rebase", "-q", "origin/feat/904-store-run-files")
        got = json.loads(self.run_cli("tickets", "906"))[0]
        self.assertEqual((got["status"], got["base"]), ("in-flight", "origin/feat/904-store-run-files"))
        # #904's own worktree sits under #906's commits: #906 is never its base
        self.assertEqual(json.loads(self.run_cli("tickets", "904"))[0]["base"], "origin/main")

    def test_handoffs_and_mark(self):
        d = self.root / ".supersprint" / "handoffs"
        (d / "901.md").write_text(
            "---\nid: 901\ntitle: List the runs\nstatus: ready\nbranch: feat/901-list-the-runs\nupdated: 2026-10-26T10:00\n---\n\n"
            "## Summary\nLists runs.\n\n## Decisions\n- Paginate with PaginationPage.\n\n## Commit message\nfeat: list the runs\n")
        notes = json.loads(self.run_cli("handoffs", "--status", "ready"))
        self.assertEqual([n["id"] for n in notes], ["901"])
        self.assertIn("Paginate with PaginationPage", self.run_cli("brief"))
        self.run_cli("mark", "#901", "shipped", "--pr", "https://github.com/o/proj/pull/41")
        note = al.read_handoff(d / "901.md")
        self.assertEqual((note["status"], note["pr"]), ("shipped", "https://github.com/o/proj/pull/41"))
        self.assertEqual(json.loads(self.run_cli("handoffs", "--status", "ready")), [])

    def test_detect_bare_layout(self):
        got = json.loads(self.run_cli("detect", "--tracker-url", "https://trello.com/b/aBc123Xy/team"))
        f, c = got["facts"], got["config"]
        self.assertEqual(f["layout"], "bare repo with sibling worktrees")
        self.assertEqual(f["store"], str(self.root / ".supersprint"))
        self.assertEqual((c["mainWorktree"], c["worktreePath"]), ("main", "{root}/{id}"))
        self.assertEqual(c["checks"], ["make lint", "make test-unit"])
        self.assertEqual(c["tracker"]["board"], "aBc123Xy")
        self.assertIn("alembic/versions/", c["exclusive"])
        self.assertEqual(c["pr"]["template"], ".github/PULL_REQUEST_TEMPLATE.md")


def pr(number, ticket, base="main"):
    return {"number": number, "title": f"Ticket {ticket}", "headRefName": f"feat/{ticket}-t{ticket}", "baseRefName": base,
            "isDraft": False, "reviewDecision": "", "url": "u"}


class StackTopTest(Base):
    """A ticket whose blockers have open pull requests starts on the top of their stack."""

    TICKETS = [{"id": n, "name": f"T{n}", "status": "Review"} for n in (1, 2, 3, 4)] + [
        {"id": 10, "name": "On one", "status": "Todo", "blockers": [1]},
        {"id": 11, "name": "On two", "status": "Todo", "blockers": [1, 2]},
        {"id": 12, "name": "On two stacks", "status": "Todo", "blockers": [2, 4]},
        {"id": 13, "name": "One has no branch", "status": "Todo", "blockers": [1, 5]},
        {"id": 5, "name": "Not started", "status": "Todo"},
    ]
    # main <- #1 <- #2 <- #3, and main <- #4
    PRS = [pr(51, 1), pr(52, 2, "feat/1-t1"), pr(53, 3, "feat/2-t2"), pr(54, 4)]

    def fake_gh(self, *args):
        if args[:2] == ("pr", "list"):
            return self.prs if "open" in args else []
        return super().fake_gh(*args)

    def setUp(self):
        super().setUp()
        self.prs = list(self.PRS)
        self.clone = self.tmp / "app"
        sh("git", "clone", "-q", str(self.origin), str(self.clone))
        os.chdir(self.clone)
        state = self.clone / ".git" / "supersprint"
        state.mkdir()
        cfg = al.merged(al.DEFAULT_CONFIG, {"repo": "o/app", "setup": [], "tracker": {
            "type": "file", "columns": {"ready": "Todo"}, "show": ["Todo", "Review"], "done": ["Done"]}})
        (state / "config.json").write_text(json.dumps(cfg))
        (state / "tickets.json").write_text(json.dumps(self.TICKETS))

    def tickets(self):
        return {t["id"]: t for t in json.loads(self.run_cli("tickets", "--all"))}

    def test_a_pull_request_above_the_blocker_is_the_base(self):
        got = self.tickets()["10"]
        self.assertEqual((got["status"], got["base"]), ("ready", "origin/feat/3-t3"))
        self.assertEqual(got["reason"], "stacked on #1 (PR #51), at the top of that stack (PR #53)")
        self.prs = self.PRS[:1]   # nothing above #1: its own branch, as before
        got = self.tickets()["10"]
        self.assertEqual((got["base"], got["reason"]), ("origin/feat/1-t1", "stacked on #1 (PR #51)"))

    def test_two_blockers_on_one_stack_give_its_top(self):
        got = self.tickets()["11"]
        self.assertEqual((got["status"], got["base"]), ("ready", "origin/feat/3-t3"))
        self.assertEqual(got["reason"], "stacked on #1 (PR #51), #2 (PR #52), at the top of that stack (PR #53)")
        self.prs = self.PRS[:2]   # the upper blocker is the top
        got = self.tickets()["11"]
        self.assertEqual((got["base"], got["reason"]), ("origin/feat/2-t2", "stacked on #1 (PR #51), #2 (PR #52)"))

    def test_two_blockers_on_two_stacks_stay_blocked(self):
        got = self.tickets()["12"]
        self.assertEqual((got["status"], got["base"], got["blockers"]), ("blocked", "origin/main", ["2", "4"]))
        self.assertEqual(got["reason"], "waiting on #2 (PR #52), #4 (PR #54): they are on separate stacks, "
                                        "`feat/3-t3` (PR #53) and `feat/4-t4` (PR #54)")
        # two pull requests onto the same branch are two stacks too
        self.prs = [pr(51, 1), pr(52, 2, "feat/1-t1"), pr(54, 4, "feat/1-t1")]
        self.assertIn("separate stacks, `feat/2-t2` (PR #52) and `feat/4-t4` (PR #54)", self.tickets()["12"]["reason"])

    def test_a_blocker_with_no_branch_still_blocks(self):
        got = self.tickets()["13"]
        self.assertEqual((got["status"], got["reason"], got["base"]), ("blocked", "waiting on #5", "origin/main"))
        self.assertEqual([t["id"] for t in json.loads(self.run_cli("tickets"))], ["10", "11", "5"])

    def test_a_run_waits_for_the_blocker_it_prepares_and_starts_on_the_others_stack(self):
        """#13 needs #1 (a pull request, with two more above it) and #5 (made in this run)."""
        sh("git", "-C", str(self.clone), "push", "-q", "origin", "origin/main:refs/heads/feat/3-t3")
        p = al.require_project()
        s = al.snapshot(p)
        ids, waiting = al.select_tickets(p, s, [])
        self.assertEqual((ids, waiting), (["10", "11", "5", "13"], {"13": ["5"]}))
        tickets, skipped = al.prepare(p, s, ids, waiting=waiting)
        by = {t["id"]: t for t in tickets}
        self.assertEqual(skipped, [])
        self.assertEqual((by["13"]["waitFor"], by["13"]["base"]), (["5"], "origin/feat/3-t3"))
        self.assertEqual(by["13"]["reason"], "stacked on #1 (PR #51), at the top of that stack (PR #53); waits for #5")
        self.assertNotIn("waitFor", by["5"])


ISSUES = [  # a GitHub project's items, as `gh project item-list --format json` prints them
    {"id": "I1", "status": "Todo", "labels": ["bug"], "content": {"type": "Issue", "number": 11, "title": "Fix login", "url": "https://github.com/o/app/issues/11", "body": "Broken.", "repository": "o/app"}},
    {"id": "I2", "status": "Todo", "content": {"type": "Issue", "number": 12, "title": "Add export", "url": "https://github.com/o/app/issues/12", "body": "Blocked by #11", "repository": "o/app"}},
    {"id": "I3", "status": "Todo", "content": {"type": "Issue", "number": 13, "title": "Add import", "url": "https://github.com/o/app/issues/13", "body": "Needs it.", "repository": "o/app"}},
    {"id": "I4", "status": "Todo", "content": {"type": "Issue", "number": 14, "title": "Other repo", "url": "https://github.com/o/web/issues/14", "body": "", "repository": "o/web"}},
    {"id": "I5", "status": "In review", "content": {"type": "PullRequest", "number": 40, "title": "PR", "url": "u", "repository": "o/app"}},
]


class FileCreateTest(unittest.TestCase):
    """`create` adds a ticket to the file tracker's backlog; `move ID backlog` moves one there."""

    TICKETS = [{"id": "BRD-2", "name": "Two", "status": "Todo"}, {"id": "BRD-10", "name": "Ten", "status": "Todo"},
               {"id": 7, "name": "Plain", "status": "Done"}, {"id": "BRD-3", "name": "Three", "status": "Todo"}]

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.state = self.tmp / ".supersprint"
        self.state.mkdir()
        self.write_config({})
        self.write_tickets(self.TICKETS)

    def write_config(self, tracker: dict) -> None:
        cfg = al.merged(al.DEFAULT_CONFIG, {"repo": "o/app", "tracker": {
            "type": "file", "columns": {"ready": "Todo"}, "show": ["Todo"], "done": ["Done"], **tracker}})
        (self.state / "config.json").write_text(json.dumps(cfg))

    def write_tickets(self, tickets: list) -> None:
        (self.state / "tickets.json").write_text(json.dumps(tickets))

    def tickets(self) -> list[dict]:
        return json.loads((self.state / "tickets.json").read_text())

    def run_cli(self, *argv):
        buf = io.StringIO()
        with redirect_stdout(buf):
            al.main(["--config", str(self.state / "config.json"), *argv])
        return buf.getvalue()

    def test_create_adds_a_ticket_to_the_backlog_and_prints_one_json_line(self):
        out = self.run_cli("create", "--title=-Search runs", "--desc=## Why\nFind one.", "--label", "runs",
                           "--label", "ui", "--blocker", "brd-2", "--blocker", "BRD-10")
        self.assertEqual(out.count("\n"), 1)
        self.assertEqual(json.loads(out), {"id": "BRD-11", "ref": "BRD-11", "column": "Backlog"})
        self.assertEqual(self.tickets()[-1], {"id": "BRD-11", "name": "-Search runs", "status": "Backlog",
                                              "desc": "## Why\nFind one.", "labels": ["runs", "ui"], "blockers": ["BRD-2", "BRD-10"]})
        self.assertEqual(al.stage_of(al.find_project(config_file=self.state / "config.json"), "Backlog"), "backlog")
        self.assertEqual(list(self.state.glob(".*.tmp")), [])  # written whole, through a temporary file

    def test_the_id_follows_the_prefix_of_the_config_or_the_last_ticket(self):
        self.write_config({"idPrefix": "APP"})
        self.assertEqual(json.loads(self.run_cli("create", "--title=A"))["id"], "APP-1")
        self.write_config({})
        self.assertEqual(json.loads(self.run_cli("create", "--title=B"))["id"], "APP-2")  # the last ticket is APP-1 now
        self.write_tickets([{"id": 3, "name": "x", "status": "Todo"}, {"id": "12", "name": "y", "status": "Todo"}])
        self.assertEqual(json.loads(self.run_cli("create", "--title=C")), {"id": "13", "ref": "#13", "column": "Backlog"})
        self.write_tickets([])
        self.assertEqual(json.loads(self.run_cli("create", "--title=D"))["id"], "1")

    def test_the_backlog_column_comes_from_the_config(self):
        self.write_config({"columns": {"ready": "Todo", "backlog": "Icebox"}})
        self.assertEqual(json.loads(self.run_cli("create", "--title=A"))["column"], "Icebox")
        self.run_cli("move", "BRD-2", "backlog")
        self.assertEqual(next(t for t in self.tickets() if t["id"] == "BRD-2")["status"], "Icebox")
        self.run_cli("move", "BRD-2", "ready")
        self.assertEqual(next(t for t in self.tickets() if t["id"] == "BRD-2")["status"], "Todo")

    def test_move_to_the_backlog_without_a_column_on_the_file_tracker_uses_backlog(self):
        self.run_cli("move", "BRD-3", "backlog")
        self.assertEqual(next(t for t in self.tickets() if t["id"] == "BRD-3")["status"], "Backlog")

    def test_create_refuses_an_unknown_blocker_and_a_bad_title(self):
        before = self.tickets()
        for argv, says in ((["--title=A", "--blocker", "BRD-99"], "No such ticket to wait on: BRD-99"),
                           (["--title=  "], "A title is one line"), (["--title=a\nb"], "A title is one line"),
                           (["--title=" + "x" * 201], "A title is one line")):
            with self.subTest(argv=argv), self.assertRaisesRegex(SystemExit, says):
                self.run_cli("create", *argv)
        self.assertEqual(self.tickets(), before)

    def test_check_ticket_holds_the_rules_create_and_an_added_draft_share(self):
        self.assertEqual(al.check_ticket("  Fix it ", "## Why", [" ui", "ui", "", "api"]), ("Fix it", "## Why", ["ui", "api"]))
        for args, says in ((("", "", []), "A title is one line"), (("a\rb", "", []), "A title is one line"),
                           (("A", "x\x00", []), "A description is text"), (("A", "x" * 20001, []), "A description is text"),
                           (("A", "", ["x" * 51]), "Labels are at most"), (("A", "", [str(i) for i in range(21)]), "Labels are at most")):
            with self.subTest(args=args), self.assertRaisesRegex(SystemExit, says):
                al.check_ticket(*args)

    def test_rewrite_replaces_a_ticket_in_place(self):
        t = al.tracker_for(al.find_project(config_file=self.state / "config.json"))
        got = t.rewrite("BRD-3", "Three again", "## Why\nNew.", ["ui"], ["brd-2"])
        self.assertEqual(got, {"id": "BRD-3", "ref": "BRD-3", "url": ""})
        self.assertEqual(self.tickets()[-1], {"id": "BRD-3", "name": "Three again", "status": "Todo", "desc": "## Why\nNew.",
                                              "labels": ["ui"], "blockers": ["BRD-2"]})
        before = self.tickets()
        for args, says in ((("BRD-3", "x", "", [], ["BRD-99"]), "No such ticket to wait on"),
                           (("BRD-3", "x", "", [], ["BRD-3"]), "No such ticket to wait on"),
                           (("BRD-42", "x", "", [], []), "No ticket BRD-42")):
            with self.subTest(args=args), self.assertRaisesRegex(RuntimeError, says):
                t.rewrite(*args)
        self.assertEqual(self.tickets(), before)
        with self.assertRaises(NotImplementedError):
            al.Tracker({}, "o/app").rewrite("1", "x", "", [], [])

    def test_another_tracker_says_why_it_cannot_create(self):
        cfg = json.loads((self.state / "config.json").read_text())
        cfg["tracker"] = {**cfg["tracker"], "type": "trello", "board": "b"}
        (self.state / "config.json").write_text(json.dumps(cfg))
        with self.assertRaisesRegex(SystemExit, "The Trello tracker can't add tickets from the board yet."):
            self.run_cli("create", "--title=A")
        p = al.find_project(config_file=self.state / "config.json")
        self.assertEqual(al.tracker_info(p), {"kind": "trello", "backlog": None,
                                              "create": "The Trello tracker can't add tickets from the board yet."})
        with self.assertRaisesRegex(SystemExit, "set tracker.columns.backlog"):
            al.move_ticket(p, "1", "backlog")
        cfg["tracker"]["columns"]["backlog"] = "Icebox"
        (self.state / "config.json").write_text(json.dumps(cfg))
        self.assertEqual(al.tracker_info(al.find_project(config_file=self.state / "config.json"))["backlog"], "Icebox")


class GitHubCloneLayoutTest(Base):
    """A plain clone, a GitHub Projects board, state kept inside .git."""

    def fake_gh(self, *args):
        if args[:2] == ("project", "item-list"):
            return {"items": ISSUES}
        if args[:2] == ("project", "field-list"):
            return {"fields": [{"name": "Status", "options": [{"name": n} for n in ("Todo", "In progress", "In review", "Done")]}]}
        if args[:2] == ("issue", "list"):
            return [{"number": 9}] if "closed" in args else [{"number": n} for n in (11, 12, 13, 50)]
        if args[0] == "api" and args[1].endswith("/13/dependencies/blocked_by"):
            return [{"number": 50, "state": "open"}]
        if args[0] == "api":
            return []
        return super().fake_gh(*args)

    def setUp(self):
        super().setUp()
        self.clone = self.tmp / "app"
        sh("git", "clone", "-q", str(self.origin), str(self.clone))
        os.chdir(self.clone)
        cfg = al.detect(self.clone, "https://github.com/orgs/o/projects/7")["config"]
        cfg.update(repo="o/app", setup=[])  # the fixture's uv.lock is empty, so `uv sync` would fail
        cfg["tracker"].update(columns={"ready": "Todo", "doing": "In progress", "review": "In review"},
                              show=["Todo", "In progress", "In review"], done=["Done"])
        scratch = self.tmp / "cfg.json"
        scratch.write_text(json.dumps(cfg))
        self.run_cli("--config", str(scratch), "init")

    def test_state_lives_in_git_dir_and_is_invisible(self):
        p = al.find_project()
        self.assertEqual(p.dir, self.clone / ".git" / "supersprint")
        self.assertEqual(p.root, self.clone)
        self.assertEqual(al.git(self.clone, "status", "--porcelain"), "")
        self.assertEqual(p.worktree("12"), self.tmp / "app-worktrees" / "12")

    def test_tickets_from_project_board(self):
        got = {t["id"]: t for t in json.loads(self.run_cli("tickets", "--all"))}
        self.assertEqual(set(got), {"11", "12", "13"})   # other repos and PRs are not tickets
        self.assertEqual((got["11"]["status"], got["11"]["branch"]), ("ready", "fix/11-fix-login"))
        self.assertEqual((got["12"]["status"], got["12"]["reason"]), ("blocked", "waiting on #11"))
        self.assertEqual((got["13"]["status"], got["13"]["blockers"]), ("blocked", ["50"]))  # native dependency, off the board

    def test_prepare_in_sibling_folder_and_move(self):
        out = json.loads(self.run_cli("prepare", "11"))
        wt = Path(out["tickets"][0]["worktree"])
        self.assertEqual(wt, self.tmp / "app-worktrees" / "11")
        self.assertTrue((wt / "AGENTS.md").is_file())
        self.assertEqual(al.find_project(wt).dir, self.clone / ".git" / "supersprint")
        self.run_cli("move", "11", "review")
        self.assertEqual(self.gh_calls[-1][-4:], ("--field", "Status", "--value", "In review"))
        self.assertIn("https://github.com/o/app/issues/11", self.gh_calls[-1])

    def test_project_set_up_as_agent_loop_keeps_its_folder(self):
        old = self.clone / ".git" / "agent-loop"   # the folder's name before 0.12.0
        (self.clone / ".git" / "supersprint").rename(old)
        self.assertEqual(al.find_project().dir, old)
        self.assertEqual(al.detect(self.clone, "https://github.com/orgs/o/projects/7")["facts"]["store"], str(old))
        self.run_cli("init")
        self.assertFalse((self.clone / ".git" / "supersprint").exists())   # init reuses it, no second folder
        out = json.loads(self.run_cli("prepare", "11"))
        self.assertEqual(al.find_project(Path(out["tickets"][0]["worktree"])).dir, old)

    def test_new_folder_name_wins_over_the_old_one(self):
        shutil.copytree(self.clone / ".git" / "supersprint", self.clone / ".git" / "agent-loop")
        self.assertEqual(al.find_project().dir, self.clone / ".git" / "supersprint")

    def test_checkouts_old_excluded_folder_is_found(self):
        shutil.move(self.clone / ".git" / "supersprint", self.clone / ".agent-loop")
        p = al.find_project(self.clone)
        self.assertEqual((p.root, p.dir), (self.clone, self.clone / ".agent-loop"))

    def test_sibling_worktree_finds_the_checkouts_excluded_state_folder(self):
        shutil.copytree(self.clone / ".git" / "supersprint", self.clone / ".supersprint")
        out = json.loads(self.run_cli("prepare", "11"))
        wt = Path(out["tickets"][0]["worktree"])
        self.assertFalse((wt / ".supersprint").exists())
        p = al.find_project(wt)
        self.assertEqual((p.root, p.dir), (self.clone, self.clone / ".supersprint"))

    def test_doctor_passes(self):
        out = self.run_cli("doctor")
        self.assertNotIn("FAIL", out)
        self.assertIn("github board readable (4 columns", out)

    def test_doctor_wants_gh_stack_for_one_stack_per_sprint(self):
        cfg_path = al.require_project().dir / "config.json"
        cfg = json.loads(cfg_path.read_text())
        cfg["pr"]["stack"] = "sprint"
        cfg_path.write_text(json.dumps(cfg))
        import stacking
        with mock.patch.object(stacking, "gh_stack_installed", lambda: False), self.assertRaises(SystemExit):
            out = io.StringIO()
            with redirect_stdout(out):
                al.main(["doctor"])
        self.assertIn("FAIL gh stack installed", out.getvalue())
        self.assertIn("gh extension install github/gh-stack", out.getvalue())
        cfg["pr"]["ghStack"] = False  # the user said no: chained PRs, nothing to check
        cfg_path.write_text(json.dumps(cfg))
        self.assertNotIn("FAIL", self.run_cli("doctor"))


def adf(*paras):
    return {"type": "doc", "content": [{"type": "paragraph", "content": [{"type": "text", "text": t}]} for t in paras]}


JIRA_ISSUES = {"issues": [
    {"key": "APP-1", "fields": {"summary": "Login page", "status": {"name": "To Do"}, "labels": [], "issuetype": {"name": "Story"},
                                "description": adf("Users sign in."), "issuelinks": []}},
    {"key": "APP-2", "fields": {"summary": "Session timeout", "status": {"name": "To Do"}, "labels": [], "issuetype": {"name": "Bug"},
                                "description": None, "issuelinks": [
                                    {"type": {"inward": "is blocked by"}, "inwardIssue": {"key": "APP-1", "fields": {"status": {"statusCategory": {"key": "new"}}}}}]}},
    {"key": "APP-3", "fields": {"summary": "Audit log", "status": {"name": "To Do"}, "labels": [], "issuetype": {"name": "Story"},
                                "description": None, "issuelinks": [
                                    {"type": {"inward": "is blocked by"}, "inwardIssue": {"key": "OPS-9", "fields": {"status": {"statusCategory": {"key": "done"}}}}}]}},
], "isLast": True}


class JiraTest(Base):
    def setUp(self):
        super().setUp()
        self.calls = []

        def jira_http(method, url, headers=None, data=None):
            self.calls.append((method, url, data))
            if "/search/jql" in url:
                return JIRA_ISSUES
            if url.endswith("/transitions") and method == "GET":
                return {"transitions": [{"id": "31", "name": "Review", "to": {"name": "In Review"}}]}
            if url.endswith("/transitions"):
                return None
            raise AssertionError(url)

        al.http_json = jira_http
        self.clone = self.tmp / "app"
        sh("git", "clone", "-q", str(self.origin), str(self.clone))
        os.chdir(self.clone)
        cfg = al.detect(self.clone, "https://acme.atlassian.net/jira/software/projects/APP/boards/3")["config"]
        cfg["repo"] = "o/app"
        cfg["tracker"].update(columns={"ready": "To Do", "doing": "In Progress", "review": "In Review"},
                              show=["To Do", "In Progress", "In Review"], done=["Done"])
        (self.clone / ".git" / "supersprint").mkdir()
        (self.clone / ".git" / "supersprint" / "config.json").write_text(json.dumps(cfg))
        os.environ.update(JIRA_EMAIL="me@acme.com", JIRA_API_TOKEN="tok")

    def test_jira_tickets(self):
        got = {t["id"]: t for t in json.loads(self.run_cli("tickets", "--all"))}
        self.assertEqual(got["APP-1"]["ref"], "APP-1")
        self.assertEqual(got["APP-1"]["branch"], "feat/app-1-login-page")
        self.assertEqual(got["APP-1"]["url"], "https://acme.atlassian.net/browse/APP-1")
        self.assertIn("Users sign in.", got["APP-1"]["desc"])
        self.assertEqual((got["APP-2"]["status"], got["APP-2"]["branch"]), ("blocked", "fix/app-2-session-timeout"))
        self.assertEqual(got["APP-3"]["status"], "ready")  # its blocker is done in another project
        self.assertIn("jql=project = APP AND sprint in openSprints() ORDER BY Rank", urllib.parse.unquote_plus(self.calls[0][1]))

    def test_jira_branch_ids_and_move(self):
        s = al.snapshot(al.find_project())
        self.assertEqual(s.branch_id("feat/app-12-thing"), "APP-12")
        self.assertIsNone(s.branch_id("feat/client-feedback"))
        self.run_cli("move", "app-1", "review")
        method, url, data = self.calls[-1]
        self.assertEqual((method, json.loads(data)), ("POST", {"transition": {"id": "31"}}))
        self.assertTrue(url.endswith("/issue/APP-1/transitions"))

    def test_missing_credentials(self):
        del os.environ["JIRA_API_TOKEN"]
        self.assertIn("export JIRA_EMAIL and JIRA_API_TOKEN", self.run_cli("brief"))


class ParseUrlTest(unittest.TestCase):
    def test_urls(self):
        self.assertEqual(al.parse_tracker_url("https://github.com/users/me/projects/3/views/1"),
                         {"type": "github", "owner": "me", "project": 3})
        self.assertEqual(al.parse_tracker_url("https://acme.atlassian.net/browse/APP-12"),
                         {"type": "jira", "site": "https://acme.atlassian.net", "project": "APP"})
        self.assertEqual(al.text_blockers("Depends on #4 and #5\n\n## Blockers\n#6", "Blockers"), ["6", "4", "5"])


if __name__ == "__main__":
    unittest.main()
