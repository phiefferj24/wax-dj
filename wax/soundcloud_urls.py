import re
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, build_opener

from .rate_limit import RateLimited, SoundCloudRetries, retry_delay

WEB_HOSTS = {"soundcloud.com", "www.soundcloud.com", "m.soundcloud.com"}
API_HOSTS = {"api.soundcloud.com", "api-v2.soundcloud.com"}
SHORT_HOSTS = {"on.soundcloud.com", "snd.sc"}


def soundcloud_url(value: str) -> str | None:
    value = value.strip()
    url = urlsplit("https:" + value if value.startswith("//") else value)
    if url.scheme not in {"http", "https"}:
        return None
    query = parse_qs(url.query)
    path = url.path.rstrip("/")
    host = url.netloc.lower()
    if host == "w.soundcloud.com" and path == "/player":
        target = query.get("url", [""])[0]
        if "secret_token" in query:
            target += ("&" if "?" in target else "?") + urlencode(
                {"secret_token": query["secret_token"][0]}
            )
        if urlsplit(target).netloc.lower() != "w.soundcloud.com":
            return soundcloud_url(target)
        return None
    if host in API_HOSTS:
        match = re.fullmatch(r"/(tracks|playlists|users)/(?:soundcloud(?::|%3a)\1(?::|%3a))?(\d+)", path, re.I)
        if not match:
            return None
        path = f"/{match[1].lower()}/{match[2]}"
        host = "api.soundcloud.com"
    elif host in WEB_HOSTS:
        if not path or "//" in path:
            return None
        host = "soundcloud.com"
    elif host not in SHORT_HOSTS or not path:
        return None
    token = urlencode({"secret_token": query["secret_token"][0]}) if "secret_token" in query else ""
    return urlunsplit(("https", host, path, token, ""))


def resource_kind(url: str) -> str | None:
    parsed = urlsplit(url)
    parts = parsed.path.strip("/").split("/")
    if parsed.netloc in SHORT_HOSTS:
        return "short"
    if parsed.netloc in API_HOSTS:
        return {"tracks": "track", "playlists": "playlist", "users": "artist"}.get(parts[0])
    if len(parts) == 1 or (len(parts) == 2 and parts[1] in {"tracks", "popular-tracks"}):
        return "artist"
    if len(parts) in {3, 4} and parts[1] == "sets":
        return "playlist"
    if parts[1] in {"sets", "albums", "likes", "reposts", "spotlight", "comments", "followers", "following"}:
        return None
    if len(parts) == 2 or (len(parts) == 3 and parts[-1].startswith("s-")):
        return "track"
    return None


def track_url(value: str) -> str | None:
    url = soundcloud_url(value)
    if url and resource_kind(url) in {"track", "short"}:
        return url
    return None


def profile_url(url: str) -> str:
    parsed = urlsplit(url)
    if parsed.netloc in WEB_HOSTS:
        return "https://soundcloud.com/" + quote(parsed.path.split("/")[1], safe="%")
    return url


class _ReadRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        return None


def resolve_share_url(url: str) -> str:
    if resource_kind(url) != "short":
        return url
    opener = build_opener(_ReadRedirect())

    def read_redirect():
        try:
            with opener.open(url, timeout=15) as response:
                return response.headers.get("Location")
        except HTTPError as exc:
            with exc:
                if exc.code in {301, 302, 303, 307, 308}:
                    return exc.headers.get("Location")
                if exc.code == 429:
                    raise RateLimited(retry_delay(exc.headers.as_string())) from exc
                raise RuntimeError(f"SoundCloud could not resolve the share link (HTTP {exc.code}).") from exc
        except (URLError, TimeoutError) as exc:
            raise RuntimeError("SoundCloud could not resolve the share link.") from exc

    retries = SoundCloudRetries()
    for _ in range(4):
        try:
            redirect = retries.run(read_redirect)
        except RateLimited as exc:
            raise RuntimeError("SoundCloud kept rate-limiting the share link lookup. Try again later.") from exc
        target = soundcloud_url(urljoin(url, redirect)) if redirect else None
        if not target or target == url:
            break
        if resource_kind(target) != "short":
            return target
        url = target
    raise RuntimeError("SoundCloud did not return a track, playlist, or profile for the share link.")
