"""The sprint loop against a fake adapter: batching, the fix loop, resume, the CLI end to end, and
stacking during the sprint on real git repos.

    python3 -m unittest discover -s tests
"""

from __future__ import annotations

import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
sys.stdin = io.StringIO("")  # hooks read stdin; never block on the runner's
import supersprint as al  # noqa: E402
import runner  # noqa: E402

FILES = {"1": ["a.py"], "2": ["a.py", "b.py"], "3": ["alembic/versions/x.py"], "4": ["alembic/versions/y.py"],
         "5": ["c.py"], "6": ["q.py"], "7": ["d.py"]}


class FakeAdapter:
    """Ticket 6 is infeasible, #1 passes after one fix, #5 never passes; everything else passes first time.

    The correctness reviewer raises the blocking findings; the skeptic confirms them unless `refute` is set.
    """

    def __init__(self, fail=False, refute=False):
        self.calls, self.fail, self.refute = [], fail, refute

    def __call__(self, *, tool, prompt, schema, cwd, mode, log_path, **_):
        tid, label = Path(log_path).name.split(".")[:2]
        self.calls.append((tid, label, tool, mode))
        if self.fail:
            raise RuntimeError("adapter should not be called")
        if label == "plan":
            if tid == "6":
                return {"feasible": False, "question": "which tenant?", "summary": "", "files": [], "steps": [], "risks": [],
                        "planMarkdown": "", "knowledge": []}
            return {"feasible": True, "question": None, "summary": "s", "files": FILES[tid], "steps": [], "risks": [],
                    "planMarkdown": f"# Plan for {tid}\n", "knowledge": []}
        if label == "implement" or label.startswith("fix"):
            return {"summary": "ok", "checks": [{"cmd": "make lint", "ok": True}], "stuck": None}
        if label.startswith("review"):
            round_, lens = label[len("review"):].split("-")
            bad = tid == "5" or (tid == "1" and round_ == "")
            if lens == "correctness" and bad:
                return {"findings": [{"severity": "major", "file": "a.py", "line": 3, "issue": "x", "evidence": "e", "fix": None}]}
            if lens == "standards":
                return {"findings": [{"severity": "minor", "file": "a.py", "line": 9, "issue": "Mysterious Name", "evidence": "e", "fix": None}]}
            return {"findings": []}
        if label.startswith("verify"):
            return {"verdict": "refuted" if self.refute else "confirmed", "severity": "major", "reason": "checked"}
        if label.startswith("handoff"):
            return {"summary": f"Did {tid}.", "decisions": ["Keep it simple."], "followUps": [], "openFindings": [],
                    "commitMessage": f"feat: ticket {tid}", "prTitle": f"Ticket {tid}", "prChanges": ["Adds it"]}
        raise AssertionError(label)


def ticket(tid):
    return {"id": tid, "ref": f"#{tid}", "name": f"Ticket {tid}", "url": f"u/{tid}", "desc": "d",
            "worktree": f"/w/{tid}", "branch": f"feat/{tid}-x", "base": "origin/main"}


class LoopBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.project = {"root": str(self.tmp), "dir": str(self.tmp), "briefPath": str(self.tmp / "brief.md"),
                        "checks": ["make lint"], "exclusive": ["alembic/versions/"], "maxParallel": 10, "maxFixRounds": 2}

    def make_run(self, ids, plan_only=False, agents=None, **project):
        d = self.tmp / "runs" / "r1"
        d.mkdir(parents=True, exist_ok=True)
        run = runner.Run(d, {**self.project, **project}, [ticket(i) for i in ids],
                         agents or {"default": "codex", "review": "claude"}, plan_only=plan_only)
        run.save()
        return run

    def execute(self, run, adapter, checker=lambda worktree, checks: []):
        with redirect_stdout(io.StringIO()):
            return runner.Loop(run, adapter, checker).execute()


class LoopTest(LoopBase):
    def test_full_run(self):
        fake = FakeAdapter()
        summary = self.execute(self.make_run(["1", "2", "3", "4", "5", "6"]), fake)
        self.assertEqual([(r["ref"], r["rounds"]) for r in summary["ready"]], [("#1", 1), ("#3", 0)])
        self.assertEqual(summary["ready"][0]["commitMessage"], "feat: ticket 1")
        self.assertEqual([(n["ref"], n["question"]) for n in summary["needsHuman"]],
                         [("#6", "which tenant?"), ("#5", "the same issue survived a fix (x in a.py); rethink the approach")])
        self.assertEqual([(d["ref"], d["reason"]) for d in summary["deferred"]],
                         [("#2", "overlaps #1 on a.py"), ("#4", "overlaps #3 on alembic/versions/")])
        # per-stage tools, and read-only stages flagged
        self.assertIn(("1", "review-spec", "claude", "check"), fake.calls)
        self.assertIn(("1", "verify-1", "claude", "check"), fake.calls)          # the skeptic runs with the reviewer's tool
        self.assertIn(("1", "review1-correctness", "claude", "check"), fake.calls)
        self.assertIn(("1", "plan", "codex", "read"), fake.calls)
        self.assertIn(("1", "implement", "codex", "write"), fake.calls)
        self.assertIn(("1", "fix1", "codex", "write"), fake.calls)
        # the runner, not the agents, writes plans and handoffs
        self.assertEqual((self.tmp / "plans" / "1.md").read_text(), "# Plan for 1\n")
        note = al.read_handoff(self.tmp / "handoffs" / "1.md")
        self.assertEqual((note["status"], al.section(note["body"], "Commit message")), ("ready", "feat: ticket 1"))
        self.assertEqual(al.section(note["body"], "Decisions"), "- Keep it simple.")
        self.assertEqual(al.read_handoff(self.tmp / "handoffs" / "5.md")["status"], "needs-human")
        state = json.loads((self.tmp / "runs" / "r1" / "run.json").read_text())
        self.assertEqual(state["tickets"]["1"]["rounds"], 1)
        self.assertEqual(state["tickets"]["2"]["status"], "deferred")
        self.assertTrue(state["finished"])
        self.assertIn("Ready to ship: #1, #3", runner.status_text(state))

    def test_resume_replays_finished_calls(self):
        first = self.execute(self.make_run(["1", "3", "5"]), FakeAdapter())
        again = self.execute(runner.Run.load(self.tmp / "runs" / "r1"), FakeAdapter(fail=True))
        self.assertEqual(again["ready"], first["ready"])
        self.assertEqual(again["needsHuman"], first["needsHuman"])

    def test_usage_is_saved_on_the_result_file_and_kept_from_the_stages(self):
        fake = FakeAdapter()
        usage = {"tool": "codex", "model": "gpt-5", "durationMs": 1200, "inputTokens": 10, "outputTokens": 2, "exitCode": 0}

        def with_usage(**kw):
            return {**fake(**kw), "usage": usage}
        run_dir = self.tmp / "runs" / "r1"
        first = self.execute(self.make_run(["3"]), with_usage)
        self.assertEqual(json.loads((run_dir / "3.plan.json").read_text())["usage"], usage)
        self.assertEqual(json.loads((run_dir / "3.handoff.json").read_text())["usage"], usage)
        # nothing the stages build from an answer carries it
        self.assertNotIn("usage", (self.tmp / "handoffs" / "3.md").read_text())
        self.assertNotIn("usage", json.loads((run_dir / "3.round0.json").read_text()))
        self.assertNotIn("usage", first["ready"][0])
        # a resume reads the saved answers without passing usage on
        seen = []
        loop = runner.Loop(runner.Run.load(run_dir), FakeAdapter(fail=True), lambda worktree, checks: [])
        seen.append(loop.call(ticket("3"), "plan", "plan", "p", "plan"))
        self.assertNotIn("usage", seen[0])
        self.assertEqual(seen[0]["files"], FILES["3"])
        again = self.execute(runner.Run.load(run_dir), FakeAdapter(fail=True))
        self.assertEqual(again["ready"], first["ready"])

    def test_plan_only(self):
        fake = FakeAdapter()
        summary = self.execute(self.make_run(["1", "2", "6"], plan_only=True), fake)
        self.assertEqual(summary["stoppedAfter"], "plan")
        self.assertEqual([p["ref"] for p in summary["plans"]], ["#1"])
        self.assertEqual({c[1] for c in fake.calls}, {"plan"})
        run = runner.Run.load(self.tmp / "runs" / "r1")   # what `run --resume R --build` does
        run.plan_only = False
        again = FakeAdapter()
        full = self.execute(run, again)
        self.assertEqual([r["ref"] for r in full["ready"]], ["#1"])
        self.assertNotIn("plan", {c[1] for c in again.calls})  # the plans were reused

    def test_max_parallel_caps_the_batch(self):
        summary = self.execute(self.make_run(["1", "3", "7"], maxParallel=2), FakeAdapter())
        self.assertEqual(summary["deferred"], [{"id": "7", "ref": "#7", "reason": "over maxParallel (2)"}])

    def test_failed_agent_does_not_stop_others(self):
        def flaky(**kw):
            if Path(kw["log_path"]).name.startswith("3.implement"):
                raise RuntimeError("boom")
            return FakeAdapter()(**kw)
        summary = self.execute(self.make_run(["3", "7"]), flaky)
        self.assertEqual([r["ref"] for r in summary["ready"]], ["#7"])
        self.assertEqual(summary["needsHuman"][0]["question"], "implementer failed")

    def handoff_fails(self, tid, times):
        """An adapter whose handoff agent for `tid` fails `times` times; records the handoff labels."""
        labels, fake = [], FakeAdapter()

        def adapter(**kw):
            name = Path(kw["log_path"]).name
            if name.startswith(f"{tid}.handoff"):
                labels.append(name.split(".")[1])
                if len(labels) <= times:
                    raise RuntimeError("the agent died")
            return fake(**kw)
        return adapter, labels

    def test_a_handoff_that_fails_once_gets_a_second_try(self):
        adapter, labels = self.handoff_fails("3", 1)
        summary = self.execute(self.make_run(["3"]), adapter)
        self.assertEqual(labels, ["handoff", "handoff2"])
        self.assertEqual(summary["ready"][0]["commitMessage"], "feat: ticket 3")
        self.assertEqual(al.read_handoff(self.tmp / "handoffs" / "3.md")["status"], "ready")
        again = self.execute(runner.Run.load(self.tmp / "runs" / "r1"), FakeAdapter(fail=True))  # a resume calls no agent
        self.assertEqual(again["ready"], summary["ready"])

    def test_a_handoff_that_fails_twice_needs_you_and_its_waiter_is_deferred(self):
        adapter, labels = self.handoff_fails("3", 2)
        run = self.make_run(["3", "7"], commitAtHandoff=True)
        run.tickets[1]["waitFor"] = ["3"]
        run.save()

        def stack(*a):
            raise AssertionError("never stacked on unfinished work")
        with redirect_stdout(io.StringIO()):
            summary = runner.Loop(run, adapter, lambda worktree, checks: [], stack=stack).execute()
        self.assertEqual(labels, ["handoff", "handoff2"])
        self.assertEqual(summary["ready"], [])
        # no note to ship from and no commit: /w/3 is no repository, so a commit would have failed differently
        self.assertEqual([(n["ref"], n["question"]) for n in summary["needsHuman"]],
                         [("#3", "the handoff step failed twice; `supersprint.py run --resume r1` tries only the handoff again")])
        self.assertEqual(summary["deferred"], [{"id": "7", "ref": "#7", "reason": "waits on #3, which did not finish ready"}])
        self.assertEqual(al.read_handoff(self.tmp / "handoffs" / "3.md")["status"], "needs-human")
        # the resume it suggests calls only the handoff again: every other answer is saved
        fake, calls = FakeAdapter(), []

        def counting(**kw):
            calls.append(Path(kw["log_path"]).name.split(".")[1])
            return fake(**kw)
        run = runner.Run.load(self.tmp / "runs" / "r1")
        with redirect_stdout(io.StringIO()):
            runner.Loop(run, counting, lambda worktree, checks: [], stack=stack).execute()
        self.assertEqual([c for c in calls if not c.startswith("handoff")], [])

    def test_refuted_findings_do_not_block(self):
        fake = FakeAdapter(refute=True)
        summary = self.execute(self.make_run(["1", "5"]), fake)
        self.assertEqual([(r["ref"], r["rounds"]) for r in summary["ready"]], [("#1", 0), ("#5", 0)])
        self.assertNotIn("fix1", {c[1] for c in fake.calls})

    def test_without_verify_findings_block_directly(self):
        fake = FakeAdapter(refute=True)
        summary = self.execute(self.make_run(["1"], review={"lenses": ["correctness"], "verify": False}), fake)
        self.assertEqual(summary["ready"][0]["rounds"], 1)
        self.assertFalse(any(c[1].startswith("verify") for c in fake.calls))
        self.assertEqual({c[1] for c in fake.calls if c[1].startswith("review")}, {"review-correctness", "review1-correctness"})

    def test_failing_check_goes_to_the_fixer_with_its_output(self):
        prompts = {}
        fake = FakeAdapter()

        def recording(**kw):
            prompts[Path(kw["log_path"]).name.split(".")[1]] = kw["prompt"]
            return fake(**kw)

        state = {"n": 0}

        def checker(worktree, checks):
            state["n"] += 1
            return [{"cmd": "make test", "ok": state["n"] > 1, "tail": "FAILED test_greet - AssertionError"}]

        summary = self.execute(self.make_run(["3"]), recording, checker)
        self.assertEqual(summary["ready"][0]["rounds"], 1)
        self.assertIn("[failing check] `make test`", prompts["fix1"])
        self.assertIn("FAILED test_greet - AssertionError", prompts["fix1"])

    def recorder(self, fake):
        prompts = {}

        def recording(**kw):
            prompts[Path(kw["log_path"]).name.split(".")[1]] = kw["prompt"]
            return fake(**kw)
        return recording, prompts

    def test_red_checks_go_to_the_fixer_before_any_reviewer(self):
        fake = FakeAdapter()
        recording, prompts = self.recorder(fake)
        state = {"n": 0}

        def checker(worktree, checks):
            state["n"] += 1
            return [{"cmd": "make test", "ok": state["n"] > 1, "tail": "FAILED test_x"}]

        summary = self.execute(self.make_run(["3"]), recording, checker)
        labels = [c[1] for c in fake.calls]
        self.assertFalse([x for x in labels if x.startswith(("review-", "verify-"))], labels)  # round 0 skipped review
        self.assertIn("no reviewer has read this version of the change", prompts["fix1"])
        self.assertIn("FAILED test_x", prompts["fix1"])
        self.assertIn("review1-spec", labels)
        self.assertNotIn("## Scope: re-review", prompts["review1-correctness"])  # the first review reads the whole change
        self.assertEqual(summary["ready"][0]["rounds"], 1)

    def test_checks_that_stay_red_need_you(self):
        fake = FakeAdapter()
        summary = self.execute(self.make_run(["3"]), fake,
                               lambda worktree, checks: [{"cmd": "make test", "ok": False, "tail": "boom"}])
        self.assertEqual(summary["needsHuman"][0]["question"], "checks still failing after 2 fix round(s): make test")
        self.assertFalse([c for c in fake.calls if c[1].startswith(("review", "verify"))])

    def test_checks_that_break_after_a_review_keep_its_findings_for_the_handoff(self):
        fake = FakeAdapter()
        recording, prompts = self.recorder(fake)
        state = {"n": 0}

        def checker(worktree, checks):
            state["n"] += 1
            return [{"cmd": "make test", "ok": state["n"] == 1, "tail": "boom"}]  # green, then red after the fix

        summary = self.execute(self.make_run(["1"]), recording, checker)
        self.assertEqual(summary["needsHuman"][0]["question"], "checks still failing after 2 fix round(s): make test")
        self.assertIn("this version of the change", prompts["fix2"])
        self.assertIn("the last fix was not reviewed", prompts["handoff"])
        self.assertIn("- [major] a.py x", prompts["handoff"])                # round 0's finding, not "raised nothing"

    def scope_run(self, **project):
        """Ticket #1 in a real worktree: its plan names a.py, its change also stages extra.py and a lockfile."""
        wt = self.tmp / "wt"
        wt.mkdir()
        g = lambda *a: subprocess.run(["git", "-C", str(wt), *a], check=True, capture_output=True, text=True).stdout.strip()  # noqa: E731
        g("init", "-q")
        (wt / "a.py").write_text("x = 0\n")
        g("add", "-A")
        g("-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", "commit", "-qm", "i")
        base = g("rev-parse", "HEAD")
        for f, text in (("a.py", "x = 1\n"), ("extra.py", "y = 1\n"), ("poetry.lock", "lock\n")):
            (wt / f).write_text(text)
        g("add", "-A")
        run = self.make_run(["1"], **project)
        run.tickets[0].update(worktree=str(wt), base=base)
        run.save()
        return run, wt, g

    def test_without_the_spec_lens_the_first_lens_judges_the_scope(self):
        run, _, _ = self.scope_run(review={"lenses": ["correctness", "standards"]})
        recording, prompts = self.recorder(FakeAdapter())
        self.execute(run, recording)
        self.assertIn("- `extra.py`", prompts["review-correctness"])
        self.assertNotIn("extra.py", prompts["review-standards"])

    def test_files_outside_the_plan_go_to_the_spec_reviewer(self):
        run, wt, g = self.scope_run()
        fake = FakeAdapter()
        recording, prompts = self.recorder(fake)

        def fixing(**kw):
            if Path(kw["log_path"]).name.split(".")[1] == "fix1":  # the fix spreads into a new file
                (wt / "other.py").write_text("z = 1\n")
                g("add", "-A")
            return recording(**kw)

        summary = self.execute(run, fixing)
        self.assertEqual(summary["ready"][0]["rounds"], 1)
        self.assertIn("- `extra.py`", prompts["review-spec"])
        self.assertIn("class `scope`", prompts["review-spec"])
        self.assertNotIn("poetry.lock", prompts["review-spec"])            # lockfiles are ignored
        self.assertNotIn("Files outside the plan", prompts["review-correctness"])
        self.assertIn("- `other.py`", prompts["review1-spec"])               # the fix's new file is judged
        self.assertNotIn("extra.py", prompts["review1-spec"])                  # the fix did not touch it again
        self.assertEqual(al.read_handoff(self.tmp / "handoffs" / "1.md")["outOfPlan"], "extra.py, other.py")

    def test_out_of_plan(self):
        self.assertEqual(runner.out_of_plan(["a.py", "b.py", "web/package-lock.json", "x.lock", ""], ["a.py"],
                                            runner.DEFAULT_SCOPE_IGNORE), ["b.py"])

    def test_dedupe_keeps_the_worst_per_place(self):
        merged = runner.dedupe([
            {"lens": "standards", "severity": "minor", "file": "a.py", "line": 3, "issue": "name"},
            {"lens": "correctness", "severity": "blocker", "file": "a.py", "line": 3, "issue": "crash"},
            {"lens": "spec", "severity": "major", "file": None, "line": None, "issue": "Missing ValueError"},
        ])
        self.assertEqual(len(merged), 2)
        worst = next(f for f in merged if f["file"] == "a.py")
        self.assertEqual((worst["severity"], worst["lens"]), ("blocker", "correctness, standards"))

    # --- heartbeat and liveness ------------------------------------------------

    def dead_pid(self):
        proc = subprocess.Popen([sys.executable, "-c", ""])
        proc.wait()  # reaped, so the pid is gone, not a zombie
        return proc.pid

    def backdate(self, *paths, seconds):
        t = time.time() - seconds
        for p in paths:
            os.utime(p, (t, t))

    def beat_threads(self):
        return [th for th in threading.enumerate() if th.name == "supersprint-heartbeat" and th.is_alive()]

    def test_a_live_run_refreshes_its_heartbeat_and_stops_it_at_the_end(self):
        run = self.make_run(["3"])
        run.heartbeat_seconds = 0.02
        fake, seen = FakeAdapter(), []

        def slow(**kw):
            if kw["log_path"].name.startswith("3.implement"):
                for _ in range(10):  # one long agent call
                    time.sleep(0.02)
                    beat = json.loads((run.dir / "heartbeat.json").read_text())
                    seen.append((beat["time"], beat["pid"], runner.liveness(run.dir, run.state(), interval=0.02)))
            return fake(**kw)

        self.execute(run, slow)
        self.assertGreaterEqual(len({t for t, _, _ in seen}), 2)            # it refreshed during the call
        self.assertEqual({(pid, live) for _, pid, live in seen}, {(os.getpid(), "running")})
        self.assertEqual(run.state()["pid"], os.getpid())
        self.assertEqual(runner.liveness(run.dir, run.state(), interval=0.02), "finished")
        self.assertEqual(self.beat_threads(), [])
        last = (run.dir / "heartbeat.json").stat().st_mtime_ns
        time.sleep(0.1)
        self.assertEqual((run.dir / "heartbeat.json").stat().st_mtime_ns, last)  # no more beats

    def test_a_stale_heartbeat_with_a_dead_runner_is_stopped(self):
        run = self.make_run(["3"])
        (run.dir / "heartbeat.json").write_text("{}")
        self.backdate(run.dir / "heartbeat.json", seconds=60)
        run.update(pid=self.dead_pid())
        self.assertEqual(runner.liveness(run.dir, run.state(), interval=5), "stopped")
        run.update(pid=os.getpid())                                         # alive: a late beat is not a stop
        self.assertEqual(runner.liveness(run.dir, run.state(), interval=5), "running")
        (run.dir / "heartbeat.json").unlink()                               # a run from before the heartbeat
        run.update(pid=self.dead_pid())
        self.assertEqual(runner.liveness(run.dir, run.state(), interval=5), "stopped")
        run.update(finished=runner.now())
        self.assertEqual(runner.liveness(run.dir, run.state(), interval=5), "finished")

    def test_a_live_run_with_nothing_written_for_ten_minutes_is_quiet(self):
        run = self.make_run(["3"])
        run.update(pid=os.getpid())
        (run.dir / "log.txt").write_text("started\n")
        (run.dir / "3.implement.log").write_text("…")
        (run.dir / "heartbeat.json").write_text("{}")
        self.backdate(run.dir / "run.json", run.dir / "log.txt", seconds=11 * 60)
        self.assertEqual(runner.liveness(run.dir, run.state(), interval=5), "running")  # an agent log still moves
        self.backdate(run.dir / "3.implement.log", seconds=11 * 60)
        self.assertEqual(runner.liveness(run.dir, run.state(), interval=5), "quiet")
        self.assertIn("quiet: no change for 11 min", runner.status_text({**run.state(), "liveness": "quiet", "quietMinutes": 11}))

    def _block(self, run, label_of, request, waiting_for=1):
        """An adapter that runs `sleep` for the named stages, so a stop has a real process to end.
        `request()` runs once `waiting_for` of those processes are in the live set."""
        import adapters
        fake = FakeAdapter()
        asked = threading.Event()

        def adapter(**kw):
            name = Path(kw["log_path"]).name
            tid, label = name.split(".")[:2]
            if label_of(tid, label):
                if not asked.is_set():
                    asked.set()

                    def ask():
                        for _ in range(150):
                            if adapters.live.count() >= waiting_for:
                                request()
                                return
                            time.sleep(0.02)
                        request()  # ask anyway: a missed wait should still end the sleep

                    threading.Thread(target=ask, daemon=True).start()
                adapters.run(["sleep", "30"], self.tmp, 60, Path(kw["log_path"]))
            return fake(**kw)

        return adapter

    def test_stopping_the_run_ends_its_agents_and_resume_continues(self):
        run = self.make_run(["1", "3"])
        summary = self.execute(run, self._block(
            run, lambda tid, label: label == "implement",
            lambda: (run.dir / "stop.json").write_text(json.dumps({"tickets": None})), waiting_for=2))
        self.assertIs(summary.get("stopped"), True)  # the run itself stopped: not a finished run with a stopped ticket
        self.assertIsNone(run.state().get("finished"))
        self.assertEqual(run.state()["tickets"]["1"]["status"], "stopped")
        self.assertEqual(run.state()["tickets"]["3"]["status"], "stopped")
        self.assertEqual(run.state()["tickets"]["1"]["why"], "the run was stopped")
        self.assertFalse((run.dir / "1.implement.json").is_file())  # the killed stage is run again on resume
        self.assertTrue((run.dir / "1.plan.json").is_file())
        self.assertEqual(self.beat_threads(), [])
        snap = self.snapshot(run)  # the last write says stopped, though this process is still alive
        self.assertEqual(snap["liveness"], "stopped")
        self.assertEqual([(t["status"], t["running"]) for t in snap["tickets"]], [("stopped", []), ("stopped", [])])
        self.assertEqual(snap["livenessLabel"], "stopped · resume: supersprint.py run --resume r1 --detach")
        self.assertEqual(self.snapshot_threads(), [])
        again = runner.Run.load(run.dir)
        done = self.execute(again, FakeAdapter())
        self.assertEqual(sorted(r["ref"] for r in done["ready"]), ["#1", "#3"])
        self.assertTrue(run.state().get("finished"))
        self.assertEqual(self.snapshot(run)["liveness"], "finished")

    def test_stopping_one_ticket_lets_the_other_finish(self):
        run = self.make_run(["1", "3"])
        summary = self.execute(run, self._block(
            run, lambda tid, label: tid == "1" and label == "implement",
            lambda: (run.dir / "stop.json").write_text(json.dumps({"tickets": ["1"]}))))
        self.assertEqual([s["ref"] for s in summary["stopped"]], ["#1"])
        self.assertEqual([r["ref"] for r in summary["ready"]], ["#3"])
        self.assertTrue(run.state().get("finished"))
        self.assertEqual(run.state()["tickets"]["1"]["why"], "stopped")
        self.assertFalse((run.dir / "1.implement.json").is_file())
        self.assertNotIn("#1", [n["ref"] for n in summary["needsHuman"]])
        again = runner.Run.load(run.dir)
        done = self.execute(again, FakeAdapter())
        self.assertEqual(sorted(r["ref"] for r in done["ready"]), ["#1", "#3"])

    def test_a_resume_starts_a_fresh_heartbeat(self):
        run = self.make_run(["3"])
        run.heartbeat_seconds = 0.02
        fake = FakeAdapter()

        def dies(**kw):
            if kw["log_path"].name.startswith("3.review"):
                raise Stop()
            return fake(**kw)

        with self.assertRaises(Stop):
            self.execute(run, dies)
        self.assertEqual(self.beat_threads(), [])
        self.backdate(run.dir / "heartbeat.json", seconds=60)
        old = (run.dir / "heartbeat.json").stat().st_mtime
        again = runner.Run.load(run.dir)
        again.heartbeat_seconds = 0.02
        self.execute(again, FakeAdapter())
        self.assertGreater((run.dir / "heartbeat.json").stat().st_mtime, old)
        self.assertEqual(runner.liveness(run.dir, again.state()), "finished")

    # --- the snapshot the runner writes --------------------------------------------

    def snapshot_threads(self):
        return [th for th in threading.enumerate() if th.name == "supersprint-snapshot" and th.is_alive()]

    def snapshot(self, run):
        return json.loads((run.dir / "snapshot.json").read_text())

    def test_the_snapshot_is_written_as_the_run_moves_never_half_and_ends_finished(self):
        run = self.make_run(["3"])
        run.snapshot_seconds = 0.02
        fake, seen, torn, done = FakeAdapter(), [], [], threading.Event()

        def reader():  # a view reading the file as fast as it can
            while not done.is_set():
                try:
                    snap = json.loads((run.dir / "snapshot.json").read_text())
                except FileNotFoundError:
                    continue
                except json.JSONDecodeError as e:
                    torn.append(e)
                    continue
                t = snap["tickets"][0]
                seen.append((snap["liveness"], t["stage"], tuple(a["label"] for a in t["running"])))

        def slow(**kw):
            time.sleep(0.15)  # long enough for a few ticks at every stage
            return fake(**kw)

        watcher = threading.Thread(target=reader, daemon=True)
        watcher.start()
        try:
            self.execute(run, slow)
        finally:
            done.set()
            watcher.join(5)
        self.assertEqual(torn, [])
        self.assertIn(("running", "plan", ("plan",)), seen)
        self.assertIn(("running", "implement", ("implement",)), seen)
        self.assertIn(("running", "handoff", ("handoff",)), seen)
        snap = self.snapshot(run)
        self.assertEqual((snap["shape"], snap["liveness"], snap["pid"], snap["runId"]), ("run-snapshot-1", "finished", os.getpid(), "r1"))
        self.assertEqual([(t["id"], t["status"], t["phase"], t["running"]) for t in snap["tickets"]], [("3", "ready", "Done", [])])
        self.assertEqual(snap["countsText"], "1 ready")
        self.assertEqual(self.snapshot_threads(), [])
        written = (run.dir / "snapshot.json").stat().st_mtime_ns
        time.sleep(0.1)
        self.assertEqual((run.dir / "snapshot.json").stat().st_mtime_ns, written)  # no more writes
        self.assertEqual(list(run.dir.glob("*.tmp")), [])

    def test_a_failed_snapshot_write_is_logged_once_and_the_run_goes_on(self):
        import runmodel
        run = self.make_run(["3"])
        run.snapshot_seconds = 0.02
        real, failures = runmodel.replace, []

        def flaky(src, dst):
            if len(failures) < 3:
                failures.append(dst)
                raise OSError("disk full")
            real(src, dst)

        fake = FakeAdapter()

        def slow(**kw):
            time.sleep(0.05)
            return fake(**kw)
        runmodel.replace = flaky
        try:
            summary = self.execute(run, slow)
        finally:
            runmodel.replace = real
        self.assertEqual([r["ref"] for r in summary["ready"]], ["#3"])
        self.assertEqual(len(failures), 3)
        self.assertEqual((run.dir / "log.txt").read_text().count("snapshot not written: disk full"), 1)
        self.assertEqual(self.snapshot(run)["liveness"], "finished")  # a later write got through

    def test_prompts_render_without_leftover_placeholders(self):
        t = ticket("1")
        loop = runner.Loop(self.make_run(["1"]), FakeAdapter())
        for name, extra in (("plan", {}), ("implement", {"plan": "p"}),
                            ("review", {"roundNote": "", "lens": "spec", "lensBrief": runner.render("lenses/spec")}),
                            ("verify", {"lens": "spec", "severity": "major", "finding": "x"}),
                            ("fix", {"round": 1, "findings": "- x"}), ("handoff", {"status": "ready", "plan": "p"})):
            text = runner.render(name, **loop.values(t, **extra))
            self.assertNotIn("{{", text, name)
            self.assertIn("#1", text)


class AskingAdapter(FakeAdapter):
    """FakeAdapter, but a plan made with a person's answer (`plana1`, …) plans; with `again`, it asks again."""

    def __init__(self, again=False, on_implement=None, **kw):
        super().__init__(**kw)
        self.again, self.on_implement, self.prompts = again, on_implement, {}

    def __call__(self, *, tool, prompt, schema, cwd, mode, log_path, **kw):
        tid, label = Path(log_path).name.split(".")[:2]
        if self.fail:
            raise RuntimeError("adapter should not be called")
        self.prompts[(tid, label)] = prompt
        if label == "implement" and self.on_implement:
            self.on_implement(tid)
        if runner.PLAN_LABEL.fullmatch(label) and label != "plan":
            self.calls.append((tid, label, tool, mode))
            if self.again:
                return {"feasible": False, "question": "which region?", "summary": "", "files": [], "steps": [], "risks": [],
                        "planMarkdown": "", "knowledge": [], "options": []}
            return {"feasible": True, "question": None, "summary": "s", "files": FILES[tid], "steps": [], "risks": [],
                    "planMarkdown": f"# Plan for {tid}\n", "knowledge": [], "options": []}
        out = super().__call__(tool=tool, prompt=prompt, schema=schema, cwd=cwd, mode=mode, log_path=log_path, **kw)
        if label == "plan" and tid == "6":
            out["options"] = ["tenant A", "tenant B"]
        return out


class AnswerTest(LoopBase):
    """A planner's question, the person's answer, and the ticket planned again with it."""

    def answer(self, run, tid, text):
        q = runner.open_question(run.dir, tid)
        self.assertIsNotNone(q)
        return runner.add_answer(run.dir, tid, q, text)

    def test_a_question_is_answered_and_a_resume_plans_with_the_answer_once(self):
        run = self.make_run(["1", "6"])
        self.execute(run, AskingAdapter())
        q = runner.open_question(run.dir, "6")
        self.assertEqual(q, {"text": "which tenant?", "options": ["tenant A", "tenant B"], "plan": "plan", "answer": None})
        self.assertEqual(run.state()["tickets"]["6"]["asked"], "plan")
        self.assertIsNone(runner.open_question(run.dir, "1"))  # it did not ask
        self.answer(run, "6", "tenant B")
        self.assertEqual(runner.open_question(run.dir, "6")["answer"]["answer"], "tenant B")
        fake = AskingAdapter()
        summary = self.execute(runner.Run.load(run.dir), fake)
        self.assertIn("## Your earlier questions", fake.prompts[("6", "plana1")])
        self.assertIn("which tenant?", fake.prompts[("6", "plana1")])
        self.assertIn("Answer: tenant B", fake.prompts[("6", "plana1")])
        self.assertNotIn(("1", "plan"), [c[:2] for c in fake.calls])  # every other call came from the cache
        self.assertIn("#6", [r["ref"] for r in summary["ready"]])
        self.assertEqual(summary["needsHuman"], [])
        self.assertEqual(run.state()["tickets"]["6"]["status"], "ready")
        self.assertIsNone(runner.open_question(run.dir, "6"))
        again = AskingAdapter(fail=True)  # a second resume asks no agent: plana1 is saved
        self.assertIn("#6", [r["ref"] for r in self.execute(runner.Run.load(run.dir), again)["ready"]])

    def test_a_plan_made_with_the_answer_can_ask_again(self):
        run = self.make_run(["6"])
        self.execute(run, AskingAdapter())
        self.answer(run, "6", "tenant B")
        summary = self.execute(runner.Run.load(run.dir), AskingAdapter(again=True))
        self.assertEqual([n["question"] for n in summary["needsHuman"]], ["which region?"])
        q = runner.open_question(run.dir, "6")
        self.assertEqual((q["text"], q["plan"], q["answer"]), ("which region?", "plana1", None))
        self.answer(run, "6", "eu")
        fake = AskingAdapter()
        self.execute(runner.Run.load(run.dir), fake)
        self.assertIn("Answer: eu", fake.prompts[("6", "plana2")])
        self.assertIn("Answer: tenant B", fake.prompts[("6", "plana2")])

    def test_a_reason_that_is_not_the_plans_question_is_not_one(self):
        run = self.make_run(["6"])
        self.execute(run, AskingAdapter())
        run.update(ticket=("6", {"why": "the planner failed"}))
        self.assertIsNone(runner.open_question(run.dir, "6"))

    def test_a_live_run_picks_the_answer_up_and_builds_the_ticket(self):
        run = self.make_run(["1", "6"])

        def answer_while_building(tid):
            if tid != "1":
                return
            deadline = time.monotonic() + 10
            while runner.open_question(run.dir, "6") is None and time.monotonic() < deadline:
                time.sleep(0.01)
            self.answer(run, "6", "tenant A")

        fake = AskingAdapter(on_implement=answer_while_building)
        with unittest.mock.patch.object(runner, "ANSWER_POLL_SECONDS", 0.02):
            summary = self.execute(run, fake)
        self.assertEqual(sorted(r["ref"] for r in summary["ready"]), ["#1", "#6"])
        self.assertEqual(summary["needsHuman"], [])
        self.assertIn(("6", "implement"), [c[:2] for c in fake.calls])
        self.assertIn("answered; planning it again", (run.dir / "log.txt").read_text())

    def test_a_run_of_one_ticket_takes_up_another_answered_meanwhile(self):
        run = self.make_run(["1", "6", "7"])

        class TwoAsk(AskingAdapter):
            def __call__(self, *, log_path, **kw):
                tid, label = Path(log_path).name.split(".")[:2]
                if (tid, label) == ("7", "plan"):
                    self.calls.append((tid, label, "", ""))
                    return {"feasible": False, "question": "which colour?", "summary": "", "files": [], "steps": [],
                            "risks": [], "planMarkdown": "", "knowledge": [], "options": []}
                return super().__call__(log_path=log_path, **kw)

        self.execute(run, TwoAsk())
        self.answer(run, "6", "tenant A")
        fake = TwoAsk(on_implement=lambda tid: tid == "6" and self.answer(run, "7", "blue"))
        with redirect_stdout(io.StringIO()), unittest.mock.patch.object(runner, "ANSWER_POLL_SECONDS", 0.02):
            summary = runner.Loop(runner.Run.load(run.dir), fake, lambda w, c: [], only={"6"}).execute()
        self.assertIn(("7", "plana1"), [c[:2] for c in fake.calls])
        self.assertEqual(sorted(r["ref"] for r in summary["ready"]), ["#1", "#6", "#7"])
        self.assertEqual(summary["needsHuman"], [])
        self.assertIsNone(run.state().get("only"))

    def test_only_runs_the_answered_ticket_and_leaves_the_others_alone(self):
        run = self.make_run(["1", "6"])
        self.execute(run, AskingAdapter())
        note = self.tmp / "handoffs" / "1.md"
        note.write_text(note.read_text().replace("status: ready", "status: shipped"))  # marked since, by a person
        before = note.read_text()
        self.answer(run, "6", "tenant A")
        fake = AskingAdapter()
        with redirect_stdout(io.StringIO()):
            summary = runner.Loop(runner.Run.load(run.dir), fake, lambda w, c: [], only={"6"}).execute()
        self.assertEqual({c[0] for c in fake.calls}, {"6"})
        self.assertEqual(note.read_text(), before)
        self.assertEqual(sorted(r["ref"] for r in summary["ready"]), ["#1", "#6"])  # #1's entry is the earlier run's
        self.assertEqual(summary["needsHuman"], [])
        self.assertEqual(run.state()["summary"], summary)


class RunCommandTest(unittest.TestCase):
    """`supersprint.py run` end to end on a real clone with the file tracker and a fake adapter."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        seed, origin, self.clone = self.tmp / "seed", self.tmp / "origin.git", self.tmp / "app"
        subprocess.run(["git", "init", "-q", "-b", "main", str(seed)], check=True)
        (seed / "a.py").write_text("")
        subprocess.run(["git", "-C", str(seed), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(seed), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "i"], check=True)
        subprocess.run(["git", "clone", "-q", "--bare", str(seed), str(origin)], check=True)
        subprocess.run(["git", "clone", "-q", str(origin), str(self.clone)], check=True)
        state = self.clone / ".git" / "supersprint"
        state.mkdir()
        cfg = al.merged(al.DEFAULT_CONFIG, {"repo": "", "commitAtHandoff": False,  # the fake adapter stages nothing to commit
                                            "tracker": {"type": "file", "columns": {"ready": "Todo"}, "show": ["Todo"], "done": ["Done"]}})
        (state / "config.json").write_text(json.dumps(cfg))
        (state / "tickets.json").write_text(json.dumps([
            {"id": 1, "name": "One", "status": "Todo", "desc": "Do one."},
            {"id": 6, "name": "Six", "status": "Todo"},
            {"id": 7, "name": "Seven", "status": "Todo", "blockers": [9]},
            {"id": 9, "name": "Nine", "status": "In Progress"},
        ]))
        self.cwd = os.getcwd()
        os.chdir(self.clone)
        import adapters
        self.adapters, self._orig = adapters, adapters.run_agent
        adapters.run_agent = FakeAdapter()

    def tearDown(self):
        self.adapters.run_agent = self._orig
        os.chdir(self.cwd)

    def cli(self, *argv):
        out = io.StringIO()
        with redirect_stdout(out):
            al.main(list(argv))
        return out.getvalue()

    def asked_run(self):
        """A finished run where #6's planner asked, its runner gone."""
        printed = self.cli("run")
        run_id = json.loads(printed[printed.index('{\n  "run"'):])["run"]
        run_dir = self.clone / ".git" / "supersprint" / "runs" / run_id
        gone = subprocess.Popen(["true"])
        gone.wait()
        state = json.loads((run_dir / "run.json").read_text())
        (run_dir / "run.json").write_text(json.dumps({**state, "pid": gone.pid}))
        return run_id, run_dir

    def spawned(self, *argv):
        started, real = [], subprocess.Popen

        class Started:
            pid = 4242

        def popen(cmd, *args, **kw):  # the detached runner is recorded; git and the rest really run
            if cmd[:1] != [sys.executable]:
                return real(cmd, *args, **kw)
            started.append(cmd)
            return Started()

        with unittest.mock.patch.object(al.subprocess, "Popen", popen), \
                unittest.mock.patch.dict(os.environ, {"SUPERSPRINT_DASHBOARD": "off"}):  # the run's child only
            out = json.loads(self.cli(*argv))
        return out, started

    def test_answer_refuses_what_it_cannot_answer(self):
        run_id, run_dir = self.asked_run()
        for argv, says in ((["nope", "6", "x"], "No run nope"), ([run_id, "8", "x"], "Ticket 8 is not in run"),
                           ([run_id, "1", "x"], "#1 has no planner's question"), ([run_id, "6", "  "], "Type an answer"),
                           ([run_id, "6", "x" * 2001], "at most 2000")):
            with self.subTest(argv=argv[:2]), self.assertRaises(SystemExit) as raised:
                self.cli("answer", *argv)
            self.assertIn(says, str(raised.exception))
        self.assertFalse(runner.answers_path(run_dir, "6").exists())

    def test_answer_on_a_finished_run_runs_that_ticket_alone_again(self):
        run_id, run_dir = self.asked_run()
        out, started = self.spawned("answer", run_id, "6", "--", "-keep the old one")
        [entry] = runner.read_answers(run_dir, "6")
        self.assertEqual((entry["question"], entry["answer"], entry["plan"]), ("which tenant?", "-keep the old one", "plan"))
        [cmd] = started
        self.assertEqual(cmd[-5:], ["run", "--resume", run_id, "--only", "6"])
        state = json.loads((run_dir / "run.json").read_text())
        self.assertEqual((state["finished"], state["pid"], out["answered"]), (None, 4242, True))
        self.assertEqual(runner.open_question(run_dir, "6")["answer"]["answer"], "-keep the old one")

    def test_answer_on_a_stopped_run_resumes_it(self):
        run_id, run_dir = self.asked_run()
        state = json.loads((run_dir / "run.json").read_text())
        (run_dir / "run.json").write_text(json.dumps({**state, "finished": None}))
        os.utime(run_dir / "heartbeat.json", (0, 0))  # its heartbeat is long stale: the runner died
        out, started = self.spawned("answer", run_id, "6", "tenant A")
        [cmd] = started
        self.assertEqual(cmd[-3:], ["run", "--resume", run_id])
        self.assertEqual(runner.read_answers(run_dir, "6")[0]["answer"], "tenant A")

    def test_a_stopped_run_of_one_ticket_resumes_that_ticket_only(self):
        run_id, run_dir = self.asked_run()
        note = self.clone / ".git" / "supersprint" / "handoffs" / "1.md"
        before = note.read_text()
        q = runner.open_question(run_dir, "6")
        runner.add_answer(run_dir, "6", q, "tenant A")
        state = json.loads((run_dir / "run.json").read_text())
        (run_dir / "run.json").write_text(json.dumps({**state, "finished": None, "only": ["6"]}))  # stopped midway
        self.adapters.run_agent = fake = AskingAdapter()
        printed = self.cli("run", "--resume", run_id)
        summary = json.loads(printed[printed.index('{\n  "run"'):])
        self.assertEqual({c[0] for c in fake.calls}, {"6"})
        self.assertEqual(note.read_text(), before)
        self.assertEqual(sorted(r["ref"] for r in summary["ready"]), ["#1", "#6"])

    def test_answering_the_same_question_again_replaces_the_answer(self):
        run_id, run_dir = self.asked_run()
        self.spawned("answer", run_id, "6", "tenant A")
        state = json.loads((run_dir / "run.json").read_text())
        (run_dir / "run.json").write_text(json.dumps({**state, "finished": "2026-12-16T10:00:00", "pid": None}))
        self.spawned("answer", run_id, "6", "tenant B")  # the run it started died before it planned
        self.assertEqual([a["answer"] for a in runner.read_answers(run_dir, "6")], ["tenant B"])

    def test_run_only_needs_a_resume_and_a_ticket_of_that_run(self):
        run_id, _ = self.asked_run()
        with self.assertRaises(SystemExit):
            self.cli("run", "--only", "6")
        with self.assertRaises(SystemExit):
            self.cli("run", "--resume", run_id, "--only", "8")

    def test_run_and_status(self):
        out = io.StringIO()
        with redirect_stdout(out):
            al.main(["run"])
        printed = out.getvalue()
        summary = json.loads(printed[printed.index('{\n  "run"'):])
        self.assertEqual([r["ref"] for r in summary["ready"]], ["#1"])          # #7 is blocked by #9, not run
        self.assertEqual(summary["needsHuman"][0]["ref"], "#6")
        self.assertTrue((self.tmp / "app-worktrees" / "1" / "a.py").is_file())
        self.assertNotIn("commit", al.read_handoff(self.clone / ".git" / "supersprint" / "handoffs" / "1.md"))  # commitAtHandoff off
        status = io.StringIO()
        with redirect_stdout(status):
            al.main(["status"])
        self.assertIn("Ready to ship: #1", status.getvalue())
        with self.assertRaises(SystemExit):  # a finished run is not stopped again
            al.main(["stop"])
        raw = io.StringIO()
        with redirect_stdout(raw):
            al.main(["status", "--json"])
        self.assertEqual(json.loads(raw.getvalue())["liveness"], "finished")
        moved = io.StringIO()
        with redirect_stdout(moved):
            al.main(["move", "1", "Done"])
        tickets = json.loads((self.clone / ".git" / "supersprint" / "tickets.json").read_text())
        self.assertEqual(tickets[0]["status"], "Done")

    def snapshot(self, *args) -> dict:
        out = io.StringIO()
        with redirect_stdout(out):
            al.main(["snapshot", *args])
        return json.loads(out.getvalue())

    def run_dir(self) -> Path:
        runs = self.clone / ".git" / "supersprint" / "runs"
        return max(runs.iterdir(), key=lambda p: (p / "run.json").stat().st_mtime)

    def test_snapshot_of_a_finished_run_and_built_on_demand(self):
        with redirect_stdout(io.StringIO()):
            al.main(["run"])
        snap = self.snapshot("--json")
        self.assertEqual((snap["runId"], snap["liveness"]), (self.run_dir().name, "finished"))
        self.assertEqual([(t["ref"], t["status"]) for t in snap["tickets"]], [("#1", "ready"), ("#6", "needs-human")])
        self.assertEqual(snap["countsText"], "1 ready · 1 needs you")
        self.assertEqual(self.snapshot(self.run_dir().name), snap)
        (self.run_dir() / "snapshot.json").unlink()  # a run from before the snapshot file
        built = self.snapshot()
        mask = lambda s: {k: v for k, v in s.items() if k not in ("writtenAtMs", "pid")}  # noqa: E731
        self.assertEqual(mask(built), mask(snap))
        with self.assertRaises(SystemExit):
            al.main(["snapshot", "nope"])

    def test_snapshot_of_a_run_whose_runner_is_gone_or_silent(self):
        with redirect_stdout(io.StringIO()):
            al.main(["run", "1"])
        d = self.run_dir()
        state = json.loads((d / "run.json").read_text())
        state["started"] = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() - 120))  # not a run that has just started
        dead = subprocess.Popen([sys.executable, "-c", ""])
        dead.wait()
        (d / "run.json").write_text(json.dumps({**state, "finished": None, "pid": dead.pid}))
        snap = json.loads((d / "snapshot.json").read_text())
        (d / "snapshot.json").write_text(json.dumps({**snap, "liveness": "running", "livenessLabel": "running",
                                                       "startedMs": snap["startedMs"] - 120_000}))  # its runner died mid-run
        old = time.time() - 60
        for p in d.iterdir():
            os.utime(p, (old, old))
        self.assertEqual(self.snapshot()["liveness"], "stopped")

        (d / "run.json").write_text(json.dumps({**state, "finished": None, "pid": os.getpid()}))  # alive, but nothing written for 11 min
        (d / "heartbeat.json").write_text("{}")
        quiet = time.time() - 11 * 60 - 5
        for p in [d / "run.json", d / "log.txt", *d.glob("*.log")]:
            os.utime(p, (quiet, quiet))
        snap = self.snapshot()
        self.assertEqual((snap["liveness"], snap["quietMinutes"]), ("quiet", 11))
        self.assertEqual(snap["livenessLabel"], "quiet for 11m (agents may still be working)")

    def test_the_stop_command_ends_the_run_and_resume_continues(self):
        import adapters
        fake = FakeAdapter()
        alive = threading.Event()

        def adapter(**kw):
            if Path(kw["log_path"]).name.startswith("1.implement"):
                def ready():
                    for _ in range(150):
                        if adapters.live.count():
                            alive.set()
                            return
                        time.sleep(0.02)
                threading.Thread(target=ready, daemon=True).start()
                adapters.run(["sleep", "30"], self.tmp, 60, Path(kw["log_path"]))
            return fake(**kw)

        self.adapters.run_agent = adapter
        prev = runner.arm_stop_signal()  # the run is on another thread, so it cannot arm this itself
        errors: list = []

        def go():
            try:
                with redirect_stdout(io.StringIO()):
                    al.main(["run", "1"])
            except BaseException as e:  # noqa: BLE001
                errors.append(e)

        thread = threading.Thread(target=go)
        thread.start()
        try:
            self.assertTrue(alive.wait(10), "the implementer never started")
            out = io.StringIO()
            with redirect_stdout(out):
                al.main(["stop"])
            self.assertIn('"stopping": "all"', out.getvalue())
            thread.join(10)
        finally:
            if prev is not None:
                signal.signal(signal.SIGUSR1, prev)
        self.assertFalse(thread.is_alive(), "the run did not stop")
        self.assertEqual(errors, [])
        runs = self.clone / ".git" / "supersprint" / "runs"
        run_dir = max(runs.iterdir(), key=lambda p: (p / "run.json").stat().st_mtime)
        state = json.loads((run_dir / "run.json").read_text())
        self.assertIsNone(state.get("finished"))
        self.assertEqual(state["tickets"]["1"]["status"], "stopped")
        self.assertFalse((run_dir / "1.implement.json").is_file())
        self.adapters.run_agent = FakeAdapter()
        resumed = io.StringIO()
        with redirect_stdout(resumed):
            al.main(["run", "--resume", run_dir.name])
        printed = resumed.getvalue()
        done = json.loads(printed[printed.index('{\n  "run"'):])
        self.assertEqual([r["ref"] for r in done["ready"]], ["#1"])


def git(*args):
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout.strip()


class Stop(BaseException):
    """The process dies in the middle of a run."""


class GitAdapter:
    """Every ticket passes review. The implementer writes the ticket's files and stages them.

    files   what each ticket's plan claims (default: its own `t<id>.py`)
    edits   what its implementer writes (default: `t<id>.py`)
    stuck   tickets whose implementer gives up
    stop    (ticket, label): the run dies in that call
    """

    def __init__(self, files=None, edits=None, stuck=(), stop=None, resolve=None):
        self.files, self.edits, self.stuck, self.stop, self.resolve = files or {}, edits or {}, stuck, stop, resolve or {}
        self.calls, self.saw, self.why = [], {}, {}

    def __call__(self, *, tool, prompt, schema, cwd, mode, log_path, **_):
        tid, label = Path(log_path).name.split(".")[:2]
        self.calls.append((tid, label))
        self.why[(tid, label)] = json.loads((Path(log_path).parent / "run.json").read_text())["tickets"][tid].get("why")
        if (tid, label) == self.stop:
            raise Stop()
        if label.startswith("plan"):
            return {"feasible": True, "question": None, "summary": "s", "files": self.files.get(tid, [f"t{tid}.py"]), "steps": [],
                    "risks": [], "planMarkdown": f"# Plan for {tid}\n", "knowledge": []}
        if label == "implement":
            if tid in self.stuck:
                return {"summary": "", "checks": [], "stuck": "the API is not there"}
            self.saw[tid] = sorted(f.name for f in Path(cwd).glob("*.py"))  # the code it builds on
            for name, text in self.edits.get(tid, {f"t{tid}.py": f"y = {tid}\n"}).items():
                (Path(cwd) / name).write_text(text)
            git("-C", str(cwd), "add", "-A")
            return {"summary": "ok", "checks": [], "stuck": None}
        if label.startswith("resolve"):
            for name, text in self.resolve.items():
                (Path(cwd) / name).write_text(text)
            git("-C", str(cwd), "add", "-A")
            return {"summary": "combined", "checks": [], "stuck": None, "responses": []}
        if label.startswith("review"):
            return {"findings": []}
        if label.startswith("handoff"):
            return {"summary": f"Did {tid}.", "decisions": [], "followUps": [], "openFindings": [],
                    "commitMessage": f"feat: ticket {tid}", "prTitle": f"Ticket {tid}", "prChanges": []}
        raise AssertionError(label)


class StackingRunTest(unittest.TestCase):
    """`supersprint.py run` with the handoff commit: waiting tickets stack on the finished ones."""

    TICKETS = [{"id": 1, "name": "One", "status": "Todo"},
               {"id": 2, "name": "Two", "status": "Todo", "blockers": [1]},
               {"id": 3, "name": "Three", "status": "Todo"}]

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        seed, origin, self.clone = self.tmp / "seed", self.tmp / "origin.git", self.tmp / "app"
        git("init", "-q", "-b", "main", str(seed))
        (seed / "a.py").write_text("x = 0\n")
        git("-C", str(seed), "add", "-A")
        git("-C", str(seed), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", "commit", "-qm", "i")
        git("clone", "-q", "--bare", str(seed), str(origin))
        git("clone", "-q", str(origin), str(self.clone))
        for key, value in (("user.name", "t"), ("user.email", "t@t"), ("commit.gpgsign", "false")):
            git("-C", str(self.clone), "config", key, value)
        self.state = self.clone / ".git" / "supersprint"
        self.state.mkdir()
        self.configure()
        self.cwd = os.getcwd()
        os.chdir(self.clone)
        import adapters
        self.adapters, self._orig = adapters, adapters.run_agent

    def tearDown(self):
        self.adapters.run_agent = self._orig
        os.chdir(self.cwd)

    def configure(self, tickets=None, **cfg):
        cfg = al.merged(al.DEFAULT_CONFIG, {"repo": "", "tracker": {"type": "file", "columns": {"ready": "Todo"}, "show": ["Todo"],
                                                                    "done": ["Done"]}, **cfg})
        (self.state / "config.json").write_text(json.dumps(cfg))
        (self.state / "tickets.json").write_text(json.dumps(tickets or self.TICKETS))

    def run_cli(self, adapter, *argv):
        self.adapters.run_agent = adapter
        out = io.StringIO()
        with redirect_stdout(out):
            al.main(["run", *argv])
        printed = out.getvalue()
        return json.loads(printed[printed.index('{\n  "run"'):])

    def rev(self, name):
        return git("-C", str(self.clone), "rev-parse", name)

    def note(self, tid):
        return al.read_handoff(self.state / "handoffs" / f"{tid}.md")

    def test_waiting_tickets_build_on_the_finished_ones_commit(self):
        """#2 waits for #1 by the tracker, #3 because it overlaps #1's files. #5 waits for #4,
        whose handoff commit a hook refuses."""
        self.configure(self.TICKETS + [{"id": 4, "name": "Four", "status": "Todo"},
                                       {"id": 5, "name": "Five", "status": "Todo", "blockers": [4]}])
        hook = Path(git("-C", str(self.clone), "rev-parse", "--path-format=absolute", "--git-common-dir")) / "hooks" / "commit-msg"
        hook.write_text("#!/bin/sh\nif grep -q 'ticket 4' \"$1\"; then echo 'lint says no' >&2; exit 1; fi\n")
        hook.chmod(0o755)
        fake = GitAdapter(files={"1": ["a.py"], "3": ["a.py"]})
        summary = self.run_cli(fake)
        self.assertEqual({r["ref"]: r["base"] for r in summary["ready"]},
                         {"#1": "origin/main", "#2": "feat/1-one", "#3": "feat/1-one"})
        self.assertEqual([(n["ref"], n["question"]) for n in summary["needsHuman"]], [("#4", "the handoff commit failed: lint says no")])
        self.assertEqual(self.note("4")["status"], "needs-human")
        self.assertEqual(summary["deferred"], [{"id": "5", "ref": "#5", "reason": "waits on #4, which did not finish ready"}])
        self.assertNotIn("5", {tid for tid, _ in fake.calls})      # a ticket the tracker holds back is not planned on the trunk
        self.assertNotIn(("2", "plan"), fake.calls)
        self.assertIn(("3", "plan"), fake.calls)                   # an overlap is only found by planning
        for tid, branch in (("2", "feat/2-two"), ("3", "feat/3-three")):
            self.assertEqual(self.rev(branch + "^"), self.rev("feat/1-one"))
            self.assertIn("t1.py", fake.saw[tid])                   # it was built on #1's code
            self.assertIn((tid, "plan2"), fake.calls)               # and planned there
            self.assertEqual(fake.why[(tid, "plan2")], "")          # its "waits for #1" ended when it moved on
            self.assertLess(fake.calls.index(("1", "handoff")), fake.calls.index((tid, "implement")))
            note = self.note(tid)
            self.assertEqual((note["status"], note["base"], note["commit"]), ("ready", "feat/1-one", self.rev(branch)))
        self.assertEqual(git("-C", str(self.clone), "log", "-1", "--format=%s", "feat/3-three"), "feat: ticket 3")
        state = json.loads((self.state / "runs" / summary["run"] / "run.json").read_text())
        self.assertEqual(state["tickets"]["3"]["commit"], self.rev("feat/3-three"))

    def test_a_stacked_ticket_that_asked_plans_again_on_its_new_base_and_runs_alone(self):
        class Asks(GitAdapter):
            def __call__(self, *, log_path, **kw):
                tid, label = Path(log_path).name.split(".")[:2]
                if (tid, label) == ("2", "plan2"):
                    self.calls.append((tid, label))
                    return {"feasible": False, "question": "keep the old name?", "summary": "", "files": [], "steps": [],
                            "risks": [], "planMarkdown": "", "knowledge": [], "options": ["yes", "no"]}
                return super().__call__(log_path=log_path, **kw)

        summary = self.run_cli(Asks())
        self.assertEqual([n["ref"] for n in summary["needsHuman"]], ["#2"])
        run_dir = self.state / "runs" / summary["run"]
        q = runner.open_question(run_dir, "2")
        self.assertEqual((q["text"], q["plan"], q["options"]), ("keep the old name?", "plan2", ["yes", "no"]))
        runner.add_answer(run_dir, "2", q, "yes")
        notes = {tid: (self.state / "handoffs" / f"{tid}.md").read_text() for tid in ("1", "3")}
        fake = Asks()
        again = self.run_cli(fake, "--resume", summary["run"], "--only", "2")
        self.assertIn(("2", "plan2a1"), fake.calls)                  # planned again on #1's code, with the answer
        self.assertEqual({tid for tid, _ in fake.calls}, {"2"})     # nothing else ran
        self.assertEqual(sorted(r["ref"] for r in again["ready"]), ["#1", "#2", "#3"])
        self.assertEqual(again["needsHuman"], [])
        self.assertEqual({tid: (self.state / "handoffs" / f"{tid}.md").read_text() for tid in ("1", "3")}, notes)
        self.assertEqual(self.note("2")["base"], "feat/1-one")

    def test_two_blockers_are_put_in_a_line_and_a_conflict_goes_to_a_resolve_agent(self):
        self.configure([{"id": 1, "name": "One", "status": "Todo"}, {"id": 3, "name": "Three", "status": "Todo"},
                        {"id": 2, "name": "Two", "status": "Todo", "blockers": [1, 3]}])
        # #1 and #3 both change a.py, which neither plan named, so they ran side by side
        fake = GitAdapter(edits={"1": {"a.py": "x = 1\n", "t1.py": "y = 1\n"}, "3": {"a.py": "x = 3\n", "t3.py": "y = 3\n"}},
                          resolve={"a.py": "x = 1\nz = 3\n"})
        summary = self.run_cli(fake)
        self.assertEqual(sorted(r["ref"] for r in summary["ready"]), ["#1", "#2", "#3"])
        resolved = [c for c in fake.calls if c[1].startswith("resolve")]
        self.assertEqual(len(resolved), 1)
        moved = resolved[0][0]
        self.assertEqual(resolved[0][1], "resolve1")
        self.assertEqual((self.tmp / "app-worktrees" / "2" / "a.py").read_text(), "x = 1\nz = 3\n")
        self.assertIn("during the sprint", self.note(moved)["resolved"])
        state = json.loads((self.state / "runs" / summary["run"] / "run.json").read_text())
        self.assertEqual((state["tickets"][moved]["stage"], state["tickets"][moved]["status"]), ("done", "ready"))
        # a resumed run replays the handoffs and keeps the note for the ship skill
        self.run_cli(GitAdapter(stop=("x", "x")), "--resume", summary["run"])
        self.assertIn("during the sprint", self.note(moved)["resolved"])

    def test_a_ticket_that_overlaps_twice_waits_twice_and_chains(self):
        """#3 overlaps #1; #2 waits for #1 by the tracker. Moved onto #1, one of them then overlaps
        the other, which is running by now, so it waits again and ends on top of it."""
        fake = GitAdapter(files={"1": ["a.py"], "2": ["a.py"], "3": ["a.py"]})
        summary = self.run_cli(fake)
        bases = {r["ref"]: r["base"] for r in summary["ready"]}
        self.assertEqual(sorted(bases), ["#1", "#2", "#3"])
        self.assertEqual(bases["#1"], "origin/main")
        first, last = sorted(("#2", "#3"), key=lambda r: bases[r] != "feat/1-one")
        self.assertEqual(bases[first], "feat/1-one")
        self.assertEqual(bases[last], {"#2": "feat/2-two", "#3": "feat/3-three"}[first])   # on top of the other waiter
        self.assertIn((last[1:], "plan3"), fake.calls)                                       # planned again after each move
        self.assertEqual(summary["deferred"], [])
        log = (self.state / "runs" / summary["run"] / "log.txt").read_text()
        self.assertIn(f"{last}: overlaps {first}", log)

    def test_max_parallel_starts_later_tickets_in_turn(self):
        self.configure([{"id": 1, "name": "One", "status": "Todo"}, {"id": 3, "name": "Three", "status": "Todo"},
                        {"id": 4, "name": "Four", "status": "Todo"}], maxParallel=1)
        summary = self.run_cli(GitAdapter())
        self.assertEqual({r["ref"]: r["base"] for r in summary["ready"]},
                         {"#1": "origin/main", "#3": "origin/main", "#4": "origin/main"})  # waiting for a slot needs no stacking
        self.assertEqual(summary["deferred"], [])

    def test_work_on_separate_branches_needs_you(self):
        orig = al.stack_ticket
        al.stack_ticket = lambda *a, **k: {"ok": False, "reason": "the work is on separate branches"}
        try:
            fake = GitAdapter()
            summary = self.run_cli(fake, "1", "2")
        finally:
            al.stack_ticket = orig
        self.assertEqual([r["ref"] for r in summary["ready"]], ["#1"])
        self.assertEqual(summary["needsHuman"][0]["question"], "cannot build on #1: the work is on separate branches")
        self.assertNotIn(("2", "implement"), fake.calls)

    def test_resume_after_a_stop_in_the_middle(self):
        with self.assertRaises(Stop), redirect_stdout(io.StringIO()):
            self.adapters.run_agent = GitAdapter(stop=("2", "implement"))
            al.main(["run", "1", "2"])
        run_id = sorted(p.name for p in (self.state / "runs").iterdir())[-1]
        one = self.rev("feat/1-one")
        self.assertEqual(self.rev("feat/2-two"), one)               # moved onto #1, nothing built yet
        run_dir = self.state / "runs" / run_id
        state = json.loads((run_dir / "run.json").read_text())
        dead = subprocess.Popen([sys.executable, "-c", ""])
        dead.wait()
        (run_dir / "run.json").write_text(json.dumps({**state, "pid": dead.pid}))  # the runner was killed
        stale = time.time() - 60
        os.utime(run_dir / "heartbeat.json", (stale, stale))
        for argv, check in ((["status", "--json"], lambda out: json.loads(out)["liveness"] == "stopped"),
                            (["status"], lambda out: f"run --resume {run_id} --detach" in out)):
            out = io.StringIO()
            with redirect_stdout(out):
                al.main(argv)
            self.assertTrue(check(out.getvalue()), out.getvalue())
        fake = GitAdapter()
        summary = self.run_cli(fake, "--resume", run_id)
        self.assertEqual([(r["ref"], r["base"]) for r in summary["ready"]], [("#1", "origin/main"), ("#2", "feat/1-one")])
        self.assertEqual(self.rev("feat/1-one"), one)               # #1 keeps its commit
        self.assertEqual(self.rev("feat/2-two^"), one)
        self.assertEqual([c for c in fake.calls if c[0] == "1"], [])
        self.assertEqual([label for tid, label in fake.calls if tid == "2"][0], "implement")  # its plan was kept
        # a second resume, of a finished run, calls no agent and changes no branch
        two = self.rev("feat/2-two")
        again = self.run_cli(GitAdapter(stop=("x", "x")), "--resume", run_id)
        self.assertEqual(again["ready"], summary["ready"])
        self.assertEqual((self.rev("feat/1-one"), self.rev("feat/2-two")), (one, two))


if __name__ == "__main__":
    unittest.main()
