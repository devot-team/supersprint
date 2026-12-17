"""The board model (`board-1`): `boardmodel.board` over fixture state folders, against golden files,
and `supersprint.py board` and `tickets --board` on a project with the file tracker.

Each case in tests/fixtures/boards/ names a run case (tests/fixtures/runs/) with an overlay, or none
for a project without runs, and the CLI output the board reads beside it: the tracker's cards
(`tickets --board`), the ship notes (`handoffs`) and the stack plan (`stack plan`). Its golden file in
tests/golden/board/ is the board those give. Write them again with

    UPDATE_GOLDEN=1 python3 -m unittest tests.test_board
"""

from __future__ import annotations

import copy
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.stdin = io.StringIO("")
import boardmodel  # noqa: E402
import runcase  # noqa: E402
import screens  # noqa: E402
from runcase import board_case, ms  # noqa: E402

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "supersprint.py"
CASES = runcase.FIXTURES / "boards"
GOLDEN = runcase.GOLDEN.parent / "board"


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        zone = runcase.pinned_utc()
        zone.__enter__()
        self.addCleanup(zone.__exit__, None, None, None)

    def build(self, case: dict, name: str = "case", **changes) -> dict:
        """The board of a case, gathered the way `supersprint.py board` does; `changes` replace the
        case's cards, notes, stack or project."""
        case = {**case, **changes}
        root = self.tmp / name
        n = 1
        while root.exists():  # a test may build the same case more than once
            root, n = self.tmp / f"{name}-{n}", n + 1
        if case["run"]:
            runs_dir = runcase.materialize(case["run"], root).parent
            now, alive = ms(case["run"]["now"]), case["run"]["pidAlive"]
        else:
            runs_dir, now, alive = root / ".supersprint" / "runs", ms(case["now"]), False
        snaps, checks, details, questions = boardmodel.gather(runs_dir, now, alive=lambda pid: alive, git=runcase.fake_git)
        return boardmodel.board(case["cards"], case["notes"], case["stack"], snaps, checks, details, case["project"], now,
                                questions=questions)

    def board(self, name: str, **changes) -> dict:
        return self.build(board_case(name), name, **changes)

    @staticmethod
    def ticket(b: dict, tid: str) -> dict:
        return next(t for t in b["tickets"] if t["id"] == tid)

    @staticmethod
    def action(b: dict, aid: str) -> dict:
        return next(a for a in b["actions"] if a["id"] == aid)

    @staticmethod
    def columns(b: dict) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for t in b["tickets"]:
            out.setdefault(t["column"], []).append(t["id"])
        return out


class GoldenTest(Base):
    """Every case's board against its golden file."""

    def test_every_case_has_a_golden_file(self):
        self.assertEqual(sorted(p.stem for p in CASES.glob("*.json")), sorted(p.stem for p in GOLDEN.glob("*.json")))

    def test_boards_match_their_golden_files(self):
        for path in sorted(CASES.glob("*.json")):
            with self.subTest(case=path.stem):
                printed = json.dumps(self.board(path.stem), indent=2, ensure_ascii=False) + "\n"
                golden = GOLDEN / f"{path.stem}.json"
                if os.environ.get("UPDATE_GOLDEN"):
                    golden.parent.mkdir(parents=True, exist_ok=True)
                    golden.write_text(printed, encoding="utf-8")
                self.assertEqual(printed, golden.read_text(encoding="utf-8"))


def card(tid: str, stage: str, status: str | None = None, blockers: tuple = (), name: str = "") -> dict:
    c = {"id": tid, "ref": f"#{tid}", "name": name or f"Ticket {tid}", "url": "", "list": stage, "stage": stage,
         "labels": [], "desc": "", "blockers": list(blockers)}
    if stage == "ready":
        c.update(status=status or "ready", reason="")
    return c


def note(tid: str, status: str, updated: str = "", **meta) -> dict:
    return {"id": tid, "status": status, "title": f"Ticket {tid}", "updated": updated, "body": "", **meta}


class ColumnTest(Base):
    def test_the_notes_beat_the_tracker_and_the_run_beats_the_notes(self):
        case = board_case("mid-build")
        cards = [card("824", "backlog"), card("825", "doing"), card("900", "review"), card("901", "done"), card("902", "ready")]
        notes = [note("825", "ready"), note("824", "ready"), note("902", "needs-human")]
        b = self.build(case, cards=cards, notes=notes, stack=None)
        cols = self.columns(b)
        self.assertEqual(cols["running"], ["824", "827"])  # the live run's open tickets, whatever the tracker or a note says
        self.assertEqual(cols["to-ship"], ["825"])
        self.assertEqual(cols["needs-you"], ["902"])
        self.assertEqual(cols["shipped"], ["900"])  # in review: its pull request is open
        self.assertNotIn("901", [t["id"] for t in b["tickets"]])  # done, and no note claims it

    def test_a_run_s_needs_human_ticket_needs_you_unless_a_person_marked_its_note_since(self):
        b = self.board("checks-failed", notes=[note("824", "ready", run="20261026-100000")])  # a note of an older run
        self.assertEqual(self.ticket(b, "824")["column"], "needs-you")
        for status, column in (("ready", "to-ship"), ("shipped", "shipped")):  # `mark 824 ready|shipped` after this run
            b = self.board("checks-failed", notes=[note("824", status, run=runcase.RUN_ID)])
            t = self.ticket(b, "824")
            self.assertEqual((t["column"], t["attention"], t["actions"], b["attention"]), (column, None, [], []), status)
            self.assertEqual(b["glance"]["state"], "finished" if status == "ready" else "idle")

    def test_a_done_ticket_a_run_deferred_stays_off_the_board(self):
        self.assertNotIn("826", [t["id"] for t in self.board("mid-build", cards=[card("826", "done")], notes=[])["tickets"]])

    def test_shipped_is_newest_first_and_capped(self):
        notes = [note(str(800 + i), "shipped", f"2026-10-{10 + i:02d}T10:00:00") for i in range(12)]
        notes += [note("700", "shipped", "2026-10-21T10:00:00"), note("70", "shipped", "2026-10-21T10:00:00")]
        b = self.board("idle", cards=[], notes=notes)
        self.assertEqual(self.columns(b)["shipped"], ["70", "700", "811", "810", "809", "808", "807", "806", "805", "804"])

    def test_a_blocker_that_shipped_blocks_nothing(self):
        b = self.board("idle")
        self.assertEqual(self.ticket(b, "903")["blockedBy"], [])  # #830 shipped
        self.assertEqual((self.ticket(b, "901")["blockedBy"], self.ticket(b, "901")["statusLine"]), (["900"], "After #900"))

    def test_a_part_that_could_not_be_read_leaves_the_rest(self):
        b = self.board("mid-build", cards=None, notes=None, stack=None)
        self.assertEqual(self.columns(b), {"running": ["824", "827"], "ready": ["826"]})
        self.assertEqual(b["ship"], {"canShip": False, "stacks": []})


class AttentionTest(Base):
    # the runner's own wording (runner.py), one per kind
    WHY = {
        "checks still failing after 2 fix round(s): npm test, ruff check .": "checks-failed",
        "still failing review after 2 fix round(s)": "findings",
        "the same issue survived a fix (payload read in runs.ts); rethink the approach": "findings",
        "the handoff step failed twice; `supersprint.py run --resume 20261027-113232` tries only the handoff again": "handoff-failed",
        "the handoff commit failed: nothing to commit": "handoff-failed",
        "implementer failed": "failed",
        "reviewer failed": "failed",
        "crashed: boom": "failed",
        "build crashed: boom": "failed",
        "cannot build on #824: it did not finish ready": "failed",
    }

    def test_the_kind_comes_from_the_runner_s_reason(self):
        built = {"steps": [{"name": "plan"}, {"name": "implement"}]}
        for why, kind in self.WHY.items():
            self.assertEqual(boardmodel.kind_of(why, built), kind, why)
        planned = {"steps": [{"name": "plan"}]}
        asked = {"text": "Keep the old columns?", "options": [], "answer": None}
        self.assertEqual(boardmodel.kind_of("Keep the old columns?", planned, asked), "question")
        self.assertEqual(boardmodel.kind_of("Keep the old columns?", None), "failed")  # a note alone has no steps
        # only a plan that asked is a question: the runner's own reasons before implement are not
        for why in ("cannot build on #824: it did not finish ready", "crashed: boom", "the planner failed", "#824 was stopped",
                    "Keep the old columns?"):
            self.assertEqual(boardmodel.kind_of(why, planned), "failed", why)

    def test_a_failed_planner_is_not_a_question(self):
        case = board_case("question")
        case["run"]["run"]["tickets"]["828"]["why"] = "the planner failed"
        [item] = self.build(case)["attention"]
        self.assertEqual((item["kind"], item["title"]), ("failed", "#828 needs you"))
        self.assertNotIn("answer", item["actions"])
        self.assertNotIn("options", item)

    def test_a_question_offers_its_options_and_the_answer(self):
        b = self.board("question")
        [item] = b["attention"]
        self.assertEqual((item["options"], item["answer"]), (["Keep the old columns", "Follow the new run schema"], None))
        self.assertIn("answer", item["actions"])
        answer = self.action(b, "answer")
        self.assertEqual((answer["enabled"], answer["inputs"]),
                         (True, [{"name": "answer", "kind": "text", "placeholder": "Your answer"}]))

    def test_an_answered_question_says_so_and_is_not_offered_again_while_the_run_is_live(self):
        b = self.board("question-answered")
        [item] = b["attention"]
        self.assertEqual((item["title"], item["answer"]["text"]), ("#828: answer sent", "Keep the old columns"))
        self.assertNotIn("answer", item["actions"])
        self.assertFalse(self.action(b, "answer")["enabled"])
        t = self.ticket(b, "828")
        self.assertEqual((t["statusLine"], t["attention"]["answer"]["text"]), ("#828: answer sent", "Keep the old columns"))

    def test_a_plan_with_an_answer_reads_as_planning_with_it(self):
        row = {"stage": "plana1", "steps": [{"name": "re-plan", "state": "running", "startMs": 0}], "why": ""}
        self.assertEqual(boardmodel.run_line(row, 60_000), "Planning with your answer · 1m00s")

    def test_a_reason_reads_as_one_sentence(self):
        self.assertEqual(boardmodel.attention_text("failed", "#9", "the tests need a database?", [], [])[1], "The tests need a database?")
        self.assertEqual(boardmodel.attention_text("failed", "#9", "implementer failed", [], [])[1], "Implementer failed.")

    def test_each_case_has_its_item(self):
        expect = {
            "question": ("question", "#828 has a question", "Should the export keep the old CSV columns, or follow the new run schema?"),
            "checks-failed": ("checks-failed", "#824 checks still fail after 2 fix rounds", "Failing: python3 -m unittest discover -s tests."),
            "review-stuck": ("findings", "#824 review did not converge", "1 open finding: runs.ts:14 The payload is still read for archived runs."),
            "handoff-failed": ("handoff-failed", "#824 handoff failed",
                               "The handoff step failed twice; `supersprint.py run --resume 20261027-113232` tries only the handoff again."),
        }
        for name, (kind, title, detail) in expect.items():
            with self.subTest(case=name):
                b = self.board(name)
                [item] = b["attention"]
                self.assertEqual((item["kind"], item["title"], item["detail"]), (kind, title, detail))
                t = self.ticket(b, item["ticketId"])
                self.assertEqual((t["attention"]["kind"], t["attention"]["text"], t["statusLine"]), (kind, detail, title))
                self.assertEqual(b["glance"]["needsYou"], 1)

    def test_failed_checks_carry_the_latest_results(self):
        t = self.ticket(self.board("checks-failed"), "824")
        self.assertIn("payload was read", t["attention"]["checks"][0]["tail"])  # checks2.json, not checks.json

    def test_the_latest_checks_file_is_the_highest_round(self):
        for n in ("", "2", "10"):
            (self.tmp / f"824.checks{n}.json").write_text(json.dumps([{"cmd": f"round {n or 0}", "ok": False}]))
        (self.tmp / "8240.checks11.json").write_text("[]")
        self.assertEqual(boardmodel.latest_checks(self.tmp, "824"), [{"cmd": "round 10", "ok": False, "tail": ""}])

    def test_findings_are_fixed_once_a_later_round_followed_and_refuted_ones_are_left_out(self):
        t = self.ticket(self.board("review-stuck"), "824")
        self.assertEqual([(f["round"], f["severity"], f["status"], f["file"], f["line"]) for f in t["findings"]],
                         [(0, "major", "fixed", "runs.ts", 12), (0, "minor", "fixed", "api.ts", 3), (1, "major", "open", "runs.ts", 14)])

    def test_a_stopped_run_is_one_item_to_resume(self):
        b = self.board("stopped")
        [item] = b["attention"]
        self.assertEqual((item["id"], item["ticketId"], item["kind"], item["actions"]),
                         (f"att-stopped-{runcase.RUN_ID}", None, "stopped", ["resume"]))
        self.assertEqual(self.ticket(b, "824")["statusLine"], "Stopped · resume the run")
        self.assertEqual(self.ticket(b, "824")["column"], "running")  # the tracker's column: In Progress
        self.assertEqual(self.ticket(b, "827")["column"], "ready")

    def test_an_older_run_s_note_does_not_beat_the_newest_run_that_stopped_or_deferred_the_ticket(self):
        old = "20260101-000000"
        notes = [note("824", "needs-human", run=old, body="**Needs you:** still failing review after 2 fix round(s)\n"),
                 note("826", "needs-human", run=old, body="**Needs you:** implementer failed\n"),
                 note("827", "ready", run=old)]
        b = self.board("stopped", notes=notes)
        lines = {tid: (self.ticket(b, tid)["column"], self.ticket(b, tid)["statusLine"], self.ticket(b, tid)["attention"])
                 for tid in ("824", "826", "827")}
        self.assertEqual(lines, {"824": ("running", "Stopped · resume the run", None),  # the tracker's column
                                 "826": ("ready", "Deferred · overlaps #824 on runs.ts", None),
                                 "827": ("ready", "Stopped · resume the run", None)})
        self.assertEqual([a["kind"] for a in b["attention"]], ["stopped"])

    def test_an_older_run_s_note_does_not_beat_a_plan_only_run_that_planned_the_ticket(self):
        case = board_case("handoff-failed")
        case["run"]["run"]["tickets"] = {
            tid: {"ref": f"#{tid}", "name": name, "stage": "planned", "status": "planned"}
            for tid, name in (("824", "Show runs without reading their payload"), ("826", "Export runs"), ("828", "Export runs as CSV"))}
        old = "20260101-000000"
        notes = [note("824", "needs-human", run=old, body="**Needs you:** still failing review after 2 fix round(s)\n"),
                 note("826", "ready", run=old),
                 note("828", "needs-human", run=old, body="**Needs you:** implementer failed\n")]
        b = self.build(case, notes=notes)
        self.assertEqual({tid: (self.ticket(b, tid)["column"], self.ticket(b, tid)["attention"]) for tid in ("824", "826", "828")},
                         {"824": ("running", None),  # the tracker's column: in flight
                          "826": ("ready", None), "828": ("ready", None)})  # 828 has no card
        self.assertNotIn("828", {c["id"] for c in case["cards"]})
        self.assertEqual([a for a in b["attention"] if a["ticketId"] in ("824", "826", "828")], [])

    def test_a_ticket_that_needs_you_from_its_note_alone_can_be_marked_ready_only_with_a_run(self):
        notes = [note("905", "needs-human", body="## Summary\n**Needs you:** implementer failed\n")]
        b = self.board("mid-build", notes=notes)
        self.assertEqual(self.ticket(b, "905")["actions"], ["mark-ready"])
        self.assertEqual(b["attention"][0]["detail"], "Implementer failed.")
        b = self.board("idle", notes=notes)
        self.assertEqual(self.ticket(b, "905")["actions"], [])
        mark = next(a for a in b["actions"] if a["id"] == "mark-ready")
        self.assertEqual((mark["enabled"], mark["reason"]), (False, "Only a ticket that needs you can be marked ready."))


class PipelineTest(unittest.TestCase):
    def row(self, phase: str, stage: str, status: str = "", steps: tuple = (), running: bool = False) -> dict:
        return {"phase": phase, "stage": stage, "status": status, "steps": [{"name": n, "state": "done"} for n in steps],
                "running": [{"label": "x"}] if running else []}

    def states(self, row: dict, kind: str | None = None, liveness: str = "running") -> list[str]:
        return list(boardmodel.pipeline_of(row, kind, liveness).values())

    def test_each_state(self):
        self.assertEqual(self.states(self.row("Build", "implement")), ["done", "active", "todo", "todo"])
        self.assertEqual(self.states(self.row("Plan", "waiting")), ["waiting", "todo", "todo", "todo"])
        self.assertEqual(self.states(self.row("Plan", "queued")), ["todo"] * 4)
        self.assertEqual(self.states(self.row("Review", "review-spec"), liveness="stopped"), ["done", "done", "waiting", "todo"])
        self.assertEqual(self.states(self.row("Done", "done", "ready")), ["done"] * 4)
        self.assertEqual(self.states(self.row("Done", "done", "planned", ("plan",))), ["done", "todo", "todo", "todo"])
        self.assertEqual(self.states(self.row("Done", "done", "deferred", ("plan",))), ["done", "todo", "todo", "todo"])
        needs = self.row("Done", "done", "needs-human", ("plan", "implement", "review"))
        self.assertEqual(self.states(self.row("Done", "done", "needs-human", ("plan",)), "question"), ["blocked", "todo", "todo", "todo"])
        self.assertEqual(self.states(needs, "checks-failed"), ["done", "failed", "todo", "todo"])
        self.assertEqual(self.states(needs, "findings"), ["done", "done", "failed", "todo"])
        self.assertEqual(self.states(needs, "handoff-failed"), ["done", "done", "done", "failed"])
        self.assertEqual(self.states(self.row("Done", "done", "needs-human", ("plan", "implement")), "failed"),
                         ["done", "failed", "todo", "todo"])


class StatusLineTest(unittest.TestCase):
    NOW = 10 * 60_000

    def line(self, stage: str, steps: list[dict], why: str = "") -> str:
        return boardmodel.run_line({"stage": stage, "steps": steps, "why": why}, self.NOW)

    def test_the_lines(self):
        running = lambda name, start=0, **kw: {"name": name, "state": "running", "startMs": start, **kw}  # noqa: E731
        self.assertEqual(self.line("implement", [running("implement", 60_000)]), "Implementing · 9m00s")
        self.assertEqual(self.line("plan", [running("plan", self.NOW - 2 * 60_000)]), "Planning · 2m00s")
        self.assertEqual(self.line("review-spec", [running("review", marks={"done": 2, "total": 3})]), "Review round 1 · 2 of 3 lenses")
        self.assertEqual(self.line("review1-spec", [running("review 2", marks={"done": 0, "total": 3})]), "Review round 2 · 0 of 3 lenses")
        self.assertEqual(self.line("fix2", [running("fix 2")]), "Fixing round 2")
        self.assertEqual(self.line("checks", []), "Checks")
        self.assertEqual(self.line("handoff", [running("handoff")]), "Handoff")
        self.assertEqual(self.line("waiting", [], "waits for #824"), "Waiting for #824")

    def test_the_diff_size(self):
        self.assertEqual(boardmodel.diff_of("3 files +120 −4, 1 new"), {"files": 4, "added": 120, "removed": 4})
        self.assertEqual(boardmodel.diff_of("1 file +2 −0"), {"files": 1, "added": 2, "removed": 0})
        self.assertEqual(boardmodel.diff_of("2 new"), {"files": 2, "added": 0, "removed": 0})
        self.assertIsNone(boardmodel.diff_of(""))


class ShipTest(Base):
    def test_the_to_ship_and_shipped_lines_and_the_stack(self):
        b = self.board("ready-to-ship")
        lines = {t["id"]: t["statusLine"] for t in b["tickets"]}
        self.assertEqual((lines["825"], lines["824"], lines["830"]), ("Stack 1 of 2 · on main", "Stack 2 of 2 · on #825", "PR #12 · merged"))
        self.assertEqual(b["ship"], {"canShip": True, "stacks": [{"id": "stack-1", "base": "main", "tickets": [
            {"id": "825", "branch": "feat/825", "commit": "c825aaa", "below": None},
            {"id": "824", "branch": "feat/824", "commit": "c824bbb", "below": "825"}]}]})
        self.assertEqual(self.ticket(b, "824")["handoff"]["prChanges"], ["Runs list reads only the headers.", "Archived runs skip the payload."])


class ActionTest(Base):
    def test_every_action_of_the_table_is_on_the_board(self):
        b = self.board("idle")
        self.assertEqual([a["id"] for a in b["actions"]], [a.id for a in screens.ACTIONS])
        self.assertEqual({a["id"]: a["scope"] for a in b["actions"]},
                         {"stop-run": "board", "stop-ticket": "ticket", "resume": "board", "build": "board",
                          "retry-handoff": "ticket", "mark-ready": "ticket", "answer": "ticket", "start": "board",
                          "plan": "board"})

    def test_a_disabled_action_says_why_and_an_enabled_one_asks_in_a_sentence(self):
        b = self.board("idle")
        self.assertEqual({k: self.action(b, "stop-run")[k] for k in ("label", "enabled", "reason", "confirm")},
                         {"label": "Stop the run", "enabled": False, "reason": "Nothing is running.",
                          "confirm": "Stop the run? Agents stop now; every ticket can be resumed later."})
        start = self.action(b, "start")
        self.assertEqual((start["label"], start["enabled"], start["reason"], start["inputs"]),
                         ("Start #900 #901", True, None, [{"name": "tickets", "kind": "ticket-ids", "default": "column:ready"}]))
        b = self.board("idle", cards=[])
        self.assertEqual({k: self.action(b, "start")[k] for k in ("label", "enabled", "reason")},
                         {"label": "Start", "enabled": False, "reason": "No ticket is ready to start."})
        self.assertEqual(b["glance"]["headline"], "0 tickets ready · nothing running")

    def test_a_live_run_can_be_stopped_and_a_stopped_one_resumed(self):
        b = self.board("mid-build")
        self.assertEqual((self.action(b, "stop-run")["enabled"], self.action(b, "resume")["enabled"]), (True, False))
        self.assertEqual(self.ticket(b, "824")["actions"], ["stop-ticket"])
        b = self.board("stopped")
        self.assertEqual((self.action(b, "stop-run")["enabled"], self.action(b, "resume")["enabled"]), (False, True))
        self.assertEqual(self.action(b, "resume")["confirm"], f"Resume {runcase.RUN_ID}? Its unfinished tickets carry on where they stopped.")

    def test_a_ticket_action_is_enabled_when_it_applies_to_a_ticket(self):
        b = self.board("handoff-failed")
        self.assertEqual(self.ticket(b, "824")["actions"], ["retry-handoff", "mark-ready"])
        self.assertTrue(self.action(b, "retry-handoff")["enabled"])
        self.assertFalse(self.action(b, "stop-ticket")["enabled"])


class GatherTest(Base):
    def test_a_passed_builder_and_detailer_are_reused(self):
        import runmodel
        case = board_case("checks-failed")
        runs_dir = runcase.materialize(case["run"], self.tmp / "case").parent
        now = ms(case["run"]["now"])
        builder = runmodel.Builder(runcase.fake_git)
        detailer = runmodel.Detailer(builder=builder)
        alive = lambda pid: False  # noqa: E731
        got = boardmodel.gather(runs_dir, now, alive, builder=builder, detailer=detailer)
        self.assertEqual(got, boardmodel.gather(runs_dir, now, alive, git=runcase.fake_git))
        with mock.patch.object(runmodel, "Builder", side_effect=AssertionError("a new builder")), \
                mock.patch.object(runmodel, "Detailer", side_effect=AssertionError("a new detailer")):
            self.assertEqual(boardmodel.gather(runs_dir, now, alive, builder=builder, detailer=detailer), got)


class GlanceTest(Base):
    def test_the_headline_of_each_state(self):
        expect = {"idle": ("idle", "2 tickets ready · nothing running"), "mid-build": ("running", "Sprint run · 4 tickets"),
                  "stopped": ("stopped", "Run stopped · resume it to carry on"),
                  "checks-failed": ("finished", "Run finished · 1 ready to ship, 1 needs you")}
        for name, glance in expect.items():
            b = self.board(name)
            self.assertEqual((b["glance"]["state"], b["glance"]["headline"]), glance, name)

    def test_a_quiet_run_says_for_how_long(self):
        case = board_case("mid-build")
        case["run"]["now"] = "2026-10-27T11:51:00"
        self.assertEqual(self.build(case)["glance"]["headline"], "Sprint run · quiet for 11m")

    def test_a_finished_run_with_nothing_left_on_the_board_is_idle(self):
        b = self.board("ready-to-ship", notes=[])
        self.assertEqual((b["glance"]["state"], b["glance"]["jobId"]), ("idle", None))
        self.assertEqual([j["id"] for j in b["jobs"]], [runcase.RUN_ID])  # the last run still shows its outcome


class CommandTest(Base):
    """`supersprint.py board` and `tickets --board` on a project with the file tracker: the CLI calls run for real."""

    def setUpProject(self) -> Path:
        case = board_case("ready-to-ship")
        run_dir = runcase.materialize(case["run"], self.tmp)
        state = run_dir.parent.parent
        (state / "tickets.json").write_text(json.dumps([
            {"id": "900", "name": "Ready one", "status": "Sprint Backlog"},
            {"id": "901", "name": "Blocked one", "status": "Sprint Backlog", "blockers": ["900"]},
            {"id": "902", "name": "Later", "status": "Icebox", "blockers": ["903"]},
            {"id": "903", "name": "Done one", "status": "Done"},
            {"id": "904", "name": "Doing one", "status": "In Progress", "labels": ["api"]},
            {"id": "905", "name": "In review", "status": "Code Review"},
        ]))
        (state / "sprint.md").write_text("**Sprint:** 4 (2026-10-26 to 2026-11-06)\n\n**Goal:** Runs load fast.\n")
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=self.tmp, check=True)
        return state

    def cli(self, state: Path, *argv: str) -> dict | list:
        done = subprocess.run([sys.executable, str(SCRIPT), "--config", str(state / "config.json"), *argv],
                              cwd=self.tmp, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_tickets_board_prints_every_card_with_its_column_and_open_blockers(self):
        state = self.setUpProject()
        cards = {c["id"]: c for c in self.cli(state, "tickets", "--board")}
        self.assertEqual({i: c["stage"] for i, c in cards.items()},
                         {"900": "ready", "901": "ready", "902": "backlog", "903": "done", "904": "doing", "905": "review"})
        self.assertEqual((cards["901"]["status"], cards["901"]["blockers"]), ("blocked", ["900"]))
        self.assertEqual(cards["902"]["blockers"], [])  # its blocker is done
        self.assertNotIn("status", cards["904"])
        self.assertEqual(sorted(cards["904"]), ["blockers", "desc", "id", "labels", "list", "name", "ref", "stage", "url"])
        self.assertEqual(len(self.cli(state, "tickets", "--all")), 2)  # unchanged: the ready column only

    def test_board_prints_the_board(self):
        state = self.setUpProject()
        b = self.cli(state, "board", "--json")
        self.assertEqual(b["shape"], "board-1")
        self.assertEqual(b["errors"], [])
        self.assertEqual(b["project"]["sprint"], {"name": "Sprint 4", "start": "2026-10-26", "end": "2026-11-06", "goal": "Runs load fast."})
        self.assertEqual(self.columns(b), {"backlog": ["902"], "ready": ["826", "827", "900", "901"], "running": ["904"], "shipped": ["905"]})
        self.assertEqual(b["glance"]["state"], "idle")  # the run finished and nothing of it is waiting
        self.assertEqual([j["id"] for j in b["jobs"]], [runcase.RUN_ID])

    def test_board_reads_the_notes_and_the_stack_plan(self):
        state = self.setUpProject()
        (state / "handoffs").mkdir(exist_ok=True)
        (state / "handoffs" / "825.md").write_text(
            "---\nid: 825\nstatus: ready\ntitle: Filter runs\nbranch: feat/825\nbase: main\n"
            f"worktree: {self.tmp / 'wt'}\nupdated: 2026-10-27T11:36:30\nrun: {runcase.RUN_ID}\n---\n\n"
            "## Summary\nDone.\n\n## Commit message\nfeat: filter the runs list\n\n## PR title\nFilter runs\n\n"
            "## PR changes\n- A filter box.\n")
        git = lambda *a: subprocess.run(["git", *a], cwd=self.tmp, check=True, capture_output=True)  # noqa: E731
        git("-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "base")
        git("worktree", "add", "-q", str(self.tmp / "wt"), "-b", "feat/825")
        b = self.cli(state, "board")
        self.assertEqual(b["errors"], [])
        t = self.ticket(b, "825")
        self.assertEqual((t["column"], t["statusLine"], t["handoff"]),
                         ("to-ship", "Stack 1 of 1 · on main",
                          {"commitMessage": "feat: filter the runs list", "prTitle": "Filter runs", "prChanges": ["A filter box."]}))
        self.assertEqual(b["ship"]["stacks"], [{"id": "stack-1", "base": "main",
                                                "tickets": [{"id": "825", "branch": "feat/825", "commit": None, "below": None}]}])
        self.assertEqual(b["glance"]["headline"], "Run finished · 1 ready to ship")

    def test_board_inputs_prints_what_the_board_reads_besides_the_runs(self):
        state = self.setUpProject()
        got = self.cli(state, "board", "--inputs")
        self.assertEqual(sorted(got), ["cards", "errors", "notes", "project", "stack"])
        self.assertEqual(got["cards"], self.cli(state, "tickets", "--board"))
        self.assertEqual((got["notes"], got["stack"], got["errors"]), ([], {"stacks": []}, []))
        b = self.cli(state, "board")
        self.assertEqual(got["project"], b["project"])

    def test_a_template_sprint_has_no_fields(self):
        state = self.setUpProject()
        shutil.copy(SCRIPT.parent.parent / "templates" / "sprint.md", state / "sprint.md")
        b = self.cli(state, "board")
        self.assertEqual(b["project"]["sprint"], {"name": None, "start": None, "end": None, "goal": None})


if __name__ == "__main__":
    unittest.main()
