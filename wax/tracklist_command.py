import argparse
import sys

from .soundcloud import add_download_options, download_tracks


def register(subparsers) -> None:
    parser = subparsers.add_parser("1001", help="Download SoundCloud tracks linked in a 1001Tracklists set")
    parser.add_argument("link", help="1001Tracklists set URL")
    add_download_options(parser)
    parser.add_argument("--links-only", action="store_true", help="print the attached SoundCloud URLs")
    parser.set_defaults(run=run)


def run(args: argparse.Namespace) -> int:
    # Keep browser dependencies local to the subcommand that needs them.
    from .tracklists import collect_tracks, tracklist_url

    try:
        url = tracklist_url(args.link)
    except ValueError as exc:
        raise RuntimeError(str(exc)) from exc
    print("Reading 1001Tracklists. Complete verification in Chromium if prompted.", file=sys.stderr, flush=True)
    tracks, failures = collect_tracks(url)
    for failure in failures:
        print(f"Warning: {failure}.", file=sys.stderr)
    if not tracks:
        message = "Could not resolve any SoundCloud links." if failures else "No SoundCloud links attached to tracks in this set."
        print(message, file=sys.stderr)
        return int(bool(failures))
    print(f"Found {len(tracks)} unique SoundCloud links.", file=sys.stderr)
    if args.links_only:
        print(*(track.url for track in tracks), sep="\n")
        return int(bool(failures))
    result = download_tracks(
        tracks, args.output_dir.expanduser().resolve(), args.format, youtube_fallback=not args.no_youtube_fallback,
        force=args.force,
    )
    return int(bool(result or failures))
