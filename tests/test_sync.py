#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.9"
# dependencies = [
#     "numpy",
# ]
# ///
"""
End-to-end tests for concert_sync.py using synthetic media.

Builds a fake "concert" (repetitive, piano-like plucked notes: the hard case for
waveform matching), derives phone clips from it with realistic damage (clock drift,
resampling, phone EQ, noise, AAC), runs the real script, and checks the result
against the known ground truth.

    uv run tests/test_sync.py          (needs ffmpeg + ffprobe 6+ on PATH)

Set CONCERT_SYNC_CMD to test a standalone build instead of the script, e.g.
    CONCERT_SYNC_CMD=dist/concert-sync uv run tests/test_sync.py
"""
import json
import os
import subprocess
import sys
import tempfile

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "concert_sync.py")
sys.path.insert(0, os.path.join(HERE, ".."))
import concert_sync as cs  # noqa: E402

SR = 48000
EXE = os.environ.get("CONCERT_SYNC_CMD")
EXE = os.path.abspath(EXE) if EXE else None   # resolve before tests chdir
failures = []


def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  ({detail})" if detail else ""))
    if not ok:
        failures.append(name)


def ff(*args):
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-nostdin", *args], check=True)


def probe(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                          "stream=index,codec_type:stream_tags=handler_name:format_tags",
                          "-of", "json", path], capture_output=True, check=True).stdout
    return json.loads(out)


def md5(path, spec):
    out = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-i", path, "-map", spec,
                          "-c", "copy", "-f", "md5", "-"], capture_output=True, check=True).stdout
    return out.decode().strip()


def make_music(dur, seed):
    """Plucked notes on a rhythmic grid, cycling a short motif with occasional changes."""
    rng = np.random.default_rng(seed)
    n = int(dur * SR)
    x = np.zeros(n, np.float32)
    L = int(2.5 * SR)
    tt = np.arange(L, dtype=np.float32) / SR
    motif = list(rng.integers(-12, 19, 8))
    t, i = 0.0, 0
    while t < dur:
        semis = motif[i % 8] if rng.random() > 0.2 else rng.integers(-12, 19)
        f = 220 * 2 ** (semis / 12)
        env = np.exp(-tt * rng.uniform(1.5, 4)) * (1 - np.exp(-tt * 400))
        note = (np.sin(2 * np.pi * f * tt) + 0.5 * np.sin(4 * np.pi * f * tt)
                + 0.25 * np.sin(6 * np.pi * f * tt)) * env * rng.uniform(0.05, 0.2)
        s = int(t * SR)
        m = min(L, n - s)
        x[s:s + m] += note[:m]
        t += float(rng.choice([0.25, 0.5, 0.5, 0.75]))
        i += 1
    x += rng.normal(0, 0.002, n).astype(np.float32)
    return np.stack([x, 0.9 * x], axis=1)


def write_wav(path, stereo):
    """Write 32-bit float stereo WAV (like a float recorder) via ffmpeg."""
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "f32le", "-ar", str(SR), "-ac", "2",
                    "-i", "-", "-c:a", "pcm_f32le", path],
                   input=np.ascontiguousarray(stereo, dtype=np.float32).tobytes(), check=True)


def make_phone(path, rec_wav, start, dur, drift=1.0, tags=()):
    """Video + phone-like audio taken from `rec_wav` starting at `start` seconds."""
    meta = []
    for k, v in tags:
        meta += ["-metadata", f"{k}={v}"]
    ff("-f", "lavfi", "-i", f"testsrc2=s=320x180:r=30:d={dur}",
       "-ss", f"{start}", "-t", f"{dur + 1}", "-i", rec_wav,
       "-filter_complex",
       f"[1:a]asetrate={SR}*{drift},aresample=44100,highpass=f=300,lowpass=f=6000,volume=6[a1];"
       f"anoisesrc=color=white:a=0.003:r=44100:d={dur + 1}[n];"
       f"[a1][n]amix=2:normalize=0,atrim=0:{dur}[a]",
       "-map", "0:v", "-map", "[a]", "-c:v", "mpeg4", "-q:v", "5",
       "-c:a", "aac", "-b:a", "128k", *meta, "-movflags", "use_metadata_tags", path)


def run_sync(*args):
    base = [EXE] if EXE else [sys.executable, SCRIPT]
    env = dict(os.environ, CONCERT_SYNC_NO_PAUSE="1")
    p = subprocess.run([*base, *args], capture_output=True, text=True, env=env)
    return p.returncode, p.stdout + p.stderr


def sync_error_ms(out_mp4, truth16, expect):
    """Max error between the output's audio and the ground truth. expect(t) -> recorder s."""
    out16 = cs.decode(["-i", out_mp4], cs.FINE_SR, map_spec="0:a:0")
    rate = cs.FINE_SR / cs.FINE_HOP
    dur = len(out16) / cs.FINE_SR
    errs = []
    for t in np.linspace(2, dur - 7, 4):
        e = expect(t)
        w0 = e - 0.5
        needle = cs.onset_env(out16[int(t * cs.FINE_SR): int((t + 5) * cs.FINE_SR)], cs.FINE_SR, cs.FINE_HOP)
        hay = cs.onset_env(truth16[int(w0 * cs.FINE_SR): int((w0 + 6) * cs.FINE_SR)], cs.FINE_SR, cs.FINE_HOP)
        p, _ = cs.locate(hay, needle, rate)
        errs.append(abs(w0 + p - e) * 1000)
    return max(errs)


def main():
    tmp = tempfile.mkdtemp(prefix="concert_sync_test_")
    os.chdir(tmp)
    print(f"Working in {tmp}")
    print("Generating synthetic concert...")
    music = make_music(150, seed=1)
    write_wav("full.wav", music)
    split = 80 * SR
    write_wav("REC0001.WAV", music[:split])          # recorder split into two files
    write_wav("REC0001_02.WAV", music[split:])
    truth16 = cs.decode(["-i", "full.wav"], cs.FINE_SR)

    # --- 1: split recorder files, 80 ppm drift, metadata, two audio tracks
    print("\nTest 1: split files + clock drift + damaged phone audio")
    tags = [("com.android.capture.fps", "30.000000"), ("location", "+00.0000+000.0000/")]
    make_phone("phone.mp4", "full.wav", 70.25, 50, drift=1.00008, tags=tags)
    rc, log = run_sync("phone.mp4", "REC0001.WAV", "REC0001_02.WAV")
    check("exits cleanly", rc == 0, "" if rc == 0 else log[-800:])
    if rc == 0:
        check("video stream copied bit-for-bit", md5("phone.mp4", "0:v") == md5("phone_synced.mp4", "0:v"))
        check("phone audio kept bit-for-bit as track 2", md5("phone.mp4", "0:a:0") == md5("phone_synced.mp4", "0:a:1"))
        j = probe("phone_synced.mp4")
        names = [s.get("tags", {}).get("handler_name") for s in j["streams"] if s["codec_type"] == "audio"]
        check("audio tracks labelled", names == ["Recorder (synced)", "Phone (original)"], str(names))
        check("custom metadata kept", "com.android.capture.fps" in j["format"].get("tags", {}))
        lufs = cs.measure_lufs(["-i", "phone_synced.mp4"], "anull")
        check("loudness near -14 LUFS", abs(lufs + 14) < 1.0, f"{lufs:.1f}")
        err = sync_error_ms("phone_synced.mp4", truth16, lambda t: 70.25 + 1.00008 * t)
        check("in sync within 3 ms across the clip", err < 3, f"max {err:.2f} ms")
        check("drift detected", "-> correcting" in log)

    # --- 2: phone started before the recorder
    print("\nTest 2: phone starts 10 s before the recorder")
    write_wav("late.wav", music[10 * SR:])
    make_phone("early.mp4", "full.wav", 0, 40)
    rc, log = run_sync("early.mp4", "late.wav", "--no-phone-audio")
    check("exits cleanly", rc == 0, "" if rc == 0 else log[-800:])
    if rc == 0:
        out16 = cs.decode(["-i", "early_synced.mp4"], cs.FINE_SR)
        check("gap before recorder is silent", np.abs(out16[: int(9.5 * cs.FINE_SR)]).max() < 1e-3)
        # only the part after 10 s has recorder audio; check there
        rate = cs.FINE_SR / cs.FINE_HOP
        needle = cs.onset_env(out16[20 * cs.FINE_SR: 25 * cs.FINE_SR], cs.FINE_SR, cs.FINE_HOP)
        hay = cs.onset_env(truth16[int(19.5 * cs.FINE_SR): int(25.5 * cs.FINE_SR)], cs.FINE_SR, cs.FINE_HOP)
        p, _ = cs.locate(hay, needle, rate)
        err = abs(19.5 + p - 20) * 1000
        check("in sync after the gap", err < 3, f"{err:.2f} ms")
        check("single audio track with --no-phone-audio",
              sum(s["codec_type"] == "audio" for s in probe("early_synced.mp4")["streams"]) == 1)

    # --- 3: unrelated recording must be refused
    print("\nTest 3: recording from a different event")
    write_wav("other.wav", make_music(150, seed=99))
    rc, log = run_sync("phone.mp4", "other.wav", "-o", "wrong.mp4")
    check("refuses to write", rc != 0 and not os.path.exists("wrong.mp4"))

    # --- 4: WavPack input
    print("\nTest 4: WavPack recorder file")
    ff("-i", "full.wav", "-c:a", "wavpack", "full.wv")
    rc, log = run_sync("phone.mp4", "full.wv", "-o", "wv.mp4")
    check("exits cleanly", rc == 0, "" if rc == 0 else log[-800:])
    if rc == 0:
        err = sync_error_ms("wv.mp4", truth16, lambda t: 70.25 + 1.00008 * t)
        check("in sync within 3 ms", err < 3, f"max {err:.2f} ms")

    print(f"\n{'All tests passed.' if not failures else f'{len(failures)} FAILED: ' + ', '.join(failures)}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
