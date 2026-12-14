import json
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

from prompt_toolkit.application import Application
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from wax.catalog import DownloadTrack, Track
from wax.rate_limit import DownloadBudget, RateLimited, SoundCloudRetries
from wax.soundcloud import audio_failure_reason, tracks_for_download
from wax.terminal import choose_tracks


class SoundCloudTests(unittest.TestCase):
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
        self.assertEqual(preview.toggle.call_args.args[1], DownloadTrack(tracks[1].url, tracks[1].title))
