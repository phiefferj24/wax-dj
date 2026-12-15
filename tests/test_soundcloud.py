import json
import subprocess
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from prompt_toolkit.application import Application
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from wax.catalog import DownloadTrack, Track
from wax.rate_limit import DownloadBudget, RateLimited, SoundCloudRetries
from wax.soundcloud import CachedAudio, DownloadFailure, audio_failure_reason, download_tracks, existing_audio, tracks_for_download
from wax.terminal import choose_tracks
from wax.tracklists import MediaLookupBlocked, collect_tracks


class SoundCloudTests(unittest.TestCase):
    def test_blocked_player_does_not_hide_later_direct_links(self):
        url = "https://www.1001tracklists.com/tracklist/abc/set.html"
        direct = "https://soundcloud.com/artist/song"
        with (
            patch("wax.tracklists.sync_playwright") as playwright,
            patch("wax.tracklists.collect_media_controls", return_value=[
                {"onclick": "MediaViewer({idObject:1,idItem:11})"},
                {"onclick": "MediaViewer({idObject:2,idItem:22})"},
                {"url": direct},
            ]),
            patch("wax.tracklists.get_media", side_effect=MediaLookupBlocked("HTTP 403")) as media,
        ):
            page = playwright.return_value.__enter__.return_value.chromium.launch.return_value.new_page.return_value
            page.url, page.goto.return_value.status, page.evaluate.return_value = url, 200, "Set"
            tracks, warnings, _ = collect_tracks(url)
        self.assertEqual(tracks, [DownloadTrack(direct)])
        self.assertEqual(len(warnings), 1)
        media.assert_called_once()

    def test_copy_on_a_drive_without_hard_links_publishes_only_complete_audio(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "cache.mp3"
            source.write_bytes(b"abc")
            destination = root / "Song [70].mp3"
            destination.touch()

            def inspect_copy(_source, staged):
                staged.write_bytes(b"a")
                self.assertEqual(existing_audio(root, "mp3"), {})
                staged.write_bytes(source.read_bytes())

            with patch("wax.soundcloud.os.link", side_effect=OSError), patch("wax.soundcloud.shutil.copy2", side_effect=inspect_copy):
                self.assertEqual(CachedAudio(source).save(root, destination=destination), destination)
            self.assertEqual(existing_audio(root, "mp3"), {"70": destination})
            self.assertEqual(destination.read_bytes(), b"abc")

    def test_permalink_and_api_url_share_the_first_successful_download(self):
        permalink = DownloadTrack("https://soundcloud.com/artist/song")
        api = DownloadTrack("https://api.soundcloud.com/tracks/70")
        for tracks in ([permalink, api], [api, permalink]):
            with self.subTest(tracks=tracks), TemporaryDirectory() as temp:
                output = Path(temp)
                ready = {}
                with (
                    patch("wax.soundcloud.require_ffmpeg"),
                    patch("wax.soundcloud.lookup_track", return_value=replace(permalink, id="70")),
                    patch("wax.soundcloud._download_one", return_value=output / "Song [70].mp3") as transfer,
                    patch("builtins.print") as summary,
                ):
                    self.assertEqual(download_tracks(tracks, output, "mp3", ready=ready), 0)
                transfer.assert_called_once()
                self.assertEqual({track.soundcloud_id for track, _ in ready.values()}, {"70"})
                self.assertIn("1 of 1 tracks ready", summary.call_args.args[0])

    def test_drm_failure_remains_distinct_from_an_invalid_token(self):
        protected = "ERROR: [soundcloud] 42: This video is DRM protected"
        expired = "WARNING: [soundcloud] Provided authorization token is invalid. Continuing as guest"
        self.assertEqual(audio_failure_reason(protected), "yt-dlp reported DRM-protected audio")
        self.assertIn("SoundCloud rejected the saved sign-in", audio_failure_reason(expired))

    def test_playlist_expands_flat_before_download(self):
        payload = {
            "extractor_key": "SoundcloudSet",
            "entries": [
                {"url": "https://soundcloud.com/first/track", "title": "First track"},
                {"url": "https://api-v2.soundcloud.com/tracks/22?secret_token=s-example"},
                {"url": "https://soundcloud.com/first/track"},
                None,
            ],
        }
        process = subprocess.CompletedProcess([], 0, json.dumps(payload), "")
        with (
            patch("wax.soundcloud.downloader_command", return_value=["yt-dlp"]),
            patch("wax.soundcloud.subprocess.run", return_value=process) as run,
        ):
            tracks, skipped = tracks_for_download("https://soundcloud.com/artist/sets/collection")
        self.assertEqual(tracks, [
            DownloadTrack("https://soundcloud.com/first/track", "First track"),
            DownloadTrack("https://api.soundcloud.com/tracks/22?secret_token=s-example"),
        ])
        self.assertEqual(skipped, 1)
        self.assertIn("--flat-playlist", run.call_args.args[0])
        self.assertIn("--simulate", run.call_args.args[0])

    def test_retry_waits_for_soundcloud_and_keeps_the_same_job(self):
        now = 0
        delays = []

        def pause(seconds, _reason):
            nonlocal now
            delays.append(seconds)
            now += seconds

        with patch("wax.rate_limit.time.monotonic", side_effect=lambda: now):
            rate = SoundCloudRetries(DownloadBudget(limit=2), pause=pause)
            with patch("wax.rate_limit.time.sleep", side_effect=AssertionError("Unexpected sleep")):
                outcomes = [RateLimited(10), "first", "second"]

                def first():
                    outcome = outcomes.pop(0)
                    if isinstance(outcome, RateLimited):
                        raise outcome
                    return outcome

                self.assertEqual(rate.run(first), "first")
                self.assertEqual(rate.run(lambda: outcomes.pop(0)), "second")
        self.assertEqual(delays, [10, 590])

    def test_rate_limited_attempt_is_cleaned_before_retry_without_overwriting_audio(self):
        track = DownloadTrack("https://soundcloud.com/artist/song")
        now = 0
        scratch = []

        def pause(_display, seconds, _reason):
            nonlocal now
            now += seconds

        def transfer(command, url, display, retries):
            folder = Path(command[command.index("--paths") + 1])
            self.assertTrue(all(not entry.exists() for entry in scratch))
            scratch.append(folder)
            if len(scratch) == 1:
                (folder / "cover.webp").touch()
                raise RateLimited(2)
            path = folder / "song.mp3"
            path.write_bytes(b"new audio")
            return json.dumps(str(path))

        with (
            TemporaryDirectory() as temp,
            patch("wax.rate_limit.time.monotonic", side_effect=lambda: now),
            patch("wax.soundcloud.DownloadProgress.pause", new=pause),
            patch("wax.soundcloud.require_ffmpeg"),
            patch("wax.soundcloud._transfer_audio", side_effect=transfer),
            patch("builtins.print"),
        ):
            output = Path(temp)
            existing = output / "song.mp3"
            existing.write_bytes(b"existing audio")
            self.assertEqual(download_tracks([track], output, "mp3"), 0)
            self.assertEqual(len(scratch), 2)
            self.assertEqual(list(output.iterdir()), [existing])
            self.assertEqual(existing.read_bytes(), b"existing audio")

    def test_interrupted_download_discards_its_partial_files(self):
        track = DownloadTrack("https://soundcloud.com/artist/song")

        def transfer(command, url, display, retries):
            folder = Path(command[command.index("--paths") + 1])
            (folder / "track.mp3.part").touch()
            (folder / "track.webp").touch()
            raise KeyboardInterrupt

        with (
            TemporaryDirectory() as temp,
            patch("wax.soundcloud.require_ffmpeg"),
            patch("wax.soundcloud._transfer_audio", side_effect=transfer),
        ):
            output = Path(temp)
            with self.assertRaises(KeyboardInterrupt):
                download_tracks([track], output, "mp3")
            self.assertEqual(list(output.iterdir()), [])

    def test_existing_tracks_skip_download_budget_and_ffmpeg(self):
        api_track = DownloadTrack("https://api.soundcloud.com/tracks/70")
        permalink = DownloadTrack("https://soundcloud.com/artist/other-song")
        budget = DownloadBudget()
        with (
            TemporaryDirectory() as temp,
            patch("wax.soundcloud.require_ffmpeg") as ffmpeg,
            patch("wax.soundcloud._download_one") as download,
            patch("wax.soundcloud.lookup_track", return_value=replace(permalink, id="71")) as lookup,
            patch("builtins.print") as summary,
        ):
            output = Path(temp)
            (output / "Renamed song [70].MP3").write_bytes(b"audio")
            (output / "Other song [71].mp3").write_bytes(b"audio")
            self.assertEqual(download_tracks([api_track, permalink], output, "mp3", retries=SoundCloudRetries(budget)), 0)
        lookup.assert_called_once_with(permalink, require_id=True)
        ffmpeg.assert_not_called()
        download.assert_not_called()
        self.assertFalse(budget.attempts)
        self.assertIn("2 of 2 tracks already present", summary.call_args.args[0])

    def test_force_overwrites_matching_audio_only_after_success(self):
        track = DownloadTrack("https://api.soundcloud.com/tracks/70")

        def transfer(command, url, display, retries):
            folder = Path(command[command.index("--paths") + 1])
            path = folder / "New title [70].mp3"
            path.write_bytes(b"new audio")
            self.assertEqual(existing.read_bytes(), b"original audio")
            return json.dumps(str(path))

        with (
            TemporaryDirectory() as temp,
            patch("wax.soundcloud.require_ffmpeg"),
            patch("wax.soundcloud.console.print"),
            patch("builtins.print"),
        ):
            output = Path(temp)
            existing = output / "Renamed song [70].mp3"
            existing.write_bytes(b"original audio")
            with patch("wax.soundcloud._transfer_audio", return_value=DownloadFailure("transfer failed", local=True)):
                self.assertEqual(download_tracks([track], output, "mp3", force=True), 1)
            self.assertEqual(existing.read_bytes(), b"original audio")
            with patch("wax.soundcloud._transfer_audio", side_effect=transfer):
                self.assertEqual(download_tracks([track], output, "mp3", force=True), 0)
            self.assertEqual(existing.read_bytes(), b"new audio")
            self.assertEqual(list(output.iterdir()), [existing])

    def test_checkbox_picker_returns_only_selected_tracks(self):
        tracks = [Track(str(i), f"https://soundcloud.com/artist/{i}", f"Track {i}", "House", 10, 20)
                  for i in range(3)]
        preview = Mock(status="")
        with create_pipe_input() as keys:
            def build_app(**kwargs):
                return Application(**kwargs, input=keys, output=DummyOutput())

            with (
                patch.object(sys.stdin, "isatty", return_value=True),
                patch.object(sys.stdout, "isatty", return_value=True),
                patch("wax.terminal.Application", side_effect=build_app),
            ):
                keys.send_text(" \x1b[Bp\x1b[B \r")
                self.assertEqual(choose_tracks("Edits", tracks, preview=preview), [tracks[0], tracks[2]])
        self.assertEqual(preview.toggle.call_args.args[1], DownloadTrack(tracks[1].url, tracks[1].title, id="1", genre="House"))
