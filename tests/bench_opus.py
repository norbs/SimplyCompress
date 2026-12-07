#!/usr/bin/env python3
"""Compare Ogg/Opus encoders on the reference track set (see BENCHMARK_30.md).

Every pipeline is asked for the same target (128 kbps, music, 20 ms frames,
complexity 10) the project uses, so the only variables left are the wrapper and
its default bitrate policy:

  ffmpeg        ffmpeg + libopus, `-vbr constrained -application audio`
                (exactly what simplyconvert.convert_to_ogg runs)
  opusenc       opus-tools / libopusenc, `--cvbr --comp 10 --framesize 20`
  opusenc_vbr   opus-tools full VBR (`--vbr`, its own default)
  gstreamer     gst-opus + oggmux, `bitrate-type=constrained-vbr`

Only the audio stream is measured (`ffprobe -select_streams a:0`): embedded
cover art never counts as bitrate, which is what made the first version of this
comparison look wrong (a 75 kB MJPEG cover packet is not audio).

Tools that are not installed are skipped with a note (no failure): `opusenc`
comes from opus-tools, the gst pipeline needs gst-plugins-base.

Usage:
  python3 tests/bench_opus.py                  # the 30 reference tracks
  python3 tests/bench_opus.py --limit 3        # quick smoke run
  python3 tests/bench_opus.py --json /tmp/r.json
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import wave

import numpy as np

SR = 48000            # Opus always encodes at 48 kHz
FRAME_MS = 20
HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_ROOT = os.path.expanduser("~/Musique")
DEFAULT_TRACKS = os.path.join(HERE, "benchmark_tracks.txt")


def run(cmd, **kw):
    r = subprocess.run(cmd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", **kw)
    if r.returncode != 0:
        raise RuntimeError(f"{os.path.basename(cmd[0])} failed: {r.stderr[-300:]}")
    return r


def read_tracks(path):
    tracks = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#"):
                tracks.append(line)
    return tracks


def duration(path):
    return float(run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                      "-of", "csv=p=0", path]).stdout.strip())


def audio_payload(path):
    """Bytes of Opus packets only — no tags, no cover art."""
    out = run(["ffprobe", "-v", "error", "-select_streams", "a:0",
               "-show_entries", "packet=size", "-of", "csv=p=0", path]).stdout
    return sum(int(x) for x in out.split() if x.strip().isdigit())


def decode_pcm(src, dst):
    run(["ffmpeg", "-y", "-v", "error", "-i", src, "-map", "0:a:0",
         "-ac", "2", "-ar", str(SR), "-c:a", "pcm_s16le", "-f", "wav", dst])
    with wave.open(dst, "rb") as w:
        return np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)


def quality(ref_mono, encoded, tmp):
    """(SNR dB, log-spectral distance) against the decoded 48 kHz source."""
    dec = decode_pcm(encoded, os.path.join(tmp, "decoded.wav"))
    d = dec.reshape(-1, 2).mean(axis=1).astype(np.float64)
    n = min(len(ref_mono), len(d))
    r, d = ref_mono[:n], d[:n]
    if n < SR:
        return float("nan"), float("nan")
    err = r - d
    snr = 10 * np.log10(np.sum(r ** 2) / max(np.sum(err ** 2), 1e-12))
    win = np.hanning(1024)
    hop = 4096
    acc = []
    for k in range(0, (n - 1024) // hop, 4):
        a = np.abs(np.fft.rfft(r[k * hop:k * hop + 1024] * win)) + 1e-6
        b = np.abs(np.fft.rfft(d[k * hop:k * hop + 1024] * win)) + 1e-6
        acc.append(np.sqrt(np.mean((20 * np.log10(a / b)) ** 2)))
    return float(snr), float(np.mean(acc)) if acc else float("nan")


def enc_ffmpeg(src, dst, kbps):
    t = time.monotonic()
    run(["ffmpeg", "-y", "-v", "error", "-i", src, "-map", "0:a:0",
         "-map_metadata", "-1", "-vn", "-c:a", "libopus", "-b:a", f"{kbps}k",
         "-vbr", "constrained", "-application", "audio", "-f", "ogg", dst])
    return time.monotonic() - t


def enc_opusenc(opusenc, wav, dst, kbps, vbr_flag):
    t = time.monotonic()
    run([opusenc, "--bitrate", str(kbps), vbr_flag, "--comp", "10",
         "--framesize", str(FRAME_MS), "--quiet", wav, dst])
    return time.monotonic() - t


def enc_gstreamer(wav, dst, kbps, bitrate_type):
    t = time.monotonic()
    cmd = ["gst-launch-1.0", "-q", "filesrc", f"location={wav}", "!", "wavparse",
           "!", "audioconvert", "!", "audioresample", "!",
           f"audio/x-raw,format=S16LE,rate={SR},channels=2", "!", "opusenc",
           f"bitrate={kbps * 1000}", "complexity=10", f"frame-size={FRAME_MS}"]
    if bitrate_type:
        cmd.append(f"bitrate-type={bitrate_type}")
    cmd += ["!", "oggmux", "!", "filesink", f"location={dst}"]
    run(cmd)
    return time.monotonic() - t


def available(tmp):
    """Which optional pipelines this machine can actually run."""
    found = {"ffmpeg": True,
             "opusenc": bool(shutil.which("opusenc")),
             "opusenc_vbr": bool(shutil.which("opusenc")),
             "gstreamer": False}
    gst_type = None
    if shutil.which("gst-launch-1.0") and shutil.which("gst-inspect-1.0"):
        probe = subprocess.run(["gst-inspect-1.0", "opusenc"],
                               capture_output=True, text=True)
        if probe.returncode == 0:
            found["gstreamer"] = True
            # gst-opus defaults to CBR; its constrained mode is what matches us.
            gst_type = ("constrained-vbr"
                        if "constrained-vbr" in probe.stdout else None)
    return found, gst_type


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", default=DEFAULT_ROOT, help="racine de la bibliothèque")
    ap.add_argument("--tracks", default=DEFAULT_TRACKS, help="liste des titres")
    ap.add_argument("--kbps", type=int, default=128, help="cible (défaut : 128)")
    ap.add_argument("--limit", type=int, default=0, help="ne traiter que N titres")
    ap.add_argument("--json", metavar="PATH", help="écrire les résultats bruts")
    args = ap.parse_args()

    tracks = read_tracks(args.tracks)
    if args.limit:
        tracks = tracks[:args.limit]
    tmp = tempfile.mkdtemp(prefix="bench_opus_")
    found, gst_type = available(tmp)
    for name, ok in found.items():
        if not ok:
            print(f"  ({name} absent — ignoré : installe opus-tools / GStreamer)")

    print(f"\n{len(tracks)} titres, cible {args.kbps} kbps\n")
    header = f"{'titre':<40}" + "".join(f"{n:>12}" for n, ok in found.items() if ok)
    print(header)
    print("-" * len(header))

    rows = []
    for i, rel in enumerate(tracks, 1):
        src = os.path.join(args.root, rel)
        if not os.path.exists(src):
            print(f"  absent : {rel}")
            continue
        wav = os.path.join(tmp, "in.wav")
        ref_mono = decode_pcm(src, wav).reshape(-1, 2).mean(axis=1).astype(np.float64)

        produced = {}
        produced["ffmpeg"] = (os.path.join(tmp, "ff.ogg"),
                              enc_ffmpeg(src, os.path.join(tmp, "ff.ogg"), args.kbps))
        if found["opusenc"]:
            produced["opusenc"] = (os.path.join(tmp, "oe.opus"),
                                   enc_opusenc(shutil.which("opusenc"), wav,
                                               os.path.join(tmp, "oe.opus"),
                                               args.kbps, "--cvbr"))
            produced["opusenc_vbr"] = (os.path.join(tmp, "ov.opus"),
                                       enc_opusenc(shutil.which("opusenc"), wav,
                                                   os.path.join(tmp, "ov.opus"),
                                                   args.kbps, "--vbr"))
        if found["gstreamer"]:
            produced["gstreamer"] = (os.path.join(tmp, "gs.ogg"),
                                     enc_gstreamer(wav, os.path.join(tmp, "gs.ogg"),
                                                   args.kbps, gst_type))

        enc = {}
        for name, (path, secs) in produced.items():
            snr, lsd = quality(ref_mono, path, tmp)
            enc[name] = dict(kbps=audio_payload(path) * 8 / duration(path) / 1000,
                             size=os.path.getsize(path), secs=secs, snr=snr, lsd=lsd)
        rows.append(dict(track=rel, enc=enc))
        print(f"{os.path.basename(rel)[:38]:<40}"
              + "".join(f"{enc[n]['kbps']:>12.1f}" for n in produced), flush=True)

    if not rows:
        print("aucun titre traité")
        return 1

    print("\n=== moyennes ===")
    for name in ("ffmpeg", "opusenc", "opusenc_vbr", "gstreamer"):
        if not any(name in r["enc"] for r in rows):
            continue
        vals = [r["enc"][name] for r in rows if name in r["enc"]]
        print(f"{name:<13} {np.mean([v['kbps'] for v in vals]):7.2f} kbps  "
              f"{sum(v['size'] for v in vals) / 1024 / 1024:6.1f} Mo  "
              f"SNR {np.nanmean([v['snr'] for v in vals]):5.2f} dB  "
              f"LSD {np.nanmean([v['lsd'] for v in vals]):5.2f}  "
              f"{np.mean([v['secs'] for v in vals]):5.2f} s/titre")

    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(rows, f, indent=1, ensure_ascii=False)
        print(f"\nrésultats écrits dans {args.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
