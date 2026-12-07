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

One window: source folder, output folder, mode, bitrate, cores, auto-volume,
dry-run — and an **APPLIQUER** button with a live log, a progress bar and an
**ANNULER** button. Pendant un traitement : compteur, rythme (s/piste) et
temps restant estimé, dernier fichier terminé, erreurs colorées dans le
journal. Après : **OUVRIR LE DOSSIER** pour la sortie, et **RÉESSAYER LES
ÉCHECS** qui ne relance que les fichiers ratés (via le rapport du moteur).
Fermer la fenêtre pendant un traitement demande confirmation. Les réglages
(dossiers, mode, débit, cœurs, options) sont
mémorisés dans `gui.json`, à côté du script (fichier local, ignoré par git ; si
ce dossier n'est pas inscriptible, dans `~/.music_compress/gui.json`), et
rechargés au lancement — sauf si le dossier source mémorisé n'existe plus :
l'interface repart alors des défauts (`~/Musique` → `~/Musique_ogg`, cœurs − 1).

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
- `--jobs N` — encode N fichiers en parallèle (défaut : cœurs − 1, un cœur
  laissé libre à la machine).
- un même morceau présent en plusieurs formats dans un dossier (« Titre.flac »
  + « Titre.mp3 ») n'est converti qu'une fois, depuis la source la plus
  fidèle (FLAC > ALAC > WAV > débit le plus élevé) ; les autres sont sautées
  et comptées dans le résumé, jamais supprimées.
- les analyses ReplayGain et les identifications sont mises en cache dans le
  dossier de sortie (`.simplyconvert_rg_cache.json`,
  `.simplyconvert_lookup_cache.json`) : relancer ne rejoue ni l'analyse ni les
  requêtes AcoustID/MusicBrainz déjà faites. Caches versionnés, fusionnés
  entre exécutions simultanées ; un fichier illisible est conservé en `.bad`
  au lieu d'être vidé en silence, et les identifications de plus de 30 jours
  sont oubliées.
- une sortie déjà présente n'est **pas** crue sur parole : une copie vide,
  tronquée ou d'une autre durée est refaite (sinon une piste manquante
  passerait pour convertie à chaque reprise).
- garde-fous avant le premier fichier : une sortie égale à la source, ou à
  l'intérieur d'elle (et l'inverse), est refusée ; l'espace disque nécessaire
  est estimé et comparé au libre avant de démarrer.
- `--report FICHIER` — rapport JSON de fin (résumé, espace gagné, doublons
  sautés, liste des échecs avec leur raison). Par défaut :
  `<sortie>/.simplyconvert_report.json`.
- `--retry-report FICHIER` — ne retraite que les fichiers en échec de ce
  rapport, au lieu de toute la bibliothèque.

## Clé AcoustID (identification)

`identify` interroge [AcoustID](https://acoustid.org/new-application), qui
identifie une application par une clé. Comme dans l'app SimplyPlay, cette clé
**n'est pas dans le dépôt** : un dépôt public en donnerait la propriété à ses
lecteurs, sans possibilité de rotation. Elle est lue au démarrage, dans cet
ordre :

1. la variable d'environnement `ACOUSTID_CLIENT_KEY` ;
2. `acoustid.key` à côté du script (une ligne, ignoré par git) ;
3. `~/.music_compress/acoustid.key` (si le dossier du script est en lecture
   seule).

Sans aucune des trois, la clé de démonstration d'AcoustID est utilisée : elle
fonctionne, mais elle est partagée et limitée en débit.

## Tests

```bash
pip install pytest
python -m pytest -q tests/test_units.py   # règles pures, ni réseau ni ffmpeg
python tests/run_ci.py                    # rejoue les étapes du workflow
```
