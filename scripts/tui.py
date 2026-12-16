"""The terminal UI: `supersprint.py tui`, the screen model (`screens.py`) drawn in a terminal with
Textual, for people in tmux or over SSH.

It is the second generic renderer, beside the screen page at `/screens` (`web/index.html`,
`web/dashboard.js`). It knows only the screen's shape: the title, header lines, sections of rows
with cells (text, tone, bold, drop), bars, blocks, children, links, the list beside an opened item,
the notice, the keys on offer, the help and the filter. It never looks at a screen's title, kind or
row keys, so a new screen built in `screens.py` shows here with no change.

Keys go to the session unchanged (`translate` only renames Textual's key names to the browser's).
The session's `focus` is the only cursor: rows are never focusable widgets. PageUp, PageDown, Home
and End scroll the main area, which the screens use for nothing, so a long diff is readable with
no mouse. Ctrl+Q and Ctrl+C quit.

When the terminal is narrow, one drop level is chosen for the whole screen (`fit`): cells that can
drop go first, cost, then tokens, the context bar and the model, and only then are lines cut, at
the end, with an ellipsis. One level for the screen keeps the rows alike.

The session can run commands and git, so it is only ever used by one worker thread, in the order
the keys came (`Driver`); new screens are posted to the app from there. It refreshes every second
while a run is live and every few seconds otherwise, as the browser does.

Only this module imports Textual and Rich, and only inside `make_app`, so the rest of the plugin
stays standard-library Python. Without Textual, `require_textual` exits with `MISSING_TEXTUAL`.
"""

from __future__ import annotations

import json
import queue
import sys
import threading
import time
import unicodedata
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dashboard  # noqa: E402
import screens  # noqa: E402

SCRIPT = Path(__file__).resolve().parent / "supersprint.py"
MISSING_TEXTUAL = (
    "`supersprint.py tui` needs Textual, which is not installed.\n"
    f"Run it with uv: uv run --with textual python3 {SCRIPT} tui\n"
    "or install Textual (python3 -m pip install textual) and run it again.\n"
    "`supersprint.py serve` shows the same screens in the browser and needs nothing."
)

LEVELS = (0, screens.DROP_COST, screens.DROP_TOKENS, screens.DROP_CONTEXT, screens.DROP_MODEL)
INDENT = "  "  # per level of children
GUTTER = 2  # the column before each row: the focus mark
BAR_WIDTH = 20
WIDE = 120  # columns from which the aside shows beside the main area
ASIDE_WIDTH = 38
ELLIPSIS = "…"

# Textual's names for the keys the session knows by the browser's names.
NAMED = {"enter": "Enter", "escape": "Escape", "up": "ArrowUp", "down": "ArrowDown", "tab": "Tab",
         "shift+tab": "Shift+Tab", "backspace": "Backspace"}
SCROLL = {"pageup", "pagedown", "home", "end"}  # kept by the terminal UI: the main area scrolls
QUIT = {"ctrl+q", "ctrl+c"}


# --- standard library only: widths, dropping, keys -------------------------------------------------

def width_of(text: str) -> int:
    """Terminal columns: wide characters take two, combining marks none."""
    n = 0
    for ch in text:
        if unicodedata.combining(ch):
            continue
        n += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return n


def shown(cells: list[dict], level: int) -> list[dict]:
    """The cells left at a drop level: every cell whose `drop` is above it, and those without one."""
    return [c for c in cells if not (c.get("drop") and c["drop"] <= level)]


def line_width(cells: list[dict], level: int = 0) -> int:
    return sum(width_of(str(c.get("text", ""))) for c in shown(cells, level))


def drop_level(lines: list[list[dict]], width: int) -> int:
    """The lowest drop level at which every line fits, not counting a line that dropping cannot
    shorten any further (a long log line must not take the costs off every row)."""
    for level in LEVELS:
        if all(line_width(cells, level) <= width or line_width(cells, level) == line_width(cells, LEVELS[-1])
               for cells in lines):
            return level
    return LEVELS[-1]


def cut(cells: list[dict], width: int) -> list[dict]:
    """The cells cut at `width` columns, the last one kept ending in an ellipsis."""
    if line_width(cells) <= width:
        return cells
    out, used = [], 0
    room = max(0, width - 1)
    for c in cells:
        text = str(c.get("text", ""))
        w = width_of(text)
        if used + w <= room:
            out.append(c)
            used += w
            continue
        kept = ""
        for ch in text:
            if used + width_of(kept + ch) > room:
                break
            kept += ch
        out.append({**c, "text": kept + ELLIPSIS})
        break
    return out


def fit(lines: list[list[dict]], width: int) -> tuple[int, list[list[dict]]]:
    """The lines for `width` columns: one drop level for all of them, then each line still too
    wide cut at the end. Answers the level and the lines."""
    level = drop_level(lines, width)
    return level, [cut(shown(cells, level), width) for cells in lines]


def bar_text(bar: dict, width: int = BAR_WIDTH) -> str:
    """A bar as text: filled for done of total, striped while it runs with nothing done yet."""
    if bar.get("running"):
        return "▚" * width
    total = bar.get("total") or 0
    done = max(0, min(total, bar.get("done") or 0))
    full = round(width * done / total) if total > 0 else 0
    return "█" * full + "░" * (width - full)


def row_line(r: dict, depth: int, focus: str | None) -> list[dict]:
    """A row as one line of cells: the focus mark, the indent of its depth, its cells, its bar."""
    mark = "› " if r.get("key") == focus and r.get("focusable") else "▸ " if r.get("current") else "  "
    cells = [{"text": mark, "tone": "accent"}]
    if depth:
        cells.append({"text": INDENT * depth})
    cells += r.get("cells") or []
    if r.get("bar"):
        cells.append({"text": " " + bar_text(r["bar"]), **({"tone": r["bar"]["tone"]} if r["bar"].get("tone") else {})})
    return cells


def walk(rows: list[dict], depth: int = 0):
    """Each row with its depth, children after their parent, as they are drawn."""
    for r in rows:
        yield r, depth
        yield from walk(r.get("children") or [], depth + 1)


def screen_lines(screen: dict) -> list[list[dict]]:
    """The lines a screen's drop level is chosen over: its header and every row that is not a block."""
    lines = [list(line) for line in screen.get("header") or []]
    for sec in screen.get("sections") or []:
        for r, depth in walk(sec.get("rows") or []):
            if not r.get("block"):
                lines.append(row_line(r, depth, screen.get("focus")))
    return lines


def translate(key: str, character: str | None) -> str | None:
    """Textual's key → the session's name for it (as the browser names it); None for a key the
    session has no use for."""
    if key in NAMED:
        return NAMED[key]
    if character and len(character) == 1 and character.isprintable() and not key.startswith(("ctrl+", "alt+")):
        return character
    return None


def cadence(screen: dict) -> float:
    return dashboard.LIVE_EVERY if screen.get("live") else dashboard.IDLE_EVERY


class Driver:
    """The one thread that uses the session: keys, the filter and refreshes, in order. `show` gets
    each new screen (after every key and filter, after a refresh only when it changed); `failed`
    gets what went wrong, and the thread carries on."""

    def __init__(self, session, show: Callable[[dict], None], failed: Callable[[str], None] = lambda why: None,
                 clock: Callable[[], float] = time.monotonic):
        self.session = session
        self.show = show
        self.failed = failed
        self.clock = clock
        self.ops: queue.Queue = queue.Queue()
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self._loop, name="supersprint-tui", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        """Ask the thread to end; never waits for it (it may be inside a slow command)."""
        self.stopped.set()
        self.ops.put(("stop",))

    def key(self, name: str) -> None:
        self.ops.put(("key", name))

    def filter(self, text: str, done: bool) -> None:
        self.ops.put(("filter", text, done))

    def _loop(self) -> None:
        due = self.clock() + cadence(self.session.screen())
        while not self.stopped.is_set():
            try:
                op = self.ops.get(timeout=max(0.0, due - self.clock()))
            except queue.Empty:
                op = ("tick",)
            if op[0] == "stop" or self.stopped.is_set():
                return
            try:
                if op[0] == "key":
                    self.session.press(op[1])
                    changed = True
                elif op[0] == "filter":
                    self.session.set_filter(op[1], op[2])
                    changed = True
                else:
                    changed = self.session.refresh()
                    due = self.clock() + cadence(self.session.screen())
            except Exception as e:  # noqa: BLE001 - one bad read must not freeze the terminal
                self.failed(f"{type(e).__name__}: {e}")
                due = self.clock() + cadence(self.session.screen())
                continue
            if changed and not self.stopped.is_set():
                try:
                    self.show(self.session.screen())
                except Exception as e:  # noqa: BLE001 - a closing app, or a screen that would not draw
                    if self.stopped.is_set():
                        return
                    self.failed(f"{type(e).__name__}: {e}")


def require_textual() -> None:
    """Exit with `MISSING_TEXTUAL` when Textual can't be imported; any other import error is a bug
    and is raised as it is."""
    try:
        import textual  # noqa: F401
    except ImportError as e:
        if e.name == "textual" or (e.name or "").startswith("textual."):
            raise SystemExit(MISSING_TEXTUAL) from e
        raise


# --- the app: Textual and Rich, imported only here --------------------------------------------------

def make_app(session):
    """The Textual app over `session`. Its `driver` uses the session from its own thread."""
    from rich.color import Color, ColorParseError
    from rich.markdown import Markdown
    from rich.style import Style
    from rich.syntax import Syntax
    from rich.text import Text
    from textual.app import App, ComposeResult
    from textual.containers import Horizontal, VerticalScroll
    from textual.screen import Screen
    from textual.widgets import Input, Static

    def block_view(b: dict):
        kind, text = b.get("kind"), str(b.get("text") or "")
        if kind == "diff":
            return Syntax(text, "diff", word_wrap=True, background_color="default")
        if kind == "answer":
            return Syntax(text, "json", word_wrap=True, background_color="default")
        if kind == "handoff":
            return Markdown(text)
        return Text(text)

    class Main(Screen):
        """The one screen: everything the session shows, and every key."""

        inherit_bindings = False  # tab and the like are the session's
        AUTO_FOCUS = None  # nothing takes the focus: the session's focus is the only cursor

        def compose(self) -> ComposeResult:
            yield Static(id="title")
            yield Static(id="header")
            with Horizontal(id="body"):
                yield VerticalScroll(id="main", can_focus=False)
                yield VerticalScroll(id="aside", can_focus=False)
            yield Static(id="notice")
            yield Input(id="filter", placeholder="filter", disabled=True)  # enabled while it shows
            yield Static(id="keys")
            yield Static(id="help")

        async def on_key(self, event) -> None:
            app: SupersprintApp = self.app  # type: ignore[assignment]
            if event.key in QUIT:
                event.stop()
                app.exit()
                return
            if isinstance(app.focused, Input):
                if event.key == "escape":  # the rest is the field's own
                    event.stop()
                    app.driver.key("Escape")
                return
            event.stop()
            event.prevent_default()
            if event.key in SCROLL:
                main = self.query_one("#main", VerticalScroll)
                {"pageup": main.scroll_page_up, "pagedown": main.scroll_page_down,
                 "home": main.scroll_home, "end": main.scroll_end}[event.key](animate=False)
                return
            name = translate(event.key, event.character)
            if name:
                app.driver.key(name)

        def on_input_changed(self, event) -> None:
            self.app.driver.filter(event.value, False)  # type: ignore[attr-defined]

        def on_input_submitted(self, event) -> None:
            self.app.driver.filter(event.value, True)  # type: ignore[attr-defined]

        def on_mount(self) -> None:
            self.app.begin()  # type: ignore[attr-defined]

        def on_resize(self, event) -> None:
            if self.app.composed:  # type: ignore[attr-defined]
                self.app.draw(self.app.last_screen)  # type: ignore[attr-defined]

    class SupersprintApp(App):
        TITLE = "supersprint"
        ENABLE_COMMAND_PALETTE = False
        CSS = f"""
        Screen {{ layers: base overlay; }}
        #title {{ text-style: bold; padding: 0 1; }}
        #header {{ padding: 0 1; height: auto; }}
        #body {{ height: 1fr; }}
        #main {{ width: 1fr; padding: 0 1; scrollbar-gutter: stable; }}
        #aside {{ width: {ASIDE_WIDTH}; padding: 0 1; border-left: solid $panel; display: none;
                  scrollbar-gutter: stable; }}
        .section-title {{ text-style: bold; margin-top: 1; }}
        .row.focused {{ background: $boost; }}
        .row.block {{ margin: 0 0 0 {GUTTER}; }}
        .row.line {{ text-wrap: nowrap; text-overflow: ellipsis; }}
        #notice {{ padding: 0 1; display: none; }}
        #filter {{ display: none; }}
        #keys {{ padding: 0 1; height: auto; }}
        #help {{ layer: overlay; dock: right; width: 46; height: auto; margin: 1 2; padding: 0 1;
                 border: round $primary; background: $surface; display: none; }}
        """

        def __init__(self, session):
            super().__init__()
            self.session = session
            self.last_screen: dict = session.screen()
            self.driver = Driver(session, self.post_screen, self.report)
            self.styles_by_tone: dict[str, Style] = {}
            self.drawn: dict[str, list] = {"main": [], "aside": []}  # (id, json, widget) of each item drawn
            self.drawn_at: dict[str, object] = {}  # the location each box was last built for
            self.last_focus: object = object()
            self.title_text = ""
            self.composed = False

        def get_default_screen(self) -> Screen:
            return Main()

        def begin(self) -> None:
            """Once the screen is composed: the first draw, then the worker."""
            self.styles_by_tone = self.tone_styles()
            self.composed = True
            self.draw(self.last_screen)
            self.driver.start()

        def on_unmount(self) -> None:
            self.driver.stop()

        def post_screen(self, screen: dict) -> None:
            if self.driver.stopped.is_set():
                raise RuntimeError("closing")
            self.call_from_thread(self.draw, screen)

        def report(self, why: str) -> None:
            if not self.driver.stopped.is_set():
                try:
                    self.call_from_thread(self.notify, why, title="supersprint", severity="error")
                except RuntimeError:
                    pass

        # --- styles ------------------------------------------------------------------------------

        def tone_styles(self) -> dict[str, Style]:
            """The tones in the terminal theme's colours. Accent is the theme's primary when its accent
            is the warning colour (as in Textual's default theme), so running and waiting differ."""
            v = self.get_css_variables()

            def color(name: str) -> Style | None:
                try:
                    Color.parse(v.get(name, ""))
                except ColorParseError:
                    return None
                return Style(color=v[name])

            accent = "primary" if v.get("accent") == v.get("warning") else "accent"
            out = {"accent": color(accent), "ok": color("success"), "warning": color("warning"), "error": color("error")}
            out = {k: s or Style(bold=True) for k, s in out.items()}
            out["dim"] = Style(dim=True)  # text-muted is "auto 60%", not a colour Rich can use
            return out

        def cells_text(self, cells: list[dict], href: str | None = None) -> Text:
            t = Text(no_wrap=True, overflow="ellipsis", end="")
            link = Style(link=href) if href else None
            for c in cells:
                style = self.styles_by_tone.get(c.get("tone") or "", Style())
                if c.get("bold"):
                    style += Style(bold=True)
                if link:
                    style += link
                t.append(str(c.get("text", "")), style)
            return t

        # --- drawing -----------------------------------------------------------------------------

        def draw(self, screen: dict) -> None:
            self.last_screen = screen
            q = self.screen.query_one
            width = self.size.width
            aside = screen.get("aside") or []
            beside = bool(aside) and width >= WIDE
            main, side = q("#main", VerticalScroll), q("#aside", VerticalScroll)
            main_width = max(10, self.inner_width(main, width - (ASIDE_WIDTH if beside else 0)))

            heads = len(screen.get("header") or [])
            level, lines = fit(screen_lines(screen), main_width)
            self.title_text = str(screen.get("title") or "supersprint")
            q("#title", Static).update(Text(self.title_text, style=Style(bold=True)))
            q("#header", Static).update(Text("\n").join(self.cells_text(line) for line in lines[:heads]))

            self.draw_items(main, "main", screen.get("sections") or [], screen.get("focus"), level, main_width)
            side.display = beside
            self.draw_items(side, "aside", aside if beside else [], None, level, self.inner_width(side, ASIDE_WIDTH))

            notice = q("#notice", Static)
            notice.display = bool(screen.get("notice"))
            notice.update(self.cells_text([{"text": str(screen.get("notice") or ""), "tone": screen.get("noticeTone")}]))

            keys = Text(" · ", style=Style(dim=True)).join(
                self.cells_text([{"text": k["key"], "tone": "accent", "bold": True}, {"text": f" {k['label']}"}])
                for k in screen.get("keys") or [])
            q("#keys", Static).update(keys)

            help_ = q("#help", Static)
            hp = screen.get("help")
            help_.display = bool(hp)
            if hp:
                rows = [Text(str(hp.get("title") or ""), style=Style(bold=True))]
                rows += [self.cells_text([{"text": f"{k['key']:<8}", "tone": "accent", "bold": True}, {"text": k["label"]}])
                         for k in hp.get("rows") or []]
                help_.update(Text("\n").join(rows))

            self.show_filter(screen)
            if screen.get("focus") != self.last_focus:
                self.last_focus = screen.get("focus")
                self.call_after_refresh(self.scroll_to_focus)

        @staticmethod
        def inner_width(box, outer: int) -> int:
            """The columns a row gets in `box` when it is `outer` wide: less its padding, border and
            scrollbar, measured from its styles. The gutter is stable, so the scrollbar's columns are
            kept whether or not it shows, and a row fitted here is never narrowed by one appearing."""
            return outer - box.styles.gutter.width - box.styles.scrollbar_size_vertical

        def show_filter(self, screen: dict) -> None:
            field = self.screen.query_one("#filter", Input)
            if screen.get("filtering") and not field.display:
                field.display, field.disabled = True, False
                with field.prevent(Input.Changed):
                    field.value = str(screen.get("filter") or "")
                field.focus()
            elif not screen.get("filtering") and field.display:
                field.display, field.disabled = False, True
                self.set_focus(None)

        def draw_items(self, box, name: str, sections: list[dict], focus, level: int, width: int) -> None:
            """The sections into `box`, one Static per section title and per row. When the rows are
            the same ones as last time, each is updated in place, and only when it changed: a live run
            redraws every second, and the place being read must stay put."""
            items = []
            for sec in sections:
                if sec.get("title"):
                    items.append((f"s:{sec.get('key')}", {"title": sec["title"]}, "section-title"))
                for r, depth in walk(sec.get("rows") or []):
                    data = {"row": {k: v for k, v in r.items() if k != "children"}, "depth": depth,
                            "focused": r.get("key") == focus and r.get("focusable"), "level": level, "width": width}
                    items.append((f"r:{r.get('key')}", data, "row"))
            ids = [i for i, _, _ in items]
            old = self.drawn[name]
            if ids != [i for i, _, _ in old]:
                # rows came or went: the same place keeps where it was scrolled, another starts at the top
                keep = box.scroll_y if self.last_screen.get("location") == self.drawn_at.get(name) else 0
                self.drawn_at[name] = self.last_screen.get("location")
                box.remove_children()
                widgets = [Static(self.item_view(data), classes=self.item_classes(cls, data)) for _, data, cls in items]
                self.drawn[name] = [(i, json.dumps(d, sort_keys=True), w) for (i, d, _), w in zip(items, widgets)]
                if widgets:
                    box.mount_all(widgets)
                if keep or box.scroll_y:
                    self.call_after_refresh(box.scroll_to, y=keep, animate=False)
                return
            for n, ((i, data, cls), (_, was, widget)) in enumerate(zip(items, old)):
                now = json.dumps(data, sort_keys=True)
                if now != was:
                    widget.update(self.item_view(data))
                    widget.set_classes(self.item_classes(cls, data))
                    old[n] = (i, now, widget)

        @staticmethod
        def item_classes(cls: str, data: dict) -> str:
            row = data.get("row") or {}
            shape = "" if cls != "row" else "block" if row.get("block") else "line"
            return " ".join(x for x in (cls, shape, "focused" if data.get("focused") else "") if x)

        def item_view(self, data: dict):
            if "title" in data:
                return Text(str(data["title"]), style=Style(bold=True))
            r = data["row"]
            if r.get("block"):
                return block_view(r["block"])
            link = r.get("link") or {}
            href = link.get("href") if isinstance(link.get("href"), str) and link["href"].startswith(("http://", "https://")) else None
            cells = cut(shown(row_line(r, data["depth"], r["key"] if data["focused"] else None), data["level"]), data["width"])
            return self.cells_text(cells, href)

        def scroll_to_focus(self) -> None:
            for _, _, widget in self.drawn["main"]:
                if "focused" in widget.classes:
                    self.screen.query_one("#main", VerticalScroll).scroll_to_widget(widget, animate=False)
                    return

    return SupersprintApp(session)


def run(session) -> None:
    """Run the terminal UI over `session` until Ctrl+Q or Ctrl+C."""
    make_app(session).run()
