import asyncio
import os
import re
import shutil
import signal
import subprocess
import time
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from tempfile import mkdtemp

from . import youtube
from .catalog import DownloadTrack
from .rate_limit import RATE_LIMIT, WINDOW, DownloadBudget, RateLimited, SoundCloudRetries, duration, retry_delay
from .soundcloud import (
    FINISHED_AUDIO_PREFIX, FULL_AUDIO_FORMAT, NO_INTERNAL_RETRIES, CachedAudio, DownloadFailure,
    audio_failure_reason, download_command, download_failure, downloader_command, finished_audio_path,
    has_audio, require_ffmpeg,
)
from .terminal import terminal_text

PREVIEW_SECONDS = 30


@asynccontextmanager
async def _process(command: list[str], *, stdin, stdout):
    # yt-dlp can spawn FFmpeg. Stop the whole process group.
    posix = os.name == "posix"
    launch = asyncio.create_task(asyncio.create_subprocess_exec(
        *command, stdin=stdin, stdout=stdout, stderr=asyncio.subprocess.PIPE,
        start_new_session=posix,
    ))
    process = None
    try:
        process = await asyncio.shield(launch)
        yield process
    finally:
        if process is None:
            with suppress(OSError):
                process = await asyncio.shield(launch)
        if process and process.returncode is None:
            with suppress(ProcessLookupError):
                if posix:
                    os.killpg(process.pid, signal.SIGKILL)
                else:
                    process.kill()
            await process.communicate()


async def play_clip(downloader: list[str], ffplay: str, track_url: str) -> None:
    source_command = [
        *downloader, *NO_INTERNAL_RETRIES, "--no-playlist", "--no-simulate",
        "--quiet", "--no-progress", "--no-embed-thumbnail", "--no-embed-metadata",
        "--format", f"{FULL_AUDIO_FORMAT}/best*",
        "--download-sections", f"*0-{PREVIEW_SECONDS}", "--output", "-", "--", track_url,
    ]
    player_command = [
        ffplay, "-loglevel", "error", "-nodisp", "-autoexit", "-noinfbuf", "-vn",
        "-t", str(PREVIEW_SECONDS), "-i", "pipe:0",
    ]
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb") as reader, os.fdopen(write_fd, "wb") as writer:
        async with _process(player_command, stdin=reader, stdout=asyncio.subprocess.DEVNULL) as player:
            reader.close()
            async with _process(source_command, stdin=asyncio.subprocess.DEVNULL, stdout=writer) as source:
                writer.close()
                (_, source_errors), (_, player_errors) = await asyncio.wait_for(
                    asyncio.gather(source.communicate(), player.communicate()), timeout=PREVIEW_SECONDS + 45,
                )

    source_error = source_errors.decode(errors="replace")
    player_error = player_errors.decode(errors="replace")
    if RATE_LIMIT.search(source_error):
        raise RateLimited(retry_delay(source_error))
    if re.search(r"SDL_OpenAudio|audio device|audio output", player_error, re.I):
        raise RuntimeError("ffplay could not open your audio output for the preview.")
    if source.returncode:
        reason = audio_failure_reason(source_error)
        detail = f" ({reason})" if reason else ""
        raise RuntimeError(f"Could not fetch SoundCloud audio for the preview{detail}.")
    if player.returncode or player_error:
        raise RuntimeError("ffplay could not play the preview audio.")


async def _run(command: list[str], timeout: float | None = None) -> subprocess.CompletedProcess[str]:
    async with _process(command, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE) as process:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
    return subprocess.CompletedProcess(
        command, process.returncode, stdout.decode(errors="replace"), stderr.decode(errors="replace"),
    )


async def _play_cached(ffplay: str, path: Path) -> None:
    result = await _run([
        ffplay, "-loglevel", "error", "-nodisp", "-autoexit", "-vn",
        "-t", str(PREVIEW_SECONDS), "-i", str(path),
    ], timeout=PREVIEW_SECONDS + 15)
    if re.search(r"SDL_OpenAudio|audio device|audio output", result.stderr, re.I):
        raise RuntimeError("ffplay could not open your audio output for the preview.")
    if result.returncode or result.stderr:
        raise RuntimeError("ffplay could not play the cached audio.")


class TrackPreview:
    def __init__(
        self, directory: Path, audio_format: str, *, youtube_fallback: bool, existing: dict[str, Path] | None = None,
    ):
        self.directory = directory
        self.audio_format = audio_format
        self.youtube_available = youtube_fallback
        self.existing = existing or {}
        self.cached: dict[str, CachedAudio] = {}
        self._budget = DownloadBudget()
        self.retries = SoundCloudRetries(budget=self._budget)
        self.status = ""
        self._task: asyncio.Task | None = None

    def keep_selected(self, urls: set[str]) -> None:
        for url in self.cached.keys() - urls:
            shutil.rmtree(self.cached.pop(url).path.parent, ignore_errors=True)

    def toggle(self, app, track: DownloadTrack) -> None:
        if self._task and not self._task.done():
            if self.status != "Stopping preview…":
                self.status = "Stopping preview…"
                self._task.cancel()
            return
        self.status = "Loading preview…"
        self._task = app.create_background_task(self._play(track, app.invalidate))

        def finished(task):
            if self._task is task and task.cancelled():
                self.status = "Preview stopped."
            app.invalidate()

        self._task.add_done_callback(finished)

    def _reserve_soundcloud(self) -> None:
        remaining = self.retries.cooldown_until - time.monotonic()
        if remaining <= 0:
            remaining = self._budget.reserve()
        if remaining > 0:
            raise RateLimited(remaining)

    async def _fetch(
        self, url: str, folder: Path, *, from_youtube: bool = False, source_id: str | None = None,
    ) -> CachedAudio | DownloadFailure:
        command = download_command(folder, self.audio_format, from_youtube=from_youtube, progress=False, source_id=source_id)
        result = await _run([*command, "--no-progress", "--", url])
        diagnostics = f"{result.stdout}\n{result.stderr}"
        if RATE_LIMIT.search(diagnostics):
            delay = retry_delay(diagnostics)
            if result.returncode:
                raise RateLimited(delay)
            if not from_youtube:
                self.retries.defer(delay or WINDOW)
        if result.returncode:
            return download_failure(diagnostics)

        for line in result.stdout.splitlines():
            if line.startswith(FINISHED_AUDIO_PREFIX):
                path = finished_audio_path(line.removeprefix(FINISHED_AUDIO_PREFIX), folder, self.audio_format)
                if path is not None:
                    return CachedAudio(path, from_youtube)
        return DownloadFailure("yt-dlp did not finish a preview file", local=True)

    async def _youtube_preview(self, track: DownloadTrack, folder: Path, title: str, redraw):
        seen = set()
        audio = None
        for command in youtube.search_commands(track):
            for match in youtube.search_results(track, await _run(command, timeout=35)):
                if match.url in seen:
                    continue
                seen.add(match.url)
                self.status = f"Fetching YouTube track for preview · {title}"
                redraw()
                shutil.rmtree(folder)
                folder.mkdir()
                audio = await self._fetch(match.url, folder, from_youtube=True, source_id=track.soundcloud_id)
                if isinstance(audio, CachedAudio) or not audio.video_unavailable or len(seen) == youtube.MAX_VIDEO_ATTEMPTS:
                    return audio
        return audio

    async def _prepare(self, track: DownloadTrack, title: str, redraw) -> CachedAudio | None:
        require_ffmpeg()
        self._reserve_soundcloud()
        folder = Path(mkdtemp(dir=self.directory))
        try:
            self.status = f"Fetching track for preview · {title}"
            redraw()
            audio = await self._fetch(track.url, folder)
            if isinstance(audio, DownloadFailure):
                soundcloud_failure = audio
                if self.youtube_available and not audio.local:
                    self.status = f"Looking on YouTube · {title}"
                    redraw()
                    try:
                        fallback = await self._youtube_preview(track, folder, title, redraw)
                        if isinstance(fallback, DownloadFailure):
                            audio = DownloadFailure(f"YouTube download failed ({fallback.reason})")
                        elif fallback is not None:
                            audio = fallback
                        else:
                            audio = DownloadFailure(f"{audio.reason}. No reliable YouTube match")
                    except RateLimited:
                        self.youtube_available = False
                        audio = DownloadFailure("YouTube rate-limited previews. Try again later")
                    except (RuntimeError, asyncio.TimeoutError):
                        audio = DownloadFailure("YouTube search or download failed")
                if isinstance(audio, DownloadFailure):
                    if soundcloud_failure.reason == "no full-length audio available":
                        # A SoundCloud snippet is playable, but it can't fill a download.
                        return None
                    raise RuntimeError(f"Preview unavailable · {audio.reason}")
            self.cached[track.url] = audio
            return audio
        finally:
            if track.url not in self.cached:
                shutil.rmtree(folder, ignore_errors=True)

    async def _play(self, track: DownloadTrack, redraw) -> None:
        try:
            ffplay = shutil.which("ffplay")
            if not ffplay:
                raise RuntimeError("Audio previews require ffplay on your PATH.")
            title = terminal_text(track.title or "Track")
            existing = self.existing.get(track.soundcloud_id)
            if existing and has_audio(existing):
                audio = CachedAudio(existing)
            else:
                audio = self.cached.get(track.url) or await self._prepare(track, title, redraw)
            source = " from YouTube" if audio and audio.from_youtube else ""
            self.status = f"Previewing up to {PREVIEW_SECONDS}s{source} · {title}"
            redraw()
            if audio:
                await _play_cached(ffplay, audio.path)
            else:
                self._reserve_soundcloud()
                await play_clip(downloader_command(), ffplay, track.url)
            self.status = "Preview finished."
        except RateLimited as exc:
            delay = exc.delay or WINDOW
            self.retries.defer(delay)
            self.status = f"SoundCloud rate limit reached. Try again in {duration(delay)}."
        except asyncio.TimeoutError:
            self.status = "The SoundCloud preview timed out."
        except OSError:
            self.status = "Could not start the SoundCloud preview."
        except RuntimeError as exc:
            self.status = str(exc)
