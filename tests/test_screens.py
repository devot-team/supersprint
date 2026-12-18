"""The screen model: a session over a fixture state folder, with a fake clock and the real run
model. What is asserted is what a person sees: the rows' text, their tones, the focus.

    python3 -m unittest discover -s tests
"""

from __future__ import annotations

import io
import json
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.stdin = io.StringIO("")
import runcase  # noqa: E402
import runmodel  # noqa: E402
import screens  # noqa: E402
from runcase import NOTES, STACK, TICKETS, fixture, ms, stream_log  # noqa: E402
from screens import text_of  # noqa: E402

RUN = runcase.RUN_ID


class Clock:
    def __init__(self, now: int):
        self.now = now

    def __call__(self) -> int:
        return self.now

    def tick(self, ms_: int = 1000) -> None:
        self.now += ms_


class Recorder:
    """A command runner that records each CLI call and answers from `answers`, by the joined argv."""

    def __init__(self):
        self.calls: list[list[str]] = []
        self.answers: dict[str, tuple[int, str, str] | Exception] = {}

    def __call__(self, argv: list[str]) -> tuple[int, str, str]:
        self.calls.append(list(argv))
        got = self.answers.get(" ".join(argv), (0, "", ""))
        if isinstance(got, Exception):
            raise got
        return got


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        zone = runcase.pinned_utc()
        zone.__enter__()
        self.addCleanup(zone.__exit__, None, None, None)
        self.alive = True

    def session(self, case: dict | None = None, change=None, empty: bool = False) -> screens.Session:
        case = case or fixture()
        if change:
            change(case)
        self.case = case
        self.root = self.tmp / f"case{len(list(self.tmp.iterdir()))}"
        self.state = self.root / case.get("state", ".supersprint")
        if empty:
            (self.state / "runs").mkdir(parents=True)
        else:
            self.run_dir = runcase.materialize(case, self.root)
        self.clock = Clock(ms(case["now"]))
        self.reads = 0
        self.board_answer: Exception | threading.Event | dict | None = None
        self.feed = screens.FactoryFeed(self.read_board, self.clock, background=False)
        self.reader = screens.RunReader(self.state, alive=lambda pid: self.alive, git=runcase.fake_git, factory=self.feed)
        self.cli = Recorder()
        return screens.Session(self.state, self.clock, run_command=self.cli, reader=self.reader)

    def read_board(self) -> dict:
        """The factory view from the panel's board test's CLI output, as `supersprint.py factory` builds it."""
        self.reads += 1
        if isinstance(self.board_answer, Exception):
            raise self.board_answer
        if isinstance(self.board_answer, threading.Event):
            self.board_answer.wait(5)
        snaps = [self.reader.snapshot(r, self.clock()) for r in self.reader.runs()]
        view = runmodel.factory(TICKETS, NOTES, STACK, [s for s in snaps if s], self.clock())
        return {**view, **self.board_answer} if isinstance(self.board_answer, dict) else view

    @staticmethod
    def move_to(s: screens.Session, key: str) -> dict:
        """Move the focus with j until it is on `key`, as a person would."""
        for _ in range(20):
            if s.screen()["focus"] == key:
                break
            s.press("j")
        assert s.screen()["focus"] == key, key
        return s.screen()

    # what the person sees
    @staticmethod
    def rows(sc: dict, section: str) -> list[dict]:
        return next(s for s in sc["sections"] if s["key"] == section)["rows"]

    @staticmethod
    def find(sc: dict, key: str) -> dict | None:
        def walk(rows):
            for r in rows:
                if r["key"] == key:
                    return r
                if (got := walk(r["children"])) is not None:
                    return got
            return None
        return walk([r for s in sc["sections"] for r in s["rows"]])

    def line(self, sc: dict, key: str) -> str:
        r = self.find(sc, key)
        self.assertIsNotNone(r, key)
        return text_of(r["cells"])


class RunScreenTest(Base):
    def test_the_header_phases_and_overall_bar(self):
        sc = self.session().screen()
        self.assertEqual(sc["shape"], "screen-2")
        self.assertEqual(sc["title"], f"run {RUN}")
        head = sc["header"][0]
        self.assertEqual(text_of(head), "running · 7m28s · default=claude review=codex")
        self.assertEqual(head[0], {"text": "running", "tone": "accent"})
        self.assertTrue(all(c.get("tone") == "dim" for c in head[1:]))
        self.assertTrue(sc["live"])
        self.assertEqual(self.line(sc, "run"), "Run 6/12 steps")
        self.assertEqual(self.find(sc, "run")["bar"], {"done": 6, "total": 12})
        phases = self.rows(sc, "phases")
        self.assertEqual([text_of(r["cells"]) for r in phases], ["Plan 3/4", "Build 2/2", "Review 1/2", "Handoff 1/2"])
        self.assertEqual([r["bar"].get("tone") for r in phases], ["accent", "ok", "accent", None])

    def test_an_active_phase_with_nothing_done_runs(self):
        sc = self.session(change=lambda f: f["run"]["tickets"].update(
            {i: {"ref": f"#{i}", "name": "n", "stage": "plan"} for i in ("824", "825", "826", "827")})).screen()
        self.assertEqual(self.find(sc, "p:Plan")["bar"], {"done": 0, "total": 4, "tone": "accent", "running": True})

    def test_ticket_rows_with_their_strip_and_agents(self):
        sc = self.session().screen()
        self.assertEqual([r["key"] for r in self.rows(sc, "tickets")], ["t:824", "t:825", "t:826", "t:827"])
        self.assertEqual(self.line(sc, "t:824"), "● #824 Show runs without reading their payload · review-correctness 2s, review-spec 2s"
                                                 " · 3 files +120 −4, 1 new · 1 fix round · high risk")
        busy = self.find(sc, "t:824")
        self.assertEqual(busy["cells"][0]["tone"], "accent")
        self.assertEqual(busy["cells"][1], {"text": "#824", "bold": True})
        self.assertEqual(busy["cells"][-1], {"text": " · high risk", "tone": "warning"})
        self.assertEqual(self.line(sc, "t:824:strip"), "✔ plan 1m08s (3 files) → ✔ implement 4m19s → ● review ●○○ 2s")
        self.assertFalse(self.find(sc, "t:824:strip")["focusable"])
        self.assertEqual([c["key"] for c in busy["children"][1:]], ["a:824:review-correctness", "a:824:review-spec"])
        self.assertEqual(self.line(sc, "a:824:review-correctness"), "├ ● review-correctness · codex · 2s")
        self.assertEqual(self.line(sc, "a:824:review-spec"), "└ ● review-spec · codex · 2s")
        self.assertEqual(self.line(sc, "t:825"), "✔ #825 Filter runs · ready")
        self.assertEqual(self.find(sc, "t:825")["cells"][0]["tone"], "ok")
        self.assertEqual(self.line(sc, "t:826"), "↷ #826 Export runs · overlaps #824 on runs.ts")
        self.assertEqual(self.line(sc, "t:827"), "⏸ #827 Archive runs · waits for #824 · 6m20s")
        self.assertEqual(self.find(sc, "t:827")["cells"][0]["tone"], "warning")
        self.assertEqual(self.line(sc, "t:827:strip"), "⏸ waited for #824 6m20s")
        self.assertEqual(text_of(self.rows(sc, "log")[-1]["cells"]), "11:39:58 #824 review-correctness (codex)")
        row = self.find(sc, "t:824")
        self.assertEqual((row["link"], row["actions"]), (None, []))

    def test_tokens_cost_model_and_context_are_cells_that_drop(self):
        claude_log = stream_log("claude -p --output-format stream-json --verbose", [
            {"type": "system", "subtype": "init", "model": "claude-opus-5-5"},
            {"type": "assistant", "message": {"model": "claude-opus-5-5", "role": "assistant",
                                              "content": [{"type": "tool_use", "id": "t0", "name": "Bash",
                                                           "input": {"command": "pytest -k runs -q"}}],
                                              "usage": {"input_tokens": 4, "cache_creation_input_tokens": 20000,
                                                        "cache_read_input_tokens": 600000, "output_tokens": 20}}}])

        def change(f):
            f["files"]["824.review-spec.log"] = "2026-10-27T11:39:59"
            f["contents"]["824.review-spec.log"] = claude_log
            f["contents"]["824.implement.json"] = json.dumps({"usage": {"tool": "claude", "inputTokens": 30000, "outputTokens": 10000, "costUsd": 0.25}})
        sc = self.session(change=change).screen()
        self.assertEqual(text_of(sc["header"][0]), "running · 7m28s · 40k tok · $0.25 · default=claude review=codex")
        self.assertEqual([c.get("drop") for c in sc["header"][0]], [None, None, 2, 1, None])
        strip = self.find(sc, "t:824:strip")["cells"]
        self.assertEqual(text_of(strip), "✔ plan 1m08s (3 files) → ✔ implement 4m19s (40k tok · $0.25) → ● review ●○○ 2s")
        shown = lambda level: "".join(c["text"] for c in strip if not c.get("drop") or c["drop"] > level)  # noqa: E731
        self.assertIn("implement 4m19s (40k tok) → ", shown(1))
        self.assertIn("implement 4m19s → ", shown(2))
        agent = self.find(sc, "a:824:review-spec")["cells"]
        self.assertEqual(text_of(agent), "└ ● review-spec · claude claude-opus-5-5 · 2s · Bash pytest -k runs -q · ctx ▓▓▓░░ 62%")
        self.assertEqual([c["text"] for c in agent if c.get("drop") == 3], [" · ctx ▓▓▓░░ 62%"])
        self.assertEqual([c["text"] for c in agent if c.get("drop") == 4], [" claude-opus-5-5"])


class LiveTest(Base):
    def test_a_new_agent_shows_after_a_refresh(self):
        s = self.session()
        self.assertIsNone(self.find(s.screen(), "a:824:handoff"))
        runcase.write_at(self.run_dir / "824.handoff.prompt.md", "x", "2026-10-27T11:40:01")
        runcase.write_at(self.run_dir / "run.json", json.dumps(self.case["run"]), "2026-10-27T11:40:01")
        self.clock.tick()
        self.assertTrue(s.refresh())
        self.assertEqual(self.line(s.screen(), "a:824:handoff"), "├ ● handoff · claude · 0s")

    def test_elapsed_times_move_while_the_run_is_live(self):
        s = self.session()
        self.clock.tick()
        self.assertTrue(s.refresh())
        self.assertEqual(text_of(s.screen()["header"][0])[:17], "running · 7m29s ·")
        self.assertFalse(s.refresh())  # same clock, same folder: nothing to push

    def test_quiet_stopped_and_finished(self):
        s = self.session()
        self.clock.tick(11 * 60 * 1000)  # nothing written for 11 minutes, the runner still alive
        s.refresh()
        head = s.screen()["header"][0][0]
        self.assertEqual(head, {"text": "quiet for 11m (agents may still be working)", "tone": "warning"})
        self.alive = False
        s.refresh()
        head = s.screen()["header"][0][0]
        self.assertEqual(head, {"text": f"stopped · resume: supersprint.py run --resume {RUN} --detach", "tone": "error"})
        self.assertFalse(s.screen()["live"])
        self.assertEqual(self.line(s.screen(), "t:827"), "⏸ #827 Archive runs · waits for #824")  # a stopped run does not count up

        sc = self.session(runcase.load_case("finished")).screen()
        self.assertEqual(sc["header"][0][0], {"text": "finished 11:40 · 1 ready · 1 needs you · 2 deferred", "tone": "ok"})
        self.assertEqual(self.find(sc, "t:824")["cells"][0], {"text": "✖ ", "tone": "error"})

    def test_a_dead_runner_reads_as_stopped(self):
        self.alive = False
        sc = self.session(runcase.load_case("stopped")).screen()
        self.assertEqual(sc["header"][0][0]["tone"], "error")
        self.assertTrue(sc["header"][0][0]["text"].startswith("stopped · resume: "))


class EmptyAndDamagedTest(Base):
    def test_no_run_yet(self):
        s = self.session(empty=True)
        sc = s.screen()
        self.assertEqual(sc["title"], "supersprint")
        self.assertEqual(text_of(sc["sections"][0]["rows"][0]["cells"]), screens.EMPTY_TEXT)
        self.assertIn("supersprint.py run --detach", screens.EMPTY_TEXT)
        self.assertIsNone(sc["focus"])
        self.assertEqual([k["press"] for k in sc["keys"]], ["1", "2", "3", "4", "?"])  # only the other screens
        self.assertEqual(s.press("j")["focus"], None)

    def test_a_run_that_starts_while_open_shows(self):
        s = self.session(empty=True)
        shutil.rmtree(self.state / "runs")
        runcase.materialize(fixture(), self.root)
        self.clock.tick(screens.RUNS_EVERY_MS)
        self.assertTrue(s.refresh())
        self.assertEqual(s.screen()["title"], f"run {RUN}")

    def test_a_damaged_run_keeps_the_last_good_view(self):
        s = self.session()
        runcase.write_at(self.run_dir / "run.json", '{"id": "2026', "2026-10-27T11:40:01")
        self.clock.tick()
        self.assertTrue(s.refresh())
        sc = s.screen()
        self.assertEqual(sc["title"], f"run {RUN}")
        self.assertIsNotNone(self.find(sc, "t:824"))
        self.assertEqual(sc["notice"], f"Run {RUN} can't be read right now; this is the last good view.")
        runcase.write_at(self.run_dir / "run.json", json.dumps(self.case["run"]), "2026-10-27T11:40:02")
        self.clock.tick()
        s.refresh()
        self.assertEqual(s.screen()["notice"], "")

    def test_a_damaged_run_with_nothing_to_fall_back_on(self):
        s = self.session(change=lambda f: f["files"].pop("run.json"))
        runcase.write_at(self.run_dir / "run.json", "not json", "2026-10-27T11:39:58")
        self.clock.tick(screens.RUNS_EVERY_MS)
        s.refresh()
        sc = s.screen()
        self.assertEqual(text_of(sc["sections"][0]["rows"][0]["cells"]), f"Run {RUN} can't be read: its run.json is damaged.")


class FocusTest(Base):
    def test_j_k_and_arrows_move_and_clamp(self):
        s = self.session()
        self.assertIsNone(s.screen()["focus"])
        self.assertEqual(s.press("j")["focus"], "t:824")
        self.assertEqual(s.press("ArrowDown")["focus"], "a:824:review-correctness")
        self.assertEqual(s.press("Tab")["focus"], "a:824:review-spec")
        self.assertEqual(s.press("k")["focus"], "a:824:review-correctness")
        for _ in range(9):
            s.press("j")
        self.assertEqual(s.screen()["focus"], "t:827")
        self.assertEqual(s.press("Shift+Tab")["focus"], "t:826")
        for _ in range(9):
            s.press("ArrowUp")
        self.assertEqual(s.screen()["focus"], "t:824")
        self.assertEqual(s.press("z")["focus"], "t:824")  # a key that does nothing

    def test_with_nothing_focused_up_lands_on_the_last_row(self):
        self.assertEqual(self.session().press("k")["focus"], "t:827")

    def test_focus_is_kept_across_refresh_and_falls_back_to_the_ticket(self):
        s = self.session()
        self.move_to(s, "t:826")
        self.clock.tick()
        s.refresh()
        self.assertEqual(s.screen()["focus"], "t:826")
        s.press("k")
        s.press("k")  # up to #824's last running agent
        runcase.write_at(self.run_dir / "824.review-spec.json", "{}", "2026-10-27T11:40:01")
        self.clock.tick()
        s.refresh()
        self.assertIsNone(self.find(s.screen(), "a:824:review-spec"))
        self.assertEqual(s.screen()["focus"], "t:824")


class RunChoiceTest(Base):
    def test_the_newest_run_shows_and_a_new_one_takes_over(self):
        s = self.session()
        newer = fixture()
        newer["run"]["id"] = "20261027-120000"
        newer["runMtime"] = "2026-10-27T12:00:00"
        newer["files"]["run.json"] = "2026-10-27T12:00:00"
        runcase.materialize(newer, self.tmp / "other")
        shutil.move(str(self.tmp / "other" / ".supersprint" / "runs" / "20261027-120000"), str(self.state / "runs"))
        self.clock.tick(1000)
        s.refresh()
        self.assertEqual(s.screen()["title"], f"run {RUN}")  # looked again only every few seconds
        self.clock.tick(screens.RUNS_EVERY_MS)
        self.assertTrue(s.refresh())
        self.assertEqual(s.screen()["title"], "run 20261027-120000")


class ScaleTest(Base):
    def test_ten_tickets_and_thirty_agents(self):
        def change(f):
            ids = [str(900 + i) for i in range(10)]
            f["run"]["prepared"] = [{"id": i, "worktree": f"/w/{i}"} for i in ids]
            f["run"]["tickets"] = {i: {"ref": f"#{i}", "name": f"Ticket {i}", "stage": "review-spec"} for i in ids}
            f["files"] = {"run.json": "2026-10-27T11:39:58", "log.txt": "2026-10-27T11:39:58"}
            for i in ids:
                f["files"].update({f"{i}.plan.prompt.md": "2026-10-27T11:32:32", f"{i}.plan.json": "2026-10-27T11:33:40",
                                   f"{i}.implement.prompt.md": "2026-10-27T11:33:41", f"{i}.implement.json": "2026-10-27T11:38:00",
                                   **{f"{i}.review-{lens}.prompt.md": "2026-10-27T11:39:58" for lens in ("spec", "correctness", "standards")}})
            f["contents"] = {}
        s = self.session(change=change)
        self.assertEqual(len(s.rows), 40)
        started = time.perf_counter()
        for _ in range(20):
            self.clock.tick()
            s.refresh()
            s.press("j")
        took = (time.perf_counter() - started) / 20
        self.assertLess(took, 0.25, f"{took:.3f}s a refresh")
        self.assertEqual(s.screen()["focus"], s.rows[19])


# --- drilling down: a ticket and an agent ----------------------------------------------------------

TICKET = f"run/{RUN}/ticket/824"


class DrillBase(Base):
    def opened(self, name: str, repo: str | None = None) -> screens.Session:
        """A session over a detail case, with the case's ticket open (and its agent, when it names one)."""
        case = runcase.detail_case(name)
        s = self.session(case["run"])
        if repo:
            cfg = self.state / "config.json"
            cfg.write_text(json.dumps({**json.loads(cfg.read_text()), "repo": repo}))
        at = f"run/{RUN}/ticket/{case['ticket']}" + (f"/agent/{case['agent']}" if case["agent"] else "")
        s.goto(at)
        return s

    @staticmethod
    def titles(sc: dict) -> list[str]:
        return [sec["title"] for sec in sc["sections"]]

    def block(self, sc: dict, section: str) -> dict:
        [r] = [r for r in self.rows(sc, section) if "block" in r]
        self.assertFalse(r["focusable"])  # selecting its text must not move the focus
        return r["block"]


class OpenAndBackTest(DrillBase):
    def test_enter_opens_the_focused_ticket_then_its_agent_and_esc_goes_back(self):
        s = self.session()
        s.press("j")
        sc = s.press("Enter")
        self.assertEqual(sc["title"], f"run {RUN} › #824 Show runs without reading their payload")
        self.assertEqual(sc["location"], TICKET)
        self.assertEqual(sc["trail"], ["", TICKET])
        self.assertEqual([r["key"] for r in self.rows(sc, "agents") if r["focusable"]],
                         ["a:824:plan", "a:824:implement", "a:824:review-correctness", "a:824:review-spec", "a:824:review-standards"])
        s.press("j")
        s.press("j")
        s.press("j")
        sc = s.press("Enter")  # the third agent
        self.assertEqual(sc["title"], f"run {RUN} › #824 › review-correctness")
        self.assertEqual(sc["location"], f"{TICKET}/agent/review-correctness")
        self.assertEqual(sc["trail"], ["", TICKET, f"{TICKET}/agent/review-correctness"])

        sc = s.press("Escape")
        self.assertEqual(sc["location"], TICKET)
        self.assertEqual(sc["focus"], "a:824:review-correctness")  # the agent it was opened from
        sc = s.press("h")
        self.assertEqual((sc["location"], sc["title"], sc["focus"]), ("", f"run {RUN}", "t:824"))
        self.assertEqual(s.press("Escape")["location"], "")  # nothing left to go back from

    def test_enter_on_a_running_agent_of_the_run_screen_opens_it_on_its_ticket(self):
        s = self.session()
        self.move_to(s, "a:824:review-spec")
        sc = s.press("Enter")
        self.assertEqual((sc["location"], sc["trail"]), (f"{TICKET}/agent/review-spec", ["", TICKET, f"{TICKET}/agent/review-spec"]))
        sc = s.press("Escape")  # the same way back as after a reload of its location
        self.assertEqual((sc["location"], sc["focus"]), (TICKET, "a:824:review-spec"))
        self.assertEqual(s.press("Escape")["focus"], "a:824:review-spec")


class LocationTest(DrillBase):
    def test_a_location_opens_the_same_place_in_a_new_session(self):
        s = self.opened("claude-agent")
        sc = s.screen()
        self.assertEqual(sc["location"], f"{TICKET}/agent/review-spec")
        self.assertEqual(sc["trail"], ["", TICKET, f"{TICKET}/agent/review-spec"])
        self.assertEqual(s.press("Escape")["location"], TICKET)  # back lands on the ticket
        self.assertEqual(s.press("Escape")["location"], "")

    def test_going_to_a_location_is_how_back_and_forward_work(self):
        s = self.opened("claude-agent")
        s.goto(TICKET)
        self.assertEqual(s.screen()["focus"], "a:824:review-spec")
        s.goto(f"{TICKET}/agent/review-spec")
        self.assertEqual(s.screen()["location"], f"{TICKET}/agent/review-spec")
        s.goto("")
        self.assertEqual(s.screen()["location"], "")

    def test_names_with_slashes_are_encoded(self):
        s = self.session()
        s.goto(f"run/{RUN}/ticket/a%2Fb")
        sc = s.screen()
        self.assertEqual(sc["location"], f"run/{RUN}/ticket/a%2Fb")
        self.assertIn("not in run", text_of(sc["sections"][0]["rows"][0]["cells"]))

    def test_a_location_that_means_nothing_shows_the_run(self):
        s = self.session()
        for at in ("nonsense", "run", f"run/{RUN}/agent/x", f"run/{RUN}/ticket/824/agent", "run/../ticket/824"):
            s.goto(at)
            self.assertEqual(s.screen()["location"], "", at)

    def test_an_open_ticket_stays_in_its_run_when_a_newer_run_starts(self):
        s = self.session()
        s.goto(TICKET)
        newer = self.state / "runs" / "20261027-120000"
        newer.mkdir()
        runcase.write_at(newer / "run.json", json.dumps({"id": "20261027-120000", "started": "2026-10-27T12:00:00",
                                                         "tickets": {}}), self.clock.now + 1000)
        self.clock.tick(5000)
        s.refresh()
        sc = s.screen()
        self.assertEqual(sc["location"], TICKET)
        self.assertIn("#824 Show runs", sc["title"])
        self.assertEqual(sc["trail"], ["runs", f"run/{RUN}", TICKET])  # now a past run: back leads to it
        sc = s.press("Escape")
        self.assertEqual((sc["title"], sc["location"]), (f"run {RUN}", f"run/{RUN}"))
        sc = s.press("Escape")
        self.assertEqual((sc["title"], sc["location"]), ("runs", "runs"))  # and then to Runs, as in the panel

    def test_a_past_run_s_ticket_leads_back_to_that_run_after_a_reload(self):
        s = self.session()
        newer = self.state / "runs" / "20261027-120000"
        newer.mkdir()
        runcase.write_at(newer / "run.json", json.dumps({"id": "20261027-120000", "started": "2026-10-27T12:00:00",
                                                         "tickets": {}}), self.clock.now + 1000)
        self.clock.tick(5000)
        s.goto(TICKET)
        self.assertEqual(s.screen()["trail"], ["runs", f"run/{RUN}", TICKET])
        self.assertEqual(s.press("Escape")["location"], f"run/{RUN}")


class TicketScreenTest(DrillBase):
    def test_plan_agents_reviews_change_and_note(self):
        sc = self.opened("reviewed-ticket").screen()
        self.assertEqual(self.titles(sc), ["Plan", "Agents · 7", "Review · 1 major, 1 minor", "Change · against origin/main",
                                           "Diff", "Handoff note"])
        self.assertEqual(self.block(sc, "plan"), {"kind": "plan", "text": "Read only the run headers."})
        self.assertEqual(text_of(self.rows(sc, "plan")[1]["cells"]), "2 files: runs.ts, api.ts")
        review = [text_of(r["cells"]) for r in self.rows(sc, "review-0")]
        self.assertEqual(review, [
            "major (correctness · confirmed) runs.ts:12 The payload is still read for archived runs.",  # worst first
            "minor (standards) api.ts:3 A name reads oddly.",
            "blocker (correctness · refuted) runs.ts:40 The cache is never cleared.",  # refuted last
            "→ fix 1: Archived runs now skip the payload too.",
        ])
        tones = [r["cells"][0].get("tone") for r in self.rows(sc, "review-0")]
        self.assertEqual(tones, ["warning", "dim", "error", "accent"])  # a refuted finding keeps its colour
        self.assertEqual({c.get("tone") for c in self.rows(sc, "review-0")[2]["cells"][1:]}, {"dim"})  # the rest dims
        self.assertEqual(self.block(sc, "change"), {"kind": "stat", "text": runcase.STAT.rstrip()})
        self.assertEqual(self.block(sc, "diff")["kind"], "diff")
        self.assertIn("+  return load(false)", self.block(sc, "diff")["text"])
        self.assertEqual(self.block(sc, "handoff"), {"kind": "handoff", "text": "## Summary\nRuns load without their payload."})
        self.assertEqual(text_of(sc["header"][0]), "✔ #824 Show runs without reading their payload · ready · 1 fix round · high risk")

    def test_where_it_lives_as_links_and_values_to_copy(self):
        sc = self.opened("reviewed-ticket", repo="acme/app").screen()
        links = {r["key"]: (text_of(r["cells"]), r["link"]) for r in self.rows(sc, "change") if r["link"]}
        self.assertEqual(links, {
            "branch": ("branch feat/824", {"href": "https://github.com/acme/app/tree/feat/824", "copy": "feat/824"}),
            "worktree": ("worktree /w/824", {"copy": "/w/824"}),
            "commit": ("commit abc1234", {"href": "https://github.com/acme/app/commit/abc1234", "copy": "abc1234"}),
            "pr": ("pull request https://github.com/acme/app/pull/12", {"href": "https://github.com/acme/app/pull/12"}),
        })

    def test_without_a_repository_nothing_links_outside(self):
        sc = self.opened("reviewed-ticket").screen()
        links = {r["key"]: r["link"] for r in self.rows(sc, "change") if r["link"]}
        self.assertEqual(links["branch"], {"copy": "feat/824"})
        self.assertEqual(links["commit"], {"copy": "abc1234"})

    def test_a_ticket_not_yet_reviewed_or_handed_off(self):
        sc = self.opened("running-ticket").screen()
        self.assertEqual(self.titles(sc), ["Plan", "Agents · 5", "Change · against origin/main", "Diff", "Handoff note"])
        self.assertEqual(text_of(self.rows(sc, "handoff")[0]["cells"]), "Not handed off yet.")
        self.assertEqual(self.line(sc, "a:824:review-spec"), "● review-spec · running 2s")
        self.assertEqual(self.line(sc, "a:824:review-standards"), "✔ review-standards · 1s")

    def test_the_run_s_tickets_sit_beside_it_and_link_to_each(self):
        sc = self.opened("running-ticket").screen()
        [aside] = sc["aside"]
        self.assertEqual(aside["title"], "Tickets · 4")
        self.assertEqual([(text_of(r["cells"]), r["link"]) for r in aside["rows"]][:2], [
            ("● #824 Show runs without reading their payload", {"go": TICKET}),
            ("✔ #825 Filter runs", {"go": f"run/{RUN}/ticket/825"}),
        ])
        self.assertTrue(aside["rows"][0].get("current"))
        self.assertEqual(self.session().screen()["aside"], [])  # the run screen is the list itself


class AgentScreenTest(DrillBase):
    def test_a_finished_agent_has_its_usage_answer_and_prompt(self):
        sc = self.opened("finished-agent").screen()
        self.assertEqual(text_of(sc["header"][0]), "✔ #824 review-standards · codex gpt-5 · done in 1m01s · 32k tok · $0.12 · exit 0")
        self.assertEqual(self.titles(sc), ["Activity", "Answer", "Prompt · 45 lines"])
        answer = self.block(sc, "answer")
        self.assertEqual(answer["kind"], "answer")
        self.assertIn('"A name reads oddly."', answer["text"])
        self.assertTrue(self.block(sc, "prompt")["text"].endswith("line 45"))
        self.assertEqual(text_of(self.rows(sc, "activity")[0]["cells"]), "Nothing streamed yet.")

    def test_a_running_agent_s_feed_updates_while_it_is_open(self):
        s = self.opened("claude-agent")
        sc = s.screen()
        self.assertEqual(sc["sections"][0]["title"], "Activity · live")
        self.assertTrue(sc["live"])
        self.assertEqual(text_of(self.rows(sc, "activity")[0]["cells"]), "⚙ Bash git ls-files")
        self.assertEqual(text_of(self.rows(sc, "answer")[0]["cells"]), "Not answered yet.")
        log = self.run_dir / "824.review-spec.log"
        edit = {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Edit", "input": {"file_path": "/w/824/app/api.ts"}}]}}
        runcase.write_at(log, log.read_text().split("--- stderr")[0] + json.dumps(edit) + "\n", self.clock.now)
        self.clock.tick()
        self.assertTrue(s.refresh())
        self.assertIn("⚙ Edit /w/824/app/api.ts", [text_of(r["cells"]) for r in self.rows(s.screen(), "activity")])

    def test_a_failed_agent_says_why(self):
        sc = self.opened("failed-agent").screen()
        self.assertEqual(text_of(sc["header"][0]), "✖ #824 handoff2 · failed after 0s")
        self.assertEqual(text_of(sc["header"][1]), "failed: claude exited 1: overloaded")
        self.assertEqual(sc["header"][1][0]["tone"], "error")

    def test_an_agent_the_ticket_never_ran(self):
        s = self.session()
        s.goto(f"{TICKET}/agent/nope")
        self.assertEqual(text_of(s.screen()["sections"][0]["rows"][0]["cells"]), "#824 has no agent nope in this run.")


# --- acting: the action table, confirmation, help, the filter, clicks --------------------------------

def finished(change=None):
    """The finished case: #824 needs a person after its handoff failed twice."""
    case = runcase.load_case("finished")
    if change:
        change(case)
    return case


def plan_only(case):
    case["run"]["planOnly"] = True


class ActBase(DrillBase):
    def stopped(self) -> screens.Session:
        self.alive = False
        return self.session(runcase.load_case("stopped"))


class ActionTest(ActBase):
    def notice(self, sc: dict) -> tuple[str, str | None]:
        return sc["notice"], sc["noticeTone"]

    def test_stopping_the_run_asks_then_runs_the_stop_command(self):
        s = self.session()
        sc = s.press("x")
        self.assertEqual(self.cli.calls, [])
        self.assertEqual(self.notice(sc), ("press x again to stop the run", "warning"))
        self.assertEqual(sc["pending"], "stop-run")
        sc = s.press("x")
        self.assertEqual(self.cli.calls, [["stop", RUN]])
        self.assertEqual(self.notice(sc), ("Stopping the run", "ok"))
        self.assertIsNone(sc["pending"])

    def test_stopping_the_focused_ticket_or_the_open_one(self):
        s = self.session()
        s.press("j")  # #824, still running
        self.assertEqual(s.press("s")["notice"], "press s again to stop #824")
        self.assertEqual(s.press("s")["notice"], "Stopping #824")
        s.press("Enter")
        s.press("s")
        s.press("s")
        self.assertEqual(self.cli.calls, [["stop", RUN, "--ticket", "824"]] * 2)
        s.press("j")  # an agent of the open ticket: the ticket is still the target
        s.press("s")
        s.press("s")
        self.assertEqual(self.cli.calls[-1], ["stop", RUN, "--ticket", "824"])

    def test_a_settled_ticket_cannot_be_stopped(self):
        s = self.session()
        self.move_to(s, "t:825")  # ready
        sc = s.press("s")
        self.assertEqual((sc["notice"], sc["pending"]), ("", None))
        self.assertNotIn("s", [k["press"] for k in sc["keys"]])

    def test_a_confirmation_holds_only_for_its_own_target(self):
        s = self.session()
        s.press("j")
        s.press("s")
        sc = s.press("j")  # the focus moved: the question was about #824
        self.assertEqual((sc["notice"], sc["pending"]), ("", None))
        s.press("k")
        s.press("s")
        s.goto(TICKET)  # the browser's back and forward move it too
        self.assertEqual((s.screen()["notice"], s.screen()["pending"]), ("", None))
        s.press("s")
        sc = s.press("Escape")  # Esc takes back the question before it goes back
        self.assertEqual((sc["location"], sc["pending"], sc["notice"]), (TICKET, None, ""))
        self.assertEqual(self.cli.calls, [])

    def test_a_confirmation_is_dropped_when_its_action_no_longer_applies(self):
        s = self.stopped()
        s.press("r")
        self.alive = True
        self.clock.tick(5000)
        s.refresh()  # its runner answers again: there is nothing to resume
        self.assertEqual((s.screen()["pending"], s.screen()["notice"]), (None, ""))
        s.press("r")
        self.assertEqual(self.cli.calls, [])

    def test_a_notice_stays_across_refreshes(self):
        s = self.session()
        s.press("x")
        self.clock.tick(5000)
        s.refresh()
        self.assertEqual(s.screen()["notice"], "press x again to stop the run")
        s.press("x")
        self.clock.tick(5000)
        s.refresh()
        self.assertEqual(s.screen()["notice"], "Stopping the run")
        self.assertEqual(s.press("Escape")["notice"], "")

    def test_esc_on_a_question_also_clears_the_last_result(self):
        s = self.session()
        s.press("x")
        s.press("x")
        s.press("x")  # asks again, over "Stopping the run"
        self.assertEqual(s.press("Escape")["notice"], "")

    def test_a_failed_command_shows_its_error(self):
        s = self.session()
        self.cli.answers[f"stop {RUN}"] = (1, "", f"Run {RUN} is already stopped.\n")
        s.press("x")
        self.assertEqual(self.notice(s.press("x")), (f"Run {RUN} is already stopped.", "error"))
        self.cli.answers[f"stop {RUN}"] = OSError("no python here")
        s.press("x")
        self.assertEqual(self.notice(s.press("x")), ("no python here", "error"))
        self.cli.answers[f"stop {RUN}"] = (2, "", "")
        s.press("x")
        self.assertEqual(self.notice(s.press("x")), ("the command failed", "error"))

    def test_a_stopped_run_resumes_and_cannot_be_stopped(self):
        s = self.stopped()
        self.assertEqual(s.press("x")["notice"], "")
        self.assertEqual(s.press("r")["notice"], f"press r again to resume {RUN}")
        self.assertEqual(s.press("r")["notice"], f"Resuming {RUN}")
        self.assertEqual(self.cli.calls, [["run", "--resume", RUN, "--detach"]])

    def test_a_failed_handoff_retries_and_a_ticket_that_needs_you_is_marked_ready(self):
        s = self.session(finished())
        s.press("j")
        self.assertEqual(s.press("t")["notice"], "press t again to retry the handoff of #824")
        self.assertEqual(s.press("t")["notice"], "Retrying the handoff of #824")
        self.cli.answers["mark 824 ready"] = (0, "824 -> ready\n", "")
        self.assertEqual(s.press("m")["notice"], "press m again to mark #824 ready")
        self.assertEqual(s.press("m")["notice"], "824 -> ready")
        self.assertEqual(self.cli.calls, [["run", "--resume", RUN, "--detach"], ["mark", "824", "ready"]])

    def test_a_planned_run_builds(self):
        s = self.session(finished(plan_only))
        self.assertEqual(s.press("g")["notice"], "press g again to build the planned run")
        self.assertEqual(s.press("g")["notice"], "Building the planned run")
        self.assertEqual(self.cli.calls, [["run", "--resume", RUN, "--build", "--detach"]])

    def test_an_action_on_a_past_run_acts_on_that_run(self):
        s = self.stopped()
        newer = fixture()
        newer["run"]["id"] = "20261027-120000"
        newer["runMtime"] = "2026-10-27T12:00:00"
        newer["files"]["run.json"] = "2026-10-27T12:00:00"
        runcase.materialize(newer, self.tmp / "other")
        shutil.move(str(self.tmp / "other" / ".supersprint" / "runs" / "20261027-120000"), str(self.state / "runs"))
        self.clock.tick(screens.RUNS_EVERY_MS)
        s.goto(f"run/{RUN}")
        self.assertEqual(s.screen()["title"], f"run {RUN}")
        s.press("r")
        s.press("r")
        self.assertEqual(self.cli.calls, [["run", "--resume", RUN, "--detach"]])


class HelpTest(ActBase):
    """The keys on offer and the help overlay are built from the action table."""

    CASES = {  # where each action applies: a case, whether its runner is alive, the screen, the row to focus
        "stop-run": (fixture, True, "3", None),
        "stop-ticket": (fixture, True, "3", "t:824"),
        "resume": (lambda: runcase.load_case("stopped"), False, "3", None),
        "build": (lambda: finished(plan_only), True, "3", None),
        "retry-handoff": (finished, True, "3", "t:824"),
        "mark-ready": (finished, True, "3", "t:824"),
        "start": (fixture, True, "1", "b:900"),
        "plan": (fixture, True, "1", "b:900"),
    }
    NAV = {"j", "k", "Enter", "Escape", "/", "?", "v", "1", "2", "3", "4"}

    def test_every_action_says_what_it_will_do_and_why_it_cannot(self):
        # the board asks with the sentence and greys an action out with the reason, also with no run at all
        bare = (screens.Context("run", None, None), screens.Context("board", None, None))
        for a in screens.ACTIONS:
            self.assertIsNotNone(a.sentence, a.id)
            self.assertIsNotNone(a.why_not, a.id)
            for c in bare:
                self.assertRegex(a.sentence(c), r"^[A-Z].*\?", a.id)
                self.assertRegex(a.why_not(c), r"^[A-Z].*\.$", a.id)

    def test_every_action_is_offered_with_its_key_where_it_applies_and_nothing_else_is(self):
        keyed = [a for a in screens.ACTIONS if not a.inputs and not a.page_only and a.screens != screens.PAGE]  # text, or the board page only
        self.assertEqual(set(self.CASES), {a.id for a in keyed})
        keys = {a.key for a in keyed}
        for a in keyed:
            case, alive, place, focus = self.CASES[a.id]
            self.alive = alive
            s = self.session(case())
            s.press(place)
            if focus:
                self.move_to(s, focus)
            sc = s.press("?")
            bar = {k["press"]: k for k in sc["keys"]}
            self.assertIn(a.key, bar, a.id)
            self.assertIn(bar[a.key], sc["help"]["rows"], a.id)
            self.assertLessEqual({k["press"] for k in sc["help"]["rows"]} - keys, self.NAV, a.id)
            s.press(a.key)
            self.assertEqual(s.screen()["pending"], a.id)

    def test_ship_is_on_the_board_page_only(self):
        page = [a for a in screens.ACTIONS if a.page_only]
        self.assertEqual([a.id for a in page], ["ship"])
        for case, alive, place, focus in self.CASES.values():
            self.alive = alive
            s = self.session(case())
            s.press(place)
            if focus:
                self.move_to(s, focus)
            self.assertFalse(set(page) & set(s.offered()))

    def test_the_board_pages_own_actions_are_never_offered_on_a_screen(self):
        page = [a for a in screens.ACTIONS if a.screens == screens.PAGE]
        self.assertEqual([a.id for a in page], ["new-ticket", "move-to-ready", "move-to-backlog", "plan-job", "answer-job",
                                                "accept-draft", "drop-draft", "edit-draft", "add-drafts"])
        for case, alive, place, focus in self.CASES.values():
            self.alive = alive
            s = self.session(case())
            s.press(place)
            if focus:
                self.move_to(s, focus)
            self.assertFalse({a.id for a in page} & {a.id for a in s.offered()})

    def test_a_new_ticket_and_a_move_run_their_commands(self):
        new = next(a for a in screens.ACTIONS if a.id == "new-ticket")
        tracker = {"kind": "file", "create": None, "backlog": "Backlog"}
        c = screens.Context("page", None, None, tracker=tracker,
                            typed={"title": "-Fix it", "description": "## Why\nIt breaks.", "labels": ["bug", "ui"]})
        self.assertTrue(new.applies(c))
        self.assertEqual(new.argv(c), ["create", "--title=-Fix it", "--desc=## Why\nIt breaks.", "--label=bug", "--label=ui"])
        self.assertEqual(new.sentence(c), "Add “-Fix it” to the Backlog?")
        self.assertEqual(new.done(c, '{"id": "BRD-9", "ref": "BRD-9", "column": "Backlog"}\n'), "Added BRD-9 to the Backlog")
        for t, why in ((None, "The tracker is not read yet."),
                       ({"kind": "trello", "create": "The Trello tracker can't add tickets from the board yet.", "backlog": None},
                        "The Trello tracker can't add tickets from the board yet."),
                       ({"kind": "jira", "create": None, "backlog": None}, "Set tracker.columns.backlog in the config.")):
            c = screens.Context("page", None, None, tracker=t)
            self.assertFalse(new.applies(c))
            self.assertEqual(new.why_not(c), why)
        ready, back = (next(a for a in screens.ACTIONS if a.id == i) for i in ("move-to-ready", "move-to-backlog"))
        card = {"id": "902", "ref": "#902", "column": "backlog"}
        c = screens.Context("page", None, card, tracker=tracker)
        self.assertEqual((ready.applies(c), back.applies(c)), (True, False))
        self.assertEqual(ready.argv(c), ["move", "902", "ready"])
        self.assertEqual(ready.sentence(c), "Move #902 to Ready? The next sprint can start it.")
        c = screens.Context("page", None, {**card, "column": "ready"}, tracker=tracker)
        self.assertEqual((ready.applies(c), back.applies(c)), (False, True))
        self.assertEqual(back.argv(c), ["move", "902", "backlog"])
        self.assertFalse(back.applies(screens.Context("page", None, {**card, "column": "ready"}, tracker={**tracker, "backlog": None})))
        self.assertFalse(ready.applies(screens.Context("run", {"runId": "r", "liveness": "finished"}, card, tracker=tracker)))

    def test_an_action_that_takes_text_is_never_offered_on_a_key(self):
        answer = next(a for a in screens.ACTIONS if a.id == "answer")
        self.assertEqual(answer.inputs, ({"name": "answer", "kind": "text", "placeholder": "Your answer", "required": True},))
        snap = {"runId": "r1", "liveness": "finished"}
        target = {"id": "828", "ref": "#828", "status": "needs-human", "why": "Keep it?", "question": True, "answered": False}
        self.assertTrue(answer.applies(screens.Context("run", snap, target)))
        self.assertEqual(answer.argv(screens.Context("run", snap, target, given="-keep")), ["answer", "r1", "828", "--", "-keep"])
        live = {**snap, "liveness": "running"}
        self.assertFalse(answer.applies(screens.Context("run", live, {**target, "answered": True})))  # it is on its way
        self.assertTrue(answer.applies(screens.Context("run", snap, {**target, "answered": True})))  # the run that took it ended
        self.assertFalse(answer.applies(screens.Context("run", snap, {**target, "question": False})))
        self.assertIn("the run resumes", answer.sentence(screens.Context("run", {**snap, "liveness": "stopped"}, target)))
        for case, alive, place, focus in self.CASES.values():
            self.alive = alive
            s = self.session(case())
            s.press(place)
            if focus:
                self.move_to(s, focus)
            self.assertNotIn(answer, s.offered())
            self.assertNotIn("a", {k["press"] for k in s.press("?")["keys"]})

    def test_question_mark_opens_and_closes_the_help_and_esc_closes_it_first(self):
        s = self.session()
        sc = s.press("?")
        self.assertEqual(sc["help"]["title"], "Keys · run")
        self.assertEqual([r["key"] for r in sc["help"]["rows"]], ["j ↓", "k ↑", "enter", "/", "1", "2", "3", "4", "x", "?"])
        self.assertEqual(sc["help"]["rows"][-1]["label"], "hide keys")
        self.assertIsNone(s.press("?")["help"])
        s.press("j")
        s.press("Enter")
        s.press("?")
        self.assertEqual(s.screen()["help"]["title"], "Keys · ticket")
        sc = s.press("Escape")
        self.assertEqual((sc["help"], sc["location"]), (None, TICKET))

    def test_the_keys_on_offer_follow_the_screen(self):
        s = self.stopped()
        bar = lambda sc: [(k["key"], k["label"]) for k in sc["keys"]]  # noqa: E731
        places = [("1", "board"), ("2", "runs"), ("3", "run"), ("4", "ship")]
        self.assertEqual(bar(s.screen()), [("j ↓", "next"), ("k ↑", "previous"), ("enter", "open ticket or agent"),
                                           ("/", "filter tickets"), *places, ("r", "resume"), ("?", "keys")])
        s.press("j")
        self.assertEqual(bar(s.press("Enter")), [("j ↓", "next"), ("k ↑", "previous"), ("enter", "open agent"),
                                                  ("esc h", "back"), *places, ("r", "resume"), ("?", "keys")])
        s.goto(f"{TICKET}/agent/review-spec")
        self.assertEqual(bar(s.screen()), [("esc h", "back"), *places, ("r", "resume"), ("?", "keys")])
        self.assertEqual(bar(s.press("1"))[:4], [("j ↓", "next"), ("k ↑", "previous"), ("enter", "select"), ("v", "select")])


class FilterTest(ActBase):
    def tickets(self, sc: dict) -> dict:
        return next(sec for sec in sc["sections"] if sec["key"] == "tickets")

    def test_slash_filters_the_tickets_by_id_ref_or_name(self):
        s = self.session()
        self.assertTrue(s.press("/")["filtering"])
        sc = s.set_filter("filter", done=False)
        self.assertEqual(self.tickets(sc)["title"], "Tickets · 1 of 4 matching “filter”")
        self.assertEqual([r["key"] for r in self.tickets(sc)["rows"]], ["t:825"])
        self.assertIsNone(s.press("j")["focus"])  # while the field is open, j is text
        s.set_filter("filter", done=True)
        self.assertEqual(s.press("j")["focus"], "t:825")  # j moves over what the filter shows
        self.assertEqual(self.tickets(s.set_filter("82", done=False))["title"], "Tickets · 4 of 4 matching “82”")
        sc = s.set_filter(" #826 ", done=True)
        self.assertEqual((sc["filtering"], sc["filter"]), (False, "#826"))
        self.assertEqual(next(k["label"] for k in sc["keys"] if k["press"] == "/"), "filter: #826")
        self.assertEqual(next(k["label"] for k in sc["keys"] if k["press"] == "Escape"), "clear filter")

    def test_no_match_says_so_and_esc_undoes_one_layer_at_a_time(self):
        s = self.session()
        s.press("/")
        sc = s.set_filter("zzz", done=False)
        self.assertEqual(text_of(self.tickets(sc)["rows"][0]["cells"]), "No ticket matches “zzz”. Esc clears the filter.")
        self.assertIsNone(sc["focus"])
        sc = s.press("Escape")
        self.assertEqual((sc["filtering"], sc["filter"]), (False, "zzz"))
        sc = s.press("Escape")
        self.assertEqual(sc["filter"], "")
        self.assertEqual(len(self.tickets(sc)["rows"]), 4)

    def test_the_filter_stays_on_the_run_screen_while_a_ticket_is_open(self):
        s = self.session()
        s.press("/")
        s.set_filter("show", done=True)
        s.press("j")
        s.press("Enter")
        self.assertNotIn("/", [k["press"] for k in s.screen()["keys"]])
        self.assertFalse(s.press("/")["filtering"])  # nothing to filter here
        sc = s.press("Escape")
        self.assertEqual((sc["location"], sc["filter"]), ("", "show"))


class ClickTest(ActBase):
    def test_opening_a_row_closes_the_filter_field(self):
        s = self.session()
        s.press("/")
        s.set_filter("show", done=False)
        sc = s.click("t:824")
        self.assertEqual((sc["location"], sc["filtering"]), (TICKET, False))
        self.assertEqual(s.press("j")["focus"], "a:824:plan")  # its keys reach the ticket screen
        s.press("Escape")
        self.assertEqual((s.screen()["filter"], s.screen()["filtering"]), ("show", False))

    def test_a_click_opens_its_row_as_enter_would(self):
        pressed = self.session()
        pressed.press("j")
        pressed.press("Enter")
        clicked = self.session()
        self.assertEqual(clicked.click("t:824"), pressed.screen())
        sc = clicked.click("a:824:review-spec")
        self.assertEqual(sc["location"], f"{TICKET}/agent/review-spec")

    def test_a_click_on_a_row_that_does_not_open_changes_nothing(self):
        s = self.session()
        before = s.screen()
        self.assertEqual(s.click("t:824:strip"), before)
        self.assertEqual(s.click("nope"), before)
        self.assertEqual(self.cli.calls, [])


# --- the factory: Board, Runs and Ship, on keys 1-4 with the Run screen -------------------------------

class FactoryBase(ActBase):
    @staticmethod
    def titles(sc: dict) -> list[str]:
        return [sec["title"] for sec in sc["sections"]]

    def texts(self, sc: dict, section: str) -> list[str]:
        return [text_of(r["cells"]) for r in self.rows(sc, section)]


class PlacesTest(FactoryBase):
    def test_1_to_4_switch_between_board_runs_run_and_ship(self):
        s = self.session()
        self.assertEqual([k["key"] for k in s.screen()["keys"] if k["press"] in "1234"], ["1", "2", "3", "4"])
        self.assertEqual([(k["label"]) for k in s.screen()["keys"] if k["press"] in "1234"], ["board", "runs", "run", "ship"])
        for key, title, at in (("1", "board", "board"), ("2", "runs", "runs"), ("4", "ship", "ship"), ("3", f"run {RUN}", "")):
            sc = s.press(key)
            self.assertEqual((sc["title"], sc["location"], sc["trail"]), (title, at, [at]))
        for at in ("board", "runs", "ship"):
            self.assertEqual(s.goto(at)["location"], at)  # a reload lands on it

    def test_each_screen_keeps_its_own_focus(self):
        s = self.session()
        s.press("j")
        s.press("1")
        self.assertIsNone(s.screen()["focus"])
        s.press("j")
        self.assertEqual(s.screen()["focus"], "b:900")
        self.assertEqual(s.press("3")["focus"], "t:824")
        self.assertEqual(s.press("1")["focus"], "b:900")

    def test_a_project_without_a_run_still_has_the_board(self):
        s = self.session(empty=True)
        self.assertEqual([k["press"] for k in s.screen()["keys"]], ["1", "2", "3", "4", "?"])
        s.press("1")
        self.assertEqual(self.texts(s.screen(), "col-ready"), ["  #900 Ready one"])
        s.press("j")
        s.press("g")
        s.press("g")
        self.assertEqual(self.cli.calls, [["run", "900", "--detach"]])


class BoardTest(FactoryBase):
    def test_the_board_by_column_with_blockers_named(self):
        sc = self.session().press("1")
        self.assertEqual(self.titles(sc), ["Ready · 1", "Blocked · 1", "In a run · 2", "Needs you · 1", "Ready to ship · 1"])
        self.assertEqual(self.texts(sc, "col-blocked"), ["  #901 Blocked one · waiting on #900"])
        self.assertEqual(self.texts(sc, "col-in-a-run"), ["  #824 Show runs without reading their payload",
                                                          "  #827 Archive runs · waits for #824"])
        self.assertEqual(sc["header"], [[{"text": "read 0s ago", "tone": "dim"}]])

    def test_the_board_is_read_on_a_slow_cadence_and_only_while_a_factory_screen_shows(self):
        s = self.session()
        self.clock.tick(60_000)
        s.refresh()
        self.assertEqual(self.reads, 0)  # the run screen never reads the board
        s.press("1")
        self.clock.tick(5000)
        s.refresh()
        self.assertEqual((self.reads, s.screen()["header"][0][0]["text"]), (1, "read 5s ago"))
        self.clock.tick(screens.FACTORY_EVERY_MS)
        s.refresh()
        self.assertEqual((self.reads, s.screen()["header"][0][0]["text"]), (2, "read 0s ago"))

    def test_select_tickets_and_start_a_sprint_after_a_second_press(self):
        s = self.session()
        s.press("1")
        s.press("j")
        s.press("Enter")  # selects #900
        sc = s.click("b:901")  # and #901
        self.assertEqual(self.texts(sc, "col-ready")[0], "● #900 Ready one")
        self.assertEqual(self.texts(sc, "col-blocked")[0], "● #901 Blocked one · waiting on #900")
        self.assertEqual(s.press("g")["notice"], "press g again to start #900 #901")
        self.assertEqual(self.cli.calls, [])
        reads = self.reads
        sc = s.press("g")
        self.assertEqual(self.cli.calls, [["run", "900", "901", "--detach"]])
        self.assertEqual((sc["notice"], sc["noticeTone"]), ("Starting #900 #901", "ok"))
        self.assertEqual(self.texts(sc, "col-ready")[0], "  #900 Ready one")  # the selection is spent
        self.assertEqual(self.reads, reads + 1)  # and the board is read again at once

    def test_plan_only_and_the_focused_ticket_when_none_is_selected(self):
        s = self.session()
        s.press("1")
        self.assertNotIn("p", [k["press"] for k in s.screen()["keys"]])  # nothing chosen yet
        s.press("j")
        self.assertEqual(s.press("p")["notice"], "press p again to plan #900 without building")
        s.press("p")
        self.assertEqual(self.cli.calls, [["run", "900", "--plan", "--detach"]])

    def test_a_start_question_holds_only_for_the_tickets_it_named(self):
        s = self.session()
        s.press("1")
        s.press("j")
        s.press("g")
        s.press("v")  # #900 selected: still the same tickets? the question named them, so it is dropped
        self.assertEqual((s.screen()["pending"], s.screen()["notice"]), (None, ""))
        s.press("g")
        s.press("j")
        self.assertIsNone(s.screen()["pending"])
        self.assertEqual(self.cli.calls, [])

    def test_what_the_run_command_skipped_shows_with_its_result(self):
        s = self.session()
        self.cli.answers["run 901 --detach"] = (1, "", "Nothing to run.\n")
        self.cli.answers["run 900 901 --detach"] = (0, '{"run": "x"}\n', "skipped #901: blocked by #900\n")
        s.press("1")
        self.move_to(s, "b:901")
        s.press("g")
        self.assertEqual(s.press("g")["notice"], "Nothing to run.")
        s.press("v")
        s.press("k")
        s.press("v")
        s.press("g")
        self.assertEqual(s.press("g")["notice"], "Starting #900 #901 · skipped #901: blocked by #900")

    def test_a_failed_read_keeps_the_last_board_and_says_so(self):
        s = self.session()
        s.press("1")
        self.board_answer = RuntimeError("the tracker timed out")
        self.clock.tick(screens.FACTORY_EVERY_MS)
        s.refresh()
        self.assertEqual(self.texts(s.screen(), "col-ready"), ["  #900 Ready one"])
        self.assertEqual(s.screen()["header"][0], [{"text": "read 10s ago", "tone": "dim"},
                                                   {"text": " · the last read failed: the tracker timed out", "tone": "warning"}])

    def test_what_the_factory_could_not_read_shows_above_the_board(self):
        s = self.session()
        self.board_answer = {"errors": ["`tickets --all`: Board unavailable: No tickets file\ngit: not a repository"]}
        sc = s.press("1")
        self.assertEqual(sc["header"][1], [{"text": "`tickets --all`: Board unavailable: No tickets file", "tone": "warning"}])

    def test_a_board_never_read_says_why(self):
        s = self.session()
        self.board_answer = RuntimeError("no tracker configured")
        sc = s.press("1")
        self.assertEqual(text_of(sc["sections"][0]["rows"][0]["cells"]), "The board can't be read: no tracker configured")

    def test_a_slow_tracker_does_not_slow_the_run_screen(self):
        s = self.session()
        self.feed.background = True
        self.board_answer = gate = threading.Event()
        sc = s.press("1")
        self.assertEqual(text_of(sc["sections"][0]["rows"][0]["cells"]), "Reading the board…")
        self.assertTrue(sc["live"])  # a renderer looks again soon, so the board shows as soon as it is read
        started = time.monotonic()
        sc = s.press("3")
        self.clock.tick()
        s.refresh()
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual(s.screen()["title"], f"run {RUN}")
        gate.set()
        self.feed.wait(5)
        sc = s.press("1")
        self.assertIn("Ready · 1", self.titles(sc))
        self.assertFalse(sc["live"])

    def test_a_filter_keeps_the_tickets_it_hides_selected(self):
        s = self.session()
        s.press("1")
        self.move_to(s, "b:900")
        s.press("v")
        s.press("/")
        s.set_filter("blocked", done=True)
        self.move_to(s, "b:901")
        s.press("v")
        s.press("Escape")  # the filter clears: #900 is still selected
        self.assertEqual(s.press("g")["notice"], "press g again to start #900 #901")

    def test_start_and_plan_are_offered_only_on_tickets_that_can_start(self):
        s = self.session()
        s.press("1")
        self.move_to(s, "b:901")  # blocked: `run` says why it skips it
        self.assertIn("g", {k["press"] for k in s.screen()["keys"]})
        for key in ("b:824", "b:826", "b:825"):  # in a run, needs you, ready to ship
            self.move_to(s, key)
            self.assertFalse({"g", "p"} & {k["press"] for k in s.screen()["keys"]}, key)

    def test_the_filter_finds_a_ticket_on_the_board(self):
        s = self.session()
        s.press("1")
        s.press("/")
        sc = s.set_filter("blocked", done=True)
        self.assertEqual(self.titles(sc), ["Blocked · 1"])
        sc = s.set_filter("zzz", done=True)
        self.assertEqual(text_of(sc["sections"][0]["rows"][0]["cells"]), "No ticket matches “zzz”. Esc clears the filter.")
        self.assertEqual(s.press("Escape")["filter"], "")


class RunsTest(FactoryBase):
    def test_runs_lists_the_runs_and_opens_one_in_the_run_screen(self):
        s = self.session(finished())
        sc = s.press("2")
        self.assertEqual(self.titles(sc), ["Runs · 1"])
        line = self.texts(sc, "runs")[0]
        self.assertTrue(line.startswith(f"{RUN} finished · "), line)
        self.assertIn(" · 4 tickets · 1 ready · 1 need you", line)
        s.press("j")
        sc = s.press("Enter")
        self.assertEqual((sc["title"], sc["location"], sc["trail"]), (f"run {RUN}", f"run/{RUN}", ["runs", f"run/{RUN}"]))
        sc = s.press("Escape")  # back to the runs, as in the panel
        self.assertEqual((sc["location"], sc["focus"]), ("runs", f"r:{RUN}"))
        s.press("Enter")
        self.assertEqual(s.press("3")["location"], "")  # the run screen shows the newest again

    def test_a_reload_on_a_past_run_leads_back_to_the_runs(self):
        s = self.session()
        sc = s.goto(f"run/{RUN}")
        self.assertEqual(sc["trail"], ["runs", f"run/{RUN}"])
        self.assertEqual(s.press("Escape")["focus"], f"r:{RUN}")


class ShipTest(FactoryBase):
    def test_ship_lists_the_ready_and_shipped_tickets(self):
        sc = self.session().press("4")
        self.assertEqual(self.titles(sc), ["To ship, ask your agent", "Ready to ship · 1", "Shipped · 1"])
        self.assertEqual(self.texts(sc, "ready"), ["  #825 Filter runs · 1 of 1 · high risk · filter the runs list"])
        [shipped] = self.rows(sc, "shipped")
        self.assertEqual(text_of(shipped["cells"]), "#830 Old one · https://github.com/acme/repo/pull/12")
        self.assertEqual(shipped["link"], {"href": "https://github.com/acme/repo/pull/12"})

    def test_the_request_to_give_the_agent_follows_the_selection_and_runs_nothing(self):
        s = self.session()
        sc = s.press("4")
        [request] = self.rows(sc, "request")
        # the ship skill runs only when the person asks for it, so the request is its slash command
        self.assertEqual((text_of(request["cells"]), request["link"]),
                         ("/supersprint:ship #825", {"copy": "/supersprint:ship #825"}))
        s.press("j")
        sc = s.press("Enter")
        self.assertEqual(self.texts(sc, "ready")[0][:2], "● ")
        self.assertEqual(text_of(self.rows(sc, "request")[0]["cells"]), "/supersprint:ship #825")
        self.assertEqual({k["press"] for k in sc["keys"]} & {a.key for a in screens.ACTIONS}, set())
        self.assertEqual(self.cli.calls, [])


if __name__ == "__main__":
    unittest.main()
