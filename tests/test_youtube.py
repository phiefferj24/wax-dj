import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from wax.catalog import DownloadTrack
from wax.rate_limit import RateLimited
from wax.soundcloud import DownloadFailure, download_tracks
from wax.youtube import YouTubeMatch, _best_match


class YouTubeTests(unittest.TestCase):
    def setUp(self):
        self.track = DownloadTrack("https://soundcloud.com/jigitz/tell-you-straight", "tell you straight", "jigitz", 125)

    def test_artist_upload_ranks_above_a_lyric_repost_and_other_versions(self):
        entries = [
            {"id": "aaaaaaaaaaa", "title": "tell you straight (Sped Up)", "channel": "jigitz", "duration": 125},
            {"id": "bbbbbbbbbbb", "title": "jigitz - tell you straight (Lyrics)", "channel": "Lyrics", "duration": 125},
            {"id": "ccccccccccc", "title": "jigitz - tell you straight (did you think for a second I would save you?)",
             "channel": "jigitz", "duration": 125},
            {"id": "ddddddddddd", "title": "tell you straight", "channel": "jigitz", "duration": 360},
        ]
        match = _best_match(self.track, entries)
        self.assertEqual(match.url, "https://www.youtube.com/watch?v=ccccccccccc")
        self.assertIsNone(_best_match(self.track, [entries[0], entries[3]]))

    def test_requested_remix_does_not_fall_back_to_the_original(self):
        remix = DownloadTrack(self.track.url, "tell you straight (Badger's version) [Free Download]", "jigitz", 157)
        entries = [{"id": "aaaaaaaaaaa", "title": "tell you straight", "channel": "jigitz", "duration": 157}]
        self.assertIsNone(_best_match(remix, entries))
        entries.append({"id": "bbbbbbbbbbb", "title": "jigitz - tell you straight (Badger's version)",
                        "channel": "jigitz", "duration": 158})
        self.assertEqual(_best_match(remix, entries).url, "https://www.youtube.com/watch?v=bbbbbbbbbbb")

    def test_title_credit_works_when_soundcloud_uploader_is_the_label(self):
        track = DownloadTrack(self.track.url, "jigitz - tell you straight", "R&R Digital", 125)
        entries = [{"id": "aaaaaaaaaaa", "title": "tell you straight", "channel": "jigitz - Topic", "duration": 125}]
        self.assertEqual(_best_match(track, entries).url, "https://www.youtube.com/watch?v=aaaaaaaaaaa")

    def test_soundcloud_failure_reuses_the_requested_format_and_directory(self):
        match = YouTubeMatch("https://www.youtube.com/watch?v=aaaaaaaaaaa", "tell you straight")
        with (
            TemporaryDirectory() as temp,
            patch("wax.soundcloud.shutil.which", return_value="ffmpeg"),
            patch("wax.soundcloud._download_one", side_effect=[DownloadFailure("DRM protected"), None]) as transfer,
            patch("wax.soundcloud.youtube.find_match", return_value=match) as search,
            patch("wax.soundcloud.console.print"),
            patch("builtins.print"),
        ):
            self.assertEqual(download_tracks([self.track], Path(temp), "wav"), 0)
            search.assert_called_once_with(self.track)
            fallback_args = transfer.call_args_list[1].args
            self.assertEqual(fallback_args[1], match.url)
            command = fallback_args[0]
            self.assertEqual(command[command.index("--audio-format") + 1], "wav")
            self.assertEqual(command[command.index("--paths") + 1], temp)
            self.assertNotIn("wax._yt_dlp", command)

    def test_cooldowns_do_not_trigger_a_youtube_search(self):
        with (
            TemporaryDirectory() as temp,
            patch("wax.soundcloud.shutil.which", return_value="ffmpeg"),
            patch("wax.soundcloud.SoundCloudRetries.run", side_effect=RateLimited(None)),
            patch("wax.soundcloud.youtube.find_match") as search,
            patch("wax.soundcloud.console.print"),
        ):
            with self.assertRaisesRegex(RuntimeError, "SoundCloud kept rate-limiting"):
                download_tracks([self.track], Path(temp), "mp3")
            search.assert_not_called()
