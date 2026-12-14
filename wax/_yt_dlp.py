"""Run bundled yt-dlp without putting SoundCloud credentials in process arguments."""

import sys

import yt_dlp

from .auth import load_token


def main() -> int:
    try:
        token = load_token()
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    args = ["--ignore-config", "--use-extractors", "soundcloud.*,generic"]
    if token:
        args.extend(["--username=oauth", f"--password={token}"])
    yt_dlp.main([*args, *sys.argv[1:]])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
