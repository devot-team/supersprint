"""The dashboard's board session (`boardview.BoardSession`) over the board cases of
tests/fixtures/boards/, with a fake clock, the inputs fed in the foreground and a recording command
runner: the board it serves, the drawer, and the actions it runs or refuses.

    python3 -m unittest discover -s tests
"""

from __future__ import annotations

import copy
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.stdin = io.StringIO("")
import boardmodel  # noqa: E402
import boardview  # noqa: E402
import runcase  # noqa: E402
import runmodel  # noqa: E402
import screens  # noqa: E402
import stacking  # noqa: E402
from runcase import board_case, ms  # noqa: E402
from test_board import Base as BoardBase  # noqa: E402

RUN_ID = runcase.RUN_ID


def inputs_of(case: dict) -> dict:
    """What `board --inputs` prints for a case."""
    return {"cards": case["cards"], "notes": case["notes"], "stack": case["stack"], "project": case["project"], "errors": []}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        zone = runcase.pinned_utc()
        zone.__enter__()
        self.addCleanup(zone.__exit__, None, None, None)
        self.calls: list[list[str]] = []
        self.answer = (0, "", "")
        self.reads = 0

    def cli(self, argv: list[str]) -> tuple[int, str, str]:
        self.calls.append(list(argv))
        return self.answer

    def session(self, name: str, **changes) -> boardview.BoardSession:
        case = {**board_case(name), **changes}
        root = self.tmp / name
        if case["run"]:
            state = runcase.materialize(case["run"], root).parent.parent
            self.now, alive = ms(case["run"]["now"]), case["run"]["pidAlive"]
        else:
            state, self.now, alive = root / ".supersprint", ms(case["now"]), False
            (state / "runs").mkdir(parents=True)
        runcase.write_jobs(state / "runs", case.get("jobs") or [])  # read through the reader's alive, as the dashboard does
        self.case = case
        self.data = inputs_of(case)

        def source() -> dict:
            self.reads += 1
            return self.data

        self.feed = screens.FactoryFeed(source, lambda: self.now, background=False)
        reader = screens.RunReader(state, alive=lambda pid: alive, git=runcase.fake_git)
        return boardview.BoardSession(state, lambda: self.now, self.cli, reader, self.feed)

    @staticmethod
    def ticket(b: dict, tid: str) -> dict:
        return next(t for t in b["tickets"] if t["id"] == tid)


class BoardTest(Base):
    def test_the_board_is_the_board_model_s(self):
        for name in ("idle", "mid-build", "stopped", "checks-failed", "handoff-failed"):
            with self.subTest(case=name):
                s = self.session(name)
                expect = BoardBase.build(self, board_case(name), f"{name}-expect")
                self.assertEqual(s.payload()["board"], expect)
                self.assertEqual(s.payload()["board"]["shape"], "board-1")

    def test_the_feed_s_errors_show_on_the_board(self):
        s = self.session("idle")
        self.data = {**self.data, "cards": None, "errors": ["`tickets --board`: no tracker"]}
        self.feed.stale()
        s.refresh()
        self.assertEqual(s.payload()["board"]["errors"], ["`tickets --board`: no tracker"])

    def test_the_clock_alone_is_no_change_on_a_settled_board(self):
        for name in ("idle", "stopped", "checks-failed"):
            with self.subTest(case=name):
                s = self.session(name)
                s.goto(f"ticket/{s.board['tickets'][0]['id']}")
                self.now += 60_000
                self.assertFalse(s.refresh())
                self.assertEqual(s.payload()["board"]["nowMs"], self.now)
                self.assertFalse(s.live())

    def test_a_live_run_s_line_moves_with_the_clock(self):
        s = self.session("mid-build")
        self.assertTrue(s.live())
        self.now += 60_000
        self.assertTrue(s.refresh())


class DrawerTest(Base):
    def test_a_run_ticket_opens_the_detailer_s_detail(self):
        s = self.session("checks-failed")
        s.goto("ticket/824")
        d = s.payload()["drawer"]
        self.assertEqual((d["ticketId"], d["runId"]), ("824", RUN_ID))
        self.assertEqual(d["detail"], s.reader.detail(RUN_ID, s.snap, "824", None, self.now))
        self.assertEqual(s.location(), "ticket/824")

    def test_a_ticket_built_in_an_earlier_run_opens_that_run_s_detail(self):
        """Run A built #824 to ready, then run B started: the To ship card's drawer is run A's detail."""
        s = self.session("ready-to-ship")
        older = s.snaps[RUN_ID]
        newer = s.reader.runs_dir / "20261027-120000"
        newer.mkdir()
        (newer / "run.json").write_text(json.dumps({"id": newer.name, "started": "2026-10-27T12:00:00", "tickets": {}}))
        s.refresh()
        self.assertEqual(s.snap["runId"], newer.name)
        self.assertEqual(self.ticket(s.board, "824")["column"], "to-ship")
        self.assertIsNone(self.ticket(s.board, "824")["run"])
        s.goto("ticket/824")
        d = s.payload()["drawer"]
        self.assertEqual((d["ticketId"], d["runId"]), ("824", RUN_ID))
        self.assertIsNotNone(d["detail"])
        self.assertEqual(d["detail"], s.reader.detail(RUN_ID, older, "824", None, self.now))

    def test_a_ticket_without_a_run_has_no_detail(self):
        s = self.session("mid-build")
        s.goto("ticket/900")
        self.assertEqual(s.payload()["drawer"], {"ticketId": "900", "runId": None, "detail": None})

    def test_a_location_that_names_nothing_opens_no_drawer(self):
        s = self.session("mid-build")
        for at in ("", "ticket", "ticket/", "ticket/999", "run/x/ticket/824", "ticket/824/agent/x", "../../etc", "ticket/%2e%2e"):
            with self.subTest(at=at):
                s.goto(at)
                self.assertIsNone(s.payload()["drawer"])
                self.assertEqual(s.location(), "")

    def test_an_id_is_percent_encoded(self):
        self.assertEqual(boardview.parse_location("ticket/ABC%2F1"), "ABC/1")
        self.assertEqual(boardview.location_of("ABC/1"), "ticket/ABC%2F1")

    def test_a_drawer_opened_before_the_tracker_is_read_waits_for_it(self):
        """A reload opens the stream at the address before the background read of the tracker ends."""
        s = self.session("mid-build")
        data = self.data
        self.data = None  # the first read has not ended: `get` has nothing yet
        s.inputs = feed = screens.FactoryFeed(lambda: self.data, lambda: self.now, background=False)
        feed.get = lambda: (None, None, "")  # type: ignore[method-assign]
        s.read = False
        s.goto("ticket/900")  # a backlog card: on the board only once the tracker is read
        self.assertEqual((s.location(), s.payload()["drawer"]), ("ticket/900", None))
        self.assertTrue(s.live())
        feed.get = lambda: (data, self.now, "")  # type: ignore[method-assign]
        self.assertTrue(s.refresh())
        self.assertEqual(s.payload()["drawer"], {"ticketId": "900", "runId": None, "detail": None})

    def test_an_unchanged_board_reads_no_detail_again(self):
        """The ticket that needs you and the drawer's ticket each keep their detail between refreshes."""
        s = self.session("checks-failed")
        s.goto("ticket/825")
        built = []
        real = runmodel.Detailer._ticket

        def counting(detailer, run_dir, entries, run, row, now):
            built.append(row["id"])
            return real(detailer, run_dir, entries, run, row, now)

        with mock.patch.object(runmodel.Detailer, "_ticket", counting):
            self.now += 1000
            self.assertFalse(s.refresh())
            self.assertFalse(s.refresh())
        self.assertEqual(built, [])
        self.assertEqual(s.payload()["drawer"]["ticketId"], "825")

    def test_the_drawer_follows_its_ticket(self):
        s = self.session("mid-build")
        s.goto("ticket/824")
        agents = lambda: {a["label"]: a["state"] for a in s.payload()["drawer"]["detail"]["agents"]}  # noqa: E731
        self.assertEqual(agents()["review-spec"], "running")
        self.now += 2000
        runcase.write_at(s.reader.runs_dir / RUN_ID / "824.review-spec.json", "{}", self.now)
        self.assertTrue(s.refresh())
        self.assertEqual(agents()["review-spec"], "done")


class ActTest(Base):
    def test_stop_run_stops_the_live_run(self):
        s = self.session("mid-build")
        code, answer = s.act("stop-run")
        self.assertEqual((code, answer["ok"], self.calls), (200, True, [["stop", RUN_ID]]))
        self.assertEqual(answer["notice"], {"text": "Stopping the run", "tone": "ok"})
        self.assertEqual(s.payload()["notice"], answer["notice"])

    def test_start_takes_every_ready_ticket_in_board_order(self):
        s = self.session("idle")
        code, answer = s.act("start")
        self.assertEqual((code, self.calls), (200, [["run", "900", "901", "--detach"]]))
        self.assertEqual(answer["notice"]["text"], "Starting #900 #901")
        self.calls.clear()
        self.assertEqual(s.act("plan", ["901", "900", "901"])[0], 200)
        self.assertEqual(self.calls, [["run", "900", "901", "--plan", "--detach"]])

    def test_start_refuses_a_ticket_that_is_not_ready_or_not_on_the_board(self):
        s = self.session("idle")
        for tickets, why in ((["902"], "#902 is not ready."), (["--resume"], "--resume is not on the board."),
                             (["900", "999"], "999 is not on the board.")):
            with self.subTest(tickets=tickets):
                code, answer = s.act("start", tickets)
                self.assertEqual((code, answer["ok"], answer["notice"]["text"]), (409, False, why))
        self.assertEqual(self.calls, [])

    def test_mark_ready_marks_a_ticket_that_needs_you(self):
        s = self.session("checks-failed")
        code, answer = s.act("mark-ready", ["824"])
        self.assertEqual((code, self.calls), (200, [["mark", "824", "ready"]]))

    def test_a_ticket_action_needs_one_ticket_that_lists_it(self):
        s = self.session("checks-failed")
        for tickets in ([], ["824", "825"], ["825"]):
            with self.subTest(tickets=tickets):
                code, _ = s.act("mark-ready", tickets)
                self.assertEqual(code, 409)
        self.assertEqual(self.calls, [])

    def test_a_ticket_that_needs_you_from_its_note_alone_can_only_be_marked_ready(self):
        notes = [{"id": "905", "status": "needs-human", "title": "Ticket 905", "updated": "",
                  "body": "## Summary\n**Needs you:** handoff failed\n"}]
        s = self.session("handoff-failed", notes=notes)
        self.assertEqual(self.ticket(s.board, "905")["actions"], ["mark-ready"])
        self.assertEqual(s.act("retry-handoff", ["905"])[0], 409)
        self.assertEqual(s.act("mark-ready", ["905"])[0], 200)
        self.assertEqual(self.calls, [["mark", "905", "ready"]])

    def test_resume_runs_on_a_stopped_run_only(self):
        s = self.session("stopped")
        self.assertEqual(s.act("resume")[0], 200)
        self.assertEqual(self.calls, [["run", "--resume", RUN_ID, "--detach"]])
        self.assertEqual(s.act("resume", ["824"])[1]["notice"]["text"], "This action takes no tickets.")
        self.calls.clear()
        live = self.session("mid-build")
        code, answer = live.act("resume")
        self.assertEqual((code, answer["notice"]["text"], self.calls), (409, "Only a stopped run can be resumed.", []))

    def test_ship_runs_every_ticket_to_ship_as_one_job(self):
        s = self.session("ready-to-ship")
        shown = next(a for a in s.board["actions"] if a["id"] == "ship")["confirms"]
        for confirms in (None, "0" * 16):  # what the sheet showed is not what the board shows now: nothing runs
            code, answer = s.act("ship", [], None, confirms)
            self.assertEqual((code, answer["notice"]["text"], self.calls),
                             (409, "What it runs changed since the confirmation showed it: look at it again.", []))
        code, answer = s.act("ship", [], None, shown)
        preview = self.case["stack"]["stacks"][0]["preview"]
        self.assertEqual((code, answer["ok"], self.calls),
                         (200, True, [["ship", "825", "824", "--confirmed", stacking.digest(preview), "--detach"]]))
        self.assertEqual(answer["notice"]["text"], "Shipping")
        self.calls.clear()
        self.assertEqual(s.act("ship", ["900"])[0], 409)  # ready to start, not to ship
        self.assertEqual(s.act("ship", [], {"answer": "yes"})[0], 400)
        self.assertEqual(s.act("publish")[0], 404)  # one confirmation: nothing publishes a second time
        self.assertEqual(self.calls, [])

    def test_a_waiting_ship_keeps_the_board_live_while_the_run_is(self):
        jobs = copy.deepcopy(board_case("shipping")["jobs"])
        jobs[0]["job"]["created"] = "2026-10-27T11:39:00"  # during the live run: the ship has the glance
        s = self.session("mid-build", jobs=jobs)
        self.assertEqual(s.board["glance"]["state"], "waiting")
        self.assertTrue(s.live())

    def test_a_ship_that_moves_on_reads_the_tracker_again(self):
        s = self.session("shipping")
        reads = self.reads
        s.refresh()
        self.assertEqual(self.reads, reads)  # nothing moved: the slow inputs are not read again
        job = s.reader.runs_dir / self.case["jobs"][0]["id"] / "job.json"
        job.write_text(json.dumps({**json.loads(job.read_text()), "phase": "finished", "outcome": "shipped"}))
        s.refresh()
        self.assertEqual(self.reads, reads + 1)

    def test_an_unknown_action_or_an_input_runs_nothing(self):
        s = self.session("mid-build")
        self.assertEqual(s.act("rm")[0], 404)
        self.assertEqual(s.act("stop-run", [], {"text": "x"})[0], 400)
        self.assertEqual(s.act("stop-run", [], {"answer": "x"})[0], 400)  # only the answer takes text
        self.assertEqual(self.calls, [])

    def test_an_answer_runs_the_answer_command_with_the_text(self):
        s = self.session("question")
        code, answer = s.act("answer", ["828"], {"answer": "  -Keep the old columns "})
        self.assertEqual((code, answer["ok"]), (200, True))
        self.assertEqual(self.calls, [["answer", RUN_ID, "828", "--", "-Keep the old columns"]])
        self.assertEqual(answer["notice"]["text"], "Answered #828 · the planner picks it up")

    def test_an_answer_that_is_empty_too_long_or_not_text_runs_nothing(self):
        s = self.session("question")
        for given, says in ((None, "Type an answer first."), ({"answer": "   "}, "Type an answer first."),
                            ({"answer": 5}, "Type an answer first."), ({"answer": "x" * 2001}, "at most 2000"),
                            ({"answer": "a\x00b"}, "at most 2000"), ({"answer": "x", "more": "y"}, "only an answer")):
            with self.subTest(given=given):
                code, answer = s.act("answer", ["828"], given)
                self.assertEqual(code, 400)
                self.assertIn(says, answer["notice"]["text"])
        self.assertEqual(self.calls, [])

    def test_a_new_ticket_runs_create_with_what_was_typed(self):
        s = self.session("idle")
        self.answer = (0, '{"id": "904", "ref": "#904", "column": "Backlog"}\n', "")
        code, answer = s.act("new-ticket", [], {"title": "  -Fix the crash ", "description": "## Why\nIt crashes.",
                                                "labels": ["bug", " ui ", "", "bug"]})
        self.assertEqual((code, answer["ok"]), (200, True))
        self.assertEqual(self.calls, [["create", "--title=-Fix the crash", "--desc=## Why\nIt crashes.", "--label=bug", "--label=ui"]])
        self.assertEqual(answer["notice"]["text"], "Added #904 to the Backlog")
        self.assertEqual(answer["created"], {"id": "904", "ref": "#904"})
        self.calls.clear()
        code, answer = s.act("new-ticket", [], {"title": "Only a title"})
        self.assertEqual(self.calls, [["create", "--title=Only a title", "--desc="]])

    def test_a_new_ticket_that_is_not_right_runs_nothing(self):
        s = self.session("idle")
        for given, says in ((None, "Type a title first."), ({"title": "  "}, "Type a title first."),
                            ({"title": "x" * 201}, "at most 200"), ({"title": "a\nb"}, "on one line"),
                            ({"title": "x", "description": "d" * 20001}, "at most 20000"),
                            ({"title": "x", "labels": "bug"}, "Labels are"), ({"title": "x", "labels": ["l"] * 21}, "Labels are"),
                            ({"title": "x", "labels": ["l" * 51]}, "Labels are"),
                            ({"title": "x", "owner": "me"}, "This action takes only a title, a description, labels.")):
            with self.subTest(given=given):
                code, answer = s.act("new-ticket", [], given)
                self.assertEqual(code, 400)
                self.assertIn(says, answer["notice"]["text"])
        self.assertEqual(s.act("new-ticket", ["900"], {"title": "x"})[0], 409)
        self.assertEqual(self.calls, [])

    def test_plan_tickets_starts_a_plan_job_with_the_brief(self):
        s = self.session("idle")
        self.answer = (0, '{"job": "plan-20261027-090000", "pid": 1, "log": "x"}\n', "")
        code, answer = s.act("plan-job", [], {"brief": "  -Make runs cheap\nto keep "})
        self.assertEqual((code, answer["ok"]), (200, True))
        self.assertEqual(self.calls, [["plan", "--detach", "--", "-Make runs cheap\nto keep"]])
        self.assertEqual(answer["notice"]["text"], "Planning · the drafts appear on the board")
        self.calls.clear()
        for given, says in ((None, "Type a brief first."), ({"brief": "x" * 4001}, "at most 4000"),
                            ({"brief": "x", "title": "y"}, "This action takes only a brief.")):
            with self.subTest(given=given):
                code, answer = s.act("plan-job", [], given)
                self.assertEqual(code, 400)
                self.assertIn(says, answer["notice"]["text"])
        self.assertEqual(s.act("plan-job", ["900"], {"brief": "x"})[0], 409)
        self.assertEqual(self.calls, [])

    def test_a_draft_is_accepted_edited_and_added_by_its_id(self):
        s = self.session("planning")
        job = "plan-20261027-084000"
        self.assertEqual(s.act("accept-draft", ["draft-4"])[0], 200)
        code, answer = s.act("edit-draft", ["draft-3"], {"title": " -Delete runs after two years ", "labels": ["runs"]})
        self.assertEqual((code, answer["notice"]["text"]), (200, "Saved “-Delete runs after two years” · it is accepted"))
        self.answer = (0, '{"added": [{"draft": "draft-1", "id": "904", "ref": "#904"}, {"draft": "draft-2", "id": "905", '
                          '"ref": "#905"}], "rewritten": [], "warnings": [], "column": "Backlog"}\n', "")
        code, answer = s.act("add-drafts", [job])
        self.assertEqual((code, answer["notice"]["text"]), (200, "Added 2 tickets to the Backlog"))
        self.assertEqual(self.calls, [["draft", job, "draft-4", "accept"],
                                      ["draft", job, "draft-3", "edit", "--title=-Delete runs after two years", "--desc=", "--label=runs"],
                                      ["draft", job, "--add"]])
        self.calls.clear()
        self.assertEqual(s.act("accept-draft", ["draft-9"])[0], 409)
        self.assertEqual(s.act("edit-draft", ["draft-1"], {"title": "x", "owner": "me"})[0], 400)
        self.assertEqual(s.act("accept-draft", ["draft-4"], {"title": "x"})[0], 400)  # it takes no input
        self.assertEqual(self.calls, [])

    def test_a_plan_job_s_question_is_answered_by_its_job_id(self):
        s = self.session("planning-question")
        job = "plan-20261027-085000"
        self.assertEqual(s.payload()["board"]["attention"][0]["actions"], ["answer-job"])
        code, answer = s.act("answer-job", [job], {"answer": " -Read both layouts "})
        self.assertEqual((code, answer["notice"]["text"]), (200, "Answered · the planner drafts again with it"))
        self.assertEqual(self.calls, [["answer", job, "--", "-Read both layouts"]])
        self.calls.clear()
        self.assertEqual(s.act("answer-job", [job], {"answer": ""})[0], 400)
        self.assertEqual(s.act("answer-job", ["plan-20991231-000000"], {"answer": "x"})[0], 409)
        self.assertEqual(s.act("answer", [job], {"answer": "x"})[0], 409)  # a ticket's answer is not a job's
        self.assertEqual(self.calls, [])

    def test_a_new_ticket_is_refused_where_the_tracker_can_t_add_one(self):
        s = self.session("idle")
        self.data["project"] = {**self.data["project"], "tracker": {"kind": "trello", "backlog": None,
                                                                    "create": "The Trello tracker can't add tickets from the board yet."}}
        self.feed.stale()
        code, answer = s.act("new-ticket", [], {"title": "x"})
        self.assertEqual((code, answer["notice"]["text"]), (409, "The Trello tracker can't add tickets from the board yet."))
        self.assertEqual(self.calls, [])

    def test_a_move_runs_move_between_backlog_and_ready(self):
        s = self.session("idle")
        self.answer = (0, "#902 Archive old runs -> Sprint Backlog\n", "")
        code, answer = s.act("move-to-ready", ["902"])
        self.assertEqual((code, answer["ok"], answer["notice"]["text"]), (200, True, "Moved #902 to Ready"))
        self.assertEqual(s.act("move-to-backlog", ["900"])[0], 200)
        self.assertEqual(self.calls, [["move", "902", "ready"], ["move", "900", "backlog"]])
        self.assertEqual(s.act("move-to-ready", ["900"])[0], 409)  # it is ready already
        self.assertEqual(s.act("move-to-backlog", ["900"], {"title": "x"})[0], 400)
        self.assertEqual(len(self.calls), 2)

    def test_an_answer_is_refused_where_there_is_no_open_question(self):
        s = self.session("question-answered")  # an answer is on its way to the live runner
        self.assertEqual(s.act("answer", ["828"], {"answer": "again"})[0], 409)
        s = self.session("mid-build")
        self.assertEqual(s.act("answer", ["824"], {"answer": "x"})[0], 409)
        self.assertEqual(self.calls, [])

    def test_a_failed_command_says_why(self):
        s = self.session("mid-build")
        self.answer = (1, "", "No such run.\n")
        code, answer = s.act("stop-run")
        self.assertEqual((code, answer["ok"], answer["notice"]), (200, False, {"text": "No such run.", "tone": "error"}))

    def test_a_run_s_warnings_show_with_its_notice(self):
        s = self.session("idle")
        self.answer = (0, "", "skipped #901: blocked\n")
        self.assertEqual(s.act("start")[1]["notice"]["text"], "Starting #900 #901 · skipped #901: blocked")

    def test_a_success_reads_the_inputs_again(self):
        s = self.session("mid-build")
        reads = self.reads
        s.act("stop-run")
        self.assertEqual(self.reads, reads + 1)  # read again at once, not in 10 s
        self.answer = (1, "", "no")
        s.act("stop-run")
        self.assertEqual(self.reads, reads + 1)

    def test_a_view_without_a_runner_can_t_act(self):
        s = self.session("mid-build")
        s.run_command = None
        code, answer = s.act("stop-run")
        self.assertEqual((code, answer["ok"], answer["notice"]["text"]), (200, False, "This view can't run commands."))

    def test_the_notice_stays_until_the_drawer_moves(self):
        s = self.session("mid-build")
        s.act("stop-run")
        s.refresh()
        self.assertIsNotNone(s.payload()["notice"])
        s.goto("ticket/824")
        self.assertIsNone(s.payload()["notice"])


class ContextTest(Base):
    """`boardmodel.action_context`: the board decides, and the ids come from it."""

    def test_the_refs_come_from_the_tracker(self):
        case = board_case("idle")
        cards = [dict(c, ref=f"T-{c['id']}") for c in case["cards"]]
        b = boardmodel.board(cards, case["notes"], None, [], {}, {}, {}, ms(case["now"]))
        action, c = boardmodel.action_context(b, {"cards": cards, "notes": []}, None, "start", ["901"])
        self.assertEqual((action.id, c.chosen, c.refs), ("start", ("901",), "T-901"))
        self.assertEqual(action.argv(c), ["run", "901", "--detach"])

    def test_a_disabled_action_gives_the_board_s_reason(self):
        b = self.session("idle").board
        self.assertEqual(boardmodel.action_context(b, {}, None, "stop-run", []), "Nothing is running.")
        self.assertEqual(boardmodel.action_context(b, {}, None, "nope", []), "There is no action “nope”.")


if __name__ == "__main__":
    unittest.main()
