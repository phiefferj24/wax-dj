import json
import re
import subprocess
import sys
from dataclasses import dataclass

from .catalog import DownloadTrack, normalized
from .rate_limit import RATE_LIMIT, RateLimited, retry_delay

VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
MAX_VIDEO_ATTEMPTS = 3
PRESENTATION = (
    r"(?:official\s+)?(?:music video|lyric video|audio|video|visuali[sz]er|lyrics?)|hd|4k|original mix|free download"
)
TITLE_DECORATION = re.compile(
    rf"\s*(?:\(\s*(?:{PRESENTATION})\s*\)|\[\s*(?:{PRESENTATION})\s*\]"
    r"|\s+(?:official (?:music video|video|audio)|lyrics|visuali[sz]er))\s*$", re.I,
)
VERSION_WORDS = re.compile(
    r"\b(?:remix|rework|bootleg|flip|refix|vip|edit|mix|extended|live|cover|instrumental|"
    r"karaoke|acoustic|demo|version|remaster(?:ed)?|sped|slowed|nightcore|mashup|remake)\b", re.I,
)
VERSION_LABEL = re.compile(r"(?:(?:original|extended|radio|club|vip) )?(?:edit|mix|version)", re.I)


@dataclass(frozen=True)
class YouTubeMatch:
    url: str
    title: str


def downloader_command() -> list[str]:
    # Keep the YouTube process separate from Wax's SoundCloud sign-in.
    return [sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-plugin-dirs", "--use-extractors", "youtube.*"]


def _title_key(title: str, artist: str) -> str:
    while cleaned := TITLE_DECORATION.sub("", title):
        if cleaned == title:
            break
        title = cleaned
    key = normalized(title)
    if artist:
        key = key.removeprefix(f"{artist} ").removesuffix(f" {artist}")
    return key


def _artist(track: DownloadTrack) -> str:
    # Label accounts sometimes upload a title with the actual artist in front.
    parts = re.split(r"\s+[-–—]\s+", track.title or "", maxsplit=1)
    if len(parts) == 2 and not VERSION_LABEL.fullmatch(parts[1]):
        return normalized(parts[0])
    return normalized(track.artist or "")


def _ranked_matches(track: DownloadTrack, entries: list[dict]) -> list[YouTubeMatch]:
    artist = _artist(track)
    target = _title_key(track.title or "", artist)
    if not target:
        return []

    ranked = []
    for entry in entries:
        video_id = entry.get("id") or ""
        candidate = entry.get("title") or ""
        if (
            not VIDEO_ID.fullmatch(video_id)
            or entry.get("live_status") in {"is_live", "is_upcoming", "was_live", "post_live"}
        ):
            continue

        channel = normalized(entry.get("channel") or entry.get("uploader") or "")
        official_channel = bool(artist and channel.removesuffix(" topic").removesuffix(" official") == artist)
        credited_title = bool(artist and normalized(candidate).startswith(f"{artist} "))
        candidate_key = _title_key(candidate, artist)
        exact = candidate_key == target
        # An artist's own upload can append an informal subtitle to the title.
        # Keep version labels such as remix, extended, or live in the match.
        subtitle = re.search(r"\s*[([]([^()[\]]+)[)\]]\s*$", candidate)
        official_subtitle = bool(
            official_channel and subtitle and not VERSION_WORDS.search(subtitle[1])
            and _title_key(candidate[:subtitle.start()], artist) == target
        )
        if not (exact or official_subtitle):
            continue

        length = entry.get("duration")
        if isinstance(length, (int, float)) and length < 30 and (not track.duration or track.duration >= 30):
            continue
        known_duration = bool(track.duration and isinstance(length, (int, float)) and length > 0)
        difference = abs(length - track.duration) if known_duration else 0
        if known_duration and difference > max(8, track.duration * 0.08):
            continue
        if artist and not (official_channel or credited_title):
            continue
        if not artist and not known_duration:
            continue

        rank = (official_channel, exact, known_duration, -difference, bool(entry.get("channel_is_verified")))
        ranked.append((rank, YouTubeMatch(f"https://www.youtube.com/watch?v={video_id}", candidate)))
    ranked.sort(key=lambda item: item[0], reverse=True)
    return [match for _, match in ranked]


def search_commands(track: DownloadTrack):
    if not track.title:
        return
    query = " ".join(track.title.split())
    artist = _artist(track)
    if track.artist and artist == normalized(track.artist) and f" {artist} " not in f" {normalized(query)} ":
        query = f"{track.artist} {query}"

    for suffix in (" official audio", ""):
        yield [
            *downloader_command(), "--flat-playlist", "--simulate", "--dump-single-json",
            "--retries", "0", "--extractor-retries", "0", "--socket-timeout", "15",
            "--", f"ytsearch12:{query}{suffix}",
        ]


def search_results(track: DownloadTrack, result: subprocess.CompletedProcess[str]) -> list[YouTubeMatch]:
    if RATE_LIMIT.search(result.stderr):
        raise RateLimited(retry_delay(result.stderr))
    if result.returncode:
        raise RuntimeError("YouTube search failed")
    try:
        payload = json.loads(result.stdout)
    except ValueError as exc:
        raise RuntimeError("YouTube returned unexpected search results") from exc
    if not isinstance(payload, dict):
        raise RuntimeError("YouTube returned unexpected search results")
    entries = [entry for entry in (payload.get("entries") or []) if isinstance(entry, dict)]
    return _ranked_matches(track, entries)


def find_matches(track: DownloadTrack):
    seen = set()
    for command in search_commands(track):
        try:
            result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True,
                                    text=True, errors="replace", timeout=35)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("YouTube search failed") from exc
        for match in search_results(track, result):
            if match.url not in seen:
                seen.add(match.url)
                yield match
