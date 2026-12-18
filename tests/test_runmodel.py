"""The run model: the snapshot of a run folder, the activity parser, and the `snapshot` command
against golden files.

The run model is the only reader of a run folder's meaning: the panel reads its snapshot. The
panel's tests (panel/hooks/register.test.tsx) are fed the golden files, through
panel/hooks/goldens.test-data.ts; the reading of the folder itself is tested here.

    python3 -m unittest discover -s tests
    UPDATE_GOLDEN=1 python3 -m unittest tests.test_runmodel   # write the golden files again

goldens.test-data.ts also carries the `detail` and `factory` goldens; to write everything again:
UPDATE_GOLDEN=1 python3 -m unittest tests.test_detail tests.test_factory tests.test_runmodel
"""

from __future__ import annotations

import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.stdin = io.StringIO("")
import runcase  # noqa: E402
import runmodel  # noqa: E402
import runner  # noqa: E402
import supersprint as al  # noqa: E402
from runcase import fixture, ms, recorded, stream_log  # noqa: E402

GOLDEN_CASES = ("mid-build", "finished", "stopped", "quiet", "streams", "history", "legacy")
ROOT = Path(__file__).resolve().parent.parent
# The goldens as code, for the panel's tests: its test kit imports nothing but code.
PANEL_GOLDENS = ROOT / "panel" / "hooks" / "goldens.test-data.ts"


def _goldens(folder: Path, names) -> str:
    return json.dumps({name: json.loads((folder / f"{name}.json").read_text(encoding="utf-8")) for name in names},
                      indent=2, ensure_ascii=False)


def panel_goldens() -> str:
    """panel/hooks/goldens.test-data.ts, from the golden files: the snapshots (tests/golden/snapshot),
    and what `detail` and `factory` print (tests/golden/detail, tests/golden/factory). Those two are
    written by tests.test_detail and tests.test_factory, so after a change write them all again, this
    module last:

        UPDATE_GOLDEN=1 python3 -m unittest tests.test_detail tests.test_factory tests.test_runmodel
    """
    detail = runcase.GOLDEN.parent / "detail"
    factory = runcase.GOLDEN.parent / "factory"
    return ("// The run model's golden files, for the panel's tests: the test kit imports only code. GOLDEN\n"
            "// is the snapshots (tests/golden/snapshot), DETAIL what `supersprint.py detail` prints\n"
            "// (tests/golden/detail) and FACTORY what `supersprint.py factory` prints (tests/golden/factory).\n"
            "// Written with the goldens by `UPDATE_GOLDEN=1 python3 -m unittest tests.test_detail\n"
            "// tests.test_factory tests.test_runmodel` (the run model last), and checked against them there.\n"
            "// The commands print more than the panel keeps (a ticket's full diff and PR, the factory's errors).\n"
            "// Do not edit by hand.\n\n"
            "import type { Detail, Factory, Snapshot } from '../types'\n\n"
            f"export const GOLDEN: Record<string, Snapshot> = {_goldens(runcase.GOLDEN, GOLDEN_CASES)}\n\n"
            f"export const DETAIL: Record<string, Detail & {{ diff?: string; pr?: string }}> = {_goldens(detail, sorted(p.stem for p in detail.glob('*.json')))}\n\n"
            f"export const FACTORY: Record<string, Factory & {{ errors: string[] }}> = {_goldens(factory, sorted(p.stem for p in factory.glob('*.json')))}\n")


def claude_call(name: str, inp: dict, context: int) -> dict:
    return {"type": "assistant", "message": {
        "model": "claude-opus-5-5", "role": "assistant", "content": [{"type": "tool_use", "id": "toolu_0", "name": name, "input": inp}],
        "usage": {"input_tokens": 4, "cache_creation_input_tokens": 20000, "cache_read_input_tokens": context - 20004, "output_tokens": 20}}}


CLAUDE_LOG = stream_log("claude -p --output-format stream-json --verbose --json-schema {…}", [
    {"type": "system", "subtype": "init", "model": "claude-opus-5-5", "tools": ["Bash", "Read"]},
    claude_call("Read", {"file_path": "/w/824/app/runs.ts"}, 21004),
    {"type": "user", "message": {"role": "user", "content": [{"tool_use_id": "toolu_0", "type": "tool_result", "content": "export function runs() {}"}]}},
    claude_call("Bash", {"command": "pytest -k runs -q", "description": "Run the runs tests"}, 620004),
])


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        zone = runcase.pinned_utc()
        zone.__enter__()
        self.addCleanup(zone.__exit__, None, None, None)

    def build(self, change=None, builder=None, now=None):
        """The snapshot of the fixture with `change` applied, as a fresh reader sees it."""
        case = fixture()
        if change:
            change(case)
        root = self.tmp / f"case{len(list(self.tmp.iterdir()))}"
        run_dir = runcase.materialize(case, root)
        b = builder or runmodel.Builder(runcase.fake_git)
        return b.build(run_dir, ms(now or case["now"]), alive=lambda pid: case["pidAlive"])

    @staticmethod
    def ticket(s, tid):
        return next(t for t in s["tickets"] if t["id"] == tid)

    @staticmethod
    def step(t, name):
        return next(x for x in t["steps"] if x["name"] == name)


class SnapshotTest(Base):
    def test_phases_progress_and_each_ticket_with_its_steps(self):
        s = self.build()
        self.assertEqual((s["runId"], s["liveness"], s["livenessLabel"]), ("20261027-113232", "running", "running"))
        self.assertEqual(s["nowMs"] - s["startedMs"], 448_000)  # 7m28s
        self.assertEqual([(p["name"], p["done"], p["total"]) for p in s["phases"]],
                         [("Plan", 3, 4), ("Build", 2, 2), ("Review", 1, 2), ("Handoff", 1, 2)])  # #824 has moved on to review
        self.assertEqual(s["progress"], {"done": 6, "total": 12})  # deferred #826 not counted
        busy = self.ticket(s, "824")
        self.assertEqual([(a["label"], s["nowMs"] - a["startMs"]) for a in busy["running"]],
                         [("review-correctness", 2000), ("review-spec", 2000)])
        self.assertEqual(busy["diff"], "3 files +120 −4, 1 new")
        self.assertEqual((busy["rounds"], busy["risk"]), (1, "high"))
        plan, implement, review = busy["steps"]
        self.assertEqual((plan["name"], plan["state"], plan["endMs"] - plan["startMs"], plan["result"]), ("plan", "done", 68_000, "3 files"))
        self.assertEqual((implement["name"], implement["state"], implement["endMs"] - implement["startMs"]), ("implement", "done", 259_000))
        self.assertEqual((review["name"], review["state"], review["marks"], review["endMs"]), ("review", "running", {"done": 1, "total": 3}, None))
        self.assertEqual(self.ticket(s, "826")["why"], "overlaps #824 on runs.ts")
        self.assertEqual(s["countsText"], "1 ready · 1 deferred")
        self.assertEqual(s["shape"], runmodel.SHAPE)
        self.assertEqual((s["pid"], s["writtenAtMs"]), (4242, s["nowMs"]))

    def test_a_waiting_ticket_has_a_wait_step(self):
        t = self.ticket(self.build(), "827")
        self.assertEqual(t["why"], "waits for #824")
        self.assertEqual(t["steps"], [{"name": "waited", "state": "waiting", "startMs": ms("2026-10-27T11:33:40"), "endMs": None, "note": "#824"}])

    def test_a_finished_wait_and_a_re_plan(self):
        def change(f):
            f["run"]["tickets"]["827"] = {"ref": "#827", "name": "Archive runs", "stage": "implement", "why": ""}
            f["files"].update({"827.plan2.prompt.md": "2026-10-27T11:36:01", "827.plan2.json": "2026-10-27T11:37:00",
                               "827.implement.prompt.md": "2026-10-27T11:37:01"})
        t = self.ticket(self.build(change), "827")
        self.assertEqual([(x["name"], x["state"], (x["endMs"] or ms("2026-10-27T11:40:00")) - x["startMs"]) for x in t["steps"]],
                         [("waited", "done", 141_000), ("re-plan", "done", 59_000), ("implement", "running", 179_000)])
        self.assertEqual(t["why"], "")

    def test_a_plan_with_an_answer_is_a_re_plan_in_the_plan_phase(self):
        def change(f):
            f["run"]["tickets"]["827"] = {"ref": "#827", "name": "Archive runs", "stage": "plana1", "why": ""}
            f["files"].update({"827.plan.prompt.md": "2026-10-27T11:33:00", "827.plan.json": "2026-10-27T11:34:00",
                               "827.answers.json": "2026-10-27T11:36:00", "827.plana1.prompt.md": "2026-10-27T11:36:01"})
            f["contents"]["827.answers.json"] = json.dumps([{"question": "q", "options": [], "answer": "a", "at": "", "plan": "plan"}])
        t = self.ticket(self.build(change), "827")
        steps = [(x["name"], x["state"]) for x in t["steps"] if x["name"] != "waited"]  # the fixture's #827 waited first
        self.assertEqual((t["phase"], steps), ("Plan", [("plan", "done"), ("re-plan", "running")]))
        self.assertFalse(runmodel.is_result("827.answers.json"))  # the person's answers are not an agent's

    def test_the_phases_move_as_the_runner_writes(self):
        builder = runmodel.Builder(runcase.fake_git)
        self.assertEqual(self.build(builder=builder)["phases"][2], {"name": "Review", "done": 1, "total": 2})

        def change(f):
            f["run"]["tickets"]["824"]["stage"] = "handoff"
            f["files"].update({"824.review-spec.json": "2026-10-27T11:40:00", "824.review-correctness.json": "2026-10-27T11:40:00",
                               "824.handoff.prompt.md": "2026-10-27T11:40:00", "run.json": "2026-10-27T11:40:00"})
        s = self.build(change, builder=builder, now="2026-10-27T11:40:01")
        self.assertEqual([(p["name"], p["done"], p["total"]) for p in s["phases"][2:]], [("Review", 2, 2), ("Handoff", 1, 2)])
        t = self.ticket(s, "824")
        self.assertEqual([(a["label"], s["nowMs"] - a["startMs"]) for a in t["running"]], [("handoff", 1000)])
        self.assertEqual([(x["name"], x["state"]) for x in t["steps"][-2:]], [("review", "done"), ("handoff", "running")])
        self.assertEqual(t["steps"][-2]["marks"], {"done": 3, "total": 3})

    def test_a_long_agent_call_with_a_live_heartbeat_is_never_stopped(self):
        def change(f):
            f["now"] = "2026-10-27T12:10:00"  # run.json last written half an hour ago
            f["files"]["824.review-spec.log"] = "2026-10-27T12:09:57"  # but the reviewer's log still moves
        self.assertEqual(self.build(change)["liveness"], "running")

    def test_a_live_run_with_nothing_written_for_10_minutes_is_quiet(self):
        s = self.build(lambda f: f.update(now="2026-10-27T12:00:00"))
        self.assertEqual(s["liveness"], "quiet")
        self.assertEqual(s["livenessLabel"], "quiet for 20m (agents may still be working)")
        self.assertEqual(s["quietMinutes"], 20)

    def test_a_stale_heartbeat_and_a_dead_runner_are_stopped(self):
        s = self.build(lambda f: f.update(heartbeatAgeMs=60_000, pidAlive=False))
        self.assertEqual(s["liveness"], "stopped")
        self.assertEqual(s["livenessLabel"], "stopped · resume: supersprint.py run --resume 20261027-113232 --detach")
        t = self.ticket(s, "824")
        self.assertEqual(t["running"], [])  # no agent counts up in a dead run
        self.assertEqual((t["stage"], t["steps"][-1]["state"]), ("review-spec", "failed"))
        self.assertNotIn("quietMinutes", s)
        self.assertEqual((s["nowMs"], s["estimateMs"]), (s["lastChangeMs"], None))

    def test_a_stale_heartbeat_alone_is_not_enough_a_live_runner_is_still_running(self):
        self.assertEqual(self.build(lambda f: f.update(heartbeatAgeMs=None))["liveness"], "running")  # a runner from before the heartbeat

    def test_a_finished_run_says_when_and_how_it_ended(self):
        def change(f):
            f["run"]["finished"] = "2026-10-27T11:39:59"
            f["run"]["tickets"]["824"].update(stage="done", status="needs-human", why="still failing review after 2 fix round(s)")
            f["run"]["tickets"]["827"].update(stage="done", status="deferred", why="waits on #824, which did not finish ready")
        s = self.build(change)
        self.assertEqual(s["livenessLabel"], "finished 11:39 · 1 ready · 1 needs you · 2 deferred")
        self.assertEqual(s["finishedMs"] - s["startedMs"], 447_000)  # 7m27s
        self.assertEqual(s["countsText"], "1 ready · 1 needs you · 2 deferred")

    def test_an_agent_call_that_failed_is_not_running(self):
        s = self.build(lambda f: f["log"].append("2026-10-27T11:39:59 #824 review-spec failed: codex timed out after 30 min"))
        self.assertEqual([a["label"] for a in self.ticket(s, "824")["running"]], ["review-correctness"])

    def test_a_finished_review_round_says_what_it_found(self):
        def change(f):
            f["files"].update({"825.review-spec.prompt.md": "2026-10-27T11:36:01", "825.review-spec.json": "2026-10-27T11:37:00",
                               "825.verify-1.prompt.md": "2026-10-27T11:37:01", "825.verify-1.json": "2026-10-27T11:37:30",
                               "825.round0.json": "2026-10-27T11:37:30"})
            f["contents"]["825.round0.json"] = json.dumps({"findings": [{"severity": "major"}, {"severity": "minor"}, {"severity": "minor"}],
                                                           "refuted": [{"severity": "blocker"}]})
        review = self.step(self.ticket(self.build(change), "825"), "review")
        self.assertEqual((review["state"], review["marks"], review["endMs"] - review["startMs"]), ("done", {"done": 2, "total": 2}, 89_000))
        self.assertEqual(review["result"], "1 major, 2 minor")  # refuted ones are not counted

    def test_when_the_run_has_ended_an_agent_that_never_answered_is_not_running(self):
        t = self.ticket(self.build(lambda f: f["run"].update(finished="2026-10-27T11:39:59")), "824")
        self.assertEqual((t["steps"][-1]["state"], t["steps"][-1]["marks"]), ("failed", {"done": 1, "total": 3}))
        self.assertEqual(t["running"], [])

    def test_a_run_that_has_just_started_is_not_stopped_before_its_first_heartbeat(self):
        # eight seconds after it was created, and its pid not written yet
        s = self.build(lambda f: f.update(now="2026-10-27T11:32:40", heartbeatAgeMs=None, pidAlive=False))
        self.assertEqual(s["liveness"], "running")

    def test_a_project_set_up_as_agent_loop_reads_its_run_from_the_old_state_folder(self):
        case = fixture()
        case["state"] = ".agent-loop"
        runcase.materialize(case, self.tmp / "old")
        out = self.cli(self.tmp / "old", case)
        self.assertEqual((out["liveness"], out["nowMs"] - out["startedMs"]), ("running", 448_000))

    def test_the_band_line_of_a_ticket(self):
        t = self.ticket(self.build(), "825")
        self.assertEqual((t["status"], t["diff"]), ("ready", ""))  # a finished ticket: no diff

    def test_a_stopped_ticket(self):
        t = self.ticket(self.build(lambda f: f["run"]["tickets"].update(
            {"827": {"ref": "#827", "name": "Archive runs", "stage": "stopped", "status": "stopped", "why": "the run was stopped"}})), "827")
        self.assertEqual((t["phase"], t["status"], t["why"]), ("Done", "stopped", "the run was stopped"))

    def test_the_time_left_is_the_longest_open_ticket_from_the_median_stage_durations(self):
        s = self.build(lambda f: f.update(history=runcase.load_case("history")["history"]))
        self.assertEqual(s["estimateMs"], 390_000)  # #827 has every stage ahead: 6m30s
        self.assertIsNone(self.build()["estimateMs"])  # no history: no estimate

    def cli(self, root: Path, case: dict, *args: str) -> dict:
        out = io.StringIO()
        cwd = os.getcwd()
        os.chdir(root)
        try:
            with mock.patch.object(runmodel, "clock", lambda: ms(case["now"])), \
                    mock.patch.object(runner, "pid_alive", lambda pid: case["pidAlive"]), \
                    mock.patch.object(runmodel, "git_run", runcase.fake_git), redirect_stdout(out):
                al.main(["snapshot", *args])
        finally:
            os.chdir(cwd)
        return json.loads(out.getvalue())


class AgentActivityTest(Base):
    def test_a_running_claude_agent_has_its_model_latest_tool_call_and_context(self):
        def change(f):
            f["files"]["824.review-spec.log"] = "2026-10-27T11:39:59"
            f["contents"]["824.review-spec.log"] = CLAUDE_LOG
        agent = self.ticket(self.build(change), "824")["running"][1]
        self.assertEqual(agent, {"label": "review-spec", "startMs": ms("2026-10-27T11:39:58"), "tool": "claude", "model": "claude-opus-5-5",
                                 "action": "Bash pytest -k runs -q", "contextTokens": 620004, "contextPct": 62})

    def test_a_log_caught_empty_is_read_again_once_the_agent_writes_to_it(self):
        builder = runmodel.Builder(runcase.fake_git)

        def empty(f):
            f["files"]["824.review-spec.log"] = "2026-10-27T11:39:59"
            f["contents"]["824.review-spec.log"] = ""
        case = fixture()
        empty(case)
        run_dir = runcase.materialize(case, self.tmp / "r")
        first = builder.build(run_dir, ms("2026-10-27T11:40:00"), alive=lambda pid: True)
        self.assertEqual(self.ticket(first, "824")["running"][1], {"label": "review-spec", "startMs": ms("2026-10-27T11:39:58"), "tool": "codex"})
        log = run_dir / "824.review-spec.log"
        log.write_text(CLAUDE_LOG)
        t = ms("2026-10-27T11:40:01") * 1_000_000
        os.utime(log, ns=(t, t))
        again = self.ticket(builder.build(run_dir, ms("2026-10-27T11:40:01"), alive=lambda pid: True), "824")["running"][1]
        self.assertEqual((again["tool"], again["model"], again["action"]), ("claude", "claude-opus-5-5", "Bash pytest -k runs -q"))

    def test_an_agent_whose_stream_says_nothing_readable_still_has_its_tool(self):
        def change(f):
            f["files"]["824.review-correctness.log"] = "2026-10-27T11:39:59"
            f["contents"]["824.review-correctness.log"] = '$ codex exec -C /w/824 --json\n--- stdout\nWARNING: not an event\n{"half": \n'
        correctness, spec = self.ticket(self.build(change), "824")["running"]
        self.assertEqual(correctness, {"label": "review-correctness", "startMs": ms("2026-10-27T11:39:58"), "tool": "codex"})  # from the header
        self.assertEqual(spec["tool"], "codex")  # no log yet: the run's review tool

    def test_usage_totals_and_each_steps_own(self):
        def change(f):
            f["contents"]["824.plan.json"] = json.dumps({"files": ["runs.ts", "api.ts", "runs.test.ts"], "usage": {
                "tool": "claude", "model": "claude-opus-5-5", "inputTokens": 1000, "outputTokens": 1000, "cacheReadTokens": 19000,
                "costUsd": 0.05, "contextWindow": 1000000}})
            f["contents"]["824.implement.json"] = json.dumps({"usage": {"tool": "claude", "inputTokens": 30000, "outputTokens": 10000, "costUsd": 0.25}})
            f["contents"]["825.implement.json"] = json.dumps({"usage": {"tool": "codex", "inputTokens": 900, "outputTokens": 100}})  # no cost
        s = self.build(change)
        self.assertEqual(s["usage"], {"tokens": 62000, "costUsd": 0.3, "agents": 3})
        t = self.ticket(s, "824")
        self.assertEqual((self.step(t, "plan")["tokens"], self.step(t, "plan")["costUsd"], self.step(t, "plan")["result"]), (21000, 0.05, "3 files"))
        self.assertEqual((self.step(t, "implement")["tokens"], self.step(t, "implement")["costUsd"]), (40000, 0.25))
        implement825 = self.step(self.ticket(s, "825"), "implement")
        self.assertEqual(implement825["tokens"], 1000)
        self.assertNotIn("costUsd", implement825)

    def test_a_handoff_that_failed_twice_says_why(self):
        def change(f):
            f["run"]["tickets"]["824"].update(stage="done", status="needs-human",
                                              why="the handoff step failed twice; `supersprint.py run --resume 20261027-113232` tries only the handoff again")
            f["files"].update({"824.review-spec.json": "2026-10-27T11:39:59", "824.review-correctness.json": "2026-10-27T11:39:59",
                               "824.handoff.prompt.md": "2026-10-27T11:40:00", "824.handoff2.prompt.md": "2026-10-27T11:40:00"})
            f["log"] += ["2026-10-27T11:40:00 #824 handoff failed: claude exited 1: overloaded",
                         "2026-10-27T11:40:00 #824 handoff2 failed: claude exited 1: overloaded"]
        t = self.ticket(self.build(change), "824")
        self.assertIn("failed twice; `supersprint.py run --resume 20261027-113232` tries only the handoff again", t["why"])
        handoff = self.step(t, "handoff")
        self.assertEqual((handoff["state"], handoff["endMs"] - handoff["startMs"], handoff["reason"]), ("failed", 0, "claude exited 1: overloaded"))

    def test_a_huge_last_event_does_not_hide_the_agent(self):
        big = {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "content": "x" * (70 * 1024)}]}}

        def change(f):
            f["files"]["824.review-spec.log"] = "2026-10-27T11:39:59"
            f["contents"]["824.review-spec.log"] = CLAUDE_LOG + json.dumps(big) + "\n"
        self.assertEqual(self.ticket(self.build(change), "824")["running"][1]["action"], "Bash pytest -k runs -q")

    def test_ten_tickets_with_thirty_agents_read_only_the_tails_and_only_when_they_grow(self):
        # 1 MB of events before the latest call: reading whole logs every second would be 30 MB a tick.
        filler = json.dumps({"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "content": "y" * 1000}]}})
        long = f"$ claude -p --output-format stream-json\n--- stdout\n{(filler + chr(10)) * 1000}{json.dumps(claude_call('Edit', {'file_path': '/w/a.ts'}, 100004))}\n"
        ids = [str(900 + i) for i in range(10)]

        def change(f):
            f["run"]["tickets"] = {i: {"ref": f"#{i}", "name": f"Ticket {i}", "stage": "review-spec"} for i in ids}
            f["files"] = {"run.json": "2026-10-27T11:39:58", "log.txt": "2026-10-27T11:39:58"}
            f["contents"] = {}
            for i in ids:
                for lens in ("spec", "correctness", "standards"):
                    f["files"][f"{i}.review-{lens}.prompt.md"] = "2026-10-27T11:39:58"
                    f["files"][f"{i}.review-{lens}.log"] = "2026-10-27T11:39:59"
                    f["contents"][f"{i}.review-{lens}.log"] = long
        reads: list[tuple[int, int]] = []
        real = runmodel._read_bytes

        def counting(path, offset, length):
            if str(path).endswith(".log"):
                reads.append((offset, length))
            return real(path, offset, length)
        builder = runmodel.Builder(runcase.fake_git)
        with mock.patch.object(runmodel, "_read_bytes", counting):
            s = self.build(change, builder=builder)
            agent = self.ticket(s, "909")["running"][2]
            self.assertEqual((agent["label"], agent["action"], agent["contextPct"]), ("review-standards", "Edit /w/a.ts", 10))
            self.assertEqual(sum(len(t["running"]) for t in s["tickets"]), 30)
            self.assertTrue(reads)
            self.assertTrue(all(length <= 64 * 1024 for _, length in reads))
            before = len(reads)
            run_dir = next(self.tmp.iterdir()) / ".supersprint" / "runs" / runcase.RUN_ID
            builder.build(run_dir, ms("2026-10-27T11:40:01"), alive=lambda pid: True)  # nothing grew
            self.assertEqual(len(reads), before)


class ParserTest(unittest.TestCase):
    """The activity parser on the recorded streams of each tool, and on what no tool writes."""

    def activity(self, command: str, fixture_name: str) -> dict:
        text = recorded(command, fixture_name)
        return runmodel.parse(runmodel.tool_of(text), runmodel.events(text, False))

    def test_claude(self):
        got = self.activity("claude -p --output-format stream-json", "claude-stream.jsonl")
        self.assertEqual(got["model"], "claude-haiku-5-5")
        self.assertEqual(got["action"], "answering")
        self.assertIsInstance(got["contextTokens"], int)

    def test_codex(self):
        self.assertEqual(self.activity("codex exec --json", "codex-stream.jsonl"), {"action": "answering"})

    def test_cursor(self):
        got = self.activity("/opt/bin/cursor-agent -p", "cursor-stream.jsonl")
        self.assertEqual(got["model"], "Grok 4.7 256K High Fast")
        self.assertTrue(got["action"].startswith("$ ") or got["action"])

    def test_the_tool_comes_from_the_header(self):
        self.assertEqual([runmodel.tool_of(h) for h in ("$ claude -p", "$ /usr/bin/codex exec", "$ cursor-agent -p", "$ aider", "claude")],
                         ["claude", "codex", "cursor", None, None])

    def test_unknown_formats_and_garbage_give_nothing(self):
        garbage = '$ claude -p\n--- stdout\nnot json\n{"half": \n[1, 2]\n{"type": "assistant", "message": {"content": "no list"}}\n'
        self.assertEqual(runmodel.parse("claude", runmodel.events(garbage, False)), {})
        self.assertEqual(runmodel.parse("aider", [{"type": "x"}]), {})
        self.assertEqual(runmodel.parse(None, [{"type": "x"}]), {})
        self.assertEqual(runmodel.parse("claude", [{"type": "assistant", "message": {"usage": {"input_tokens": 1, "cache_read_input_tokens": "x"}}}]), {})

    def test_events_stop_at_stderr_and_skip_the_partial_first_line(self):
        text = '{"type": "partial"}\n{"type": "a"}\n--- stderr\n{"type": "b"}\n'
        self.assertEqual(runmodel.events(text, True), [{"type": "a"}])
        self.assertEqual(runmodel.events(text, False), [{"type": "partial"}, {"type": "a"}])

    def test_actions_are_one_short_line(self):
        self.assertEqual(runmodel.call("Bash", {"command": "a\n  b " + "c" * 80}), "Bash a b " + "c" * 50 + "…")
        self.assertEqual(runmodel.call("Read", {"file_path": "/very/long/path/that/goes/on/and/on/forever/x.ts"}), "Read forever/x.ts")
        cursor = runmodel.parse("cursor", [{"type": "tool_call", "subtype": "started", "tool_call": {"readFileToolCall": {"args": {"path": "a.ts"}}}}])
        self.assertEqual(cursor, {"action": "ReadFile a.ts"})  # only the first letter is raised


class WordingTest(unittest.TestCase):
    def test_counts_leave_zero_parts_out(self):
        self.assertEqual(runmodel.counts_text({"ready": 1, "needsHuman": 2, "deferred": 0}), "1 ready · 2 need you")
        self.assertEqual(runmodel.counts_text({"ready": 0, "needsHuman": 1, "deferred": 2}), "1 needs you · 2 deferred")
        self.assertEqual(runmodel.counts_text({"ready": 0, "needsHuman": 0, "deferred": 0}), "")

    def test_short_durations(self):
        self.assertEqual([runmodel.short(x) for x in (48_000, 185_000, 840_000, 3_720_000, 500)], ["48s", "3m05s", "14m", "1h02m", "1s"])


class ReadTest(Base):
    """`read`: the runner's file when it has one, brought up to now; built on demand otherwise."""

    def setUp(self):
        super().setUp()
        self.case = fixture()
        self.run_dir = runcase.materialize(self.case, self.tmp / "r")

    def write_file(self, **changes):
        snap = runmodel.Builder(runcase.fake_git).build(self.run_dir, ms("2026-10-27T11:40:00"), alive=lambda pid: True)
        snap.update(changes)
        runmodel.write(self.run_dir, snap)
        return snap

    def test_a_live_file_whose_runner_is_gone_reads_as_stopped(self):
        self.write_file(tools="from the file")
        s = runmodel.read(self.run_dir, ms("2026-10-27T11:41:00"), alive=lambda pid: False)  # heartbeat 62s old
        self.assertEqual(s["liveness"], "stopped")
        self.assertEqual(self.ticket(s, "824")["running"], [])  # built again: its agents ended
        self.assertEqual(s["tools"], "default=claude review=codex")

    def test_a_live_silent_runner_reads_as_quiet_with_its_minutes(self):
        self.write_file(tools="from the file")
        s = runmodel.read(self.run_dir, ms("2026-10-27T11:51:00"), alive=lambda pid: True)
        self.assertEqual((s["liveness"], s["quietMinutes"], s["tools"]), ("quiet", 11, "from the file"))
        self.assertEqual(s["livenessLabel"], "quiet for 11m (agents may still be working)")
        self.assertEqual(s["nowMs"], ms("2026-10-27T11:51:00"))

    def test_a_live_file_of_a_run_that_finished_since_is_built_again(self):
        self.write_file()
        state = json.loads((self.run_dir / "run.json").read_text())
        (self.run_dir / "run.json").write_text(json.dumps({**state, "finished": "2026-10-27T11:40:30"}))
        self.assertEqual(runmodel.read(self.run_dir, ms("2026-10-27T11:41:00"), alive=lambda pid: True)["liveness"], "finished")

    def test_a_final_file_is_kept(self):
        self.write_file(liveness="stopped", tools="from the file")
        self.assertEqual(runmodel.read(self.run_dir, ms("2026-10-27T12:00:00"), alive=lambda pid: True)["tools"], "from the file")

    def test_no_file_a_damaged_file_or_an_unknown_shape_is_built_on_demand(self):
        with mock.patch.object(runmodel, "git_run", runcase.fake_git):
            built = runmodel.read(self.run_dir, ms("2026-10-27T11:40:00"), alive=lambda pid: True)
            self.assertEqual(built["tools"], "default=claude review=codex")
            (self.run_dir / runmodel.FILE).write_text('{"shape": "run-snapshot-1", "liv')
            self.assertEqual(runmodel.read(self.run_dir, ms("2026-10-27T11:40:00"), alive=lambda pid: True), built)
            self.write_file(shape="run-snapshot-0", tools="from the file")
            self.assertEqual(runmodel.read(self.run_dir, ms("2026-10-27T11:40:00"), alive=lambda pid: True), built)

    def test_a_folder_without_run_json_has_no_snapshot(self):
        (self.run_dir / "run.json").unlink()
        self.assertIsNone(runmodel.build(self.run_dir, ms("2026-10-27T11:40:00"), alive=lambda pid: True, git=runcase.fake_git))


class JobsTest(Base):
    """A ship job's folder (`job.json`, no run.json) is not a run: every reader that takes the newest
    run.json for the newest run reads past it, and `jobs()` reads it."""

    BUILDING, WAITING = "ship-20261027-114500", "ship-20261027-114600"

    def setUp(self):
        super().setUp()
        self.case = fixture()
        self.run_dir = runcase.materialize(self.case, self.tmp)
        self.runs = self.run_dir.parent
        self.alive = runcase.write_jobs(self.runs, [  # both newer than the sprint run
            {"id": self.BUILDING, "mtime": "2026-10-27T11:45:00",
             "job": {"kind": "ship", "created": "2026-10-27T11:45:00", "phase": "build", "pid": 999, "ids": ["825"]}},
            {"id": self.WAITING, "mtime": "2026-10-27T11:46:00", "log": ["2026-10-27T11:46:30 built: confirm the push"],
             "job": {"kind": "ship", "created": "2026-10-27T11:46:00", "phase": "waiting", "pid": 998, "squash": True}},
        ])

    def cli(self, *args: str) -> str:
        out, cwd = io.StringIO(), os.getcwd()
        os.chdir(self.tmp)
        try:
            with mock.patch.object(runmodel, "clock", lambda: ms(self.case["now"])), \
                    mock.patch.object(runner, "pid_alive", lambda pid: True), \
                    mock.patch.object(runmodel, "git_run", runcase.fake_git), \
                    mock.patch.object(al.os, "kill", lambda pid, sig: None), redirect_stdout(out):
                al.main(list(args))
        finally:
            os.chdir(cwd)
        return out.getvalue()

    def test_a_job_folder_newer_than_the_run_changes_nothing_for_the_runs(self):
        now = ms(self.case["now"])
        self.assertEqual(runmodel.runs(self.runs), [runcase.RUN_ID])
        self.assertEqual([s["runId"] for s in runmodel.snapshots(self.runs, now, lambda pid: True)], [runcase.RUN_ID])
        self.assertEqual(json.loads(self.cli("status", "--json"))["id"], runcase.RUN_ID)
        self.assertEqual(json.loads(self.cli("snapshot"))["runId"], runcase.RUN_ID)
        self.assertEqual(json.loads(self.cli("stop")), {"run": runcase.RUN_ID, "stopping": "all"})
        with self.assertRaises(SystemExit) as e:
            self.cli("answer", self.WAITING, "824", "yes")
        self.assertEqual(e.exception.code, f"No run {self.WAITING}.")

    def test_jobs_reads_a_dead_process_mid_build_as_stopped_and_a_built_one_as_waiting(self):
        jobs = runmodel.jobs(self.runs, self.alive)
        self.assertEqual([(j["id"], j["kind"], j["state"], j["phase"]) for j in jobs],
                         [(self.BUILDING, "ship", "stopped", "build"), (self.WAITING, "ship", "waiting", "waiting")])
        self.assertEqual((jobs[0]["ids"], jobs[0]["createdMs"], jobs[1]["squash"], jobs[1]["log"]),
                         (["825"], ms("2026-10-27T11:45:00"), True, ["2026-10-27T11:46:30 built: confirm the push"]))
        self.assertEqual(runmodel.jobs(self.runs, lambda pid: pid == 999)[0]["state"], "running")
        (self.runs / self.BUILDING / "job.json").write_text("{not json")
        self.assertEqual([j["id"] for j in runmodel.jobs(self.runs, self.alive)], [self.WAITING])
        self.assertNotIn("drafts", jobs[0])  # a ship has no plan fields

    def test_jobs_reads_a_plan_job_s_brief_question_drafts_and_decisions(self):
        plan = "plan-20261027-114700"
        question = {"text": "Migrate the old runs?", "options": ["Yes", "No", 3], "plan": "plan"}
        runcase.write_jobs(self.runs, [{"id": plan, "mtime": "2026-10-27T11:47:00", "job": {
            "kind": "plan", "created": "2026-10-27T11:47:00", "phase": "waiting", "pid": 997, "brief": "Make runs cheap",
            "question": question, "usage": {"tokens": 120, "costUsd": "lots"}}, "files": {
            "drafts.json": [{"id": "draft-1", "title": "Archive", "why": "Disk", "description": "d", "labels": ["runs"],
                             "blockedBy": [], "replaces": "902"},
                            {"id": "draft-2", "title": "Index", "why": "", "description": "", "labels": [],
                             "blockedBy": ["draft-1"], "replaces": None},
                            {"id": "draft-3", "title": "Delete", "why": "", "description": "", "labels": [], "blockedBy": [],
                             "replaces": None}, "junk"],
            "decisions.json": {"draft-1": {"status": "edited", "title": "Archive old runs", "labels": [],
                                           "ticket": {"id": "905", "ref": "#905"}},
                               "draft-2": {"status": "nonsense"}, "draft-3": {"status": "dropped"}}}}])
        [job] = [j for j in runmodel.jobs(self.runs, self.alive) if j["id"] == plan]
        self.assertEqual((job["kind"], job["state"], job["brief"], job["usage"]),
                         ("plan", "waiting", "Make runs cheap", {"tokens": 120, "costUsd": None}))
        self.assertEqual(job["question"], {"text": "Migrate the old runs?", "options": ["Yes", "No"], "plan": "plan", "answer": None})
        self.assertEqual([(d["id"], d["status"], d["title"], d["labels"], d["ticket"]) for d in job["drafts"]],
                         [("draft-1", "edited", "Archive old runs", [], {"id": "905", "ref": "#905"}),
                          ("draft-2", "proposed", "Index", [], None), ("draft-3", "dropped", "Delete", [], None)])
        self.assertEqual((job["drafts"][0]["description"], job["drafts"][0]["replaces"]), ("d", "902"))
        runner.add_answer(self.runs / plan, "plan", question, "Yes")
        [job] = [j for j in runmodel.jobs(self.runs, self.alive) if j["id"] == plan]
        self.assertEqual(job["question"]["answer"]["text"], "Yes")


class GoldenTest(Base):
    """`snapshot --json` on the fixture run folders prints the checked-in golden files exactly."""

    def snapshot(self, name: str) -> str:
        case = runcase.load_case(name)
        root = self.tmp / name
        runcase.materialize(case, root)
        out = io.StringIO()
        cwd = os.getcwd()
        os.chdir(root)
        try:
            with mock.patch.object(runmodel, "clock", lambda: ms(case["now"])), \
                    mock.patch.object(runner, "pid_alive", lambda pid: case["pidAlive"]), \
                    mock.patch.object(runmodel, "git_run", runcase.fake_git), redirect_stdout(out):
                al.main(["snapshot", "--json"])
        finally:
            os.chdir(cwd)
        return out.getvalue()

    def test_goldens(self):
        for name in GOLDEN_CASES:
            with self.subTest(name):
                printed = self.snapshot(name)
                golden = runcase.GOLDEN / f"{name}.json"
                if os.environ.get("UPDATE_GOLDEN"):
                    golden.parent.mkdir(parents=True, exist_ok=True)
                    golden.write_text(printed)
                self.assertEqual(json.loads(printed), json.loads(golden.read_text()))
                self.assertEqual(printed, golden.read_text())
        if os.environ.get("UPDATE_GOLDEN"):
            PANEL_GOLDENS.write_text(panel_goldens(), encoding="utf-8")

    def test_every_case_has_a_golden_file(self):
        self.assertEqual(sorted(p.stem for p in runcase.CASES.glob("*.json")), sorted(GOLDEN_CASES))
        self.assertEqual(sorted(p.stem for p in runcase.GOLDEN.glob("*.json")), sorted(GOLDEN_CASES))


class PanelTest(unittest.TestCase):
    """The panel reads the snapshot and builds none of it: it must know this shape, and its tests
    are fed these goldens."""

    def test_the_panel_reads_the_shape_the_run_model_writes(self):
        reader = (ROOT / "panel" / "hooks" / "reader.ts").read_text(encoding="utf-8")
        self.assertIn(f"SHAPE = '{runmodel.SHAPE}'", reader, "bump the panel's SHAPE in panel/hooks/reader.ts with runmodel.SHAPE")

    def test_the_panel_tests_are_fed_the_golden_files(self):
        self.assertEqual(PANEL_GOLDENS.read_text(encoding="utf-8"), panel_goldens(),
                         "write it again: UPDATE_GOLDEN=1 python3 -m unittest tests.test_detail tests.test_factory tests.test_runmodel")


if __name__ == "__main__":
    unittest.main()
