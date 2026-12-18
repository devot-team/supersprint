"""The ship skill's PR stacks: `supersprint.py stack plan|build` on real git repos, with a fake agent.

    python3 -m unittest discover -s tests
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_stacking import Repo, git  # noqa: E402  (Repo has no tests: importing it does not run test_stacking twice)

import supersprint as al  # noqa: E402
import stacking  # noqa: E402


class Agent:
    """A scripted agent: `resolve(prompt, cwd)` plays the resolve agent; reviewers find nothing."""

    def __init__(self, resolve=None, findings=None):
        self.resolve, self.findings, self.calls = resolve, findings or [], []

    def __call__(self, *, tool, prompt, schema, cwd, mode, **_):
        self.calls.append(mode)
        if mode == "write":
            if self.resolve is None:
                return {"summary": "", "checks": [], "stuck": "no idea", "responses": []}
            self.resolve(prompt, Path(cwd))
            return {"summary": "combined both", "checks": [], "stuck": None, "responses": []}
        if "verdict" in json.dumps(schema):
            return {"verdict": "confirmed", "severity": "major", "reason": "yes"}
        return {"findings": list(self.findings)}


class ShipStackTest(unittest.TestCase):
    setUp_ = Repo.setUp
    tearDown = Repo.tearDown
    cli = Repo.cli
    start = Repo.start
    worktree = Repo.worktree
    finish_ready = Repo.finish_ready
    handoff = Repo.handoff
    stack_on = Repo.stack

    def setUp(self):
        self.setUp_()
        self.configure(stack="sprint")
        self.patch = mock.patch.object(stacking, "gh_stack_installed", lambda: True)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def configure(self, **pr):
        cfg = json.loads((self.state / "config.json").read_text())
        cfg["pr"].update(pr)
        cfg.update({k: v for k, v in pr.items() if k == "checks"})
        cfg["pr"].pop("checks", None)
        (self.state / "config.json").write_text(json.dumps(cfg))

    def finished(self, order):
        """Ready tickets 1, 2 (stacked on 1) and 3, finished in `order`."""
        self.start()
        self.finish_ready("1")
        self.stack_on("2", "1")
        self.finish_ready("2", change="two = 2\n")
        self.finish_ready("3", change="three = 3\n")
        for n, tid in enumerate(order):
            stacking.set_meta(self.state / "handoffs" / f"{tid}.md", "updated", f"2026-01-01T00:00:0{n}")

    def stack(self, action, agent=None, *args):
        with mock.patch("adapters.run_agent", agent or Agent()):
            return json.loads(self.cli("stack", action, *args))

    def ids(self, out):
        return [[t["id"] for t in s["tickets"]] for s in out["stacks"]]

    def test_one_stack_per_sprint_keeps_chains_and_finish_order(self):
        self.finished(["3", "1", "2"])
        out = self.stack("plan")
        self.assertEqual(self.ids(out), [["3", "1", "2"]])
        self.assertEqual([t["parent"] for t in out["stacks"][0]["tickets"]], ["main", "feat/3-three", "feat/1-one"])

    def test_build_puts_every_ticket_on_the_one_below(self):
        self.finished(["1", "2", "3"])
        out = self.stack("build")
        s = out["stacks"][0]
        self.assertEqual([t["status"] for t in s["tickets"]], ["built"] * 3)
        wt3 = self.worktree("3")
        self.assertTrue(git("-C", str(wt3), "merge-base", "--is-ancestor", "feat/2-two", "HEAD") == "")
        self.assertEqual(git("-C", str(wt3), "rev-parse", "HEAD^"), git("-C", str(self.clone), "rev-parse", "feat/2-two"))
        self.assertIn("base: feat/2-two", (self.state / "handoffs" / "3.md").read_text())
        self.assertIn(f"commit: {git('-C', str(wt3), 'rev-parse', 'HEAD')}", (self.state / "handoffs" / "3.md").read_text())
        self.assertTrue(s["commands"][-1].endswith("gh stack link feat/1-one feat/2-two feat/3-three"), s["commands"][-1])
        self.assertIn("--base feat/2-two", next(c for c in s["commands"] if "--head feat/3-three" in c))
        # again: nothing moves, nothing runs
        before = git("-C", str(wt3), "rev-parse", "HEAD")
        agent = Agent()
        again = self.stack("build", agent)
        self.assertEqual([t["status"] for t in again["stacks"][0]["tickets"]], ["built"] * 3)
        self.assertEqual(git("-C", str(wt3), "rev-parse", "HEAD"), before)
        self.assertEqual(agent.calls, [])

    def test_a_ticket_an_agent_combined_during_the_sprint_is_reviewed(self):
        self.finished(["1", "2", "3"])
        self.stack("build")
        note = self.state / "handoffs" / "1.md"
        stacking.set_meta(note, "resolved", "moved onto #3 during the sprint, and an agent combined the two")
        agent = Agent()
        out = self.stack("build", agent)
        self.assertEqual([t["status"] for t in out["stacks"][0]["tickets"]], ["built"] * 3)
        self.assertEqual(agent.calls, ["check"])  # one combine review of #1 only
        self.assertNotIn("resolved:", note.read_text())

    def test_chains_mode_leaves_independent_tickets_on_the_trunk(self):
        self.configure(stack="chains")
        self.finished(["1", "2", "3"])
        out = self.stack("build")
        self.assertEqual(self.ids(out), [["1", "2", "3"]])
        self.assertEqual([t["parent"] for t in out["stacks"][0]["tickets"]], ["main", "feat/1-one", "main"])
        self.assertFalse(out["link"])
        self.assertNotIn("gh stack link", "\n".join(out["stacks"][0]["commands"]))

    def test_chains_mode_stops_a_ticket_with_unstaged_changes(self):
        self.configure(stack="chains")
        self.start("1")
        self.finish_ready("1")
        self.stack("build")
        with (self.worktree("1") / "t1.py").open("a") as f:
            f.write("y = 2\n")
        out = self.stack("build")
        ticket = out["stacks"][0]["tickets"][0]
        self.assertEqual(ticket["status"], "stopped")
        self.assertIn("unstaged changes", ticket["reason"])
        self.assertEqual(out["stacks"][0]["commands"], [])

    def test_staged_tickets_are_committed_with_their_message(self):
        self.tearDown()
        Repo.setUp(self, commits=False)
        self.configure(stack="sprint")
        self.start()
        self.finish_ready("1")
        self.finish_ready("3", change="three = 3\n")
        out = self.stack("build")
        self.assertEqual([t["status"] for t in out["stacks"][0]["tickets"]], ["built", "built"])
        self.assertEqual(git("-C", str(self.worktree("3")), "log", "-2", "--format=%s"), "feat: ticket 3\nfeat: ticket 1")

    def test_a_ticket_with_nothing_to_ship_stops_its_stack(self):
        self.tearDown()
        Repo.setUp(self, commits=False)
        self.configure(stack="sprint")
        self.start("1", "3")
        self.finish_ready("1")
        self.finish_ready("3", change="three = 3\n")
        stacking.set_meta(self.state / "handoffs" / "3.md", "updated", "2099-01-01T00:00:00")
        git("-C", str(self.worktree("1")), "reset", "-q")  # someone unstaged #1: no commit, nothing staged
        out = self.stack("build")
        s = out["stacks"][0]
        self.assertEqual([(t["id"], t["status"]) for t in s["tickets"]], [("1", "stopped"), ("3", "waiting")])
        self.assertIn("nothing to ship", s["tickets"][0]["reason"])
        self.assertEqual(s["commands"], [])

    def test_plan_counts_the_commits_of_a_ticket_rebased_by_hand(self):
        self.start("1", "3")
        self.finish_ready("1")
        self.finish_ready("3", change="three = 3\n")
        stacking.set_meta(self.state / "handoffs" / "3.md", "updated", "2099-01-01T00:00:00")
        wt = str(self.worktree("3"))
        git("-C", wt, "rebase", "-q", "--onto", "feat/1-one", "origin/main")  # its handoff commit is gone
        Path(wt, "more.py").write_text("m = 1\n")
        git("-C", wt, "add", "more.py")
        git("-C", wt, "commit", "-qm", "fix: more")
        out = self.stack("plan")
        self.assertEqual([(x["id"], x["commits"]) for x in out["squash"]], [("3", 2)])

    def test_a_ticket_squashed_by_hand_follows_the_ticket_below_when_the_build_moves_it(self):
        """#3 sits on #2; the developer squashed #3 by hand, so its handoff commit is gone. The trunk
        moved, so the build rebuilds #1 and #2 first: #3's own commits are those on #2's old tip."""
        self.finished(["1", "2", "3"])
        self.stack("build")
        wt3, wt2 = str(self.worktree("3")), str(self.worktree("2"))
        old2 = git("-C", wt2, "rev-parse", "HEAD")
        Path(wt3, "more.py").write_text("m = 1\n")
        git("-C", wt3, "add", "more.py")
        git("-C", wt3, "commit", "-qm", "fix: more")
        git("-C", wt3, "reset", "-q", "--soft", "feat/2-two")
        git("-C", wt3, "commit", "-qm", "feat: ticket 3, squashed")
        (self.clone / "main.py").write_text("m = 0\n")
        git("-C", str(self.clone), "add", "main.py")
        git("-C", str(self.clone), "commit", "-qm", "trunk moved")
        git("-C", str(self.clone), "push", "-q", "origin", "main")
        out = self.stack("build")
        s = out["stacks"][0]
        self.assertEqual([t["status"] for t in s["tickets"]], ["built"] * 3, s["tickets"])
        new2 = git("-C", wt2, "rev-parse", "HEAD")
        self.assertNotEqual(new2, old2)
        self.assertEqual(git("-C", wt3, "rev-parse", "HEAD^"), new2)
        self.assertEqual(git("-C", wt3, "log", "--format=%s", "feat/2-two..HEAD"), "feat: ticket 3, squashed")
        self.assertEqual(git("-C", wt3, "diff", "--name-only", "feat/2-two", "HEAD"), "more.py\nt3.py")
        self.assertTrue(Path(wt3, "main.py").is_file())
        self.assertIn(f"commit: {git('-C', wt3, 'rev-parse', 'HEAD')}", (self.state / "handoffs" / "3.md").read_text())

    def test_tickets_each_amended_by_hand_keep_their_own_commit_on_the_old_tip_below(self):
        """The developer amended #1, #2 and #3 each in place: #2 still sits on #1's old commit and #3 on
        #2's. Every handoff commit is gone, and no branch tip is under a ticket. A ticket's own commit
        is the one above the parent of its old handoff commit."""
        self.finished(["1", "2", "3"])
        self.stack("build")
        wts = {n: str(self.worktree(n)) for n in "123"}
        old = {n: git("-C", wts[n], "rev-parse", "HEAD") for n in "123"}
        # amend top-down so each branch keeps the old commit of the one below it
        for n in "321":
            git("-C", wts[n], "commit", "-q", "--amend", "-m", f"feat: ticket {n}, amended")
        out = self.stack("build")
        s = out["stacks"][0]
        self.assertEqual([t["status"] for t in s["tickets"]], ["built"] * 3, s["tickets"])
        for below, n in (("main", "1"), ("feat/1-one", "2"), ("feat/2-two", "3")):
            self.assertEqual(git("-C", wts[n], "log", "--format=%s", f"{below}..HEAD"), f"feat: ticket {n}, amended")
            self.assertNotEqual(git("-C", wts[n], "rev-parse", "HEAD"), old[n])

    def test_own_commits_are_unknown_when_nothing_below_is_in_the_history(self):
        self.finished(["1", "2", "3"])
        self.stack("build")
        wt3 = str(self.worktree("3"))
        handoff = git("-C", wt3, "rev-parse", "HEAD")
        git("-C", wt3, "commit", "-q", "--amend", "-m", "feat: ticket 3, reworded")
        git("-C", wt3, "rebase", "-q", "--onto", "origin/main", "feat/2-two")  # on none of the refs offered
        t = {"commit": handoff, "sitsOn": "feat/2-two", "belowWas": git("-C", wt3, "rev-parse", "feat/1-one")}
        self.assertIsNone(stacking.own_commits(wt3, t, "feat/2-two"))
        builder = stacking.Builder({}, {"base": "main"}, self.state, self.state / "runs" / "x", None)
        _, why = builder.prepare({**t, "id": "3", "worktree": wt3, "branch": "feat/3-three"}, "feat/2-two")
        self.assertIn(f"sits neither on feat/2-two nor on {t['belowWas'][:12]}, where feat/2-two was before", why)

    def conflicting(self):
        """Tickets 1 and 3 both change a.py, each in its one handoff commit; 3 finishes last, so it
        goes on top of 1."""
        self.start("1", "3")
        (self.worktree("1") / "a.py").write_text("x = 1\n")
        self.finish_ready("1")
        (self.worktree("3") / "a.py").write_text("x = 3\n")
        self.finish_ready("3", change="three = 3\n")
        stacking.set_meta(self.state / "handoffs" / "3.md", "updated", "2099-01-01T00:00:00")

    def resolve_both(self, prompt, wt):
        self.assertIn("conflicts in: `a.py`", prompt)
        (wt / "a.py").write_text("x = 1\ny = 3\n")
        git("-C", str(wt), "add", "a.py")

    def test_a_conflict_goes_to_one_resolve_agent_then_one_combine_review(self):
        self.conflicting()
        agent = Agent(self.resolve_both)
        out = self.stack("build", agent)
        t3 = out["stacks"][0]["tickets"][1]
        self.assertEqual(t3["status"], "built", t3)
        self.assertEqual(t3["resolved"], ["resolved the conflicts in a.py with feat/1-one"])
        self.assertEqual(agent.calls, ["write", "check"])  # the resolve agent, then the one combine review
        wt = self.worktree("3")
        self.assertEqual((wt / "a.py").read_text(), "x = 1\ny = 3\n")
        self.assertEqual(git("-C", str(wt), "rev-parse", "HEAD^"), git("-C", str(self.clone), "rev-parse", "feat/1-one"))
        self.assertEqual(git("-C", str(wt), "log", "-1", "--format=%s"), "feat: ticket 3")
        self.assertNotIn("resolved:", (self.state / "handoffs" / "3.md").read_text())

    def test_an_unresolved_conflict_aborts_the_rebase_and_the_rerun_starts_over(self):
        self.conflicting()
        wt = self.worktree("3")
        before = git("-C", str(wt), "rev-parse", "HEAD")
        out = self.stack("build", Agent())  # the agent is stuck
        s = out["stacks"][0]
        self.assertEqual([t["status"] for t in s["tickets"]], ["built", "stopped"])
        self.assertIn("The rebase was aborted", s["tickets"][1]["reason"])
        self.assertEqual(s["tickets"][1]["conflicts"], ["a.py"])
        self.assertFalse(stacking.rebasing(wt))
        self.assertEqual(git("-C", str(wt), "rev-parse", "HEAD"), before)  # as it was before this ship
        self.assertEqual(s["stoppedAt"], "3")
        self.assertEqual(s["commands"], [])  # nothing is published for a stopped stack
        # the developer rebases by hand; the next ship runs from the start and checks the combine
        stacking.git(wt, "rebase", "--onto", "feat/1-one", "HEAD^")  # stops on the conflict
        (wt / "a.py").write_text("x = 1\n")
        git("-C", str(wt), "add", "a.py")
        git("-C", str(wt), "-c", "core.editor=true", "rebase", "--continue")
        again = self.stack("build", Agent())
        self.assertEqual([t["status"] for t in again["stacks"][0]["tickets"]], ["built", "built"])
        self.assertEqual(git("-C", str(wt), "rev-parse", "HEAD^"), git("-C", str(self.clone), "rev-parse", "feat/1-one"))

    FINDING = {"severity": "major", "file": "a.py", "line": 2, "issue": "lost y = 3",
               "evidence": "the combine kept only x = 1", "fix": None, "introduced": True, "class": "combine"}

    def test_combine_findings_are_shown_and_do_not_stop_the_stack(self):
        self.conflicting()
        agent = Agent(self.resolve_both, findings=[self.FINDING])
        out = self.stack("build", agent)
        s = out["stacks"][0]
        t3 = s["tickets"][1]
        self.assertEqual(t3["status"], "built", t3)
        self.assertEqual(t3["findings"], [self.FINDING])
        self.assertTrue(s["commands"])
        self.assertIsNone(s["stoppedAt"])
        self.assertNotIn("resolved:", (self.state / "handoffs" / "3.md").read_text())

    def test_combine_findings_persist_until_the_commit_changes(self):
        self.conflicting()
        self.stack("build", Agent(self.resolve_both, findings=[self.FINDING]))
        agent = Agent()
        again = self.stack("build", agent)
        t3 = again["stacks"][0]["tickets"][1]
        self.assertEqual(t3["status"], "built")
        self.assertEqual(t3["findings"], [self.FINDING])
        self.assertEqual(agent.calls, [])
        wt = self.worktree("3")
        (wt / "a.py").write_text("x = 1\ny = 3\nz = 1\n")
        git("-C", str(wt), "add", "a.py")
        amended = self.stack("build", Agent())
        t3 = amended["stacks"][0]["tickets"][1]
        self.assertEqual(t3["status"], "built")
        self.assertEqual(t3["findings"], [])
        self.assertNotIn("combineFindings:", (self.state / "handoffs" / "3.md").read_text())

    def built_two(self):
        """Tickets 1 and 3 built into one stack, 3 on top of 1."""
        self.start("1", "3")
        self.finish_ready("1")
        self.finish_ready("3", change="three = 3\n")
        stacking.set_meta(self.state / "handoffs" / "3.md", "updated", "2099-01-01T00:00:00")
        out = self.stack("build")
        self.assertEqual([t["status"] for t in out["stacks"][0]["tickets"]], ["built", "built"])
        return out

    def verify(self, out):
        """`stack verify` on the build's file: (exit code, output)."""
        import subprocess
        r = subprocess.run([sys.executable, str(Path(stacking.__file__).with_name("supersprint.py")), "stack", "verify",
                            out["built"]], capture_output=True, text=True)
        return r.returncode, r.stdout.strip()

    def amend(self, tid):
        wt = self.worktree(tid)
        (wt / f"amended{tid}.py").write_text("a = 1\n")
        git("-C", str(wt), "add", f"amended{tid}.py")
        git("-C", str(wt), "commit", "-q", "--amend", "--no-edit")

    def test_verify_passes_when_nothing_moved(self):
        out = self.built_two()
        self.assertEqual(self.verify(out), (0, "ok"))

    def test_verify_fails_for_both_tickets_when_the_lower_one_changed_after_build(self):
        out = self.built_two()
        self.amend("1")
        code, text = self.verify(out)
        self.assertEqual(code, 1, text)
        lines = text.splitlines()
        self.assertTrue(any(line.startswith("#1: its branch is") for line in lines), text)
        self.assertTrue(any(line.startswith("#3: #1 below it is") for line in lines), text)

    def test_verify_fails_when_the_upper_ticket_changed_after_build(self):
        out = self.built_two()
        self.amend("3")
        code, text = self.verify(out)
        self.assertEqual(code, 1, text)
        self.assertEqual([line.split(":")[0] for line in text.splitlines()], ["#3"], text)
        self.assertIn("run ship again", text)

    def test_verify_fails_while_a_rebase_is_in_progress(self):
        out = self.built_two()
        wt = self.worktree("3")
        stacking.git(wt, "rebase", "--exec", "false", "HEAD^", env=stacking.NO_EDITOR)  # stops after its one commit
        self.assertTrue(stacking.rebasing(wt))
        code, text = self.verify(out)
        self.assertEqual(code, 1, text)
        self.assertIn("#3: a rebase is in progress", text)

    def test_the_push_commands_publish_the_built_commit_with_an_explicit_lease(self):
        out = self.built_two()
        s = out["stacks"][0]
        for t in s["tickets"]:
            branch, built = t["branch"], t["commit"]
            push = next(c for c in s["commands"] if " push " in c and branch in c)
            self.assertIn(f"--force-with-lease=refs/heads/{branch}: ", push)  # no remote branch yet: it must not exist
            self.assertTrue(push.endswith(f"origin {built}:refs/heads/{branch}"), push)
            self.assertNotIn(" -u ", push)
        # run them: origin gets exactly the built commits, and the branches track them
        wt1 = self.worktree("1")
        for c in s["commands"]:
            if c.startswith("git "):
                import subprocess
                subprocess.run(c, shell=True, check=True, capture_output=True)
        for t in s["tickets"]:
            self.assertEqual(git("-C", str(wt1), "rev-parse", f"origin/{t['branch']}"), t["commit"])
            self.assertEqual(git("-C", str(wt1), "rev-parse", "--abbrev-ref", f"{t['branch']}@{{u}}"), f"origin/{t['branch']}")
        # the next build leases on the commit now on origin
        self.amend("1")
        again = self.stack("build")
        push = next(c for c in again["stacks"][0]["commands"] if " push " in c and "feat/1-one" in c)
        self.assertIn(f"--force-with-lease=refs/heads/feat/1-one:{s['tickets'][0]['commit']} ", push)

    def test_the_tickets_below_a_stop_publish_when_built_on_their_own(self):
        self.conflicting()
        self.stack("build", Agent())
        out = self.stack("build", Agent(), "1")
        s = out["stacks"][0]
        self.assertEqual([(t["id"], t["status"]) for t in s["tickets"]], [("1", "built")])
        self.assertIsNone(s["stoppedAt"])
        self.assertTrue(s["commands"])
        self.assertTrue(any("feat/1-one" in c for c in s["commands"]))
        self.assertFalse(any("feat/3-three" in c for c in s["commands"]))


    # A handoff's `base:` is what the loop wrote; the branch may sit somewhere else by now.

    def rebased_by_hand(self):
        """#3 was finished on the trunk, then the developer rebased it onto #1's branch."""
        self.start("1", "3")
        self.finish_ready("1")
        self.finish_ready("3", change="three = 3\n")
        git("-C", str(self.worktree("3")), "rebase", "-q", "feat/1-one")
        self.assertIn("base: main", (self.state / "handoffs" / "3.md").read_text())

    def test_a_ticket_rebased_onto_another_ticket_ships_on_it(self):
        self.configure(stack="chains")
        self.rebased_by_hand()
        note = self.state / "handoffs" / "3.md"
        out = self.stack("plan")
        self.assertEqual(out["warnings"], ["#3: its handoff says base `main`, but its branch sits on `feat/1-one`; ship uses `feat/1-one`"])
        self.assertEqual([(t["id"], t["parent"]) for t in out["stacks"][0]["tickets"]], [("1", "main"), ("3", "feat/1-one")])
        self.assertIn("base: main", note.read_text())  # plan changes nothing
        built = self.stack("build")
        self.assertEqual([t["status"] for t in built["stacks"][0]["tickets"]], ["built", "built"])
        self.assertIn("base: feat/1-one", note.read_text())
        self.assertIn("--base feat/1-one", next(c for c in built["stacks"][0]["commands"] if "--head feat/3-three" in c))
        self.assertEqual(self.stack("plan")["warnings"], [])  # the note follows git now

    def on_my_open_pr(self):
        """#1 is shipped: its branch is pushed, and it is my open PR #81. #3 sits on it, rebased by hand."""
        self.rebased_by_hand()
        git("-C", str(self.worktree("1")), "push", "-q", "origin", "feat/1-one")
        stacking.set_meta(self.state / "handoffs" / "1.md", "status", "shipped")
        cfg = json.loads((self.state / "config.json").read_text())
        (self.state / "config.json").write_text(json.dumps({**cfg, "repo": "o/app"}))
        return [{"number": 81, "headRefName": "feat/1-one", "baseRefName": "main", "author": {"login": "me"}, "url": "u"}]

    def ship(self, prs, *args):
        with mock.patch.object(al, "gh_json", lambda *a: prs), mock.patch.object(al, "gh", lambda *a: "me\n"):
            return self.stack("build", None, *args)

    def test_a_ticket_whose_pr_is_open_ships_again_onto_the_pr_below_it(self):
        """Run again for review feedback, the ticket is ready while its PR is open. Its own PR is
        the top of my open stack: the ticket must not go on top of itself."""
        prs = self.on_my_open_pr()
        prs.append({"number": 96, "headRefName": "feat/3-three", "baseRefName": "feat/1-one", "author": {"login": "me"}, "url": "u"})
        [s] = self.ship(prs)["stacks"]
        self.assertEqual(s["anchor"], {"kind": "own", "branch": "feat/1-one", "prs": [81]})
        self.assertEqual([(t["id"], t["status"], t["parent"]) for t in s["tickets"]], [("3", "built", "feat/1-one")])
        self.assertIn("gh pr edit 96 -R o/app --base feat/1-one", s["commands"])
        self.assertTrue(s["commands"][-1].endswith("gh stack link 81 feat/3-three"), s["commands"][-1])

    def test_a_ticket_on_local_changes_of_an_open_pr_waits_for_their_push(self):
        """I amended the branch of my open PR and put the ticket on it, without pushing. Ship must not
        move the ticket back onto the pushed copy, nor publish it on top of commits GitHub lacks."""
        prs = self.on_my_open_pr()
        wt1, wt3 = self.worktree("1"), self.worktree("3")
        git("-C", str(wt1), "commit", "-q", "--amend", "-m", "feat: ticket 1, after review")
        git("-C", str(wt3), "rebase", "-q", "--onto", "feat/1-one", "HEAD^")
        before = git("-C", str(wt3), "rev-parse", "HEAD")
        [s] = self.ship(prs)["stacks"]
        t3 = s["tickets"][0]
        self.assertEqual(t3["status"], "stopped", t3)
        self.assertIn("`feat/1-one` has 1 local commit(s) that are not on origin", t3["reason"])
        self.assertIn(f"git -C {wt3} push --force-with-lease origin feat/1-one", t3["reason"])
        self.assertEqual(git("-C", str(wt3), "rev-parse", "HEAD"), before)
        self.assertEqual(s["commands"], [])
        git("-C", str(wt1), "push", "-q", "--force", "origin", "feat/1-one")  # pushed: the ticket ships where it is
        [s] = self.ship(prs)["stacks"]
        self.assertEqual((s["tickets"][0]["status"], s["tickets"][0]["parent"]), ("built", "feat/1-one"))
        self.assertEqual(git("-C", str(wt3), "rev-parse", "HEAD"), before)

    def test_a_ticket_rebased_onto_my_open_pr_joins_that_stack(self):
        """The ticket's handoff says the trunk; its branch is one commit on top of an open PR's branch.
        It must not count that PR's commits as its own and ask to squash them."""
        prs = self.on_my_open_pr()
        wt = self.worktree("3")
        before = git("-C", str(wt), "rev-parse", "HEAD")
        out = self.ship(prs)
        [s] = out["stacks"]
        self.assertEqual(s["anchor"], {"kind": "own", "branch": "feat/1-one", "prs": [81]})
        self.assertEqual(out["squash"], [])
        self.assertEqual([(t["id"], t["status"], t["parent"]) for t in s["tickets"]], [("3", "built", "feat/1-one")])
        self.assertIn("sits on `feat/1-one` (PR #81)", out["warnings"][0])
        self.assertEqual(git("-C", str(wt), "rev-parse", "HEAD"), before)  # already there: nothing moved
        self.assertIn("--base feat/1-one", "\n".join(s["commands"]))

    def test_a_branch_ship_does_not_know_is_never_squashed_into_the_ticket(self):
        self.start("3")
        self.finish_ready("3", change="three = 3\n")
        git("-C", str(self.clone), "checkout", "-q", "-b", "spike")
        (self.clone / "spike.py").write_text("s = 1\n")
        git("-C", str(self.clone), "add", "spike.py")
        git("-C", str(self.clone), "commit", "-qm", "spike")
        git("-C", str(self.clone), "checkout", "-q", "main")
        wt = self.worktree("3")
        git("-C", str(wt), "rebase", "-q", "spike")
        before = git("-C", str(wt), "rev-parse", "HEAD")
        out = self.stack("build", None, "--squash")
        t3 = out["stacks"][0]["tickets"][0]
        self.assertEqual(t3["status"], "stopped")
        self.assertIn("include the branch `spike`", t3["reason"])
        self.assertIn(f"rebase --onto origin/main spike", t3["reason"])
        self.assertEqual(git("-C", str(wt), "rev-parse", "HEAD"), before)
        self.assertEqual(git("-C", str(wt), "log", "-2", "--format=%s"), "feat: ticket 3\nspike")

    def test_a_ticket_stays_on_a_branch_that_changed_under_it(self):
        """#2 was built on #1; #1's commit was amended since. #2 still belongs on #1, not on the trunk."""
        self.finished(["1", "2", "3"])
        self.stack("build")
        git("-C", str(self.worktree("1")), "commit", "-q", "--amend", "-m", "feat: ticket 1, reworded")
        out = self.stack("plan")
        self.assertEqual(out["warnings"], [])
        self.assertEqual([t["parent"] for t in out["stacks"][0]["tickets"]], ["main", "feat/1-one", "feat/2-two"])

    def test_the_risk_paths_are_what_the_ticket_changes_on_its_parent(self):
        cfg = json.loads((self.state / "config.json").read_text())
        (self.state / "config.json").write_text(json.dumps({**cfg, "sensitivePaths": ["secrets/"]}))
        self.start("1", "3")
        (self.worktree("1") / "secrets").mkdir()
        (self.worktree("1") / "secrets" / "k.py").write_text("k = 1\n")
        self.finish_ready("1")
        self.finish_ready("3", change="three = 3\n")
        one, three = self.state / "handoffs" / "1.md", self.state / "handoffs" / "3.md"
        stacking.set_meta(three, "updated", "2099-01-01T00:00:00")
        stacking.set_meta(three, "risk", "high")               # what a diff against the wrong base found:
        stacking.set_meta(three, "sensitive", "secrets/k.py")  # #1's file
        out = self.stack("build")
        t1, t3 = out["stacks"][0]["tickets"]
        self.assertEqual((t1["risk"], t1["sensitive"]), ("high", "secrets/k.py"))
        self.assertEqual((t3["risk"], t3.get("sensitive")), ("normal", None))
        self.assertIn("risk: high\n", one.read_text())
        self.assertIn("sensitive: secrets/k.py\n", one.read_text())
        self.assertIn("risk: normal", three.read_text())
        self.assertNotIn("sensitive:", three.read_text())


def runmodel_state(state_dir: Path, job_id: str) -> str:
    """How the board reads a ship job: its state in `runmodel.jobs`."""
    import runmodel
    return next(j["state"] for j in runmodel.jobs(state_dir / "runs") if j["id"] == job_id)


class Shell:
    """`supersprint.run_shell` for publishing: git commands run for real (they push to the local
    origin), `gh pr create` answers with a PR address, other gh commands do nothing; `fail` names a
    piece of a command that fails instead."""

    def __init__(self, fail: str = ""):
        self.calls, self.fail, self.n = [], fail, 40

    def __call__(self, cmd, cwd):
        import subprocess
        self.calls.append(cmd)
        if self.fail and self.fail in cmd:
            return subprocess.CompletedProcess(cmd, 1, "", "! [rejected] (stale info)")
        if cmd.startswith("git "):
            return subprocess.run(cmd, shell=True, cwd=cwd, capture_output=True, text=True)
        if cmd.startswith("gh pr create"):
            self.n += 1
            return subprocess.CompletedProcess(cmd, 0, f"https://github.com/acme/app/pull/{self.n}\n", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")


class ShipJobTest(unittest.TestCase):
    """`supersprint.py ship`: the ship skill's steps as a job. It builds, then runs the exact commands
    after checking nothing moved, then marks and moves the tickets. With `--hold` the build waits with
    those commands, and `--publish` runs them."""

    setUp_ = Repo.setUp
    tearDown = Repo.tearDown
    cli = Repo.cli
    start = Repo.start
    worktree = Repo.worktree
    finish_ready = Repo.finish_ready
    handoff = Repo.handoff
    setUp = ShipStackTest.setUp
    configure = ShipStackTest.configure
    amend = ShipStackTest.amend

    def two_ready(self):
        self.start("1", "3")
        self.finish_ready("1")
        self.finish_ready("3", change="three = 3\n")
        stacking.set_meta(self.state / "handoffs" / "3.md", "updated", "2099-01-01T00:00:00")

    def ship(self, *args, agent=None, shell=None):
        with mock.patch("adapters.run_agent", agent or Agent()), mock.patch.object(al, "run_shell", shell or Shell()):
            return json.loads(self.cli("ship", *args))

    def job(self, job_id):
        import runner
        return runner.Job(self.state / "runs" / job_id).state()

    def tracker(self):
        return {str(t["id"]): t["status"] for t in json.loads((self.state / "tickets.json").read_text())}

    def test_one_ship_builds_then_runs_the_commands_the_plan_showed(self):
        self.two_ready()
        planned = json.loads(self.cli("stack", "plan"))
        [preview] = [s["preview"] for s in planned["stacks"]]
        self.assertFalse(any("commands" in s for s in planned["stacks"]))  # a plan's commands are only for reading
        self.assertEqual(self.tracker(), {"1": "Todo", "2": "Todo", "3": "Todo"})
        shell = Shell()
        out = self.ship(shell=shell)
        self.assertEqual(out["outcome"], "shipped")
        job = self.job(out["job"])
        self.assertEqual((job["phase"], job["outcome"]), ("finished", "shipped"))
        self.assertEqual([s["name"] for s in job["steps"]], ["build", "verify", "stack 1"])
        [built] = job["stacks"]
        self.assertEqual(shell.calls, built["commands"])
        # what the plan showed, with the commit and the lease the build filled in
        import shlex
        filled = list(preview)
        for t in built["tickets"]:
            to, q = f"refs/heads/{t['branch']}", shlex.quote
            filled = [c.replace(q(to + ":") + stacking.LEASE_AT_BUILD, q(to + ":" + (t.get("remoteCommit") or "")))
                       .replace(stacking.BUILT_COMMIT + q(":" + to), q(t["commit"] + ":" + to)) for c in filled]
        self.assertEqual(filled, built["commands"])
        self.assertEqual(self.tracker(), {"1": "Code Review", "2": "Todo", "3": "Code Review"})
        for t in built["tickets"]:
            self.assertIn("status: shipped", (self.state / "handoffs" / f"{t['id']}.md").read_text())

    def test_a_ship_publishes_only_the_stacks_the_person_confirmed(self):
        self.two_ready()
        [preview] = [s["preview"] for s in json.loads(self.cli("stack", "plan"))["stacks"]]
        shell = Shell()
        out = self.ship("--confirmed", stacking.digest(preview), shell=shell)  # nothing changed since the plan
        self.assertEqual(out["outcome"], "shipped")
        self.assertEqual([s["name"] for s in self.job(out["job"])["steps"]], ["build", "confirm", "verify", "stack 1"])
        self.assertTrue(shell.calls)

    def test_a_ship_whose_stacks_changed_since_the_confirmation_pushes_nothing(self):
        self.two_ready()
        [preview] = [s["preview"] for s in json.loads(self.cli("stack", "plan"))["stacks"]]
        note = self.state / "handoffs" / "3.md"  # after the plan was shown: the PR it opens is another
        body = note.read_text()
        self.assertIn("## PR title\n", body)
        note.write_text(body.replace("## PR title\n", "## PR title\n\nfeat: another title\n\n## Was the title\n", 1))
        shell = Shell()
        with self.assertRaises(SystemExit):
            self.ship("--confirmed", stacking.digest(preview), shell=shell)
        self.assertEqual(shell.calls, [])
        [job] = [j for j in (self.state / "runs").iterdir() if j.name.startswith("ship-")]
        job = self.job(job.name)
        self.assertEqual((job["phase"], job["outcome"]), ("failed", "failed"))
        self.assertEqual([(s["name"], s["state"]) for s in job["steps"]], [("build", "done"), ("confirm", "failed")])
        self.assertIn("The stacks changed since the confirmation showed them, so nothing was pushed", job["error"])
        self.assertTrue(job["stacks"][0]["commands"])  # what it would have run, for the person to read
        self.assertEqual(self.tracker(), {"1": "Todo", "2": "Todo", "3": "Todo"})

    def test_a_held_build_waits_and_publish_runs_the_exact_commands_then_marks_and_moves(self):
        self.two_ready()
        built = self.ship("--hold")
        job = self.job(built["job"])
        self.assertEqual((job["kind"], job["phase"], job["ids"]), ("ship", "waiting", []))
        self.assertEqual([[t["status"] for t in s["tickets"]] for s in built["stacks"]], [["built", "built"]])
        self.assertEqual(self.tracker(), {"1": "Todo", "2": "Todo", "3": "Todo"})  # nothing moved yet
        shell = Shell()
        out = self.ship("--publish", built["job"], shell=shell)
        self.assertEqual(shell.calls, built["stacks"][0]["commands"])  # exactly those, in order
        self.assertEqual(out["outcome"], "shipped")
        self.assertEqual(out["stacks"], [{"tickets": [{"id": "1", "ref": "#1", "pr": "https://github.com/acme/app/pull/41"},
                                                      {"id": "3", "ref": "#3", "pr": "https://github.com/acme/app/pull/42"}]}])
        for tid, n in (("1", 41), ("3", 42)):
            note = (self.state / "handoffs" / f"{tid}.md").read_text()
            self.assertIn("status: shipped", note)
            self.assertIn(f"pr: https://github.com/acme/app/pull/{n}", note)
            body = (self.state / "plans" / f"{tid}.pr.md").read_text()
            self.assertTrue(body.startswith(f"#### Ticket [#{tid}]("), body)
        self.assertEqual(self.tracker(), {"1": "Code Review", "2": "Todo", "3": "Code Review"})
        for t in built["stacks"][0]["tickets"]:  # origin has exactly the built commits
            self.assertEqual(git("-C", str(self.clone), "ls-remote", "origin", t["branch"]).split()[0], t["commit"])
        job = self.job(built["job"])
        self.assertEqual((job["phase"], job["outcome"]), ("finished", "shipped"))
        self.assertEqual([s["name"] for s in job["steps"]], ["build", "verify", "stack 1"])

    def test_a_body_written_after_the_build_wins(self):
        self.two_ready()
        built = self.ship("--hold")
        (self.state / "plans").mkdir(exist_ok=True)
        (self.state / "plans" / "1.pr.md").write_text("the skill's own body\n")
        self.ship("--publish", built["job"])
        self.assertEqual((self.state / "plans" / "1.pr.md").read_text(), "the skill's own body\n")

    def test_a_failed_command_stops_its_stack_and_the_others_still_ship(self):
        self.configure(stack="chains")
        self.two_ready()
        built = self.ship("--hold")
        # #1 and #3 both sit on the trunk: publish them as two stacks, as two anchors would give
        import runner
        job = runner.Job(self.state / "runs" / built["job"])
        [s] = job.state()["stacks"]
        job.update(stacks=[{**s, "tickets": [t], "commands": [x["cmd"] for x in s["publish"] if x["id"] == t["id"]],
                            "publish": [x for x in s["publish"] if x["id"] == t["id"]]} for t in s["tickets"]])
        shell = Shell(fail="refs/heads/feat/1-one")  # #1's push is rejected
        out = self.ship("--publish", built["job"], shell=shell)
        self.assertEqual(len(shell.calls), 1 + 3)  # #1 stops at its push; #3 runs all three
        self.assertEqual(out["outcome"], "partial")
        self.assertEqual([t["pr"] for s in out["stacks"] for t in s["tickets"]], [None, "https://github.com/acme/app/pull/41"])
        self.assertEqual(out["failed"][0]["id"], "1")
        self.assertIn("run ship again", out["failed"][0]["error"])
        self.assertIn("status: ready", (self.state / "handoffs" / "1.md").read_text())
        self.assertEqual(self.tracker()["3"], "Code Review")

    def test_publish_refuses_after_a_ticket_was_amended(self):
        self.two_ready()
        built = self.ship("--hold")
        self.amend("3")
        shell = Shell()
        with self.assertRaises(SystemExit) as e:
            self.ship("--publish", built["job"], shell=shell)
        self.assertIn("#3: its branch is", str(e.exception.code))
        self.assertEqual(shell.calls, [])
        job = self.job(built["job"])
        self.assertEqual((job["phase"], job["outcome"]), ("failed", "failed"))
        with self.assertRaises(SystemExit):  # it is not waiting any more: build again
            self.ship("--publish", built["job"], shell=shell)

    def test_a_second_ship_is_refused_while_one_runs(self):
        import os
        import runner
        self.two_ready()
        d = stacking.new_job_dir(self.state)
        runner.Job(d).update(kind="ship", created=runner.now(), phase="build", pid=os.getpid())
        with self.assertRaises(SystemExit) as e:
            self.ship()
        self.assertIn("already running", str(e.exception.code))

    def test_only_the_newest_ship_can_be_published(self):
        self.two_ready()
        first = self.ship("--hold")
        second = self.ship("--hold")
        self.assertNotEqual(first["job"], second["job"])
        shell = Shell()
        with self.assertRaises(SystemExit) as e:
            self.ship("--publish", first["job"], shell=shell)
        self.assertIn("not the newest", str(e.exception.code))
        self.assertEqual(shell.calls, [])
        self.assertEqual(self.ship("--publish", second["job"], shell=shell)["outcome"], "shipped")

    def test_a_ticket_that_is_not_ready_is_refused_before_anything_starts(self):
        self.two_ready()
        with self.assertRaises(SystemExit) as e:
            self.ship("2")
        self.assertEqual(e.exception.code, "#2 is not ready to ship.")
        self.assertEqual(list((self.state / "runs").glob("ship-*")), [])

    def test_a_build_with_nothing_to_publish_ends_with_why(self):
        self.configure(stack="chains")
        self.start("1")
        self.finish_ready("1")
        (self.worktree("1") / "t1.py").write_text("y = 2\n")  # unstaged: it stops
        built = self.ship()
        job = self.job(built["job"])
        self.assertEqual((job["phase"], job["outcome"]), ("finished", "stopped"))
        self.assertIn("unstaged changes", job["error"])

    def detached(self, *args):
        """`ship` with the detached child's spawn recorded instead of run: (its output, the child's argv)."""
        real, spawned = al.subprocess.Popen, []

        def popen(cmd, *a, **kw):
            if "--job" not in cmd:
                return real(cmd, *a, **kw)  # git and the like run as usual
            spawned.append(cmd)
            self.assertTrue(kw.get("start_new_session"))
            return mock.Mock(pid=4321)

        with mock.patch.object(al.subprocess, "Popen", popen):
            out = json.loads(self.cli("ship", *args))
        self.assertEqual(len(spawned), 1)
        return out, spawned[0]

    def test_detach_starts_the_job_in_the_background_and_its_child_builds(self):
        import os
        self.two_ready()
        out, argv = self.detached("1", "3", "--hold", "--detach")
        self.assertEqual(argv[-3:], ["ship", "--job", out["job"]])
        self.assertEqual(out["pid"], 4321)
        job = self.job(out["job"])
        self.assertEqual((job["phase"], job["pid"], job["ids"]), ("build", 4321, ["1", "3"]))
        import runner
        runner.Job(self.state / "runs" / out["job"]).update(pid=os.getpid())  # as the parent records the child
        with mock.patch("adapters.run_agent", Agent()):
            self.cli("ship", "--job", out["job"])
        self.assertEqual(self.job(out["job"])["phase"], "waiting")
        out2, argv = self.detached("--publish", out["job"], "--detach")
        self.assertEqual((out2["job"], argv[-3:]), (out["job"], ["ship", "--job", out["job"]]))
        self.assertEqual(self.job(out["job"])["phase"], "publish")  # claimed before the child starts

    def test_a_detached_ship_publishes_in_its_child_after_the_build(self):
        import os
        import runner
        self.two_ready()
        out, _ = self.detached("--detach")
        runner.Job(self.state / "runs" / out["job"]).update(pid=os.getpid())  # as the parent records the child
        shell = Shell()
        with mock.patch("adapters.run_agent", Agent()), mock.patch.object(al, "run_shell", shell):
            self.cli("ship", "--job", out["job"])
        job = self.job(out["job"])
        self.assertEqual((job["phase"], job["outcome"]), ("finished", "shipped"))
        self.assertEqual(shell.calls, job["stacks"][0]["commands"])

    def test_publish_refuses_a_job_that_did_not_hold(self):
        self.two_ready()
        out = self.ship()
        with self.assertRaises(SystemExit) as e:
            self.ship("--publish", out["job"])
        self.assertIn("not waiting to be published", str(e.exception.code))

    def test_a_detached_ship_builds_in_its_own_process(self):
        """The background half for real: the child finds the project from the config it is given, takes
        the job over from its parent, and builds (no conflict here, so no agent is called)."""
        import time
        self.two_ready()
        out = json.loads(self.cli("ship", "--hold", "--detach"))
        deadline = time.monotonic() + 90
        while self.job(out["job"]).get("phase") == "build" and time.monotonic() < deadline:
            time.sleep(0.2)
        job = self.job(out["job"])
        log = (self.state / "runs" / out["job"] / "detached.log").read_text()
        self.assertEqual(job["phase"], "waiting", log)
        self.assertEqual(job["pid"], out["pid"])
        self.assertEqual([t["status"] for s in job["stacks"] for t in s["tickets"]], ["built", "built"])
        import os
        os.waitpid(out["pid"], 0)  # it leaves once the job waits; this test spawned it, so it reaps it
        self.assertEqual(runmodel_state(self.state, out["job"]), "waiting")

    def test_the_default_body_fills_the_template(self):
        self.start("1")
        wt = self.worktree("1")
        (wt / ".github").mkdir()
        (wt / ".github" / "PULL_REQUEST_TEMPLATE.md").write_text(
            "#### Ticket [XXX]()\n\n## Changes\n- \n\n## Testing\n<!-- how -->\n")
        note = {"id": "1", "title": "One", "card": "https://example.com/c/1", "worktree": str(wt), "risk": "high",
                "body": "## Testing\nRan the tests.\n\n## Risk\nThe parser.\n\n## How to revert\nRevert it.\n\n"
                        "## PR changes\n- Reads less.\n- Writes more.\n"}
        body = al.pr_body(al.require_project(), note)
        self.assertEqual(body, "#### Ticket [#1](https://example.com/c/1)\n\n## Changes\n\n- Reads less.\n- Writes more.\n\n"
                               "## Testing\n\nRan the tests.\n\n## Risk\n\nThe parser.\n\n## How to revert\n\nRevert it.\n")


class PlanTest(unittest.TestCase):
    """Which stack the tickets join: the trunk, the user's own open stack, or someone else's branch."""

    def t(self, tid, base, updated):
        return {"id": tid, "branch": f"feat/{tid}", "base": base, "updated": updated, "worktree": "/x"}

    PRS = [
        {"number": 10, "headRefName": "feat/a", "baseRefName": "main", "author": {"login": "me"}},
        {"number": 11, "headRefName": "feat/b", "baseRefName": "feat/a", "author": {"login": "me"}},
        {"number": 12, "headRefName": "feat/c", "baseRefName": "feat/b", "author": {"login": "me"}},
        {"number": 20, "headRefName": "feat/theirs", "baseRefName": "main", "author": {"login": "them"}},
    ]

    def test_building_on_the_middle_of_my_open_stack_goes_on_its_top(self):
        stacks = stacking.plan([self.t("1", "feat/b", "1"), self.t("2", "main", "2")], "main", "sprint", self.PRS, "me", True)
        self.assertEqual(len(stacks), 1)
        s = stacks[0]
        self.assertEqual(s["anchor"], {"kind": "own", "branch": "feat/c", "prs": [10, 11, 12]})
        self.assertEqual([(t["id"], t["parent"]) for t in s["tickets"]], [("1", "feat/c"), ("2", "feat/1")])
        self.assertTrue(s["link"])

    def test_no_connection_to_an_open_stack_is_a_new_stack(self):
        stacks = stacking.plan([self.t("1", "main", "1")], "main", "sprint", self.PRS, "me", True)
        self.assertEqual(stacks[0]["anchor"]["kind"], "trunk")
        self.assertFalse(stacks[0]["link"])  # a single PR is not a stack

    def test_someone_elses_branch_is_only_the_base(self):
        stacks = stacking.plan([self.t("1", "feat/theirs", "1"), self.t("2", "main", "2")], "main", "sprint", self.PRS, "me", True)
        kinds = {s["anchor"]["kind"]: s for s in stacks}
        self.assertEqual(set(kinds), {"foreign", "trunk"})
        foreign = kinds["foreign"]
        self.assertEqual([(t["parent"], t["rebase"]) for t in foreign["tickets"]], [("feat/theirs", False)])
        self.assertFalse(foreign["link"])

    def test_a_tickets_own_open_pr_is_not_part_of_the_stack_below_it(self):
        mine = {"number": 13, "headRefName": "feat/1", "baseRefName": "feat/c", "author": {"login": "me"}}
        [s] = stacking.plan([self.t("1", "feat/c", "1")], "main", "sprint", self.PRS + [mine], "me", True)
        self.assertEqual(s["anchor"], {"kind": "own", "branch": "feat/c", "prs": [10, 11, 12]})
        self.assertEqual(s["tickets"][0]["parent"], "feat/c")

    def test_a_merged_base_goes_onto_the_trunk(self):
        stacks = stacking.plan([self.t("1", "feat/gone", "1")], "main", "sprint", self.PRS, "me", True)
        self.assertEqual((stacks[0]["anchor"]["kind"], stacks[0]["tickets"][0]["parent"]), ("trunk", "main"))


if __name__ == "__main__":
    unittest.main()
