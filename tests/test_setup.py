import sys
import unittest
from unittest.mock import Mock, patch

from wax import _yt_dlp
from wax.auth import ACCOUNT, SERVICE, save_verified_token
from wax.setup_command import SOUNDCLOUD, browser_token


class SetupTests(unittest.TestCase):
    def test_setup_reads_the_soundcloud_cookie_in_a_fresh_context(self):
        context = Mock(pages=[Mock()])
        context.cookies.return_value = [
            {"name": "unrelated", "value": "ignore-this"},
            {"name": "oauth_token", "value": "session-token"},
        ]
        browser = Mock()
        browser.new_context.return_value = context
        with patch("wax.setup_command.sync_playwright") as playwright:
            playwright.return_value.__enter__.return_value.chromium.launch.return_value = browser
            self.assertEqual(browser_token(), "session-token")
        context.cookies.assert_called_once_with(SOUNDCLOUD)
        browser.close.assert_called_once()

    def test_rejected_sign_in_does_not_replace_a_saved_token(self):
        with patch("wax.auth.YoutubeDL"), patch("wax.auth.SoundcloudIE"), patch("wax.auth.keyring.set_password") as save:
            with self.assertRaisesRegex(RuntimeError, "did not accept"):
                save_verified_token("rejected-token")
        save.assert_not_called()

    def test_verified_sign_in_uses_the_system_credential_store(self):
        with patch("wax.auth.YoutubeDL"), patch("wax.auth.SoundcloudIE") as extractor, patch("wax.auth.keyring.set_password") as save:
            instance = extractor.return_value
            instance.initialize.side_effect = lambda: instance._HEADERS.update(Authorization="OAuth new-token")
            save_verified_token("new-token")
        save.assert_called_once_with(SERVICE, ACCOUNT, "new-token")

    def test_downloader_passes_credentials_to_yt_dlp_inside_the_process(self):
        argv = ["_yt_dlp.py", "--simulate", "--", "https://soundcloud.com/artist/track"]
        with (
            patch.object(sys, "argv", argv),
            patch("wax._yt_dlp.load_token", return_value="session-token"),
            patch("wax._yt_dlp.yt_dlp.main") as yt_main,
        ):
            self.assertEqual(_yt_dlp.main(), 0)
            self.assertEqual(sys.argv, argv)
        yt_args = yt_main.call_args.args[0]
        self.assertIn("--username=oauth", yt_args)
        self.assertIn("--password=session-token", yt_args)
        self.assertEqual(yt_args[-3:], argv[1:])
