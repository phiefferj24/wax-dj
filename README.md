# wax

`wax` is a Python CLI for finding and downloading music for DJ sets.

## Install on macOS

Install the latest stable Wax release with Homebrew and pipx.

```sh
brew install pipx ffmpeg deno
pipx ensurepath
pipx install 'git+https://github.com/phiefferj24/wax-dj.git@stable'
```

Open a new terminal and run `wax setup` to sign in to SoundCloud.

## Update Wax

Run `pipx upgrade wax-dj` to install the latest stable release. If you
installed from a versioned archive such as `v0.1.1.zip`, switch to the stable
branch once so pipx can find future releases.

```sh
pipx install --force 'git+https://github.com/phiefferj24/wax-dj.git@stable'
```

Wax stores your SoundCloud sign-in in your system credential store, so you
can keep using it after the update.

## Install from source

Use Python 3.10 or later with `ffmpeg` and `ffprobe` on your `PATH`. Install
FFmpeg with `ffplay` if you want previews.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
wax setup
```

`pipx install .` installs the same commands on your `PATH` from a checkout.

## SoundCloud sign-in

Run `wax setup` and sign in to your own SoundCloud account in the Chromium
window. Wax installs Chromium if needed. It checks the SoundCloud session and
saves the token in your system credential store, such as macOS Keychain or
Windows Credential Locker. Use an unlocked Secret Service or KWallet on Linux.

If Google shows “This browser or app may not be secure” in the Chromium window,
run `wax setup --browser`. Wax opens SoundCloud in your regular browser and
waits for you to paste your SoundCloud session token into a hidden prompt.

1. Sign in to SoundCloud in your regular browser.
2. On `soundcloud.com`, open your browser's developer tools. In Chrome, go to
   **Application → Cookies → https://soundcloud.com**.
3. Copy the value of `oauth_token` and paste it directly into the Wax prompt.

`wax setup --token` accepts the same value if you already have it. Run setup
again whenever your session expires. Wax uses guest access for public tracks
if you skip setup.

If you skip setup and want to use `wax 1001`, install its browser with
`python -m playwright install chromium --no-shell` in the environment where
you installed Wax.

## Commands

```sh
wax dl 'SOUNDCLOUD_TRACK_OR_PLAYLIST_URL' -o "$HOME/Music/Crate" -f wav
wax search 'jigitz tell you straight' -n 10
wax edits 'Daft Punk - One More Time' -n 10
wax edits 'SOUNDCLOUD_TRACK_URL' --list
wax top 'Daft Punk'
wax top 'SOUNDCLOUD_PROFILE_URL' -n 30 -o ./crate
wax 1001 'https://1001.tl/SET_ID' -f flac
```

- `wax dl` adds a SoundCloud track or each unique track in a playlist to the
  download queue. It accepts full SoundCloud URLs and SoundCloud share links.
- `wax search` opens a picker for the first 20 SoundCloud search results by
  default. Use `-n` / `--count` to choose how many results to show.
- `wax edits` searches for remixes, edits, and bootlegs by song title or track
  link. It offers up to 12 matches by default, ranked by likes.
- `wax top` ranks a SoundCloud profile's own uploads by likes, with plays as
  the tiebreaker. It offers up to 20 tracks by default. If a name matches multiple
  profiles, the terminal lets you choose the artist.
- `wax 1001` and `1001dl` find the SoundCloud links attached to individual
  tracks in a 1001Tracklists set. Use `--links-only` to print those URLs. Chromium
  opens to load the set. Complete any site verification in that window.

In the `search`, `edits`, and `top` pickers, use **↑/↓** to move, **Space** to toggle tracks,
**P** to play or stop a 30-second preview of the highlighted track, **Enter** to
download the selection, and **Esc** to cancel. Wax fetches the full track into a
temporary cache and uses `ffplay` to play up to 30 seconds. If the SoundCloud
download fails, preview uses the same YouTube matching as the download queue.
Wax reuses completed preview files for selected tracks and discards the rest
when the picker closes. The picker shows genre when the uploader
supplied one and the track's like count. Use `--list` to inspect results or
`--all` to download all results up to `--count`.

## Downloads

Downloads default to MP3 in the current directory. Supported formats are MP3,
WAV, FLAC, M4A (AAC), Opus, and Ogg Vorbis. `-o` / `--output-dir` chooses the
folder and `-f` / `--format` chooses the format.

Wax skips tracks that already exist in the output folder in the requested
format, using the track ID in the filename. Skips use no download slots. Pass
`--force` to replace a matching file after the new audio finishes downloading
and converting. An older YouTube fallback may require a SoundCloud attempt to
identify the matching video before Wax skips its download.

Wax uses its bundled `yt-dlp` with your saved SoundCloud sign-in. It downloads
full audio where available.
If SoundCloud can't provide the audio, Wax searches YouTube by title and artist.
It prefers the artist's channel, checks the duration when available, and skips
weak matches. YouTube downloads use the same output folder and audio format.
Pass `--no-youtube-fallback` to use SoundCloud exclusively. Install Deno on your
`PATH` for YouTube formats that require a JavaScript runtime.
The progress display shows the queue count, the active transfer and conversion,
and the time until downloads resume during a cooldown.

SoundCloud downloads run one at a time, with up to 65 attempts in a rolling
10-minute window per run. Preview fetches share that window. If `yt-dlp`
reports a SoundCloud 429, `wax` pauses the queue and
retries. It uses retry timing when `yt-dlp` reports it, or waits 10 minutes for
the first retry and doubles the fallback for the next two. Completed files
stay in the output folder if the run is interrupted or the rate limit persists.

## Add a command

Define the new subcommand's parser and handler in its own module and register
it in `wax/cli.py`. The SoundCloud download queue is shared in `wax/soundcloud.py`.

## Publish a release

Bump the package version in `pyproject.toml`, sign the release commit, and tag
it as `vX.Y.Z`. Push the tag and advance the `stable` branch to that commit in
the same push. Pipx installations follow `stable` when upgrading.
