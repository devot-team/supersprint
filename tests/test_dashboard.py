"""The web dashboard's server, in process on a free port: refusals, the token, the page, the event
stream, keys, the board's stream and its actions (`/act`), and the one-server record `serve` reuses. The pages'
JavaScript has no browser test: the board page has a smoke test here, and both are checked by hand.

    python3 -m unittest discover -s tests
"""

from __future__ import annotations

import http.client
import io
import json
import os
import shutil
import signal
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.stdin = io.StringIO("")
import boardview  # noqa: E402
import dashboard  # noqa: E402
import runcase  # noqa: E402
import screens  # noqa: E402
import stacking  # noqa: E402
import supersprint as al  # noqa: E402
from runcase import board_case, fixture, ms  # noqa: E402
from test_boardview import inputs_of  # noqa: E402

TIMEOUT = 5


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        zone = runcase.pinned_utc()
        zone.__enter__()
        self.addCleanup(zone.__exit__, None, None, None)
        self.opened: list[str] = []
        patcher = mock.patch.object(dashboard, "open_browser", self.opened.append)
        patcher.start()
        self.addCleanup(patcher.stop)
        case = fixture()
        self.run_dir = runcase.materialize(case, self.tmp)
        self.state = self.run_dir.parent.parent
        self.now = ms(case["now"])
        self.calls: list[list[str]] = []
        cli = lambda argv: (self.calls.append(list(argv)), (0, "", ""))[1]  # noqa: E731 - records each CLI call
        factory = lambda: screens.Session(self.state, lambda: self.now, cli,  # noqa: E731
                                          screens.RunReader(self.state, alive=lambda pid: True, git=runcase.fake_git))
        self.inputs = inputs_of(board_case("mid-build"))  # the tracker's cards, notes and stack beside this run
        feed = screens.FactoryFeed(lambda: self.inputs, lambda: self.now, background=False)
        board = lambda: boardview.BoardSession(  # noqa: E731
            self.state, lambda: self.now, cli, screens.RunReader(self.state, alive=lambda pid: True, git=runcase.fake_git), feed)
        self.server = dashboard.make_server(self.state, 0, session_factory=factory, board_factory=board)
        self.rec = dashboard.write_record(self.server, self.tmp)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        self.addCleanup(self.thread.join, TIMEOUT)
        self.addCleanup(self.server.close)
        self.port = self.server.port
        self.host = f"127.0.0.1:{self.port}"
        self.cookie = f"supersprint-{self.port}={self.server.token}"

    def request(self, method: str, path: str, body: dict | bytes | None = None, headers: dict | None = None,
                cookie: bool = True) -> tuple[http.client.HTTPResponse, bytes, http.client.HTTPConnection]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=TIMEOUT)
        self.addCleanup(conn.close)
        h = {"Host": self.host}
        if cookie:
            h["Cookie"] = self.cookie
        if body is not None:
            h["Content-Type"] = "application/json"
            body = body if isinstance(body, bytes) else json.dumps(body).encode()
        h.update(headers or {})
        conn.request(method, path, body=body, headers=h)
        res = conn.getresponse()
        data = b"" if path.startswith("/events") and res.status == 200 else res.read()
        return res, data, conn

    def first_event(self, path: str = "/events") -> tuple[dict, http.client.HTTPResponse]:
        res, _, _ = self.request("GET", path)
        self.assertEqual(res.status, 200)
        self.assertEqual(res.getheader("Content-Type"), "text/event-stream; charset=utf-8")
        return self.next_event(res), res

    def next_event(self, res: http.client.HTTPResponse) -> dict:
        while True:
            line = res.fp.readline()
            self.assertTrue(line, "the stream ended before its next event")
            if line.startswith(b"data: "):
                return json.loads(line[6:])


class RefusalTest(Base):
    def test_without_the_token_everything_is_refused(self):
        for method, path, body in (("GET", "/", None), ("GET", "/dashboard.js", None), ("GET", "/events", None),
                                   ("GET", "/events?view=board", None), ("POST", "/key", {"tab": "x", "key": "j"}),
                                   ("POST", "/act", {"tab": "x", "action": "stop-run"})):
            res, _, _ = self.request(method, path, body, cookie=False)
            self.assertEqual(res.status, 403, (method, path))
            res, _, _ = self.request(method, path, body, cookie=False, headers={"Cookie": f"supersprint-{self.port}=wrong"})
            self.assertEqual(res.status, 403, (method, path, "wrong cookie"))
        res, _, _ = self.request("GET", "/?token=wrong", cookie=False)
        self.assertEqual(res.status, 403)

    def test_a_foreign_host_is_refused_even_with_the_token(self):
        for method, path, body in (("GET", "/", None), ("GET", f"/?token={self.server.token}", None), ("GET", "/events", None),
                                   ("POST", "/key", {"tab": "x", "key": "j"}), ("POST", "/act", {"tab": "x", "action": "stop-run"})):
            for host in (f"evil.example:{self.port}", "127.0.0.1:1", "localhost"):
                res, _, _ = self.request(method, path, body, headers={"Host": host})
                self.assertEqual(res.status, 403, (method, path, host))

    def test_posts_need_json_and_a_loopback_origin(self):
        event, res = self.first_event()
        res.close()
        res, _, _ = self.request("POST", "/key", b"key=j", headers={"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(res.status, 415)
        res, _, _ = self.request("POST", "/key", {"tab": event["tab"], "key": "j"}, headers={"Origin": "https://evil.example"})
        self.assertEqual(res.status, 403)
        res, _, _ = self.request("GET", "/key")
        self.assertEqual(res.status, 404)

    def test_act_needs_json_and_a_loopback_origin(self):
        event, res = self.first_event("/events?view=board")
        res.close()
        body = {"tab": event["tab"], "action": "stop-run"}
        res, _, _ = self.request("POST", "/act", json.dumps(body).encode(), headers={"Content-Type": "text/plain"})
        self.assertEqual(res.status, 415)
        res, _, _ = self.request("POST", "/act", b"{not json")
        self.assertEqual(res.status, 400)
        for origin in ("https://evil.example", "http://127.0.0.1:1", "null"):
            res, _, _ = self.request("POST", "/act", body, headers={"Origin": origin})
            self.assertEqual(res.status, 403, origin)
        res, _, _ = self.request("GET", "/act")
        self.assertEqual(res.status, 404)
        self.assertEqual(self.calls, [])


class PageTest(Base):
    def test_the_token_becomes_a_cookie_and_the_page_loads(self):
        res, _, _ = self.request("GET", f"/?token={self.server.token}", cookie=False)
        self.assertEqual(res.status, 303)
        self.assertEqual(res.getheader("Location"), "/")
        self.assertEqual(res.getheader("Set-Cookie"),
                         f"supersprint-{self.port}={self.server.token}; HttpOnly; SameSite=Strict; Path=/")
        for path, ctype, needle in (("/", "text/html", b"/board.js"), ("/board.css", "text/css", b"--accent"),
                                    ("/board.js", "text/javascript", b"EventSource"),
                                    ("/screens", "text/html", b"/dashboard.js"), ("/dashboard.css", "text/css", b"data-drop"),
                                    ("/dashboard.js", "text/javascript", b"EventSource")):
            res, body, _ = self.request("GET", path)
            self.assertEqual(res.status, 200, path)
            self.assertTrue(res.getheader("Content-Type").startswith(ctype), path)
            self.assertIn(needle, body)
            self.assertEqual(res.getheader("X-Content-Type-Options"), "nosniff")
            self.assertEqual(res.getheader("Content-Security-Policy"), "default-src 'self'; frame-ancestors 'none'")
        res, _, _ = self.request("GET", "/../runner.py")
        self.assertEqual(res.status, 404)

    def test_no_cors_header_in_any_answer(self):
        answers = [self.request("GET", "/", cookie=False)[0], self.request("GET", f"/?token={self.server.token}")[0],
                   self.request("GET", "/")[0], self.request("POST", "/key", {"tab": "x", "key": "j"})[0]]
        event, res = self.first_event()
        answers.append(res)
        event, res = self.first_event("/events?view=board")
        answers.append(res)
        answers.append(self.request("POST", "/act", {"tab": event["tab"], "action": "stop-run"})[0])
        answers.append(self.request("POST", "/act", {"tab": event["tab"], "action": "resume"})[0])
        for res in answers:
            self.assertFalse([h for h, _ in res.getheaders() if h.lower().startswith("access-control-")])


class EventsTest(Base):
    def test_the_first_event_is_the_screen_and_a_key_moves_the_focus(self):
        event, res = self.first_event()
        self.addCleanup(res.close)
        self.assertEqual(event["screen"]["title"], f"run {runcase.RUN_ID}")
        self.assertIsNone(event["screen"]["focus"])
        res2, body, _ = self.request("POST", "/key", {"tab": event["tab"], "key": "j"})
        self.assertEqual(res2.status, 200)
        answer = json.loads(body)
        self.assertEqual(answer["screen"]["focus"], "t:824")
        self.assertGreater(answer["seq"], event["seq"])
        answer = json.loads(self.request("POST", "/click", {"tab": event["tab"], "row": "t:826"})[1])
        self.assertEqual(answer["screen"]["location"], f"run/{runcase.RUN_ID}/ticket/826")  # a click opens

    def test_the_stream_pushes_the_next_screen_as_time_moves(self):
        with mock.patch.object(dashboard, "LIVE_EVERY", 0.05):
            event, res = self.first_event()
            self.addCleanup(res.close)
            head = lambda e: "".join(c["text"] for c in e["screen"]["header"][0])  # noqa: E731
            self.assertIn("· 7m28s ·", head(event))
            self.now += 1000
            later = self.next_event(res)
        self.assertGreater(later["seq"], event["seq"])
        self.assertIn("· 7m29s ·", head(later))
        # the stream stays open: closing the server must still return (see the cleanups)

    def test_a_reconnect_resumes_its_tab(self):
        event, res = self.first_event()
        self.request("POST", "/key", {"tab": event["tab"], "key": "k"})
        res.close()
        again, res = self.first_event(f"/events?tab={event['tab']}")
        self.addCleanup(res.close)
        self.assertEqual(again["tab"], event["tab"])
        self.assertEqual(again["screen"]["focus"], "t:827")

    def test_an_unknown_tab_is_refused(self):
        res, _, _ = self.request("POST", "/key", {"tab": "nope", "key": "j"})
        self.assertEqual(res.status, 404)


class PlaceTest(Base):
    """What is open lives in the page's address: a new tab opens where its address says, and back and
    forward go to a location."""

    TICKET = f"run/{runcase.RUN_ID}/ticket/824"

    def test_a_stream_opened_at_a_location_starts_there(self):
        event, res = self.first_event(f"/events?at={self.TICKET}/agent/review-spec")
        self.addCleanup(res.close)
        self.assertEqual(event["screen"]["location"], f"{self.TICKET}/agent/review-spec")
        self.assertEqual(event["screen"]["trail"], ["", self.TICKET, f"{self.TICKET}/agent/review-spec"])

    def test_go_moves_the_tab_and_enter_and_escape_open_and_go_back(self):
        event, res = self.first_event()
        self.addCleanup(res.close)
        answer = json.loads(self.request("POST", "/go", {"tab": event["tab"], "at": self.TICKET})[1])
        self.assertEqual(answer["screen"]["location"], self.TICKET)
        self.assertGreater(answer["seq"], event["seq"])
        answer = json.loads(self.request("POST", "/key", {"tab": event["tab"], "key": "Escape"})[1])
        self.assertEqual((answer["screen"]["location"], answer["screen"]["focus"]), ("", "t:824"))
        answer = json.loads(self.request("POST", "/key", {"tab": event["tab"], "key": "Enter"})[1])
        self.assertEqual(answer["screen"]["location"], self.TICKET)

    def test_a_location_that_names_nothing_shows_the_run(self):
        event, res = self.first_event("/events?at=../../etc")
        self.addCleanup(res.close)
        self.assertEqual(event["screen"]["location"], "")


class ActTest(Base):
    """Keys that act, and the filter, reach the tab's session; its CLI calls go to the command runner."""

    def post(self, tab: str, path: str, body: dict) -> dict:
        res, data, _ = self.request("POST", path, {"tab": tab, **body})
        self.assertEqual(res.status, 200)
        return json.loads(data)["screen"]

    def test_an_action_runs_on_its_second_press_only(self):
        event, res = self.first_event()
        self.addCleanup(res.close)
        sc = self.post(event["tab"], "/key", {"key": "x"})
        self.assertEqual((sc["notice"], self.calls), ("press x again to stop the run", []))
        sc = self.post(event["tab"], "/key", {"key": "x"})
        self.assertEqual(self.calls, [["stop", runcase.RUN_ID]])
        self.assertEqual(sc["notice"], "Stopping the run")

    def test_the_filter_has_its_own_post(self):
        event, res = self.first_event()
        self.addCleanup(res.close)
        self.assertTrue(self.post(event["tab"], "/key", {"key": "/"})["filtering"])
        sc = self.post(event["tab"], "/filter", {"text": "filter", "done": True})
        self.assertEqual((sc["filter"], sc["filtering"]), ("filter", False))
        self.assertEqual(next(x for x in sc["sections"] if x["key"] == "tickets")["title"], "Tickets · 1 of 4 matching “filter”")

    def test_the_cli_runner_calls_supersprint_with_the_projects_config(self):
        code, out, err = dashboard.cli_runner(self.state, self.tmp)(["show-config"])
        self.assertEqual(code, 0, err)
        got = json.loads(out)
        self.assertEqual((got["tracker"]["type"], Path(got["dir"]).resolve()), ("file", self.state.resolve()))
        code, out, err = dashboard.cli_runner(self.state, self.tmp)(["mark", "999", "ready"])
        self.assertNotEqual(code, 0)
        self.assertTrue(err.strip())


class TimeoutTest(Base):
    def test_a_run_may_take_long_enough_to_prepare_its_worktrees(self):
        """`run --detach` prepares the worktrees and runs the setup commands before it detaches."""
        seen = []
        done = mock.Mock(returncode=0, stdout="", stderr="")
        with mock.patch.object(dashboard.subprocess, "run", lambda cmd, **kw: (seen.append(kw["timeout"]), done)[1]):
            run = dashboard.cli_runner(self.state, self.tmp)
            run(["stop", "x"])
            run(["run", "900", "--detach"])
        self.assertEqual(seen, [dashboard.COMMAND_TIMEOUT, dashboard.RUN_TIMEOUT])
        self.assertGreaterEqual(dashboard.RUN_TIMEOUT, 600)


class FactoryTest(Base):
    """The Board, Runs and Ship read `supersprint.py factory` through the command runner, once for every
    tab of the server."""

    VIEW = {"board": [{"id": "900", "ref": "#900", "name": "Ready one", "column": "Ready", "reason": ""}],
            "runs": [], "ship": [], "at": 0, "errors": []}

    def test_every_tab_shares_one_read_of_the_factory(self):
        calls: list[list[str]] = []

        def cli(argv):
            calls.append(list(argv))
            return 0, json.dumps(self.VIEW), ""

        server = dashboard.make_server(self.state, 0, clock=lambda: self.now, run_command=cli)
        self.addCleanup(server.server_close)
        one, two = server.session_factory(), server.session_factory()
        one.press("1")
        one.reader.factory.wait(TIMEOUT)
        self.assertIs(one.reader.factory, two.reader.factory)
        self.assertEqual([s["title"] for s in two.press("1")["sections"]], ["Ready · 1"])
        self.assertEqual(calls, [["factory"]])

    def test_a_failed_factory_command_says_why(self):
        source = dashboard.factory_source(lambda argv: (1, "", "No tracker is configured.\n"))
        with self.assertRaisesRegex(RuntimeError, "No tracker is configured."):
            source()
        source = dashboard.factory_source(lambda argv: (0, "not json", ""))
        with self.assertRaisesRegex(RuntimeError, "did not answer JSON"):
            source()


class BoardTest(Base):
    """A tab opened with `?view=board`: the board on the stream, the drawer at its location, and `/act`."""

    def act(self, tab: str, code: int = 200, **body) -> dict:
        res, data, _ = self.request("POST", "/act", {"tab": tab, **body})
        self.assertEqual(res.status, code, data)
        return json.loads(data) if res.getheader("Content-Type", "").startswith("application/json") else {}

    def test_the_page_loads_and_acts_as_the_board_page_does(self):
        """A smoke test of the board page over the fixture board: it loads, it opens the board's stream,
        and its confirmed press is the POST to `/act` it sends."""
        page = self.request("GET", "/")[1].decode()
        script = self.request("GET", "/board.js")[1].decode()
        self.assertIn("/board.js", page)
        self.assertIn("/board.css", page)
        self.assertIn("<script", page)
        self.assertNotIn("style=", page)
        self.assertNotIn("onclick", page)
        self.assertEqual(self.request("GET", "/board.css")[0].status, 200)
        for needle in ("view=board", "'/act'", "'/go'"):
            self.assertIn(needle, script)
        self.assertNotIn("innerHTML", script)
        event, res = self.first_event("/events?view=board")
        self.addCleanup(res.close)
        self.assertTrue(any(a["id"] == "stop-run" and a["enabled"] for a in event["board"]["actions"]))
        answer = self.act(event["tab"], action="stop-run", tickets=[])
        self.assertEqual(self.calls, [["stop", runcase.RUN_ID]])
        self.assertEqual((answer["ok"], answer["notice"]), (True, {"text": "Stopping the run", "tone": "ok"}))

    def test_the_stream_carries_the_board(self):
        event, res = self.first_event("/events?view=board")
        self.addCleanup(res.close)
        self.assertEqual((event["board"]["shape"], event["drawer"], event["notice"], event["location"]), ("board-1", None, None, ""))
        self.assertIn("seq", event)
        self.assertNotIn("screen", event)
        self.assertEqual(event["board"]["glance"]["state"], "running")

    def test_the_stream_pushes_the_board_as_the_run_moves(self):
        with mock.patch.object(dashboard, "LIVE_EVERY", 0.05):
            event, res = self.first_event("/events?view=board")
            self.addCleanup(res.close)
            self.now += 60_000
            later = self.next_event(res)
        self.assertGreater(later["seq"], event["seq"])
        self.assertEqual(later["board"]["nowMs"], self.now)

    def test_a_stream_opened_at_a_ticket_opens_its_drawer_and_go_moves_it(self):
        event, res = self.first_event("/events?view=board&at=ticket/824")
        self.addCleanup(res.close)
        self.assertEqual((event["drawer"]["ticketId"], event["drawer"]["runId"], event["location"]), ("824", runcase.RUN_ID, "ticket/824"))
        self.assertEqual(event["drawer"]["detail"]["kind"], "ticket")
        res2, body, _ = self.request("POST", "/go", {"tab": event["tab"], "at": "ticket/900"})
        answer = json.loads(body)
        self.assertEqual(answer["drawer"], {"ticketId": "900", "runId": None, "detail": None})
        self.assertGreater(answer["seq"], event["seq"])
        answer = json.loads(self.request("POST", "/go", {"tab": event["tab"], "at": "../../etc"})[1])
        self.assertEqual((answer["drawer"], answer["location"]), (None, ""))

    def test_a_reconnect_keeps_its_board(self):
        event, res = self.first_event("/events?view=board&at=ticket/824")
        res.close()
        again, res = self.first_event(f"/events?tab={event['tab']}")
        self.addCleanup(res.close)
        self.assertEqual((again["tab"], again["board"]["shape"], again["location"]), (event["tab"], "board-1", "ticket/824"))

    def test_act_runs_an_action_the_board_offers(self):
        event, res = self.first_event("/events?view=board")
        self.addCleanup(res.close)
        answer = self.act(event["tab"], action="stop-run", tickets=[], input={})
        self.assertEqual(self.calls, [["stop", runcase.RUN_ID]])
        self.assertEqual((answer["ok"], answer["notice"]), (True, {"text": "Stopping the run", "tone": "ok"}))
        self.assertGreater(answer["seq"], event["seq"])
        self.assertEqual(answer["board"]["shape"], "board-1")
        self.act(event["tab"], action="stop-ticket", tickets=["824"])
        self.assertEqual(self.calls[-1], ["stop", runcase.RUN_ID, "--ticket", "824"])

    def test_act_ships_the_tickets_to_ship_as_a_job(self):
        event, res = self.first_event("/events?view=board")
        self.addCleanup(res.close)
        ship = next(a for a in event["board"]["actions"] if a["id"] == "ship")
        commands = self.inputs["stack"]["stacks"][0]["preview"]
        self.assertEqual((ship["enabled"], ship["confirm"]),
                         (True, "Ship #825? This builds their PR stacks, then runs the push and PR commands below; the "
                                "build fills in each commit and the remote tip it read.\n\nStack 1 on main: #825\n\n"
                                + "\n".join(commands)))
        self.act(event["tab"], 409, action="ship", tickets=[])  # without what its sheet showed, it does not run
        self.act(event["tab"], 400, action="ship", tickets=[], confirms=["not", "a", "fingerprint"])
        self.assertEqual(self.calls, [])
        answer = self.act(event["tab"], action="ship", tickets=[], confirms=ship["confirms"])
        self.assertEqual(self.calls, [["ship", "825", "--confirmed", stacking.digest(commands), "--detach"]])
        self.assertEqual((answer["ok"], answer["notice"]), (True, {"text": "Shipping", "tone": "ok"}))
        self.act(event["tab"], 404, action="publish", tickets=[])  # one confirmation: there is no second action
        self.assertEqual(len(self.calls), 1)

    def test_act_takes_a_new_tickets_fields_and_a_move(self):
        event, res = self.first_event("/events?view=board")
        self.addCleanup(res.close)
        tab = event["tab"]
        answer = self.act(tab, action="new-ticket", tickets=[],
                          input={"title": "Search runs", "description": "## Why\nFind one.", "labels": ["runs"]})
        self.assertEqual(self.calls, [["create", "--title=Search runs", "--desc=## Why\nFind one.", "--label=runs"]])
        self.assertTrue(answer["ok"])
        ready = next(t["id"] for t in event["board"]["tickets"] if t["column"] == "ready")
        self.act(tab, action="move-to-backlog", tickets=[ready])
        self.assertEqual(self.calls[-1], ["move", ready, "backlog"])
        for bad in ({"title": 5}, {"title": "x", "labels": [1]}, {"title": "x", "labels": "bug"}, {"": "x"},
                    {"x" * 201: "y"}, {f"f{i}": "x" for i in range(9)}, {"title": {"nested": "x"}},
                    {"title": "x", "labels": ["l"] * 51}):
            with self.subTest(input=bad):
                self.act(tab, 400, action="new-ticket", tickets=[], input=bad)
        self.act(tab, 400, action="new-ticket", tickets=[], input={"title": "x", "owner": "me"})  # a name it does not take
        self.assertEqual(len(self.calls), 2)

    def test_act_takes_a_draft_by_its_id(self):
        runcase.write_jobs(self.state / "runs", board_case("planning")["jobs"])  # a plan job beside the run, with drafts
        event, res = self.first_event("/events?view=board")
        self.addCleanup(res.close)
        tab = event["tab"]
        self.assertEqual([d["id"] for d in event["board"]["drafts"]], ["draft-1", "draft-2", "draft-3", "draft-4"])
        answer = self.act(tab, action="accept-draft", tickets=["draft-4"])
        self.assertEqual((answer["ok"], self.calls), (True, [["draft", "plan-20261027-084000", "draft-4", "accept"]]))
        self.act(tab, action="edit-draft", tickets=["draft-1"], input={"title": "Archive", "labels": []})
        self.assertEqual(self.calls[-1], ["draft", "plan-20261027-084000", "draft-1", "edit", "--title=Archive", "--desc=", "--label="])
        self.act(tab, 409, action="accept-draft", tickets=["draft-1"])  # accepted already
        self.act(tab, 409, action="accept-draft", tickets=["../../etc"])
        self.act(tab, 400, action="accept-draft", tickets=["x" * 201])
        self.assertEqual(len(self.calls), 2)

    def test_act_refuses_what_the_board_does_not_offer(self):
        event, res = self.first_event("/events?view=board")
        self.addCleanup(res.close)
        tab = event["tab"]
        self.assertEqual(self.act(tab, 404, action="rm")["ok"], False)
        self.assertEqual(self.act(tab, 409, action="resume")["notice"]["text"], "Only a stopped run can be resumed.")
        self.assertEqual(self.act(tab, 409, action="stop-ticket", tickets=["999"])["notice"]["text"], "999 is not on the board.")
        self.act(tab, 409, action="stop-ticket", tickets=["825"])  # settled: it can't be stopped
        self.act(tab, 409, action="start", tickets=["824"])  # running, not ready
        self.act(tab, 400, action="stop-run", input={"text": "yes"})
        self.act(tab, 400, action="stop-run", input={"answer": "yes"})  # only the answer takes text
        for bad in ({"answer": 5}, {"answer": "x" * 2001}, {"answer": "x", "more": "y"}, "yes", ["yes"]):
            with self.subTest(input=bad):
                self.act(tab, 400, action="answer", tickets=["824"], input=bad)
        self.act(tab, 409, action="answer", tickets=["824"], input={"answer": "yes"})  # it asked nothing
        for bad in ({}, {"action": 1}, {"action": "stop-run", "tickets": "824"}, {"action": "stop-run", "tickets": [824]},
                    {"action": "stop-run", "tickets": ["x" * 201]}, {"action": "stop-run", "tickets": ["900"] * 51}):
            with self.subTest(body=bad):
                self.act(tab, 400, **bad)
        self.assertEqual(self.calls, [])

    def test_a_board_tab_takes_no_keys_and_a_screen_tab_no_act(self):
        board, res = self.first_event("/events?view=board")
        self.addCleanup(res.close)
        screen, res2 = self.first_event()
        self.addCleanup(res2.close)
        for path, body in (("/key", {"key": "x"}), ("/click", {"row": "t:824"}), ("/filter", {"text": "x"})):
            self.assertEqual(self.request("POST", path, {"tab": board["tab"], **body})[0].status, 404, path)
        self.assertEqual(self.request("POST", "/act", {"tab": screen["tab"], "action": "stop-run"})[0].status, 404)
        self.assertEqual(self.request("POST", "/act", {"tab": "nope", "action": "stop-run"})[0].status, 404)
        self.assertEqual(self.calls, [])

    def test_every_board_tab_shares_one_read_of_the_inputs(self):
        calls: list[list[str]] = []

        def cli(argv):
            calls.append(list(argv))
            return 0, json.dumps(self.inputs), ""

        server = dashboard.make_server(self.state, 0, clock=lambda: self.now, run_command=cli)
        self.addCleanup(server.server_close)
        one = server.board_factory()
        one.inputs.wait(TIMEOUT)
        two = server.board_factory()
        self.assertIs(one.inputs, two.inputs)
        two.refresh()
        self.assertEqual(calls, [["board", "--inputs"]])
        self.assertIn("900", [t["id"] for t in two.payload()["board"]["tickets"]])

    def test_a_failed_inputs_command_says_why(self):
        source = dashboard.board_inputs_source(lambda argv: (1, "", "No tracker is configured.\n"))
        with self.assertRaisesRegex(RuntimeError, "No tracker is configured."):
            source()
        source = dashboard.board_inputs_source(lambda argv: (0, "[]", ""))
        with self.assertRaisesRegex(RuntimeError, "did not answer JSON: not an object"):
            source()


class RecordTest(Base):
    def config(self) -> str:
        return str(self.state / "config.json")

    def test_the_record_is_private_and_names_the_live_server(self):
        path = self.state / dashboard.RECORD
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        rec = json.loads(path.read_text())
        self.assertEqual((rec["port"], rec["token"], rec["pid"]), (self.port, self.server.token, os.getpid()))
        self.assertEqual(dashboard.live_record(self.state), rec)

    def test_a_second_serve_reuses_the_live_one(self):
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(dashboard, "serve", side_effect=AssertionError("started a server")):
            al.main(["--config", self.config(), "serve", "--no-open"])
        self.assertIn(self.server.url, out.getvalue())
        self.assertEqual(self.opened, [])
        with redirect_stdout(io.StringIO()):
            al.main(["--config", self.config(), "serve"])
        self.assertEqual(self.opened, [self.server.url])

    def test_detach_keeps_the_token_out_of_its_log(self):
        log = self.state / dashboard.LOG
        log.write_text("an older log\n")
        os.chmod(log, 0o644)  # left readable by others: tightened on the next start
        seen = {}

        real_popen = al.subprocess.Popen

        def fake_popen(cmd, stdout=None, **kw):
            if "serve" not in cmd:  # git and the like: the real thing
                return real_popen(cmd, stdout=stdout, **kw)
            seen["cmd"], seen["mode"] = cmd, os.fstat(stdout.fileno()).st_mode & 0o777
            return mock.Mock(pid=os.getpid())
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(dashboard, "live_record", return_value=None), \
                mock.patch.object(al.subprocess, "Popen", fake_popen), \
                mock.patch.object(dashboard, "wait_for_record", return_value=self.rec):
            al.main(["--config", self.config(), "serve", "--detach", "--no-open"])
        self.assertIn("--detached", seen["cmd"])
        self.assertEqual(seen["mode"], 0o600)
        self.assertEqual(log.stat().st_mode & 0o777, 0o600)
        self.assertIn(self.server.url, out.getvalue())  # the parent prints it, from the private record

    def test_a_background_run_reuses_the_live_dashboard(self):
        """A run started in the background names the dashboard already running, and opens no page."""
        p = al.require_project(self.config())
        with mock.patch.dict(os.environ, {"SUPERSPRINT_DASHBOARD": ""}), \
                mock.patch.object(al.subprocess, "Popen", side_effect=AssertionError("started a server")):
            got = al.autostart_dashboard(p)
        self.assertEqual(got, {"url": self.server.url, "pid": os.getpid(), "started": False})
        self.assertEqual(self.opened, [])

    def test_a_background_run_starts_the_dashboard_and_opens_it(self):
        p = al.require_project(self.config())
        seen = []
        real_popen = al.subprocess.Popen

        def fake_popen(cmd, **kw):
            if "serve" not in cmd:
                return real_popen(cmd, **kw)
            seen.append(cmd)
            return mock.Mock(pid=os.getpid())
        with mock.patch.dict(os.environ, {"SUPERSPRINT_DASHBOARD": ""}), \
                mock.patch.object(dashboard, "live_record", return_value=None), \
                mock.patch.object(al.subprocess, "Popen", fake_popen), \
                mock.patch.object(dashboard, "wait_for_record", return_value=self.rec):
            got = al.autostart_dashboard(p)
            p.config["dashboard"] = {"open": False}
            al.autostart_dashboard(p)
        self.assertEqual(got, {"url": self.server.url, "pid": os.getpid(), "started": True})
        self.assertEqual(len(seen), 2)
        self.assertIn("--detached", seen[0])
        self.assertEqual(self.opened, [self.server.url])  # `dashboard.open: false` keeps the second closed

    def test_autostart_can_be_turned_off(self):
        p = al.require_project(self.config())
        with mock.patch.object(al, "start_dashboard", side_effect=AssertionError("started a server")):
            with mock.patch.dict(os.environ, {"SUPERSPRINT_DASHBOARD": "off"}):
                self.assertIsNone(al.autostart_dashboard(p))
            with mock.patch.dict(os.environ, {"SUPERSPRINT_DASHBOARD": ""}):
                p.config["dashboard"] = {"autostart": False}
                self.assertIsNone(al.autostart_dashboard(p))

    def test_a_dashboard_that_fails_to_start_never_stops_the_run(self):
        p = al.require_project(self.config())
        with mock.patch.dict(os.environ, {"SUPERSPRINT_DASHBOARD": ""}), \
                mock.patch.object(al, "start_dashboard", side_effect=SystemExit("The dashboard did not start; see x")):
            self.assertEqual(al.autostart_dashboard(p), {"error": "The dashboard did not start; see x"})

    def test_a_detached_server_prints_no_token(self):
        other = dashboard.make_server(self.state, 0)
        out = io.StringIO()
        with mock.patch.object(dashboard, "bind", return_value=other), \
                mock.patch.object(dashboard, "write_record"), mock.patch.object(dashboard, "remove_record"):
            t = threading.Thread(target=dashboard.serve, args=(self.state, self.tmp), daemon=True,
                                 kwargs={"open_page": False, "out": out, "show_token": False})
            t.start()
            for _ in range(200):
                if "Ctrl+C" in out.getvalue() or "--stop" in out.getvalue():
                    break
                threading.Event().wait(0.01)
            other.close()
            t.join(TIMEOUT)
        self.assertIn(f"http://127.0.0.1:{other.port}/", out.getvalue())
        self.assertNotIn(other.token, out.getvalue())
        self.assertNotIn("token=", out.getvalue())

    def test_stop_ends_it(self):
        def fake_kill(pid, sig):
            self.assertEqual((pid, sig), (os.getpid(), signal.SIGTERM))
            threading.Thread(target=self.server.close, daemon=True).start()
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(dashboard, "kill", fake_kill):
            al.main(["--config", self.config(), "serve", "--stop"])
        self.assertIn(f"Stopped the dashboard at http://127.0.0.1:{self.port}/", out.getvalue())
        self.assertFalse((self.state / dashboard.RECORD).exists())
        out = io.StringIO()
        with redirect_stdout(out):
            al.main(["--config", self.config(), "serve", "--stop"])
        self.assertEqual(out.getvalue().strip(), "No dashboard running.")

    def test_a_stale_record_is_removed(self):
        rec = dict(self.rec, pid=2 ** 22 + 12345)  # no such process
        (self.state / dashboard.RECORD).write_text(json.dumps(rec))
        self.assertIsNone(dashboard.live_record(self.state))
        self.assertFalse((self.state / dashboard.RECORD).exists())

    def test_a_record_whose_port_is_someone_else_is_not_live(self):
        rec = dict(self.rec, token="not-this-servers")  # a live pid, a port that answers, another server
        (self.state / dashboard.RECORD).write_text(json.dumps(rec))
        self.assertIsNone(dashboard.live_record(self.state))
        self.assertFalse((self.state / dashboard.RECORD).exists())

    def test_closing_leaves_another_servers_record(self):
        (self.state / dashboard.RECORD).write_text(json.dumps(dict(self.rec, token="someone-else")))
        self.server.close()
        self.assertTrue((self.state / dashboard.RECORD).exists())

    def test_a_taken_usual_port_falls_back_and_an_asked_one_fails(self):
        with mock.patch.object(dashboard, "DEFAULT_PORT", self.port):
            other = dashboard.bind(self.state, None)
            self.addCleanup(other.server_close)
            self.assertNotEqual(other.port, self.port)
            with self.assertRaises(SystemExit) as e:
                dashboard.bind(self.state, self.port)
            self.assertIn(f"Port {self.port} is taken", str(e.exception))


if __name__ == "__main__":
    unittest.main()
