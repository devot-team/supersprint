"""Turn the ready tickets into pull request stacks for the ship skill.

`pr.stack` picks the shape:

    sprint  one stack per sprint: chains keep their order, independent tickets go on top, in the
            order they finished; the whole stack goes on top of the user's own open stack when a
            ticket builds on one of its branches
    chains  only tickets that build on another ticket are stacked; the rest target the trunk

`build` commits each staged ticket locally and rebases it in its own worktree (never by checking
a branch out elsewhere: each branch is checked out in its ticket's worktree). A ticket is one
commit: its handoff `commit:` and anything after it. More than one is squashed into one, only
after the user confirmed it (`--squash`). So a rebase stops at most once: a conflict goes to one
resolve agent, the checks run, and when an agent changed code, one read-only combine review
follows. A combine finding is shown, not a stop. A ticket that fails stops its stack there:

- the resolve agent could not resolve the conflicts: the rebase is aborted, the user rebases;
- its checks fail: the branch is left as it is, and the handoff says so (`checksFailed:`,
  `resolved:`), so that the next `build` checks it again; `belowWas:` (the tip of the ticket
  below before this build rebased it) also stays until the ticket is built;
- the combine review itself failed: the next `build` retries it.

Nothing is resumed: `build` runs from the start each time, and tickets that already sit on the
one below do not move.

Nothing here pushes. The commands for the push, the pull requests and `gh stack link` are
printed for the ship skill to run after the user approves them. They push the commits `build`
built, not whatever the branches are by then, and `verify` checks first that no branch moved.
"""

from __future__ import annotations

import hashlib
import json
import re
import shlex
import shutil
import subprocess
import time
from pathlib import Path
from typing import Callable

import runner

Adapter = Callable[..., dict]
Checker = Callable[[str, list[str]], list[dict]]


# --- git ---------------------------------------------------------------------

def git(wt: str | Path, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    import os
    return subprocess.run(["git", "-C", str(wt), *args], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                          env={**os.environ, **(env or {})})


def out(wt: str | Path, *args: str) -> str:
    r = git(wt, *args)
    return r.stdout.strip() if r.returncode == 0 else ""


def rev(wt: str | Path, ref: str) -> str:
    return out(wt, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}")


def is_ancestor(wt: str | Path, a: str, b: str) -> bool:
    return git(wt, "merge-base", "--is-ancestor", a, b).returncode == 0


def rebasing(wt: str | Path) -> bool:
    d = Path(out(wt, "rev-parse", "--absolute-git-dir"))
    return (d / "rebase-merge").exists() or (d / "rebase-apply").exists()


def worktree_stop(wt: str | Path) -> str:
    """Why a ticket's worktree cannot be built as it stands, or ''."""
    if not Path(wt).is_dir():
        return f"the worktree {wt} is gone"
    if rebasing(wt):
        return (f"a rebase is in progress in its worktree: finish it (`git -C {wt} rebase --continue`) "
                f"or abort it (`git -C {wt} rebase --abort`), then run ship again")
    status = git(wt, "status", "--porcelain", "--untracked-files=no").stdout  # not out(): its strip() eats the first " M"
    unstaged = [line for line in status.splitlines() if line[1:2] not in (" ", "")]
    if unstaged:
        return "it has unstaged changes made after the loop: " + ", ".join(line[3:] for line in unstaged)
    return ""


def unmerged(wt: str | Path) -> list[str]:
    return out(wt, "diff", "--name-only", "--diff-filter=U").splitlines()


NO_EDITOR = {"GIT_EDITOR": "true", "GIT_SEQUENCE_EDITOR": "true"}


def own_commits(wt: str | Path, t: dict, onto: str = "") -> list[str] | None:
    """A ticket's own commits, oldest first: its handoff `commit:` and every commit after it.
    When the developer rebased it by hand, that commit is gone: then they are the commits on top
    of `onto`, if it sits on it, else on top of the tip the ticket below had before this build
    rewrote it, else on top of the branch it does sit on, else on top of what its old commit sat
    on (`<commit>^`, when the ticket below was amended too). [] when it has none yet (staged
    only); None when unknown."""
    c = t.get("commit") or ""
    if not c:
        return []
    if rev(wt, c) and is_ancestor(wt, c, "HEAD"):
        return out(wt, "rev-list", "--reverse", "--first-parent", f"{c}^..HEAD").splitlines() or None
    # `belowWas`: its parent's tip before this build (`build`); `sitsOn`: the branch ship found under it (`sits_on`)
    for below in (onto, t.get("belowWas") or "", t.get("sitsOn") or "", f"{c}^"):
        commit = rev(wt, below) if below else ""
        if commit and is_ancestor(wt, commit, "HEAD"):
            return out(wt, "rev-list", "--reverse", "--first-parent", f"{commit}..HEAD").splitlines() or None
    return None


BRANCH_REFS = ("refs/heads", "refs/remotes/origin")


def sits_on(wt: str | Path, branches: list[str], trunk: str, noted: str = "", own: str = "") -> str:
    """The ref a ticket's branch really sits on, read from git: of `branches`, the one whose tip is
    in HEAD's history and closest to HEAD (`origin/<name>`, or the local `<name>`), else `trunk`.
    On a tie the earlier of `branches` wins.

    A handoff's `base:` (`noted`) is what the loop wrote; a developer may have rebased the ticket
    since, and an older loop wrote the trunk for a ticket that sat on another branch. So git wins,
    with one exception: a noted branch that is no longer in HEAD's history changed after the
    ticket was built on it (it was amended, or rebased itself). The ticket still belongs on it,
    unless it sits exactly on another branch's tip.

    A branch whose tip is already in the trunk is not a stack to build on. `own` is the ticket's
    first commit, when known: a branch that contains it is above the ticket, not below it."""
    own = own if own and rev(wt, own) and is_ancestor(wt, own, "HEAD") else ""
    below = set(out(wt, "for-each-ref", "--format=%(refname)", "--merged", "HEAD", "--no-merged", trunk,
                    *(("--no-contains", own) if own else ()), *BRANCH_REFS).splitlines())

    def refs(name: str) -> list[tuple[str, str]]:
        short = trunk_of(name)
        return [(f"refs/remotes/origin/{short}", f"origin/{short}"), (f"refs/heads/{short}", short)]

    noted = "" if trunk_of(noted) == trunk_of(trunk) else noted
    names = list(dict.fromkeys(([trunk_of(noted)] if noted else []) + [trunk_of(b) for b in branches]))
    found = [(full, shown) for name in names for full, shown in refs(name) if full in below]
    have = [(full, shown) for full, shown in refs(noted) if rev(wt, full)] if noted else []
    if have and not any(is_ancestor(wt, full, "HEAD") for full, _ in have):
        # The noted branch moved: only a branch whose tip the ticket sits on exactly replaces it.
        under = rev(wt, f"{own}^") if own else ""
        return next((shown for full, shown in found if under and rev(wt, full) == under), have[0][1])
    best, fewest = trunk, None
    for full, shown in found:
        n = int(out(wt, "rev-list", "--count", f"{full}..HEAD") or 0)
        if fewest is None or n < fewest:
            best, fewest = shown, n
    return best


def refs_inside(wt: str | Path, below: str, branch: str) -> list[str]:
    """Other branches whose tips lie above `below` and under HEAD, bottom to top: the commits up
    to them are theirs, not this branch's."""
    head = rev(wt, "HEAD")
    lines = out(wt, "for-each-ref", "--format=%(objectname) %(refname:short)", "--merged", "HEAD", "--no-merged", below,
                *BRANCH_REFS).splitlines()
    names = {name for sha, name in (line.split(" ", 1) for line in lines)
             if sha != head and name not in (branch, f"origin/{branch}", "origin", "origin/HEAD")}
    return sorted(names, key=lambda name: (-int(out(wt, "rev-list", "--count", f"{name}..HEAD") or 0), name))


# --- handoff notes -------------------------------------------------------------

def set_meta(path: Path, key: str, value: str) -> None:
    """Set one front-matter line of a handoff note."""
    text = path.read_text()
    line = f"{key}: {value}"
    if re.search(rf"^{re.escape(key)}:.*$", text, re.M):
        text = re.sub(rf"^{re.escape(key)}:.*$", lambda _: line, text, count=1, flags=re.M)
    else:
        text = text.replace("\n---", f"\n{line}\n---", 1)
    path.write_text(text)


def drop_meta(path: Path, key: str) -> None:
    path.write_text(re.sub(rf"^{key}:.*\n", "", path.read_text(), count=1, flags=re.M))


section = runner.section


# --- plan ----------------------------------------------------------------------

def trunk_of(base: str) -> str:
    return re.sub(r"^origin/", "", base)


def linearize(tickets: list[dict]) -> list[list[dict]]:
    """Trees of tickets (a ticket whose base is another's branch hangs under it), each flattened
    parent first, siblings in finish order; the trees in the order their roots finished."""
    tickets = sorted(tickets, key=lambda t: (t.get("updated", ""), t["id"]))
    by_branch = {t["branch"]: t for t in tickets}
    children: dict[str, list[dict]] = {}
    roots = []
    for t in tickets:
        parent = by_branch.get(t.get("base", ""))
        if parent and parent is not t:
            children.setdefault(parent["id"], []).append(t)
        else:
            roots.append(t)

    def walk(t: dict) -> list[dict]:
        return [t] + [x for c in children.get(t["id"], []) for x in walk(c)]

    return [walk(r) for r in roots]


def chain_of(prs: list[dict], pr: dict, trunk: str) -> list[dict]:
    """The open stack a PR is in, bottom to top: down its bases to the trunk, up to the newest
    PR that targets each branch."""
    by_head = {p["headRefName"]: p for p in prs}
    down, cur, seen = [], pr, set()
    while cur and cur["number"] not in seen:
        seen.add(cur["number"])
        down.append(cur)
        cur = by_head.get(cur["baseRefName"]) if cur["baseRefName"] != trunk else None
    chain = list(reversed(down))
    while True:
        above = sorted((p for p in prs if p["baseRefName"] == chain[-1]["headRefName"] and p["number"] not in seen),
                       key=lambda p: p["number"])
        if not above:
            return chain
        seen.add(above[-1]["number"])
        chain.append(above[-1])


def plan(tickets: list[dict], trunk: str, mode: str, prs: list[dict], me: str, link_ok: bool) -> list[dict]:
    """The stacks to build. Each: {anchor, link, tickets: [{..., parent}]}.

    `anchor` is what the bottom ticket sits on: the trunk, the top of the user's own open stack
    (`own`), or someone else's branch (`foreign`: kept as it is, never joined to their stack).
    `parent` is each ticket's PR base; `rebase` says whether its branch must move onto it."""
    by_head = {p["headRefName"]: p for p in prs}
    # A ticket that ships again has an open PR itself (it was run again for review feedback). That
    # PR is not part of the stack below it: counted in, the ticket would go on top of itself.
    shipping = {t["branch"] for t in tickets}
    below = [p for p in prs if p["headRefName"] not in shipping]
    groups: dict[str, dict] = {}
    for tree in linearize(tickets):
        root = tree[0]
        base = root.get("base") or trunk
        pr = by_head.get(base) if base != trunk else None
        if pr and (pr.get("author") or {}).get("login") == me and me:
            existing = chain_of(below, pr, trunk)
            key = f"own:{existing[0]['number']}"
            anchor = {"kind": "own", "branch": existing[-1]["headRefName"], "prs": [p["number"] for p in existing]}
        elif pr:
            key, anchor = f"foreign:{base}", {"kind": "foreign", "branch": base, "prs": []}
        else:
            # On the trunk, or on a branch whose PR is gone (merged): it goes onto the trunk.
            key, anchor = "trunk", {"kind": "trunk", "branch": trunk, "prs": []}
        g = groups.setdefault(key, {"anchor": anchor, "trees": []})
        g["trees"].append(tree)

    if mode == "sprint":
        # One stack: everything on the trunk joins the first own stack a ticket builds on, if any.
        own = next((k for k in groups if k.startswith("own:")), None)
        if own and "trunk" in groups:
            groups[own]["trees"] = groups.pop("trunk")["trees"] + groups[own]["trees"]
            groups[own]["trees"].sort(key=lambda tr: (tr[0].get("updated", ""), tr[0]["id"]))

    stacks = []
    for key, g in groups.items():
        anchor = g["anchor"]
        line = mode == "sprint" and anchor["kind"] != "foreign"
        out_tickets = []
        if line:
            parent = anchor["branch"]
            for tree in g["trees"]:
                for t in tree:
                    out_tickets.append({**t, "parent": parent, "rebase": True})
                    parent = t["branch"]
        else:
            for tree in g["trees"]:
                for t in tree:
                    out_tickets.append({**t, "parent": t.get("base") or trunk, "rebase": False})
        stacks.append({"anchor": anchor, "link": line and link_ok and len(anchor["prs"]) + len(out_tickets) > 1,
                       "tickets": out_tickets})
    return stacks


# --- build ---------------------------------------------------------------------

def onto_ref(wt: str, parent: str, trunk: str, anchor: dict) -> str:
    """The commit a ticket goes onto: another ticket's local branch, else the remote branch."""
    if (parent == anchor["branch"] and anchor["kind"] != "foreign") or parent == trunk:
        return f"origin/{parent}"
    return parent if rev(wt, f"refs/heads/{parent}") else f"origin/{parent}"


def onto_for(t: dict, trunk: str, anchor: dict) -> str:
    """The ref ticket `t` of a planned stack goes onto (plan and build must agree on it)."""
    wt, parent = t["worktree"], t["parent"]
    if anchor["kind"] != "foreign":
        return onto_ref(wt, parent, trunk, anchor)
    return parent if rev(wt, f"refs/heads/{parent}") else f"origin/{parent}"


def unpushed(wt: str | Path, branch: str) -> int:
    """How many commits the local `branch` has that `origin/<branch>` lacks. 0 when either is missing."""
    if not rev(wt, f"refs/heads/{branch}") or not rev(wt, f"refs/remotes/origin/{branch}"):
        return 0
    return int(out(wt, "rev-list", "--count", f"refs/remotes/origin/{branch}..refs/heads/{branch}") or 0)


RESOLVE_SCHEMA = runner.SCHEMAS["build"]
COMBINE_SCHEMA = runner.SCHEMAS["findings"]


def resolve_prompt(state_dir: Path, cfg: dict, brief: str, ref: Callable[[str], str], t: dict, onto: str, below: str,
                   problem: str) -> str:
    """The resolve agent's prompt: ticket `t` (a handoff note) is moving onto `onto`, the branch of
    ticket `below`, and `problem` stops it."""
    note = Path(t["path"]).read_text() if t.get("path") and Path(t["path"]).is_file() else ""
    below_note = ""
    if below and (state_dir / "handoffs" / f"{below}.md").is_file():
        below_note = section((state_dir / "handoffs" / f"{below}.md").read_text(), "Summary")
    return runner.render("resolve", ref=ref(t["id"]), name=t.get("title") or t.get("name", ""), worktree=t["worktree"],
                         branch=t["branch"], onto=onto, problem=problem, summary=section(note, "Summary") or "(no summary)",
                         below=f"The ticket below it, {ref(below)}, did this:\n\n{below_note}" if below_note else "",
                         checksLine=runner.checks_line(cfg.get("checks") or []), briefPath=brief)


def conflict_problem(files: list[str]) -> str:
    return ("The rebase stopped with conflicts in: " + ", ".join(f"`{f}`" for f in files)
            + ". Resolve every conflict so that both changes work, then `git add` the files.")


def checks_problem(failing: list[dict]) -> str:
    return ("After the rebase, these checks fail:\n\n" + "\n".join(
        f"- `{c['cmd']}`" + (f"\n\n```\n{c['tail'][-1200:]}\n```" if c.get("tail") else "") for c in failing)
        + "\n\nFix the code so that this change works on top of the code below it, then `git add -A`.")


def has_markers(wt: str | Path, files: list[str]) -> list[str]:
    return [f for f in files if Path(wt, f).is_file()
            and re.search(r"^(<{7}|>{7})( |$)", Path(wt, f).read_text(errors="ignore"), re.M)]


class Builder:
    def __init__(self, project: dict, cfg: dict, state_dir: Path, run_dir: Path, adapter: Adapter | None,
                 checker: Checker = runner.run_checks, ref: Callable[[str], str] = lambda i: f"#{i}", squash: bool = False):
        self.project, self.cfg, self.dir, self.run_dir = project, cfg, state_dir, run_dir
        self.adapter, self.checker, self.ref, self.squash = adapter, checker, ref, squash
        self.trunk = trunk_of(cfg["base"])

    # one agent call in the ticket's worktree: the resolve agent writes, the combine review only reads
    def agent(self, t: dict, label: str, prompt: str, review: bool = False) -> dict | None:
        if self.adapter is None:
            return None
        self.run_dir.mkdir(parents=True, exist_ok=True)
        agents = self.cfg.get("agents") or {}
        tool = agents.get("review" if review else "fix") or agents.get("default") or "claude"
        (self.run_dir / f"{t['id']}.{label}.prompt.md").write_text(prompt)
        try:
            result = self.adapter(tool=tool, prompt=prompt, schema=COMBINE_SCHEMA if review else RESOLVE_SCHEMA,
                                  cwd=Path(t["worktree"]), mode="check" if review else "write",
                                  model=(self.cfg.get("agentModels") or {}).get(tool),
                                  extra_args=(self.cfg.get("agentArgs") or {}).get(tool),
                                  timeout=int(self.cfg.get("agentTimeoutMinutes") or 30) * 60,
                                  log_path=self.run_dir / f"{t['id']}.{label}.log")
        except Exception as e:  # noqa: BLE001 - a failed agent stops this ticket, not the ship
            (self.run_dir / f"{t['id']}.{label}.error.txt").write_text(str(e))
            return None
        (self.run_dir / f"{t['id']}.{label}.json").write_text(json.dumps(result, indent=2))
        return result

    def resolve_prompt(self, t: dict, onto: str, below: str, problem: str) -> str:
        return resolve_prompt(self.dir, self.cfg, self.project.get("briefPath", ""), self.ref, t, onto, below, problem)

    def message(self, t: dict) -> str:
        body = Path(t["path"]).read_text() if t.get("path") and Path(t["path"]).is_file() else ""
        return section(body, "Commit message") or t.get("title") or f"ticket {t['id']}"

    def note(self, t: dict, key: str, value: str | None) -> None:
        """Set (or, with None, drop) one front-matter line of the ticket's handoff note."""
        if t.get("path") and Path(t["path"]).is_file():
            if value is None:
                drop_meta(Path(t["path"]), key)
            else:
                set_meta(Path(t["path"]), key, value)

    def risk(self, t: dict, onto: str) -> None:
        """Set the ticket's risk from what it changes on top of `onto`. The loop matched the
        sensitive paths against its diff from the base it had then; the ticket may sit on another
        branch now, and that branch's files are not this ticket's risk."""
        changed = out(t["worktree"], "diff", "--name-only", f"{onto}...HEAD").splitlines()
        hits = ", ".join(runner.sensitive_matches(changed, self.cfg.get("sensitivePaths") or []))
        risk = "high" if hits else "normal"
        if (t.get("risk") or "normal", t.get("sensitive") or "") == (risk, hits):
            return
        t["risk"] = risk
        self.note(t, "risk", risk)
        self.note(t, "sensitive", hits or None)
        if hits:
            t["sensitive"] = hits
        else:
            t.pop("sensitive", None)

    def remembered_findings(self, t: dict, head: str) -> list[dict]:
        """Combine findings saved for this commit. A different commit clears them: the user amended."""
        raw = t.get("combineFindings") or ""
        if not raw:
            return []
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            data = None
        if not isinstance(data, dict) or data.get("commit") != head:
            self.note(t, "combineFindings", None)
            return []
        return [f for f in data.get("findings") or [] if isinstance(f, dict)]

    def remember_findings(self, t: dict, findings: list[dict]) -> None:
        """Keep the combine findings with the commit they describe, so a later build can show them."""
        if not findings:
            self.note(t, "combineFindings", None)
            return
        head = out(t["worktree"], "rev-parse", "HEAD")
        self.note(t, "combineFindings", json.dumps({"commit": head, "findings": findings}, separators=(",", ":")))

    def commit_staged(self, t: dict) -> str:
        """Commit what is staged: a new commit when the ticket has none yet (the loop left it
        staged), else into its one commit (a fix the developer staged). '' when done."""
        wt = t["worktree"]
        if git(wt, "diff", "--cached", "--quiet").returncode == 0:
            return ""
        args = ("commit", "-q", "--amend", "--no-edit") if t.get("commit") else ("commit", "-q", "-m", self.message(t))
        r = git(wt, *args)
        if r.returncode:
            return (r.stderr or r.stdout).strip()[-500:] or f"git commit exited {r.returncode}"
        t["commit"] = out(wt, "rev-parse", "HEAD")
        self.note(t, "commit", t["commit"])
        return ""

    def squash_into_one(self, t: dict, own: list[str]) -> str:
        """Squash the ticket's commits into one, named after the handoff commit message; the other
        commits' subjects go in its body. '' when done."""
        wt = t["worktree"]
        title = self.message(t)
        others = [s for s in (out(wt, "log", "-1", "--format=%s", c) for c in own) if s and s != title.splitlines()[0]]
        message = title + ("\n\nAlso:\n" + "\n".join(f"- {s}" for s in others) if others else "")
        git(wt, "reset", "-q", "--soft", f"{own[0]}^")
        r = git(wt, "commit", "-q", "-m", message)
        if r.returncode:
            git(wt, "reset", "-q", "--soft", own[-1])  # back to where it was
            return (r.stderr or r.stdout).strip()[-500:] or f"git commit exited {r.returncode}"
        t["commit"] = out(wt, "rev-parse", "HEAD")
        self.note(t, "commit", t["commit"])
        return ""

    def combine_review(self, t: dict, onto: str, below: str, what: str, diff: str) -> list[dict] | None:
        """The one read-only review of a combine: did it drop or twist either ticket's behaviour?
        The problems found, or None when the reviewer failed."""
        note = Path(t["path"]).read_text() if t.get("path") and Path(t["path"]).is_file() else ""
        below_note = ""
        if below and (self.dir / "handoffs" / f"{below}.md").is_file():
            below_note = section((self.dir / "handoffs" / f"{below}.md").read_text(), "Summary")
        prompt = runner.render("combine", ref=self.ref(t["id"]), name=t.get("title") or t.get("name", ""),
                               worktree=t["worktree"], onto=onto, what=what, summary=section(note, "Summary") or "(no summary)",
                               below=(f"The ticket below it, {self.ref(below)}, did this:\n\n{below_note}" if below_note
                                      else f"The ticket below it is `{onto}`."),
                               diff=diff[-20000:] or "(no diff)")
        result = self.agent(t, "ship-combine", prompt, review=True)
        if result is None:
            return None
        return [f for f in result.get("findings") or [] if f.get("severity") != "minor"]

    def prepare(self, t: dict, onto: str) -> tuple[list[str], str]:
        """Commit what is staged and make the ticket one commit. (its commits, '') or ([], why it stops)."""
        wt = t["worktree"]
        stop = worktree_stop(wt)
        if stop:
            return [], stop
        own = own_commits(wt, t, onto)
        if own is None:
            was = t.get("belowWas") or ""
            where = (f"sits neither on {onto} nor on {was[:12]}, where {onto} was before this ship rebuilt it"
                     if was and was != rev(wt, onto) else f"does not sit on {onto}")
            return [], (f"its handoff commit {t.get('commit', '')[:12]} is no longer on its branch, and the branch {where}, "
                        f"so its own commits are unknown. Rebase it onto {onto} by hand and run ship again.")
        if own and own[0] != t.get("commit"):  # rebased by hand: its first own commit is the new handoff commit
            theirs = refs_inside(wt, f"{own[0]}^", t["branch"])
            if theirs:  # not its own commits: squashing or moving them would rewrite another branch's work
                names = ", ".join(f"`{b}`" for b in dict.fromkeys(trunk_of(x) for x in theirs))
                return [], (f"it was rebased by hand, and the {len(own)} commits under its tip include the branch {names}: "
                            f"it sits on that branch, not on {onto}. Ship does not squash or move another branch's "
                            "commits. Open that branch's pull request or ship its ticket first, or move this ticket: "
                            f"`git -C {wt} rebase --onto {onto} {theirs[-1]}`. Then run ship again.")
            t["commit"] = own[0]
            t["handRebased"] = True  # its checks run again
            self.note(t, "commit", own[0])
        error = self.commit_staged(t)
        if error:
            return [], f"the commit failed: {error}"
        own = own_commits(wt, t, onto) or []
        if not own:
            return [], "it has no commit and nothing staged: there is nothing to ship"
        if len(own) > 1:
            if not self.squash:
                return [], (f"it has {len(own)} commits; ship squashes them into one, named after its handoff commit "
                            "message, only after you confirm it")
            error = self.squash_into_one(t, own)
            if error:
                return [], f"the squash failed: {error}"
            own = [t["commit"]]
        return own, ""

    def ticket(self, t: dict, onto: str, below: str) -> dict:
        """Build one ticket: one commit, rebase, at most one resolve agent, checks, combine review.

        A combine finding is shown with the ticket, not a stop."""
        wt = t["worktree"]
        res = {"rebased": False, "resolved": [], "checks": [], "findings": []}
        stop = lambda reason, **more: {**res, **more, "status": "stopped", "reason": reason}  # noqa: E731
        before = out(wt, "rev-parse", "HEAD") if Path(wt).is_dir() else ""
        undo = f" To go back to before this ship: `git -C {wt} reset --hard {before[:12]}` (it is in `git -C {wt} reflog`)."
        own, why = self.prepare(t, onto)
        if why:
            return stop(why)
        onto_commit = rev(wt, onto)
        if not onto_commit:
            return stop(f"{onto} does not exist; fetch it or build the ticket below first")
        fork = out(wt, "rev-parse", f"{own[0]}^")

        diff = ""
        if not is_ancestor(wt, onto_commit, "HEAD"):
            git(wt, "rebase", "--onto", onto_commit, fork, env=NO_EDITOR)
            res["rebased"] = True
            if rebasing(wt):  # one commit, so it stops at most once
                files = unmerged(wt)
                answer = self.agent(t, "ship-resolve", self.resolve_prompt(t, onto, below, conflict_problem(files)))
                left = unmerged(wt) or has_markers(wt, files)
                if not answer or answer.get("stuck") or left:
                    why = ((answer or {}).get("stuck") or ("still conflicted: " + ", ".join(left) if left else "the resolve agent failed"))
                    git(wt, "rebase", "--abort")
                    return stop(f"could not resolve the conflicts with {onto} ({why}). The rebase was aborted. Rebase it by "
                                f"hand: `git -C {wt} rebase --onto {onto} HEAD^`, resolve the conflicts, `git add` them, "
                                "`git rebase --continue`, then run ship again.", conflicts=files)
                diff = out(wt, "diff", "--cached", onto_commit, "--", *files)
                git(wt, "rebase", "--continue", env=NO_EDITOR)
                if rebasing(wt):
                    git(wt, "rebase", "--abort")
                    return stop("the rebase still stops after the conflicts were resolved; it was aborted." + undo, conflicts=files)
                res["resolved"].append(f"resolved the conflicts in {', '.join(files)} with {onto}")
            t["commit"] = out(wt, "rev-parse", "HEAD")
            self.note(t, "commit", t["commit"])
            self.note(t, "base", trunk_of(onto))

        # A ticket that an agent changed earlier (in the sprint, or in a ship that stopped) is checked again.
        if t.get("resolved") and not res["resolved"]:
            res["resolved"].append(t["resolved"])
        if not (res["rebased"] or res["resolved"] or t.get("checksFailed") or t.get("handRebased")):
            res["findings"] = self.remembered_findings(t, out(wt, "rev-parse", "HEAD"))
            return {**res, "status": "built"}

        checks = self.checker(wt, self.cfg.get("checks") or [])
        res["checks"] = checks
        failing = [c for c in checks if not c["ok"]]
        if res["resolved"]:
            self.note(t, "resolved", " and ".join(res["resolved"]))
        if failing:
            self.note(t, "checksFailed", f"on top of {onto}")
            return stop(f"its checks fail on top of {onto}: " + ", ".join(c["cmd"] for c in failing)
                        + ". The branch is left as it is. Fix it in its worktree, `git add` the fix, and run ship again." + undo)
        self.note(t, "checksFailed", None)

        if res["resolved"]:  # an agent changed code: one read-only review of the combine
            findings = self.combine_review(t, onto, below, " and ".join(res["resolved"]),
                                           diff or out(wt, "diff", onto_commit, "HEAD"))
            if findings is None:
                return stop("the combine review failed; run ship again to retry it." + undo)
            res["findings"] = findings
            self.remember_findings(t, findings)
            self.note(t, "resolved", None)  # reviewed: a later build shows the saved findings, it does not review again
        return {**res, "status": "built"}

    def build(self, stacks: list[dict]) -> list[dict]:
        for s in stacks:
            stopped = None
            prev = ""
            mine = {self.trunk} | {t["branch"] for t in s["tickets"]}
            was = {t["branch"]: rev(t["worktree"], "HEAD") for t in s["tickets"] if Path(t["worktree"]).is_dir()}
            for t in s["tickets"]:  # before anything is rebased: a build that stops early must not lose it
                if not t.get("belowWas") and was.get(t["parent"]):
                    t["belowWas"] = was[t["parent"]]
                    self.note(t, "belowWas", t["belowWas"])
            for t in s["tickets"]:
                if stopped:
                    t.update(status="waiting", reason=f"waits for {self.ref(stopped)}")
                    continue
                wt = t["worktree"]
                t["belowWas"] = t.get("belowWas") or ""
                onto = onto_for(t, self.trunk, s["anchor"])
                ahead = 0 if t["parent"] in mine else unpushed(wt, t["parent"])
                if ahead:
                    r = {"status": "stopped", "reason": (
                        f"it builds on `{t['parent']}`, and `{t['parent']}` has {ahead} local commit(s) that are not on "
                        "origin. Its pull request can only build on what GitHub has, and ship pushes only the tickets it "
                        f"ships. Push that branch first: `git -C {wt} push --force-with-lease origin {t['parent']}`. If "
                        f"origin is the newer one, bring the local branch up to date instead. Then run ship again.")}
                elif t["rebase"]:
                    r = self.ticket(t, onto, prev)
                elif why := worktree_stop(wt):
                    r = {"status": "stopped", "reason": why}
                else:
                    error = self.commit_staged(t)
                    r = {"status": "stopped", "reason": f"the commit failed: {error}"} if error else {"status": "built"}
                t.update(r)
                if r["status"] == "built":
                    self.note(t, "belowWas", None)  # the parent's old tip is only needed until this ticket sits on the new one
                if r["status"] == "built" and Path(wt).is_dir():
                    self.risk(t, onto)
                t["commit"] = out(wt, "rev-parse", "HEAD") if Path(wt).is_dir() else ""
                t["stat"] = out(wt, "diff", "--stat", onto, "HEAD") if Path(wt).is_dir() else ""
                t["remoteCommit"] = rev(wt, f"refs/remotes/origin/{t['branch']}")  # the push's lease
                if r["status"] != "built":
                    stopped = t["id"]
                prev = t["id"]
            s["stoppedAt"] = stopped
        return stacks


# --- the commands for the ship skill ----------------------------------------------

BUILT_COMMIT = "<built commit>"  # what a plan's commands show for the commit its build makes
LEASE_AT_BUILD = "<origin's tip at build>"  # and for the remote branch the build reads: the push's lease


def commands(stacks: list[dict], repo: str, root: str, state_dir: Path, prs: list[dict], draft: bool,
             preview: bool = False) -> None:
    """Add the publish commands to each stack that has no stopped ticket: `commands`, the exact
    strings, and `publish`, the same ones in the same order, each with the ticket it is for and its
    kind (push, upstream, pr-edit, pr-create or link). A ticket whose pull request is open gets its
    `prUrl`.

    A stopped ticket publishes nothing in its stack, including the tickets built below it.

    With `preview` (a plan, before any build), each stack gets `preview` instead: the same commands
    for every ticket in it as if it built, with `BUILT_COMMIT` and `LEASE_AT_BUILD` where the build
    fills in the commit and the lease. They are for reading; only a build's `commands` run."""
    by_head = {p["headRefName"]: p for p in prs}
    for s in stacks:
        if s.get("stoppedAt"):
            s["commands"], s["publish"] = [], []
            continue
        steps, as_shown = [], {}  # a build's pushes as its plan shows them, by their place in `steps`
        built = list(s["tickets"]) if preview else [t for t in s["tickets"] if t.get("status") == "built"]
        for t in built:
            q, wt, branch = shlex.quote, shlex.quote(t["worktree"]), t["branch"]
            # Exactly the built commit, and only over the remote branch seen at build time (none: it must not exist).
            # `-u` sets no upstream for a commit as the source, so `branch --set-upstream-to` does.
            shown = (f"git -C {wt} push --force-with-lease={q(f'refs/heads/{branch}:')}{LEASE_AT_BUILD} origin "
                     f"{BUILT_COMMIT}{q(':refs/heads/' + branch)}")
            if preview:
                steps.append((t["id"], "push", shown))
            else:
                lease, source = q(f"refs/heads/{branch}:" + (t.get("remoteCommit") or "")), q(t["commit"] + ":refs/heads/" + branch)
                steps.append((t["id"], "push", f"git -C {wt} push --force-with-lease={lease} origin {source}"))
                as_shown[len(steps) - 1] = shown
            steps.append((t["id"], "upstream", f"git -C {wt} branch --set-upstream-to={q('origin/' + branch)} {q(branch)}"))
            pr = by_head.get(t["branch"])
            if pr:
                if pr.get("url") and not preview:
                    t["prUrl"] = pr["url"]
                steps.append((t["id"], "pr-edit", f"gh pr edit {pr['number']} -R {q(repo)} --base {q(t['parent'])}"))
            else:
                body = Path(t.get("path") or "").read_text() if t.get("path") else ""
                title = section(body, "PR title") or t.get("title") or t["branch"]
                steps.append((t["id"], "pr-create",
                              f"gh pr create -R {q(repo)} --head {q(t['branch'])} --base {q(t['parent'])} --title {q(title)} "
                              f"--body-file {q(str(state_dir / 'plans' / (t['id'] + '.pr.md')))}" + (" --draft" if draft else "")))
        if s["link"] and len(s["anchor"]["prs"]) + len(built) > 1 and built:
            steps.append(("", "link", f"cd {shlex.quote(root)} && gh stack link " + " ".join(
                [str(n) for n in s["anchor"]["prs"]] + [shlex.quote(t["branch"]) for t in built])))
        if preview:
            s["preview"] = [cmd for _, _, cmd in steps]
            continue
        s["commands"] = [cmd for _, _, cmd in steps]
        # The same commands as a plan shows them, with the placeholders put back: what `unconfirmed` checks.
        s["preview"] = [as_shown.get(i, cmd) for i, (_, _, cmd) in enumerate(steps)]
        s["publish"] = [{"id": tid, "kind": kind, "cmd": cmd} for tid, kind, cmd in steps]


def digest(lines: list[str] | tuple[str, ...]) -> str:
    """A short fingerprint of some lines: a stack's commands as its plan shows them (`preview`), or
    all that a ship's confirmation showed. How a ship publishes only what the person confirmed."""
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()[:16]


def unconfirmed(stacks: list[dict], confirmed: list[str]) -> list[str]:
    """Of the stacks a build gives commands for, those whose commands, as a plan shows them
    (`preview`), are not one of the `confirmed` stacks (each a `digest`): each as its branches."""
    return [", ".join(t["branch"] for t in s["tickets"] if t.get("status") == "built")
            for s in stacks if s.get("commands") and digest(s.get("preview") or []) not in confirmed]


def built_record(stacks: list[dict], ref: Callable[[str], str]) -> dict:
    """What `build` built in each stack it gives commands for, so that `verify` can tell, before
    the push, whether a branch moved since."""
    record = []
    for s in stacks:
        if not s.get("commands"):
            continue
        built = [t for t in s["tickets"] if t.get("status") == "built"]
        by_branch = {t["branch"]: t["id"] for t in built}
        record.append({"tickets": [{"id": t["id"], "ref": ref(t["id"]), "worktree": t["worktree"], "branch": t["branch"],
                                    "commit": t["commit"],
                                    "below": by_branch.get(t["parent"], "")}
                                   for t in built]})
    return {"stacks": record}


def verify(record: dict) -> list[str]:
    """Each built ticket that is no longer what `build` built and checked, with why, including one with
    uncommitted changes to tracked files in its worktree. Changes nothing."""
    problems = []
    again = "; run ship again"
    for s in record.get("stacks") or []:
        by_id = {t["id"]: t for t in s["tickets"]}
        for t in s["tickets"]:
            wt, ref, built = t["worktree"], t["ref"], t["commit"]
            if not Path(wt).is_dir():
                problems.append(f"{ref}: its worktree {wt} is gone{again}")
                continue
            if rebasing(wt):
                problems.append(f"{ref}: a rebase is in progress in {wt}{again} once it is finished or aborted")
            if git(wt, "diff", "--quiet", "HEAD").returncode != 0:  # staged or unstaged tracked changes
                problems.append(f"{ref}: its worktree {wt} has changes that are not in the built {built[:7]}{again}")
            head = rev(wt, f"refs/heads/{t['branch']}")
            if head != built:
                problems.append(f"{ref}: its branch is {head[:7] or 'gone'}, not the built {built[:7]}{again}")
            below = by_id.get(t.get("below") or "")
            if below:
                now = rev(wt, f"refs/heads/{below['branch']}")
                if now != below["commit"]:
                    problems.append(f"{ref}: {below['ref']} below it is {now[:7] or 'gone'}, not the built "
                                    f"{below['commit'][:7]} it sits on{again}")
    return problems


def gh_stack_installed() -> bool:
    if not shutil.which("gh"):
        return False
    try:
        return subprocess.run(["gh", "stack", "--version"], capture_output=True, text=True, timeout=10).returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False


def run_dir_for(state_dir: Path, prefix: str = "ship") -> Path:
    return state_dir / "runs" / (f"{prefix}-" + time.strftime("%Y%m%d-%H%M%S"))


def new_job_dir(state_dir: Path, prefix: str = "ship") -> Path:
    """A new, empty `runs/<prefix>-<time>` folder for a job (a ship, or a plan): `-2`, `-3`, … when
    one started in the same second."""
    first = run_dir_for(state_dir, prefix)
    first.parent.mkdir(parents=True, exist_ok=True)
    for n in range(1, 1000):
        d = first if n == 1 else first.with_name(f"{first.name}-{n}")
        try:
            d.mkdir()
            return d
        except FileExistsError:
            continue
    raise RuntimeError(f"Too many {prefix} jobs in one second under {first.parent}")
