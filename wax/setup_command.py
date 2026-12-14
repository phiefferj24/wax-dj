import getpass
import subprocess
import sys
import time
import warnings
import webbrowser

from playwright.sync_api import Error as BrowserError
from playwright.sync_api import sync_playwright

from .auth import save_verified_token
from .terminal import console

SOUNDCLOUD = "https://soundcloud.com"
SIGN_IN_URL = f"{SOUNDCLOUD}/signin"
SIGN_IN_TIMEOUT = 300


def register(subparsers) -> None:
    parser = subparsers.add_parser("setup", help="Sign in to SoundCloud for Wax")
    sign_in = parser.add_mutually_exclusive_group()
    sign_in.add_argument(
        "--browser", action="store_true", help="use your default browser, then paste your SoundCloud session token"
    )
    sign_in.add_argument("--token", action="store_true", help="paste an existing OAuth token into a hidden prompt")
    parser.set_defaults(run=run)


def browser_token() -> str:
    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(headless=False)
        except BrowserError as exc:
            if "Executable doesn't exist" not in str(exc):
                raise RuntimeError("Could not open Chromium for SoundCloud sign-in.") from exc
            console.print("Installing Chromium for SoundCloud sign-in…")
            result = subprocess.run([sys.executable, "-m", "playwright", "install", "chromium", "--no-shell"])
            if result.returncode:
                raise RuntimeError("Chromium installation failed. An existing token can be entered with `wax setup --token`.")
            try:
                browser = playwright.chromium.launch(headless=False)
            except BrowserError as launch_error:
                raise RuntimeError("Could not open Chromium for SoundCloud sign-in.") from launch_error

        try:
            context = browser.new_context()
            page = context.new_page()
            page.goto(SIGN_IN_URL, wait_until="domcontentloaded", timeout=30000)
            console.print("Sign in to SoundCloud in the browser window. Wax will finish when you’re signed in.")
            deadline = time.monotonic() + SIGN_IN_TIMEOUT
            while browser.is_connected() and context.pages and time.monotonic() < deadline:
                for cookie in context.cookies(SOUNDCLOUD):
                    if cookie["name"] == "oauth_token" and cookie["value"]:
                        return cookie["value"]
                time.sleep(0.5)
        except BrowserError as exc:
            raise RuntimeError(
                "The SoundCloud sign-in window closed or could not load. Try `wax setup --browser`."
            ) from exc
        finally:
            browser.close()
    raise RuntimeError("SoundCloud sign-in did not finish. Try `wax setup --browser` to use your regular browser.")


def run(args) -> int:
    if args.token or args.browser:
        if not sys.stdin.isatty():
            raise RuntimeError("Open an interactive terminal to enter your SoundCloud token privately.")
        if args.browser:
            console.print(f"Sign in to your SoundCloud account in your regular browser at {SIGN_IN_URL}.")
            console.print(
                "On soundcloud.com, open your browser's developer tools and find the oauth_token cookie. "
                "In Chrome, go to Application → Cookies → https://soundcloud.com. "
                "Copy its value into the hidden prompt below."
            )
            try:
                webbrowser.open(SIGN_IN_URL)
            except (OSError, webbrowser.Error):
                pass  # The link above also works when opened manually.
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            try:
                token = getpass.getpass("SoundCloud OAuth token (hidden): ")
            except getpass.GetPassWarning as exc:
                raise RuntimeError("Could not hide token input. Use a terminal with hidden input support.") from exc
    else:
        console.print("If Google blocks sign-in in the Chromium window, try wax setup --browser.")
        token = browser_token()
    with console.status("Verifying your SoundCloud sign-in", spinner="dots"):
        save_verified_token(token)
    print("SoundCloud sign-in saved in your system credential store.")
    return 0
