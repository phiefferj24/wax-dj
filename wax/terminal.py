import shutil
import sys
import time

from prompt_toolkit.application import Application
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import HSplit, Layout
from prompt_toolkit.styles import Style
from prompt_toolkit.widgets import CheckboxList, Frame, Label, RadioList
from rich.console import Console
from rich.progress import BarColumn, Progress, TextColumn, TimeElapsedColumn
from rich.table import Table
from rich.text import Text

from .catalog import DownloadTrack
from .rate_limit import duration, wait

console = Console(stderr=True, markup=False, highlight=False)


def terminal_text(value: str) -> str:
    return " ".join("".join(char if char.isprintable() else " " for char in value).split())


def _fit(value: str, width: int) -> str:
    text = Text(terminal_text(value))
    text.truncate(width, overflow="ellipsis", pad=True)
    return text.plain


def _columns() -> tuple[int, int, int]:
    available = shutil.get_terminal_size().columns - 12
    genre = min(22, max(9, available // 5))
    likes = 12
    return max(10, available - genre - likes - 3), genre, likes


def _likes(track) -> str:
    return f"{track.likes:,}" if track.likes is not None else "—"


def _picker(title, items, header=None, *, multiple, preview=None):
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise RuntimeError("Open an interactive terminal for the picker, or pass --list or --all.")
    widget = (
        CheckboxList(items, select_character="✓") if multiple
        else RadioList(items, select_on_focus=True, show_cursor=False)
    )
    keys = KeyBindings()

    @keys.add("enter", eager=True)
    def confirm(event):
        event.app.exit(result=widget.current_values if multiple else widget.current_value)

    @keys.add("escape", eager=True)
    @keys.add("c-c", eager=True)
    def cancel(event):
        event.app.exit(result=None)

    if preview:
        @keys.add("p", eager=True)
        @keys.add("P", eager=True)
        def toggle_preview(event):
            # CheckboxList exposes checked values separately from its highlighted row.
            track = widget.values[widget._selected_index][0]
            preview.toggle(event.app, DownloadTrack(track.url, track.title, track.artist, track.duration))

    def footer():
        if multiple:
            play = "   P Play/Stop" if preview else ""
            return f" {len(widget.current_values)} selected   ↑↓ Move   Space Toggle{play}   Enter Download   Esc Cancel"
        return " ↑↓ Move   Enter Choose   Esc Cancel"

    body = [Label(header, style="class:heading", wrap_lines=False)] if header else []
    body.append(widget)
    if preview:
        body.append(Label(lambda: f" {preview.status}", style="class:footer", wrap_lines=False))
    body.append(Label(footer, style="class:footer"))
    layout = Layout(Frame(HSplit(body), title=terminal_text(title)), focused_element=widget)
    style = Style.from_dict({
        "frame.border": "#52748a",
        "frame.label": "#6ff2cd bold",
        "heading": "#9ddcf4 bold",
        "footer": "#9ddcf4",
        "checkbox-selected": "bg:#234153 #ffffff bold",
        "checkbox-checked": "#6ff2cd",
        "radio-selected": "bg:#234153 #ffffff bold",
        "radio-checked": "#6ff2cd",
        "track.genre": "#9ddcf4",
        "track.likes": "#f6cd83",
    })
    return Application(layout=layout, key_bindings=keys, style=style, full_screen=True).run()


def choose_tracks(title, tracks, *, preview=None):
    name_width, genre_width, likes_width = _columns()
    rows = []
    for i, track in enumerate(tracks, 1):
        rows.append((track, [
            ("", f"{i:>3} " + _fit(track.title, name_width - 4)),
            ("class:track.genre", "  " + _fit(track.genre or "—", genre_width)),
            ("class:track.likes", " " + _likes(track).rjust(likes_width)),
        ]))
    header = f"        {_fit('TRACK', name_width - 4)}  {_fit('GENRE', genre_width)} {'LIKES':>{likes_width}}"
    selected = _picker(title, rows, header, multiple=True, preview=preview) or []
    return [track for track in tracks if track in selected]


def choose_artist(artists):
    items = [
        (artist, _fit(f"{artist.name}  ·  {artist.url.split('/')[-1]}  ·  {artist.followers:,} followers",
                      max(20, shutil.get_terminal_size().columns - 12)))
        for artist in artists
    ]
    return _picker("Choose a SoundCloud artist", items, multiple=False)


def show_tracks(title, tracks) -> None:
    table = Table(title=Text(terminal_text(title)), show_lines=False, header_style="bold cyan")
    table.add_column("#", justify="right", style="dim", no_wrap=True)
    table.add_column("Track", ratio=3)
    table.add_column("Genre", ratio=1, style="cyan")
    table.add_column("Likes", justify="right", no_wrap=True, style="yellow")
    for i, track in enumerate(tracks, 1):
        table.add_row(str(i), Text(terminal_text(track.title)), Text(terminal_text(track.genre or "—")), _likes(track))
    Console(markup=False).print(table)


class DownloadProgress(Progress):
    def __init__(self, total: int):
        super().__init__(
            TextColumn("{task.description}", markup=False), BarColumn(),
            TextColumn("{task.fields[status]}", markup=False), TimeElapsedColumn(),
            console=console, transient=True, disable=not console.is_terminal,
        )
        self.count = total
        self.batch = self.add_task("Download queue", total=total, status=f"0/{total} tracks")
        self.title = ""
        self.track = self.add_task("", total=100, status="", visible=False)

    def start_track(self, index: int, title: str) -> None:
        self.title = terminal_text(title)
        self.update(self.track, description=self.title, completed=0, status="Resolving audio", visible=True)
        if self.disable:
            self.console.print(f"[{index}/{self.count}] {self.title}", soft_wrap=True)

    def received_title(self, title: str) -> None:
        self.title = terminal_text(title)
        self.update(self.track, description=self.title)

    def downloading(self, percent: float, speed: str) -> None:
        self.update(self.track, completed=percent, status=f"{percent:5.1f}% {terminal_text(speed)}")

    def converting(self) -> None:
        self.update(self.track, completed=100, status="Converting audio")

    def finish_track(self, index: int, failed: int) -> None:
        status = f"{index}/{self.count} tracks"
        if failed:
            status += f" · {failed} failed"
        self.update(self.batch, completed=index, status=status)

    def pause(self, seconds: float, reason: str) -> None:
        if self.disable:
            wait(seconds, reason)
            return
        until = time.monotonic() + seconds
        self.update(self.track, description=reason, total=seconds, completed=0)
        while (remaining := until - time.monotonic()) > 0:
            self.update(self.track, status=f"Resuming in {duration(remaining)}", completed=seconds - remaining)
            time.sleep(min(1, remaining))
        self.update(self.track, description=self.title, total=100, completed=0, status="Retrying")
