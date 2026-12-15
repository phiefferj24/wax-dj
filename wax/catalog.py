import re
import unicodedata
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

from yt_dlp import YoutubeDL
from yt_dlp.extractor.soundcloud import SoundcloudPagedPlaylistBaseIE
from yt_dlp.networking.exceptions import HTTPError
from yt_dlp.utils import ExtractorError

from .rate_limit import RateLimited, SoundCloudRetries, retry_delay
from .soundcloud_urls import API_HOSTS, profile_url, resolve_share_url, resource_kind, soundcloud_url, track_url

EDIT_WORDS = re.compile(r"\b(?:remix(?:es)?|rmx|edit(?:s)?|bootleg|flip|rework|mashup|refix|vip|mix)\b", re.I)
TRAILING_NOTE = re.compile(r"\s*(?:\([^()]*\)|\[[^\[\]]*\])\s*$")


@dataclass(frozen=True)
class Track:
    id: str
    url: str
    title: str
    genre: str | None
    likes: int | None
    plays: int | None
    artist: str | None = None
    duration: float | None = None

    def for_download(self) -> "DownloadTrack":
        return DownloadTrack(self.url, self.title, self.artist, self.duration, self.id, self.genre)


@dataclass(frozen=True)
class Artist:
    id: str
    url: str
    name: str
    followers: int
    verified: bool


@dataclass(frozen=True)
class DownloadTrack:
    url: str
    title: str | None = None
    artist: str | None = None
    duration: float | None = None
    id: str | None = None
    genre: str | None = None

    @property
    def soundcloud_id(self) -> str | None:
        if self.id and re.fullmatch(r"(?:soundcloud:tracks:)?[0-9]+", self.id):
            return self.id.rsplit(":", 1)[-1]
        parsed = urlsplit(self.url)
        if parsed.hostname in API_HOSTS and (match := re.fullmatch(r"/tracks/([0-9]+)", parsed.path)):
            return match[1]
        return None


def normalized(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value.casefold())
    plain = "".join(char for char in decomposed if not unicodedata.combining(char))
    return " ".join(re.findall(r"[^\W_]+", plain, flags=re.UNICODE))


def _number(value) -> int | None:
    return int(value) if str(value).isdecimal() else None


def download_metadata(url: str, item: dict) -> DownloadTrack:
    credit = (item.get("publisher_metadata") or {}).get("artist")
    artist = credit or (item.get("user") or {}).get("username")
    duration = _number(item.get("duration"))
    track_id = item.get("id") or item.get("urn")
    return DownloadTrack(url, item.get("title"), artist, duration / 1000 if duration else None,
                         str(track_id) if track_id else None, item.get("genre"))


def _track(item: dict) -> Track | None:
    url = track_url(item.get("permalink_url") or item.get("uri") or "")
    track_id = item.get("id") or item.get("urn")
    if not url or not track_id or not item.get("title"):
        return None
    likes = _number(item.get("likes_count"))
    metadata = download_metadata(url, item)
    return Track(
        str(track_id), url, item["title"], (item.get("genre") or "").strip() or None,
        likes if likes is not None else _number(item.get("favoritings_count")),
        _number(item.get("playback_count")), metadata.artist, metadata.duration,
    )


def _artist(item: dict) -> Artist | None:
    url = soundcloud_url(item.get("permalink_url") or "")
    if not url or resource_kind(url) != "artist" or not item.get("id") or not item.get("username"):
        return None
    return Artist(
        str(item["id"]), profile_url(url), item["username"],
        _number(item.get("followers_count")) or 0, bool(item.get("verified")),
    )


def _popularity(tracks: Iterable[Track], count: int) -> list[Track]:
    unique = {track.id: track for track in tracks}
    return sorted(unique.values(), key=lambda track: (track.likes or 0, track.plays or 0), reverse=True)[:count]


class Catalog:
    """Read SoundCloud catalog data using yt-dlp's client without opening audio streams."""

    def __init__(self, downloader: YoutubeDL):
        self.extractor = SoundcloudPagedPlaylistBaseIE(downloader)
        self.extractor._HEADERS = {}
        self.retries = SoundCloudRetries()

    def _request(self, endpoint: str, params: dict | None = None) -> dict:
        def read():
            try:
                # Reuse yt-dlp's SoundCloud session and transport for the metadata fields
                # that its generic flat profile output drops, including likes and genre.
                self.extractor.initialize()
                return self.extractor._call_api(
                    self.extractor._API_V2_BASE + endpoint, "SoundCloud catalog",
                    query=params, headers=self.extractor._HEADERS,
                    impersonate=self.extractor._browser_impersonate_target,
                )
            except ExtractorError as exc:
                if isinstance(exc.cause, HTTPError):
                    status = exc.cause.status
                    headers = exc.cause.response.headers
                    if status == 429:
                        delay = retry_delay("\n".join(
                            f"{header}: {headers[header]}" for header in ("Retry-After", "X-Ratelimit-Reset")
                            if header in headers
                        ))
                        raise RateLimited(delay) from exc
                    raise RuntimeError(f"SoundCloud could not complete the lookup (HTTP {status}).") from exc
                raise RuntimeError("SoundCloud could not complete the lookup.") from exc

        try:
            payload = self.retries.run(read)
        except RateLimited as exc:
            raise RuntimeError("SoundCloud kept rate-limiting the catalog lookup. Try again later.") from exc
        if not isinstance(payload, dict):
            raise RuntimeError("SoundCloud returned an unexpected catalog response.")
        return payload

    def resolve(self, url: str) -> dict:
        url = resolve_share_url(url)
        parsed = urlsplit(url)
        if parsed.netloc in API_HOSTS:
            return self._request(parsed.path.lstrip("/"), {k: v[0] for k, v in parse_qs(parsed.query).items()})
        return self._request("resolve", {"url": url})

    def artists(self, value: str) -> list[Artist]:
        if url := soundcloud_url(value):
            kind = resource_kind(url)
            if kind not in {"artist", "short"}:
                raise RuntimeError("Provide a SoundCloud profile link or an artist name.")
            item = self.resolve(profile_url(url) if kind == "artist" else url)
            artist = _artist(item)
            return [artist] if artist else []
        payload = self._request("search/users", {"q": value, "limit": 8})
        artists = [artist for item in payload.get("collection", []) if (artist := _artist(item))]
        exact = [artist for artist in artists if normalized(artist.name) == normalized(value)]
        verified = [artist for artist in exact if artist.verified]
        if len(verified) == 1:
            return verified
        if len(exact) == 1:
            return exact
        return artists

    def _paged_tracks(self, endpoint: str, params: dict) -> Iterator[Track]:
        seen = set()
        while True:
            page = self._request(endpoint, params)
            for item in page.get("collection") or []:
                if isinstance(item, dict) and (track := _track(item)):
                    yield track
            next_url = page.get("next_href")
            if not next_url:
                return
            next_page = urlsplit(next_url)
            if next_page.scheme != "https" or next_page.netloc not in API_HOSTS or next_page.path != f"/{endpoint}":
                raise RuntimeError("SoundCloud returned an unexpected catalog page.")
            params = {k: v[0] for k, v in parse_qs(next_page.query).items() if k != "client_id"}
            key = tuple(sorted(params.items()))
            if key in seen:
                raise RuntimeError("SoundCloud repeated a catalog page.")
            seen.add(key)

    def search_tracks(self, query: str, count: int) -> list[Track]:
        tracks: dict[str, Track] = {}
        params = {"q": query, "limit": min(count, 200), "linked_partitioning": 1}
        for track in self._paged_tracks("search/tracks", params):
            tracks.setdefault(track.id, track)
            if len(tracks) == count:
                break
        return list(tracks.values())

    def top_tracks(self, artist: Artist, count: int) -> list[Track]:
        if not artist.id.isdecimal():
            raise RuntimeError("SoundCloud returned an invalid artist ID.")
        tracks = self._paged_tracks(f"users/{artist.id}/tracks", {"limit": 200, "linked_partitioning": 1})
        return _popularity(tracks, count)

    def edits(self, value: str, count: int) -> tuple[str, list[Track]]:
        title = value
        source_id = ""
        uploader = ""
        if url := soundcloud_url(value):
            if resource_kind(url) not in {"track", "short"}:
                raise RuntimeError("Provide a SoundCloud song link or a song title.")
            item = self.resolve(url)
            if item.get("kind") != "track" or not item.get("title"):
                raise RuntimeError("The SoundCloud link did not resolve to a song.")
            source_id = str(item.get("id") or item.get("urn") or "")
            title = item["title"]
            uploader = download_metadata(url, item).artist or ""

        base = title
        while stripped := TRAILING_NOTE.sub("", base).strip():
            if stripped == base:
                break
            base = stripped
        parts = re.split(r"\s+[-–—]\s+", base, maxsplit=1)
        artist = normalized(parts[0]) if len(parts) == 2 else ""
        core = normalized(parts[-1])
        if not core:
            raise RuntimeError("Provide a song title to search.")
        if uploader and normalized(uploader) not in normalized(base):
            base = f"{uploader} {base}"

        results = []
        search_limit = min(200, max(count * 3, 25))
        for version in ("remix", "edit", "bootleg"):
            payload = self._request("search/tracks", {"q": f"{base} {version}", "limit": search_limit})
            for item in payload.get("collection", []):
                track = _track(item)
                if not track or track.id == source_id or not EDIT_WORDS.search(track.title):
                    continue
                if f" {core} " not in f" {normalized(track.title)} ":
                    continue
                parts = re.split(r"\s+[-–—]\s+", track.title, maxsplit=1)
                if (artist and len(parts) == 2 and f" {core} " in f" {normalized(parts[1])} "
                        and f" {artist} " not in f" {normalized(parts[0])} "):
                    continue
                results.append(track)
        return title, _popularity(results, count)
