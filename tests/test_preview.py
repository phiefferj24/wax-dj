import asyncio
import json
import subprocess
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch

from wax.catalog import DownloadTrack
from wax.preview import TrackPreview, play_clip
from wax.soundcloud import FINISHED_AUDIO_PREFIX, FULL_AUDIO_FORMAT, CachedAudio, download_tracks


class PreviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_toggle_plays_thirty_seconds_and_stops_the_active_preview(self):
        playing = asyncio.Event()
        stopped = asyncio.Event()
        app = Mock(create_background_task=asyncio.create_task)
        track = DownloadTrack("https://soundcloud.com/artist/first", "First")
        preview = TrackPreview(Path("unused"), "mp3", youtube_fallback=True)
        preview.cached[track.url] = CachedAudio(Path("first.mp3"))

        async def play(player, path):
            playing.set()
            try:
                await asyncio.Future()
            finally:
                stopped.set()

        with (
            patch("wax.preview.shutil.which", return_value="ffplay"),
            patch("wax.preview._play_cached", side_effect=play) as player,
        ):
            preview.toggle(app, track)
            await asyncio.wait_for(playing.wait(), timeout=1)
            self.assertIn("Previewing up to 30s · First", preview.status)
            preview.toggle(app, track)
            with self.assertRaises(asyncio.CancelledError):
                await preview._task
            self.assertTrue(stopped.is_set())
            self.assertEqual(preview.status, "Preview stopped.")
            player.assert_awaited_once_with("ffplay", Path("first.mp3"))

    async def test_youtube_preview_is_reused_and_unselected_audio_is_discarded(self):
        track = DownloadTrack("https://soundcloud.com/artist/song", "Song", "Artist", 125)
        youtube_id = "aaaaaaaaaaa"
        transfer_urls = []

        async def run(command, timeout=None):
            url = command[-1]
            if url.startswith("ytsearch"):
                entries = [{"id": youtube_id, "title": "Song", "channel": "Artist", "duration": 125}]
                return subprocess.CompletedProcess(command, 0, json.dumps({"entries": entries}), "")
            transfer_urls.append(url)
            folder = Path(command[command.index("--paths") + 1])
            if url == track.url:
                (folder / "song.webp").touch()
                return subprocess.CompletedProcess(command, 1, "", "ERROR: This video is DRM protected")
            self.assertEqual(list(folder.iterdir()), [])
            path = folder / "song.wav"
            path.write_bytes(b"full length cached audio")
            return subprocess.CompletedProcess(command, 0, f"{FINISHED_AUDIO_PREFIX}{json.dumps(str(path))}", "")

        with TemporaryDirectory() as temp:
            root = Path(temp) / "cache"
            root.mkdir()
            discard = root / "unselected" / "discard.wav"
            discard.parent.mkdir()
            discard.touch()
            preview = TrackPreview(root, "wav", youtube_fallback=True)
            preview.cached["unselected"] = CachedAudio(discard)
            with patch("wax.preview._run", side_effect=run), patch("wax.preview.require_ffmpeg"):
                audio = await preview._prepare(track, "Song", Mock())
            self.assertTrue(audio.from_youtube)
            self.assertEqual(transfer_urls, [track.url, f"https://www.youtube.com/watch?v={youtube_id}"])
            preview.keep_selected({track.url})
            self.assertFalse(discard.exists())
            output = Path(temp) / "crate"
            with patch("wax.soundcloud._download_one") as download, patch("wax.soundcloud.console.print"), patch("builtins.print"):
                self.assertEqual(download_tracks([track], output, "wav", cached=preview.cached), 0)
                download.assert_not_called()
            self.assertEqual((output / "song.wav").read_bytes(), b"full length cached audio")
        self.assertFalse(root.exists())

    async def test_stopping_a_fetch_discards_its_partial_file(self):
        fetching = asyncio.Event()
        track = DownloadTrack("https://soundcloud.com/artist/song", "Song", "Artist")

        async def partial(url, folder):
            (folder / "unfinished.part").touch()
            fetching.set()
            await asyncio.Future()

        with TemporaryDirectory() as temp:
            root = Path(temp)
            preview = TrackPreview(root, "wav", youtube_fallback=True)
            with patch.object(preview, "_fetch", side_effect=partial), patch("wax.preview.require_ffmpeg"):
                task = asyncio.create_task(preview._prepare(track, "Song", Mock()))
                await asyncio.wait_for(fetching.wait(), timeout=1)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            self.assertFalse(preview.cached)
            self.assertFalse(list(root.iterdir()))

    async def test_existing_audio_can_be_previewed_without_downloading(self):
        track = DownloadTrack("https://api.soundcloud.com/tracks/70", "Song")
        with TemporaryDirectory() as temp:
            output = Path(temp)
            file = output / "Song [70].mp3"
            file.write_bytes(b"audio")
            preview = TrackPreview(output, "mp3", youtube_fallback=True, existing={"70": file})
            with (
                patch("wax.preview.shutil.which", return_value="ffplay"),
                patch("wax.preview._play_cached") as play,
                patch.object(preview, "_prepare") as fetch,
            ):
                await preview._play(track, Mock())
            play.assert_awaited_once_with("ffplay", file)
            fetch.assert_not_called()
            preview.keep_selected(set())
            self.assertTrue(file.is_file())

    async def test_clip_uses_the_download_format_and_pipes_only_thirty_seconds(self):
        commands = {}

        @asynccontextmanager
        async def process(command, **kwargs):
            commands[command[0]] = command
            yield Mock(returncode=0, communicate=AsyncMock(return_value=(None, b"")))

        with patch("wax.preview._process", new=process):
            await play_clip(["yt-dlp"], "ffplay", "https://soundcloud.com/artist/track")
        downloader = commands["yt-dlp"]
        self.assertEqual(downloader[downloader.index("--format") + 1], f"{FULL_AUDIO_FORMAT}/best*")
        self.assertEqual(downloader[downloader.index("--download-sections") + 1], "*0-30")
        self.assertEqual(downloader[downloader.index("--output") + 1], "-")
        player = commands["ffplay"]
        self.assertEqual(player[player.index("-t") + 1], "30")
        self.assertIn("pipe:0", player)
