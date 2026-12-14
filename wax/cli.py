import argparse
import sys

from . import setup_command, soundcloud_commands, tracklist_command


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="wax", description="Tools for digging for DJ tracks")
    subparsers = parser.add_subparsers(dest="command", required=True)
    tracklist_command.register(subparsers)
    soundcloud_commands.register(subparsers)
    setup_command.register(subparsers)
    args = parser.parse_args(argv)
    try:
        return args.run(args)
    except (OSError, RuntimeError) as exc:
        print(f"wax: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130


def tracklist_main() -> int:
    return main(["1001", *sys.argv[1:]])
