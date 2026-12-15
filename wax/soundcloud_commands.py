import argparse
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from yt_dlp import YoutubeDL

from .auth import load_token, oauth_options
from .catalog import Catalog, DownloadTrack
from .preview import TrackPreview
from .rekordbox import (
    ImportOptions, add_options, archive_existing, archive_local, copy_audio, import_tracks, library_root, prepare_import,
)
from .soundcloud import add_download_options, download_tracks, existing_audio, tracks_for_download
from .terminal import choose_artist, choose_tracks, console, show_tracks


def _positive_count(value: str) -> int:
    try:
        count = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("count must be a positive integer") from exc
    if count < 1:
        raise argparse.ArgumentTypeError("count must be a positive integer")
    return count


def add_output_options(parser) -> None:
    add_download_options(parser)
    add_options(parser)


def _selection_options(parser, default: int) -> None:
    parser.add_argument("-n", "--count", type=_positive_count, default=default,
                        help=f"number of tracks to offer (default: {default})")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--list", action="store_true", help="show results without downloading")
    selection.add_argument("--all", action="store_true", help="download every result without a picker")
    add_output_options(parser)


def register(subparsers) -> None:
    direct = subparsers.add_parser("dl", help="Download a SoundCloud track or playlist")
    direct.add_argument("link", help="SoundCloud track, playlist, or share link")
    add_output_options(direct)
    direct.set_defaults(run=run_direct)

    search = subparsers.add_parser("search", help="Search SoundCloud and pick tracks to download")
    search.add_argument("query", nargs="+", help="SoundCloud search terms")
    _selection_options(search, default=20)
    search.set_defaults(run=run_search)

    edits = subparsers.add_parser("edits", help="Find and pick edits or remixes of a song")
    edits.add_argument("song", help="SoundCloud track URL or song title, optionally with the artist")
    _selection_options(edits, default=12)
    edits.set_defaults(run=run_edits)

    top = subparsers.add_parser("top", help="Pick popular tracks by a SoundCloud artist")
    top.add_argument("artist", help="artist name or SoundCloud profile URL")
    _selection_options(top, default=20)
    top.set_defaults(run=run_top)


def download_selection(
    args, tracks: list[DownloadTrack], preview: TrackPreview | None = None,
    *, set_name: str | None = None, set_artist: str | None = None, base_track: str | None = None,
) -> int:
    output = args.output_dir.expanduser().resolve()
    options = ImportOptions.from_args(args, set_name=set_name, set_artist=set_artist, base_track=base_track)
    if options:
        prepare_import(options)
    destination = options.root if options else output
    ready = {}
    if options and not args.force:
        tracks = archive_local(destination, tracks, args.format, output, args.reuse_dir)
        archive_existing(options, tracks, args.format)
    result = download_tracks(
        tracks, destination, args.format,
        youtube_fallback=preview.youtube_available if preview else not args.no_youtube_fallback,
        cached=preview.cached if preview else None, retries=preview.retries if preview else None,
        force=args.force, ready=ready if options else None,
    )
    if options and ready:
        files_by_path = {}
        for track in tracks:
            if track.url in ready:
                file = ready[track.url]
                files_by_path.setdefault(file[1], file)
        files = list(files_by_path.values())
        import_tracks(options, files)
        if output != destination and not args.library_only:
            existing = existing_audio(output, args.format)
            for track, path in files:
                try:
                    copy_audio(path, existing.get(track.soundcloud_id) or output / path.name, force=args.force)
                except OSError:
                    console.print(f"Could not save an extra output copy of {path.name}.", style="yellow")
                    result = 1
    return result


def run_direct(args) -> int:
    with console.status("Reading SoundCloud link", spinner="dots"):
        tracks, skipped = tracks_for_download(args.link)
    if skipped:
        console.print(f"Skipped {skipped} unavailable playlist entries.", style="yellow")
    if not tracks:
        console.print("No downloadable tracks found in this playlist.")
        return int(skipped > 0)
    return download_selection(args, tracks) or int(skipped > 0)


def _catalog() -> YoutubeDL:
    return YoutubeDL({
        "quiet": True, "no_warnings": True, "socket_timeout": 20, "extractor_retries": 0,
        **oauth_options(load_token()),
    })


def _check_interactive(args) -> None:
    if not (args.list or args.all or (sys.stdin.isatty() and sys.stdout.isatty())):
        raise RuntimeError("Open an interactive terminal for the picker, or pass --list or --all.")


def _select_and_download(args, title, tracks, *, base_track: str | None = None) -> int:
    if not tracks:
        console.print("No matching tracks found on SoundCloud.")
        return 0
    if args.list:
        show_tracks(title, tracks)
        return 0
    if args.all:
        return download_selection(args, [track.for_download() for track in tracks], base_track=base_track)
    with TemporaryDirectory(prefix="wax-preview-") as folder:
        output = library_root(args) if args.rekordbox else args.output_dir.expanduser().resolve()
        existing = {} if args.force else existing_audio(output, args.format)
        preview = TrackPreview(Path(folder), args.format, youtube_fallback=not args.no_youtube_fallback, existing=existing)
        chosen = choose_tracks(title, tracks, preview=preview)
        if not chosen:
            console.print("No tracks selected.")
            return 0
        preview.keep_selected({track.url for track in chosen})
        return download_selection(args, [track.for_download() for track in chosen], preview, base_track=base_track)


def run_search(args) -> int:
    query = " ".join(args.query).strip()
    if not query:
        raise RuntimeError("Provide a SoundCloud search term.")
    _check_interactive(args)
    with _catalog() as downloader, console.status("Searching SoundCloud", spinner="dots"):
        tracks = Catalog(downloader).search_tracks(query, args.count)
    return _select_and_download(args, f"Search · {query}", tracks)


def run_edits(args) -> int:
    _check_interactive(args)
    with _catalog() as downloader, console.status("Looking for SoundCloud edits", spinner="dots"):
        title, tracks = Catalog(downloader).edits(args.song, args.count)
    return _select_and_download(args, f"Edits · {title}", tracks, base_track=title)


def run_top(args) -> int:
    _check_interactive(args)
    with _catalog() as downloader:
        catalog = Catalog(downloader)
        with console.status("Finding the SoundCloud artist", spinner="dots"):
            artists = catalog.artists(args.artist)
        if not artists:
            console.print("No matching artist found on SoundCloud.")
            return 0
        if len(artists) == 1:
            artist = artists[0]
        elif args.list or args.all:
            raise RuntimeError("Several artists matched. Pass a SoundCloud profile URL to choose one.")
        else:
            artist = choose_artist(artists)
            if not artist:
                return 0
        with console.status("Ranking artist uploads by likes", spinner="dots"):
            tracks = catalog.top_tracks(artist, args.count)
    return _select_and_download(args, f"Top tracks · {artist.name}", tracks)
