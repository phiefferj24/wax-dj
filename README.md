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
Wax tries up to three qualified videos when a match is unavailable.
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

## Rekordbox

Install the extra with Python 3.11 or newer. For a source checkout, run
`python -m pip install -e '.[rekordbox]'` inside its virtual environment. For
a pipx installation, run `pipx inject wax-dj 'pyrekordbox>=0.5,<0.6'`.

Quit Rekordbox before importing. `--rekordbox` writes completed tracks into
`~/Rekordbox Library` and imports them into the local Rekordbox 6 or 7 collection.
Use `--library-dir` or set `WAX_REKORDBOX_LIBRARY` to change the permanent folder.
Wax also saves an independent copy in the ordinary output directory. Pass
`--library-only` to save new audio exclusively in the permanent folder. Wax
still checks `-o` (the current directory by default) for reusable audio.
Use `--rb-db` to select an alternate `master.db`.

```sh
wax 1001 'https://1001.tl/SET_ID' --rekordbox --library-only \
  --rb-playlist 'Downloaded Sets/{set_artist}/{set}' \
  --rb-playlist 'Artists/{artist}' --rb-playlist 'Genres/{genre}'

wax edits 'Artist - Original Song' --rekordbox --library-only \
  --rb-playlist 'Edits/{base_track}' --rb-tag 'Remix of {base_track}'

wax dl 'SOUNDCLOUD_TRACK_URL' --rekordbox --library-only \
  --rb-playlist 'Genres/{genre}' --rb-genre 'Tech House' \
  --rb-remix-of 'Artist - Original Song'
```

`--rb-playlist` and `--rb-tag` are repeatable and can be used independently.
Playlist paths use `/` to separate folders. `{set}` and `{set_artist}` come
from the tracklist title, or you can set them with `--rb-set` and
`--rb-set-artist`. `{base_track}` comes from `wax edits` or `--rb-remix-of`.
By default, Wax groups tracks by their existing Rekordbox genre, then the
file's genre tag, then SoundCloud metadata. `--rb-genre` overrides those for
the batch. `--rb-genre-source rekordbox` uses only your existing library genres.
Tracks with no recognized genre group under `Unknown Genre`.

Add `--reuse-dir ~/Music/Crate` to check another folder and its subfolders.
Wax looks for the requested format, first by track ID in the filename and
then by matching title, artist, and duration. Audio copied from a match
goes straight to import, including the requested playlists and My Tags.

The tags appear in Rekordbox's native My Tag panel and filter. Use
`--rb-tag 'Category/Label'` to choose an existing category. With just a label,
Wax uses `Situation`. `--rb-remix-of` adds a My Tag there to group edits of
the same song. Use `--rb-tag-category` if you prefer a different default
category or renamed `Situation` in Rekordbox.
Wax checks My Tag categories before downloading. For a genre My Tag, add
`--rb-tag 'Genre/{genre}'` if your library has a category named `Genre`.
Wax reuses existing collection entries it can identify by path or track ID.
It can also match exact title, artist, and near-identical duration. It adds
playlist memberships and labels to those entries. When the same track ID is
registered several times, Wax prefers an identical audio file, then an
available copy with more cues, a path in the permanent folder, or more
playlist memberships. If several entries only match by title, artist, and
duration, Wax uses the archived audio unless an existing file is identical.
New entries point to their permanent audio files. Previously imported entries
retain their original paths and analysis. Run track analysis in Rekordbox for
new tracks. Rekordbox imports support MP3, WAV, FLAC, and M4A.

Wax backs up `master.db` and its playlist XML under `.wax-rekordbox-backups`
inside the permanent audio folder and reports the total snapshot size. After
confirming your library opens and the latest import is correct, you can remove
older snapshot folders you no longer need. Keep the backup listed in any
unresolved recovery error.

If a Wax import stops during the playlist update, leave Rekordbox closed and
rerun the command. Wax reuses saved audio and can finish publishing the staged
playlist file when it verifies the database matches. If Wax reports that
recovery needs attention, keep the named recovery record and backup together.

### Audio analysis with Essentia

On Apple silicon macOS 15 or later, install the TensorFlow-enabled Essentia
wheel in a separate Python 3.14 environment:

```sh
python3.14 -m venv "${XDG_CACHE_HOME:-$HOME/.cache}/wax/essentia-venv"
"${XDG_CACHE_HOME:-$HOME/.cache}/wax/essentia-venv/bin/python" -m pip install 'essentia-tensorflow==2.1b6.dev1438' 'tqdm>=4.66'
```

Set `WAX_ESSENTIA_PYTHON` to the executable in a different environment with
Essentia and tqdm installed if needed. The terminal progress bar advances
after each track. Wax downloads the [Essentia models](https://essentia.upf.edu/models.html)
into its cache on first use. Inference runs locally. The model weights are
licensed for non-commercial use. See the
[Essentia licensing page](https://essentia.upf.edu/licensing_information.html).

```sh
wax 1001 'https://1001.tl/SET_ID' --rekordbox --library-only \
  --rb-genre-source audio --rb-energy-stars \
  --rb-playlist 'Genres/{genre}'
```

`--rb-genre-source audio` maps Essentia's Discogs style scores to broad
genres and updates the Rekordbox genre when the model has a clear result.
Uncertain predictions keep any existing genre. `--rb-genre` still takes
priority for grouping. `--rb-energy-stars` converts the DEAM model's
estimated arousal to one through five Rekordbox stars. It fills unrated
tracks, including reused local files. Pass `--rb-overwrite-ratings` to
replace existing ratings with estimated energy.

Wax caches successful analysis by audio content and model version. Repeated
imports with the same analysis options can reuse the result after a file is
moved. Changed audio is analyzed again.

## Add a command

Define the new subcommand's parser and handler in its own module and register
it in `wax/cli.py`. The SoundCloud download queue is shared in `wax/soundcloud.py`.

## Publish a release

Bump the package version in `pyproject.toml`, sign the release commit, and tag
it as `vX.Y.Z`. Push the tag and advance the `stable` branch to that commit in
the same push. Pipx installations follow `stable` when upgrading.
