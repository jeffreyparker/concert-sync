# concert-sync

Sync a Zoom H1essential (or any recorder) WAV to a phone video of the same event, level the audio, and mux it in **without re-encoding the video**.

## What it does

1. **Finds the offset** by matching note onsets (spectral-flux envelopes) between the phone's audio and the recorder: a coarse search over the whole recording, then overlapping 15 s segments that must agree within 5 ms. Onsets survive room reverb, different mic positions and phone AGC much better than raw waveform correlation, which fails on tonal, repetitive music like solo piano.
2. **Corrects clock drift** between the phone and recorder (fits offset vs. time and resamples the recorder audio).
3. **Levels the audio**: gentle compression, a target loudness (default −14 LUFS), and a peak limiter (default −1.5 dBFS).
4. **Muxes** the new audio with the original video stream copied bit-for-bit (`-c:v copy`). The phone's original audio is kept, untouched, as a second track.

Recorder files can be WAV, WavPack (`.wv`, lossless incl. 32-bit float) or FLAC. Split recordings (H1 files that roll over at 2 GB) are joined in filename order. If the phone started before the recorder, the gap is filled with silence. If the clip doesn't match the recording, nothing is written.

## Requirements

- [uv](https://docs.astral.sh/uv/) (`winget install astral-sh.uv`). It reads the script's inline metadata and fetches Python, numpy and scipy on first run. Plain Python with `pip install numpy scipy` also works.
- ffmpeg + ffprobe 6 or newer on `PATH`

## Usage

Drag the video and WAV file(s) onto `Concert Sync.bat` (keep it next to `concert_sync.py`), or:

```
uv run concert_sync.py phone.mp4 ZOOM0001.WAV [ZOOM0001_02.WAV ...] [options]
```

| Option | Default | |
|---|---|---|
| `-o OUT` | `<video>_synced.mp4` | output path |
| `--lufs` | `-14` | target integrated loudness |
| `--peak` | `-1.5` | peak ceiling, dBFS |
| `--no-compress` | | gain + limiter only |
| `--no-drift` | | skip clock-drift correction |
| `--no-phone-audio` | | drop the phone's original audio (kept by default as a 2nd, non-default track, copied untouched) |
| `--force` | | write output even if the match confidence is low |
| `--nudge MS` | `0` | shift the recorder audio after syncing (+ = later) |

After writing, the script re-checks the output against the phone's own audio and prints the remaining offset. If that's near 0 ms but it still looks off, the phone's own audio/video were offset (sound travel time from the stage, or phone recording latency). Fix by eye with `--nudge`, e.g. `--nudge -60`.

## Archiving the recorder WAV

H1essential WAVs are 32-bit float, which FLAC can't store losslessly. `Compress WAV.bat` converts them to WavPack instead: drag one or more WAVs onto it and each becomes a `.wv` next to the original (`wavpack -hhx3 -m`), then gets verified against its stored MD5 (`wvunpack -vm`). Expect roughly half the size. Originals are never changed, and an existing `.wv` is never overwritten. `wvunpack file.wv` restores the exact original WAV, and `concert_sync.py` accepts `.wv` directly.

Requires the WavPack command-line tools from [wavpack.com](https://www.wavpack.com) on `PATH`.
