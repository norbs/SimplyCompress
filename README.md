# SimplyConvert — PC companion of SimplyPlay

[![CI](https://github.com/norbs/SimplyCompress/actions/workflows/ci.yml/badge.svg)](https://github.com/norbs/SimplyCompress/actions/workflows/ci.yml)

Applies the same compression (Ogg/Opus with ReplayGain) and online
identification (AcoustID/MusicBrainz) engines as the Android app to a PC
music folder. **Originals are never touched**; results land in a separate
output tree.

## Install

| OS | Steps |
|---|---|
| **Linux** | `sudo apt install ffmpeg python3-numpy python3-mutagen libchromaprint-tools` |
| **macOS** | `brew install ffmpeg chromaprint` then `pip3 install numpy mutagen` |
| **Windows** | Install [Python](https://python.org) (check "Add to PATH"), then `choco install ffmpeg chromaprint` (or put `fpcalc.exe` next to the script), then `pip install numpy mutagen` |

## GUI (recommended)

```bash
python3 simplyconvert_gui.py      # Linux / macOS
python simplyconvert_gui.py       # Windows
```

or launch `run_gui.sh` (Linux/macOS) / `run_gui.bat` (Windows).

Sous Linux, `run_gui.sh` rend la main immédiatement : l'application part dans
une unité systemd transitoire (`systemd-run --user`), donc la fermeture du
terminal — y compris celui que le gestionnaire de fichiers ouvre quand on
double-clique le script — ne l'arrête pas. Sorties et erreurs vont alors dans
`journalctl --user --grep SimplyConvert`. Sans systemd, le script relance au
premier plan.

One window: source folder, output folder, mode, bitrate, auto-volume,
dry-run — and an **APPLIQUER** button with a live log.

## Command line

```bash
python3 simplyconvert.py compressidentify ~/Musique -o ~/Musique_Ogg
```

- `compress` — convert to Ogg/Opus (lossless always; lossy only if smaller —
  when the result is bigger, the original is copied as-is to the output tree)
- default target: **128 kbps, constrained VBR** (`--bitrate 128|160|180|256`).
  Measured on dense and dynamic music, `-vbr on` writes 146–160 kbps when asked
  for 128 (+14–25 %) for only +0.4–0.7 dB; constrained VBR lands at 129.6 kbps
  with quality on par with CBR, so it is what the tool uses.
- `identify` — fingerprint + tag artist/title/album/date/cover on the
  **copies** (converted files and copied originals)
- `compressidentify` — both in one pass
