import json
import math
import os
import re
import shutil
import subprocess
from collections import defaultdict
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime
from filecmp import cmp
from hashlib import sha256
from pathlib import Path
from string import Formatter
from tempfile import mkdtemp
from uuid import uuid4
from xml.etree import ElementTree

from filelock import FileLock, Timeout

from .audio_analysis import AudioAnalysis, analysis_python, analyze_audio
from .catalog import DownloadTrack, normalized
from .soundcloud import CachedAudio, existing_audio, has_audio, lookup_track
from .storage import atomic_write
from .terminal import console

FORMATS = {"mp3", "wav", "flac", "m4a"}
FIELDS = {"artist", "genre", "set", "set_artist", "base_track"}
GENRES = (
    ("Tech House", ("tech house",)), ("Deep House", ("deep house",)),
    ("Bass House", ("bass house",)), ("Progressive House", ("progressive house",)),
    ("Drum & Bass", ("drum and bass", "drum n bass", "drum bass", "dnb", "d n b", "jungle")),
    ("UK Garage", ("garage", "ukg", "speed garage", "2 step")),
    ("Dubstep", ("dubstep", "riddim", "brostep")), ("Hardstyle", ("hardstyle",)),
    ("Techno", ("techno",)), ("Trance", ("trance", "psytrance")), ("House", ("house",)),
    ("Breakbeat", ("breakbeat", "breaks")), ("Hip-Hop", ("rap", "hip hop", "hiphop")),
    ("Trap", ("trap",)), ("Disco", ("disco",)), ("Hard Dance", ("hard dance", "hardcore")),
    ("Bass", ("bass",)), ("Ambient", ("ambient",)), ("Pop", ("pop",)),
    ("Electronic", ("electronic", "edm", "dance")),
)
SOURCE_ID = re.compile(r" \[([0-9]+)\]$")
DEFAULT_TAG_CATEGORY = "Situation"
GENRE_FAMILIES = {
    "Blues": "Blues", "Classical": "Classical", "Folk, World, & Country": "Folk / World / Country",
    "Funk / Soul": "Funk / Soul", "Hip Hop": "Hip-Hop", "Jazz": "Jazz", "Latin": "Latin",
    "Pop": "Pop", "Reggae": "Reggae", "Rock": "Rock", "Stage & Screen": "Soundtrack",
}
CANONICAL_GENRES = {normalized(genre): genre for genre in (*GENRE_FAMILIES.values(), *(name for name, _ in GENRES))}
MIN_GENRE_SCORE = 0.18
MIN_GENRE_MARGIN = 0.04


class PlaylistRecoveryError(RuntimeError):
    pass


def add_options(parser) -> None:
    group = parser.add_argument_group("Rekordbox")
    group.add_argument("--rekordbox", action="store_true", help="add completed tracks to Rekordbox")
    group.add_argument("--library-dir", type=Path, help="permanent music folder (default: ~/Rekordbox Library)")
    group.add_argument("--library-only", action="store_true", help="save audio only in the permanent music folder")
    group.add_argument("--reuse-dir", type=Path, action="append", default=[], metavar="DIR",
                       help="look in an existing music folder and its subfolders before downloading (repeatable)")
    group.add_argument("--rb-db", type=Path, help="path to an alternate Rekordbox master.db")
    group.add_argument("--rb-playlist", action="append", default=[], metavar="PATH",
                       help="playlist path with optional {artist}, {genre}, {set}, or {set_artist} (repeatable)")
    group.add_argument("--rb-tag", action="append", default=[], metavar="[CATEGORY/]LABEL",
                       help=f"add a native My Tag in {DEFAULT_TAG_CATEGORY} by default (repeatable)")
    group.add_argument("--rb-tag-category", help="existing My Tag category for unqualified labels and Remix of tags")
    group.add_argument("--rb-genre", help="override the genre used for organizing this batch")
    group.add_argument("--rb-genre-source", choices=("metadata", "rekordbox", "audio"),
                       help="use metadata (default), existing Rekordbox genres, or Essentia audio analysis")
    group.add_argument("--rb-energy-stars", action="store_true", help="rate unrated tracks by estimated audio energy")
    group.add_argument("--rb-overwrite-ratings", action="store_true", help="replace existing ratings with energy stars")
    group.add_argument("--rb-set", help="override the set name used in templates")
    group.add_argument("--rb-set-artist", help="override the set's DJ name used in templates")
    group.add_argument("--rb-remix-of", metavar="TRACK", help="add a native Remix of My Tag for the base track")


def library_root(args) -> Path:
    return (args.library_dir or Path(os.environ.get("WAX_REKORDBOX_LIBRARY") or "~/Rekordbox Library")).expanduser().resolve()


def _template_fields(template: str) -> set[str]:
    try:
        parts = list(Formatter().parse(template))
    except ValueError as exc:
        raise RuntimeError(f"Invalid Rekordbox template {template!r}.") from exc
    fields = set()
    for _, field, spec, conversion in parts:
        if field is None:
            continue
        if field not in FIELDS or spec or conversion:
            raise RuntimeError(f"Invalid field in Rekordbox template {template!r}.")
        fields.add(field)
    return fields


@dataclass(frozen=True)
class ImportOptions:
    root: Path
    database: Path
    playlists: tuple[tuple[str, ...], ...]
    tags: tuple[str, ...]
    genre: str | None
    set_name: str | None
    set_artist: str | None
    base_track: str | None
    genre_source: str = "metadata"
    energy_stars: bool = False
    overwrite_ratings: bool = False

    @classmethod
    def from_args(cls, args, *, set_name=None, set_artist=None, base_track=None):
        if not args.rekordbox:
            if any((args.library_dir, args.library_only, args.reuse_dir, args.rb_db, args.rb_playlist, args.rb_tag,
                    args.rb_tag_category, args.rb_genre, args.rb_genre_source, args.rb_energy_stars,
                    args.rb_overwrite_ratings, args.rb_set, args.rb_set_artist, args.rb_remix_of)):
                raise RuntimeError("Rekordbox options require --rekordbox.")
            return None
        if args.rb_overwrite_ratings and not args.rb_energy_stars:
            raise RuntimeError("--rb-overwrite-ratings requires --rb-energy-stars.")
        if args.format not in FORMATS:
            raise RuntimeError("Rekordbox import supports MP3, WAV, FLAC, and M4A. Choose one with --format.")
        set_name = args.rb_set or set_name
        set_artist = args.rb_set_artist or set_artist
        base_track = args.rb_remix_of or base_track
        paths = tuple(tuple(piece.strip() for piece in value.split("/")) for value in args.rb_playlist)
        if any(piece in {"", ".", ".."} for path in paths for piece in path):
            raise RuntimeError("Rekordbox playlist paths need a name for every folder and playlist.")
        default_category = args.rb_tag_category or DEFAULT_TAG_CATEGORY
        raw_tags = tuple(args.rb_tag) + (("Remix of {base_track}",) if args.rb_remix_of else ())
        tags = tuple(tag if "/" in tag else f"{default_category}/{tag}" for tag in raw_tags)
        tag_templates = [_tag_parts(tag)[1] for tag in tags]
        for template in (*tag_templates, *(piece for path in paths for piece in path)):
            fields = _template_fields(template)
            if "set" in fields and not set_name:
                raise RuntimeError("The {set} field needs a 1001Tracklists set or --rb-set.")
            if "set_artist" in fields and not set_artist:
                raise RuntimeError("The {set_artist} field needs a known DJ or --rb-set-artist.")
            if "base_track" in fields and not base_track:
                raise RuntimeError("The {base_track} field needs wax edits or --rb-remix-of.")

        try:
            from pyrekordbox.config import get_config
            from pyrekordbox.utils import get_rekordbox_pid
        except ImportError as exc:
            raise RuntimeError("Install the Rekordbox extra first. See the Rekordbox section in the Wax README.") from exc
        if get_rekordbox_pid():
            raise RuntimeError("Quit Rekordbox before importing tracks.")
        database = args.rb_db or os.environ.get("WAX_REKORDBOX_DB")
        if not database:
            database = next((config["db_path"] for version in ("rekordbox7", "rekordbox6")
                             if (config := get_config(version)).get("db_path")), None)
        if not database or not (database := Path(database).expanduser().resolve()).is_file():
            raise RuntimeError("Could not find the Rekordbox master.db. Set its path with --rb-db.")
        genre = args.rb_genre.strip() if args.rb_genre else None
        if args.rb_energy_stars or (args.rb_genre_source == "audio" and not genre):
            analysis_python()
        return cls(library_root(args), database, paths, tags, genre, set_name, set_artist, base_track,
                   args.rb_genre_source or "metadata", args.rb_energy_stars, args.rb_overwrite_ratings)


def copy_audio(source: Path, destination: Path, *, force: bool = False) -> None:
    if source.resolve() == destination.resolve():
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    CachedAudio(source).save(destination.parent, destination=destination, force=force, independent=True)


@contextmanager
def _open_database(path: Path):
    from pyrekordbox import MasterDatabase
    from pyrekordbox.masterdb.models import DjmdArtist, DjmdContent, DjmdGenre
    from sqlalchemy import inspect

    db = MasterDatabase(path=path)

    def normalize_id(_session, row):
        # pyrekordbox creates numeric IDs for these tables but loads their stored IDs as text.
        if isinstance(row, (DjmdArtist, DjmdContent, DjmdGenre)) and isinstance(row.ID, int) and inspect(row).transient:
            with db.registry.disabled():
                row.ID = str(row.ID)

    try:
        with db:
            db.register_event("before_attach", normalize_id)
            yield db
    finally:
        db.engine.dispose()


def archive_existing(options: ImportOptions, tracks: list[DownloadTrack], audio_format: str) -> None:
    saved = existing_audio(options.root, audio_format)
    pending = {track.soundcloud_id for track in tracks if track.soundcloud_id} - saved.keys()
    if not pending:
        return
    matches = defaultdict(list)
    try:
        with _open_database(options.database) as db:
            for row in db.get_content():
                if not row.FolderPath:
                    continue
                path = Path(row.FolderPath)
                match = SOURCE_ID.search(path.stem)
                if match and match[1] in pending and path.suffix.lower() == f".{audio_format}" and has_audio(path):
                    matches[match[1]].append(row)
            sources = [_preferred_content(db, rows, options.root).FolderPath for rows in matches.values()]
    except Exception as exc:
        raise RuntimeError(f"Could not read the Rekordbox collection ({type(exc).__name__}).") from exc
    for source in sources:
        path = Path(source)
        copy_audio(path, options.root / path.name)


def broad_genre(*values: str | None) -> str | None:
    for value in values:
        if not isinstance(value, str):
            continue
        key = normalized(value)
        if key in CANONICAL_GENRES:
            return CANONICAL_GENRES[key]
        words = f" {key} "
        for genre, aliases in GENRES:
            if any(f" {alias} " in words for alias in aliases):
                return genre
    return None


def _audio_genre(scores: dict[str, float]) -> str | None:
    groups: dict[str, float] = {}
    for label, score in scores.items():
        family, _, style = label.partition("---")
        if family == "Electronic":
            genre = broad_genre(style) or "Electronic"
        elif family == "Hip Hop" and style == "Trap":
            genre = "Trap"
        else:
            genre = GENRE_FAMILIES.get(family, "Unknown Genre")
        groups[genre] = max(groups.get(genre, 0), score)
    ranked = sorted(groups, key=groups.get, reverse=True)
    if not ranked or ranked[0] == "Unknown Genre" or groups[ranked[0]] < MIN_GENRE_SCORE:
        return None
    if len(ranked) > 1 and groups[ranked[0]] - groups[ranked[1]] < MIN_GENRE_MARGIN:
        return None
    return ranked[0]


def _file_metadata(path: Path) -> tuple[dict[str, str], float | None]:
    try:
        raw = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration:format_tags", "-of", "json", str(path)],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=15, check=True,
        )
        data = json.loads(raw.stdout).get("format", {})
        tags = {key.casefold(): value for key, value in data.get("tags", {}).items()}
        duration = float(data.get("duration", "nan"))
        return tags, duration if math.isfinite(duration) else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}, None


def _track_credit(title: str | None, artist: str | None) -> tuple[str, str]:
    return (" ".join((title or "").casefold().split()), " ".join((artist or "").casefold().split()))


def archive_local(
    root: Path, tracks: list[DownloadTrack], audio_format: str, output: Path, reuse_dirs: list[Path],
) -> list[DownloadTrack]:
    """Seed the permanent folder with verified local copies before Wax queues downloads."""
    saved = existing_audio(root, audio_format)
    by_id = existing_audio(output, audio_format) if output != root else {}
    by_credit: dict[tuple[str, str], list[tuple[Path, float]]] = defaultdict(list)
    inspected = set()
    unlabelled = []
    for directory in dict.fromkeys(path.expanduser().resolve() for path in reuse_dirs):
        if not directory.is_dir():
            raise RuntimeError(f"Reuse folder does not exist: {directory}")
        if directory == root:
            continue
        for path in sorted(directory.rglob("*")):
            if path.suffix.lower() != f".{audio_format}" or not path.is_file() or not path.stat().st_size:
                continue
            if any(part.startswith(".wax-") for part in path.relative_to(directory).parts[:-1]):
                continue
            path = path.resolve()
            if path in inspected or path.is_relative_to(root):
                continue
            inspected.add(path)
            if match := SOURCE_ID.search(path.stem):
                by_id.setdefault(match[1], path)
            else:
                unlabelled.append(path)

    if unlabelled:
        tracks = [lookup_track(track, require_id=True, require_duration=True)
                  if track.soundcloud_id not in saved and track.soundcloud_id not in by_id
                  and not (track.title and track.artist and track.duration and track.soundcloud_id) else track
                  for track in tracks]
    credits = {_track_credit(track.title, track.artist) for track in tracks
               if track.soundcloud_id not in saved and track.soundcloud_id not in by_id}
    if any(all(credit) for credit in credits):
        for path in unlabelled:
            tags, duration = _file_metadata(path)
            credit = _track_credit(tags.get("title"), tags.get("artist"))
            if all(credit) and credit in credits and duration and duration > 0:
                by_credit[credit].append((path, duration))

    resolved = []
    for track in tracks:
        candidates = by_credit.get(_track_credit(track.title, track.artist), ())
        if not unlabelled and (by_id or saved) and not track.soundcloud_id:
            track = lookup_track(track, require_id=True)
        track_id = track.soundcloud_id
        resolved.append(track)
        if not track_id or track_id in saved:
            continue
        source = by_id.get(track_id)
        name = source.name if source is not None else None
        if source is None and track.duration:
            matches = [path for path, duration in candidates if abs(duration - track.duration) <= 2]
            if len(matches) == 1:
                source = matches[0]
                title = source.stem.encode("utf-8", errors="replace")[:180].decode("utf-8", errors="ignore")
                name = f"{title} [{track_id}]{source.suffix}"
        if source is not None and name is not None:
            destination = root / name
            copy_audio(source, destination)
            saved[track_id] = destination
    return resolved


def _tag_parts(spec: str) -> tuple[str, str]:
    category, separator, template = spec.partition("/")
    if not separator:
        category, template = DEFAULT_TAG_CATEGORY, category
    category, template = category.strip(), template.strip()
    if not category or not template:
        raise RuntimeError("My Tags need a label and an existing Rekordbox category.")
    return category, template


def _tag_categories(db, tags: tuple[str, ...]) -> dict[str, str]:
    if not tags:
        return {}
    available = defaultdict(list)
    for row in db.get_my_tag(ParentID="root", Attribute=1):
        if row.Name and not row.rb_local_deleted:
            available[row.Name].append(row.ID)
    categories = {}
    for category in dict.fromkeys(_tag_parts(tag)[0] for tag in tags):
        matches = available.get(category, ())
        if len(matches) != 1:
            names = ", ".join(repr(name) for name, ids in sorted(available.items()) if len(ids) == 1)
            raise RuntimeError(f"Could not uniquely find My Tag category {category!r}. Available categories: {names or 'none'}.")
        categories[category] = matches[0]
    return categories


def _add_tag(db, content, category_id: str, label: str) -> None:
    from pyrekordbox.masterdb.models import DjmdMyTag, DjmdSongMyTag
    from sqlalchemy import func

    if not label or len(label) > 255:
        raise RuntimeError("A rendered My Tag needs between 1 and 255 characters.")
    matches = [row for row in db.get_my_tag(ParentID=category_id, Attribute=0, Name=label)
               if not row.rb_local_deleted]
    if len(matches) > 1:
        raise RuntimeError(f"Several My Tags match {label!r} in the selected category.")
    if matches:
        tag = matches[0]
    else:
        sequence = db.query(func.max(DjmdMyTag.Seq)).filter(DjmdMyTag.ParentID == category_id).scalar() or 0
        tag = DjmdMyTag.create(
            ID=str(db.generate_unused_id(DjmdMyTag, is_28_bit=False)), UUID=str(uuid4()),
            ParentID=category_id, Seq=sequence + 1, Name=label, Attribute=0,
            rb_data_status=256, rb_local_data_status=0, rb_local_deleted=0, rb_local_synced=0,
        )
        db.add(tag)
        db.flush()
    if any(not row.rb_local_deleted for row in db.get_my_tag_songs(MyTagID=tag.ID, ContentID=content.ID)):
        return
    track_number = db.query(func.max(DjmdSongMyTag.TrackNo)).filter(DjmdSongMyTag.MyTagID == tag.ID).scalar() or 0
    db.add(DjmdSongMyTag.create(
        ID=str(uuid4()), UUID=str(uuid4()), MyTagID=tag.ID, ContentID=content.ID, TrackNo=track_number + 1,
        rb_data_status=256, rb_local_data_status=0, rb_local_deleted=0, rb_local_synced=0,
    ))


def _playlist(db, path: tuple[str, ...], nodes: dict):
    parent = None
    for index, name in enumerate(path):
        is_folder = index < len(path) - 1
        location = path[:index + 1]
        node = nodes.get(location)
        if node is None:
            matches = db.get_playlist(Name=name, ParentID=parent.ID if parent is not None else "root").all()
            if len(matches) > 1:
                raise RuntimeError(f"Several Rekordbox playlists match {'/'.join(location)!r}.")
            if matches:
                node = matches[0]
            else:
                create = db.create_playlist_folder if is_folder else db.create_playlist
                node = create(name, parent=parent)
                db.flush()
            nodes[location] = node
        if not (node.is_folder if is_folder else node.is_playlist):
            raise RuntimeError(f"An incompatible Rekordbox playlist already occupies {'/'.join(location)!r}.")
        parent = node
    return parent


def _preferred_content(db, rows, root: Path):
    if len(rows) == 1:
        return rows[0]
    return max(rows, key=lambda row: (
        len(row.Cues), Path(row.FolderPath).is_relative_to(root),
        db.get_playlist_songs(ContentID=row.ID).count(), row.ID,
    ))


def _same_audio(path: Path, other: str | None) -> bool:
    if other:
        with suppress(OSError):
            return cmp(path, other, shallow=False)
    return False


def _find_content(db, identifiers, path: Path, track: DownloadTrack, title: str, artist: str | None, duration, root: Path):
    exact = db.get_content(FolderPath=str(path)).all()
    if exact:
        return _preferred_content(db, exact, root)
    match = SOURCE_ID.search(path.stem)
    source_id = track.soundcloud_id or (match[1] if match else None)
    identified = identifiers.get(source_id, ()) if source_id else ()
    if len(identified) == 1:
        return identified[0]
    if identified:
        available = [row for row in identified if has_audio(Path(row.FolderPath))]
        if available:
            identical = [row for row in available if _same_audio(path, row.FolderPath)] if len(available) > 1 else []
            return _preferred_content(db, identical or available, root)
        return None

    candidates = []
    if artist and duration:
        for row in db.get_content(Title=title, ArtistName=artist):
            tagged_id = SOURCE_ID.search(Path(row.FolderPath or "").stem)
            if source_id and tagged_id and tagged_id[1] != source_id:
                continue
            if row.Length and abs(duration - row.Length) <= 2:
                candidates.append(row)
    if len(candidates) > 1:
        candidates = [row for row in candidates if _same_audio(path, row.FolderPath)]
        if candidates:
            return _preferred_content(db, candidates, root)
    return candidates[0] if candidates else None


def _import_tracks(
    db, options: ImportOptions, tracks: list[tuple[DownloadTrack, Path]], analyses: dict[Path, AudioAnalysis],
) -> tuple[int, int]:
    categories = _tag_categories(db, options.tags)
    tags = [_tag_parts(spec) for spec in options.tags]
    identifiers = defaultdict(list)
    for row in db.get_content():
        if row.FolderPath and (match := SOURCE_ID.search(Path(row.FolderPath).stem)):
            identifiers[match[1]].append(row)
    nodes = {}
    added = 0
    for track, path in tracks:
        path = path.resolve(strict=True)
        if not path.is_relative_to(options.root) or not path.is_file() or path.stat().st_size == 0:
            raise RuntimeError(f"Expected completed audio in the permanent music folder, got {path}.")
        metadata, duration = _file_metadata(path)
        duration = duration or track.duration
        title = track.title or metadata.get("title") or SOURCE_ID.sub("", path.stem)
        artist = track.artist or metadata.get("artist")
        content = _find_content(db, identifiers, path, track, title, artist, duration, options.root)
        artist = (content.ArtistName if content is not None else None) or artist
        analysis = analyses.get(path)
        inferred_genre = _audio_genre(analysis.scores) if analysis and options.genre_source == "audio" else None
        genre = options.genre or inferred_genre or broad_genre(content.GenreName if content is not None else None)
        if not genre and options.genre_source == "metadata":
            genre = broad_genre(metadata.get("genre"), track.genre)
        rating = analysis.energy_stars * 51 if analysis and analysis.energy_stars is not None else None
        genre_id = None
        if genre and (content is None or inferred_genre and not options.genre and content.GenreName != genre):
            genre_row = db.get_genre(Name=genre).first() or db.add_genre(genre)
            genre_id = genre_row.ID
        if content is None:
            fields = {"Title": title}
            if duration:
                fields["Length"] = round(duration)
            if artist:
                artist_row = db.get_artist(Name=artist).first() or db.add_artist(artist)
                fields["ArtistID"] = artist_row.ID
            if genre_id is not None:
                fields["GenreID"] = genre_id
            if rating is not None:
                fields["Rating"] = rating
            content = db.add_content(str(path), **fields)
            if match := SOURCE_ID.search(path.stem):
                identifiers[match[1]].append(content)
            added += 1
        else:
            if genre_id is not None:
                content.GenreID = genre_id
            if rating is not None and (not content.Rating or options.overwrite_ratings):
                content.Rating = rating
        values = {"artist": artist or "Unknown Artist", "genre": genre or "Unknown Genre",
                  "set": options.set_name, "set_artist": options.set_artist, "base_track": options.base_track}
        for template in options.playlists:
            parts = tuple(" ".join(piece.format_map(values).replace("/", " – ").split()) for piece in template)
            if any(part in {"", ".", ".."} for part in parts):
                raise RuntimeError(f"The playlist template {'/'.join(template)!r} produced an empty or invalid name.")
            playlist = _playlist(db, parts, nodes)
            if not db.get_playlist_songs(PlaylistID=playlist.ID, ContentID=content.ID).first():
                db.add_to_playlist(playlist, content)
        for category, template in tags:
            _add_tag(db, content, categories[category], " ".join(template.format_map(values).split()))
    return added, len(tracks) - added


@contextmanager
def _database_lock(database: Path):
    from pyrekordbox.utils import get_rekordbox_pid

    with FileLock(str(database.with_name(f".{database.name}.wax.lock")), timeout=0):
        if get_rekordbox_pid():
            raise RuntimeError("Quit Rekordbox before importing tracks.")
        yield


def _recovery_path(database: Path) -> Path:
    return database.with_name(f".{database.name}.wax-playlists.json")


def _finish_playlist_commit(db, pending: Path) -> None:
    original = pending.with_name("masterPlaylists6.xml")
    recovery_files = f"Keep {pending} and the database backup."
    try:
        record = json.loads(pending.read_bytes())
        recovery_files = f"Keep {pending} and the database backup at {record['backup']}."
        current = original.read_bytes()
        target = record["xml"].encode("utf-8")
        unchanged = sha256(current).hexdigest() == record["original_hash"]
        usn = db.get_local_usn()
        if usn == record["after"] and (unchanged or current == target):
            expected = record["playlists"]
            actual = {row.ID: row for row in db.get_playlist() if row.ID in expected}
            # Rekordbox rounds the stored playlist timestamps to milliseconds.
            if actual.keys() != expected.keys() or any(
                row.UUID != expected[key][0] or abs((row.updated_at - datetime.fromisoformat(expected[key][1])).total_seconds()) > 1
                for key, row in actual.items()
            ):
                raise ValueError("the playlist rows do not match the staged import")
            if current != target:
                ElementTree.fromstring(target)
                atomic_write(original, target)
        elif usn != record["before"] or not unchanged:
            raise ValueError("the database or playlist XML changed after the failed import")
        pending.unlink()
    except (OSError, ValueError, KeyError, TypeError, AttributeError, ElementTree.ParseError) as exc:
        raise PlaylistRecoveryError(f"Rekordbox playlist recovery needs attention. {recovery_files} {exc}") from exc


def _recover_playlists(database: Path) -> None:
    pending = _recovery_path(database)
    if pending.exists():
        with _open_database(database) as db:
            _finish_playlist_commit(db, pending)


def prepare_import(options: ImportOptions) -> None:
    if not (options.tags or options.playlists or _recovery_path(options.database).exists()):
        return
    try:
        with _database_lock(options.database):
            _recover_playlists(options.database)
            with _open_database(options.database) as db:
                if options.playlists and db.playlist_xml is None:
                    raise RuntimeError("Rekordbox's masterPlaylists6.xml is required for playlist changes.")
                _tag_categories(db, options.tags)
    except Timeout as exc:
        raise RuntimeError("Another Wax process is importing into this Rekordbox database.") from exc


def _commit(db, pending: Path, backup: Path) -> None:
    playlist_xml = db.playlist_xml
    if playlist_xml is None:
        db.commit()
        return
    before = db.get_local_usn()
    after = db.autoincrement_usn()
    playlists = {}
    for playlist in db.get_playlist():
        entry = playlist_xml.get(playlist.ID)
        if entry is None:
            continue
        if abs((playlist.updated_at - entry["Timestamp"]).total_seconds()) > 1:
            playlist_xml.update(playlist.ID, updated_at=playlist.updated_at)
        playlists[playlist.ID] = [playlist.UUID, playlist.updated_at.isoformat()]
    if not playlist_xml.modified:
        db.commit(autoinc=False)
        return

    xml = playlist_xml.to_string()
    ElementTree.fromstring(xml.encode("utf-8"))
    if after == before:
        after = db.increment_local_usn()
    record = {"before": before, "after": after, "xml": xml, "playlists": playlists, "backup": str(backup),
              "original_hash": sha256(playlist_xml.path.read_bytes()).hexdigest()}
    atomic_write(pending, json.dumps(record).encode("utf-8"))
    # The committed database sequence tells a retry whether to publish the staged XML.
    db.playlist_xml = None
    try:
        db.commit(autoinc=False)
    finally:
        db.playlist_xml = playlist_xml
    _finish_playlist_commit(db, pending)


def _backup_usage(root: Path) -> str:
    size = 0
    for path in root.glob("????????-??????-*/*"):
        with suppress(OSError):
            if path.is_file():
                size += path.stat().st_size
    return f"Backup snapshots total {size / (1024 * 1024):,.1f} MiB."


def import_tracks(options: ImportOptions, tracks: list[tuple[DownloadTrack, Path]]) -> None:
    database = options.database
    analyses = {}
    audio_genre = options.genre_source == "audio" and not options.genre
    if audio_genre or options.energy_stars:
        files = [path.resolve(strict=True) for _, path in tracks]
        if any(not path.is_relative_to(options.root) for path in files):
            raise RuntimeError("Essentia analysis needs the completed audio in the permanent music folder.")
        analyses = analyze_audio(files, genre=audio_genre, energy=options.energy_stars)
        unavailable = sum(not result.scores and result.energy_stars is None for result in analyses.values())
        if unavailable:
            console.print(f"Essentia could not analyze {unavailable} tracks.", style="yellow")
    backup_root = options.root / ".wax-rekordbox-backups"
    backup_root.mkdir(parents=True, exist_ok=True)
    backup = None
    try:
        with _database_lock(database):
            _recover_playlists(database)
            backup = Path(mkdtemp(prefix=datetime.now().strftime("%Y%m%d-%H%M%S-"), dir=backup_root))
            for source in (database, *(database.with_name(database.name + suffix) for suffix in ("-wal", "-shm", "-journal")),
                           database.with_name("masterPlaylists6.xml")):
                if source.is_file():
                    shutil.copy2(source, backup / source.name)
            with _open_database(database) as db:
                if options.playlists and db.playlist_xml is None:
                    raise RuntimeError("Rekordbox's masterPlaylists6.xml is required for playlist changes.")
                try:
                    added, reused = _import_tracks(db, options, tracks, analyses)
                    _commit(db, _recovery_path(database), backup)
                except BaseException:
                    db.rollback()
                    raise
    except Timeout as exc:
        raise RuntimeError("Another Wax process is importing into this Rekordbox database.") from exc
    except PlaylistRecoveryError:
        raise
    except RuntimeError as exc:
        if backup is None:
            raise
        raise RuntimeError(f"{exc} Rekordbox backup at {backup}. {_backup_usage(backup_root)}") from exc
    except Exception as exc:
        raise RuntimeError(
            f"Rekordbox import could not finish ({type(exc).__name__}). Backup at {backup}. {_backup_usage(backup_root)}"
        ) from exc
    print(f"Rekordbox added {added} tracks and reused {reused}. Database backup at {backup}. {_backup_usage(backup_root)}")
