"""Plan jobs: `supersprint.py plan`, `answer JOB`, and `draft` on a project with the file tracker,
with a fake planner and the detached child's spawn recorded instead of run.

    python3 -m unittest discover -s tests
"""

from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_stacking import Repo  # noqa: E402  (Repo has no tests: importing it does not run test_stacking twice)

import runner  # noqa: E402
import runmodel  # noqa: E402
import supersprint as al  # noqa: E402


def draft(title: str, **x) -> dict:
    return {"title": title, "why": f"Why {title}", "description": f"## Why\n{title}", "labels": [], "blockedBy": [],
            "replaces": None, **x}


class Planner:
    """A scripted planner: each call answers with the next of `answers`, and is recorded."""

    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    def __call__(self, *, tool, prompt, schema, cwd, mode, log_path, **_):
        self.calls.append({"tool": tool, "prompt": prompt, "schema": schema, "mode": mode, "label": Path(log_path).name.split(".")[0]})
        return {**self.answers.pop(0), "usage": {"inputTokens": 100, "outputTokens": 20, "costUsd": 0.25}}


DRAFTED = {"feasible": True, "question": None, "options": [], "summary": "Two steps.",
           "drafts": [draft("Archive old runs", labels=["runs"]), draft("Index archived runs", blockedBy=["draft-1", "1"])]}
ASKS = {"feasible": False, "question": "Migrate the old runs, or read both layouts?", "options": ["Migrate", "Read both"],
        "summary": "", "drafts": []}


class PlanJobTest(unittest.TestCase):
    setUp_ = Repo.setUp
    tearDown = Repo.tearDown
    cli = Repo.cli

    def setUp(self):
        self.setUp_()
        tickets = json.loads((self.state / "tickets.json").read_text())
        tickets.append({"id": 4, "name": "Old search", "status": "Backlog", "desc": "old", "labels": ["search"]})
        (self.state / "tickets.json").write_text(json.dumps(tickets))

    # --- helpers -----------------------------------------------------------------------------------

    def detached(self, *args):
        """A command whose detached child's spawn is recorded instead of run: (its output, the child's argv)."""
        real, spawned = al.subprocess.Popen, []

        def popen(cmd, *a, **kw):
            if "--job" not in cmd:
                return real(cmd, *a, **kw)
            spawned.append(cmd)
            self.assertTrue(kw.get("start_new_session"))
            return mock.Mock(pid=4321)

        with mock.patch.object(al.subprocess, "Popen", popen):
            out = json.loads(self.cli(*args))
        self.assertEqual(len(spawned), 1)
        return out, spawned[0]

    def child(self, job_id: str, planner: Planner) -> dict:
        """The detached child, run here: it takes the job over from its parent, as the real one does."""
        runner.Job(self.state / "runs" / job_id).update(pid=os.getpid())
        with mock.patch("adapters.run_agent", planner):
            self.cli("plan", "--job", job_id)
        return self.job(job_id)

    def job(self, job_id: str) -> dict:
        return runner.Job(self.state / "runs" / job_id).state()

    def planned(self, *answers) -> str:
        """A plan job run in the foreground to its end: its id."""
        with mock.patch("adapters.run_agent", Planner(*answers)):
            return json.loads(self.cli("plan", "--", "Make runs cheap"))["job"]

    def drafts(self, job_id: str) -> list[dict]:
        return json.loads((self.state / "runs" / job_id / "drafts.json").read_text())

    def tickets(self) -> dict[str, dict]:
        return {str(t["id"]): t for t in json.loads((self.state / "tickets.json").read_text())}

    def refused(self, *args) -> str:
        with self.assertRaises(SystemExit) as e:
            self.cli(*args)
        return str(e.exception.code)

    # --- plan ----------------------------------------------------------------------------------

    def test_detach_makes_a_plan_folder_and_its_child_drafts(self):
        out, argv = self.detached("plan", "--detach", "--", "-Make runs cheap to keep")
        self.assertTrue(out["job"].startswith("plan-"))
        self.assertEqual((argv[-3:], out["pid"]), (["plan", "--job", out["job"]], 4321))
        job = self.job(out["job"])
        self.assertEqual((job["kind"], job["phase"], job["pid"], job["brief"]), ("plan", "plan", 4321, "-Make runs cheap to keep"))
        self.assertFalse((self.state / "runs" / out["job"] / "run.json").exists())
        planner = Planner(DRAFTED)
        job = self.child(out["job"], planner)
        self.assertEqual((job["phase"], job["outcome"]), ("finished", "drafted"))
        self.assertEqual(job["usage"], {"tokens": 120, "costUsd": 0.25})
        [call] = planner.calls
        self.assertEqual((call["mode"], call["label"], call["schema"]), ("read", "plan", runner.SCHEMAS["drafts"]))
        self.assertIn("-Make runs cheap to keep", call["prompt"])
        self.assertIn("#4: Old search [search] (Backlog)", call["prompt"])
        self.assertIn("#1: One (Ready)", call["prompt"])
        self.assertTrue((self.state / "brief.md").is_file())
        self.assertEqual([(d["id"], d["title"], d["blockedBy"]) for d in self.drafts(out["job"])],
                         [("draft-1", "Archive old runs", []), ("draft-2", "Index archived runs", ["draft-1", "1"])])
        self.assertTrue((self.state / "runs" / out["job"] / "plan.json").is_file())

    def test_a_brief_is_short_text_and_one_plan_job_runs_at_a_time(self):
        self.assertIn("A brief is text", self.refused("plan", "--", "  "))
        self.assertIn("A brief is text", self.refused("plan", "--", "x" * (al.MAX_BRIEF + 1)))
        self.detached("plan", "--detach", "--", "First")
        with mock.patch.object(runner, "pid_alive", lambda pid: True):
            self.assertIn("still running", self.refused("plan", "--", "Second"))

    def test_a_question_waits_and_the_answer_starts_the_job_again(self):
        job_id = self.planned(ASKS)
        job = self.job(job_id)
        self.assertEqual((job["phase"], job["question"]),
                         ("waiting", {"text": ASKS["question"], "options": ["Migrate", "Read both"], "plan": "plan"}))
        self.assertIn("answer its question first", self.refused("plan", "--", "Another"))
        [entry] = [j for j in runmodel.jobs(self.state / "runs") if j["id"] == job_id]
        self.assertEqual((entry["state"], entry["question"]["answer"]), ("waiting", None))
        out, argv = self.detached("answer", job_id, "--", "-Read both")
        self.assertEqual((out["job"], out["answered"], argv[-3:]), (job_id, True, ["plan", "--job", job_id]))
        self.assertEqual(self.job(job_id)["phase"], "plan")  # claimed before the child starts: a second answer is refused
        self.assertIn("no question to answer", self.refused("answer", job_id, "--", "again"))
        [answer] = runner.read_answers(self.state / "runs" / job_id, "plan")
        self.assertEqual((answer["answer"], answer["plan"]), ("-Read both", "plan"))
        planner = Planner(DRAFTED)
        job = self.child(job_id, planner)
        self.assertEqual((job["phase"], job["question"]), ("finished", None))
        [call] = planner.calls
        self.assertEqual(call["label"], "plana1")
        self.assertIn("Answer: -Read both", call["prompt"])
        self.assertEqual(job["usage"], {"tokens": 240, "costUsd": 0.5})

    def test_a_replayed_plan_reads_its_cached_answer(self):
        job_id = self.planned(ASKS)
        runner.Job(self.state / "runs" / job_id).update(phase="plan")
        job = self.child(job_id, Planner())  # no answer left: the cached plan.json is read again
        self.assertEqual(job["phase"], "waiting")

    def test_answer_names_a_ticket_only_for_a_run(self):
        job_id = self.planned(ASKS)
        self.assertIn("has no tickets", self.refused("answer", job_id, "1", "--", "yes"))
        self.assertIn("Type an answer", self.refused("answer", job_id, "--", " "))
        self.assertIn("Name the ticket", self.refused("answer", "20990101-000000", "--", "yes"))

    def test_a_failed_planner_fails_the_job(self):
        def boom(**_):
            raise RuntimeError("the agent crashed")
        with mock.patch("adapters.run_agent", boom), self.assertRaises(SystemExit):
            self.cli("plan", "--", "Make runs cheap")
        [job] = runmodel.jobs(self.state / "runs")
        self.assertEqual((job["state"], job["error"]), ("failed", "RuntimeError: the agent crashed"))

    def test_drafts_are_capped_and_name_only_what_exists(self):
        many = [draft(f"Draft {i}") for i in range(1, 15)]
        many[0] = draft("A\nlong " + "t" * 300, labels=["x" * 80, "ok", "ok", 3], why="w" * 900, description="d" * 30000,
                        blockedBy=["draft-1", "draft-2", "draft-40", "77", "2", "#3"], replaces="4")
        many[1] = draft("Second", replaces="4")  # an earlier draft took #4
        many[2] = draft("Third", replaces="1")  # #1 is Ready, not in the Backlog
        many[3] = {"title": "  ", "why": "no title"}
        job_id = self.planned({**DRAFTED, "drafts": many})
        drafts = self.drafts(job_id)
        self.assertEqual(len(drafts), 11)  # 12 kept by the cap, less the one without a title
        first = drafts[0]
        self.assertEqual(len(first["title"]), al.MAX_TITLE)
        self.assertTrue(first["title"].startswith("A long tt"))
        self.assertEqual((len(first["why"]), len(first["description"])), (al.MAX_WHY, al.MAX_DESC))
        self.assertEqual(first["labels"], ["x" * al.MAX_LABEL, "ok"])
        self.assertEqual((first["blockedBy"], first["replaces"]), (["draft-2", "2", "3"], "4"))
        self.assertEqual([d["replaces"] for d in drafts[1:3]], [None, None])
        self.assertNotIn("draft-4", [d["id"] for d in drafts])
        self.assertEqual(drafts[-1]["id"], "draft-12")

    # --- draft -----------------------------------------------------------------------------------

    def test_accept_edit_and_drop_record_decisions(self):
        job_id = self.planned(DRAFTED)
        self.cli("draft", job_id, "draft-1", "accept")
        out = json.loads(self.cli("draft", job_id, "draft-2", "edit", "--title=-Index runs", "--label=runs", "--label=search"))
        self.assertEqual(out["status"], "edited")
        decisions = json.loads((self.state / "runs" / job_id / "decisions.json").read_text())
        self.assertEqual(decisions, {"draft-1": {"status": "accepted"},
                                     "draft-2": {"status": "edited", "title": "-Index runs",
                                                 "description": "## Why\nIndex archived runs", "labels": ["runs", "search"]}})
        self.cli("draft", job_id, "draft-2", "drop")
        self.cli("draft", job_id, "draft-2", "accept")  # back again, with its edits
        self.cli("draft", job_id, "draft-1", "edit", "--label=")
        [entry] = runmodel.jobs(self.state / "runs")
        self.assertEqual([(d["status"], d["title"], d["labels"]) for d in entry["drafts"]],
                         [("edited", "Archive old runs", []), ("edited", "-Index runs", ["runs", "search"])])

    def test_draft_is_refused_until_the_job_finished_and_for_an_unknown_draft(self):
        out, _ = self.detached("plan", "--detach", "--", "Make runs cheap")
        self.assertIn("no drafts to decide on yet", self.refused("draft", out["job"], "draft-1", "accept"))
        job_id = self.planned(DRAFTED)
        self.assertIn("no draft draft-9", self.refused("draft", job_id, "draft-9", "accept"))
        self.assertIn("accept|drop|edit", self.refused("draft", job_id, "draft-1", "approve"))
        self.assertIn("A title is one line", self.refused("draft", job_id, "draft-1", "edit", "--title=a\nb"))
        self.assertIn("No plan job", self.refused("draft", "../x", "draft-1", "accept"))

    def test_add_creates_in_order_maps_the_blockers_and_never_twice(self):
        job_id = self.planned({**DRAFTED, "drafts": [draft("Index", blockedBy=["draft-2", "1"]), draft("Archive"),
                                                     draft("Delete", blockedBy=["draft-2"])]})
        for d in ("draft-1", "draft-2"):
            self.cli("draft", job_id, d, "accept")
        self.cli("draft", job_id, "draft-3", "drop")
        out = json.loads(self.cli("draft", job_id, "--add"))
        self.assertEqual(out["added"], [{"draft": "draft-2", "id": "5", "ref": "#5"}, {"draft": "draft-1", "id": "6", "ref": "#6"}])
        t = self.tickets()
        self.assertEqual((t["5"]["name"], t["5"]["status"], t["6"]["blockers"]), ("Archive", "Backlog", ["5", "1"]))
        decisions = json.loads((self.state / "runs" / job_id / "decisions.json").read_text())
        self.assertEqual(decisions["draft-1"]["ticket"], {"id": "6", "ref": "#6"})
        self.assertIn("No accepted drafts", self.refused("draft", job_id, "--add"))
        self.assertIn("was added as #6", self.refused("draft", job_id, "draft-1", "drop"))
        # a draft accepted later waits for the ticket its blocker became
        self.cli("draft", job_id, "draft-3", "accept")
        out = json.loads(self.cli("draft", job_id, "--add"))
        self.assertEqual((out["added"], out["warnings"]), ([{"draft": "draft-3", "id": "7", "ref": "#7"}], []))
        self.assertEqual(self.tickets()["7"]["blockers"], ["5"])
        self.assertEqual(len(self.tickets()), 7)

    def test_a_blocker_left_out_is_warned_about(self):
        job_id = self.planned({**DRAFTED, "drafts": [draft("Archive"), draft("Index", blockedBy=["draft-1"])]})
        self.cli("draft", job_id, "draft-2", "accept")
        out = json.loads(self.cli("draft", job_id, "--add"))
        self.assertEqual(len(out["added"]), 1)
        self.assertIn("draft-2 waits for draft-1, which is not accepted", out["warnings"][0])
        self.assertEqual(self.tickets()["5"]["blockers"], [])

    def test_add_rewrites_a_backlog_ticket_in_place(self):
        job_id = self.planned({**DRAFTED, "drafts": [draft("Search runs by date", replaces="4", labels=["runs"], blockedBy=["1"])]})
        self.cli("draft", job_id, "draft-1", "accept")
        out = json.loads(self.cli("draft", job_id, "--add"))
        self.assertEqual((out["added"], out["rewritten"]), ([], [{"draft": "draft-1", "id": "4", "ref": "#4"}]))
        t = self.tickets()
        self.assertEqual(len(t), 4)
        self.assertEqual((t["4"]["name"], t["4"]["labels"], t["4"]["blockers"], t["4"]["status"]),
                         ("Search runs by date", ["runs"], ["1"], "Backlog"))

    def test_a_rewrite_of_a_ticket_that_left_the_backlog_adds_a_new_one(self):
        job_id = self.planned({**DRAFTED, "drafts": [draft("Search runs", replaces="4")]})
        self.cli("move", "4", "ready")
        self.cli("draft", job_id, "draft-1", "accept")
        out = json.loads(self.cli("draft", job_id, "--add"))
        self.assertEqual([x["id"] for x in out["added"]], ["5"])
        self.assertIn("left the Backlog", out["warnings"][0])

    def test_add_refuses_drafts_that_wait_for_each_other(self):
        job_id = self.planned({**DRAFTED, "drafts": [draft("A", blockedBy=["draft-2"]), draft("B", blockedBy=["draft-1"])]})
        for d in ("draft-1", "draft-2"):
            self.cli("draft", job_id, d, "accept")
        self.assertIn("wait for each other: draft-1, draft-2", self.refused("draft", job_id, "--add"))
        self.assertEqual(len(self.tickets()), 4)


if __name__ == "__main__":
    unittest.main()
