#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.9"
# dependencies = [
#     "numpy",
#     "scipy",
# ]
# ///
"""
concert_sync.py - Sync a Zoom H1essential recording to a phone video of the same
event, level the audio, and mux it in WITHOUT re-encoding the video.

Usage (files in any order, drag-and-drop friendly):
    python concert_sync.py phone.mp4 ZOOM0001.WAV [ZOOM0001_02.WAV ...] [options]

Options:
    -o OUT              output file (default: <video>_synced.<ext>)
    --lufs -14          target integrated loudness (LUFS)
    --peak -1.5         peak ceiling (dBFS)
    --no-compress       skip the gentle compressor (just gain + limiter)
    --no-drift          don't correct clock drift
    --keep-phone-audio  keep the phone's audio as a 2nd (non-default) track
    --force             write output even if the match looks unreliable
    --nudge MS          shift the recorder audio by MS milliseconds after syncing
                        (positive = later, negative = earlier)

Needs: ffmpeg + ffprobe (version 6+) on PATH. Run with `uv run concert_sync.py ...`
and uv installs numpy/scipy automatically (or `pip install numpy scipy`).
"""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile

import numpy as np
from scipy import fft as sfft
from scipy.signal import resample_poly

VIDEO_EXT = {".mp4", ".mov", ".m4v", ".mkv"}
AUDIO_EXT = {".wav", ".bwf", ".flac"}
COARSE_SR = 4000      # whole-recording search
FINE_SR = 16000       # precise per-segment alignment
COARSE_CHUNK = 45.0   # seconds of phone audio used for the coarse search
SEG_LEN = 8.0         # seconds per fine segment
SEARCH_PAD = 1.0      # +/- seconds searched around the coarse estimate
MIN_CONF = 1.5        # peak / next-best-peak ratio below which we refuse


# ---------------------------------------------------------------- ffmpeg helpers
def run(cmd):
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if p.returncode != 0:
        err = p.stderr.decode(errors="replace")[-3000:]
        sys.exit(f"\nffmpeg failed:\n  {' '.join(cmd)}\n{err}")
    return p


def ffprobe_json(path, extra=()):
    out = run(["ffprobe", "-v", "error", *extra, "-show_entries",
               "format=start_time,duration:stream=index,codec_type,start_time,sample_rate,duration",
               "-of", "json", path]).stdout
    return json.loads(out)


def decode(input_args, sr, start=None, dur=None, map_spec=None):
    """Decode audio to mono float32 at `sr`. start/dur in seconds (input seek)."""
    cmd = ["ffmpeg", "-v", "error", "-nostdin"]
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
def locate(hay, needle, sr, exclude=0.05):
    """Find where `needle` sits inside `hay` (GCC-PHAT). Returns (seconds, confidence)."""
    if len(hay) < len(needle):
        return None, 0.0
    nfft = sfft.next_fast_len(len(hay) + len(needle), real=True)
    R = sfft.rfft(hay, nfft) * np.conj(sfft.rfft(needle, nfft))
    R /= np.abs(R) + 1e-12                      # phase transform: robust to EQ/AGC
    c = sfft.irfft(R, nfft)[: len(hay) - len(needle) + 1]
    k = int(np.argmax(c))
    d = 0.0
    if 0 < k < len(c) - 1:                      # parabolic sub-sample refinement
        y0, y1, y2 = c[k - 1], c[k], c[k + 1]
        den = y0 - 2 * y1 + y2
        d = 0.5 * (y0 - y2) / den if den != 0 else 0.0
    ex = int(exclude * sr)
    mask = np.ones(len(c), bool)
    mask[max(0, k - ex): k + ex + 1] = False
    second = c[mask].max() if mask.any() else 0.0
    conf = float(c[k] / second) if second > 0 else float("inf")
    return float(k + d) / sr, conf


def decode_rec_window(rec_files, start, dur):
    """Seek inside the individual WAV that holds the window (sample-accurate)."""
    for path, f0, fdur in rec_files:
        if f0 <= start and start + dur <= f0 + fdur:
            return decode(["-i", path], FINE_SR, start=start - f0, dur=dur)
    return None                                   # spans a file boundary: skip


def find_alignment(phone16, rec_in, rec_files, rec_dur, phone_dur, want_drift):
    # --- coarse: middle chunk of the phone audio vs. the whole recording
    phone4 = resample_poly(phone16, 1, FINE_SR // COARSE_SR).astype(np.float32)
    clen = min(COARSE_CHUNK, phone_dur)
    cstart = max(0.0, (phone_dur - clen) / 2)
    chunk = phone4[int(cstart * COARSE_SR): int((cstart + clen) * COARSE_SR)]
    print(f"  coarse search: {clen:.0f}s of phone audio vs {rec_dur/60:.1f} min of recording...")
    rec4 = decode(rec_in, COARSE_SR)
    pad = np.zeros(len(chunk), np.float32)        # allow partial overlap at either end
    pos, conf = locate(np.concatenate([pad, rec4, pad]), chunk, COARSE_SR)
    del rec4
    b0 = pos - len(pad) / COARSE_SR - cstart
    print(f"  coarse offset: phone t=0 -> recorder {b0:+.3f}s  (confidence {conf:.1f})")

    # --- fine: several short segments, each searched near the coarse estimate
    n = 1 if phone_dur < 2 * SEG_LEN else int(np.clip(phone_dur // 20 + 2, 3, 16))
    seg = min(SEG_LEN, phone_dur)
    starts = np.linspace(0, max(phone_dur - seg, 0), n)
    pts = []
    for t in starts:
        needle = phone16[int(t * FINE_SR): int((t + seg) * FINE_SR)]
        if needle.size == 0 or np.sqrt(np.mean(needle ** 2)) < 1e-4:
            continue                              # silent stretch, skip
        w0 = b0 + t - SEARCH_PAD
        if w0 < 0 or w0 + seg + 2 * SEARCH_PAD > rec_dur:
            continue                              # outside the recording
        hay = decode_rec_window(rec_files, w0, seg + 2 * SEARCH_PAD)
        if hay is None:
            continue
        p, c = locate(hay, needle, FINE_SR)
        if p is not None and c >= 2.0:
            pts.append((t, w0 + p))

    if not pts:
        print("  fine alignment found no reliable segments; using coarse offset.")
        return 1.0, b0, conf, 0.0
    t = np.array([q[0] for q in pts])
    r = np.array([q[1] for q in pts])
    if want_drift and len(pts) >= 3 and np.ptp(t) >= 30:
        a, b = np.polyfit(t, r, 1)
        res = r - (a * t + b)
        keep = np.abs(res) < 0.003
        if keep.sum() >= 3 and keep.sum() < len(t):
            a, b = np.polyfit(t[keep], r[keep], 1)
            res = r[keep] - (a * t[keep] + b)
        if abs(a - 1) > 1e-3:                    # >1000 ppm is not clock drift
            a, b = 1.0, float(np.median(r - t))
            res = r - (t + b)
    else:
        a, b = 1.0, float(np.median(r - t))
        res = r - (t + b)
    resid_ms = float(np.max(np.abs(res)) * 1000) if len(res) else 0.0
    print(f"  fine alignment: {len(pts)} segments, max residual {resid_ms:.2f} ms")
    return float(a), float(b), conf, resid_ms


# ---------------------------------------------------------------- loudness
def measure_lufs(rec_in, chain):
    cmd = ["ffmpeg", "-hide_banner", "-nostats", "-nostdin", *rec_in,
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
    new16 = decode(["-i", out], FINE_SR, map_spec="0:a:0")
    errs = []
    for t in np.linspace(0, max(phone_dur - 5, 0), 6):
        needle = phone16[int(t * FINE_SR): int((t + 5) * FINE_SR)]
        w0 = t + phone_shift - 0.5
        if needle.size == 0 or w0 < 0:
            continue
        hay = new16[int(w0 * FINE_SR): int((w0 + 6) * FINE_SR)]
        p, c = locate(hay, needle, FINE_SR)
        if p is not None and c >= 2.0:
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
    ap.add_argument("--keep-phone-audio", action="store_true")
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
        phone_dur = len(phone16) / FINE_SR

        print("Aligning...")
        a, b, conf, resid = find_alignment(phone16, rec_in, rec_files, rec_dur, phone_dur, not args.no_drift)
        if conf < MIN_CONF and not args.force:
            sys.exit(f"\nMatch confidence {conf:.2f} is too low - these may not be the same event. "
                     "Re-run with --force to write it anyway.")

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
        cmd = ["ffmpeg", "-y", "-hide_banner", "-nostdin", "-loglevel", "error",
               "-i", video, *rec_in,
               "-filter_complex", f"[1:a]{','.join(chain)}[a]",
               "-map", "0:v:0", "-map", "[a]"]
        if args.keep_phone_audio:
            cmd += ["-map", "0:a:0"]
        cmd += ["-c:v", "copy", "-c:a:0", "aac", "-b:a:0", "320k"]
        if args.keep_phone_audio:
            cmd += ["-c:a:1", "copy", "-disposition:a:0", "default", "-disposition:a:1", "0"]
        cmd += ["-map_metadata", "0", "-movflags", "+faststart", out]
        run(cmd)

        final = measure_lufs(["-i", out], "anull")
        verify(out, phone16, phone_dur, sa - s0, args.nudge)
        print(f"Done. Output loudness {final:.1f} LUFS -> {out}")
    finally:
        for f in os.listdir(tmpdir):
            os.remove(os.path.join(tmpdir, f))
        os.rmdir(tmpdir)


if __name__ == "__main__":
    main()
