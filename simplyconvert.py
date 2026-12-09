#!/usr/bin/env python3
"""SimplyConvert — PC companion of the SimplyPlay Android app.

Applies the SAME two engines as the app to a PC music folder:

  compress   Re-encode the library to Ogg/Opus (libopus, 128 kbps by default —
             160/180/256 available),
             with the same rules as "Compress my music":
               - lossless sources always convert
               - lossy sources only convert if the result is smaller
                 (pre-filter: a lossy source already at/below target+slack
                 is skipped — unless auto-volume is on, mirroring the app);
                 when the Opus result is BIGGER than the original, the
                 original is copied as-is to the output tree instead
               - the ORIGINALS ARE NEVER TOUCHED and never re-tagged;
                 results land in a separate output tree that mirrors the
                 source layout, named "Title.ogg" (existing destination ->
                 skipped)
               - ReplayGain analysis (same math as the app) is written as
                 REPLAYGAIN_TRACK_GAIN/PEAK comments on the copy
  identify   Fingerprint each track (chromaprint, like the app) and fill
             artist/title/album/date/cover from AcoustID + MusicBrainz +
             Cover Art Archive. Tags are written ONLY on the output-tree
             copies (converted files and copied originals) — this command
             never writes a source file.
  tag-sources  Copy back onto the ORIGINALS the tags their copy carries in
             addition (year, genre, isrc, label, cover…), and only where the
             original has nothing: an existing value is never replaced unless
             `--overwrite`. This is the ONLY command that writes an original,
             and only when it is asked for. Each file goes through a checked
             temporary copy + os.replace, keeps its original date, and the
             pass is journalled (resume, `--revert`).
  rename-files  Rename each original and its copy to
             tracknumber-artist-title.ext (same stem on both sides), then
             follow the manifest, the caches and tags.csv. Values come from
             the copies' tags; a missing artist or title leaves the file as
             it is, and `--dry-run` writes the plan only.

  compressidentify  compress + identify in one pass (tagging + compression).

Requires: ffmpeg/ffprobe, python3-numpy, python3-mutagen, libchromaprint.
"""

import argparse
import atexit
import base64
import csv
import hashlib
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import http.client
import unicodedata
from collections import deque
from concurrent.futures import ThreadPoolExecutor

import numpy as np
from mutagen import File as MutagenFile, MutagenError
from mutagen.flac import FLAC, Picture
from mutagen.id3 import (APIC, COMM, ID3, TALB, TBPM, TCOM, TCON, TCOP, TDRC,
                         TIT2, TPE1, TPE2, TPOS, TPUB, TRCK, TSRC, TXXX,
                         USLT)
from mutagen.mp4 import MP4Cover
from mutagen.oggopus import OggOpus

# ----------------------------------------------------------------------------
# Constants shared with the Kotlin app (ReplayGain.kt / CompressionFlow.kt /
# MusicScanner.kt / TagFetcher.kt) — keep in sync when the app evolves.
# ----------------------------------------------------------------------------

SUPPORTED_EXTENSIONS = {
    "mp3", "mp2",                    # MPEG audio layers 2 & 3
    "ogg", "flac", "m4a", "aac", "alac",
    "oga", "ogx", "opus",
    "wav", "riff", "bwf",
    "ac3", "eac3",
    "mp4", "m4b", "m4p", "m4r",
}
LOSSLESS_EXTENSIONS = {"flac", "wav", "riff", "bwf", "alac"}

# Fichiers non-audio recopiés tels quels (même nom, même arbre relatif,
# écrasement si la destination existe) — voir cmd_compress.
COPY_AS_IS_EXTENSIONS = {
    "jpg", "jpeg", "txt", "lrc", "doc", "docx",
    "odt", "xls", "xlsx", "ods",
}

RG_REFERENCE_RMS = 6537.0        # s16 RMS of the 89 dB reference (app value)
MAX_GAIN = 3.981                 # +12 dB amplification ceiling
MIN_GAIN = 0.178                 # -15 dB attenuation floor
CLIP_GUARD = 0.98                # peak headroom after amplification

# Default target: 128 kbps. Measured on a dense music signal and on a
# dynamic one (dense/quiet/near-silence), against VBR off and VBR on:
#   -vbr on           128k asked -> 146.1 / 160.0 kbps actually written
#   -vbr constrained  128k asked -> 129.7 / 129.6 kbps
#   -vbr off          128k asked -> 129.2 / 129.2 kbps
# Quality (SNR / log-spectral distance) of constrained VBR is on par with CBR
# and full VBR only buys +0.4..0.7 dB for +14..25% of bytes — a bad trade for
# a tool whose purpose is saving space, and it makes a "128" library really
# a 160k one. Constrained VBR is what actually hits 128.
DEFAULT_BITRATE_KBPS = 128

# AcoustID application key (the `client` parameter) — same rule as the Android
# app: it is NOT in the repository. A key committed to a public repository
# belongs to whoever reads it and cannot be rotated without a release.
# Resolved once at startup, first hit wins:
#   $ACOUSTID_CLIENT_KEY
#   acoustid.key next to this script (gitignored, one line)
#   ~/.music_compress/acoustid.key (script folder read-only)
# Without any of them the AcoustID demo key is used: it works, but it is
# shared with every other demo user and rate-limited.
ACOUSTID_DEMO_CLIENT = "cSpUJKpD"
ACOUSTID_URL = "https://api.acoustid.org/v2/lookup"
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))


def _read_key_file(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.readline().strip()
    except OSError:
        return ""


def resolve_acoustid_client() -> str:
    """AcoustID client key: environment first, then the gitignored key files."""
    key = os.environ.get("ACOUSTID_CLIENT_KEY", "").strip()
    if key:
        return key
    for path in (os.path.join(SCRIPT_DIR, "acoustid.key"),
                 os.path.join(os.path.expanduser("~"), ".music_compress",
                              "acoustid.key")):
        key = _read_key_file(path)
        if key:
            return key
    return ACOUSTID_DEMO_CLIENT


ACOUSTID_CLIENT = resolve_acoustid_client()
DURATION_SLACK_SEC = 5           # duration-consistent candidates win
# Deux candidats à quelques centièmes de score près sont indiscernables pour
# AcoustID (voir pick_candidate) : c'est la source qui les départage, pas la
# durée.
CANDIDATE_SCORE_SLACK = 0.02
FINGERPRINT_SECONDS = 120        # fpcalc default analysis length
MB_UA = "SimplyConvert/1.0 (https://github.com/norbs/SimplyPlay)"
MB_RATE_LIMIT_SEC = 1.1

# Reprise réseau : seuls 429 et 5xx sont passagers ; un 404 (« pas de pochette »)
# ou un 400 sont des réponses et ne sont jamais réessayés.
RETRY_STATUS = frozenset({429, 500, 502, 503, 504})
RETRY_ATTEMPTS = 4
RETRY_BASE_DELAY_SEC = 1.0
RETRY_MAX_DELAY_SEC = 30.0
RETRY_BUDGET_SEC = 15.0        # attente maximale pour une seule requête
# Disjoncteur : un cycle de reprise entièrement raté coupe l'hôte 5 min.
BREAKER_THRESHOLD = RETRY_ATTEMPTS
BREAKER_COOLDOWN_SEC = 300.0
# Reprise des champs manquants d'un run à l'autre : 1 h, 2 h, 4 h… plafond 6 h.
META_RETRY_BASE_SEC = 3600.0
META_RETRY_MAX_SEC = 6 * 3600.0

MANIFEST_NAME = ".simplyplay_manifest.json"
# Le manifeste n'est pas seulement écrit en fin de passage : sans cela une
# interruption (Ctrl-C, bouton Stop, plantage) perdait toutes les conversions
# du passage, qui revenaient ensuite en « destination déjà présente ». Il est
# réécrit atomiquement toutes les 60 s, ou toutes les 200 copies.
MANIFEST_SAVE_INTERVAL_S = 60.0
MANIFEST_SAVE_EVERY = 200
RG_CACHE_NAME = ".simplyconvert_rg_cache.json"
LOOKUP_CACHE_NAME = ".simplyconvert_lookup_cache.json"
# Index « déjà taguée » : quelle copie porte déjà ses balises (taille + date).
# Sans lui, `identify` relisait les balises de TOUTES les copies à chaque
# passage — 10 340 fichiers, ~7 min sur un disque mécanique.
TAGGED_INDEX_NAME = ".simplyconvert_tagged.json"

# Version des règles qui ont rempli l'index. Une copie jugée « complète » par
# une règle plus ancienne doit être relue (le genre « Inconnu » comptait comme
# rempli avant la version 2) : quand ce numéro change, l'index est ignoré et
# reconstruit au passage suivant.
TAGGED_INDEX_VERSION = 2

# Une copie sans correspondance AcoustID n'est pas oubliée pour toujours (la
# base s'enrichit), mais on ne repaie pas son empreinte ni sa requête à chaque
# passage : nouvel essai une fois ce délai écoulé.
NO_MATCH_RETRY_DAYS = 30
NO_MATCH_RETRY_SEC = NO_MATCH_RETRY_DAYS * 86400
# Genres manquants : la bibliothèque d'abord (album, puis artiste majoritaire),
# MusicBrainz ensuite (genre d'artiste). Une réponse vide est mémorisée, sinon
# un artiste sans genre serait redemandé à chaque passage.
ARTIST_GENRE_CACHE_NAME = ".simplyconvert_artist_genres.json"
ARTIST_GENRE_TTL_DAYS = 90
LOCAL_GENRE_MIN_SOURCES = 2      # une seule copie ne fait pas une majorité
LOCAL_GENRE_MAJORITY = 0.6       # en dessous : pas de genre plutôt qu'un faux
# Pochettes récupérées, une par release-group : une bibliothèque entière ne
# télécharge plus la même image pour chaque copie et à chaque passage.
COVER_CACHE_NAME = ".simplyconvert_covers"
# Rapport de fin (résumé + liste des échecs) : sert au GUI pour proposer de
# reprendre les seuls fichiers ratés, et à SimplyPlay pour lire un état.
REPORT_NAME = ".simplyconvert_report.json"
# Tableau de contrôle lisible : une ligne par copie et ses balises. Réécrit en
# entier après chaque passage qui change quelque chose (compression, taggage,
# identification, repair, taggage à la main).
TAGS_CSV_NAME = "tags.csv"
# (colonne, noms lus pour la remplir) : les clés du contrat (TAG_CONTRACT §4)
# plus les gains ReplayGain. Une balise hors de cette liste n'est pas perdue
# pour autant : elle va dans la colonne `autres`.
TAGS_CSV_FIELDS = (
    ("artiste", ("artist",)),
    ("albumartiste", ("albumartist",)),
    ("titre", ("title",)),
    ("album", ("album",)),
    ("piste", ("tracknumber", "track")),
    ("pistes_totales", ("tracktotal", "totaltracks")),
    ("disque", ("discnumber", "disc")),
    ("disques_totaux", ("disctotal", "totaldiscs")),
    ("annee", ("date", "year")),
    ("genre", ("genre",)),
    ("compositeur", ("composer",)),
    ("commentaire", ("comment",)),
    ("paroles", ("lyrics",)),
    ("bpm", ("bpm",)),
    ("isrc", ("isrc",)),
    ("label", ("label",)),
    ("catalognumero", ("catalognumber",)),
    ("codebarre", ("barcode",)),
    ("copyright", ("copyright",)),
    ("replaygain_piste_gain", ("replaygain_track_gain",)),
    ("replaygain_piste_peak", ("replaygain_track_peak",)),
    ("replaygain_album_gain", ("replaygain_album_gain",)),
    ("replaygain_album_peak", ("replaygain_album_peak",)),
)
TAGS_CSV_OTHER = "autres"
TAGS_CSV_COLUMNS = (("chemin",) + tuple(name for name, _names
                                         in TAGS_CSV_FIELDS)
                    + ("pending", TAGS_CSV_OTHER))
# Images de pochette : des octets, pas du texte — hors du tableau.
TAGS_CSV_HIDDEN = frozenset({"metadata_block_picture", "coverart", "covr",
                             "apic", "picture"})

# Cover-art scratch files land in the OS temp dir (not a hardcoded /tmp —
# that path does not exist on Windows).
_TMP_DIR = tempfile.gettempdir()


def log(msg: str) -> None:
    # Windows consoles default to cp1252, which cannot encode glyphs like '→'
    # (UnicodeEncodeError would abort the whole run). Replace un-encodable
    # characters instead of crashing.
    try:
        print(msg, flush=True)
    except UnicodeEncodeError:
        print(msg.encode(sys.stdout.encoding or "ascii", "replace").decode(
            sys.stdout.encoding or "ascii"), flush=True)


# ----------------------------------------------------------------------------
# Library walk
# ----------------------------------------------------------------------------

def walk_library(src_root: str, out_root: str):
    """Yield (abs_path, rel_dir, stem, ext) for every supported file."""
    out_real = os.path.realpath(out_root) if out_root else ""
    for dirpath, dirnames, filenames in os.walk(src_root):
        dirnames[:] = sorted(
            d for d in dirnames
            if not d.startswith(".")
            and (not out_real or os.path.realpath(os.path.join(dirpath, d)) != out_real)
        )
        rel_dir = os.path.relpath(dirpath, src_root)
        if rel_dir == ".":
            rel_dir = ""
        for fn in sorted(filenames):
            stem, ext = os.path.splitext(fn)
            if ext[1:].lower() in SUPPORTED_EXTENSIONS:
                yield os.path.join(dirpath, fn), rel_dir, stem, ext[1:].lower()


def _subprocess_flags() -> int:
    """Windows: never let helper processes open console windows (the GUI runs
    under pythonw.exe — a console flash per ffmpeg call would be ugly)."""
    return subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def ffprobe_json(path: str) -> dict:
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json",
         "-show_format", "-show_streams", path],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        creationflags=_subprocess_flags())
    if r.returncode != 0:
        return {}
    try:
        return json.loads(r.stdout or "{}")
    except json.JSONDecodeError:
        return {}


def is_lossless(path: str, ext: str, probe: dict) -> bool:
    if ext in LOSSLESS_EXTENSIONS:
        return True
    for st in probe.get("streams", []):
        codec = (st.get("codec_name") or "").lower()
        if st.get("codec_type") == "audio":
            return codec in {"alac", "flac", "pcm_s16le", "pcm_s24le",
                             "pcm_s32le", "pcm_f32le", "pcm_u8"}
    return False


def duration_seconds(probe: dict) -> int:
    try:
        return int(float(probe.get("format", {}).get("duration", 0)))
    except (TypeError, ValueError):
        return 0


def _mutagen_duration(path: str) -> float:
    """Durée lue par mutagen (0.0 quand ce n'est pas un audio lisible)."""
    try:
        mf = MutagenFile(path)
    except (MutagenError, OSError, TypeError, AttributeError):
        return 0.0
    try:
        return float(getattr(getattr(mf, "info", None), "length", 0.0) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def output_problem(path: str, expected: float = 0.0) -> str:
    """Pourquoi une copie déjà présente n'est pas utilisable ('' : saine).

    « La destination existe donc c'est fait » est le pivot de la reprise : un
    fichier vide, tronqué par un disque plein ou d'une autre durée y ferait
    passer une piste manquante pour convertie, définitivement et sans un mot.
    La copie est donc vérifiée avant d'être considérée comme acquise.
    """
    try:
        if os.path.getsize(path) == 0:
            return "fichier vide"
    except OSError as e:
        return f"illisible ({e.strerror})"
    seconds = _mutagen_duration(path)
    if seconds <= 0:
        return "aucun flux audio lisible"
    if expected > 0 and abs(seconds - expected) > max(2.0, expected * 0.01):
        return f"durée incohérente ({seconds:.0f} s au lieu de {expected:.0f} s)"
    return ""


def guard_paths(src_root: str, out_root: str) -> None:
    """Refuse les dossiers qui abîmeraient la bibliothèque.

    Une sortie DANS la source (ou l'inverse) et une sortie égale à la source
    sont deux fautes de frappe de trois secondes : la deuxième exécution
    reconvertirait ses propres .ogg, ou écraserait les originaux. Mieux vaut
    s'arrêter avant le premier fichier que remplir un disque.
    """
    if not os.path.isdir(src_root):
        sys.exit(f"Dossier source introuvable : {src_root}")
    if os.path.islink(src_root):
        log(f"(attention : {src_root} est un lien symbolique vers "
            f"{os.path.realpath(src_root)})")
    src_real = os.path.realpath(src_root)
    out_real = os.path.realpath(out_root)
    if src_real == out_real:
        sys.exit("Le dossier de sortie est le dossier source : les copies "
                 "écraseraient les originaux.")
    if out_real.startswith(src_real + os.sep):
        sys.exit(f"Le dossier de sortie ({out_root}) est à l'intérieur du "
                 f"dossier source ({src_root}) : la prochaine exécution "
                 "reconvertirait ses propres copies. Choisissez un dossier "
                 "voisin.")
    if src_real.startswith(out_real + os.sep):
        sys.exit(f"Le dossier source ({src_root}) est à l'intérieur du dossier "
                 f"de sortie ({out_root}) : copies et originaux se "
                 "mélangeraient.")


def estimate_output_bytes(files, out_root: str) -> int:
    """Estimation volontairement pessimiste de l'espace à écrire.

    Sans perte : 128 kbps contre ~800-1000 kbps pour du FLAC, soit ~15 % ; on
    retient 30 % pour garder une marge. Avec perte : la copie n'est écrite que
    si elle est plus petite, donc au pire la taille de la source. Les pistes
    dont la sortie existe déjà ne coûtent rien.
    """
    total = 0
    for src, rel_dir, stem, ext in files:
        try:
            size = os.path.getsize(src)
        except OSError:
            continue
        if os.path.exists(os.path.join(out_root, rel_dir, f"{stem}.ogg")):
            continue
        # Sans perte : ~15 % en pratique, 30 % retenus. Avec perte : la copie
        # peut être plus grosse que l'original (il est alors recopié tel quel),
        # donc on compte la taille pleine.
        total += size * 3 // 10 if ext in LOSSLESS_EXTENSIONS else size
    return total


def check_free_space(out_root: str, needed: int,
                     margin: int = 50 * 1024 * 1024) -> None:
    """Refuse de démarrer s'il n'y a manifestement pas la place."""
    try:
        free = shutil.disk_usage(out_root).free
    except OSError:
        return
    if needed + margin > free:
        sys.exit(f"Espace insuffisant dans {out_root} : ~{needed // (1024 * 1024)}"
                 f" Mo à écrire, {free // (1024 * 1024)} Mo libres.")
    log(f"Espace : ~{needed // (1024 * 1024)} Mo à écrire, "
        f"{free // (1024 * 1024)} Mo libres.")


def write_report(path: str, report: dict) -> None:
    """Écrit le rapport JSON (atomique : jamais de fichier à moitié écrit)."""
    try:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=1, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError as e:
        log(f"(rapport non écrit : {e})")


OUTPUT_LOCK_NAME = ".simplyconvert.lock"


def _pid_alive(pid: int) -> bool:
    """Le processus existe-t-il encore ? Sert à reprendre un verrou laissé."""
    if pid <= 0:
        return False
    if os.name == "nt":
        # os.kill(pid, 0) ne sonde pas sur Windows : il tue le processus.
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED
            if not handle:
                return False
            try:
                code = ctypes.c_ulong()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return True
                return code.value == 259          # STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return True          # dans le doute, ne pas voler le verrou
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, OverflowError, ValueError):
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


class OutputLock:
    """Un seul passage à la fois sur un dossier de sortie.

    Deux passages fusionnaient bien leurs caches, mais le manifeste,
    `tags.csv` et le journal de renommage s'écrasaient : le dernier écrivain
    gagnait, sans que l'autre le sache. Le fichier porte le PID, donc un
    verrou laissé par un processus mort (arrêt brutal) est repris au
    lancement suivant au lieu de bloquer la bibliothèque pour toujours.
    """

    def __init__(self, out_root: str):
        self.path = os.path.join(os.path.abspath(out_root), OUTPUT_LOCK_NAME)
        self.pid = os.getpid()
        self.held = False

    def _holder(self) -> dict:
        data = _load_json(self.path, {})
        return data if isinstance(data, dict) else {}

    def holder_pid(self) -> int:
        pid = self._holder().get("pid")
        return pid if isinstance(pid, int) else 0

    def acquire(self) -> bool:
        """True si le verrou est pris, False si un autre passage le tient."""
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            holder = self.holder_pid()
            if holder and holder != self.pid and _pid_alive(holder):
                return False
            # Verrou mort (ou resté d'un passage du même PID) : on le reprend.
            try:
                os.remove(self.path)
                fd = os.open(self.path,
                             os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            except OSError:
                return False
        except OSError:
            return False          # dossier non inscriptible : on ne bloque pas
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"pid": self.pid, "at": int(time.time())}, f)
        self.held = True
        atexit.register(self.release)
        return True

    def release(self) -> None:
        """Retire le fichier, s'il est encore le nôtre."""
        if not self.held:
            return
        self.held = False
        try:
            if self.holder_pid() in (0, self.pid):
                os.remove(self.path)
        except OSError:
            pass


def acquire_output_lock(args) -> "OutputLock | None":
    """Prend le verrou du dossier de sortie, ou arrête le programme."""
    out = getattr(args, "output", None)
    if not out:
        return None
    if getattr(args, "dry_run", False):
        return None          # une simulation ne réécrit rien
    if args.cmd == "prune" and not getattr(args, "delete", False):
        return None          # liste seule : rien n'est modifié
    out_root = os.path.abspath(out)
    lock = OutputLock(out_root)
    if lock.acquire():
        return lock
    holder = lock.holder_pid()
    sys.exit(f"Un autre passage travaille déjà sur {out_root}"
             + (f" (PID {holder})" if holder else "")
             + f". Attendez sa fin ; s'il a été tué, supprimez {lock.path}.")


def _copy_tag_text(tags, *names) -> str:
    """Première balise texte non vide parmi `names`."""
    for name in names:
        text = first_tag_text(read_field(tags, name))
        if text:
            return text
    return ""


def _track_number(text: str) -> str:
    """« 03/12 » → « 3 » : le numéro seul, pour trier dans un tableur."""
    text = str(text or "").split("/")[0].strip()
    return str(int(text)) if text.isdigit() else text


def _other_tags(tags) -> str:
    """Balises sans colonne : `clé=valeur`, séparées par ` | `."""
    try:
        names = list(tags.keys())
    except AttributeError:
        return ""
    known = {names[0] for _column, names in TAGS_CSV_FIELDS}
    items = []
    for name in names:
        key = str(name).lower()
        # « tpe1 » est le cadre ID3 de `artist` : la balise a déjà sa colonne.
        if _id3_key(key) in known or key in TAGS_CSV_HIDDEN:
            continue
        text = first_tag_text(read_field(tags, name))
        if text:
            items.append(f"{key}={text}")
    return " | ".join(sorted(items))


def read_copy_tags(copy_path: str) -> dict:
    """Toutes les balises d'une copie lues sur le disque (aucune écriture)."""
    try:
        audio = MutagenFile(copy_path, easy=True)
        tags = (audio.tags or {}) if audio is not None else {}
    except (MutagenError, OSError, TypeError, AttributeError):
        return {}
    read = {names[0]: _copy_tag_text(tags, *names)
            for _column, names in TAGS_CSV_FIELDS}
    read["tracknumber"] = _track_number(read["tracknumber"])
    read[TAGS_CSV_OTHER] = _other_tags(tags)
    return read


def _previous_tags(previous) -> dict:
    """Ligne précédente du tableau, par nom de balise (vide si inconnue)."""
    if not (isinstance(previous, list)
            and len(previous) == len(TAGS_CSV_COLUMNS)):
        return {}
    row = dict(zip(TAGS_CSV_COLUMNS, previous))
    kept = {names[0]: row[column] for column, names in TAGS_CSV_FIELDS}
    kept["pending"] = row["pending"].split()
    kept[TAGS_CSV_OTHER] = row[TAGS_CSV_OTHER]
    return kept


def tags_csv_row(copy_path: str, record=None, entry=None, previous=None,
                 tags=None, fresh=False) -> list:
    """Une ligne du tableau : chemin, toutes les balises, puis les champs
    encore manquants (`pending`, séparés par une espace) et les autres
    balises (`autres`).

    Les valeurs viennent du cache d'identification, puis de l'index des copies
    vérifiées, puis de la ligne précédente, puis du fichier (`tags`). Une
    copie réécrite par `repair` (`fresh`) va dans l'autre sens : le disque dit
    vrai.
    """
    record = record if isinstance(record, dict) else {}
    entry = entry if isinstance(entry, dict) else {}
    tags = tags if isinstance(tags, dict) else {}
    kept = _previous_tags(previous)
    sources = ((tags, record, entry, kept) if fresh
               else (record, entry, kept, tags))

    def pick(*keys) -> str:
        for source in sources:
            for key in keys:
                value = source.get(key)
                if isinstance(value, (list, tuple)):
                    value = " ".join(str(item) for item in value)
                if str(value or "").strip():
                    return str(value).strip()
        return ""

    row = [copy_path]
    row.extend(pick(*names) for _column, names in TAGS_CSV_FIELDS)
    row.append(pick("pending"))
    row.append(pick(TAGS_CSV_OTHER))
    return row


def load_tags_csv(path: str) -> dict:
    """Lignes déjà écrites du tableau, par chemin (en-tête vérifié)."""
    rows: dict = {}
    try:
        with open(path, encoding="utf-8-sig", newline="") as f:
            reader = csv.reader(f, delimiter=";")
            if list(next(reader, None) or ()) != list(TAGS_CSV_COLUMNS):
                return {}
            for row in reader:
                if len(row) == len(TAGS_CSV_COLUMNS) and row[0]:
                    rows[row[0]] = row
    except OSError:
        return {}
    return rows


def write_tags_csv(out_root: str, cache=None, index=None,
                   manifest=None, reread=()) -> str:
    """Écrit `<sortie>/tags.csv` : une ligne par copie et ses balises.

    Les valeurs viennent du cache d'identification, puis de l'index des copies
    vérifiées, puis du tableau précédent. Un fichier n'est relu que s'il est
    nouveau ou si son chemin est passé dans `reread` (copies réécrites par
    `repair`) : relire 6 500 copies coûterait ~5 min à chaque passage, alors
    qu'un fichier déjà décrit ne change pas sans être signalé. Les colonnes
    sont celles de `TAGS_CSV_FIELDS` ; toute autre balise va dans `autres`
    (images de pochette exclues : ce ne sont pas des textes). Le fichier est
    écrit en entier, en une fois (jamais à moitié), après chaque passage qui
    change une copie : outil d'inspection, pas une source de vérité. Renvoie
    son chemin ("" si l'écriture a échoué).
    """
    out_root = os.path.abspath(out_root)
    try:
        cache = cache if cache is not None else LookupCache(
            os.path.join(out_root, LOOKUP_CACHE_NAME))
        index = index if index is not None else TaggedIndex(
            os.path.join(out_root, TAGGED_INDEX_NAME))
        records = cache.records()
        entries = index.entries()
        copies = {path for path in set(records) | set(entries)
                  if os.path.isfile(path)}
        if manifest is None:
            try:
                with open(os.path.join(out_root, MANIFEST_NAME),
                          encoding="utf-8") as f:
                    manifest = json.load(f)
            except (OSError, json.JSONDecodeError):
                manifest = {}
        for rel_out in (manifest or {}).values():
            if isinstance(rel_out, str):
                path = os.path.join(out_root, rel_out)
                if os.path.isfile(path):
                    copies.add(path)
        path = os.path.join(out_root, TAGS_CSV_NAME)
        kept = load_tags_csv(path)
        again = {os.path.abspath(item) for item in reread or ()}
        rows = []
        for copy in sorted(copies):
            record, entry = records.get(copy), entries.get(copy)
            previous = kept.get(copy)
            fresh = copy in again
            # Un fichier déjà décrit n'est pas relu : le cache, l'index et la
            # ligne précédente (piste comprise) suffisent.
            tags = {} if previous is not None and not fresh \
                else read_copy_tags(copy)
            rows.append(tags_csv_row(copy, record, entry, previous, tags,
                                     fresh))
        tmp = path + ".tmp"
        # BOM UTF-8 et séparateur « ; » : Excel et LibreOffice en français
        # ouvrent le fichier directement.
        with open(tmp, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f, delimiter=";", lineterminator="\r\n")
            writer.writerow(TAGS_CSV_COLUMNS)
            writer.writerows(rows)
        os.replace(tmp, path)
    except OSError as e:
        log(f"(tags.csv non écrit : {e})")
        return ""
    log(f"Balises : {len(rows)} copie(s) dans {TAGS_CSV_NAME}")
    return path


def _read_retry_report(report_path: str) -> dict:
    try:
        with open(report_path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        sys.exit(f"Rapport de reprise illisible ({report_path}) : {e}")


def load_retry(report_path: str, stage: str) -> set:
    """Chemins à reprendre : les échecs d'un rapport précédent, même étape."""
    wanted = set()
    for item in _read_retry_report(report_path).get("failures") or []:
        if not isinstance(item, dict) or item.get("stage") != stage:
            continue
        key = item.get("output") if stage == "identify" else item.get("source")
        if key:
            wanted.add(key)
    return wanted


def load_pending_outputs(report_path: str) -> set:
    """Copies du rapport précédent aux métadonnées incomplètes (année/genre).

    Ce sont des chemins de sortie : `identify` les prend tels quels, `compress`
    remonte à leur source par le manifeste.
    """
    wanted = set()
    for item in _read_retry_report(report_path).get("meta_pending") or []:
        if isinstance(item, dict) and item.get("output"):
            wanted.add(item["output"])
    return wanted


def write_manifest_atomic(manifest_path: str, manifest: dict,
                          lock=None) -> None:
    """Écrit le manifeste d'un bloc : tmp + os.replace, jamais de fichier
    tronqué si l'écriture est interrompue (Ctrl-C, disque plein)."""
    if lock is None:
        snapshot = dict(manifest)
    else:
        with lock:
            snapshot = dict(manifest)
    tmp_manifest = manifest_path + ".tmp"
    with open(tmp_manifest, "w", encoding="utf-8") as f:
        json.dump(snapshot, f, indent=1, ensure_ascii=False)
    os.replace(tmp_manifest, manifest_path)


def cleanup_partials(out_root: str) -> int:
    """Supprime les « *.part » laissés par un passage tué (kill -9, coupure).

    Un `convert_to_ogg` interrompu nettoie son fichier temporaire, mais un
    arrêt brutal ne le peut pas : ces morceaux ne servent plus à rien et
    peuvent peser lourd. Seul le dossier de sortie est parcouru.
    """
    removed = 0
    for dirpath, dirnames, filenames in os.walk(out_root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for fn in filenames:
            if not fn.endswith(".part"):
                continue
            try:
                os.remove(os.path.join(dirpath, fn))
                removed += 1
            except OSError:
                pass
    return removed


def find_orphans(src_root: str, out_root: str, manifest: dict):
    """Copies de sortie sans source, et entrées de manifeste périmées.

    Une copie appartient à une source du même dossier relatif et de même nom
    sans extension (`Titre.ogg` ← `Titre.flac`, `Titre.mp3`…). Si aucun de ces
    candidats n'existe, la source a disparu : la copie est orpheline.
    """
    orphan_copies: list = []
    for dirpath, dirnames, filenames in os.walk(out_root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        rel_dir = os.path.relpath(dirpath, out_root)
        if rel_dir == ".":
            rel_dir = ""
        for fn in sorted(filenames):
            stem, ext = os.path.splitext(fn)
            if ext[1:].lower() not in SUPPORTED_EXTENSIONS:
                continue
            alive = any(
                os.path.exists(os.path.join(src_root, rel_dir, f"{stem}.{e}"))
                for e in SUPPORTED_EXTENSIONS)
            if not alive:
                orphan_copies.append(os.path.join(rel_dir, fn) if rel_dir else fn)
    orphan_entries = sorted(
        rel_src for rel_src in manifest
        if not os.path.exists(os.path.join(src_root, rel_src)))
    return orphan_copies, orphan_entries


def prune_outputs(src_root: str, out_root: str, manifest: dict,
                  delete: bool = False) -> dict:
    """Liste — et sur demande explicite supprime — les copies sans source.

    Par défaut (`delete=False`, donc `--dry-run`) le dossier de sortie n'est
    pas modifié du tout. Les suppressions ne visent que des chemins sous le
    dossier de sortie ; les originaux ne sont jamais touchés.
    """
    copies, entries = find_orphans(src_root, out_root, manifest)
    log(f"\nNettoyage : {len(copies)} copie(s) sans source, "
        f"{len(entries)} entrée(s) de manifeste orpheline(s)")
    for rel in copies[:50]:
        log(f"    copie orpheline : {rel}")
    if len(copies) > 50:
        log(f"    … {len(copies) - 50} autre(s)")
    for rel in entries[:50]:
        log(f"    source disparue : {rel}")
    if len(entries) > 50:
        log(f"    … {len(entries) - 50} autre(s)")
    if not delete:
        if copies or entries:
            log("    (rien supprimé : relancer avec --prune-delete)")
        return {"copies": copies, "manifest_entries": entries,
                "deleted": False}

    out_real = os.path.realpath(out_root)
    src_real = os.path.realpath(src_root)
    removed = 0
    for rel in copies:
        path = os.path.realpath(os.path.join(out_root, rel))
        if not path.startswith(out_real + os.sep) \
                or path.startswith(src_real + os.sep):
            continue                     # jamais hors du dossier de sortie
        try:
            os.remove(path)
            removed += 1
        except OSError as e:
            log(f"    (non supprimé : {rel} — {e})")
    for rel in entries:
        manifest.pop(rel, None)
    write_manifest_atomic(os.path.join(out_root, MANIFEST_NAME), manifest)
    log(f"    {removed} copie(s) supprimée(s), "
        f"{len(entries)} entrée(s) retirée(s) du manifeste")
    return {"copies": copies, "manifest_entries": entries, "deleted": True}


# Le même morceau peut exister dans plusieurs formats dans un dossier
# (« Titre.flac » + « Titre.mp3 », fréquent après un premier rip lossless).
# Une seule source est convertie — la plus fidèle — et les autres sont sautées,
# comptées dans le résumé : jamais supprimées, jamais réencodées en double.
# Entre formats sans perte, FLAC passe avant ALAC, qui passe avant WAV.
_LOSSLESS_EXT_RANK = {"flac": 3, "alac": 2, "wav": 1, "riff": 1, "bwf": 1}


def pick_duplicate(candidates: list) -> list:
    """Ordonne les sources d'un même morceau, la meilleure en premier.

    candidates : (path, ext, lossless, kbps). Sans perte devant les formats
    avec perte, puis FLAC/ALAC/WAV, puis débit le plus élevé, puis le chemin
    (pour que deux exécutions choisissent toujours la même source).
    """
    def sort_key(candidate):
        path, ext, lossless, kbps = candidate
        if lossless:
            return (0, -_LOSSLESS_EXT_RANK.get(ext, 0), path)
        try:
            rate = float(kbps or 0)
        except (TypeError, ValueError):
            rate = 0.0
        return (1, -rate, path)

    return sorted(candidates, key=sort_key)


def find_duplicate_stems(files, probe_fn=None) -> dict:
    """{source écartée: source gardée} pour les morceaux présents en
    plusieurs formats dans un même dossier.

    Un groupe = (dossier relatif, nom sans extension, casse ignorée). Seuls
    les groupes qui contiennent vraiment plusieurs extensions sont sondés, et
    seulement pour départager deux formats avec perte : les fichiers uniques
    ne coûtent aucune analyse supplémentaire.
    """
    probe_fn = probe_fn or ffprobe_json
    groups: dict = {}
    for src, rel_dir, stem, ext in files:
        groups.setdefault((rel_dir, stem.casefold()), []).append((src, rel_dir, stem, ext))

    losers: dict = {}
    for items in groups.values():
        if len(items) < 2:
            continue
        candidates = []
        for src, _rel_dir, _stem, ext in items:
            probe = {} if ext in LOSSLESS_EXTENSIONS else probe_fn(src)
            lossless = ext in LOSSLESS_EXTENSIONS or is_lossless(src, ext, probe)
            kbps = 0.0
            if not lossless:
                try:
                    kbps = float(probe.get("format", {}).get("bit_rate") or 0)
                except (TypeError, ValueError, AttributeError):
                    kbps = 0.0
            candidates.append((src, ext, lossless, kbps))
        ordered = pick_duplicate(candidates)
        keeper = ordered[0][0]
        for src, _ext, _lossless, _kbps in ordered[1:]:
            losers[src] = keeper
    return losers


def default_jobs() -> int:
    """Parallélisme par défaut : un cœur laissé libre pour la machine."""
    try:
        cpus = os.cpu_count() or 1
    except NotImplementedError:      # pragma: no cover — plateforme exotique
        cpus = 1
    return max(1, cpus - 1)


# ----------------------------------------------------------------------------
# ReplayGain — same math as ReplayGain.kt
# ----------------------------------------------------------------------------

class RgCache:
    """Cache JSON des analyses ReplayGain, robuste aux exécutions parallèles.

    - enveloppe versionnée `{"version": 1, "entries": …}` (l'ancien format
      plat reste lisible) ;
    - un fichier illisible est mis de côté en `.bad` au lieu d'être vidé en
      silence (on saura pourquoi le cache ne sert plus) ;
    - à l'écriture, les entrées écrites entre-temps par une autre instance
      sont fusionnées au lieu d'être écrasées ;
    - purge optionnelle des entrées trop vieilles (`max_age_days`).
    """

    VERSION = 1
    MAX_AGE_DAYS = 30

    def __init__(self, path: str, max_age_days=None):
        self.path = path
        self.max_age_days = max_age_days
        self.data: dict = {}
        self.error = ""
        self.dirty = False
        self.dropped: set = set()     # clés retirées (ne pas ressusciter)
        # Plusieurs encodages en parallèle lisent et écrivent le cache.
        self.lock = threading.Lock()
        self._load()

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                raw = json.load(f)
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError) as e:
            self._quarantine(e)
            return
        if isinstance(raw, dict) and isinstance(raw.get("entries"), dict):
            self.data = raw["entries"]
        elif isinstance(raw, dict):
            self.data = raw          # ancien format plat : repris tel quel
        else:
            self._quarantine(ValueError("format inattendu"))

    def _quarantine(self, reason) -> None:
        """Met un cache illisible de côté : rien n'est perdu sans trace."""
        bad = self.path + ".bad"
        try:
            os.replace(self.path, bad)
            self.error = f"cache illisible, conservé en {os.path.basename(bad)}"
        except OSError:
            self.error = (f"cache illisible "
                          f"({reason.__class__.__name__}), ignoré")

    def key(self, src: str) -> str:
        st = os.stat(src)
        return f"{os.path.realpath(src)}::{st.st_size}::{int(st.st_mtime)}"

    def remap_path(self, old: str, new: str) -> int:
        """Suit un fichier renommé : seule la tête de clé change.

        Un `rename` ne touche ni la taille ni la date, donc la fin de la clé
        (`::taille::mtime`) reste valable : aucune analyse n'est rejouée.
        """
        old_prefix = os.path.realpath(old) + "::"
        new_prefix = os.path.realpath(new) + "::"
        with self.lock:
            moved = [(key, value) for key, value in self.data.items()
                     if key.startswith(old_prefix)]
            for key, value in moved:
                self.data.pop(key, None)
                self.data[new_prefix + key[len(old_prefix):]] = value
                # Sans cela, `save()` récupère l'ancienne clé du disque par sa
                # fusion : le cache garderait deux entrées pour un fichier.
                self.dropped.add(key)
                self.dirty = True
            return len(moved)

    def forget(self, src: str) -> bool:
        """Oublie les entrées d'un fichier, quel que soit son état passé.

        Une copie retaguée garde un cache périmé (clé taille/mtime) : le
        retaggage doit pouvoir la faire réidentifier sans attendre la purge
        des 30 jours.
        """
        prefix = os.path.realpath(src) + "::"
        with self.lock:
            keys = [key for key in self.data if key.startswith(prefix)]
            for key in keys:
                self.data.pop(key, None)
                self.dropped.add(key)
            if keys:
                self.dirty = True
            return bool(keys)

    def get(self, src: str):
        with self.lock:
            return self.data.get(self.key(src))

    def put(self, src: str, gain: float, peak: float):
        with self.lock:
            self.data[self.key(src)] = {"gain": round(gain, 6),
                                        "peak": round(peak, 6),
                                        "at": int(time.time())}
            self.dirty = True

    def _prune(self, entries: dict) -> dict:
        if not self.max_age_days:
            return entries
        limit = time.time() - self.max_age_days * 86400
        return {k: v for k, v in entries.items()
                if not isinstance(v, dict) or float(v.get("at") or limit) >= limit}

    def save(self):
        with self.lock:
            if not self.dirty:
                return
            entries = self.data
            # Fusion : une autre instance a pu écrire depuis notre chargement
            # (deux GUI ouverts) — ses entrées ne doivent pas disparaître.
            try:
                with open(self.path, encoding="utf-8") as f:
                    disk = json.load(f)
                disk_entries = disk.get("entries") if isinstance(disk, dict) else None
            except (OSError, json.JSONDecodeError):
                disk_entries = None
            if isinstance(disk_entries, dict):
                merged = dict(disk_entries)
                merged.update(entries)
                entries = merged
            # Une entrée retirée en mémoire ne doit pas revenir du disque par
            # la fusion (retaggage : l'ancienne clé taille/mtime est morte).
            for stale in self.dropped:
                entries.pop(stale, None)
            entries = self._prune(entries)
            tmp = self.path + ".tmp"
            try:
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump({"version": self.VERSION, "entries": entries}, f)
                os.replace(tmp, self.path)
            except OSError as e:
                self.error = f"cache non écrit : {e}"
                return
            self.data = entries
            self.dirty = False
            self.dropped.clear()


class TaggedIndex:
    """Index « déjà taguée » : quelle copie porte déjà ses balises.

    Une entrée est validée par la taille et la date de la copie : réécrite,
    elle change de clé et ses balises sont relues. `pending` rappelle les
    champs que MusicBrainz n'a pas fournis (année, genre) — une copie
    incomplète mais à jour n'est alors pas relue non plus, elle est écartée
    par `identify` sans ouvrir le fichier.
    """

    def __init__(self, path: str):
        self.path = path
        self.data: dict = {}
        self.dirty = False
        self.lock = threading.Lock()
        try:
            with open(path, encoding="utf-8") as f:
                raw = json.load(f)
        except (OSError, json.JSONDecodeError):
            raw = {}
        if not isinstance(raw, dict) or raw.get("version") != TAGGED_INDEX_VERSION:
            # Index d'une règle précédente : ses verdicts « complète » ne
            # valent plus, il sera réécrit par le passage en cours (dirty).
            # Une absence de correspondance, elle, ne dépend pas des règles de
            # balises : elle est conservée (et recoupée par taille/date).
            entries = (raw.get("entries") if isinstance(raw, dict) else None)
            self.data = {key: value for key, value
                         in (entries or {}).items()
                         if isinstance(value, dict) and value.get("no_match")}
            self.dirty = True
            return
        entries = raw.get("entries")
        if isinstance(entries, dict):
            self.data = entries

    def state(self, copy_path: str):
        """Entrée encore valable pour ce fichier (taille et date identiques)."""
        with self.lock:
            entry = self.data.get(copy_path)
        if not isinstance(entry, dict):
            return None
        try:
            st = os.stat(copy_path)
        except OSError:
            return None
        if (st.st_size != entry.get("size")
                or int(st.st_mtime) != entry.get("mtime")):
            return None
        return entry

    def entries(self) -> dict:
        """Entrées encore valables (taille et date identiques), par copie.

        Sert au taggage manuel : une copie dont l'entrée de cache a été purgée
        (30 jours) reste connue par son index, avec l'artiste et les champs
        `pending` du dernier passage.
        """
        with self.lock:
            snapshot = dict(self.data)
        valid: dict = {}
        for copy_path, entry in snapshot.items():
            if not isinstance(entry, dict):
                continue
            try:
                st = os.stat(copy_path)
            except OSError:
                continue
            if (st.st_size != entry.get("size")
                    or int(st.st_mtime) != entry.get("mtime")):
                continue
            valid[copy_path] = entry
        return valid

    def mark(self, copy_path: str, pending, artist: str = "", *,
             no_match=None) -> None:
        """Enregistre l'état d'une copie après vérification de ses balises.

        `artist` sert à la liste des artistes exclus : la comparer depuis
        l'index évite une lecture de balises par copie et par passage.
        `no_match` date une absence de correspondance AcoustID : la copie
        n'est réinterrogée qu'après NO_MATCH_RETRY_DAYS.
        """
        try:
            st = os.stat(copy_path)
        except OSError:
            return
        entry = {"size": st.st_size, "mtime": int(st.st_mtime),
                 "pending": [str(field) for field in pending or ()],
                 "artist": str(artist or ""), "at": int(time.time())}
        if no_match is not None:
            entry["no_match"] = int(no_match)
        with self.lock:
            self.data[copy_path] = entry
            self.dirty = True

    def remap_path(self, old: str, new: str) -> bool:
        """Suit une copie renommée (même taille, même date : rien à relire)."""
        with self.lock:
            entry = self.data.pop(old, None)
            if entry is None:
                return False
            self.data[new] = entry
            self.dirty = True
            return True

    def forget(self, copy_path: str) -> bool:
        """Retire une copie de l'index : elle sera relue au prochain passage."""
        with self.lock:
            removed = self.data.pop(copy_path, None) is not None
            if removed:
                self.dirty = True
            return removed

    def save(self) -> None:
        with self.lock:
            if not self.dirty:
                return
            # Une copie supprimée ne doit pas garder son entrée pour toujours.
            entries = {k: v for k, v in self.data.items()
                       if os.path.exists(k)}
            tmp = self.path + ".tmp"
            try:
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump({"version": TAGGED_INDEX_VERSION,
                               "entries": entries}, f)
                os.replace(tmp, self.path)
            except OSError:
                return
            self.data = entries
            self.dirty = False


class LookupCache(RgCache):
    """Résultat d'identification déjà obtenu pour un fichier (clé = chemin,
    taille, mtime) : l'empreinte et les requêtes AcoustID/MusicBrainz ne sont
    pas rejouées. Les pochettes ne sont pas stockées (trop lourdes en JSON),
    seul l'identifiant de groupe l'est, pour la retélécharger au besoin.
    Les entrées non réutilisées depuis MAX_AGE_DAYS sont oubliées au passage.
    """

    def __init__(self, path: str):
        super().__init__(path, max_age_days=RgCache.MAX_AGE_DAYS)

    def get(self, src: str):
        with self.lock:
            record = self.data.get(self.key(src))
            return record if isinstance(record, dict) else None

    def records(self) -> dict:
        """Résultats valides par chemin de copie (aucun fichier relu)."""
        with self.lock:
            return {key.rsplit("::", 2)[0]: value
                    for key, value in self.data.items()
                    if isinstance(value, dict)}

    def sweep(self) -> int:
        """Oublie les entrées dont le fichier a disparu ou a changé de
        taille/mtime (anciennes clés laissées par des copies retaguées avant
        la purge, fichiers supprimés depuis)."""
        with self.lock:
            stale = []
            for key in list(self.data):
                # La clé est « chemin::taille::mtime » : couper au DERNIER
                # « :: » ne donnerait qu'un chemin bidon (« …/x.ogg::123 »)
                # et jetterait toutes les entrées valides à chaque passage.
                src = key.rsplit("::", 2)[0]
                try:
                    if not src or not os.path.isfile(src) \
                            or self.key(src) != key:
                        stale.append(key)
                except OSError:
                    stale.append(key)
            for key in stale:
                self.data.pop(key, None)
                self.dropped.add(key)
            if stale:
                self.dirty = True
            return len(stale)

    def put(self, src: str, record: dict, *, drop_key: str = ""):
        with self.lock:
            stored = dict(record)
            stored["at"] = int(time.time())
            key = self.key(src)
            self.data[key] = stored
            # Une copie retaguée change de taille/mtime : sa clé change, et
            # l'ancienne entrée ne serait plus jamais retrouvée (elle ne
            # pourrirait dans le cache que jusqu'à la purge des 30 jours).
            if drop_key and drop_key != key:
                self.data.pop(drop_key, None)
                self.dropped.add(drop_key)
            self.dirty = True


META_FIELDS = ("year", "genre")


def first_tag_text(value) -> str:
    """Première valeur texte d'un champ mutagen (str, liste, tuple ou None)."""
    if isinstance(value, (list, tuple)):
        value = value[0] if value else ""
    return str(value or "").strip()


def fold(text: str) -> str:
    """Texte comparable : minuscules, sans accents, espaces normalisés."""
    text = unicodedata.normalize("NFKD", str(text or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return " ".join(text.casefold().split())


def normalize_artist(name: str) -> str:
    """Nom comparable : minuscules, sans accents, espaces normalisés."""
    return fold(name)


def artist_names(tags) -> list:
    """Artistes portés par des balises (artist, puis albumartist)."""
    names = []
    for key in ("artist", "albumartist", "album artist"):
        value = read_field(tags, key)
        items = value if isinstance(value, (list, tuple)) else [value]
        for item in items:
            text = str(item or "").strip()
            if text and text not in names:
                names.append(text)
    return names


def file_artist_names(path: str) -> list:
    """Artistes d'un fichier d'après ses balises (liste vide si aucune)."""
    try:
        audio = MutagenFile(path, easy=True)
        tags = audio.tags if audio is not None else None
    except (MutagenError, OSError):
        return []
    return artist_names(tags) if tags else []


def ignored_artist(path: str, names=(), fallback: str = "",
                   known_artist=None) -> str:
    """Artiste exclu de l'identification, sinon "".

    L'artiste est lu sur la copie ; si elle n'a aucune balise (copie neuve dont
    le taggage a échoué), `fallback` — l'original via le manifeste — fait foi.
    Aucune empreinte ni requête n'est faite pour ces copies : elles restent
    telles quelles.

    `known_artist` (artiste lu dans l'index) évite d'ouvrir la copie ; une
    valeur vide reste une vraie réponse (l'index dit qu'il n'y a pas
    d'artiste), seul `None` déclenche la lecture.
    """
    wanted = {normalize_artist(name) for name in names or ()}
    if not wanted:
        return ""
    if known_artist is not None:
        return known_artist if normalize_artist(known_artist) in wanted else ""
    for candidate in (path, fallback):
        if not candidate:
            continue
        for name in file_artist_names(candidate):
            if normalize_artist(name) in wanted:
                return name
    return ""


def source_year_genre(src: str) -> tuple:
    """Année et genre déjà portés par l'original (aucune requête réseau)."""
    if not src:
        return "", ""
    try:
        audio = MutagenFile(src, easy=True)
        tags = audio.tags if audio is not None and audio.tags else {}
    except (MutagenError, OSError):
        return "", ""
    year = first_tag_text(read_field(tags, "date") or read_field(tags, "year"))
    year = year[:4] if len(year) >= 4 and year[:4].isdigit() else ""
    genre = first_tag_text(read_field(tags, "genre"))
    return year, "" if is_unusable_genre(genre) else genre


def tags_up_to_date(tags, desired: dict) -> bool:
    """Vrai quand chaque champ utile est déjà écrit tel quel dans la copie."""
    for key, value in desired.items():
        value = str(value or "").strip()
        if not value:
            continue
        if first_tag_text(read_field(tags, key)) != value:
            return False
    return True


def has_embedded_cover(path: str) -> bool:
    """La copie porte-t-elle déjà une pochette ? (inutile d'en télécharger)"""
    ext = os.path.splitext(path)[1].lower().lstrip(".")
    try:
        if ext == "flac":
            return bool(FLAC(path).pictures)
        if ext in {"mp3", "mp2"}:
            return any(key.startswith("APIC") for key in (ID3(path) or {}))
        if ext in {"m4a", "m4b", "m4p", "m4r", "mp4"}:
            audio = MutagenFile(path)
            return bool(audio is not None and audio.get("covr"))
        return bool(OggOpus(path).get("metadata_block_picture"))
    except (MutagenError, OSError):
        return False


def cover_matches(path: str, cover: bytes) -> bool:
    """Vrai si la copie porte déjà exactement cette pochette."""
    try:
        pics = OggOpus(path).get("metadata_block_picture") or []
        if not pics:
            return False
        return Picture(base64.b64decode(pics[0])).data == cover
    except (MutagenError, OSError, ValueError, TypeError):
        return False


def missing_fields(record: dict) -> list:
    """Statut par champ : ce que MusicBrainz n'a pas encore fourni.

    Un genre placeholder (« Inconnu », « unknown »…) ne compte pas comme
    fourni : c'est un champ vide déguisé, et le traiter comme rempli
    condamnait la copie à ne plus jamais être retentée.
    """
    return [field for field in META_FIELDS
            if not str(record.get(field) or "").strip()
            or (field == "genre" and is_unusable_genre(record.get(field)))]


def meta_retry_due(record: dict, now=None) -> bool:
    """Une reprise n'est due que lorsque le backoff entre runs est écoulé."""
    current = time.time() if now is None else now
    return float(record.get("meta_next_try") or 0) <= current


def no_match_due(record: dict, now=None) -> bool:
    """Une absence de correspondance mémorisée est-elle périmée ?

    Faux tant que le délai n'est pas écoulé : la copie n'est alors ni
    empreintée ni interrogée. Vrai (donc nouvel essai) au-delà.
    """
    current = time.time() if now is None else now
    return float(record.get("no_match") or 0) + NO_MATCH_RETRY_SEC <= current


def delta_text(delta) -> str:
    """« 1.4 s », ou « ? » quand MusicBrainz n'annonce aucune durée.

    L'écart de durées est un flottant calculé en secondes : l'afficher brut
    donnait « Δ1.3600000000000136s » pour un simple arrondi.
    """
    try:
        value = float(delta)
    except (TypeError, ValueError):
        return "?"
    return "?" if value >= 10 ** 6 else f"{value:.1f} s"


def tags_match_entry(path: str, entry: dict, tagged=None) -> bool:
    """Les balises de la copie portent-elles déjà tout ce que le cache sait ?

    Vrai pour une copie qu'on ne peut plus compléter : elle affiche le
    résultat connu et seuls des champs que MusicBrainz n'a pas (année, genre)
    manquent. La réécrire ou retélécharger sa pochette ne changerait rien.
    Avec `tagged` (index disque), la réponse vient de l'index quand il décrit
    encore cette copie — aucune balise relue.
    """
    if tagged is not None:
        state = tagged.state(path)
        if (state is not None
                and list(state.get("pending") or []) == missing_fields(entry)):
            return True
    try:
        audio = MutagenFile(path, easy=True)
        tags = (audio.tags or {}) if audio is not None else {}
    except (MutagenError, OSError, TypeError, AttributeError):
        return False
    return tags_up_to_date(tags, {
        "title": entry.get("title") or "",
        "artist": entry.get("artist") or "",
        "album": entry.get("album") or "",
        "date": entry.get("year") or "",
        "genre": entry.get("genre") or "",
    })


def meta_pending_entry(name: str, entry: dict):
    """Ligne de rapport pour une copie à qui il manque encore des champs."""
    pending = missing_fields(entry)
    if not pending:
        return None
    return {"output": name, "fields": pending,
            "next_try": int(entry.get("meta_next_try") or 0),
            "attempts": int(entry.get("meta_attempts") or 0)}


def mark_meta_retry(record: dict) -> dict:
    """Après une reprise : champs encore manquants et prochain rendez-vous."""
    record["pending"] = missing_fields(record)
    if record["pending"]:
        attempts = int(record.get("meta_attempts") or 0) + 1
        delay = min(META_RETRY_BASE_SEC * 2 ** (attempts - 1),
                    META_RETRY_MAX_SEC)
        record["meta_attempts"] = attempts
        record["meta_next_try"] = int(time.time() + delay)
    else:
        record.pop("meta_attempts", None)
        record.pop("meta_next_try", None)
    return record


def measure_replaygain(src: str) -> tuple:
    """Whole-track (RMS, peak) in s16 units, native rate/channels.

    Mirrors the app: mean of the per-channel mean-square energies, peak is
    the global maximum absolute sample.
    """
    cmd = ["ffmpeg", "-v", "error", "-i", src, "-map", "0:a:0",
           "-c:a", "pcm_s16le", "-f", "s16le", "-"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            creationflags=_subprocess_flags())
    sq_sum = 0.0
    sample_count = 0
    peak = 0
    channels = None
    try:
        while True:
            chunk = proc.stdout.read(1 << 20)
            if not chunk:
                break
            arr = np.frombuffer(chunk, dtype=np.int16)
            usable = (len(arr) // 2) * 2
            if usable == 0:
                continue
            arr = arr[:usable].astype(np.float64)
            peak = max(peak, int(np.max(np.abs(arr[:usable].astype(np.int32)))))
            if channels is None:
                channels = 2  # refined below via ffprobe if needed
            sq_sum += float(np.sum(arr * arr))
            sample_count += usable
    finally:
        proc.stdout.close()
        proc.wait()
    if proc.returncode != 0 or sample_count == 0 or channels is None:
        err = proc.stderr.read().decode(errors="replace")[:200]
        raise RuntimeError(f"decode failed: {err}")
    # Interleaved stereo assumed for the mean-of-energies; multi-channel
    # files average the same way in the app (per-channel energies, meaned).
    mean_sq_per_sample = sq_sum / sample_count
    rms = (mean_sq_per_sample * channels) ** 0.5  # per-channel energy mean
    return rms, peak


def compute_gain(rms: float, peak: float) -> float:
    """ReplayGain.kt computeGain: loudness target, anti-clip, clamps."""
    if rms <= 0:
        return 1.0
    by_loudness = RG_REFERENCE_RMS / rms
    by_clip = (32767.0 * CLIP_GUARD) / peak if peak > 0 else float("inf")
    return max(MIN_GAIN, min(MAX_GAIN, min(by_loudness, by_clip)))


# ----------------------------------------------------------------------------
# Conversion
# ----------------------------------------------------------------------------

def convert_to_ogg(src: str, dst_tmp: str, kbps: int):
    """Decode -> libopus Ogg. Tags/cover are copied afterwards by mutagen."""
    # -map_metadata -1: without it ffmpeg copies EVERY source comment into the
    # new file, and mutagen then adds the contract's canonical spelling next to
    # it — that is where `publisher`+`label`, `album artist`+`albumartist`,
    # `description`+`comment` and a dozen MP3-only frames (TLEN, CDBB DISCID,
    # PERFORMER…) came from. The output must carry exactly what the tag writer
    # decides (TAG_CONTRACT §8.2).
    # -vbr constrained: VBR quality while the bitrate stays at the target —
    # `-vbr on` (ffmpeg's default) overshoots 128k by 14..25% on dense music
    # (measured), `-vbr off` (CBR) is no better and wastes bits on silence.
    # -application audio: tuned for "faithfulness to the input" (music), not
    # speech (voip). Frame duration stays the default 20 ms: 40/60 ms measured
    # the same but restrict the codec's mode choices for music transients.
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", src, "-map", "0:a:0",
           "-map_metadata", "-1", "-vn", "-c:a", "libopus", "-b:a", f"{kbps}k",
           "-vbr", "constrained", "-application", "audio",
           "-f", "ogg", dst_tmp]
    r = subprocess.run(cmd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace",
                       creationflags=_subprocess_flags())
    if r.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {r.stderr[-300:]}")


def dedupe(values):
    seen, out = set(), []
    for v in values:
        if v not in seen:
            seen.add(v)
            out.append(v)
    return out


def _tag_values(val) -> list:
    """Normalize one source value into the list written to the Opus copy.

    TAG_CONTRACT §9: trim only — a value stays a value. No ';' splitting, no
    dedupe, no reformatting: Android copies fields verbatim, and any transform
    here is a guaranteed divergence between the two pipelines.
    """
    if val is None:
        return []
    if isinstance(val, (list, tuple)):
        items = list(val)
    else:
        # mutagen ID3 frames carry their text in `.text`, not in `str(frame)`.
        text = getattr(val, "text", None)
        items = list(text) if isinstance(text, (list, tuple)) else [val]
    out = []
    for item in items:
        s = str(item).strip()
        if s:
            out.append(s)
    return out


def _source_comments(src: str) -> dict:
    """Source tags as stored, lowercased keys (TAG_CONTRACT §3.4).

    ffprobe renames ALBUMARTIST/TRACKNUMBER/DISCNUMBER to its own spelling and
    collapses two spellings of one field into whichever it read last — a value
    is silently lost. mutagen reads the comment block as stored (every spelling
    survives), which is what the alias table and the verbatim copy need. Keys
    come back lowercased, the spelling the contract writes (§8.1).
    """
    try:
        mf = MutagenFile(src)
    except Exception:
        return {}
    tags = getattr(mf, "tags", None) if mf is not None else None
    if tags is None or not hasattr(tags, "keys"):
        return {}
    out = {}
    for k in tags.keys():
        try:
            values = _tag_values(tags[k])
        except Exception:
            continue
        if values:
            out[str(k).strip().lower()] = values
    return out


def _source_picture(src: str):
    """First embedded artwork of *src*, as raw bytes (TAG_CONTRACT §6).

    Straight copy of the bytes already sitting in the file: no decode, no
    re-encode, no temp file.
    """
    try:
        mf = MutagenFile(src)
    except Exception:
        return None
    if mf is None:
        return None
    pictures = getattr(mf, "pictures", None) or []
    if pictures:
        data = getattr(pictures[0], "data", None)
        if data:
            return bytes(data)
    tags = getattr(mf, "tags", None)
    if tags is None:
        return None
    # FLAC / Ogg: METADATA_BLOCK_PICTURE comment
    try:
        raw = tags.get("metadata_block_picture") if hasattr(tags, "get") else None
        if raw:
            pic = Picture(base64.b64decode(raw[0]))
            if pic.data:
                return bytes(pic.data)
    except Exception:
        pass
    # ID3: APIC
    try:
        artwork = tags.getall("APIC") if hasattr(tags, "getall") else []
        if artwork and artwork[0].data:
            return bytes(artwork[0].data)
    except Exception:
        pass
    return None


def _picture_via_ffmpeg(src: str, src_probe: dict):
    """Last resort for an attached picture mutagen cannot see (§6).

    Kept as a fallback only: `ffmpeg -frames:v 1` re-encodes the image, so it
    must never run on a source whose artwork mutagen can read.
    """
    for st in src_probe.get("streams", []):
        if st.get("codec_type") == "video" and st.get("disposition", {}).get("attached_pic"):
            pic_file = os.path.join(_TMP_DIR, f"st_cover_{os.getpid()}.jpg")
            r = subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-i", src,
                 "-map", f"0:{st['index']}", "-frames:v", "1", pic_file],
                capture_output=True, creationflags=_subprocess_flags())
            if r.returncode == 0 and os.path.getsize(pic_file) > 0:
                with open(pic_file, "rb") as fh:
                    data = fh.read()
                try:
                    os.remove(pic_file)
                except OSError:
                    pass
                return data
            try:
                os.remove(pic_file)
            except OSError:
                pass
            return None
    return None


# Source spelling (lowercase) → contract canonical key (TAG_CONTRACT §3.2,
# plus the extra ID3 frames Android's FieldKey list maps onto the same
# fields — see §11). Every write path goes through this table, so two
# spellings can never produce two keys (§8.2).
_ALIASES = {
    # Vorbis / generic spellings (§3.2)
    "album_artist": "albumartist",
    "album artist": "albumartist",
    "track": "tracknumber",
    "disc": "discnumber",
    "publisher": "label",           # §12 décision 1 : `label`, jamais les deux
    "year": "date",
    "originaldate": "date",
    "description": "comment",
    "catalog number": "catalognumber",
    # ID3 frame ids (§3.2)
    "trck": "tracknumber",
    "tpos": "discnumber",
    "tpub": "label",
    "tyer": "date",
    "tdrc": "date",
    "tcon": "genre",
    "tcom": "composer",
    "comm": "comment",
    "tbpm": "bpm",
    "tcop": "copyright",
    "unsy": "lyrics",
    "talb": "album",
    "tpe1": "artist",
    "tit2": "title",
    # Extra ID3 frames jaudiotagger routes through the same FieldKeys on
    # Android (§11) — without these the value would be dropped on Linux
    # only, e.g. TSRC → isrc (measured on `11. Chicago`, §12).
    "tpe2": "albumartist",
    "tsrc": "isrc",
    "uslt": "lyrics",
    "totaltracks": "tracktotal",
    "totaldiscs": "disctotal",
}

# Exactly what OpusTags.STANDARD_KEYS writes for an ID3-style source: an
# MP3 copy must carry the same (closed) key set as the Android one — no
# TIT1/TIT3/TPE3/MCDI frame may leak through (§4).
_ID3_WRITABLE = {
    "title", "artist", "album", "albumartist", "date", "genre", "tracknumber",
    "tracktotal", "discnumber", "disctotal", "composer", "comment", "bpm",
    "isrc", "copyright", "lyrics", "label", "catalognumber", "barcode",
    "encoder",
}


# Canonical key → ID3 frame, the reverse of the §3.2 table: identify writes
# title/artist/album/date/genre whatever the container. mutagen only ships its
# easy ("title") interface for SOME containers: an MP3 or an Ogg/Opus copy
# takes `audio["title"] = …`, but a WAVE/AIFF/AAC copy comes back frame-based,
# where the very same line raises TypeError("… not a Frame instance"). Both
# the write path and the readers below go through this table instead of
# trusting the wrapper class.
_ID3_FRAME_FOR = {
    "title": "TIT2",
    "artist": "TPE1",
    "album": "TALB",
    "date": "TDRC",
    "genre": "TCON",
    "albumartist": "TPE2",
    "tracknumber": "TRCK",
    "discnumber": "TPOS",
    "composer": "TCOM",
    "bpm": "TBPM",
    "isrc": "TSRC",
    "copyright": "TCOP",
    "label": "TPUB",
    "comment": "COMM",
    "lyrics": "USLT",
    "catalognumber": "TXXX:CATALOGNUMBER",
    "barcode": "TXXX:BARCODE",
}
_ID3_WRITE_FRAMES = {
    "title": TIT2,
    "artist": TPE1,
    "album": TALB,
    "date": TDRC,
    "genre": TCON,
}


def read_field(tags, key: str):
    """Read one canonical field (`title`, `artist`, …) from any container.

    The easy interface is not universal: a `.mp3` whose content is actually
    RIFF (common in "Pour lecteur MP3" folders) reports its title as `TIT2`,
    never as `title`, so the §3.2 frame spelling is tried as well.
    """
    if tags is None or not hasattr(tags, "get"):
        return None
    value = tags.get(key)
    if value is None and key in _ID3_FRAME_FOR:
        value = tags.get(_ID3_FRAME_FOR[key])
    return value


def write_fields(audio, fields: dict) -> None:
    """Write {canonical key: value} on *audio*, whatever its container.

    Frame-based ID3 containers reject `audio["title"] = …` with a TypeError
    ("… not a Frame instance") — the §3.2 frames are written instead, each one
    replacing the frames already there so a second run never duplicates a
    field. Every other container keeps the easy keys, exactly as before.
    """
    if audio.tags is None:
        audio.add_tags()
    if isinstance(audio.tags, ID3):
        for key, value in fields.items():
            if not value:
                continue
            frame = _ID3_WRITE_FRAMES[key](encoding=3, text=[str(value)])
            audio.tags.delall(frame.FrameID)
            audio.tags.add(frame)
        return
    for key, value in fields.items():
        if value:
            audio[key] = value


def drop_field(audio, key: str) -> bool:
    """Retire un champ devenu inutile (genre placeholder) de tout conteneur.

    `write_fields` n'écrit que des valeurs non vides et ne sait donc pas
    effacer : cette suppression-là est son complément.
    """
    tags = audio.tags
    if tags is None:
        return False
    try:
        if isinstance(tags, ID3):
            frame = _ID3_FRAME_FOR.get(key)
            if frame and tags.getall(frame):
                tags.delall(frame)
                return True
            return False
        for spelling in (key, key.upper(), key.capitalize()):
            if spelling in tags:
                del tags[spelling]
                return True
    except (KeyError, TypeError, ValueError):
        return False
    return False


def _id3_key(key: str) -> str:
    """mutagen ID3 frame id → canonical key: `TXXX:BARCODE` → `barcode`,
    `COMM::eng` → `comment`, `TSRC` → `isrc` (then the §3.2 alias table)."""
    k = key.strip().lower()
    if k.startswith("txxx:"):
        k = k[5:].strip()       # the TXXX description carries the meaning
    else:
        k = k.split(":", 1)[0]  # comm::eng → comm, uslt:... → uslt, apic:cover → apic
    return _ALIASES.get(k, k)


def copy_tags_with_cover(src: str, opus_path: str, rg: tuple):
    """Copy source tags + cover art onto the Opus copy (mutagen), then add
    the ReplayGain comments exactly like OpusTags.writeReplayGainComments."""
    audio = OggOpus(opus_path)
    src_probe = ffprobe_json(src)
    # §3.4: mutagen is the tag reader (every spelling of a field survives);
    # ffprobe stays the technical probe (streams, attached picture) and is
    # used as the tag view only for containers mutagen names in fourcc form
    # (M4A '\xa9nam'…), where its generic lowercase names are the practical
    # spelling. Merging the two views would double every field — ffprobe
    # renames `TSRC`→… while mutagen keeps `tsrc`, and both would alias to
    # `isrc` (§8.2, §9 no-dedupe makes such a copy visible as a duplicate).
    source_ext = os.path.splitext(src)[1].lower()
    is_vorbis_source = source_ext in {".flac", ".ogg", ".oga", ".opus"}
    is_id3_source = source_ext in {".mp3", ".mp2"}
    if is_vorbis_source or is_id3_source:
        view = _source_comments(src)
    else:
        view = {str(k).lower(): _tag_values(v)
                for k, v in (src_probe.get("format", {}).get("tags", {}) or {}).items()}

    # One pass, one canonical key per field: §8.2 (no second spelling of a
    # key already written), §3.3 (values of two spellings of one family are
    # appended — one key, N values, nothing overwritten), §9 (trim only,
    # no ';' split, no dedupe).
    entries: dict = {}
    for key, value in view.items():
        k = str(key).strip().lower()
        if not k or k in {"metadata_block_picture", "coverart", "coverartmime"}:
            continue
        if is_vorbis_source:
            if k == "vendor":  # §4: header string of the comment block, never a comment
                continue
            canon = _ALIASES.get(k, k)
        else:
            canon = _id3_key(k) if is_id3_source else _ALIASES.get(k, k)
            if canon not in _ID3_WRITABLE:
                continue
        vals = _tag_values(value)
        if not vals:
            continue
        if is_id3_source:
            # ID3-style containers are read by jaudiotagger on Android, which
            # resolves ONE value per FieldKey: the first frame of a family
            # wins (two COMM descriptions must not double `comment`), and the
            # ID3 "N/M" number form is split into number + total
            # (FieldKey.TRACK/TRACK_TOTAL) — the app writes `tracknumber=6`
            # + `tracktotal=9`, never `6/9`. Mirror that here so both sides
            # write the same keys with the same values (§5, §8.2).
            if canon in entries:
                continue
            if canon in ("tracknumber", "discnumber"):
                num, _, total = vals[0].partition("/")
                num, total = num.strip(), total.strip()
                if num:
                    entries[canon] = [num]
                if total:
                    entries["tracktotal" if canon == "tracknumber" else "disctotal"] = [total]
                continue
            entries[canon] = vals
        else:
            entries.setdefault(canon, []).extend(vals)

    for canon, vals in entries.items():
        audio[canon] = vals

    # Cover art (§6): copy the source image BYTES. The old path ran ffmpeg
    # `-frames:v 1`, which re-encodes the picture (250,013 o → 42,007 o on the
    # reference file) and discards quality for nothing. mutagen reads the
    # artwork straight out of the file — no decode, no temp file; ffmpeg stays
    # only as a fallback for pictures mutagen cannot see.
    data = _source_picture(src) or _picture_via_ffmpeg(src, src_probe)
    if data:
        pic = Picture()
        pic.type = 3  # front cover
        pic.mime = ("image/png" if data.startswith(b"\x89PNG\r\n\x1a\n")
                    else "image/jpeg")
        pic.desc = ""   # same picture block as Android's (§6, décision 2)
        pic.data = data
        audio["metadata_block_picture"] = base64.b64encode(pic.write()).decode("ascii")

    if rg:
        gain, peak = rg
        db = 20.0 * (np.log10(gain) if gain > 0 else 0.0)
        audio["replaygain_track_gain"] = [f"{db:+.2f} dB"]
        audio["replaygain_track_peak"] = [f"{peak / 32767.0:.6f}"]

    audio.save()


# ----------------------------------------------------------------------------
# compress command
# ----------------------------------------------------------------------------


def _walk_meta_files(root: str, out_root: str):
    """Yield (abs_path, rel_dir, stem, ext) for every file whose extension is
    in COPY_AS_IS_EXTENSIONS. Used by cmd_compress to recopy jpg/jpeg/txt/lrc/
    doc/docx/odt/xls/xlsx/ods as-is (no conversion, no retagging, overwrite on clash).
    Mirrors walk_library's exclude rules (skip hidden dirs, and skip the output
    tree when it overlaps the source tree).
    """
    out_real = os.path.realpath(out_root) if out_root else ""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d for d in dirnames
            if not d.startswith(".")
            and (not out_real or os.path.realpath(os.path.join(dirpath, d)) != out_real)
        )
        rel_dir = os.path.relpath(dirpath, root)
        if rel_dir == ".":
            rel_dir = ""
        for fn in sorted(filenames):
            stem, ext = os.path.splitext(fn)
            if ext[1:].lower() in COPY_AS_IS_EXTENSIONS:
                yield os.path.join(dirpath, fn), rel_dir, stem, ext[1:].lower()


def annexe_is_current(src: str, dst: str) -> bool:
    """La copie d'un fichier annexe est-elle déjà identique à sa source ?

    Même taille et date au moins aussi récente : `copy2` préserve les dates,
    donc une source modifiée depuis la copie repasse par la case recopie.
    Sans ce test, chaque passage réécrivait tous les scans (1 000+ fichiers,
    ~30 s sur un disque mécanique pour des octets identiques).
    """
    try:
        return (os.path.getsize(src) == os.path.getsize(dst)
                and os.path.getmtime(dst) >= os.path.getmtime(src))
    except OSError:
        return False


def cmd_prune(args) -> dict:
    """Nettoyage seul : copies sans source et entrées de manifeste périmées.

    Sans `--delete`, seule une liste est produite : le dossier de sortie n'est
    pas modifié (le GUI s'en sert pour demander confirmation).
    """
    if not args.output:
        sys.exit("prune : précisez le dossier de sortie avec -o/--output "
                 "(seules les copies y sont examinées)")
    src_root = os.path.abspath(args.source)
    out_root = os.path.abspath(args.output)
    if not os.path.isdir(out_root):
        log(f"Nettoyage : dossier de sortie absent ({out_root}), rien à faire")
        plan = {"copies": [], "manifest_entries": [], "deleted": False}
    else:
        guard_paths(src_root, out_root)
        manifest_path = os.path.join(out_root, MANIFEST_NAME)
        try:
            with open(manifest_path, encoding="utf-8") as f:
                manifest = json.load(f)
        except (OSError, json.JSONDecodeError):
            manifest = {}
        plan = prune_outputs(src_root, out_root, manifest,
                             delete=bool(getattr(args, "delete", False)))
        if plan["deleted"]:
            write_tags_csv(out_root)
    return {"out_root": out_root,
            "report": {"version": 1, "command": "prune",
                       "source": src_root, "output": out_root,
                       "elapsed_s": 0.0,
                       "summary": {"orphan_copies": len(plan["copies"]),
                                   "orphan_entries": len(plan["manifest_entries"]),
                                   "deleted": plan["deleted"]},
                       "failures": [], "prune": plan}}


def cmd_compress(args) -> dict:
    if not args.output:
        sys.exit(f"{getattr(args, 'cmd', 'compress')} : précisez le dossier de "
                 "sortie avec -o/--output (les copies y sont écrites ; les "
                 "originaux ne sont jamais modifiés).")
    src_root = os.path.abspath(args.source)
    out_root = os.path.abspath(args.output)
    # Avant toute écriture : dossiers cohérents (point 5).
    guard_paths(src_root, out_root)
    os.makedirs(out_root, exist_ok=True)
    # Un « .ogg.part » laissé par une exécution interrompue (annulation depuis
    # le GUI, Ctrl-C) ne doit pas rester dans l'arbre de sortie : le fichier
    # serait réencodé par-dessus, mais les autres traîneraient pour toujours.
    for dirpath, _dirnames, filenames in os.walk(out_root):
        for name in filenames:
            if name.endswith(".ogg.part"):
                try:
                    os.remove(os.path.join(dirpath, name))
                except OSError:
                    pass
    rg_cache = RgCache(os.path.join(out_root, RG_CACHE_NAME))
    if rg_cache.error:
        log(f"(ReplayGain : {rg_cache.error})")
    manifest_path = os.path.join(out_root, MANIFEST_NAME)
    try:
        with open(manifest_path, encoding="utf-8") as f:
            manifest = json.load(f)
    except (OSError, json.JSONDecodeError):
        manifest = {}

    # Restes d'un passage tué : « Titre.ogg.part » n'a plus de sens ici.
    stale_parts = cleanup_partials(out_root)
    if stale_parts:
        log(f"{stale_parts} fichier(s) partiel(s) d'un passage interrompu "
            "supprimé(s)")

    t_start = time.monotonic()
    files = list(walk_library(src_root, out_root))
    # Reprise ciblée : ne retraiter que les échecs du rapport précédent.
    retry_report = getattr(args, "retry_report", None)
    if retry_report:
        wanted = load_retry(retry_report, "compress")
        # Les copies « année/genre manquants » du rapport précédent sont
        # désignées par leur sortie : on remonte à leur source par le
        # manifeste, pour les retenter sans relancer tout le dossier.
        reverse = {out_rel: src_rel for src_rel, out_rel in manifest.items()}
        pending_copies = load_pending_outputs(retry_report)
        wanted.update(reverse[p] for p in pending_copies if p in reverse)
        files = [f for f in files if os.path.relpath(f[0], src_root) in wanted]
        log(f"Reprise ciblée : {len(files)} fichier(s) (échecs et copies aux "
            "métadonnées incomplètes du passage précédent)")
        if not files:
            log("Rien à reprendre : plus aucun fichier du rapport en échec.")
            return {"out_root": out_root, "manifest": manifest,
                    "report": {"version": 1,
                               "command": getattr(args, "cmd", "compress"),
                               "source": src_root, "output": out_root,
                               "summary": {}, "failures": []}}
    # Annexes (scans, livrets, tableurs) recopiées telles quelles : listées
    # maintenant pour que le total de progression les couvre. Sans cela la
    # phase restait muette à la fin du passage et ressemblait à un gel.
    meta_jobs = list(_walk_meta_files(src_root, out_root))
    total_jobs = len(files) + len(meta_jobs)
    jobs = max(1, min(int(getattr(args, "jobs", default_jobs()) or 1),
                      os.cpu_count() or 1))
    log(f"{len(files)} fichier(s) audio à traiter (auto-volume={'on' if args.auto_volume else 'off'}, "
        f"{args.bitrate} kbps, "
        f"{'vitesse maximale' if getattr(args, 'fast', False) else 'priorité basse'}, "
        f"{jobs} encodage(s) en parallèle)"
        + (f", {len(meta_jobs)} fichier(s) annexe(s) recopié(s) si modifiés"
           if meta_jobs else ""))
    check_free_space(out_root, estimate_output_bytes(files, out_root))

    # Même morceau dans plusieurs formats (« Titre.flac » + « Titre.mp3 ») :
    # une seule conversion, la source la plus fidèle. Les autres sont sautées
    # et comptées — jamais supprimées, jamais réencodées en double.
    same_track = find_duplicate_stems(files)
    if same_track:
        log(f"{len(same_track)} fichier(s) en double dans un format moins bon "
            f"seront sautés (la version sans perte est convertie)")

    stats = {"converted": 0, "kept": 0, "copied": 0, "failed": 0,
             "dest_exists": 0, "same_track": 0}
    if not getattr(args, "fast", False):
        try:
            os.nice(10)  # low priority, like the app's MIN_PRIORITY engine
        except (AttributeError, OSError):
            pass

    manifest_lock = threading.Lock()
    failures: list = []
    suspects: list = []
    suspects_lock = threading.Lock()

    def save_manifest():
        write_manifest_atomic(manifest_path, manifest, manifest_lock)

    def process(job):
        """Convertit un fichier et renvoie (lignes à journaliser, compteur,
        entrée de manifeste). Aucune écriture d'écran ici : le fil principal
        affiche les lignes dans l'ordre des fichiers, donc le journal reste
        lisible même quand plusieurs encodages tournent en parallèle."""
        i, (src, rel_dir, stem, ext) = job
        rel_src = os.path.relpath(src, src_root)
        tag = f"  [{i}/{total_jobs}]"
        lines: list = []
        out_dir = os.path.join(out_root, rel_dir)
        os.makedirs(out_dir, exist_ok=True)

        # Idempotency: an existing, non-stale output wins — avant tout le
        # reste, y compris le classement des doublons de format : un doublon
        # déjà inscrit au manifeste (il pointe vers la copie du format
        # retenu) est un fichier traité, pas un doublon à re-signaler.
        existing = manifest.get(rel_src)
        if existing:
            existing_path = os.path.join(out_root, existing)
            if os.path.exists(existing_path) \
                    and os.path.getmtime(existing_path) >= os.path.getmtime(src) \
                    and not output_problem(existing_path):
                return lines, "kept", None, None

        if src in same_track:
            lines.append(f"{tag} même morceau déjà pris en meilleure qualité "
                         f"({os.path.basename(same_track[src])}), sauté : {rel_src}")
            return lines, "same_track", None, None

        # --only-newer : passe incrémentale, sans sonde ni ReplayGain. Un simple
        # stat suffit, ce qui rend une relance instantanée sur 7 000 fichiers
        # (la conversion normale valide la copie et coûte un ffprobe par piste).
        if getattr(args, "only_newer", False):
            for name in (f"{stem}.ogg", f"{stem}.{ext}"):
                candidate = os.path.join(out_dir, name)
                if os.path.exists(candidate) \
                        and os.path.getmtime(candidate) >= os.path.getmtime(src):
                    return lines, "kept", None, None

        # Per-track wall time: everything for this file counts (probe,
        # ReplayGain analysis, encode, tag copy).
        t0 = time.monotonic()
        probe = ffprobe_json(src)
        if not probe:
            reason = "fichier illisible (aucun flux audio détecté)"
            lines.append(f"{tag} illisible, ignoré : {rel_src}")
            return lines, "failed", None, {"source": rel_src, "output": None,
                                           "stage": "compress",
                                           "reason": reason}
        lossless = is_lossless(src, ext, probe)

        # No bitrate pre-filter, like the app: encode, then let the size gate
        # below decide. Guessing from a probed bitrate trusts a duration tag
        # that is often wrong (this sample has an MP3 of 278 s announcing
        # 1500 s, which probes as 32 kbps) and cannot know where the encode
        # lands. The manifest and the destination guard keep repeat runs
        # from re-encoding what was already decided.

        # Destination guard: « Titre.ogg » (conversion précédente) ou copie
        # précédente sous sa propre extension. Une copie VIDE, tronquée ou
        # d'une autre durée ne compte pas : elle est refaite — sinon une piste
        # manquante passerait pour convertie à chaque reprise, pour toujours.
        expected = float(duration_seconds(probe) or 0)
        healthy = None
        for name in (f"{stem}.ogg", f"{stem}.{ext}"):
            candidate = os.path.join(out_dir, name)
            if not os.path.exists(candidate):
                continue
            problem = output_problem(candidate, expected)
            if problem:
                lines.append(f"{tag} sortie suspecte ({problem}), reconvertie : "
                             f"{rel_src}")
                with suspects_lock:
                    suspects.append({"source": rel_src,
                                     "output": os.path.relpath(candidate, out_root),
                                     "reason": problem})
                break
            if os.path.getmtime(candidate) < os.path.getmtime(src):
                # Source modifiée depuis la copie : la copie ne la représente
                # plus. La sauter rendait toute mise à jour inapplicable.
                lines.append(f"{tag} copie plus ancienne que la source, "
                             f"reconvertie : {rel_src}")
                break
            healthy = candidate
        if healthy:
            lines.append(f"{tag} destination déjà présente, sauté : {rel_src}")
            # Adoptée dans le manifeste : sans entrée, ce fichier était
            # re-sondé et re-journalisé à chaque passage, indéfiniment.
            return (lines, "dest_exists",
                    (rel_src, os.path.relpath(healthy, out_root)), None)

        # ReplayGain analysis (cached) — feeds the tags written on the copy.
        rg = None
        if args.auto_volume:
            cached = rg_cache.get(src)
            if cached is None:
                try:
                    rms, peak = measure_replaygain(src)
                    rg_cache.put(src, compute_gain(rms, peak), peak)
                    rg_cache.save()
                    cached = rg_cache.get(src)
                except RuntimeError as e:
                    lines.append(f"{tag} RG indisponible ({e}) : {rel_src}")
            if cached:
                rg = (cached["gain"], cached["peak"])

        lines.append(f"{tag} conversion : {rel_src}")
        tmp = os.path.join(out_dir, f"{stem}.ogg") + ".part"
        try:
            convert_to_ogg(src, tmp, args.bitrate)
            copy_tags_with_cover(src, tmp, rg)
        except RuntimeError as e:
            lines.append(f"      échec : {e}")
            if os.path.exists(tmp):
                os.remove(tmp)
            return lines, "failed", None, {"source": rel_src, "output": None,
                                           "stage": "compress",
                                           "reason": str(e)}

        # Size gate: lossy copies must be smaller, like the app — and when
        # the result would be bigger, the ORIGINAL is copied as-is to the
        # output tree so it still lands there and can be identified/tagged.
        new_size = os.path.getsize(tmp)
        if not lossless and new_size >= os.path.getsize(src):
            os.remove(tmp)
            copy_dst = os.path.join(out_dir, f"{stem}.{ext}")
            shutil.copy2(src, copy_dst)
            lines.append(f"      résultat plus gros que l'original — original copié "
                         f"({os.path.getsize(src) // 1024} ko)")
            return (lines, "copied",
                    (rel_src, os.path.relpath(copy_dst, out_root)), None)

        final = tmp[:-len(".part")]
        os.replace(tmp, final)
        saved = os.path.getsize(src) - new_size
        lines.append(f"      → {os.path.relpath(final, out_root)} "
                     f"({os.path.getsize(src) // 1024} → {new_size // 1024} ko, "
                     f"{'-' if saved >= 0 else '+'}{abs(saved) // 1024} ko, "
                     f"{time.monotonic() - t0:.1f} s)")
        return (lines, "converted",
                (rel_src, os.path.relpath(final, out_root)), None)

    # Fichiers « déjà à jour » : ils ne produisent aucune ligne. On en résume
    # le nombre entre deux traitements réels, sinon le journal saute de
    # [1/N] à [3924/N] sans rien dire (impression que le programme a sauté
    # des morceaux).
    kept_run = 0
    last_save = time.monotonic()
    saved_since = 0

    def finish(lines, counter, entry, failure):
        nonlocal kept_run, last_save, saved_since
        if counter:
            stats[counter] += 1
        if counter == "kept":
            kept_run += 1          # aucune ligne : compté, puis résumé
            return
        if kept_run:
            log(f"      {kept_run} fichier(s) déjà traités")
            kept_run = 0
        for line in lines:
            log(line)
        if failure:
            with manifest_lock:
                failures.append(failure)
        if entry:
            with manifest_lock:
                manifest[entry[0]] = entry[1]
            saved_since += 1
            if saved_since >= MANIFEST_SAVE_EVERY \
                    or time.monotonic() - last_save >= MANIFEST_SAVE_INTERVAL_S:
                try:
                    save_manifest()
                except OSError as e:
                    log(f"(manifeste non écrit : {e})")
                saved_since = 0
                last_save = time.monotonic()

    if jobs > 1:
        # pool.map conserve l'ordre des fichiers : le journal reste rangé.
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            for result in pool.map(process, enumerate(files, 1)):
                finish(*result)
    else:
        for result in map(process, enumerate(files, 1)):
            finish(*result)
    if kept_run:
        log(f"      {kept_run} fichier(s) déjà traités")
        kept_run = 0

    # Doublon de format écarté : il pointe vers la copie de la version
    # retenue, sinon il repasserait lui aussi par la sonde à chaque passage.
    for loser, winner in same_track.items():
        rel_loser = os.path.relpath(loser, src_root)
        rel_winner = os.path.relpath(winner, src_root)
        if rel_loser not in manifest and rel_winner in manifest:
            manifest[rel_loser] = manifest[rel_winner]

    # Recopie exacte des fichiers annexes (jpg/jpeg/txt/lrc/doc/docx/odt/xls/
    # xlsx/ods) dans la sortie, même nom, écrasement si présent.
    meta_list: list[str] = []
    meta_kept = 0
    meta_run = 0
    for j, (src_meta, rel_dir, stem, ext) in enumerate(meta_jobs, 1):
        rel_meta = os.path.relpath(src_meta, src_root)
        out_dir = os.path.join(out_root, rel_dir)
        dst = os.path.join(out_dir, f"{stem}.{ext}")
        if annexe_is_current(src_meta, dst):
            meta_kept += 1
            meta_run += 1       # aucune ligne par fichier : résumé, comme audio
            continue
        if meta_run:
            log(f"      {meta_run} annexe(s) déjà à jour")
            meta_run = 0
        # Même progression que l'encodage : le compteur suit le passage au lieu
        # de rester figé pendant la recopie des scans.
        log(f"  [{len(files) + j}/{total_jobs}] annexe : {rel_meta}")
        os.makedirs(out_dir, exist_ok=True)
        shutil.copy2(src_meta, dst)
        meta_list.append(os.path.relpath(dst, out_root))
    if meta_run:
        log(f"      {meta_run} annexe(s) déjà à jour")

    save_manifest()

    prune = None
    if getattr(args, "prune", False) or getattr(args, "prune_delete", False):
        prune = prune_outputs(src_root, out_root, manifest,
                              delete=getattr(args, "prune_delete", False))

    total_src = sum(os.path.getsize(os.path.join(src_root, r)) for r in manifest
                    if os.path.exists(os.path.join(src_root, r)))
    total_out = sum(os.path.getsize(os.path.join(out_root, p)) for p in manifest.values()
                    if os.path.exists(os.path.join(out_root, p)))
    elapsed = time.monotonic() - t_start
    log(f"\nRésumé : {stats['converted']} convertis, {stats['copied']} originaux copiés "
        f"(résultat plus gros), {stats['kept']} déjà à jour, "
        f"{stats['dest_exists']} sautés "
        f"(destination présente), {stats['same_track']} sautés "
        f"(même morceau en meilleure qualité), {stats['failed']} échecs — {elapsed:.1f} s"
        + (f" ({elapsed / stats['converted']:.1f} s/morceau)" if stats["converted"] else ""))
    log(f"Espace : {total_src // (1024 * 1024)} Mo → {total_out // (1024 * 1024)} Mo "
        f"(gagné : {(total_src - total_out) // (1024 * 1024)} Mo)")

    if meta_list or meta_kept:
        log(f"\nFichiers annexe(s) : {len(meta_list)} recopié(s), "
            f"{meta_kept} déjà à jour")
        if meta_list:
            shown = sorted(meta_list)[:50]
            log("    " + "\n    ".join(shown))
            if len(meta_list) > 50:
                log(f"    … {len(meta_list) - 50} autre(s)")

    if suspects:
        log(f"\n{len(suspects)} sortie(s) suspecte(s) reconvertie(s) :")
        for item in suspects[:20]:
            log(f"    {item['output']} — {item['reason']}")

    if failures:
        shown = failures[:50]
        log(f"\nÉchecs : {len(failures)}")
        for item in shown:
            log(f"    {item['source'] or item['output']} — {item['reason']}")
        if len(failures) > len(shown):
            log(f"    … {len(failures) - len(shown)} autre(s), voir le rapport")
        log("    (reprendre uniquement ceux-là : --retry-report <rapport>)")

    # Rapport de fin : le résumé, la liste des échecs et les doublons sautés,
    # lisibles par le GUI (bouton « réessayer ») comme par SimplyPlay.
    report = {
        "version": 1,
        "command": getattr(args, "cmd", "compress"),
        "source": src_root,
        "output": out_root,
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "elapsed_s": round(elapsed, 1),
        "summary": dict(stats),
        "space": {"source_bytes": total_src, "output_bytes": total_out,
                  "saved_bytes": total_src - total_out},
        "failures": failures,
        "suspect_outputs": suspects,
        "skipped_duplicates": [
            {"source": os.path.relpath(src, src_root),
             "kept": os.path.relpath(keeper, src_root)}
            for src, keeper in sorted(same_track.items())],
        "meta_files": meta_list,
        "retry": bool(retry_report),
    }
    if prune is not None:
        report["prune"] = prune
    # Les copies viennent de changer (nouvelles copies, nettoyage) : le
    # tableau des balises est réécrit avant le rapport — sauf en simulation,
    # où rien ne doit être écrit.
    if not getattr(args, "dry_run", False):
        write_tags_csv(out_root, manifest=manifest)
    return {"out_root": out_root, "manifest": manifest, "report": report}


# ----------------------------------------------------------------------------
# identify command — AcoustID, same lookup/ranking as TagFetcher.kt
# ----------------------------------------------------------------------------

_mb_last_call = 0.0


class CircuitOpen(OSError):
    """Hôte coupé par le disjoncteur : insister ne servirait à rien."""


class HostBreaker:
    """Disjoncteur par hôte.

    Après `threshold` tentatives ratées d'affilée (429/5xx ou panne réseau),
    l'hôte est coupé pendant `cooldown` : les morceaux suivants n'attendent
    plus un backoff pour rien et l'encodage continue. À l'expiration, une
    seule sonde passe : si elle échoue l'hôte se recoupe aussitôt, si elle
    réussit le compteur repart à zéro. Une réponse définitive (404…) n'est pas
    une panne et ne compte pas.
    """

    def __init__(self, threshold=BREAKER_THRESHOLD,
                 cooldown=BREAKER_COOLDOWN_SEC):
        self.threshold = threshold
        self.cooldown = cooldown
        self.fails: dict = {}
        self.open_until: dict = {}
        self.opened: dict = {}      # hôte -> nombre de coupures (pour le rapport)

    def allow(self, host: str) -> bool:
        until = self.open_until.get(host)
        if until is None:
            return True
        if time.monotonic() < until:
            return False
        # Fenêtre écoulée : on laisse passer une sonde unique.
        del self.open_until[host]
        self.fails[host] = self.threshold
        return True

    def record(self, host: str, ok: bool) -> None:
        if ok:
            self.fails.pop(host, None)
            self.open_until.pop(host, None)
            return
        fails = self.fails.get(host, 0) + 1
        if fails >= self.threshold:
            self.open_until[host] = time.monotonic() + self.cooldown
            self.opened[host] = self.opened.get(host, 0) + 1
            fails = 0
        self.fails[host] = fails


BREAKER = HostBreaker()


class NetStats:
    """Compteurs de la couche réseau, repris dans le rapport de fin."""

    def __init__(self):
        self.requests = 0       # requêtes HTTP effectivement émises
        self.retries = 0        # essais supplémentaires après un 503/réseau

    def reset(self) -> None:
        self.requests = 0
        self.retries = 0

    def snapshot(self) -> dict:
        return {"requests": self.requests, "retries": self.retries}


NET = NetStats()


def _request(url: str, *, data=None, headers=None, timeout=20) -> tuple:
    """Requête HTTP avec reprise — seule porte de sortie réseau du script.

    - 429/500/502/503/504 et pannes réseau : jusqu'à RETRY_ATTEMPTS essais,
      backoff exponentiel (1 s, 2 s, 4 s…) avec jitter, `Retry-After`
      respecté et budget total borné ; les autres codes remontent aussitôt.
    - Disjoncteur appliqué avant chaque essai : un hôte durablement en panne
      est coupé au lieu d'être martelé pour chaque morceau.
    Renvoie (corps, type de contenu).
    """
    host = urllib.parse.urlsplit(url).netloc
    merged = {"User-Agent": MB_UA}
    merged.update(headers or {})
    delay = RETRY_BASE_DELAY_SEC
    spent = 0.0
    for attempt in range(1, RETRY_ATTEMPTS + 1):
        if not BREAKER.allow(host):
            raise CircuitOpen(f"{host} indisponible (disjoncteur ouvert)")
        req = urllib.request.Request(url, data=data, headers=merged)
        NET.requests += 1
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read()
                ctype = resp.headers.get_content_type()
            BREAKER.record(host, True)
            return body, ctype
        except urllib.error.HTTPError as e:
            if e.code not in RETRY_STATUS:
                raise                  # l'hôte répond : ce n'est pas une panne
            BREAKER.record(host, False)
            if attempt == RETRY_ATTEMPTS:
                raise
            retry_after = e.headers.get("Retry-After") if e.headers else None
            try:
                wait = float(retry_after) if retry_after else delay
            except (TypeError, ValueError):
                wait = delay
            if wait > RETRY_BUDGET_SEC:
                # L'hôte demande une pause plus longue que notre budget : mieux
                # vaut abandonner cette copie que payer quatre attentes inutiles.
                raise
        except (OSError, http.client.HTTPException) as e:
            # URLError, TimeoutError, RemoteDisconnected, coupure de socket…
            # tout ce qui n'est pas une réponse HTTP complète est passager et
            # se réessaie. `HTTPException` n'est **pas** un OSError : une
            # réponse tronquée (`IncompleteRead` : Content-Length annoncé plus
            # grand que le corps reçu, courant derrière un proxy) traversait
            # tout le passage et tuait l'exécution.
            BREAKER.record(host, False)
            if attempt == RETRY_ATTEMPTS:
                if isinstance(e, http.client.HTTPException):
                    raise CircuitOpen(
                        f"{host} : réponse tronquée ({e})") from e
                raise
            wait = delay
        NET.retries += 1                                    # un essai de plus
        wait = min(wait, RETRY_MAX_DELAY_SEC)
        wait += random.uniform(0, wait / 2)                 # jitter
        wait = min(wait, max(RETRY_BUDGET_SEC - spent, 0.0))
        time.sleep(wait)
        spent += wait
        delay = min(delay * 2, RETRY_MAX_DELAY_SEC)
    raise CircuitOpen(f"{host} : reprise impossible")


def http_post(url: str, body: str) -> dict:
    raw, _ = _request(
        url, data=body.encode("utf-8"),
        headers={"Content-Type": "application/x-www-form-urlencoded"})
    return json.loads(raw.decode("utf-8", errors="replace"))


def http_get_json(url: str) -> dict:
    global _mb_last_call
    wait = MB_RATE_LIMIT_SEC - (time.time() - _mb_last_call)
    if wait > 0:
        time.sleep(wait)
    _mb_last_call = time.time()
    raw, _ = _request(url, headers={"Accept": "application/json"})
    return json.loads(raw.decode("utf-8", errors="replace"))


def find_fpcalc() -> str:
    """Locate the fpcalc binary (chromaprint fingerprinter).

    Per-OS hints (shutil.which already covers PATH and the .exe suffix on
    Windows):
      - Linux:   package 'libchromaprint-tools', or ~/.local/bin/fpcalc
      - macOS:   'brew install chromaprint' (/opt/homebrew/bin, /usr/local/bin)
      - Windows: 'choco install chromaprint' or a manual fpcalc.exe next to
                 this script / in the script directory
    """
    candidates = [shutil.which("fpcalc")]
    script_dir = os.path.dirname(os.path.abspath(__file__))
    exe_name = "fpcalc.exe" if os.name == "nt" else "fpcalc"
    candidates += [
        os.path.join(script_dir, exe_name),
        os.path.expanduser(os.path.join("~", ".local", "bin", "fpcalc")),
        "/opt/homebrew/bin/fpcalc",        # Apple Silicon Homebrew
        "/usr/local/bin/fpcalc",           # Intel Homebrew / manual install
    ]
    for c in candidates:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    sys.exit("fpcalc introuvable. Installation :\n"
             "  Linux   : sudo apt install libchromaprint-tools\n"
             "  macOS   : brew install chromaprint\n"
             "  Windows : choco install chromaprint (ou fpcalc.exe à côté du script)")


# CHROMAPRINT_ALGORITHM_DEFAULT (TEST2 in libchromaprint 1.5 — fpcalc's choice)
CHROMAPRINT_ALGORITHM_DEFAULT = 1


def fingerprint(src: str, duration: int, fpcalc: str) -> str:
    """Run fpcalc on the file: base64 AcoustID fingerprint + real duration."""
    r = subprocess.run(
        [fpcalc, "-json", src], capture_output=True, text=True,
        encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise RuntimeError(f"fpcalc failed: {r.stderr.strip()[:200]}")
    try:
        data = json.loads(r.stdout)
    except json.JSONDecodeError:
        raise RuntimeError("fpcalc returned invalid JSON")
    fp = data.get("fingerprint", "")
    if not fp:
        raise RuntimeError("fpcalc returned no fingerprint")
    return fp


def acoustid_lookup(fp: str, duration: int) -> dict:
    # meta is appended RAW (a literal '+' = space in form encoding), exactly
    # like the app: urlencode would escape it to %2B and the API then returns
    # results WITHOUT any recordings metadata.
    body = (f"client={ACOUSTID_CLIENT}"
            f"&fingerprint={urllib.parse.quote(fp, safe='')}"
            f"&meta=releases+recordings+releasegroups"
            f"&duration={duration}")
    try:
        return http_post(ACOUSTID_URL, body)
    except (OSError, json.JSONDecodeError) as e:
        log(f"      AcoustID indisponible : {e}")
        return {}


def comparable_name(value: str) -> str:
    """Nom comparable : plié et réduit aux lettres et chiffres.

    « Kassav’ », « KASSAV' » et « Kassav » désignent le même groupe ; une
    apostrophe typographique ne doit pas passer pour un autre artiste.
    """
    return "".join(ch for ch in fold(value) if ch.isalnum())


def identification_hints(src: str, rel_copy: str) -> dict:
    """Ce que la source affirme d'une copie : artiste, titre, album, confiance.

    L'artiste de la source n'est retenu que s'il est **corroboré** : le nom de
    fichier le répète et le dossier le porte (« Adele/21/Adele - 01 - … »).
    Une compilation (« Various Artists/…/007 - Kassav' - … ») ou une
    arborescence par genre ne dit rien de l'artiste de la piste, et un
    original mal tagué non plus : dans ces cas `trusted` est faux et la copie
    ne peut contredire aucun candidat.

    Le titre ne vient que des balises de l'original : les noms de fichiers de
    la bibliothèque mélangent « Artiste - NN - Titre » et « NN - Titre -
    Artiste », donc le chemin n'est pas une source de titre fiable. Album : les
    balises, à défaut le dossier parent.
    """
    tag_artist = tag_title = tag_album = ""
    if src:
        try:
            audio = MutagenFile(src, easy=True)
            tags = audio.tags if audio is not None else None
        except (MutagenError, OSError):
            tags = None
        if tags:
            tag_artist = first_tag_text(read_field(tags, "artist"))
            tag_title = first_tag_text(read_field(tags, "title"))
            tag_album = first_tag_text(read_field(tags, "album"))
    parts = [part for part in str(rel_copy or "").replace("\\", "/").split("/")
             if part]
    path_artist = ""
    if parts:
        stem = os.path.splitext(parts[-1])[0]
        bits = [bit.strip() for bit in stem.split(" - ") if bit.strip()]
        # Le dossier n'est un artiste que si le nom de fichier l'annonce.
        if len(parts) >= 2 and len(bits) >= 2 \
                and comparable_name(bits[0]) == comparable_name(parts[0]):
            path_artist = parts[0]
    album = tag_album or (parts[-2] if len(parts) >= 2 else "")
    artist = tag_artist or path_artist
    trusted = bool(artist) and bool(path_artist) \
        and comparable_name(path_artist) == comparable_name(artist) \
        and fold(artist) not in COMPILATION_ARTISTS
    return {"artist": artist, "title": tag_title, "album": album,
            "trusted": trusted}


def candidate_agreement(artist: str, title: str, hints: dict) -> int:
    """Combien des deux indices de la source ce candidat respecte (0 à 2).

    Seul un artiste corroboré (`trusted`) compte : sinon une compilation
    « Various Artists » ou un original mal tagué écarterait le bon candidat.
    """
    score = 0
    hints = hints or {}
    wanted_artist = comparable_name(hints.get("artist") or "") \
        if hints.get("trusted") else ""
    wanted_title = comparable_name(hints.get("title") or "")
    if wanted_artist and comparable_name(artist) == wanted_artist:
        score += 1
    if wanted_title and comparable_name(title) == wanted_title:
        score += 1
    return score


# Dossiers qui ne sont pas un artiste : une compilation réunit justement des
# artistes différents, et ses copies n'ont donc aucune raison de porter le nom
# du dossier. Les traiter comme une référence ferait réécrire « Procol Harum »
# en « Various Artists ».
COMPILATION_ARTISTS = {"various artists", "various", "v.a.", "va",
                       "compilation", "compilations", "divers",
                       "divers artistes", "inconnu", "unknown", "mediatheque"}


def dubious_match(hints: dict, artist: str) -> bool:
    """Le candidat contredit-il l'artiste que la source annonce ?

    « Adele/21/Rolling in the Deep » ne doit pas devenir « JAMIE — SBS K팝 스타
    Special No.2 » : une reprise fidèle partage l'empreinte, et parfois la
    durée exacte, de l'original. Quand la source donne un artiste et que le
    candidat en propose un autre, on préfère ne rien écrire. Un dossier de
    compilation ne dit rien : il n'est jamais une contradiction.
    """
    hints = hints or {}
    if not hints.get("trusted"):
        return False
    wanted = comparable_name(hints.get("artist") or "")
    return bool(wanted) and comparable_name(artist) != wanted


def pick_candidate(root: dict, duration: int, hints: dict = None):
    """Meilleur enregistrement AcoustID, départagé par la source.

    AcoustID rend un **groupe** d'enregistrements pour une empreinte (l'original
    et ses reprises) qui partagent tous le même score : le tri d'origine
    (score, puis écart de durée) choisissait donc une reprise tombant à quelques
    dixièmes de seconde de la copie. Les indices de la source (`hints`)
    départagent maintenant les candidats à score quasi égal ; la durée ne
    tranche plus qu'entre candidats également conformes.
    """
    cands = []
    for result in root.get("results", []):
        score = result.get("score", 0.0)
        for rec in result.get("recordings", []) or []:
            title = (rec.get("title") or "").strip()
            artists = rec.get("artists") or []
            artist = (artists[0].get("name") or "").strip() if artists else ""
            if not artist or not title:
                continue
            dur = rec.get("duration") or 0
            delta = abs(dur - duration) if dur else 10**9
            cands.append((score, delta, artist, title, rec))
    if not cands:
        return None
    hints = hints or {}
    best_score = max(cand[0] for cand in cands)

    def rank(cand):
        score, delta, artist, title, _rec = cand
        return (0 if delta <= DURATION_SLACK_SEC else 1,
                0 if score >= best_score - CANDIDATE_SCORE_SLACK else 1,
                -candidate_agreement(artist, title, hints),
                -score, delta)

    cands.sort(key=rank)
    return cands[0]


def cover_cache_path(cache_dir: str, group_id: str) -> str:
    """Fichier de cache d'une pochette (un par release-group)."""
    return os.path.join(cache_dir, f"{urllib.parse.quote(group_id, safe='')}.jpg")


def fetch_cover(group_id: str, cache_dir: str = ""):
    """Pochette 250 px d'un groupe MusicBrainz (None si elle n'existe pas).

    Avec `cache_dir`, l'image est relue du disque : un album n'est téléchargé
    qu'une fois, au lieu d'une fois par copie et par exécution.
    """
    if not group_id:
        return None
    if cache_dir:
        cached_path = cover_cache_path(cache_dir, group_id)
        try:
            if os.path.getsize(cached_path) > 0:
                with open(cached_path, "rb") as f:
                    return f.read()
        except OSError:
            pass                    # pas encore en cache
    try:
        body, ctype = _request(
            "https://coverartarchive.org/release-group/"
            f"{urllib.parse.quote(group_id, safe='')}/front-250")
        if ctype.startswith("image/"):
            if cache_dir and body:
                try:
                    os.makedirs(cache_dir, exist_ok=True)
                    final = cover_cache_path(cache_dir, group_id)
                    with open(final + ".part", "wb") as f:
                        f.write(body)
                    os.replace(final + ".part", final)
                except OSError:
                    pass            # cache non écrit : l'image part quand même
            return body
    except OSError:
        pass                 # 404 = pas de pochette : réponse, pas une panne
    return None


def fetch_group_extras(group_id: str, *, needs_year: bool = True,
                       needs_genre: bool = True) -> tuple:
    """(année, genre, artiste MusicBrainz) d'un release-group.

    Champs indépendants : un 503 ne coûte que ces champs, jamais le titre,
    l'album ni la pochette (qui vient du Cover Art Archive). Seul le groupe est
    nécessaire, donc une copie déjà identifiée peut les redemander sans
    nouvelle empreinte ni requête AcoustID. `artist-credits` ne coûte aucune
    requête de plus et donne l'identifiant d'artiste, dont le genre sert quand
    le release-group n'en a pas.
    """
    year = genre = artist_id = ""
    if not group_id:
        return year, genre, artist_id
    try:
        # Android requests both genre sources even when only year is missing;
        # keep its MusicBrainz endpoint/query identical.
        query = "?fmt=json&inc=genres%2Btags%2Bartist-credits"
        extras = http_get_json(
            "https://musicbrainz.org/ws/2/release-group/"
            f"{urllib.parse.quote(group_id, safe='')}{query}")
        for credit in extras.get("artist-credit") or []:
            artist_id = str(
                (credit.get("artist") or {}).get("id") or "").strip()
            if artist_id:
                break
        if needs_year:
            extra_date = (extras.get("first-release-date") or "").strip()
            if len(extra_date) >= 4 and extra_date[:4].isdigit():
                year = extra_date[:4]
        if needs_genre:
            genre = pick_android_genre(extras.get("genres") or [],
                                       extras.get("tags") or [])
    except (OSError, json.JSONDecodeError) as e:
        log(f"      MusicBrainz extras indisponibles : {e}")
    return year, genre, artist_id


def fetch_album_info(
    rec: dict,
    *,
    needs_year: bool = True,
    needs_genre: bool = True,
    cover_dir: str = "",
    need_cover: bool = True,
) -> tuple:
    """Return (album, Android-style year, Android-style genre, cover bytes,
    release-group id, MusicBrainz artist id).

    Selection and enrichment mirror TagFetcher.kt: choose the earliest dated
    non-secondary AcoustID release group (or earliest group of any type if
    there is no primary group), then use that group's MusicBrainz record only
    for missing year/genre fields. The genre selection matches TagFetcher.pickGenre.
    """
    groups = rec.get("releasegroups") or []
    primary = [g for g in groups if not (
        g.get("secondary-types") or g.get("secondarytypes"))]
    pool = primary or groups
    best = min(pool, key=lambda g: g.get("first-release-date") or "9999") \
        if pool else None
    if best is None:
        return None, "", "", None, "", ""

    group_id = (best.get("id") or "").strip()
    album = (best.get("title") or "").strip()
    raw_date = (best.get("first-release-date") or "").strip()
    year = raw_date[:4] if len(raw_date) >= 4 and raw_date[:4].isdigit() else ""
    genre = ""

    # AcoustID often omits the date and does not carry genres. Android asks
    # MusicBrainz only for fields missing from the source audio.
    artist_id = ""
    if group_id:
        extra_year, extra_genre, artist_id = fetch_group_extras(
            group_id, needs_year=needs_year, needs_genre=needs_genre)
        year = extra_year or year
        genre = extra_genre or genre

    cover = fetch_cover(group_id, cover_dir) if need_cover else None
    return album, year, genre, cover, group_id, artist_id


# Valeurs que les bibliothèques écrivent quand elles ne savent pas : les
# recopier dans les copies ne sert à rien et masque le vrai manque.
# Artistes jamais identifiés automatiquement : un disque parlé que MusicBrainz
# rapproche d'un enregistrement musical coûte à chaque passage une empreinte et
# une série de requêtes pour écrire de fausses balises. La liste vit **hors du
# code**, dans un fichier de configuration (un nom par ligne, `#` pour
# commenter) : `skip_artists.txt` à côté du script, sinon
# ~/.music_compress/skip_artists.txt. `--skip-artist NOM` en ajoute un sans
# toucher au fichier. Comparaison sans casse ni accents.
SKIP_ARTISTS_NAME = "skip_artists.txt"


def skip_artists_paths() -> list:
    """Fichiers d'artistes exclus, dans l'ordre de priorité."""
    return [os.path.join(SCRIPT_DIR, SKIP_ARTISTS_NAME),
            os.path.join(os.path.expanduser("~"), ".music_compress",
                         SKIP_ARTISTS_NAME)]


def load_skip_artists() -> set:
    """Artistes listés dans le premier fichier de configuration lisible."""
    for path in skip_artists_paths():
        try:
            with open(path, encoding="utf-8") as f:
                names = set()
                for line in f:
                    line = line.split("#", 1)[0].strip()
                    if line:
                        names.add(line)
        except OSError:
            continue        # absent ou illisible : on essaie le suivant
        return names
    return set()

PLACEHOLDER_GENRES = {"inconnu", "inconnue", "unknown", "non renseigné",
                      "non renseigne", "n/a", "?", "??", "-"}


def is_placeholder_genre(value: str) -> bool:
    """Vrai pour « Inconnu », « unknown », « ? »… : un genre sans contenu."""
    return str(value or "").strip().lower() in PLACEHOLDER_GENRES


# Étiquettes MusicBrainz qui décrivent l'entité, pas une musique. « Various
# Artists » et « [unknown] » sont tagués « special purpose artist » (72 voix
# contre 9 pour « compilation ») : sans ce filtre, le genre d'artiste de secours
# recopiait cette étiquette sur les pistes de compilations.
SPECIAL_PURPOSE_TAGS = {"special purpose", "special purpose artist",
                        "special purpose artists"}

NON_GENRE_TAGS = SPECIAL_PURPOSE_TAGS | {"various artists", "compilation",
                                         "compilations", "fixme or cleanup",
                                         "to be deleted", "deleted artist"}


def is_non_genre_tag(value: str) -> bool:
    """Vrai pour une étiquette de maintenance MusicBrainz, pas un genre."""
    return str(value or "").strip().lower() in NON_GENRE_TAGS


def is_special_purpose_tag(value: str) -> bool:
    """Vrai pour l'étiquette d'une entité de maintenance (« Various Artists »)."""
    return str(value or "").strip().lower() in SPECIAL_PURPOSE_TAGS


def is_unusable_genre(value: str) -> bool:
    """Vrai pour une balise genre sans contenu musical.

    Deux cas, mêmes conséquences — la balise ne vaut pas un genre et la copie
    reste à compléter : le placeholder « Inconnu » et l'étiquette de
    maintenance « special purpose artist » qu'une compilation a reçue.
    """
    return is_placeholder_genre(value) or is_non_genre_tag(value)


def pick_android_genre(genres: list[dict], tags: list[dict]) -> str:
    """Match TagFetcher.pickGenre: best curated genre, then clean folksonomy."""
    def best_vote(entries: list[dict]) -> str:
        best_name, best_count = "", None
        for entry in entries:
            name = str(entry.get("name") or "").strip()
            if not name or is_non_genre_tag(name):
                continue
            count = entry.get("count", 0)
            try:
                count = int(count)
            except (TypeError, ValueError):
                count = 0
            if best_count is None or count > best_count:
                best_name, best_count = name, count
        return best_name

    curated = best_vote(genres)
    if curated:
        return "" if is_placeholder_genre(curated) else curated

    import re
    decade = re.compile(r"^\d{2,4}'?s?$", re.IGNORECASE)
    usable = []
    for entry in tags:
        name = str(entry.get("name") or "").strip()
        if not name or len(name) > 40:
            continue
        if any(c in name for c in "/\\|") or not any(c.isalpha() for c in name):
            continue
        if decade.fullmatch(name) or len(name.split()) > 3:
            continue
        usable.append(entry)
    chosen = best_vote(usable)
    return "" if is_placeholder_genre(chosen) else chosen


def pick_dominant_genre(genres: list[dict], tags: list[dict],
                        share: float = LOCAL_GENRE_MAJORITY) -> str:
    """Genre d'un artiste, retenu seulement s'il domine nettement les votes.

    MusicBrainz vote les genres d'un artiste comme ceux d'un album, mais un
    artiste éclectique en porte plusieurs : recopier le premier venu donnerait
    « pop » à un album de jazz. On garde donc `pick_android_genre` (mêmes
    filtres que côté application) et on exige en plus que le genre retenu
    représente `share` des votes. En dessous : pas de genre.
    """
    chosen = pick_android_genre(genres, tags)
    if not chosen:
        return ""
    votes: dict = {}
    for entry in (genres or tags):
        name = str(entry.get("name") or "").strip()
        if not name or is_non_genre_tag(name):
            continue
        try:
            count = int(entry.get("count") or 0)
        except (TypeError, ValueError):
            count = 0
        votes[name] = votes.get(name, 0) + max(count, 1)
    total = sum(votes.values())
    if not total or votes.get(chosen, 0) < share * total:
        return ""
    return chosen


def majority_genre(votes: dict, minimum: int = LOCAL_GENRE_MIN_SOURCES,
                   share: float = LOCAL_GENRE_MAJORITY) -> str:
    """Genre majoritaire d'un album ou d'un artiste, sinon "".

    `votes` compte les copies qui portent chaque genre. Une seule copie source
    ne fait pas une majorité (`minimum`) et un genre qui ne dépasse pas `share`
    des copies laisse la place vide : mieux vaut pas de genre qu'un genre faux.
    """
    if not votes:
        return ""
    total = sum(votes.values())
    if total < minimum:
        return ""
    genre, count = max(votes.items(), key=lambda item: (item[1], item[0]))
    return genre if count >= share * total else ""


def local_genre_plan(paths, entries: dict) -> dict:
    """Genres déduits de la bibliothèque, sans réseau ni lecture de balises.

    `entries` est la table des résultats d'identification déjà connus (cache) :
    elle donne, pour chaque copie, son artiste, son album et son genre. On en
    tire deux votes — le release-group (même album) puis l'artiste — et l'album
    gagne : une autre copie du même disque sait mieux son genre que la majorité
    d'une discographie. Renvoie {chemin: genre} pour les seules copies de
    `paths` qui gagnent un genre.
    """
    by_group: dict = {}
    by_artist: dict = {}
    for entry in entries.values():
        if not isinstance(entry, dict):
            continue
        genre = str(entry.get("genre") or "").strip()
        if not genre or is_unusable_genre(genre):
            continue
        group = str(entry.get("group_id") or "").strip()
        if group:
            by_group.setdefault(group, {}).setdefault(genre, 0)
            by_group[group][genre] += 1
        artist = fold(entry.get("artist") or "")
        if artist:
            by_artist.setdefault(artist, {}).setdefault(genre, 0)
            by_artist[artist][genre] += 1

    plan = {}
    for path in paths:
        entry = entries.get(path)
        if not isinstance(entry, dict):
            # Copie sans résultat d'identification : rien à en déduire, et
            # fabriquer une entrée ferait mentir le statut de ses champs.
            continue
        group = str(entry.get("group_id") or "").strip()
        # Une seule copie du même album suffit : c'est le même disque, pas une
        # inférence sur une discographie.
        genre = majority_genre(by_group.get(group, {}), minimum=1)
        if not genre:
            genre = majority_genre(by_artist.get(fold(entry.get("artist") or ""), {}))
        if genre:
            plan[path] = genre
    return plan


class ArtistGenreCache(RgCache):
    """Genre d'artiste MusicBrainz, mémorisé par nom d'artiste (90 jours).

    Clé = nom plié : le cache retient aussi l'identifiant MusicBrainz trouvé,
    et une copie sans release-group n'a que son artiste à offrir. L'absence de
    genre est mémorisée (`genre: ""`) : sans elle, l'artiste serait redemandé à
    chaque passage — exactement le coût que `no_match` vient de supprimer.
    """

    def __init__(self, path: str):
        super().__init__(path, max_age_days=ARTIST_GENRE_TTL_DAYS)

    def key(self, artist: str) -> str:
        return fold(artist)

    def get(self, artist: str):
        with self.lock:
            entry = self.data.get(self.key(artist))
            return entry if isinstance(entry, dict) else None

    def put(self, artist: str, genre: str, mbid: str = "") -> None:
        key = self.key(artist)
        if not key:
            return
        with self.lock:
            self.data[key] = {"genre": str(genre or ""),
                              "mbid": str(mbid or ""),
                              "at": int(time.time())}
            self.dirty = True


def find_artist_mbid(name: str) -> str:
    """Identifiant MusicBrainz d'un artiste, d'après son nom exact.

    Repli quand la requête de release-group n'a rien dit (copie sans album
    connu). La recherche MusicBrainz est floue : on n'accepte que le nom
    identique une fois plié, sinon « Allison » deviendrait « Allisson » et
    l'album porterait le genre d'un autre.
    """
    wanted = fold(name)
    if not wanted:
        return ""
    try:
        root = http_get_json(
            "https://musicbrainz.org/ws/2/artist/?fmt=json&limit=5&query="
            + urllib.parse.quote(f'artist:"{name}"', safe=""))
    except (OSError, json.JSONDecodeError):
        return ""
    for artist in root.get("artists") or []:
        if fold(artist.get("name") or "") == wanted:
            return str(artist.get("id") or "").strip()
    return ""


def artist_genre(artist: str, cache=None, mbid: str = "") -> str:
    """Genre MusicBrainz d'un artiste, demandé une seule fois par artiste.

    Quand le release-group ne sait rien (1 124 copies de la bibliothèque), le
    genre de l'artiste est la seule réponse gratuite qui reste. Une réponse
    vide est mémorisée pour ARTIST_GENRE_TTL_DAYS ; une panne réseau, elle,
    n'est jamais mémorisée : elle sera retentée au passage suivant.
    """
    if not str(artist or "").strip() and not mbid:
        return ""
    known = cache.get(artist) if cache is not None else None
    if known is not None:
        cached = str(known.get("genre") or "")
        # Une entrée d'un ancien passage peut porter « special purpose artist » :
        # la servir 90 jours figerait le faux genre. On la redemande.
        if not is_unusable_genre(cached):
            return cached
    mbid = str(mbid or "").strip() or find_artist_mbid(artist)
    if not mbid:
        return ""

    def ask(identifier: str):
        """(genre retenu, entité de maintenance ?), None si l'hôte a échoué."""
        try:
            data = http_get_json(
                "https://musicbrainz.org/ws/2/artist/"
                f"{urllib.parse.quote(identifier, safe='')}"
                "?fmt=json&inc=genres%2Btags")
        except (OSError, json.JSONDecodeError) as e:
            log(f"      genre d'artiste indisponible : {e}")
            return None
        tags = data.get("tags") or []
        maintenance = any(is_special_purpose_tag(t.get("name") or "")
                          for t in tags)
        return pick_dominant_genre(data.get("genres") or [], tags), maintenance

    answer = ask(mbid)
    if answer is None:
        return ""
    genre, maintenance = answer
    if not genre and maintenance:
        # Le MBID vient du release-group : sur une compilation c'est « Various
        # Artists », dont la seule étiquette est « special purpose artist ». Cet
        # identifiant ne dit rien de la piste — on redemande son artiste à elle.
        own = find_artist_mbid(artist)
        if own and own != mbid:
            mbid = own
            answer = ask(own)
            if answer is None:
                return ""
            genre = answer[0]
    if cache is not None:
        cache.put(artist, genre, mbid)
    return genre


def set_cover(path: str, data: bytes):
    """Embed cover art in a copy, whatever container it uses: MP3 -> APIC
    frame, M4A/MP4 -> covr box, FLAC -> PICTURE block, Ogg/Opus (default) ->
    base64 METADATA_BLOCK_PICTURE comment."""
    pic = Picture()
    pic.type = 3
    pic.mime = "image/jpeg"
    pic.desc = "Cover"
    pic.data = data
    ext = os.path.splitext(path)[1].lower().lstrip(".")
    if ext in {"mp3", "mp2"}:
        tags = ID3(path)
        tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover",
                      data=data))
        tags.save()
    elif ext in {"m4a", "m4b", "m4p", "m4r", "mp4"}:
        audio = MutagenFile(path, easy=True)
        audio["covr"] = [MP4Cover(data, MP4Cover.FORMAT_JPEG)]
        audio.save()
    elif ext == "flac":
        audio = FLAC(path)
        audio.add_picture(pic)
        audio.save()
    else:
        audio = OggOpus(path)
        audio["METADATA_BLOCK_PICTURE"] = base64.b64encode(pic.write()).decode(
            "ascii")
        audio.save()


def default_identify_jobs() -> int:
    """Empreintes pré-calculées en parallèle : peu de gain au-delà de 4."""
    try:
        cpus = os.cpu_count() or 1
    except NotImplementedError:      # pragma: no cover — plateforme exotique
        cpus = 1
    return max(1, min(4, cpus))


def probe_and_fingerprint(path: str, fpcalc: str):
    """Sonde et empreinte d'une copie, calculées hors du fil principal."""
    probe = ffprobe_json(path)
    dur = duration_seconds(probe)
    return dur, fingerprint(path, dur, fpcalc)


def fingerprints_ahead(paths, jobs: int, fpcalc: str):
    """Pipeline d'empreintes : calculées d'avance, rendues dans l'ordre.

    Un pool de `fpcalc` (2 × jobs en avance) prépare les copies suivantes
    pendant que le fil principal interroge AcoustID/MusicBrainz. Les requêtes
    ne sont pas parallélisées — la cadence MusicBrainz est une limite — mais le
    temps CPU de l'empreinte quitte le chemin critique, et le journal reste
    dans l'ordre des fichiers.
    """
    workers = max(1, int(jobs or 1))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        ahead: deque = deque()
        source = iter(paths)
        for _ in range(workers * 2):
            path = next(source, None)
            if path is None:
                break
            ahead.append((path, pool.submit(probe_and_fingerprint, path, fpcalc)))
        while ahead:
            path, future = ahead.popleft()
            try:
                yield path, future.result(), None
            except Exception as e:      # RuntimeError (fpcalc), OSError…
                yield path, None, e
            following = next(source, None)
            if following is not None:
                ahead.append((following, pool.submit(
                    probe_and_fingerprint, following, fpcalc)))


def copy_tag_state(path: str):
    """(identification nécessaire, artiste) en une seule lecture de balises.

    Les deux filtres d'entrée d'`identify` ont besoin de la même lecture :
    `needs_identification` pour savoir s'il reste des champs à remplir, la
    liste d'artistes exclus pour l'artiste. Les tenir séparés relisait chaque
    fichier deux fois lors du premier passage.
    """
    try:
        audio = MutagenFile(path, easy=True)
        tags = audio.tags if audio is not None else None
    except (MutagenError, OSError):
        tags = None
    if not tags:
        return True, ""

    def present(*keys):
        for k in keys:
            v = read_field(tags, k)
            if v is None:
                continue
            items = v if isinstance(v, (list, tuple)) else [v]
            if any(str(it).strip() for it in items):
                return True
        return False

    # « Inconnu » n'est pas un genre : la copie reste à identifier, sinon elle
    # resterait figée sur ce placeholder pour toujours.
    genre = first_tag_text(read_field(tags, "genre"))
    needs = not (present("title") and present("artist") and present("album")
                 and present("date", "year") and genre
                 and not is_unusable_genre(genre))
    names = artist_names(tags)
    return needs, (names[0] if names else "")


def needs_identification(path: str, tagged=None) -> bool:
    """True when "identify" has something to fill in on this file.

    Exact mirror of Track.needsIdentification() on Android: identification
    writes artist, title, album, year and genre, so a file counts as pending
    as soon as ONE of them is missing. A fully tagged file is therefore
    never sent to AcoustID/MusicBrainz — no fingerprint, no request — which
    is what keeps repeat runs offline (parity with the app's "Identify
    songs" target filter).

    Avec `tagged` (index disque), une copie déjà complète est reconnue par sa
    taille et sa date : aucune balise n'est relue.
    """
    if tagged is not None:
        state = tagged.state(path)
        if state is not None and not state.get("pending"):
            return False
    return copy_tag_state(path)[0]


def manual_tag_lists(records: dict, index=None) -> tuple:
    """Ce qui manque encore, pour le taggage à la main.

    Lit le cache d'identification et, avec `index`, l'index des copies déjà
    vérifiées : une copie dont l'entrée de cache a été purgée n'est pas oubliée
    tant que son index la décrit (aucun fichier relu dans les deux cas).
    Renvoie ``(artistes sans genre, copies sans année, genres connus)`` :
    - ``artistes`` : {artiste: [chemins]} des copies dont le genre manque ou
      n'en est pas un (placeholder, étiquette de maintenance) ;
    - ``copies`` : chemins des copies sans année, triés ;
    - ``genres`` : {genre: nombre de copies qui le portent}.
    """
    by_artist: dict = {}
    copies: list = []
    genres: dict = {}
    known: set = set()
    for path, entry in (records or {}).items():
        known.add(path)
        if not isinstance(entry, dict):
            continue
        genre = str(entry.get("genre") or "").strip()
        if genre and not is_unusable_genre(genre):
            genres[genre] = genres.get(genre, 0) + 1
        else:
            artist = str(entry.get("artist") or "").strip() or "—"
            by_artist.setdefault(artist, []).append(path)
        if not str(entry.get("year") or "").strip():
            copies.append(path)
    # L'index garde l'artiste et les champs `pending` de chaque copie vérifiée :
    # il complète le cache là où celui-ci ne dit plus rien.
    for path, entry in (index.entries() if index is not None else {}).items():
        if path in known:
            continue
        pending = set(entry.get("pending") or ())
        artist = str(entry.get("artist") or "").strip() or "—"
        if "genre" in pending:
            by_artist.setdefault(artist, []).append(path)
        if "year" in pending:
            copies.append(path)
    copies.sort()
    return by_artist, copies, genres


def valid_year(value: str) -> str:
    """Année à quatre chiffres, sinon "" (le taggage manuel refuse le reste)."""
    text = str(value or "").strip()
    return text if len(text) == 4 and text.isdigit() else ""


def tag_copies_manually(paths, field: str, value: str, cache=None,
                        index=None) -> int:
    """Écrit un champ choisi à la main (« genre » ou « year ») sur des copies.

    Seules les copies sont modifiées. Le cache d'identification et l'index sont
    mis à jour pour que le champ ne soit pas redemandé au passage suivant.
    Renvoie le nombre de copies effectivement écrites.
    """
    if field not in {"genre", "year"}:
        return 0
    value = str(value or "").strip()
    if field == "year":
        value = valid_year(value)
    if not value:
        return 0
    written = 0
    for path in dict.fromkeys(paths or ()):       # dédoublonné, ordre gardé
        record = dict(cache.get(path) or {}) if cache is not None else {}
        if not record and index is not None:
            # Copie dont le cache a été purgé : son index garde l'artiste, qui
            # doit rester connu des listes du taggage manuel.
            artist = str((index.state(path) or {}).get("artist") or "").strip()
            if artist:
                record["artist"] = artist
        try:
            audio = MutagenFile(path, easy=True)
            if audio is None:
                continue
            write_fields(audio, {"date" if field == "year" else field: value})
            audio.save()
            written += 1
        except (MutagenError, OSError, TypeError, AttributeError):
            continue
        record["genre" if field == "genre" else "year"] = value
        record["pending"] = missing_fields(record)
        if cache is not None:
            cache.put(path, record)
        if index is not None:
            index.mark(path, record["pending"], record.get("artist") or "")
    return written


def cmd_repair(args) -> dict:
    """Remet les balises de la source sur les copies mal identifiées.

    AcoustID peut accrocher une reprise à l'empreinte de l'original (même
    empreinte, durée identique) : ces copies portent alors un autre artiste et
    un autre album. Ce passage réécrit l'artiste, le titre et l'album **de
    l'original** (un champ que la source n'a pas est retiré), puis oublie
    l'entrée de cache et d'index de la copie : `identify` la reprend avec le
    garde-fou `dubious_match`, qui refuse désormais un autre artiste. Seules
    les copies sont écrites.
    """
    if not args.output:
        sys.exit("repair : précisez le dossier de sortie avec -o/--output "
                 "(seules les copies y sont corrigées, jamais les originaux).")
    t_start = time.monotonic()
    out_root = os.path.abspath(args.output)
    src_root = os.path.abspath(getattr(args, "source", "") or "")
    try:
        with open(os.path.join(out_root, MANIFEST_NAME), encoding="utf-8") as f:
            manifest = json.load(f)
    except (OSError, json.JSONDecodeError):
        manifest = {}
    files: list = []
    sources: dict = {}
    for rel_src, rel_out in (manifest or {}).items():
        if not isinstance(rel_out, str):
            continue
        copy = os.path.join(out_root, rel_out)
        if os.path.isfile(copy):
            files.append(copy)
            if src_root:
                sources[copy] = os.path.join(src_root, rel_src)
    if not files:
        files = sorted(
            os.path.join(dirpath, fn)
            for dirpath, _, fns in os.walk(out_root)
            for fn in fns
            if os.path.splitext(fn)[1].lower().lstrip(".") in SUPPORTED_EXTENSIONS)
    if not files:
        log("Aucune copie à vérifier dans le dossier de sortie.")
        return None

    log(f"Vérification de {len(files)} copie(s) : artiste du fichier contre "
        "artiste de l'original")
    cache = LookupCache(os.path.join(out_root, LOOKUP_CACHE_NAME))
    index = TaggedIndex(os.path.join(out_root, TAGGED_INDEX_NAME))
    suspicious: list = []
    reread = 0
    for path in files:
        # L'index retient l'artiste de chaque copie avec sa taille et sa date :
        # il évite de relire 9 000 fichiers de balises à chaque vérification.
        # Une copie réécrite (par un autre outil, ou par `repair`) change de
        # taille ou de date, l'entrée est ignorée et le fichier relu.
        state = index.state(path)
        current = str((state or {}).get("artist") or "").strip()
        if not current:
            reread += 1
            try:
                audio = MutagenFile(path, easy=True)
                tags = (audio.tags or {}) if audio is not None else {}
            except (MutagenError, OSError, TypeError, AttributeError):
                continue
            current = first_tag_text(read_field(tags, "artist"))
        if not current:
            continue
        hints = identification_hints(sources.get(path, ""),
                                     os.path.relpath(path, out_root))
        if dubious_match(hints, current):
            suspicious.append((path, current, hints))

    if reread:
        log(f"({reread} copie(s) absente(s) de l'index : balises relues)")
    if args.dry_run:
        for path, current, hints in suspicious:
            log(f"  (dry-run) {os.path.relpath(path, out_root)} : "
                f"« {current} » → « {hints['artist']} »")
        repaired = 0
    else:
        repaired = 0
        repaired_paths: list = []
        for path, current, hints in suspicious:
            try:
                audio = MutagenFile(path, easy=True)
                if audio is None:
                    continue
                fields = {key: hints.get(key) or ""
                          for key in ("artist", "title", "album")}
                write_fields(audio, fields)
                for key in ("artist", "title", "album"):
                    if not fields[key]:
                        drop_field(audio, key)      # celui d'une reprise
                audio.save()
                repaired += 1
            except (MutagenError, OSError, TypeError, AttributeError) as e:
                log(f"  balises impossibles : {e}")
                continue
            cache.forget(path)
            index.forget(path)
            repaired_paths.append(path)
            log(f"  {os.path.relpath(path, out_root)} : « {current} » → "
                f"« {hints['artist']} »")
        cache.save()
        index.save()
        # Ces copies ne sont plus ni dans le cache ni dans l'index : sans
        # `reread`, le tableau garderait l'ancien artiste.
        write_tags_csv(out_root, cache, index, reread=repaired_paths)

    log(f"\nRepair : {len(suspicious)} copie(s) dont l'artiste contredit "
        f"l'original"
        + (" (simulation : rien écrit)" if args.dry_run
           else f", {repaired} corrigée(s) — relancez `identify` pour "
                "compléter année/genre"))
    return {"report": {"version": 1, "command": "repair",
                       "source": src_root, "output": out_root,
                       "elapsed_s": round(time.monotonic() - t_start, 1),
                       "summary": {"checked": len(files),
                                   "suspicious": len(suspicious),
                                   "repaired": repaired},
                       "copies": [{"output": os.path.relpath(path, out_root),
                                   "was": current,
                                   "restored": hints["artist"]}
                                  for path, current, hints in suspicious]}}


def cmd_identify(args, compress_result=None):
    """Identify + tag. ONLY the compressed copies are ever written."""
    if compress_result:
        out_root = compress_result["out_root"]
        manifest = compress_result["manifest"]
    else:
        if not args.output:
            sys.exit("identify : précisez le dossier de sortie avec "
                     "-o/--output (le même qu'à la compression) — seules les "
                     "copies y sont taguées, jamais les originaux.")
        out_root = os.path.abspath(args.output)
        try:
            with open(os.path.join(out_root, MANIFEST_NAME), encoding="utf-8") as f:
                manifest = json.load(f)
        except (OSError, json.JSONDecodeError):
            manifest = {}
    files = [os.path.join(out_root, rel) for rel in manifest.values()]
    files = [f for f in files if os.path.exists(f)]
    if not files:
        # No manifest, or a manifest that points nowhere (output tree moved
        # or wiped). The output tree is the only thing we may ever tag, so
        # identify whatever audio copies exist there (originaux jamais touchés).
        files = [os.path.join(dirpath, fn)
                 for dirpath, _, fns in os.walk(out_root)
                 for fn in fns
                 if os.path.splitext(fn)[1].lower().lstrip(".")
                 in SUPPORTED_EXTENSIONS]
        files.sort()
        if not files:
            log("Aucune copie à identifier dans le dossier de sortie : rien n'a "
                "été converti ni copié (déjà compressé, ou compress jamais "
                "lancé). Les originaux ne sont jamais retagués.")
            return
        log("(manifeste absent ou vide — identification de toutes les copies "
            "Ogg/Opus trouvées dans le dossier de sortie)")

    # Pochettes : cache disque partagé par tout le dossier de sortie.
    cover_dir = os.path.join(out_root, COVER_CACHE_NAME)
    # Original ↔ copie (manifeste) : les tags de la source évitent une requête
    # MusicBrainz pour l'année et le genre.
    src_root = os.path.abspath(getattr(args, "source", "") or "")
    sources = ({os.path.abspath(os.path.join(out_root, out_rel)):
                os.path.join(src_root, rel_src)
                for rel_src, out_rel in manifest.items()
                if isinstance(out_rel, str)}
               if src_root and manifest else {})

    # Index « déjà taguée » : lu une fois, consulté par tous les filtres
    # (artiste exclu, balises déjà en place) pour ne pas rouvrir les copies
    # à chaque passage.
    tagged = TaggedIndex(os.path.join(out_root, TAGGED_INDEX_NAME))

    # Reprise ciblée : ne retraiter que les copies en échec du rapport
    # précédent (le GUI réutilise son rapport pour le bouton « réessayer »).
    retry_report = getattr(args, "retry_report", None)
    if retry_report:
        wanted = load_retry(retry_report, "identify")
        # meta_pending du rapport : les copies dont l'année/le genre manquent,
        # à redemander seules (un 503 ne coûte que ces champs).
        wanted |= load_pending_outputs(retry_report)
        files = [f for f in files if os.path.relpath(f, out_root) in wanted]
        log(f"\nReprise ciblée : {len(files)} copie(s) (échecs et métadonnées "
            "incomplètes du passage précédent)")
        if not files:
            log("Rien à reprendre : plus aucune copie du rapport en échec.")
            return None

    # Une seule lecture de balises par copie sans entrée d'index : les deux
    # filtres qui suivent (artiste exclu, champs à remplir) lisaient chacun le
    # fichier, soit deux parcours disque complets au premier passage.
    index_states: dict = {}
    tag_states: dict = {}
    copy_artists: dict = {}
    for path in files:
        state = tagged.state(path)
        index_states[path] = state
        if state is not None:
            copy_artists[path] = state.get("artist") or ""
        else:
            needs, artist = copy_tag_state(path)
            tag_states[path] = (needs, artist)
            copy_artists[path] = artist
            if not needs:
                # Complète : on l'inscrit tout de suite, même si le filtre
                # des artistes exclus l'écarte ensuite — elle n'écrit jamais
                # rien, donc aucun autre passage ne la marquerait et elle
                # serait relue indéfiniment.
                tagged.mark(path, [], artist)

    # Artistes exclus (disques parlés…) : ni empreinte, ni requête, ni
    # balise écrite. La liste vient du fichier de configuration (jamais du
    # code) ; l'artiste est lu sur la copie, à défaut sur son original via le
    # manifeste. Filtré avant tout le reste pour ne rien payer.
    skip_names = load_skip_artists()
    skip_names.update(getattr(args, "skip_artist", None) or ())
    ignored: dict = {}
    remaining = []
    for path in files:
        # Artiste connu (index ou lecture unique) : aucune balise relue ici.
        ignored_name = ignored_artist(
            path, skip_names, sources.get(os.path.abspath(path), ""),
            known_artist=copy_artists.get(path) or None)
        if ignored_name:
            ignored[ignored_name] = ignored.get(ignored_name, 0) + 1
        else:
            remaining.append(path)
    for ignored_name, count in sorted(ignored.items()):
        log(f"({count} copie(s) de « {ignored_name} » ignorée(s) : artiste "
            "exclu de l'identification)")
    files = remaining
    skipped_artists = sum(ignored.values())

    # Offline short-circuit (mirror of Track.needsIdentification): a copy
    # that already carries artist/title/album/year/genre needs nothing from
    # the network. Filtered BEFORE find_fpcalc, so a fully tagged tree
    # requires neither fpcalc nor connectivity at all. L'index « déjà taguée »
    # évite d'ouvrir chaque copie : sur 10 000 fichiers, relire les balises
    # coûtait plusieurs minutes à chaque passage.
    pending = []
    index_hits = 0
    # Copies sans correspondance AcoustID, mémorisées : ni empreinte ni
    # requête tant que la date de péremption n'est pas atteinte.
    remembered_no_match = 0
    for path in files:
        state = index_states.get(path)
        if state is not None:
            if state.get("pending"):
                # Année/genre que MusicBrainz n'a pas fournis : la copie reste
                # candidate (pour la reprise), sans relire ses balises.
                pending.append(path)
            elif state.get("no_match"):
                if no_match_due(state):
                    pending.append(path)        # mémoire périmée : nouvel essai
                else:
                    remembered_no_match += 1
            else:
                index_hits += 1     # déjà complète : rien à ouvrir
            continue
        # Pas d'entrée d'index : la lecture faite pour l'artiste exclu sert.
        needs, _artist = tag_states[path]
        if needs:
            pending.append(path)
    already_tagged = len(files) - len(pending) - remembered_no_match
    if already_tagged:
        detail = (f" ({index_hits} reconnues par l'index, balises non relues)"
                  if index_hits else "")
        log(f"\n{already_tagged} copie(s) déjà taguée(s) — ignorées, "
            f"aucun téléchargement{detail}")
    if remembered_no_match:
        log(f"({remembered_no_match} copie(s) sans correspondance mémorisée(s) "
            f": empreinte et requête non repayées, nouvel essai dans "
            f"{NO_MATCH_RETRY_DAYS} jours)")
    if not pending:
        tagged.save()               # index rempli : les prochains passages
        log("Rien à identifier : toutes les copies portent déjà artiste, "
            "titre, album, année et genre.")
        return

    NET.reset()
    BREAKER.opened.clear()
    lookup_cache = LookupCache(os.path.join(out_root, LOOKUP_CACHE_NAME))
    swept = lookup_cache.sweep()
    if swept:
        log(f"({swept} entrée(s) de cache orpheline(s) oubliée(s))")
    lookup_cache.save()
    artist_cache = ArtistGenreCache(
        os.path.join(out_root, ARTIST_GENRE_CACHE_NAME))
    if artist_cache.error:
        log(f"(genres d'artiste : {artist_cache.error})")

    # Genres manquants, étape 1 : la bibliothèque se sert elle-même. Une autre
    # copie du même album, sinon la majorité de l'artiste — zéro requête, zéro
    # empreinte, et aucune balise relue pour les copies qui ne gagnent rien.
    genre_from_library = 0
    genre_candidates = [
        path for path in pending
        if "genre" in ((index_states.get(path) or {}).get("pending") or ())
        and isinstance(lookup_cache.get(path), dict)]
    plan = local_genre_plan(genre_candidates, lookup_cache.records())
    if plan and args.dry_run:
        log(f"\n{len(plan)} copie(s) dont le genre peut venir de la "
            "bibliothèque (dry-run : rien n'est écrit)")
    elif plan:
        filled = []
        for path, genre in plan.items():
            entry = lookup_cache.get(path)
            if not isinstance(entry, dict):
                continue
            old_key = lookup_cache.key(path)
            try:
                audio = MutagenFile(path, easy=True)
                if audio is None:
                    raise MutagenError("format non géré")
                if tags_up_to_date(audio.tags, {"genre": genre}):
                    continue
                write_fields(audio, {"genre": genre})
                audio.save()
            except (MutagenError, OSError, TypeError, AttributeError) as e:
                log(f"      genre non écrit ({os.path.basename(path)}) : {e}")
                continue
            entry["genre"] = genre
            entry = mark_meta_retry(entry)
            lookup_cache.put(path, entry, drop_key=old_key)
            tagged.mark(path, entry.get("pending") or [],
                        entry.get("artist") or "")
            filled.append(path)
        if filled:
            genre_from_library = len(filled)
            done = set(filled)
            pending = [path for path in pending if path not in done]
            already_tagged += len(filled)
            lookup_cache.save()
            log(f"\n{genre_from_library} copie(s) complétée(s) depuis la "
                "bibliothèque (album ou artiste, aucune requête)")
    t_start = time.monotonic()
    if pending:
        log(f"\nIdentification de {len(pending)} copie(s) compressée(s)…")

    # Une reprise demandée explicitement ignore le backoff : sinon le bouton
    # « réessayer » ne ferait rien pendant une heure.
    force_retry = bool(retry_report)
    jobs = max(1, min(int(getattr(args, "jobs", default_identify_jobs())
                        or 1), 4))
    cached_entries = {path: lookup_cache.get(path) for path in pending}
    fresh = [path for path in pending if cached_entries[path] is None]
    if jobs > 1 and fresh:
        log(f"({jobs} empreintes calculées en avance, requêtes une à une)")
    # fpcalc n'est cherché que s'il y a une empreinte à calculer : un passage
    # qui ne fait que reprendre des genres connus n'en a pas besoin.
    fpcalc = find_fpcalc() if fresh else ""
    computed = fingerprints_ahead(fresh, jobs, fpcalc) if fresh else iter(())

    ok = no_match = failed = cached_hits = 0
    dubious = 0                 # candidat contredit par la source, rien écrit
    genre_from_artist = 0       # genres obtenus auprès de MusicBrainz
    artist_genres_skipped = 0   # copies restées sans genre après l'étape 2
    # Copies complètes pour nous : seuls des champs que MusicBrainz n'a pas
    # (année, genre) manquent et les balises sont déjà écrites.
    incomplete = 0
    # Sous-compteur des échecs : une exception inattendue est un bug (ou un
    # fichier exotique), pas une panne réseau passagère. La reprise reste la
    # même (--retry-report relance aussi ces copies) ; le rapport et le GUI
    # peuvent ainsi dire combien d'échecs ne relèvent pas du réseau.
    unexpected = 0
    failures: list = []
    meta_pending: list = []
    for i, path in enumerate(pending, 1):
        name = os.path.relpath(path, out_root)
        # Copie déjà taguée à qui il ne manque qu'un champ que MusicBrainz ne
        # fournit pas : rien à écrire, ni pochette à retélécharger. La rejouer
        # à chaque passage coûtait ~0,5 s par copie pour zéro changement ;
        # elle reste listée dans `meta_pending` du rapport, d'où « réessayer
        # les métadonnées » peut la redemander. Une tentative reste faite dès
        # que le backoff l'autorise (voir plus bas).
        known = cached_entries[path]
        if (known is not None and missing_fields(known)
                and not (force_retry or meta_retry_due(known))
                and tags_match_entry(path, known, tagged)):
            tagged.mark(path, missing_fields(known), known.get("artist"))
            incomplete += 1
            item = meta_pending_entry(name, known)
            if item:
                meta_pending.append(item)
            continue
        log(f"  [{i}/{len(pending)}] {name}")
        t0 = time.monotonic()
        try:
            cached = cached_entries[path]
            # Clé d'avant taggage : audio.save() change taille et mtime, donc
            # l'entrée écrite ensuite porte une autre clé (voir drop_key plus bas).
            cache_key = lookup_cache.key(path)
            if cached is not None:
                # Déjà identifié lors d'une exécution précédente : ni empreinte ni
                # requête AcoustID/MusicBrainz (la pochette, elle, n'est pas mise
                # en cache — trop lourde en JSON — et se retélécharge au besoin).
                cached_hits += 1
                score = float(cached.get("score") or 0.0)
                delta = cached.get("delta") or 0
                artist = cached.get("artist") or ""
                title = cached.get("title") or ""
                album = cached.get("album") or ""
                year = cached.get("year") or ""
                genre = cached.get("genre") or ""
                group_id = cached.get("group_id") or ""
                missing = missing_fields(cached)
                artist_id = ""
                if group_id and missing and (force_retry or meta_retry_due(cached)):
                    # Seuls les champs manquants sont redemandés : ni empreinte ni
                    # requête AcoustID, et rien à tenter si l'hôte est coupé.
                    extra_year, extra_genre, artist_id = fetch_group_extras(
                        group_id, needs_year="year" in missing,
                        needs_genre="genre" in missing)
                    year = year or extra_year
                    genre = genre or extra_genre
                    cached["year"], cached["genre"] = year, genre
                    if not missing_fields(cached):
                        log("      (année et genre complétés depuis MusicBrainz)")
                    cached = mark_meta_retry(cached)
                # Genre de secours : hors de la condition ci-dessus (une copie
                # sans release-group y a droit aussi) et sans attendre le
                # backoff tant que l'artiste n'a jamais été demandé — sinon les
                # copies rendues candidates par le pré-passe attendraient 1 h.
                if not genre and "genre" in missing_fields(cached):
                    found = artist_genre(artist, artist_cache, artist_id)
                    if found:
                        genre = cached["genre"] = found
                        cached = mark_meta_retry(cached)
                        genre_from_artist += 1
                        log(f"      genre d'artiste : {genre}")
                    else:
                        artist_genres_skipped += 1
                entry = cached
                if (missing_fields(entry)
                        and tags_match_entry(path, entry, tagged)):
                    # La tentative de reprise n'a rien donné (MusicBrainz muet,
                    # disjoncteur ouvert…) : ne pas réécrire les balises ni
                    # retélécharger la pochette. `put` conserve le nouveau
                    # rendez-vous du backoff, sinon la copie se retenterait à
                    # chaque passage.
                    lookup_cache.put(path, entry, drop_key=cache_key)
                    tagged.mark(path, missing_fields(entry),
                                entry.get("artist"))
                    incomplete += 1
                    item = meta_pending_entry(name, entry)
                    if item:
                        meta_pending.append(item)
                    log("      (année/genre introuvables : copie laissée telle "
                        "quelle)")
                    continue
                cover = (None if has_embedded_cover(path)
                         else fetch_cover(group_id, cover_dir))
                log("      (cache : empreinte et requêtes évitées)")
            else:
                computed_path, values, error = next(computed)
                if computed_path != path:      # ne doit jamais arriver
                    values, error = None, RuntimeError("pipeline désynchronisé")
                if error is not None:
                    log(f"      empreinte impossible : {error}")
                    failed += 1
                    failures.append({"source": None, "output": name,
                                     "stage": "identify",
                                     "reason": f"empreinte impossible : {error}"})
                    continue
                dur, fp = values
                root = acoustid_lookup(fp, dur)
                if root.get("status") != "ok":
                    failed += 1
                    failures.append({"source": None, "output": name,
                                     "stage": "identify",
                                     "reason": "AcoustID sans réponse "
                                               f"({root.get('status') or 'vide'})"})
                    continue
                hints = identification_hints(
                    sources.get(os.path.abspath(path), ""), name)
                best = pick_candidate(root, dur, hints)
                if not best:
                    log("      aucune correspondance")
                    # Mémorisée dans l'index : les passages suivants ne la
                    # réinterrogent qu'après NO_MATCH_RETRY_DAYS.
                    tagged.mark(path, [], copy_artists.get(path, ""),
                                no_match=int(time.time()))
                    no_match += 1
                    continue
                score, delta, artist, title, rec = best
                if dubious_match(hints, artist):
                    # Une reprise fidèle partage l'empreinte de l'original :
                    # écrire son artiste et son album sur la copie d'Adele est
                    # pire que ne rien écrire. La copie garde les balises de
                    # son original ; l'année et le genre restent à compléter
                    # (taggage manuel), et l'empreinte n'est pas repayée avant
                    # NO_MATCH_RETRY_DAYS.
                    dubious += 1
                    log(f"      correspondance douteuse : AcoustID dit « {artist} », "
                        f"la source dit « {hints['artist']} » — rien réécrit")
                    entry = {"title": hints.get("title") or title,
                             "artist": hints["artist"],
                             "album": hints.get("album") or "",
                             "year": "", "genre": "", "group_id": ""}
                    entry["genre"] = artist_genre(entry["artist"], artist_cache)
                    if entry["genre"]:
                        genre_from_artist += 1
                        log(f"      genre d'artiste : {entry['genre']}")
                        try:
                            audio = MutagenFile(path, easy=True)
                            if audio is not None:
                                write_fields(audio, {"genre": entry["genre"]})
                                audio.save()
                        except (MutagenError, OSError, TypeError,
                                AttributeError) as e:
                            log(f"      genre non écrit : {e}")
                    entry["pending"] = missing_fields(entry)
                    lookup_cache.put(path, entry, drop_key=cache_key)
                    tagged.mark(path, entry["pending"], entry["artist"],
                                no_match=int(time.time()))
                    item = meta_pending_entry(name, entry)
                    if item:
                        meta_pending.append(item)
                    continue
                # Android only requests MusicBrainz year/genre data when those
                # fields are missing on the source. Keep existing values when
                # absent online.
                try:
                    current_audio = MutagenFile(path, easy=True)
                    current_tags = current_audio.tags or {} if current_audio is not None else {}
                except (MutagenError, OSError):
                    current_tags = {}
                needs_year = not bool(read_field(current_tags, "date")
                                      or read_field(current_tags, "year"))
                current_genre = first_tag_text(read_field(current_tags, "genre"))
                # Un genre placeholder vaut un genre absent : MusicBrainz est
                # donc bien interrogé pour en obtenir un vrai.
                needs_genre = (not current_genre
                               or is_unusable_genre(current_genre))
                # L'original porte souvent l'année et le genre : on les reprend
                # avant de demander quoi que ce soit à MusicBrainz.
                src_year, src_genre = source_year_genre(
                    sources.get(os.path.abspath(path), ""))
                needs_year = needs_year and not src_year
                needs_genre = needs_genre and not src_genre
                album, year, genre, cover, group_id, artist_id = fetch_album_info(
                    rec, needs_year=needs_year, needs_genre=needs_genre,
                    cover_dir=cover_dir,
                    # Une pochette déjà embarquée évite un téléchargement.
                    need_cover=not has_embedded_cover(path),
                )
                year = year or src_year
                genre = genre or src_genre
                if not genre:
                    # Le release-group n'a rien : le genre de l'artiste est la
                    # dernière réponse gratuite (une requête par artiste).
                    genre = artist_genre(artist, artist_cache, artist_id)
                    if genre:
                        genre_from_artist += 1
                        log(f"      genre d'artiste : {genre}")
                    else:
                        artist_genres_skipped += 1
                entry = {"title": title, "artist": artist, "album": album,
                         "year": year, "genre": genre, "score": round(score, 4),
                         "delta": delta, "group_id": group_id}
                # Statut par champ : un 503 laisse « pending » à reprendre plus
                # tard sans refaire empreinte ni requête AcoustID.
                entry["pending"] = missing_fields(entry)
            if args.dry_run:
                lookup_cache.put(path, entry)
                log(f"      (dry-run) « {title} » — {artist}"
                    + (f" — {album} ({year})" if album else "")
                    + (f" — {genre}" if genre else ""))
                ok += 1
                continue
            desired = {"title": title, "artist": artist, "album": album,
                       "date": year, "genre": genre}
            try:
                audio = MutagenFile(path, easy=True)
                if audio is None:
                    raise MutagenError("format non géré")
                changed = False
                if not tags_up_to_date(audio.tags, desired):
                    write_fields(audio, desired)
                    changed = True
                # Un genre placeholder (« Inconnu ») n'est ni recopié ni conservé :
                # s'il n'y a rien de mieux à écrire, la balise est retirée.
                if not desired["genre"] and is_unusable_genre(
                        first_tag_text(read_field(audio.tags, "genre"))):
                    if drop_field(audio, "genre"):
                        log("      (genre placeholder retiré)")
                        changed = True
                if changed:
                    audio.save()
                else:
                    # Rien à écrire : ne pas toucher au fichier, sinon sa clé de
                    # cache (taille/mtime) change à chaque passage pour rien.
                    log("      (tags déjà à jour, rien réécrit)")
            except (MutagenError, OSError, TypeError, AttributeError) as e:
                # TypeError and AttributeError are NOT MutagenError, but they are
                # how mutagen reports a container/tag combination it cannot
                # express: the raw TypeError("'Torn' not a Frame instance") on a
                # frame-based container, an AttributeError on one without
                # add_tags. Such a raw exception used to abort the whole run 257
                # files in; now the copy is just counted as one failure.
                log(f"      balises impossibles : {e}")
                failed += 1
                failures.append({"source": None, "output": name,
                                 "stage": "identify",
                                 "reason": f"balises impossibles : {e}"})
                continue
            # Android updates embedded artwork only for Opus, whose custom writer
            # is Android-safe. Its jaudiotagger path intentionally writes text only
            # for MP3/FLAC/Vorbis; mirror that here rather than altering their art.
            if cover and isinstance(audio, OggOpus) and not cover_matches(path, cover):
                try:
                    set_cover(path, cover)
                except (MutagenError, OSError) as e:
                    log(f"      pochette non écrite : {e}")
            # Écrit APRÈS le taggage : la clé du cache est (chemin, taille, mtime),
            # que audio.save() et set_cover viennent de changer. Sinon l'entrée est
            # caduque au run suivant et les champs manquants repartent pour une
            # empreinte et une requête AcoustID au lieu d'une simple reprise.
            lookup_cache.put(path, entry, drop_key=cache_key)
            tagged.mark(path, missing_fields(entry), entry.get("artist"))
            pending_item = meta_pending_entry(name, entry)
            if pending_item:
                meta_pending.append(pending_item)
            log(f"      « {title} » — {artist}" + (f" — {album} ({year})" if album else "")
                + (f" — {genre}" if genre else "")
                + f"  (score {score:.2f}, Δ{delta_text(delta)}, "
                f"{time.monotonic() - t0:.1f} s)")
            ok += 1
        except Exception as e:      # garde-fou par copie
            # Une exception inattendue (mutagen qui lève autre chose, un
            # format exotique, une réponse réseau inattendue…) ne doit
            # jamais arrêter le passage : la copie compte un échec et les
            # suivantes sont traitées. KeyboardInterrupt et SystemExit,
            # eux, ne sont pas des Exception et remontent normalement.
            log(f"      échec inattendu : {type(e).__name__} : {e}")
            failed += 1
            unexpected += 1
            # `unexpected: true` marque l'entrée pour le GUI : il peut nommer
            # la copie fautive sans relire le journal (le chemin est `output`).
            failures.append({"source": None, "output": name,
                             "stage": "identify", "unexpected": True,
                             "reason": f"erreur inattendue : "
                                       f"{type(e).__name__} : {e}"})
            continue
    lookup_cache.save()
    tagged.save()
    artist_cache.save()
    if not getattr(args, "dry_run", False):
        write_tags_csv(out_root, lookup_cache, tagged)
    if incomplete:
        log(f"\n{incomplete} copie(s) déjà taguée(s) mais sans année/genre : "
            "ignorée(s) ce passage (listées dans meta_pending du rapport ; "
            "« réessayer les métadonnées » les redemande)")
    summary = (f"\nIdentification : {ok} tagués, {no_match} sans correspondance, "
               f"{failed} échecs")
    if unexpected:
        summary += f" (dont {unexpected} inattendu(s) : bug probable)"
    if incomplete:
        summary += f", {incomplete} sans année/genre (MusicBrainz muet)"
    if cached_hits:
        summary += f", {cached_hits} depuis le cache"
    if already_tagged:
        summary += f", {already_tagged} déjà tagués ignorés"
    if skipped_artists:
        summary += f", {skipped_artists} ignorés (artiste exclu)"
    if remembered_no_match:
        summary += f", {remembered_no_match} sans correspondance mémorisés"
    if genre_from_library:
        summary += f", {genre_from_library} genres repris de la bibliothèque"
    if genre_from_artist:
        summary += f", {genre_from_artist} genres d'artiste MusicBrainz"
    if dubious:
        summary += (f", {dubious} correspondance(s) douteuse(s) "
                    "(balises de la source conservées)")
    elapsed_id = time.monotonic() - t_start
    log(summary
        + (f" — {elapsed_id:.1f} s" if ok + no_match + failed else ""))
    return {"report": {"version": 1,
                       "command": getattr(args, "cmd", "identify"),
                       "source": os.path.abspath(args.source),
                       "output": out_root,
                       "elapsed_s": round(elapsed_id, 1),
                       "summary": {"tagged": ok, "no_match": no_match,
                                   "failed": failed,
                                   "unexpected": unexpected,
                                   "cached": cached_hits,
                                   "already_tagged": already_tagged,
                                   "skipped_artists": skipped_artists,
                                   "no_match_cached": remembered_no_match,
                                   "genre_from_library": genre_from_library,
                                   "genre_from_artist": genre_from_artist,
                                   "artist_genres_skipped": artist_genres_skipped,
                                   "dubious": dubious,
                                   "meta_pending": len(meta_pending)},
                       "failures": failures,
                       "meta_pending": meta_pending,
                       "network": {**NET.snapshot(),
                                   "breakers_opened": dict(BREAKER.opened)}}}


# ----------------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------------

# ----------------------------------------------------------------------------
# tag-sources / rename-files : mettre les ORIGINAUX à jour
# ----------------------------------------------------------------------------

SOURCE_TAG_JOURNAL = ".simplyconvert_source_tags.json"
RENAME_JOURNAL = ".simplyconvert_rename.json"
RENAME_PLAN_TSV = "rename_plan.tsv"
RENAME_TMP_SUFFIX = ".rvtmp"
DEFAULT_RENAME_PATTERN = "{track:02d}-{artist}-{title}"
RENAME_FIELDS = ("track", "disc", "artist", "title", "album", "year")
# Fichiers annexes qui portent le nom de la piste : ils suivent le renommage.
RENAME_SIDECARS = (".lrc", ".cue")
_NAME_UNSAFE = '<>:"/\\|?*'
# Noms refusés par Windows, même suivis d'une extension (« CON.flac »).
_WIN_RESERVED = frozenset(
    ["CON", "PRN", "AUX", "NUL"]
    + [f"COM{i}" for i in range(1, 10)]
    + [f"LPT{i}" for i in range(1, 10)])

# Balises recopiées de la copie vers l'original : le contrat (§4) sans les
# gains ReplayGain (mesurés sur la copie, pas sur l'original) ni la pochette
# (traitée à part, et seulement si l'original n'en a pas).
SOURCE_TAG_KEYS = ("title", "artist", "album", "albumartist", "tracknumber",
                   "tracktotal", "discnumber", "disctotal", "date", "genre",
                   "composer", "comment", "bpm", "isrc", "copyright",
                   "lyrics", "label", "catalognumber", "barcode")

_SOURCE_ID3_FRAMES = {
    "title": TIT2, "artist": TPE1, "album": TALB, "albumartist": TPE2,
    "date": TDRC, "genre": TCON, "composer": TCOM, "bpm": TBPM,
    "isrc": TSRC, "copyright": TCOP, "label": TPUB,
}
# Cadres qui portent une langue et une description (FrameID = « COMM::eng »).
_SOURCE_ID3_SPECIAL = {"comment": (COMM, {"lang": "eng", "desc": ""}),
                       "lyrics": (USLT, {"lang": "eng", "desc": ""})}
_SOURCE_TXXX = {"catalognumber", "barcode"}
_SOURCE_ID3_FRAME_NAMES = {
    "title": "TIT2", "artist": "TPE1", "album": "TALB", "albumartist": "TPE2",
    "date": "TDRC", "genre": "TCON", "composer": "TCOM", "bpm": "TBPM",
    "isrc": "TSRC", "copyright": "TCOP", "label": "TPUB", "comment": "COMM",
    "lyrics": "USLT", "tracknumber": "TRCK", "tracktotal": "TRCK",
    "discnumber": "TPOS", "disctotal": "TPOS",
    "catalognumber": "TXXX:CATALOGNUMBER", "barcode": "TXXX:BARCODE",
}


def _load_json(path: str, default):
    """JSON du disque, ou `default` s'il manque ou est d'une autre forme."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return default
    return data if isinstance(data, type(default)) else default


def _save_json_atomic(path: str, data) -> None:
    """Écrit un JSON d'un bloc (tmp + replace) : jamais un fichier tronqué."""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, ensure_ascii=False)
    os.replace(tmp, path)


def _source_values(path: str) -> dict:
    """{clé du contrat: [valeurs]} relu sur le disque, sans l'interface easy.

    Sert de contrôle après écriture : chaque valeur annoncée doit être là.
    « 3/12 » est coupé en `tracknumber` + `tracktotal`, comme le contrat.
    """
    values: dict = {}
    for name, items in _source_comments(path).items():
        values.setdefault(_id3_key(name), []).extend(items)
    for number, total in (("tracknumber", "tracktotal"),
                          ("discnumber", "disctotal")):
        if number not in values:
            continue
        heads = []
        for item in values[number]:
            head, _sep, tail = str(item).partition("/")
            heads.append(head.strip())
            if tail.strip():
                values.setdefault(total, []).append(tail.strip())
        values[number] = heads
    return values


def _write_source_tags(audio, fields: dict) -> set:
    """Écrit {clé du contrat: valeur} sur un conteneur FLAC, Ogg ou ID3.

    Renvoie les clés réellement posées : un conteneur ID3 range le total de
    pistes dans `TRCK` (« 3/12 »), pas dans une balise à part.
    """
    if audio.tags is None:
        audio.add_tags()
    tags = audio.tags
    written = set()
    if not isinstance(tags, ID3):
        for key, value in fields.items():
            if str(value or ""):
                audio[key] = [str(value)]
                written.add(key)
        return written
    for number, total_key, frame_class in (("tracknumber", "tracktotal", TRCK),
                                           ("discnumber", "disctotal", TPOS)):
        num = str(fields.get(number) or "")
        total = str(fields.get(total_key) or "")
        if not (num or total):
            continue
        tags.delall(frame_class.__name__)
        tags.add(frame_class(encoding=3,
                             text=[f"{num}/{total}" if total else num]))
        if num:
            written.add(number)
        if total:
            written.add(total_key)
    for key, value in fields.items():
        if not str(value or "") or key in ("tracknumber", "tracktotal",
                                            "discnumber", "disctotal"):
            continue
        frame_class = _SOURCE_ID3_FRAMES.get(key)
        if frame_class is not None:
            tags.delall(frame_class.__name__)
            tags.add(frame_class(encoding=3, text=[str(value)]))
            written.add(key)
            continue
        if key in _SOURCE_ID3_SPECIAL:
            frame_class, extra = _SOURCE_ID3_SPECIAL[key]
            tags.delall(frame_class.__name__)
            tags.add(frame_class(encoding=3, text=[str(value)], **extra))
            written.add(key)
            continue
        if key in _SOURCE_TXXX:
            desc = key.upper()
            tags.delall(f"TXXX:{desc}")
            tags.add(TXXX(encoding=3, desc=desc, text=[str(value)]))
            written.add(key)
    return written


def _write_source_cover(audio, data: bytes) -> None:
    """Pose la pochette de la copie sur l'original qui n'en a pas."""
    mime = ("image/png" if data.startswith(b"\x89PNG\r\n\x1a\n")
            else "image/jpeg")
    if isinstance(audio, FLAC):
        pic = Picture()
        pic.type, pic.mime, pic.desc = 3, mime, ""
        pic.data = data
        audio.add_picture(pic)
        return
    if audio.tags is not None and isinstance(audio.tags, ID3):
        audio.tags.add(APIC(encoding=3, mime=mime, type=3, desc="", data=data))
        return
    pic = Picture()
    pic.type, pic.mime, pic.desc = 3, mime, ""
    pic.data = data
    audio["metadata_block_picture"] = [base64.b64encode(pic.write())
                                       .decode("ascii")]


def _drop_source_field(audio, key: str) -> bool:
    """Retire une balise (retour en arrière : la valeur d'avant était vide)."""
    tags = audio.tags
    if tags is None:
        return False
    if isinstance(tags, ID3):
        frame = _SOURCE_ID3_FRAME_NAMES.get(key)
        if not frame:
            return False
        tags.delall(frame)
        return True
    return drop_field(audio, key)


def _drop_source_cover(audio, cover_sha: str = "") -> None:
    """Retire la SEULE pochette ajoutée par `tag-sources`.

    Une pochette que l'original portait déjà n'est jamais touchée : seule
    l'image dont l'empreinte est celle du journal s'en va.
    """
    def added(data: bytes) -> bool:
        return bool(cover_sha) and hashlib.sha256(data).hexdigest() == cover_sha

    if isinstance(audio, FLAC):
        keep = [pic for pic in audio.pictures
                if not (pic.data and added(pic.data))]
        audio.clear_pictures()
        for pic in keep:
            audio.add_picture(pic)
        return
    if audio.tags is not None and isinstance(audio.tags, ID3):
        frames = audio.tags.getall("APIC")
        keep = [frame for frame in frames
                if not (frame.data and added(frame.data))]
        if len(keep) != len(frames):
            audio.tags.delall("APIC")
            for frame in keep:
                audio.tags.add(frame)
        return
    if audio.tags is not None:
        raw = list(audio.tags.get("metadata_block_picture") or [])
        keep = []
        for item in raw:
            try:
                data = Picture(base64.b64decode(item)).data
            except (ValueError, TypeError):
                keep.append(item)
                continue
            if not (data and added(data)):
                keep.append(item)
        if len(keep) != len(raw):
            if keep:
                audio.tags["metadata_block_picture"] = keep
            else:
                audio.tags.pop("metadata_block_picture", None)


def tag_source_file(src: str, fields: dict, cover: bytes = b"") -> set:
    """Écrit `fields` (et `cover`) sur une copie temporaire de l'original,
    contrôle le résultat, puis met cette copie en place.

    L'original n'est jamais écrit en place : une coupure laisse un
    `.tags.tmp`, jamais un fichier à moitié réécrit. Les dates d'origine sont
    rendues après coup — sans elles, `--only-newer` reconvertirait toute la
    bibliothèque.
    """
    st = os.stat(src)
    tmp = src + ".tags.tmp"
    shutil.copy2(src, tmp)
    try:
        audio = MutagenFile(tmp)
        if audio is None:
            raise RuntimeError("format non reconnu")
        written = _write_source_tags(audio, fields) if fields else set()
        if cover:
            _write_source_cover(audio, cover)
        audio.save()
        values = _source_values(tmp)
        for key in written:
            want = str(fields.get(key) or "").strip()
            got = [str(item).strip() for item in values.get(key) or ()]
            if key in ("tracknumber", "discnumber"):
                want = _track_number(want)
                got = [_track_number(item) for item in got]
            if want not in got:
                raise RuntimeError(f"relecture : {key} absent "
                                   f"(attendu « {want} »)")
        if cover and not _source_picture(tmp):
            raise RuntimeError("pochette non relue")
        if abs(_mutagen_duration(tmp) - _mutagen_duration(src)) > 0.5:
            raise RuntimeError("durée changée")
        os.replace(tmp, src)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    os.utime(src, (st.st_atime, st.st_mtime))
    return written


def source_tag_plan(src_tags: dict, copy_tags: dict, overwrite=False) -> tuple:
    """Champs à écrire sur l'original, et valeurs d'avant (journal).

    Une valeur n'est écrite que si l'original ne la porte pas (ou si
    `overwrite`), jamais le genre placeholder, jamais ReplayGain.
    """
    fields, previous = {}, {}
    for key in SOURCE_TAG_KEYS:
        want = str(copy_tags.get(key) or "").strip()
        have = str(src_tags.get(key) or "").strip()
        if not want or want == have:
            continue
        if key == "genre" and is_unusable_genre(want):
            continue
        if have and not overwrite:
            continue
        fields[key] = want
        previous[key] = have
    return fields, previous


def _source_pair_list(src_root: str, out_root: str, manifest: dict) -> list:
    """Couples (original, copie) du manifeste dont les deux fichiers existent."""
    pairs = []
    for rel_src, rel_out in sorted((manifest or {}).items()):
        if not isinstance(rel_out, str):
            continue
        src = os.path.join(src_root, rel_src)
        copy = os.path.join(out_root, rel_out)
        if os.path.isfile(src) and os.path.isfile(copy):
            pairs.append((src, copy))
    return pairs


def _revert_one_source(src: str, entry: dict) -> None:
    """Remet les valeurs d'avant l'écriture (journal), et retire la pochette."""
    st = os.stat(src)
    tmp = src + ".tags.tmp"
    shutil.copy2(src, tmp)
    try:
        audio = MutagenFile(tmp)
        if audio is None:
            raise RuntimeError("format non reconnu")
        was = {key: value for key, value in (entry.get("was") or {}).items()}
        fields = {key: value for key, value in was.items()
                  if str(value or "").strip()}
        if fields:
            _write_source_tags(audio, fields)
        for key, value in was.items():
            if not str(value or "").strip():
                _drop_source_field(audio, key)
        if entry.get("cover"):
            _drop_source_cover(audio, str(entry.get("cover_sha") or ""))
        audio.save()
        os.replace(tmp, src)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    os.utime(src, (st.st_atime, st.st_mtime))


def cmd_tag_sources(args) -> dict:
    """Recopie sur les ORIGINAUX les balises que leur copie porte en plus.

    Rien n'est écrit si l'original a déjà une valeur (sauf `--overwrite`),
    jamais le genre placeholder ni ReplayGain. La pochette de la copie comble
    un original qui n'en a pas. Un manifeste absent ou un dossier vide ne fait
    rien : les originaux ne sont touchés que s'ils ont une copie identifiée.
    """
    if not args.output:
        sys.exit("tag-sources : précisez le dossier de sortie avec -o/--output "
                 "(son manifeste dit quelle copie correspond à quel original)")
    src_root = os.path.abspath(args.source)
    out_root = os.path.abspath(args.output)
    if not os.path.isdir(src_root) or not os.path.isdir(out_root):
        sys.exit(f"tag-sources : dossier introuvable ({src_root} ou {out_root})")
    guard_paths(src_root, out_root)
    t_start = time.monotonic()
    manifest = _load_json(os.path.join(out_root, MANIFEST_NAME), {})
    journal_path = os.path.join(out_root, SOURCE_TAG_JOURNAL)
    journal = _load_json(journal_path, {})
    entries = (journal.get("entries")
               if isinstance(journal.get("entries"), dict) else {})
    pairs = _source_pair_list(src_root, out_root, manifest)
    if getattr(args, "limit", None):
        pairs = pairs[:int(args.limit)]
    if getattr(args, "revert", False):
        return _revert_source_tags(src_root, out_root, pairs, entries,
                                   journal_path, t_start)
    dry = bool(getattr(args, "dry_run", False))
    log(f"\nBalises des originaux : {len(pairs)} couple(s) original/copie"
        + (" (simulation, rien écrit)" if dry else ""))
    tagged = covers = skipped = failed = 0
    failures: list = []
    for src, copy in pairs:
        st = os.stat(src)
        known = entries.get(src)
        if (not dry and isinstance(known, dict)
                and known.get("size") == st.st_size
                and int(known.get("mtime") or 0) == int(st.st_mtime)):
            skipped += 1
            continue
        fields, previous = source_tag_plan(read_copy_tags(src),
                                           read_copy_tags(copy),
                                           getattr(args, "overwrite", False))
        cover = b"" if _source_picture(src) else (_source_picture(copy) or b"")
        if not fields and not cover:
            continue
        rel = os.path.relpath(src, src_root)
        if dry:
            log(f"  (dry-run) {rel} : "
                + (", ".join(sorted(fields)) or "rien")
                + (" + pochette" if cover else ""))
            tagged += 1
            covers += bool(cover)
            continue
        try:
            written = tag_source_file(src, fields, cover)
        except (RuntimeError, MutagenError, OSError) as e:
            failed += 1
            failures.append({"source": rel,
                             "output": os.path.relpath(copy, out_root),
                             "stage": "tag_source", "reason": str(e)})
            log(f"  échec : {rel} — {e}")
            continue
        # Taille d'APRÈS écriture, date d'AVANT : le journal doit reconnaître
        # le fichier tel qu'il est au prochain passage (la date, elle, est
        # rendue volontairement).
        after = os.stat(src)
        entries[src] = {"size": after.st_size, "mtime": int(after.st_mtime),
                        "written": {key: fields.get(key, "") for key in written},
                        "was": previous, "cover": bool(cover),
                        "cover_sha": (hashlib.sha256(cover).hexdigest()
                                      if cover else ""),
                        "at": int(time.time())}
        tagged += 1
        covers += bool(cover)
        log(f"  {rel} : " + (", ".join(sorted(written)) or "rien")
            + (" + pochette" if cover else ""))
        if tagged % 50 == 0:
            _save_json_atomic(journal_path, {"version": 1, "entries": entries})
    if not dry:
        _save_json_atomic(journal_path, {"version": 1, "entries": entries})
    log(f"\nTag-sources : {tagged} original(aux) complété(s) dont {covers} "
        f"pochette(s), {skipped} déjà fait(s), {failed} échec(s)"
        + (" (simulation : rien écrit)" if dry else ""))
    return {"report": {"version": 1, "command": "tag-sources",
                       "source": src_root, "output": out_root,
                       "elapsed_s": round(time.monotonic() - t_start, 1),
                       "summary": {"pairs": len(pairs), "tagged": tagged,
                                   "covers": covers, "skipped": skipped,
                                   "failed": failed, "dry_run": dry},
                       "failures": failures}}


def _revert_source_tags(src_root: str, out_root: str, pairs: list, entries: dict,
                        journal_path: str, t_start: float) -> dict:
    """`--revert` : remet les balises d'avant, telles que le journal les a."""
    log(f"\nRetour en arrière : {len(entries)} original(aux) dans le journal")
    restored = failed = 0
    failures: list = []
    for src, _copy in pairs:
        entry = entries.get(src)
        if not isinstance(entry, dict):
            continue
        try:
            _revert_one_source(src, entry)
        except (RuntimeError, MutagenError, OSError) as e:
            failed += 1
            rel = os.path.relpath(src, src_root)
            failures.append({"source": rel, "stage": "tag_source",
                             "reason": str(e)})
            log(f"  échec : {rel} — {e}")
            continue
        entries.pop(src, None)
        restored += 1
        log(f"  {os.path.relpath(src, src_root)} : remis")
    _save_json_atomic(journal_path, {"version": 1, "entries": entries})
    log(f"\nTag-sources --revert : {restored} original(aux) remis, "
        f"{failed} échec(s)")
    return {"report": {"version": 1, "command": "tag-sources",
                       "source": src_root, "output": out_root,
                       "elapsed_s": round(time.monotonic() - t_start, 1),
                       "summary": {"reverted": restored, "failed": failed},
                       "failures": failures}}


def sanitize_name_part(text: str, limit: int = 80) -> str:
    """Fragment de nom sûr sur Linux, Windows et Android."""
    text = unicodedata.normalize("NFC", str(text or ""))
    text = text.translate({ord(ch): "_" for ch in _NAME_UNSAFE})
    text = "".join(ch for ch in text if ord(ch) >= 32)
    text = " ".join(text.split())
    text = text.strip(" .")[:limit].strip(" .")
    # « CON », « NUL », « COM1 »… : Windows refuse ces noms même avec une
    # extension. Un `_` les rend utilisables sans perdre le nom voulu.
    if text.split(".")[0].upper() in _WIN_RESERVED:
        text += "_"
    return text


def rename_values(tags: dict) -> dict:
    """Valeurs du gabarit de nom, depuis les balises de la copie."""
    track = _track_number(tags.get("tracknumber") or "")
    disc = _track_number(tags.get("discnumber") or "")
    return {"track": int(track) if track.isdigit() else 0,
            "disc": int(disc) if disc.isdigit() else 0,
            "artist": sanitize_name_part(tags.get("artist")),
            "title": sanitize_name_part(tags.get("title")),
            "album": sanitize_name_part(tags.get("album")),
            "year": sanitize_name_part(tags.get("date"))}


def rename_stem(tags: dict, pattern: str) -> str:
    """Nom sans extension ; "" si l'artiste ou le titre manque : on ne renomme
    jamais un fichier sur un nom vide."""
    values = rename_values(tags)
    if not values["artist"] or not values["title"]:
        return ""
    try:
        stem = pattern.format(**values)
    except (KeyError, IndexError, ValueError):
        return ""
    stem = sanitize_name_part(stem, limit=160)
    return stem if stem.strip(" -_.") else ""


def remap_tags_csv_paths(out_root: str, mapping: dict) -> int:
    """Réécrit la colonne `chemin` du tableau (ancien → nouveau).

    Aucune copie n'est relue : la taille et la date n'ont pas changé, seules
    les valeurs déjà écrites sont déplacées.
    """
    path = os.path.join(out_root, TAGS_CSV_NAME)
    rows = load_tags_csv(path)
    if not rows or not mapping:
        return 0
    moved = 0
    out = []
    for old_path, row in rows.items():
        new_path = mapping.get(old_path)
        if new_path:
            row = [new_path] + list(row[1:])
            moved += 1
        out.append(row)
    out.sort(key=lambda row: row[0])
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f, delimiter=";", lineterminator="\r\n")
            writer.writerow(TAGS_CSV_COLUMNS)
            writer.writerows(out)
        os.replace(tmp, path)
    except OSError as e:
        log(f"(tags.csv non réécrit : {e})")
        return 0
    return moved


def _follow_renames(out_root: str, renames: dict) -> int:
    """Caches et `tags.csv` suivent des chemins déjà renommés.

    Le manifeste, lui, est écrit par l'appelant. Rend le nombre de lignes de
    `tags.csv` déplacées.
    """
    if not renames:
        return 0
    lookup = LookupCache(os.path.join(out_root, LOOKUP_CACHE_NAME))
    rg_cache = RgCache(os.path.join(out_root, RG_CACHE_NAME))
    index = TaggedIndex(os.path.join(out_root, TAGGED_INDEX_NAME))
    for old_path, new_path in renames.items():
        lookup.remap_path(old_path, new_path)
        rg_cache.remap_path(old_path, new_path)
        index.remap_path(old_path, new_path)
    lookup.save()
    rg_cache.save()
    index.save()
    return remap_tags_csv_paths(
        out_root, {old: new for old, new in renames.items()
                   if old.startswith(out_root + os.sep)})


def _finish_interrupted_renames(src_root: str, out_root: str,
                                journal_path: str, manifest: dict) -> dict:
    """Après un arrêt : manifeste et caches suivent les noms déjà pris.

    Un passage interrompu laisse des fichiers au nouveau nom et un manifeste
    encore à l'ancien. Sans cette remise à jour, ces entrées deviennent
    mortes (la copie existe, son original n'est plus cité) et la reprise ne
    retrouve plus le couple.
    """
    journal = _load_json(journal_path, {})
    plan = journal.get("plan") if isinstance(journal.get("plan"), list) else []
    moves = {}
    for item in plan:
        if not isinstance(item, dict) or item.get("kind") != "audio":
            continue
        old, new = item.get("old"), item.get("new")
        if (isinstance(old, str) and isinstance(new, str)
                and not os.path.exists(old) and os.path.isfile(new)):
            moves[old] = new
    if not moves:
        return manifest
    new_manifest = {}
    for rel_src, rel_out in (manifest or {}).items():
        if not isinstance(rel_out, str):
            continue
        src = moves.get(os.path.join(src_root, rel_src),
                        os.path.join(src_root, rel_src))
        copy = moves.get(os.path.join(out_root, rel_out),
                         os.path.join(out_root, rel_out))
        new_manifest[os.path.relpath(src, src_root)] = \
            os.path.relpath(copy, out_root)
    try:
        write_manifest_atomic(os.path.join(out_root, MANIFEST_NAME),
                              new_manifest)
    except OSError as e:
        log(f"(manifeste non écrit : {e})")
    moved_rows = _follow_renames(out_root, moves)
    log(f"Rename : reprise — {len(moves)} fichier(s) du passage interrompu "
        f"déjà au nouveau nom ; manifeste, caches et "
        f"{moved_rows} ligne(s) de {TAGS_CSV_NAME} suivis")
    # Tout le plan est terminé : plus rien n'attend au prochain passage. Le
    # garder ferait rejouer la reprise à chaque lancement.
    settled = all(
        isinstance(item, dict) and isinstance(item.get("old"), str)
        and isinstance(item.get("new"), str)
        and not os.path.exists(item["old"])
        and not os.path.exists(item["old"] + RENAME_TMP_SUFFIX)
        and os.path.exists(item["new"])
        for item in plan)
    if plan and settled:
        try:
            os.remove(journal_path)
            log("Rename : journal de reprise effacé (passage terminé)")
        except OSError:
            pass
    return new_manifest


def resume_rename_journal(path: str) -> int:
    """Termine les renommages d'un plan interrompu (`.rvtmp` → nom final)."""
    journal = _load_json(path, {})
    plan = journal.get("plan") if isinstance(journal.get("plan"), list) else []
    done = 0
    for item in plan:
        old, new = (item or {}).get("old"), (item or {}).get("new")
        if not (isinstance(old, str) and isinstance(new, str)):
            continue
        tmp = old + RENAME_TMP_SUFFIX
        if not os.path.exists(old) and os.path.exists(tmp):
            try:
                os.rename(tmp, new)
                done += 1
            except OSError as e:
                log(f"  reprise impossible ({os.path.basename(tmp)}) : {e}")
    if done:
        log(f"Rename : {done} fichier(s) d'un passage interrompu terminé(s)")
    return done


def _cue_rewrite(path: str, old_name: str, new_name: str) -> None:
    """Un `.cue` cite son fichier audio : la ligne `FILE` suit le renommage."""
    try:
        with open(path, encoding="utf-8", errors="surrogateescape") as f:
            text = f.read()
    except OSError:
        return
    if old_name not in text:
        return
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8",
                  errors="surrogateescape") as f:
            f.write(text.replace(old_name, new_name))
        os.replace(tmp, path)
    except OSError as e:
        log(f"(cue non réécrit : {e})")


def cmd_rename_files(args) -> dict:
    """Renomme chaque original et sa copie sur le même modèle.

    Même nom des deux côtés (`03-Artiste-Titre.flac` / `.ogg`) : la garde
    « destination déjà présente » reconnaît toujours la copie de sa source.
    Les noms viennent des balises de la COPIE (valeurs définitives). Le
    manifeste, les caches et `tags.csv` suivent dans le même passage : la
    taille et la date ne changent pas, donc rien n'est réidentifié. Un plan
    est écrit avant le premier `rename` ; un arrêt laisse une reprise.
    """
    if not args.output:
        sys.exit("rename-files : précisez le dossier de sortie avec -o/--output")
    src_root = os.path.abspath(args.source)
    out_root = os.path.abspath(args.output)
    if not os.path.isdir(src_root) or not os.path.isdir(out_root):
        sys.exit(f"rename-files : dossier introuvable ({src_root} ou {out_root})")
    guard_paths(src_root, out_root)
    pattern = getattr(args, "pattern", "") or DEFAULT_RENAME_PATTERN
    try:
        pattern.format(track=0, disc=0, artist="a", title="t", album="",
                       year="")
    except (KeyError, IndexError, ValueError) as e:
        sys.exit(f"rename-files : gabarit invalide ({e}) — champs possibles : "
                 + ", ".join(RENAME_FIELDS))
    t_start = time.monotonic()
    journal_path = os.path.join(out_root, RENAME_JOURNAL)
    manifest = _load_json(os.path.join(out_root, MANIFEST_NAME), {})
    if not getattr(args, "dry_run", False):
        resume_rename_journal(journal_path)
        # Un arrêt peut laisser des fichiers au nouveau nom et un manifeste
        # à l'ancien : remise d'aplomb avant de recalculer les couples.
        manifest = _finish_interrupted_renames(src_root, out_root,
                                               journal_path, manifest)
    pairs = _source_pair_list(src_root, out_root, manifest)
    if getattr(args, "limit", None):
        pairs = pairs[:int(args.limit)]
    if not pairs:
        log("Rename : aucun couple original/copie dans le manifeste, rien à faire")
        return {"report": {"version": 1, "command": "rename-files",
                           "source": src_root, "output": out_root,
                           "elapsed_s": 0.0,
                           "summary": {"pairs": 0, "renamed": 0}}}

    # Noms déjà pris par un fichier qu'on ne renomme pas (les nôtres libèrent
    # leur place : tout passe par un nom temporaire avant le nom final).
    leaving = {(os.path.relpath(os.path.dirname(path), root),
                os.path.basename(path).casefold())
               for root, path in [(src_root, s) for s, _c in pairs]
               + [(out_root, c) for _s, c in pairs]}
    folder_names: dict = {}

    def taken(rel_dir: str, name: str) -> bool:
        for root in (src_root, out_root):
            key = (root, rel_dir)
            if key not in folder_names:
                try:
                    folder_names[key] = {item.casefold() for item in
                                         os.listdir(os.path.join(root, rel_dir))}
                except OSError:
                    folder_names[key] = set()
            if name.casefold() in folder_names[key]:
                return True
        return False

    plan: list = []
    reserved: set = set()
    skipped = 0
    # Une ligne de progression de temps en temps : lire 9 000 pochettes de
    # copies prend des minutes, et sans compteur la commande semble figée.
    # Le format « [i/total] » alimente la barre de la GUI.
    total_pairs = len(pairs)
    step = max(1, total_pairs // 200)
    for index, (src, copy) in enumerate(pairs, 1):
        if index % step == 0 or index == total_pairs:
            log(f"  [{index}/{total_pairs}] analyse : "
                f"{os.path.relpath(src, src_root)}")
        stem = rename_stem(read_copy_tags(copy), pattern)
        if not stem:
            skipped += 1
            continue
        rel_dir = os.path.relpath(os.path.dirname(src), src_root)
        candidate, number = stem, 2
        while (rel_dir, candidate.casefold()) in reserved or \
                (taken(rel_dir, candidate) and
                 (rel_dir, candidate.casefold()) not in leaving):
            candidate = f"{stem} ({number})"
            number += 1
        reserved.add((rel_dir, candidate.casefold()))
        for root, path, ext in ((src_root, src, os.path.splitext(src)[1]),
                                (out_root, copy, os.path.splitext(copy)[1])):
            new_path = os.path.join(os.path.dirname(path), candidate + ext)
            if path != new_path:
                plan.append({"kind": "audio", "old": path, "new": new_path})
        for root, path in ((src_root, src), (out_root, copy)):
            side_stem = os.path.splitext(path)[0]
            for ext in RENAME_SIDECARS:
                side = side_stem + ext
                if not os.path.isfile(side):
                    continue
                plan.append({"kind": "sidecar", "old": side,
                             "new": os.path.join(os.path.dirname(path),
                                                 candidate + ext),
                             "cue": os.path.basename(path),
                             "cue_new": candidate
                                       + os.path.splitext(path)[1]})
    tsv = os.path.join(out_root, RENAME_PLAN_TSV)
    try:
        with open(tsv, "w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f, delimiter="\t", lineterminator="\n")
            writer.writerow(["ancien", "nouveau"])
            for item in plan:
                writer.writerow([item["old"], item["new"]])
    except OSError as e:
        log(f"(plan non écrit : {e})")
    log(f"\nRename : {len(plan)} fichier(s) à renommer, {skipped} gardé(s) "
        f"(artiste ou titre manquant)")
    if getattr(args, "dry_run", False):
        for item in plan[:50]:
            root = (out_root if item["old"].startswith(out_root + os.sep)
                    else src_root)
            log(f"  (dry-run) {os.path.relpath(item['old'], root)} → "
                f"{os.path.basename(item['new'])}")
        if len(plan) > 50:
            log(f"  … {len(plan) - 50} autre(s) (voir {RENAME_PLAN_TSV})")
        log(f"  plan complet : {tsv}")
        return {"report": {"version": 1, "command": "rename-files",
                           "source": src_root, "output": out_root,
                           "elapsed_s": round(time.monotonic() - t_start, 1),
                           "summary": {"pairs": len(pairs),
                                       "planned": len(plan),
                                       "skipped": skipped,
                                       "dry_run": True},
                           "plan": plan}}
    if not plan:
        log("Rename : tous les noms suivent déjà le modèle, rien à faire")
        return {"report": {"version": 1, "command": "rename-files",
                           "source": src_root, "output": out_root,
                           "elapsed_s": round(time.monotonic() - t_start, 1),
                           "summary": {"pairs": len(pairs), "renamed": 0}}}

    _save_json_atomic(journal_path, {"version": 1, "at": int(time.time()),
                                     "plan": [{"old": item["old"],
                                               "new": item["new"],
                                               "kind": item["kind"]}
                                              for item in plan]})
    failures: list = []
    # Phase 1 : chaque fichier quitte son ancien nom (échanges et casse).
    for item in plan:
        try:
            if os.path.exists(item["old"]):
                os.rename(item["old"], item["old"] + RENAME_TMP_SUFFIX)
        except OSError as e:
            failures.append({"source": item["old"], "stage": "rename",
                             "reason": str(e)})
    # Phase 2 : vers le nom définitif.
    renamed = 0
    # Compté à part : l'original et sa copie (`y.ogg`) prennent le même nom,
    # et le journal doit pouvoir le montrer.
    renamed_copies = 0
    total_items = len(plan)
    step_item = max(1, total_items // 200)
    for index, item in enumerate(plan, 1):
        if index % step_item == 0 or index == total_items:
            root = (out_root if item["old"].startswith(out_root + os.sep)
                    else src_root)
            log(f"  [{index}/{total_items}] renommage : "
                f"{os.path.relpath(item['old'], root)} → "
                f"{os.path.basename(item['new'])}")
        tmp = item["old"] + RENAME_TMP_SUFFIX
        if not os.path.exists(tmp):
            continue
        try:
            os.rename(tmp, item["new"])
        except OSError as e:
            failures.append({"source": item["old"], "stage": "rename",
                             "reason": str(e)})
            # Nom refusé par le système (caractère interdit, chemin trop long
            # sous Windows…) : on rend tout de suite son nom d'origine au lieu
            # de laisser un `.rvtmp` jusqu'au prochain passage.
            try:
                os.rename(tmp, item["old"])
            except OSError:
                pass
            continue
        renamed += 1
        if item["old"].startswith(out_root + os.sep):
            renamed_copies += 1
        if item["kind"] == "sidecar" and item["old"].endswith(".cue"):
            _cue_rewrite(item["new"], item["cue"], item["cue_new"])

    # Manifeste, caches et tableau suivent les nouveaux chemins.
    renames = {item["old"]: item["new"] for item in plan
               if item["kind"] == "audio" and os.path.exists(item["new"])}
    new_manifest = {}
    for rel_src, rel_out in manifest.items():
        if not isinstance(rel_out, str):
            continue
        src_path = renames.get(os.path.join(src_root, rel_src),
                               os.path.join(src_root, rel_src))
        out_path = renames.get(os.path.join(out_root, rel_out),
                               os.path.join(out_root, rel_out))
        new_manifest[os.path.relpath(src_path, src_root)] = \
            os.path.relpath(out_path, out_root)
    try:
        write_manifest_atomic(os.path.join(out_root, MANIFEST_NAME),
                              new_manifest)
    except OSError as e:
        log(f"(manifeste non écrit : {e})")
    moved_rows = _follow_renames(out_root, renames)
    if not failures:
        try:
            os.remove(journal_path)
        except OSError:
            pass
    log(f"\nRename : {renamed} fichier(s) renommé(s) "
        f"({renamed - renamed_copies} original(aux) et annexes, "
        f"{renamed_copies} copie(s)), {len(failures)} échec(s), "
        f"{moved_rows} ligne(s) de {TAGS_CSV_NAME} suivie(s)"
        + ("" if not failures else f" — reprise : relancer la commande"))
    return {"report": {"version": 1, "command": "rename-files",
                       "source": src_root, "output": out_root,
                       "elapsed_s": round(time.monotonic() - t_start, 1),
                                                          "summary": {"pairs": len(pairs), "planned": len(plan),
                                   "renamed": renamed,
                                   "copies": renamed_copies,
                                   "skipped": skipped,
                                   "csv_rows": moved_rows,
                                   "failed": len(failures)},
                       "failures": failures}}


def main():
    ap = argparse.ArgumentParser(description="SimplyConvert — companion PC de SimplyPlay")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add_common(p):
        p.add_argument("source", help="dossier musical à traiter")
        p.add_argument("-o", "--output", help="dossier de sortie (copies Ogg)")
        p.add_argument("--report", metavar="FICHIER",
                       help="rapport JSON de fin (défaut : "
                            f"<sortie>/{REPORT_NAME})")
        p.add_argument("--retry-report", dest="retry_report", metavar="FICHIER",
                       help="ne retraiter que les fichiers en échec de ce "
                            "rapport")

    p = sub.add_parser("compress", help="compresser la bibliothèque en Ogg/Opus")
    add_common(p)
    p.add_argument("--bitrate", type=int, default=DEFAULT_BITRATE_KBPS,                    choices=[128, 160, 180, 256])
    p.add_argument("--auto-volume", dest="auto_volume", action="store_true", default=True)
    p.add_argument("--no-auto-volume", dest="auto_volume", action="store_false")
    p.add_argument("--fast", action="store_true",
                   help="exécuter à pleine vitesse (pas de priorité basse)")
    p.add_argument("--jobs", type=int, default=default_jobs(), metavar="N",
                   help="fichiers encodés en parallèle (défaut : cœurs - 1)")
    p.add_argument("--only-newer", dest="only_newer", action="store_true",
                   help="ne traiter que les sources plus récentes que leur copie")
    p.add_argument("--prune", action="store_true",
                   help="lister les copies dont la source a disparu et les "
                        "entrées de manifeste orphelines (rien n'est supprimé)")
    p.add_argument("--prune-delete", dest="prune_delete", action="store_true",
                   help="supprimer réellement ces copies (implique --prune)")
    p.add_argument("--dry-run", action="store_true")

    p = sub.add_parser("prune", help="supprimer les copies de sortie sans source")
    p.add_argument("source", help="dossier musical d'origine")
    p.add_argument("-o", "--output", help="dossier de sortie (copies)")
    p.add_argument("--report", metavar="FICHIER",
                   help="rapport JSON du nettoyage")
    p.add_argument("--delete", action="store_true",
                   help="supprimer réellement (sans ce drapeau : simple liste)")

    p = sub.add_parser("repair", help="remettre les balises de l'original sur "
                                       "les copies mal identifiées")
    p.add_argument("source", help="dossier musical d'origine")
    p.add_argument("-o", "--output", help="dossier de sortie (copies)")
    p.add_argument("--report", metavar="FICHIER", help="rapport JSON")
    p.add_argument("--dry-run", action="store_true",
                   help="lister les copies douteuses sans rien écrire")

    p = sub.add_parser("tag-sources",
                       help="recopier sur les originaux les balises que la "
                            "copie porte en plus")
    p.add_argument("source", help="dossier musical d'origine")
    p.add_argument("-o", "--output", help="dossier de sortie (copies)")
    p.add_argument("--report", metavar="FICHIER", help="rapport JSON")
    p.add_argument("--dry-run", action="store_true",
                   help="lister les originaux à compléter sans rien écrire")
    p.add_argument("--overwrite", action="store_true",
                   help="remplacer aussi une valeur déjà présente mais "
                        "différente sur l'original")
    p.add_argument("--revert", action="store_true",
                   help="remettre les balises d'avant l'écriture (journal)")
    p.add_argument("--limit", type=int, metavar="N",
                   help="ne traiter que les N premiers couples")

    p = sub.add_parser("rename-files",
                       help="renommer chaque original et sa copie sur le "
                            "même modèle")
    p.add_argument("source", help="dossier musical d'origine")
    p.add_argument("-o", "--output", help="dossier de sortie (copies)")
    p.add_argument("--report", metavar="FICHIER", help="rapport JSON")
    p.add_argument("--pattern", default=DEFAULT_RENAME_PATTERN,
                   metavar="GABARIT",
                   help="gabarit du nom (défaut : "
                        f"{DEFAULT_RENAME_PATTERN!r} ; champs : "
                        + ", ".join(RENAME_FIELDS) + ")")
    p.add_argument("--dry-run", action="store_true",
                   help="écrire le plan sans renommer")
    p.add_argument("--limit", type=int, metavar="N",
                   help="ne traiter que les N premiers couples")

    p = sub.add_parser("identify", help="identifier et taguer les copies compressées")
    add_common(p)
    p.add_argument("--jobs", type=int, default=default_identify_jobs(), metavar="N",
                   help="empreintes calculées en parallèle (défaut : min(4, "
                        "cœurs)) — les requêtes restent une à une")
    p.add_argument("--skip-artist", dest="skip_artist", action="append",
                   metavar="NOM",
                   help="ne jamais identifier cet artiste (répétable)")
    p.add_argument("--dry-run", action="store_true")

    p = sub.add_parser("compressidentify", help="compress puis identify (taggage + compression)")
    add_common(p)
    p.add_argument("--bitrate", type=int, default=DEFAULT_BITRATE_KBPS,                    choices=[128, 160, 180, 256])
    p.add_argument("--auto-volume", dest="auto_volume", action="store_true", default=True)
    p.add_argument("--no-auto-volume", dest="auto_volume", action="store_false")
    p.add_argument("--fast", action="store_true",
                   help="exécuter à pleine vitesse (pas de priorité basse)")
    p.add_argument("--jobs", type=int, default=default_jobs(), metavar="N",
                   help="fichiers encodés en parallèle (défaut : cœurs - 1)")
    p.add_argument("--only-newer", dest="only_newer", action="store_true",
                   help="ne traiter que les sources plus récentes que leur copie")
    p.add_argument("--prune", action="store_true",
                   help="lister les copies dont la source a disparu et les "
                        "entrées de manifeste orphelines (rien n'est supprimé)")
    p.add_argument("--prune-delete", dest="prune_delete", action="store_true",
                   help="supprimer réellement ces copies (implique --prune)")
    p.add_argument("--skip-artist", dest="skip_artist", action="append",
                   metavar="NOM",
                   help="ne jamais identifier cet artiste (répétable)")
    p.add_argument("--dry-run", action="store_true")

    args = ap.parse_args()
    # Un seul passage par dossier de sortie : manifeste, `tags.csv` et journal
    # de renommage ne s'écrasent plus entre deux lancements.
    lock = acquire_output_lock(args)
    res: dict = {}
    if args.cmd == "compress":
        res = cmd_compress(args) or {}
    elif args.cmd == "identify":
        res = cmd_identify(args) or {}
    elif args.cmd == "prune":
        res = cmd_prune(args) or {}
    elif args.cmd == "repair":
        res = cmd_repair(args) or {}
    elif args.cmd == "tag-sources":
        res = cmd_tag_sources(args) or {}
    elif args.cmd == "rename-files":
        res = cmd_rename_files(args) or {}
    elif args.cmd == "compressidentify":
        res = cmd_compress(args) or {}
        identified = cmd_identify(args, compress_result=res) or {}
        extra = identified.get("report") or {}
        if extra:
            report = res.get("report") or {"output": extra.get("output")}
            report.setdefault("failures", []).extend(extra.get("failures") or [])
            report["identification"] = extra.get("summary") or {}
            report["meta_pending"] = extra.get("meta_pending") or []
            report["network"] = extra.get("network") or {}
            res["report"] = report

    # Rapport unique, écrit une fois que toutes les étapes ont parlé.
    report = res.get("report") or {}
    if report and report.get("output"):
        report["command"] = args.cmd
        write_report(args.report or os.path.join(report["output"], REPORT_NAME),
                     report)
    # Le verrou tombe avant le retour : un appelant qui relance `main()` dans le
    # même processus (tests, GUI) ne se retrouve pas bloqué par lui-même.
    if lock is not None:
        lock.release()


if __name__ == "__main__":
    main()
