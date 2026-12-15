import re
import time
from html.parser import HTMLParser
from urllib.parse import urlsplit, urlunsplit

from playwright.sync_api import Error as BrowserError
from playwright.sync_api import TimeoutError as BrowserTimeout
from playwright.sync_api import sync_playwright

from .catalog import DownloadTrack
from .soundcloud_urls import track_url

TRACKLIST_HOST = "www.1001tracklists.com"
TRACK_ROWS = ".tlpItem"
MEDIA_CONTROLS = (
    '.tlpItem .mediaRow [onclick*="MediaViewer"]:is(.fa-soundcloud, :has(.fa-soundcloud)), '
    '.tlpItem .mediaRow a:is([href*="soundcloud.com"], [href*="snd.sc"]), '
    '.tlpItem .mediaRow iframe:is([src*="soundcloud.com"], [data-src*="soundcloud.com"])'
)
MEDIA_PARAMETERS = re.compile(
    r"\b(idObject|idItem|idSource|idMediaType|viewSource|viewItem)\s*:\s*['\"]?(\d+)"
)


def tracklist_url(value: str) -> str:
    url = urlsplit(value)
    if (
        url.scheme in {"http", "https"}
        and url.netloc.lower() == "1001.tl"
        and re.fullmatch(r"/[a-z0-9]+/?", url.path, re.I)
    ):
        return urlunsplit(("https", "1001.tl", url.path, "", ""))
    if (
        url.scheme not in {"http", "https"}
        or url.netloc.lower() not in {TRACKLIST_HOST, "1001tracklists.com"}
        or not re.match(r"^/tracklist/[a-z0-9]+(?:/|$)", url.path, re.I)
    ):
        raise ValueError("Provide a 1001Tracklists set URL or a 1001.tl share link.")
    return urlunsplit(("https", TRACKLIST_HOST, url.path, url.query, ""))


class SoundCloudPlayer(HTMLParser):
    def __init__(self):
        super().__init__()
        self.url = None

    def handle_starttag(self, tag, attrs):
        if tag == "iframe" and not self.url:
            self.url = track_url(dict(attrs).get("src") or "")


def media_urls(payload: dict) -> list[str]:
    if not isinstance(payload, dict) or payload.get("success") is not True or not isinstance(payload.get("data"), list):
        raise RuntimeError("the site did not return a media list")
    urls = []
    for entry in payload["data"]:
        if str(entry.get("source")) != "10" or entry.get("isDeleted"):
            continue
        player = SoundCloudPlayer()
        player.feed(entry.get("player") or "")
        player_id = str(entry.get("playerId", ""))
        url = player.url
        if not url and player_id.isdecimal():
            url = f"https://api.soundcloud.com/tracks/{player_id}"
        if url:
            urls.append(url)
    return urls


class MediaLookupBlocked(RuntimeError):
    pass


def get_media(page, params: dict[str, str]) -> list[str]:
    for attempt in range(2):
        time.sleep(0.25 if attempt == 0 else 1)
        try:
            response = page.request.get(
                f"https://{TRACKLIST_HOST}/ajax/get_medialink.php",
                params=params,
                headers={"Referer": page.url, "X-Requested-With": "XMLHttpRequest"},
                timeout=15000,
                max_redirects=0,
            )
            try:
                if response.status in {403, 429, 503}:
                    raise MediaLookupBlocked(f"1001Tracklists returned HTTP {response.status}")
                if not response.ok:
                    raise RuntimeError(f"HTTP {response.status}")
                return media_urls(response.json())
            finally:
                response.dispose()
        except MediaLookupBlocked:
            raise
        except (ValueError, RuntimeError, BrowserError):
            if attempt == 1:
                raise
    raise AssertionError("media lookup must return links or raise an error")


def collect_media_controls(page) -> list[dict]:
    # Visit the full tracklist because player controls can appear after their rows.
    return page.evaluate(
        """async ({ rowSelector, controlSelector }) => {
            const controls = new Map();
            const originalY = window.scrollY;
            const firstRow = document.querySelector(rowSelector);
            firstRow.scrollIntoView({ block: 'start', behavior: 'instant' });
            let settled = 0;
            const deadline = performance.now() + 60_000;
            try {
                while (settled < 5 && performance.now() < deadline) {
                    await new Promise(resolve => setTimeout(resolve, 200));
                    const rows = Array.from(document.querySelectorAll(rowSelector));
                    const order = new Map(rows.map((row, index) => [row, index]));
                    const previousCount = controls.size;
                    for (const element of document.querySelectorAll(controlSelector)) {
                        const row = element.closest(rowSelector);
                        const control = {
                            index: order.get(row),
                            onclick: element.getAttribute('onclick'),
                            url: element.href || element.getAttribute('data-src') || element.src,
                            title: row.querySelector('meta[itemprop="name"]')?.content,
                            artist: row.querySelector('meta[itemprop="byArtist"]')?.content,
                        };
                        controls.set(JSON.stringify(control), control);
                    }
                    const bottom = rows.reduce((y, row) => Math.max(y, row.getBoundingClientRect().bottom), 0);
                    const previousY = window.scrollY;
                    if (bottom > window.innerHeight) {
                        window.scrollBy({ top: Math.floor(window.innerHeight * 0.75), behavior: 'instant' });
                    }
                    const changed = window.scrollY !== previousY || controls.size !== previousCount;
                    settled = changed ? 0 : settled + 1;
                }
                return [...controls.values()].sort((a, b) => a.index - b.index);
            } finally {
                window.scrollTo({ top: originalY, behavior: 'instant' });
            }
        }""",
        {"rowSelector": TRACK_ROWS, "controlSelector": MEDIA_CONTROLS},
    )


def collect_tracks(url: str) -> tuple[list[DownloadTrack], list[str], str]:
    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(headless=False)
        except BrowserError as exc:
            if "Executable doesn't exist" in str(exc):
                raise RuntimeError("Run `python -m playwright install chromium` to install the browser.") from exc
            raise RuntimeError(f"Could not launch Chromium. {exc.message.splitlines()[0]}") from exc
        try:
            page = browser.new_page()
            response = page.goto(url, wait_until="domcontentloaded", timeout=45000)
            if response and response.status in {404, 429, 503}:
                raise RuntimeError(f"1001Tracklists returned HTTP {response.status} for this set.")
            if urlsplit(page.url).netloc != TRACKLIST_HOST:
                raise RuntimeError("1001Tracklists redirected away from the tracklist site.")
            page.locator(TRACK_ROWS).first.wait_for(state="attached", timeout=90000)
            set_name = page.evaluate("document.querySelector('meta[property=\"og:title\"]')?.content || document.title")
            set_name = re.sub(r"\s*(?:\||-|–)\s*1001Tracklists\s*$", "", set_name, flags=re.I).strip()
            controls = collect_media_controls(page)
            tracks: dict[str, DownloadTrack] = {}
            failures = []
            seen_requests = set()
            players_blocked = False
            for control in controls:
                title = control.get("title")
                artist = control.get("artist")
                if control.get("url"):
                    direct_url = track_url(control["url"])
                    if direct_url:
                        tracks.setdefault(direct_url, DownloadTrack(direct_url, title, artist))
                if players_blocked or not control.get("onclick"):
                    continue
                params = dict(MEDIA_PARAMETERS.findall(control["onclick"]))
                if not {"idObject", "idItem"} <= params.keys():
                    failures.append("could not identify a SoundCloud player in a track row")
                    continue
                key = tuple(sorted(params.items()))
                if key in seen_requests:
                    continue
                seen_requests.add(key)
                try:
                    for media_url in get_media(page, params):
                        tracks.setdefault(media_url, DownloadTrack(media_url, title, artist))
                except MediaLookupBlocked as exc:
                    failures.append(f"{exc}. Remaining players were skipped")
                    players_blocked = True
                except (ValueError, RuntimeError, BrowserError):
                    failures.append(f"could not read the SoundCloud player for track {params['idItem']}")
            return list(tracks.values()), failures, set_name
        except BrowserTimeout as exc:
            raise RuntimeError(
                "1001Tracklists did not load any track rows. Open the set in a browser to check it. "
                "If the Chromium window asks for verification, complete it while wax waits."
            ) from exc
        except BrowserError as exc:
            raise RuntimeError(f"Could not read the 1001Tracklists page. {exc.message.splitlines()[0]}") from exc
        finally:
            browser.close()
