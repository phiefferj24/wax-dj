import json
import os
import re
import shutil
import signal
import subprocess
import sys
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, unquote, urlsplit

from yt_dlp import YoutubeDL

from . import youtube
from .auth import load_token, oauth_options
from .catalog import Catalog, DownloadTrack, download_metadata
from .rate_limit import (
    MAX_RATE_RETRIES,
    RATE_LIMIT,
    WINDOW,
    DownloadBudget,
    RateLimited,
    SoundCloudRetries,
    retry_delay,
)
from .soundcloud_urls import resolve_share_url, resource_kind, soundcloud_url, track_url
from .terminal import DownloadProgress, console

AUDIO_FORMATS = ("mp3", "wav", "flac", "m4a", "opus", "ogg", "vorbis")
FULL_AUDIO_FORMAT = "best*[format_id!*=preview]"
FINISHED_AUDIO_PREFIX = "wax:audio:"
NO_INTERNAL_RETRIES = [
    "--retries", "0", "--extractor-retries", "0", "--fragment-retries", "0",
    "--socket-timeout", "30",
]


@dataclass(frozen=True)
class DownloadFailure:
    reason: str
    title: str | None = None
    local: bool = False


@dataclass(frozen=True)
class CachedAudio:
    path: Path
    from_youtube: bool = False

    def save(self, output_dir: Path, *, destination: Path | None = None, force: bool = False) -> None:
        destination = destination or output_dir / self.path.name
        if force:
            with TemporaryDirectory(prefix=".wax-save-", dir=output_dir) as temp:
                replacement = Path(temp) / self.path.name
                shutil.copyfile(self.path, replacement)
                replacement.replace(destination)
            return
        try:
            os.link(self.path, destination)
            return
        except FileExistsError:
            if destination.is_file():
                return
            raise
        except OSError:
            pass

        # USB drives and separate volumes can require a copy. Keep no-overwrite semantics.
        with self.path.open("rb") as source:
            try:
                output = destination.open("xb")
            except FileExistsError:
                if destination.is_file():
                    return
                raise
            try:
                with output:
                    shutil.copyfileobj(source, output)
            except BaseException:
                destination.unlink(missing_ok=True)
                raise


def add_download_options(parser) -> None:
    parser.add_argument(
        "-o", "--output-dir", type=Path, default=Path.cwd(),
        help="output directory (default: current directory)",
    )
    parser.add_argument(
        "-f", "--format", choices=AUDIO_FORMATS, type=str.lower, default="mp3",
        help="audio format (default: mp3)",
    )
    parser.add_argument("--no-youtube-fallback", action="store_true", help="only download from SoundCloud")
    parser.add_argument("--force", action="store_true", help="replace existing audio after a successful download")


def downloader_command() -> list[str]:
    return [sys.executable, "-m", "wax._yt_dlp"]


def playlist_tracks(url: str) -> tuple[list[DownloadTrack], int]:
    """Expand a playlist without opening any of its audio streams."""
    command = downloader_command() + [
        *NO_INTERNAL_RETRIES, "--yes-playlist", "--flat-playlist", "--simulate",
        "--dump-single-json", "--", url,
    ]

    def read_metadata():
        result = subprocess.run(
            command, stdin=subprocess.DEVNULL, capture_output=True,
            text=True, errors="replace",
        )
        if RATE_LIMIT.search(result.stderr):
            raise RateLimited(retry_delay(result.stderr))
        if result.returncode:
            raise RuntimeError("Could not read the SoundCloud link. Check that it opens in SoundCloud.")
        for line in reversed(result.stdout.splitlines()):
            if line.startswith("{"):
                try:
                    data = json.loads(line)
                except ValueError:
                    continue
                if isinstance(data, dict) and data.get("extractor_key"):
                    return data
        raise RuntimeError("yt-dlp did not return SoundCloud metadata.")

    try:
        data = SoundCloudRetries().run(read_metadata)
    except RateLimited as exc:
        raise RuntimeError("SoundCloud kept rate-limiting the link lookup. Try again later.") from exc

    extractor = data["extractor_key"]
    if extractor not in {"SoundcloudSet", "SoundcloudPlaylist"}:
        raise RuntimeError("Provide a SoundCloud track or playlist link.")
    entries = data.get("entries") or []
    tracks = {}
    skipped = 0
    for entry in entries:
        if not entry:
            skipped += 1
            continue
        link = track_url(entry.get("url") or entry.get("webpage_url") or "")
        track_id = str(entry["id"]) if entry.get("id") else None
        if not link and track_id and track_id.isdecimal():
            link = f"https://api.soundcloud.com/tracks/{track_id}"
        if link:
            tracks.setdefault(link, DownloadTrack(
                link, entry.get("title"), entry.get("artist") or entry.get("uploader"), id=track_id,
            ))
        else:
            skipped += 1
    return list(tracks.values()), skipped


def tracks_for_download(value: str) -> tuple[list[DownloadTrack], int]:
    url = soundcloud_url(value)
    if not url:
        raise RuntimeError("Provide a SoundCloud track or playlist link.")
    url = resolve_share_url(url)
    kind = resource_kind(url)
    if kind == "track":
        return [DownloadTrack(url)], 0
    if kind == "playlist":
        return playlist_tracks(url)
    raise RuntimeError("Provide a SoundCloud track or playlist link.")


def audio_failure_reason(output: str) -> str | None:
    # Report known errors without exposing account headers or signed media URLs.
    message = output.casefold()
    if "provided authorization token is invalid" in message:
        return "SoundCloud rejected the saved sign-in. Run wax setup to sign in again"
    if "could not read the saved soundcloud sign-in" in message:
        return "unlock your system credential store to use the saved SoundCloud sign-in"
    if "drm protected" in message:
        return "yt-dlp reported DRM-protected audio"
    if "Requested format is not available" in output:
        return "no full-length audio available"
    status = re.search(r"\bHTTP(?: Error)?\s+(\d{3})\b", output)
    return f"HTTP {status[1]}" if status else None


def download_failure(output: str, title: str | None = None) -> DownloadFailure:
    if re.search(r"postprocessing:|no space left on device|unable to open for writing|permission denied", output, re.I):
        return DownloadFailure("could not write or convert the audio", title, local=True)
    return DownloadFailure(audio_failure_reason(output) or "yt-dlp could not finish this track", title)


def _transfer_audio(
    command: list[str], url: str, display: DownloadProgress, retries: SoundCloudRetries | None = None,
) -> str | DownloadFailure:
    diagnostics = []
    limited = False
    extracted_title = None
    finished_audio = ""
    posix = os.name == "posix"
    with subprocess.Popen(
        [*command, "--", url], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True, errors="replace", bufsize=1, start_new_session=posix,
    ) as process:
        try:
            for raw_line in process.stdout:
                line = raw_line.strip()
                if line.startswith("wax:title:"):
                    try:
                        title = json.loads(line.removeprefix("wax:title:"))
                    except ValueError:
                        continue
                    if isinstance(title, str):
                        extracted_title = title
                        display.received_title(title)
                elif match := re.fullmatch(r"wax:download:\s*(\d+(?:\.\d+)?)%\s*\|\s*(.*)", line):
                    display.downloading(float(match[1]), match[2])
                elif line == "wax:converting":
                    display.converting()
                elif line.startswith(FINISHED_AUDIO_PREFIX):
                    finished_audio = line.removeprefix(FINISHED_AUDIO_PREFIX)
                elif RATE_LIMIT.search(line) or re.search(r"retry-after:|x-ratelimit-reset:", line, re.I):
                    limited |= bool(RATE_LIMIT.search(line))
                    diagnostics.append(line)
                elif line.startswith(("ERROR:", "WARNING:")):
                    diagnostics.append(line)
            code = process.wait()
        except KeyboardInterrupt:
            # FFmpeg can still be writing when the user cancels the run.
            with suppress(ProcessLookupError):
                if posix:
                    os.killpg(process.pid, signal.SIGKILL)
                else:
                    process.kill()
            process.wait()
            raise

    output = "\n".join(diagnostics)
    if limited:
        delay = retry_delay(output)
        if code:
            raise RateLimited(delay)
        # Some stream variants can be throttled even when a fallback successfully downloads.
        if retries:
            retries.defer(delay or WINDOW)
    if code == 0:
        return finished_audio
    return download_failure(output, extracted_title)


def _lookup_title(track: DownloadTrack, *, require_id: bool = False) -> DownloadTrack:
    if track.title and track.artist and (track.soundcloud_id or not require_id):
        return track
    try:
        options = {"quiet": True, "no_warnings": True, "socket_timeout": 15, **oauth_options(load_token())}
        with YoutubeDL(options) as downloader:
            item = Catalog(downloader).resolve(resolve_share_url(track.url))
            metadata = download_metadata(track.url, item)
            return replace(
                track, title=metadata.title or track.title, artist=metadata.artist or track.artist,
                duration=metadata.duration or track.duration, id=metadata.id or track.id,
            )
    except RuntimeError:
        # Removed tracks can still have a useful title and artist in their permalink.
        path = urlsplit(track.url)
        if path.hostname == "soundcloud.com":
            parts = unquote(path.path).strip("/").split("/")
            if len(parts) >= 2:
                return replace(track, title=track.title or parts[1].replace("-", " "),
                               artist=track.artist or parts[0].replace("-", " "))
        return track


def require_ffmpeg() -> None:
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        raise RuntimeError("Install FFmpeg (ffmpeg and ffprobe) to convert audio.")


def _audio_suffix(audio_format: str) -> str:
    return ".ogg" if audio_format == "vorbis" else f".{audio_format}"


def existing_audio(directory: Path, audio_format: str) -> dict[str, Path]:
    if not directory.is_dir():
        return {}
    suffix = _audio_suffix(audio_format)
    files = {}
    for path in sorted(directory.iterdir()):
        if path.suffix.lower() == suffix and (match := re.search(r" \[([a-zA-Z0-9_-]+)\]$", path.stem)):
            if path.is_file():
                files.setdefault(match[1], path)
    return files


def finished_audio_path(value: str, directory: Path, audio_format: str) -> Path | None:
    if not value:
        return None
    try:
        filename = json.loads(value)
        if not isinstance(filename, str):
            return None
        path = Path(filename).resolve(strict=True)
        if (
            path.parent == directory.resolve() and path.suffix.lower() == _audio_suffix(audio_format)
            and path.is_file() and path.stat().st_size > 0
        ):
            return path
    except (ValueError, OSError, RuntimeError):
        pass
    return None


def download_command(
    output_dir: Path, audio_format: str, *, from_youtube: bool = False, progress: bool = True,
    source_id: str | None = None,
) -> list[str]:
    codec = "vorbis" if audio_format == "ogg" else audio_format
    file_id = source_id or "%(id)s"
    command = youtube.downloader_command() if from_youtube else downloader_command()
    command.extend([
        "--no-playlist", "--no-overwrites", "--no-colors", "--no-simulate",
        *NO_INTERNAL_RETRIES, "--format", "bestaudio/best" if from_youtube else FULL_AUDIO_FORMAT,
        "--extract-audio", "--audio-format", codec, "--audio-quality", "0", "--embed-metadata",
        "--paths", str(output_dir), "--output", f"%(title).180B [{file_id}].%(ext)s",
        "--print", f"after_move:{FINISHED_AUDIO_PREFIX}%(filepath)j",
    ])
    if audio_format != "wav":
        command.append("--embed-thumbnail")
    if progress:
        command.extend([
            "--progress", "--newline", "--print", "before_dl:wax:title:%(title)j",
            "--progress-template", "download:wax:download:%(progress._percent_str)s|%(progress._speed_str)s",
            "--progress-template", "postprocess:wax:converting",
        ])
    return command


def _download_one(
    url: str, output_dir: Path, audio_format: str, display: DownloadProgress,
    *, from_youtube: bool = False, retries: SoundCloudRetries | None = None,
    source_id: str | None = None, destination: Path | None = None, force: bool = False,
) -> DownloadFailure | None:
    # Stage each attempt on the destination volume, including any cover art and partial streams.
    with TemporaryDirectory(prefix=".wax-download-", dir=output_dir) as temp:
        directory = Path(temp)
        command = download_command(directory, audio_format, from_youtube=from_youtube, source_id=source_id)
        result = _transfer_audio(command, url, display, retries)
        if isinstance(result, DownloadFailure):
            return result
        path = finished_audio_path(result, directory, audio_format)
        if path is None:
            return DownloadFailure("yt-dlp did not produce a completed audio file", local=True)
        try:
            if force:
                path.replace(destination or output_dir / path.name)
            else:
                CachedAudio(path).save(output_dir)
        except OSError:
            return DownloadFailure("could not save the completed audio", local=True)
    return None


def download_tracks(
    tracks: list[DownloadTrack], output_dir: Path, audio_format: str, *, youtube_fallback: bool = True,
    cached: dict[str, CachedAudio] | None = None, retries: SoundCloudRetries | None = None, force: bool = False,
) -> int:
    tracks = list({track.url: track for track in tracks}.values())
    if not tracks:
        return 0
    cached = cached or {}
    output_dir.mkdir(parents=True, exist_ok=True)
    existing = existing_audio(output_dir, audio_format)
    pending = []
    already_present = 0
    for track in tracks:
        local_preview = output_dir / cached[track.url].path.name if track.url in cached else None
        if local_preview is not None and local_preview.is_file():
            destination = local_preview
        else:
            if existing and not track.soundcloud_id:
                track = _lookup_title(track, require_id=True)
            destination = existing.get(track.soundcloud_id)
        if destination and not force:
            already_present += 1
        else:
            pending.append((track, destination))
    if not pending:
        print(f"{already_present} of {len(tracks)} tracks already present in {output_dir}.")
        return 0
    if any(track.url not in cached for track, _ in pending):
        require_ffmpeg()
    display = DownloadProgress(len(pending))
    retries = retries or SoundCloudRetries(budget=DownloadBudget())
    retries.pause = display.pause
    successful = already_present
    failed = 0
    youtube_count = 0
    reused_count = 0
    completed_ids = set()
    with display:
        for index, (track, destination) in enumerate(pending, 1):
            display.start_track(index, track.title or track.url.split("?")[0])
            source_id = track.soundcloud_id
            if source_id in completed_ids:
                already_present += 1
                successful += 1
                display.finish_track(index, failed)
                continue
            if audio := cached.get(track.url):
                try:
                    audio.save(output_dir, destination=destination, force=force)
                except OSError:
                    console.print(f"  Could not save the cached audio for {display.title}.", style="yellow")
                    failed += 1
                else:
                    successful += 1
                    reused_count += 1
                    youtube_count += int(audio.from_youtube)
                    if source_id:
                        completed_ids.add(source_id)
                display.finish_track(index, failed)
                continue
            try:
                problem = retries.run(
                    lambda: _download_one(
                        track.url, output_dir, audio_format, display, retries=retries,
                        destination=destination, force=force,
                    )
                )
            except RateLimited as exc:
                raise RuntimeError(
                    f"SoundCloud kept rate-limiting this run after {MAX_RATE_RETRIES} retries. "
                    f"{successful} of {len(tracks)} tracks finished in {output_dir}. Try again later."
                ) from exc
            if problem and youtube_fallback and not problem.local:
                console.print(f"  SoundCloud unavailable ({problem.reason}). Looking on YouTube…", style="yellow")
                details = _lookup_title(replace(track, title=problem.title or track.title))
                source_id = details.soundcloud_id
                try:
                    match = youtube.find_match(details)
                    if match:
                        display.start_track(index, f"YouTube · {match.title}")
                        youtube_id = parse_qs(urlsplit(match.url).query).get("v", [""])[0]
                        older_file = existing.get(youtube_id)
                        if older_file and older_file.is_file() and not force:
                            already_present += 1
                            problem = None
                        else:
                            problem = _download_one(
                                match.url, output_dir, audio_format, display, from_youtube=True,
                                source_id=source_id, destination=destination or older_file, force=force,
                            )
                            if problem is None:
                                youtube_count += 1
                    else:
                        problem = DownloadFailure(f"{problem.reason}. No reliable YouTube match")
                except RateLimited:
                    problem = DownloadFailure("YouTube rate-limited requests. Try again later")
                    youtube_fallback = False
                except RuntimeError as exc:
                    problem = DownloadFailure(f"{problem.reason}. {exc}")
            if problem:
                failed += 1
                console.print(f"  Download failed for {display.title} ({problem.reason}).", style="yellow", soft_wrap=True)
            else:
                successful += 1
                if source_id:
                    completed_ids.add(source_id)
            display.finish_track(index, failed)
    fallback_summary = f" {youtube_count} from YouTube." if youtube_count else ""
    cache_summary = f" {reused_count} reused from preview." if reused_count else ""
    existing_summary = f" {already_present} already present." if already_present else ""
    print(f"{successful} of {len(tracks)} tracks ready in {output_dir}. {failed} failed."
          f"{existing_summary}{fallback_summary}{cache_summary}")
    return int(failed > 0)
