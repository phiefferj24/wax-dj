import unittest
from dataclasses import replace
from datetime import datetime, timezone
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from wax.audio_analysis import AudioAnalysis, analyze_audio, energy_stars
from wax.catalog import DownloadTrack
from wax.cli import main
from wax.rekordbox import (
    ImportOptions, _audio_genre, _find_content, _open_database, _recovery_path, archive_existing, archive_local,
    broad_genre, import_tracks,
)
from wax.storage import atomic_write


class RekordboxTests(unittest.TestCase):
    def test_audio_genre_groups_related_labels_and_rejects_uncertain_predictions(self):
        scores = {"Electronic---Goa Trance": 0.60, "Electronic---Psy-Trance": 0.58, "Electronic---Techno": 0.40}
        self.assertEqual(_audio_genre(scores), "Trance")
        scores["Electronic---Techno"] = 0.58
        self.assertIsNone(_audio_genre(scores))
        self.assertEqual(broad_genre(_audio_genre({"Jazz---Bop": 0.7})), "Jazz")

    def test_energy_maps_the_model_range_to_five_stars(self):
        self.assertEqual([energy_stars(score) for score in (1, 3, 5, 7, 9)], [1, 2, 3, 4, 5])
        self.assertIsNone(energy_stars(float("nan")))

    def test_analysis_cache_reuses_content_and_invalidates_when_audio_changes(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            first, second = root / "First.mp3", root / "Second.mp3"
            for path in (first, second):
                path.write_bytes(b"original audio")
            analysis = AudioAnalysis({"Electronic---Trance": 0.8}, 4)

            def infer(files, _models, **_options):
                return dict.fromkeys(files, analysis)

            with patch("wax.audio_analysis.cache_root", return_value=root), patch("wax.audio_analysis._run_models", side_effect=infer) as worker:
                self.assertEqual(analyze_audio([first, second], genre=True, energy=True), {first: analysis, second: analysis})
                self.assertEqual(worker.call_args.args[0], [first])
                worker.reset_mock()
                self.assertEqual(analyze_audio([second], genre=True, energy=True), {second: analysis})
                worker.assert_not_called()
                second.write_bytes(b"updated audio!")
                self.assertEqual(analyze_audio([first, second], genre=True, energy=True), {first: analysis, second: analysis})
                self.assertEqual(worker.call_args.args[0], [second])

    def test_library_only_passes_archived_audio_to_import_without_a_download(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            archive = root / "library"
            archive.mkdir()
            audio = archive / "Song [123].mp3"
            audio.write_bytes(b"fixture")
            options = ImportOptions(archive, root / "master.db", (), (), None, None, None, None)
            url = "https://api.soundcloud.com/tracks/123"
            with (
                patch.object(ImportOptions, "from_args", return_value=options),
                patch("wax.soundcloud._download_one") as transfer,
                patch("wax.soundcloud_commands.import_tracks") as add,
            ):
                self.assertEqual(main(["dl", url, "--rekordbox", "--library-only", "-o", str(root / "output")]), 0)
            transfer.assert_not_called()
            add.assert_called_once_with(options, [(DownloadTrack(url), audio.resolve())])
            self.assertFalse((root / "output").exists())

    def test_tracklist_reuses_output_and_tagged_local_audio_in_library_only_mode(self):
        first = DownloadTrack("https://api.soundcloud.com/tracks/123", "First", "Artist", 180)
        second = DownloadTrack("https://api.soundcloud.com/tracks/456", "Second", "Artist", 200)
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            output = root / "output"
            output.mkdir()
            existing = output / "First [123].mp3"
            existing.write_bytes(b"first audio")
            crate = root / "crate" / "subfolder"
            crate.mkdir(parents=True)
            tagged = crate / "Renamed.mp3"
            tagged.write_bytes(b"second audio")
            vault = root / "library"
            options = ImportOptions(vault, root / "master.db", (("Sets", "Sample Set"),), ("Set: Sample Set",),
                                    None, "Sample Set", None, None, "rekordbox")
            with (
                patch("wax.tracklists.collect_tracks", return_value=([first, second], [], "DJ @ Sample Set")),
                patch.object(ImportOptions, "from_args", return_value=options),
                patch("wax.soundcloud_commands.prepare_import"),
                patch("wax.rekordbox._file_metadata", return_value=({"title": "Second", "artist": "Artist"}, 200.5)),
                patch("wax.soundcloud._download_one") as transfer,
                patch("wax.soundcloud_commands.import_tracks") as add,
            ):
                self.assertEqual(main(["1001", "https://1001.tl/abc", "--rekordbox", "--library-only", "-o", str(output),
                                       "--reuse-dir", str(crate.parent), "--rb-genre-source", "rekordbox"]), 0)
            transfer.assert_not_called()
            add.assert_called_once_with(options, [(first, vault / existing.name), (second, vault / "Renamed [456].mp3")])
            self.assertFalse((vault / existing.name).samefile(existing))
            self.assertEqual((vault / "Renamed [456].mp3").read_bytes(), tagged.read_bytes())
            self.assertEqual(list(output.iterdir()), [existing])

    def test_ambiguous_local_metadata_does_not_seed_the_archive(self):
        track = DownloadTrack("https://api.soundcloud.com/tracks/123", "Song", "Artist", 200)
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            (root / "Take A.mp3").write_bytes(b"first audio")
            (root / "Take B.mp3").write_bytes(b"second audio")
            with patch("wax.rekordbox._file_metadata", return_value=({"title": "Song", "artist": "Artist"}, 201)):
                archive_local(root / "vault", [track], "mp3", root, [root])
            self.assertFalse((root / "vault").exists())

    def test_direct_link_resolves_metadata_before_matching_renamed_audio(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            audio = root / "Renamed.mp3"
            audio.write_bytes(b"local audio")
            track = DownloadTrack("https://soundcloud.com/dj/song")
            resolved = replace(track, title="Song", artist="DJ", duration=120, id="123")
            vault = root / "library"
            with (
                patch("wax.rekordbox.lookup_track", return_value=resolved) as lookup,
                patch("wax.rekordbox._file_metadata", return_value=({"title": "Song", "artist": "DJ"}, 120)),
            ):
                self.assertEqual(archive_local(vault, [track], "mp3", root, [root]), [resolved])
            lookup.assert_called_once_with(track, require_id=True, require_duration=True)
            self.assertEqual((vault / "Renamed [123].mp3").read_bytes(), audio.read_bytes())

    def test_duplicate_source_matches_prefer_identical_audio_then_existing_dj_work(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            vault = root / "library"
            vault.mkdir()
            audio = vault / "Download [123].mp3"
            audio.write_bytes(b"download")
            paths = [root / "First [123].mp3", root / "Second [123].mp3"]
            paths[0].write_bytes(b"first")
            paths[1].write_bytes(b"download")
            rows = [SimpleNamespace(ID=str(i), FolderPath=str(path), Cues=[], Length=181)
                    for i, path in enumerate(paths, 1)]
            db = Mock()
            db.get_content.return_value.all.return_value = []
            db.get_playlist_songs.side_effect = lambda ContentID: Mock(count=Mock(return_value=3 - int(ContentID)))
            track = DownloadTrack("https://api.soundcloud.com/tracks/123", "Song", "DJ", 181)
            self.assertIs(_find_content(db, {"123": rows}, audio, track, track.title, track.artist, 181, vault), rows[1])
            paths[1].write_bytes(b"different encode")
            self.assertIs(_find_content(db, {"123": rows}, audio, track, track.title, track.artist, 181, vault), rows[0])
            db.get_content.return_value = rows
            options = ImportOptions(root / "other-library", root / "master.db", (), (), None, None, None, None)
            with patch("wax.rekordbox._open_database") as open_db:
                open_db.return_value.__enter__.return_value = db
                archive_existing(options, [track], "mp3")
            self.assertEqual((options.root / paths[0].name).read_bytes(), b"first")

    def test_ambiguous_title_match_uses_archived_audio_instead_of_a_guess(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            audio = root / "Download [123].mp3"
            audio.write_bytes(b"new")
            paths = [root / "First.mp3", root / "Second.mp3"]
            for path in paths:
                path.write_bytes(b"old")
            rows = [SimpleNamespace(FolderPath=str(path), Length=181) for path in paths]
            db = Mock()
            db.get_content.side_effect = lambda **filters: Mock(all=Mock(return_value=[])) if "FolderPath" in filters else rows
            track = DownloadTrack("https://api.soundcloud.com/tracks/123", "Song", "DJ", 181)
            self.assertIsNone(_find_content(db, {}, audio, track, track.title, track.artist, 181, root))
            paths[1].write_bytes(b"new")
            self.assertIs(_find_content(db, {}, audio, track, track.title, track.artist, 181, root), rows[1])

    @unittest.skipUnless(find_spec("pyrekordbox") and find_spec("filelock"), "Rekordbox extra not installed")
    def test_reuses_content_across_sets_and_appends_playlist_memberships_and_tags(self):
        from pyrekordbox import MasterDatabase
        from pyrekordbox.masterdb import models
        from sqlalchemy import MetaData, create_engine
        from sqlalchemy.orm import Session

        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            database = root / "master.db"
            engine = create_engine(f"sqlite:///{database}")
            schema = MetaData()
            for table in models.Base.metadata.tables.values():
                copied = table.to_metadata(schema)
                for column in copied.columns:
                    if not column.primary_key:
                        column.nullable = True
            schema.create_all(engine)
            with Session(engine) as session:
                session.add_all([
                    models.AgentRegistry.create(registry_id="localUpdateCount", int_1=0,
                                                date_1=datetime.now(timezone.utc), date_2=datetime.now(timezone.utc)),
                    models.DjmdDevice.create(ID="1", MasterDBID="1"),
                    models.DjmdMenuItems.create(ID="1", Name="TRACK", rb_local_usn=1),
                    models.DjmdMyTag.create(ID="1", Name="Genre", Attribute=1, Seq=1, ParentID="root"),
                    models.DjmdMyTag.create(ID="3", Name="Situation", Attribute=1, Seq=3, ParentID="root"),
                ])
                session.commit()
            engine.dispose()
            (root / "masterPlaylists6.xml").write_text('<DJ_PLAYLISTS><PLAYLISTS/></DJ_PLAYLISTS>')
            audio = root / "Song [123].mp3"
            audio.write_bytes(b"fixture")
            track = DownloadTrack("https://api.soundcloud.com/tracks/123", "Song", "DJ / Guest", 120, genre="Tech House")
            options = ImportOptions(root, database, (("Sets", "{set_artist}", "{set}"), ("Genres", "{genre}")),
                                    ("Set: {set}", "Genre/{genre}", "Remix of {base_track}"),
                                    None, "First", "DJ / Guest", "Original")
            with (
                patch("pyrekordbox.MasterDatabase", side_effect=lambda path: MasterDatabase(path=path, unlock=False)),
                patch("pyrekordbox.masterdb.database.get_config", return_value={}),
                patch("pyrekordbox.masterdb.database.get_rekordbox_pid", return_value=0),
                patch("pyrekordbox.utils.get_rekordbox_pid", return_value=0),
            ):
                import_tracks(options, [(track, audio)])
                separate = replace(options, root=root / "Vault", set_name="Second")
                archive_existing(separate, [track], "mp3")
                archived = separate.root / audio.name
                self.assertEqual(archived.read_bytes(), audio.read_bytes())
                self.assertFalse(archived.samefile(audio))
                import_tracks(separate, [(replace(track, genre="Dubstep"), archived)])
                with self.assertRaisesRegex(RuntimeError, "incompatible Rekordbox playlist"):
                    import_tracks(replace(separate, playlists=(("Sets",),)), [(track, archived)])
                with _open_database(database) as db:
                    content, = db.get_content().all()
                    self.assertEqual(content.FolderPath, str(audio))
                    self.assertEqual(content.GenreName, "Tech House")
                    self.assertIsNone(content.Commnt)
                    tags = db.get_my_tag_songs(ContentID=content.ID).all()
                    self.assertEqual(len(tags), 4)
                    self.assertEqual({(row.MyTag.ParentID, row.MyTag.Name) for row in tags},
                                     {("3", "Set: First"), ("1", "Tech House"),
                                      ("3", "Remix of Original"), ("3", "Set: Second")})
                    dj = db.get_playlist(Name="DJ – Guest").one()
                    self.assertEqual({node.Name for node in dj.Children}, {"First", "Second"})
                    self.assertEqual(db.get_playlist_songs(ContentID=content.ID).count(), 3)
                unknown = separate.root / "Another Song [456].mp3"
                unknown.write_bytes(b"fixture")
                strict = replace(separate, playlists=(), tags=("Genre/{genre}",), genre_source="rekordbox")
                import_tracks(strict, [(DownloadTrack("https://api.soundcloud.com/tracks/456", genre="Dubstep"), unknown)])
                with _open_database(database) as db:
                    content = db.get_content(FolderPath=str(unknown)).one()
                    self.assertIsNone(content.GenreName)
                    tag, = db.get_my_tag_songs(ContentID=content.ID)
                    self.assertEqual(tag.MyTagName, "Unknown Genre")
                    original = db.get_content(FolderPath=str(audio)).one()
                    original.Rating = 102
                    db.commit()
                analyzed = replace(separate, playlists=(), tags=(), genre_source="audio", energy_stars=True)
                values = {archived: AudioAnalysis({"Electronic---Trance": 0.8}, 4)}
                with patch("wax.rekordbox.analyze_audio", return_value=values):
                    import_tracks(analyzed, [(track, archived)])
                    with _open_database(database) as db:
                        content = db.get_content(FolderPath=str(audio)).one()
                        self.assertEqual(content.GenreName, "Trance")
                        self.assertEqual(content.Rating, 102)
                    import_tracks(replace(analyzed, overwrite_ratings=True), [(track, archived)])
                with _open_database(database) as db:
                    content = db.get_content(FolderPath=str(audio)).one()
                    self.assertEqual(content.Rating, 204)
                self.assertEqual(len(list(root.glob("**/.wax-rekordbox-backups/*/master.db"))), 6)

                new = separate.root / "New Analysis [818].mp3"
                new.write_bytes(b"new audio")
                new_track = DownloadTrack("https://api.soundcloud.com/tracks/818", "New Analysis", "New Artist", 180)
                changed = AudioAnalysis({"Electronic---Dubstep": 0.8}, 3)
                with patch("wax.rekordbox.analyze_audio", return_value={archived: changed, new: changed}):
                    import_tracks(replace(analyzed, overwrite_ratings=True), [(track, archived), (new_track, new)])
                with _open_database(database) as db:
                    updated = db.get_content(FolderPath=str(audio)).one()
                    inserted = db.get_content(FolderPath=str(new)).one()
                    self.assertEqual((updated.Rating, inserted.Rating), (153, 153))
                    self.assertEqual((updated.GenreName, inserted.GenreName), ("Dubstep", "Dubstep"))

                wrong_category = replace(options, tags=("Missing/{genre}",), playlists=())
                with (
                    patch.object(ImportOptions, "from_args", return_value=wrong_category),
                    patch("wax.soundcloud_commands.archive_local") as archive,
                    patch("wax.soundcloud_commands.download_tracks") as download,
                    patch("sys.stderr") as stderr,
                ):
                    self.assertEqual(main(["dl", track.url, "--rekordbox"]), 1)
                self.assertIn("Available categories: 'Genre', 'Situation'", str(stderr.write.call_args_list))
                archive.assert_not_called()
                download.assert_not_called()

                other = root / "Song [789].mp3"
                other.write_bytes(b"different audio")
                different_id = replace(track, url="https://api.soundcloud.com/tracks/789")
                recovery_options = replace(options, playlists=(("Recovery Set",),), tags=())
                original = database.with_name("masterPlaylists6.xml")
                before = original.read_bytes()

                def fail_publish(path, data):
                    if path == original:
                        raise PermissionError("playlist publish failed")
                    atomic_write(path, data)

                with patch("wax.rekordbox.atomic_write", side_effect=fail_publish):
                    with self.assertRaisesRegex(RuntimeError, "playlist recovery needs attention"):
                        import_tracks(recovery_options, [(different_id, other)])
                self.assertEqual(original.read_bytes(), before)
                self.assertTrue(_recovery_path(database).is_file())
                with _open_database(database) as db:
                    self.assertEqual(db.get_content(Title=track.title).count(), 2)
                    playlist_id = db.get_playlist(Name="Recovery Set").one().ID
                    self.assertIsNone(db.playlist_xml.get(playlist_id))

                original.write_bytes(before + b"\n")
                with self.assertRaisesRegex(RuntimeError, "changed after the failed import"):
                    import_tracks(recovery_options, [(different_id, other)])
                self.assertTrue(_recovery_path(database).exists())
                original.write_bytes(before)
                import_tracks(recovery_options, [(different_id, other)])
                self.assertFalse(_recovery_path(database).exists())
                with _open_database(database) as db:
                    self.assertIsNotNone(db.playlist_xml.get(playlist_id))
                    self.assertEqual(db.get_playlist_songs(PlaylistID=playlist_id).count(), 1)

                aborted = replace(recovery_options, playlists=(("Aborted Before Commit",),))
                with patch.object(MasterDatabase, "commit", side_effect=OSError("database commit failed")):
                    with self.assertRaisesRegex(RuntimeError, "could not finish"):
                        import_tracks(aborted, [(different_id, other)])
                self.assertTrue(_recovery_path(database).exists())
                with _open_database(database) as db:
                    self.assertEqual(db.get_playlist(Name="Aborted Before Commit").count(), 0)
                import_tracks(aborted, [(different_id, other)])
                self.assertFalse(_recovery_path(database).exists())
                with _open_database(database) as db:
                    new_playlist = db.get_playlist(Name="Aborted Before Commit").one()
                    self.assertIsNotNone(db.playlist_xml.get(new_playlist.ID))
