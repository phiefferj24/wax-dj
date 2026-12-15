import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from wax.catalog import DownloadTrack
from wax.rate_limit import RateLimited
from wax.soundcloud import FINISHED_AUDIO_PREFIX, DownloadFailure, download_tracks
from wax.youtube import YouTubeMatch, _ranked_matches


class YouTubeTests(unittest.TestCase):
    def setUp(self):
        self.track = DownloadTrack("https://soundcloud.com/jigitz/tell-you-straight", "tell you straight", "jigitz", 125, "70")

    def test_artist_upload_ranks_above_a_lyric_repost_and_other_versions(self):
        entries = [
            {"id": "aaaaaaaaaaa", "title": "tell you straight (Sped Up)", "channel": "jigitz", "duration": 125},
            {"id": "bbbbbbbbbbb", "title": "jigitz - tell you straight (Lyrics)", "channel": "Lyrics", "duration": 125},
            {"id": "ccccccccccc", "title": "jigitz - tell you straight (did you think for a second I would save you?)",
             "channel": "jigitz", "duration": 125},
            {"id": "ddddddddddd", "title": "tell you straight", "channel": "jigitz", "duration": 360},
        ]
        match = _ranked_matches(self.track, entries)[0]
        self.assertEqual(match.url, "https://www.youtube.com/watch?v=ccccccccccc")
        self.assertEqual(_ranked_matches(self.track, [entries[0], entries[3]]), [])

    def test_requested_remix_does_not_fall_back_to_the_original(self):
        remix = DownloadTrack(self.track.url, "tell you straight (Badger's version) [Free Download]", "jigitz", 157)
        entries = [{"id": "aaaaaaaaaaa", "title": "tell you straight", "channel": "jigitz", "duration": 157}]
        self.assertEqual(_ranked_matches(remix, entries), [])
        entries.append({"id": "bbbbbbbbbbb", "title": "jigitz - tell you straight (Badger's version)",
                        "channel": "jigitz", "duration": 158})
        self.assertEqual(_ranked_matches(remix, entries)[0].url, "https://www.youtube.com/watch?v=bbbbbbbbbbb")

    def test_title_credit_works_when_soundcloud_uploader_is_the_label(self):
        track = DownloadTrack(self.track.url, "jigitz - tell you straight", "R&R Digital", 125)
        entries = [{"id": "aaaaaaaaaaa", "title": "tell you straight", "channel": "jigitz - Topic", "duration": 125}]
        self.assertEqual(_ranked_matches(track, entries)[0].url, "https://www.youtube.com/watch?v=aaaaaaaaaaa")

    def test_youtube_fallback_only_publishes_audio_after_success(self):
        match = YouTubeMatch("https://www.youtube.com/watch?v=aaaaaaaaaaa", "tell you straight")

        for code, finish_marker in ((1, False), (1, True), (0, False), (0, True)):
            with self.subTest(code=code, finish_marker=finish_marker), TemporaryDirectory() as temp:
                output = Path(temp)
                scratch = []

                def run(command, **kwargs):
                    folder = Path(command[command.index("--paths") + 1])
                    self.assertEqual(folder.parent.resolve(), output.resolve())
                    self.assertTrue(all(not entry.exists() for entry in scratch))
                    scratch.append(folder)
                    (folder / "cover.webp").touch()
                    (folder / "stream.webm.part").touch()
                    process = MagicMock()
                    child = process.__enter__.return_value
                    if command[-1] == self.track.url:
                        child.stdout = ["ERROR: This video is DRM protected"]
                        child.wait.return_value = 1
                    else:
                        self.assertEqual(command[-1], match.url)
                        self.assertEqual(command[command.index("--audio-format") + 1], "mp3")
                        self.assertNotIn("wax._yt_dlp", command)
                        self.assertIn(f"after_move:{FINISHED_AUDIO_PREFIX}%(filepath)j", command)
                        self.assertIn("%(title).180B [70].%(ext)s", command)
                        path = folder / "song [70].mp3"
                        if finish_marker:
                            path.write_bytes(b"completed audio")
                        child.stdout = [FINISHED_AUDIO_PREFIX + json.dumps(str(path))] if finish_marker else []
                        if code:
                            child.stdout.append("ERROR: HTTP Error 403")
                        child.wait.return_value = code
                    return process

                with (
                    patch("wax.soundcloud.require_ffmpeg"),
                    patch("wax.soundcloud.subprocess.Popen", side_effect=run),
                    patch("wax.soundcloud.youtube.find_matches", return_value=[match]) as search,
                    patch("wax.soundcloud.console.print"),
                    patch("builtins.print"),
                ):
                    succeeded = code == 0 and finish_marker
                    self.assertEqual(download_tracks([self.track], output, "mp3"), 0 if succeeded else 1)
                    search.assert_called_once_with(self.track)
                self.assertEqual(len(scratch), 2)
                self.assertEqual(list(output.iterdir()), [output / "song [70].mp3"] if succeeded else [])
                if succeeded:
                    self.assertEqual((output / "song [70].mp3").read_bytes(), b"completed audio")
                    with patch("wax.soundcloud._download_one") as download, patch("builtins.print"):
                        self.assertEqual(download_tracks([self.track], output, "mp3"), 0)
                    download.assert_not_called()

    def test_existing_legacy_youtube_fallback_skips_the_video_download(self):
        match = YouTubeMatch("https://www.youtube.com/watch?v=aaaaaaaaaaa", "tell you straight")
        with (
            TemporaryDirectory() as temp,
            patch("wax.soundcloud.require_ffmpeg"),
            patch("wax.soundcloud._download_one", return_value=DownloadFailure("unavailable")) as download,
            patch("wax.soundcloud.youtube.find_matches", return_value=[match]),
            patch("wax.soundcloud.console.print"),
            patch("builtins.print"),
        ):
            output = Path(temp)
            (output / "Song [aaaaaaaaaaa].mp3").write_bytes(b"audio")
            self.assertEqual(download_tracks([self.track], output, "mp3"), 0)
        self.assertEqual(download.call_count, 1)
        self.assertEqual(download.call_args.args[0], self.track.url)

    def test_cooldowns_do_not_trigger_a_youtube_search(self):
        with (
            TemporaryDirectory() as temp,
            patch("wax.soundcloud.shutil.which", return_value="ffmpeg"),
            patch("wax.soundcloud.SoundCloudRetries.run", side_effect=RateLimited(None)),
            patch("wax.soundcloud.youtube.find_matches") as search,
            patch("wax.soundcloud.console.print"),
        ):
            with self.assertRaisesRegex(RuntimeError, "SoundCloud kept rate-limiting"):
                download_tracks([self.track], Path(temp), "mp3")
            search.assert_not_called()

    def test_unavailable_youtube_video_tries_next_match_but_local_failure_stops(self):
        matches = [YouTubeMatch(f"https://www.youtube.com/watch?v={key * 11}", "Song") for key in "ab"]
        for failure, expected_calls in ((DownloadFailure("HTTP 403"), 3), (DownloadFailure("disk full", local=True), 2)):
            with self.subTest(failure=failure), TemporaryDirectory() as temp:
                output = Path(temp)
                with (
                    patch("wax.soundcloud.require_ffmpeg"),
                    patch("wax.soundcloud.youtube.find_matches", return_value=matches),
                    patch("wax.soundcloud._download_one", side_effect=[DownloadFailure("unavailable"), failure,
                                                                        output / "Song [70].mp3"]) as download,
                    patch("wax.soundcloud.console.print"), patch("builtins.print"),
                ):
                    self.assertEqual(download_tracks([self.track], output, "mp3"), int(failure.local))
                self.assertEqual(download.call_count, expected_calls)
                if not failure.local:
                    self.assertEqual(download.call_args.args[0], matches[1].url)
