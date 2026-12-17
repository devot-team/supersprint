"""The web dashboard: `supersprint.py serve`, a local server and one static page that show a
project's runs live, from the screen model (`screens.py`).

Safety, because the page can see the code and will be able to act on runs:

- it listens on 127.0.0.1 only;
- each start makes a random token; the printed address carries it, the first load turns it into a
  same-site, HTTP-only cookie named for the port, and any request without it is refused;
- a Host header that is not the loopback address and port is refused (against DNS rebinding);
- changes are POST only, with a JSON body and, when the browser sends one, a loopback Origin
  (the one exception: a tab's stream opens at the location in the page's address, which only
  moves that tab's own view);
- an action runs only a command from the screen model's action table, built there from the run's
  snapshot: a request names a key, never a command or its arguments;
- on the board, `POST /act` names an action by its id and the tickets by theirs, under the same
  rules; it runs only when the board just built offers that action for those tickets, and the
  tickets passed on come from that board, never from the request. The page's confirmation is the
  only ask: the POST is the confirmed press;
- no CORS headers are ever sent, and the page loads nothing from the internet.

One server per project: its port, token and process id are in `<state>/dashboard.json`, so a
second `serve` finds the live one. The page at `/` is the board (`web/board.*`, below). The screen
page at `/screens` (`web/index.html`) renders any screen generically; it gets the
screen over a server-sent events stream and sends keys, clicks, the filter's text (`/filter`) and
locations (`/go`, for the browser's back and forward) as small POSTs, each answered with the new
screen. An action's key runs `supersprint.py` through `cli_runner`, in the project's root, and the
Board and Ship read `supersprint.py factory` the same way, once for every tab. What is open lives in
the page's address, so a reload or a second tab opens the stream at it.

The board page opens its stream with `?view=board`, and such a tab gets the board instead
(`boardview.BoardSession`): its stream carries
`{tab, seq, board, drawer, notice, location}`, where `board` is `board-1`, `drawer` the Detailer's
detail of the ticket at the location ("ticket/<id>") and `notice` what the last action said. It takes
`/go` and `/act`; the board's slow inputs come from `supersprint.py board --inputs`, read once for
every tab. The board page is hand-written for `board-1` and draws only its fields. Standard library
only.
"""

from __future__ import annotations

import errno
import hmac
import http.client
import json
import os
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import boardview  # noqa: E402
import runmodel  # noqa: E402
import runner  # noqa: E402
import screens  # noqa: E402

HOST = "127.0.0.1"
DEFAULT_PORT = 7341
RECORD = "dashboard.json"
LOG = "dashboard.log"
WEB = Path(__file__).resolve().parent / "web"
STATIC = {"/": ("board.html", "text/html; charset=utf-8"),
          "/board.css": ("board.css", "text/css; charset=utf-8"),
          "/board.js": ("board.js", "text/javascript; charset=utf-8"),
          "/screens": ("index.html", "text/html; charset=utf-8"),
          "/dashboard.css": ("dashboard.css", "text/css; charset=utf-8"),
          "/dashboard.js": ("dashboard.js", "text/javascript; charset=utf-8")}
LIVE_EVERY = 1.0  # seconds between refreshes while the run is live: elapsed times move
IDLE_EVERY = 3.0  # otherwise: enough to notice a run that starts
KEEP_SESSION = 60.0  # seconds a tab's session outlives its stream, for a reconnect
MAX_BODY = 64 * 1024
MAX_INPUTS = 8  # named fields in an action's input
MAX_INPUT_ITEMS = 50  # texts in one list field (labels)
MAX_FILTER = 200  # characters of a filter, more than any ticket name
MAX_TICKETS = 50  # tickets one action may name
MAX_ID = 200  # characters of a ticket id
COMMAND_TIMEOUT = 60  # seconds an action's command may take; each only asks or starts (--detach), so this guards a hang
RUN_TIMEOUT = 600  # `run`: it prepares the worktrees and runs the setup commands before it detaches
HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'",
}

# The outside world, patched in tests.
open_browser: Callable[[str], object] = webbrowser.open
kill: Callable[[int, int], None] = os.kill



def typed_shape(given) -> bool:
    """Whether `/act`'s input has the shape of typed fields: a few short names, each a text or a short
    list of texts. What each action takes, and each field's cap, is `BoardSession.act`'s to check."""
    return isinstance(given, dict) and len(given) <= MAX_INPUTS and all(
        isinstance(k, str) and 0 < len(k) <= MAX_ID and (
            isinstance(v, str) or (isinstance(v, list) and len(v) <= MAX_INPUT_ITEMS and all(isinstance(x, str) for x in v)))
        for k, v in given.items())

class Tab:
    """One browser tab: its session (a screen session, or the board's), a lock around it, and what it
    last sent."""

    def __init__(self, session, kind: str = "screen"):
        self.session = session
        self.kind = kind  # "screen" or "board"
        self.lock = threading.Lock()
        self.seq = 1
        self.streams = 0
        self.closed_at: float | None = None

    def payload(self, tab_id: str) -> dict:
        if self.kind == "board":
            return {"tab": tab_id, "seq": self.seq, **self.session.payload()}
        return {"tab": tab_id, "seq": self.seq, "screen": self.session.screen()}

    def state_json(self) -> str:
        """What the tab shows, to compare before and after a change."""
        if self.kind == "board":
            return self.session.state()
        return json.dumps(self.session.screen(), sort_keys=True)

    def live(self) -> bool:
        return self.session.live() if self.kind == "board" else bool(self.session.screen().get("live"))

    def location(self) -> str:
        return self.session.location() if self.kind == "board" else self.session.screen().get("location")


class DashboardServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False  # never share a port another program listens on

    def __init__(self, state_dir: Path, port: int, session_factory: Callable[[], object],
                 board_factory: Callable[[], object] | None = None):
        super().__init__((HOST, port), Handler)
        self.state_dir = Path(state_dir)
        self.port = self.server_address[1]
        self.token = secrets.token_urlsafe(32)
        self.url = f"http://{HOST}:{self.port}/?token={self.token}"
        self.cookie = f"supersprint-{self.port}"
        self.hosts = {f"{HOST}:{self.port}", f"localhost:{self.port}"}
        self.origins = {f"http://{h}" for h in self.hosts}
        self.session_factory = session_factory
        self.board_factory = board_factory
        self.tabs: dict[str, Tab] = {}
        self.tabs_lock = threading.Lock()
        self.stop = threading.Event()
        self._closed = False

    def tab(self, tab_id: str | None, create: bool, kind: str = "screen") -> tuple[str, Tab] | None:
        """The tab's session; a new one of `kind` when `create` and the tab is unknown (a known tab
        keeps its kind). Drops the sessions whose stream closed long enough ago."""
        now = time.monotonic()
        with self.tabs_lock:
            for k in [k for k, t in self.tabs.items() if t.streams == 0 and t.closed_at is not None and now - t.closed_at > KEEP_SESSION]:
                del self.tabs[k]
            if tab_id and tab_id in self.tabs:
                return tab_id, self.tabs[tab_id]
            if not create:
                return None
        if kind == "board" and self.board_factory is None:
            return None
        factory = self.board_factory if kind == "board" else self.session_factory
        tab = Tab(factory(), kind)  # reads the run: outside the lock
        tab.closed_at = now
        new_id = secrets.token_urlsafe(9)
        with self.tabs_lock:
            self.tabs[new_id] = tab
        return new_id, tab

    def close(self) -> None:
        """Stop serving: wake the streams, stop the loop, free the port, remove the record."""
        if self._closed:
            return
        self._closed = True
        self.stop.set()
        self.shutdown()
        self.server_close()
        remove_record(self.state_dir, self.token)


def cli_runner(state_dir: Path, root: Path | str | None) -> screens.Runner:
    """What runs the actions' commands: `supersprint.py <argv>` with the project's config, in its
    root, as a list (no shell). It answers (exit code, stdout, stderr); a command that does not end
    in time is an error."""
    script = Path(__file__).resolve().parent / "supersprint.py"
    config = Path(state_dir) / "config.json"
    cwd = str(root or Path(state_dir).parent)

    def run(argv: list[str]) -> tuple[int, str, str]:
        cmd = [sys.executable, str(script), *(["--config", str(config)] if config.is_file() else []), *argv]
        timeout = RUN_TIMEOUT if argv[:1] == ["run"] else COMMAND_TIMEOUT
        try:
            done = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout,
                                  stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            return 1, "", f"`supersprint.py {' '.join(argv)}` did not finish in {timeout} s."
        return done.returncode, done.stdout, done.stderr

    return run


def factory_source(run_command: screens.Runner) -> Callable[[], dict]:
    """What reads the Board, Runs and Ship: `supersprint.py factory` through the command runner. A
    command that fails, or answers something other than JSON, is an error that says why."""

    def read() -> dict:
        code, out, err = run_command(["factory"])
        if code != 0:
            raise RuntimeError((err or out).strip() or "`supersprint.py factory` failed")
        try:
            data = json.loads(out)
        except json.JSONDecodeError as e:
            raise RuntimeError(f"`supersprint.py factory` did not answer JSON: {e}") from e
        if not isinstance(data, dict):
            raise RuntimeError("`supersprint.py factory` did not answer JSON: not an object")
        return data

    return read


def board_inputs_source(run_command: screens.Runner) -> Callable[[], dict]:
    """What reads the board's slow inputs (the tracker's cards, the ship notes, the stack plan and the
    project): `supersprint.py board --inputs` through the command runner. A command that fails, or
    answers something other than JSON, is an error that says why."""

    def read() -> dict:
        code, out, err = run_command(["board", "--inputs"])
        if code != 0:
            raise RuntimeError((err or out).strip() or "`supersprint.py board --inputs` failed")
        try:
            data = json.loads(out)
        except json.JSONDecodeError as e:
            raise RuntimeError(f"`supersprint.py board --inputs` did not answer JSON: {e}") from e
        if not isinstance(data, dict):
            raise RuntimeError("`supersprint.py board --inputs` did not answer JSON: not an object")
        return data

    return read


def make_server(state_dir: Path, port: int = 0, session_factory: Callable[[], object] | None = None,
                clock: Callable[[], int] = runmodel.clock,
                run_command: screens.Runner | None = None,
                board_factory: Callable[[], object] | None = None) -> DashboardServer:
    """A dashboard server for the state folder, bound to 127.0.0.1:`port` (0: any free one), not
    yet serving. Each browser tab gets its own session from `session_factory`, or from
    `board_factory` for a board tab; the default ones run their actions' commands through
    `run_command`, and every tab shares one read of the factory view and one of the board's inputs."""
    state_dir = Path(state_dir)
    return DashboardServer(state_dir, port, session_factory or sessions(state_dir, run_command, clock),
                           board_factory or board_sessions(state_dir, run_command, clock))


def sessions(state_dir: Path, run_command: screens.Runner | None, clock: Callable[[], int] = runmodel.clock) -> Callable[[], screens.Session]:
    """What makes a window's session over the state folder: its actions run through `run_command`,
    and every session it makes shares one read of the factory view. The terminal UI uses it too."""
    state_dir = Path(state_dir)
    feed = screens.FactoryFeed(factory_source(run_command), clock) if run_command else None
    return lambda: screens.Session(state_dir, clock, run_command, screens.RunReader(state_dir, factory=feed))


def board_sessions(state_dir: Path, run_command: screens.Runner | None,
                   clock: Callable[[], int] = runmodel.clock) -> Callable[[], boardview.BoardSession]:
    """What makes a tab's board session over the state folder: its actions run through `run_command`,
    and every session it makes shares one read of `board --inputs` (none without a command runner:
    the board then shows the runs alone)."""
    state_dir = Path(state_dir)
    feed = screens.FactoryFeed(board_inputs_source(run_command), clock) if run_command else None
    return lambda: boardview.BoardSession(state_dir, clock, run_command, screens.RunReader(state_dir), feed)


class Handler(BaseHTTPRequestHandler):
    server: DashboardServer

    def version_string(self) -> str:
        return "supersprint"

    def log_message(self, format, *args):  # noqa: A002 - quiet: the address is all a person needs
        pass

    # --- answers ----------------------------------------------------------------------------------

    def _head(self, code: int, ctype: str | None, length: int | None, extra: dict | None = None) -> None:
        self.send_response(code)
        for k, v in {**HEADERS, **(extra or {})}.items():
            self.send_header(k, v)
        if ctype:
            self.send_header("Content-Type", ctype)
        if length is not None:
            self.send_header("Content-Length", str(length))
        self.end_headers()

    def _send(self, code: int, body: bytes, ctype: str = "text/plain; charset=utf-8", extra: dict | None = None) -> None:
        self._head(code, ctype, len(body), extra)
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, data: dict, code: int = 200) -> None:
        self._send(code, json.dumps(data, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def _refuse(self, code: int = 403, why: str = "Forbidden") -> None:
        self._send(code, f"{why}\n".encode())

    # --- checks -----------------------------------------------------------------------------------

    def _host_ok(self) -> bool:
        return self.headers.get("Host", "") in self.server.hosts

    def _token_ok(self, value: str | None) -> bool:
        return bool(value) and hmac.compare_digest(value.encode(), self.server.token.encode())

    def _cookie_ok(self) -> bool:
        jar = cookies.SimpleCookie()
        try:
            jar.load(self.headers.get("Cookie", ""))
        except cookies.CookieError:
            return False
        morsel = jar.get(self.server.cookie)
        return self._token_ok(morsel.value if morsel else None)

    def _allowed(self) -> tuple[str, dict] | None:
        """The path and query of an allowed request; None after refusing it."""
        if not self._host_ok():
            self._refuse()
            return None
        url = urlsplit(self.path)
        query = parse_qs(url.query)
        if self.command == "GET" and url.path == "/" and "token" in query:
            if self._token_ok(query["token"][0]):
                self._send(303, b"", extra={
                    "Location": "/",
                    "Set-Cookie": f"{self.server.cookie}={self.server.token}; HttpOnly; SameSite=Strict; Path=/"})
            else:
                self._refuse()
            return None
        if not self._cookie_ok():
            self._refuse()
            return None
        return url.path, query

    # --- routes -----------------------------------------------------------------------------------

    def do_GET(self):  # noqa: N802
        got = self._allowed()
        if got is None:
            return
        path, query = got
        if path in STATIC:
            name, ctype = STATIC[path]
            try:
                body = (WEB / name).read_bytes()
            except OSError:
                return self._refuse(404, "Not found")
            return self._send(200, body, ctype)
        if path == "/events":
            view = (query.get("view") or ["screen"])[0]
            return self._events((query.get("tab") or [None])[0], (query.get("at") or [None])[0],
                                "board" if view == "board" else "screen")
        self._refuse(404, "Not found")

    def do_HEAD(self):  # noqa: N802
        self.do_GET()

    def do_POST(self):  # noqa: N802
        got = self._allowed()
        if got is None:
            return
        path, _ = got
        origin = self.headers.get("Origin")
        if origin is not None and origin not in self.server.origins:
            return self._refuse()
        if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
            return self._refuse(415, "JSON only")
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if not 0 <= length <= MAX_BODY:
            return self._refuse(413, "Too large")
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, UnicodeDecodeError):
            return self._refuse(400, "Bad JSON")
        if not isinstance(body, dict) or path not in ("/key", "/click", "/go", "/filter", "/act"):
            return self._refuse(404, "Not found")
        found = self.server.tab(str(body.get("tab") or ""), create=False)
        if found is None:
            return self._refuse(404, "Unknown tab")
        _, tab = found
        if tab.kind == "board":
            return self._board_post(tab, path, body)
        if path == "/act":
            return self._refuse(404, "Unknown tab")
        with tab.lock:
            before = json.dumps(tab.session.screen(), sort_keys=True)
            if path == "/key":
                tab.session.press(str(body.get("key", "")))
            elif path == "/go":
                tab.session.goto(str(body.get("at", "")))
            elif path == "/filter":
                tab.session.set_filter(str(body.get("text", ""))[:MAX_FILTER], body.get("done") is True)
            else:
                tab.session.click(str(body.get("row", "")))
            if json.dumps(tab.session.screen(), sort_keys=True) != before:
                tab.seq += 1
            answer = {"seq": tab.seq, "screen": tab.session.screen()}
        self._json(answer)

    def _board_post(self, tab: Tab, path: str, body: dict) -> None:
        """A board tab's POST: `/go` moves its drawer, `/act` runs one of the board's actions by id."""
        if path not in ("/go", "/act"):
            return self._refuse(404, "Unknown tab")
        if path == "/go":
            with tab.lock:
                before = tab.state_json()
                tab.session.goto(str(body.get("at", "")))
                if tab.state_json() != before:
                    tab.seq += 1
                answer = {"seq": tab.seq, **tab.session.payload()}
            return self._json(answer)
        action, tickets, given, confirms = body.get("action"), body.get("tickets"), body.get("input"), body.get("confirms")
        if not isinstance(action, str) or not action or len(action) > MAX_ID:
            return self._refuse(400, "An action is named by its id")
        if tickets is not None and not (isinstance(tickets, list) and len(tickets) <= MAX_TICKETS and all(
                isinstance(t, str) and 0 < len(t) <= MAX_ID for t in tickets)):
            return self._refuse(400, "Tickets are a short list of ticket ids")
        if given not in (None, {}) and not typed_shape(given):
            return self._refuse(400, "The input is a few named texts or lists of texts")
        if confirms is not None and not (isinstance(confirms, str) and len(confirms) <= MAX_ID):
            return self._refuse(400, "What the confirmation showed is a short fingerprint")
        with tab.lock:  # only this tab's: a `run` may take minutes, and the other tabs go on
            before = tab.state_json()
            code, answer = tab.session.act(action, tickets or [], given or None, confirms)
            if tab.state_json() != before:
                tab.seq += 1
            answer = {"seq": tab.seq, **answer}
        self._json(answer, code)

    def _events(self, tab_id: str | None, at: str | None = None, kind: str = "screen") -> None:
        """The screen, or for a board tab the board, as a server-sent events stream: first now, then
        on every change, refreshed every second while the run is live and every few seconds otherwise.
        `at` is the location in the page's address: the tab shows it first."""
        found = self.server.tab(tab_id, create=True, kind=kind)
        if found is None:
            return self._refuse(404, "Not found")
        tab_id, tab = found
        with tab.lock:
            tab.streams += 1
            tab.closed_at = None
            if at is not None and at != tab.location():
                tab.session.goto(at)
                tab.seq += 1
            first = tab.payload(tab_id)
        sent = first["seq"]
        try:
            self._head(200, "text/event-stream; charset=utf-8", None, {"Connection": "close"})
            self._event(first)
            while not self.server.stop.wait(LIVE_EVERY if tab.live() else IDLE_EVERY):
                with tab.lock:
                    if tab.session.refresh():
                        tab.seq += 1
                    payload = tab.payload(tab_id) if tab.seq != sent else None
                if payload:
                    sent = payload["seq"]
                    self._event(payload)
                else:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            with tab.lock:
                tab.streams -= 1
                if tab.streams == 0:
                    tab.closed_at = time.monotonic()
            self.close_connection = True

    def _event(self, payload: dict) -> None:
        self.wfile.write(b"data: " + json.dumps(payload, ensure_ascii=False).encode() + b"\n\n")
        self.wfile.flush()


# --- the one-server record -------------------------------------------------------------------------

def record_path(state_dir: Path) -> Path:
    return Path(state_dir) / RECORD


def read_record(state_dir: Path) -> dict | None:
    try:
        rec = json.loads(record_path(state_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    if not isinstance(rec, dict) or not isinstance(rec.get("port"), int) or not isinstance(rec.get("token"), str):
        return None
    return rec


def answers(port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((HOST, port), timeout=timeout):
            return True
    except OSError:
        return False


def is_ours(rec: dict, timeout: float = 1.0) -> bool:
    """The server on the record's port is the one the record names: it takes the record's token. A
    port that merely answers may be another program, after the dashboard died and its pid was reused."""
    conn = http.client.HTTPConnection(HOST, rec["port"], timeout=timeout)
    try:
        conn.request("HEAD", "/dashboard.css", headers={"Host": f"{HOST}:{rec['port']}",
                                                         "Cookie": f"supersprint-{rec['port']}={rec['token']}"})
        return conn.getresponse().status == 200
    except (OSError, http.client.HTTPException):
        return False
    finally:
        conn.close()


def live_record(state_dir: Path) -> dict | None:
    """The record of this project's running dashboard: its process is alive and the server on its
    port takes its token. A record left by one that is gone is removed."""
    rec = read_record(state_dir)
    if rec is None:
        if record_path(state_dir).exists():
            _unlink(record_path(state_dir))
        return None
    if runner.pid_alive(rec.get("pid")) and is_ours(rec):
        return rec
    remove_record(state_dir, rec["token"])
    return None


def address(rec: dict) -> str:
    return f"http://{HOST}:{rec['port']}/?token={rec['token']}"


def write_record(server: DashboardServer, root: Path | str | None = None) -> dict:
    """Write the record atomically, readable by its owner only."""
    rec = {"port": server.port, "token": server.token, "pid": os.getpid(), "root": str(root or ""), "startedMs": runmodel.clock()}
    path = record_path(server.state_dir)
    tmp = path.with_name(RECORD + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(rec, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return rec


def open_log(state_dir: Path):
    """The detached server's log, for appending, readable by its owner only (also when an older
    one was left readable by others)."""
    path = state_dir / LOG
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    os.fchmod(fd, 0o600)
    return os.fdopen(fd, "a", encoding="utf-8")


def remove_record(state_dir: Path, token: str) -> None:
    """Remove the record, only if it is the one with `token`: never another server's."""
    rec = read_record(state_dir)
    if rec is not None and hmac.compare_digest(rec["token"].encode(), token.encode()):
        _unlink(record_path(state_dir))


def _unlink(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


# --- starting and stopping -------------------------------------------------------------------------

def bind(state_dir: Path, port: int | None, **kw) -> DashboardServer:
    """A server on `port`, or on the usual port; when the usual one is taken, on any free one. An
    asked-for port that is taken is an error."""
    try:
        return make_server(state_dir, DEFAULT_PORT if port is None else port, **kw)
    except OSError as e:
        if e.errno != errno.EADDRINUSE:
            raise
        if port is not None:
            raise SystemExit(f"Port {port} is taken; pick another with --port, or leave it out for a free one.") from e
        return make_server(state_dir, 0, **kw)


def serve(state_dir: Path, root: Path | str | None = None, port: int | None = None, open_page: bool = True,
          out=None, show_token: bool = True) -> None:
    """Serve in the foreground until Ctrl+C or SIGTERM: print the address and open it. Without
    `show_token` (a detached server, whose output goes to a log) the printed address leaves the
    token out: it is only in the owner-only record, where `serve` finds it."""
    out = out or sys.stdout
    server = bind(state_dir, port, run_command=cli_runner(state_dir, root))
    write_record(server, root)

    def on_signal(signum, frame):
        threading.Thread(target=server.close, daemon=True).start()

    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGINT, on_signal)
        signal.signal(signal.SIGTERM, on_signal)
    shown = server.url if show_token else f"http://{HOST}:{server.port}/ (pid {os.getpid()})"
    print(f"supersprint dashboard: {shown}", file=out, flush=True)
    print("Ctrl+C stops it." if show_token else "`supersprint.py serve` prints its address, `serve --stop` ends it.",
          file=out, flush=True)
    if open_page:
        open_browser(server.url)
    try:
        server.serve_forever(poll_interval=0.25)
    finally:
        server.stop.set()
        server.server_close()
        remove_record(server.state_dir, server.token)


def stop(state_dir: Path, wait: float = 3.0) -> str:
    """End this project's dashboard; what was done, in words."""
    rec = live_record(state_dir)
    if rec is None:
        return "No dashboard running."
    try:
        kill(int(rec["pid"]), signal.SIGTERM)
    except OSError as e:
        return f"Could not stop the dashboard (pid {rec['pid']}): {e}"
    end = time.monotonic() + wait
    while time.monotonic() < end and answers(rec["port"], 0.2):
        time.sleep(0.05)
    remove_record(state_dir, rec["token"])
    return f"Stopped the dashboard at http://{HOST}:{rec['port']}/ (pid {rec['pid']})."


def wait_for_record(state_dir: Path, pid: int, timeout: float = 5.0) -> dict | None:
    """The record a just-started background server writes, once it answers."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        rec = read_record(state_dir)
        if rec is not None and rec.get("pid") == pid and is_ours(rec, 0.5):
            return rec
        time.sleep(0.1)
    return None
