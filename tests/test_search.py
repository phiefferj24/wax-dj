import unittest
from unittest.mock import patch

from wax.catalog import Catalog, DownloadTrack, Track
from wax.cli import main


class SearchTests(unittest.TestCase):
    def test_edits_excludes_an_explicitly_different_artist_but_keeps_uncredited_edits(self):
        titles = ["Lionel Richie - Hello (Club Edit)", "Adele - Hello (Club Edit)", "Hello - Club Edit"]
        results = [{"id": i, "title": title, "permalink_url": f"https://soundcloud.com/artist/track-{i}"}
                   for i, title in enumerate(titles, 1)]
        catalog = Catalog(None)
        with patch.object(catalog, "_request", return_value={"collection": results}):
            _, tracks = catalog.edits("Adele - Hello", 5)
        self.assertEqual([track.title for track in tracks], titles[1:])

    def test_search_preserves_result_order_and_fills_count_from_next_page(self):
        def result(track_id, likes):
            return {"id": track_id, "title": f"Track {track_id}", "likes_count": likes,
                    "permalink_url": f"https://soundcloud.com/artist/track-{track_id}"}

        first, second, third = result(1, 10), result(2, 999), result(3, 200)
        catalog = Catalog(None)
        with patch.object(catalog, "_request", side_effect=[
            {"collection": [first, None, second], "next_href": "https://api-v2.soundcloud.com/search/tracks?cursor=2"},
            {"collection": [second, third, result(4, 400)]},
        ]) as request:
            tracks = catalog.search_tracks("artist track", 3)
        self.assertEqual([track.id for track in tracks], ["1", "2", "3"])
        self.assertEqual(request.call_count, 2)
        self.assertEqual(request.call_args_list[0].args[1]["limit"], 3)

    def test_search_opens_the_picker_and_downloads_only_its_selection(self):
        tracks = [Track(str(i), f"https://soundcloud.com/artist/track-{i}", f"Track {i}", "House", 100, 200,
                        "Artist", 220) for i in range(2)]
        with (
            patch("wax.soundcloud_commands._check_interactive"),
            patch("wax.soundcloud_commands._catalog"),
            patch("wax.soundcloud_commands.Catalog") as catalog,
            patch("wax.soundcloud_commands.choose_tracks", return_value=[tracks[1]]) as picker,
            patch("wax.soundcloud_commands.download_tracks", return_value=0) as download,
        ):
            catalog.return_value.search_tracks.return_value = tracks
            self.assertEqual(main(["search", "artist", "track", "-n", "2", "-f", "wav"]), 0)
        catalog.return_value.search_tracks.assert_called_once_with("artist track", 2)
        self.assertEqual(picker.call_args.args[1], tracks)
        self.assertEqual(download.call_args.args[0], [DownloadTrack(tracks[1].url, tracks[1].title, "Artist", 220, "1", "House")])
        self.assertEqual(download.call_args.args[2], "wav")

    def test_soundcloud_link_still_goes_directly_to_download(self):
        track = DownloadTrack("https://soundcloud.com/artist/song")
        with (
            patch("wax.soundcloud_commands.tracks_for_download", return_value=([track], 0)) as lookup,
            patch("wax.soundcloud_commands.choose_tracks") as picker,
            patch("wax.soundcloud_commands.download_tracks", return_value=0) as download,
        ):
            self.assertEqual(main(["dl", track.url, "--force"]), 0)
        lookup.assert_called_once_with(track.url)
        picker.assert_not_called()
        self.assertEqual(download.call_args.args[0], [track])
        self.assertTrue(download.call_args.kwargs["force"])
