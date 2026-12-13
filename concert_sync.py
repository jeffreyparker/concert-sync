#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.9"
# dependencies = [
#     "numpy",
# ]
# ///
"""
concert_sync.py - Sync a separate audio recording (e.g. a Zoom H1essential) to a phone
video of the same event, level the audio, and mux it in WITHOUT re-encoding the video.

Usage (files in any order, drag-and-drop friendly):
    uv run concert_sync.py phone.mp4 ZOOM0001.WAV [ZOOM0001_02.WAV ...] [options]

Options:
    -o OUT              output file (default: <video>_synced.<ext>)
    --lufs -14          target integrated loudness (LUFS)
    --peak -1.5         peak ceiling (dBFS)
    --no-compress       skip the gentle compressor (just gain + limiter)
    --no-drift          don't correct clock drift
    --no-phone-audio    don't keep the phone's original audio as a 2nd track
    --force             write output even if the match looks unreliable
    --nudge MS          shift the recorder audio by MS milliseconds after syncing
                        (positive = later, negative = earlier)

Needs: ffmpeg + ffprobe (version 6+) on PATH. Run with `uv run concert_sync.py ...`
and uv installs numpy automatically (or `pip install numpy`).
"""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile

import numpy as np

VIDEO_EXT = {".mp4", ".mov", ".m4v", ".mkv"}
AUDIO_EXT = {".wav", ".bwf", ".flac", ".wv"}
COARSE_SR, COARSE_HOP = 8000, 80   # 10 ms onset frames for the whole-recording search
FINE_SR, FINE_HOP = 16000, 32      # 2 ms onset frames for precise alignment
COARSE_MAX = 120.0    # seconds of phone audio used for the coarse search
SEG_LEN = 15.0        # seconds per fine segment
SEARCH_PAD = 1.0      # +/- seconds searched around the coarse estimate
INLIER = 0.005        # segments within 5 ms of the fit count as agreeing
MIN_AGREE = 0.5       # refuse if fewer than half the segments agree


# ---------------------------------------------------------------- ffmpeg helpers
def tool(name):
    """ffmpeg/ffprobe for the standalone build: one placed next to the executable wins
    (so the bundled LGPL ffmpeg can be replaced), then the bundled copy, then PATH."""
    exe = name + (".exe" if os.name == "nt" else "")
    dirs = []
    if getattr(sys, "frozen", False):
        base = getattr(sys, "_MEIPASS", "")
        dirs += [os.path.dirname(sys.executable), os.path.join(base, "ffmpeg", "bin")]
    for d in dirs:
        path = os.path.join(d, exe)
        if d and os.path.isfile(path):
            return path
    return name


def run(cmd):
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if p.returncode != 0:
        err = p.stderr.decode(errors="replace")[-3000:]
        sys.exit(f"\nffmpeg failed:\n  {' '.join(cmd)}\n{err}")
    return p


def ffprobe_json(path):
    out = run([tool("ffprobe"), "-v", "error", "-show_entries",
               "format=start_time,duration:stream=index,codec_type,start_time,sample_rate,duration",
               "-of", "json", path]).stdout
    return json.loads(out)


def decode(input_args, sr, start=None, dur=None, map_spec=None):
    """Decode audio to mono float32 at `sr`. start/dur in seconds (input seek)."""
    cmd = [tool("ffmpeg"), "-v", "error", "-nostdin"]
    if start is not None:
        cmd += ["-ss", f"{max(start, 0):.6f}"]
    if dur is not None:
        cmd += ["-t", f"{dur:.6f}"]
    cmd += list(input_args)
    if map_spec:
        cmd += ["-map", map_spec]
    cmd += ["-vn", "-ac", "1", "-ar", str(sr), "-f", "f32le", "-"]
    return np.frombuffer(run(cmd).stdout, dtype=np.float32).copy()


# ---------------------------------------------------------------- alignment
def onset_env(x, sr, hop):
    """Spectral-flux onset envelope (where notes/hits start), one value per `hop` samples.

    Matching note attacks instead of raw waveforms is robust to tonal, repetitive
    music, room reverb, different mic positions and phone AGC/compression."""
    x = x / (np.sqrt(np.mean(x ** 2)) + 1e-9)
    nper = 1 << int(np.ceil(np.log2(0.032 * sr)))          # ~32 ms window
    win = np.hanning(nper).astype(np.float32)
    f = np.fft.rfftfreq(nper, 1 / sr)
    band = (f >= 80) & (f <= min(5000, sr / 2))
    nfr = max(0, (len(x) - nper) // hop + 1)
    out = np.zeros(nfr, np.float32)
    prev = None
    for s0 in range(0, nfr, 4096):
        e0 = min(nfr, s0 + 4096)
        idx = (np.arange(s0, e0) * hop)[:, None] + np.arange(nper)[None, :]
        M = np.log1p(100 * np.abs(np.fft.rfft(x[idx] * win, axis=1)[:, band])).astype(np.float32)
        d = np.diff(M, axis=0, prepend=(M[:1] if prev is None else prev[None]))
        prev = M[-1]
        out[s0:e0] = np.maximum(d, 0).sum(1)
    w = max(1, int(0.3 * sr / hop))                        # remove slow loudness trend
    out -= np.convolve(out, np.ones(w, np.float32) / w, "same")
    return np.maximum(out, 0)


def locate(hay, needle, rate, exclude=0.05):
    """Cross-correlate envelopes: where does `needle` sit inside `hay`?
    Returns (seconds, peak / next-best-peak)."""
    if len(hay) < len(needle) or len(needle) < 8:
        return None, 0.0
    hay = hay - hay.mean()
    needle = needle - needle.mean()
    nfft = 1 << int(np.ceil(np.log2(len(hay) + len(needle))))
    c = np.fft.irfft(np.fft.rfft(hay, nfft) * np.conj(np.fft.rfft(needle, nfft)), nfft)
    c = c[: len(hay) - len(needle) + 1]
    k = int(np.argmax(c))
    d = 0.0
    if 0 < k < len(c) - 1:                                 # sub-frame refinement
        y0, y1, y2 = c[k - 1], c[k], c[k + 1]
        den = y0 - 2 * y1 + y2
        d = 0.5 * (y0 - y2) / den if den != 0 else 0.0
    ex = max(1, int(exclude * rate))
    mask = np.ones(len(c), bool)
    mask[max(0, k - ex): k + ex + 1] = False
    second = c[mask].max() if mask.any() else 0.0
    conf = float(c[k] / second) if second > 0 else float("inf")
    return float(k + d) / rate, conf


def decode_rec_window(rec_files, start, dur):
    """Decode [start, start+dur) of the joined recording, seeking inside each WAV
    (sample-accurate) and stitching across split-file boundaries."""
    parts = []
    for path, f0, fdur in rec_files:
        a, b = max(start, f0), min(start + dur, f0 + fdur)
        if b > a:
            parts.append(decode(["-i", path], FINE_SR, start=a - f0, dur=b - a))
    return np.concatenate(parts) if parts else None


def find_alignment(phone16, phone8, rec_in, rec_files, rec_dur, phone_dur, want_drift):
    """Returns (a, b, agreement, resid_ms) with recorder_time = a * phone_time + b."""
    # --- coarse: onset envelope of up to 2 min of phone audio vs. the whole recording
    crate = COARSE_SR / COARSE_HOP
    clen = min(COARSE_MAX, phone_dur)
    cstart = max(0.0, (phone_dur - clen) / 2)
    needle = onset_env(phone8[int(cstart * COARSE_SR): int((cstart + clen) * COARSE_SR)],
                       COARSE_SR, COARSE_HOP)
    print(f"  coarse search: {clen:.0f}s of phone audio vs {rec_dur/60:.1f} min of recording...")
    renv = onset_env(decode(rec_in, COARSE_SR), COARSE_SR, COARSE_HOP)
    pad = np.zeros(len(needle), np.float32)        # allow partial overlap at either end
    pos, conf = locate(np.concatenate([pad, renv, pad]), needle, crate)
    del renv
    b0 = pos - len(pad) / crate - cstart
    print(f"  coarse offset: phone t=0 -> recorder {b0:+.3f}s  (peak ratio {conf:.1f})")

    # --- fine: overlapping segments, each searched near the coarse estimate
    frate = FINE_SR / FINE_HOP
    seg = min(SEG_LEN, phone_dur)
    n = 1 if phone_dur <= seg + 1 else int(np.clip(np.ceil((phone_dur - seg) / 10) + 1, 3, 40))
    pts = []
    for t in np.linspace(0, max(phone_dur - seg, 0), n):
        ns = phone16[int(t * FINE_SR): int((t + seg) * FINE_SR)]
        if ns.size == 0 or np.sqrt(np.mean(ns ** 2)) < 1e-4:
            continue                              # silent stretch, skip
        w0 = b0 + t - SEARCH_PAD
        if w0 < 0 or w0 + seg + 2 * SEARCH_PAD > rec_dur:
            continue                              # outside the recording
        hs = decode_rec_window(rec_files, w0, seg + 2 * SEARCH_PAD)
        if hs is None:
            continue
        hay = onset_env(hs, FINE_SR, FINE_HOP)
        p, _ = locate(hay, onset_env(ns, FINE_SR, FINE_HOP), frate)
        if p is None or p < 0.01 or p > 2 * SEARCH_PAD - 0.01:
            continue                              # hit the window edge: no real match
        pts.append((t, w0 + p))

    if not pts:
        print("  fine alignment found no usable segments; using coarse offset.")
        return 1.0, b0, 0.0, float("nan")
    t = np.array([q[0] for q in pts])
    r = np.array([q[1] for q in pts])
    # robust fit: start from the median offset, keep segments that agree, then fit drift
    b = float(np.median(r - t))
    inl = np.abs(r - t - b) < 2 * INLIER
    a = 1.0
    if want_drift and inl.sum() >= 3 and np.ptp(t[inl]) >= 30:
        a2, b2 = np.polyfit(t[inl], r[inl], 1)
        if abs(a2 - 1) < 1e-3:                    # >1000 ppm is not clock drift
            a, b = float(a2), float(b2)
    else:
        b = float(np.median((r - t)[inl]))
    res = r - (a * t + b)
    inl = np.abs(res) < INLIER
    agree = inl.sum() / len(pts)
    resid_ms = float(np.max(np.abs(res[inl])) * 1000) if inl.any() else float("nan")
    print(f"  fine alignment: {inl.sum()}/{len(pts)} segments agree within "
          f"{INLIER*1000:.0f} ms (max {resid_ms:.1f} ms)")
    return a, b, agree, resid_ms


# ---------------------------------------------------------------- loudness
def measure_lufs(rec_in, chain):
    cmd = [tool("ffmpeg"), "-hide_banner", "-nostats", "-nostdin", *rec_in,
           "-filter_complex", f"[0:a]{chain},ebur128=framelog=quiet[o]",
           "-map", "[o]", "-f", "null", "-"]
    err = run(cmd).stderr.decode(errors="replace")
    m = re.findall(r"I:\s+(-?[\d.]+|-inf) LUFS", err)
    if not m or m[-1] == "-inf":
        sys.exit("Aligned audio is silent - check the files.")
    return float(m[-1])


# ---------------------------------------------------------------- self-check
def verify(out, phone16, phone_dur, phone_shift, nudge_ms):
    """Re-measure the written file against the phone's own audio."""
    frate = FINE_SR / FINE_HOP
    new16 = decode(["-i", out], FINE_SR, map_spec="0:a:0")
    errs = []
    seg = min(10.0, phone_dur)
    for t in np.linspace(0, max(phone_dur - seg, 0), 8):
        w0 = t + phone_shift - 0.5
        if w0 < 0 or (w0 + seg + 1) * FINE_SR > len(new16):
            continue
        needle = onset_env(phone16[int(t * FINE_SR): int((t + seg) * FINE_SR)], FINE_SR, FINE_HOP)
        hay = onset_env(new16[int(w0 * FINE_SR): int((w0 + seg + 1) * FINE_SR)], FINE_SR, FINE_HOP)
        p, _ = locate(hay, needle, frate)
        if p is not None and 0.01 < p < 0.99:
            errs.append(((w0 + p) - (t + phone_shift)) * 1000)
    if not errs:
        print("  self-check: couldn't verify (no clean segments)")
        return
    lag = float(np.median(errs)) - nudge_ms   # + = new audio later than phone audio
    print(f"  self-check vs phone audio: {lag:+.1f} ms (spread {np.ptp(errs):.1f} ms) "
          f"at {len(errs)} points" + ("" if abs(lag) < 5 else "  <-- MISMATCH, please report"))


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("files", nargs="+")
    ap.add_argument("-o", "--out")
    ap.add_argument("--lufs", type=float, default=-14.0)
    ap.add_argument("--peak", type=float, default=-1.5)
    ap.add_argument("--no-compress", action="store_true")
    ap.add_argument("--no-drift", action="store_true")
    ap.add_argument("--no-phone-audio", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--nudge", type=float, default=0.0, metavar="MS")
    args = ap.parse_args()

    videos = [f for f in args.files if os.path.splitext(f)[1].lower() in VIDEO_EXT]
    wavs = sorted(f for f in args.files if os.path.splitext(f)[1].lower() in AUDIO_EXT)
    if len(videos) != 1 or not wavs:
        sys.exit("Give exactly one video and one or more recorder WAV files.")
    video = videos[0]
    base, ext = os.path.splitext(video)
    out = args.out or f"{base}_synced{ext if ext.lower() in ('.mp4', '.mov', '.m4v') else '.mp4'}"

    tmpdir = tempfile.mkdtemp(prefix="concert_sync_")
    try:
        # recorder input (split H1 files are joined with the concat demuxer)
        if len(wavs) == 1:
            rec_in = ["-i", wavs[0]]
        else:
            lst = os.path.join(tmpdir, "list.txt")
            with open(lst, "w", encoding="utf-8") as fh:
                for w in wavs:
                    p = os.path.abspath(w).replace("\\", "/").replace("'", r"'\''")
                    fh.write(f"file '{p}'\n")
            rec_in = ["-f", "concat", "-safe", "0", "-i", lst]
            print("Recorder files (joined in this order):\n  " + "\n  ".join(wavs))
        rec_dur, rec_sr, rec_files = 0.0, None, []
        for w in wavs:
            j = ffprobe_json(w)
            d = float(j["format"]["duration"])
            rec_files.append((w, rec_dur, d))
            rec_dur += d
            a = next(s for s in j["streams"] if s["codec_type"] == "audio")
            rec_sr = rec_sr or int(a["sample_rate"])

        # phone video timing
        j = ffprobe_json(video)
        s0 = float(j["format"].get("start_time", 0) or 0)
        vid_dur = float(j["format"]["duration"])
        astreams = [s for s in j["streams"] if s["codec_type"] == "audio"]
        if not astreams:
            sys.exit("The video has no audio track to sync against.")
        sa = float(astreams[0].get("start_time", s0) or s0)

        print(f"Video: {video}  ({vid_dur/60:.1f} min)")
        print("Decoding phone audio...")
        phone16 = decode(["-i", video], FINE_SR, map_spec="0:a:0")
        phone8 = decode(["-i", video], COARSE_SR, map_spec="0:a:0")
        phone_dur = len(phone16) / FINE_SR

        print("Aligning...")
        a, b, agree, resid = find_alignment(phone16, phone8, rec_in, rec_files, rec_dur, phone_dur, not args.no_drift)
        if agree < MIN_AGREE and not args.force:
            sys.exit(f"\nOnly {agree:.0%} of segments agree on the offset - these may not be the same "
                     "event. Re-run with --force to write it anyway.")

        # map output t=0 (file start) into recorder time
        b_out = b - a * (sa - s0) - a * args.nudge / 1000.0
        drift_ms = (a - 1) * vid_dur * 1000
        apply_drift = (not args.no_drift) and abs(drift_ms) > 2.0
        print(f"  result: recorder starts {'-' if b_out >= 0 else '+'}{abs(b_out):.4f}s relative to video, "
              f"drift {(a-1)*1e6:+.1f} ppm ({drift_ms:+.1f} ms over clip)"
              f"{' -> correcting' if apply_drift else ''}")

        # aligned-audio filter chain
        chain = []
        if b_out >= 0:
            chain.append(f"atrim=start={b_out:.6f},asetpts=PTS-STARTPTS")
        else:
            chain.append(f"adelay=delays={int(round(-b_out * rec_sr))}S:all=1")
        if apply_drift:
            hi = rec_sr * 10   # resample (not time-stretch) for ~1 ppm precision
            chain.append(f"aresample={hi},asetrate={int(round(hi * a))},aresample={rec_sr}")
        chain.append(f"apad,atrim=end={vid_dur:.6f}")

        print("Measuring loudness...")
        lufs = measure_lufs(rec_in, ",".join(chain))
        if not args.no_compress:
            chain += [f"volume={-20 - lufs:.2f}dB",
                      "acompressor=threshold=0.1259:ratio=2.5:attack=15:release=200:makeup=1"]
            lufs = measure_lufs(rec_in, ",".join(chain))
        limit = max(10 ** (args.peak / 20), 0.0625)
        chain += [f"volume={args.lufs - lufs:.2f}dB",
                  f"alimiter=limit={limit:.4f}:attack=5:release=80:level=0:latency=1"]

        print(f"Writing {out} (video stream copied, not re-encoded)...")
        cmd = [tool("ffmpeg"), "-y", "-hide_banner", "-nostdin", "-loglevel", "error",
               "-i", video, *rec_in,
               "-filter_complex", f"[1:a]{','.join(chain)}[a]",
               "-map", "0:v:0", "-map", "[a]"]
        keep_phone = not args.no_phone_audio
        if keep_phone:
            cmd += ["-map", "0:a:0"]
        cmd += ["-c:v", "copy", "-c:a:0", "aac", "-b:a:0", "320k"]
        cmd += ["-metadata:s:a:0", "title=Recorder (synced)", "-metadata:s:a:0", "handler_name=Recorder (synced)"]
        if keep_phone:
            cmd += ["-c:a:1", "copy", "-disposition:a:0", "default", "-disposition:a:1", "0",
                    "-metadata:s:a:1", "title=Phone (original)", "-metadata:s:a:1", "handler_name=Phone (original)"]
        cmd += ["-map_metadata", "0", "-movflags", "+faststart+use_metadata_tags", out]
        run(cmd)
        st = os.stat(video)                       # keep the original's date for gallery sorting
        os.utime(out, (st.st_atime, st.st_mtime))

        final = measure_lufs(["-i", out], "anull")
        verify(out, phone16, phone_dur, sa - s0, args.nudge)
        print(f"Done. Output loudness {final:.1f} LUFS -> {out}")
    finally:
        for f in os.listdir(tmpdir):
            os.remove(os.path.join(tmpdir, f))
        os.rmdir(tmpdir)


def entry():
    """Run main(); in the Windows standalone build keep the console open at the end,
    since it is usually launched by dragging files onto the .exe."""
    pause = (getattr(sys, "frozen", False) and os.name == "nt"
             and not os.environ.get("CONCERT_SYNC_NO_PAUSE"))
    code = 0
    try:
        if pause and len(sys.argv) == 1:
            print("concert-sync: drag a phone video and its recorder file(s) together onto\n"
                  "concert-sync.exe, or run  concert-sync.exe --help  from a terminal.")
        else:
            main()
    except SystemExit as e:
        if isinstance(e.code, str):
            print(e.code, file=sys.stderr)
            code = 1
        else:
            code = e.code or 0
    except Exception:
        import traceback
        traceback.print_exc()
        code = 1
    if pause:
        input("\nPress Enter to close...")
    sys.exit(code)


if __name__ == "__main__":
    entry()
