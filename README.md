# concert-sync

[![tests](https://github.com/jeffreyparker/concert-sync/actions/workflows/test.yml/badge.svg)](https://github.com/jeffreyparker/concert-sync/actions/workflows/test.yml)

Filmed a concert on your phone and recorded the sound on a separate recorder? **concert-sync** finds where the clip sits in the recording, levels the audio, and swaps it into the video, without re-encoding the video.

- **Automatic sync:** finds a song-length clip inside a full concert recording, accurate to about a millisecond, and corrects clock drift between the devices.
- **Untouched video:** the video stream is copied bit-for-bit, and its metadata (date, location, phone tags) and the file's date are kept.
- **Phone audio kept:** the phone's original audio stays in the file as a second track, also bit-for-bit.
- **Even loudness:** gentle compression, a −14 LUFS target and a peak limiter, so every clip plays at a similar level.
- **Fails safely:** if the clip and the recording don't match, it refuses to write anything.

It was built for a Zoom H1essential with an Android phone, but it works with any recorder and any phone or camera that also records sound.

```
Video: 20261212_162009.mp4  (2.4 min)
Decoding phone audio...
Aligning...
  coarse search: 120s of phone audio vs 44.7 min of recording...
  coarse offset: phone t=0 -> recorder +901.191s  (peak ratio 7.7)
  fine alignment: 13/14 segments agree within 5 ms (max 0.8 ms)
  result: recorder starts -901.1915s relative to video, drift +13.2 ppm (+1.9 ms over clip)
Measuring loudness...
Writing 20261212_162009_synced.mp4 (video stream copied, not re-encoded)...
  self-check vs phone audio: +0.8 ms (spread 2.4 ms) at 6 points
Done. Output loudness -14.1 LUFS -> 20261212_162009_synced.mp4
```

## Install

### Standalone download (Windows, Linux)

Get `concert-sync-windows-x64.zip` or `concert-sync-linux-x64.tar.gz` from the [latest release](https://github.com/jeffreyparker/concert-sync/releases/latest). It's one executable with Python, numpy and ffmpeg built in, so there's nothing else to install. On Windows, drag the video and the recorder file(s) together onto `concert-sync.exe`. The window stays open until you press Enter.

The executable is about 100 MB, mostly ffmpeg, and takes a second or two to start because it unpacks itself. It isn't code-signed, so Windows SmartScreen may warn about it the first time (choose *More info → Run anyway*). There's no macOS build yet; use the script below.

### Run the script

You need two things on your `PATH`:

- **[uv](https://docs.astral.sh/uv/)**: on first run it fetches Python and numpy itself (the script declares them inline, per [PEP 723](https://peps.python.org/pep-0723/)).
  Windows: `winget install astral-sh.uv` · macOS: `brew install uv` · Linux: see the uv docs
- **ffmpeg 6 or newer** (with ffprobe).
  Windows: `winget install Gyan.FFmpeg` · macOS: `brew install ffmpeg` · Linux: your package manager

Then clone or download this repo. If you don't want uv, plain Python 3.9+ with `pip install numpy` works too.

## Usage

**Windows (script):** drag the video and the recorder file(s) together onto `Concert Sync.bat`.

**Anywhere** (or use `concert-sync` / `concert-sync.exe` in place of `uv run concert_sync.py`):

```
uv run concert_sync.py phone.mp4 ZOOM0001.WAV [ZOOM0001_02.WAV ...] [options]
```

You can give the files in any order. A recorder that splits long recordings into several files is handled: list them all, and they're joined in filename order. Recorder files can be WAV (including 32-bit float), WavPack (`.wv`) or FLAC. Output goes to `<video>_synced.<ext>`.

| Option | Default | |
|---|---|---|
| `-o OUT` | `<video>_synced.mp4` | output path |
| `--lufs` | `-14` | target integrated loudness |
| `--peak` | `-1.5` | peak ceiling, dBFS |
| `--no-compress` | | gain and limiter only, no compression |
| `--no-drift` | | skip clock-drift correction |
| `--no-phone-audio` | | don't keep the phone's audio as a second track |
| `--nudge MS` | `0` | shift the recorder audio after syncing (+ = later) |
| `--force` | | write output even if the segments don't agree |

### If it looks slightly off

After writing, the script measures the new audio against the phone's own audio and prints the remaining offset (`self-check`). If that's near 0 ms but the picture and sound still look off, the offset was already in the phone's own recording. Sound takes about 3 ms per metre to reach you, so from 20 m back it trails what you see by about 60 ms, and some phones record audio slightly out of step with the video. Correct it by eye with `--nudge`, e.g. `--nudge -60`.

## How it works

1. **Coarse search:** compares the note-onset pattern of up to 2 minutes of the phone audio against the whole recording to find roughly where the clip is.
2. **Fine alignment:** compares overlapping 15-second segments near that spot at 2 ms resolution, with sub-frame interpolation. A robust fit across the segments gives the offset and any clock drift. If fewer than half of the segments agree within 5 ms, the script stops.
3. **Audio:** trims or pads the recording, corrects drift by resampling (not time-stretching), and then applies leveling.
4. **Mux:** `ffmpeg -c:v copy` with the new AAC track, the phone's original audio track, and the original metadata.

Why note onsets rather than waveforms? Raw waveform correlation (the usual approach) breaks down on tonal, repetitive music in reverberant rooms: solo piano produces many near-identical peaks. When each note *starts* survives room acoustics, different mic positions and phone AGC far better.

## Archiving the recorder file

32-bit float WAVs are large, and FLAC can't store float audio losslessly. `Compress WAV.bat` (Windows) converts recorder WAVs to WavPack instead: drag one or more WAVs onto it. Each becomes a `.wv` next to the original (`wavpack -hhx3 -m`, roughly half the size) and is then verified against its stored MD5 (`wvunpack -vm`). It never changes or deletes the originals. `wvunpack file.wv` restores the exact original WAV, and concert-sync accepts `.wv` directly.

This needs the WavPack command-line tools from [wavpack.com](https://www.wavpack.com) on `PATH`.

## Limitations

- The phone clip needs its own audio, which is what gets matched.
- The recording has to cover the clip, at least partly. Any gap is filled with silence.
- Output audio is AAC (up to 320 kbit/s) for compatibility. Keep the recorder file if you want a lossless master.

## Tests

```
uv run tests/test_sync.py
```

The tests build a synthetic concert (repetitive plucked notes) plus damaged phone clips (clock drift, resampling, phone EQ, noise, AAC). They then check sync accuracy against the ground truth, bit-for-bit video and phone-audio copies, metadata, loudness, split recorder files, a phone that started early, WavPack input, and refusal of a mismatched recording. CI runs them on Linux and Windows.

To test a standalone build instead of the script: `CONCERT_SYNC_CMD=dist/concert-sync uv run tests/test_sync.py`.

## Releases

Pushing a version tag (`git tag v1.0.0 && git push --tags`) runs `.github/workflows/release.yml`. It builds the Windows and Linux executables with PyInstaller (`packaging/concert-sync.spec`), bundling an unmodified LGPL shared build of ffmpeg from [BtbN/FFmpeg-Builds](https://github.com/BtbN/FFmpeg-Builds). It then runs the full test suite against each executable and attaches the zips, with license notices, to a GitHub Release. Run the workflow manually from the Actions tab to build without releasing.

## License

[MIT](LICENSE). The standalone downloads also contain ffmpeg (LGPL 2.1+), Python, NumPy and OpenBLAS under their own licenses; see `THIRD-PARTY.txt` in each download. An `ffmpeg`/`ffprobe` placed next to the executable is used in place of the bundled one.
