import keyring
from keyring.errors import KeyringError, NoKeyringError
from yt_dlp import YoutubeDL
from yt_dlp.extractor.soundcloud import SoundcloudIE
from yt_dlp.utils import ExtractorError

SERVICE = "wax-dj"
ACCOUNT = "soundcloud-oauth"


def load_token() -> str | None:
    try:
        return keyring.get_password(SERVICE, ACCOUNT)
    except NoKeyringError:
        return None
    except KeyringError as exc:
        raise RuntimeError("Could not read the saved SoundCloud sign-in. Unlock your system credential store.") from exc


def oauth_options(token: str | None) -> dict[str, str]:
    return {"username": "oauth", "password": token} if token else {}


def save_verified_token(token: str) -> None:
    token = token.strip()
    if token.lower().startswith("oauth "):
        token = token[6:].strip()
    if not token or any(char.isspace() for char in token):
        raise RuntimeError("Enter a SoundCloud OAuth token or sign in with `wax setup`.")
    # The extractor's supported OAuth login validates the session without fetching a track.
    try:
        with YoutubeDL({"quiet": True, "no_warnings": True, "socket_timeout": 20, **oauth_options(token)}) as ydl:
            extractor = SoundcloudIE(ydl)
            extractor._HEADERS = {}
            extractor.initialize()
            accepted = bool(extractor._HEADERS.get("Authorization"))
    except ExtractorError as exc:
        raise RuntimeError("Could not verify the SoundCloud session. Try `wax setup` again.") from exc
    if not accepted:
        raise RuntimeError("SoundCloud did not accept that session. Sign in again with `wax setup`.")

    try:
        keyring.set_password(SERVICE, ACCOUNT, token)
    except KeyringError as exc:
        raise RuntimeError("Could not save the SoundCloud sign-in. Set up and unlock your system credential store.") from exc
