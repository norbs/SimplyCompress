#!/usr/bin/env python3
"""SimplyConvert GUI — single-window front-end for simplyconvert.py.

One screen: source folder, output folder, mode, bitrate, cores, auto-volume,
dry-run — and an Apply button that streams the engine's log live into the
window, with a progress bar, an ETA, a Cancel button, an "open folder" button
and a failures panel fed by the engine's JSON report. Pure tkinter (Python
stdlib): no extra dependency, identical on Linux, macOS and Windows.

Run it with `python3 simplyconvert_gui.py` (or via run_gui.sh / run_gui.bat).
"""

import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk

APP_DIR = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(APP_DIR, "simplyconvert.py")

# Dossiers pré-remplis au démarrage : la bibliothèque et son arbre de sortie
# Ogg, à côté d'elle ("Musique" -> "Musique_ogg", le suffixe déjà utilisé par
# le bouton Parcourir). expanduser garde le même chemin sur macOS/Windows.
DEFAULT_SRC = os.path.expanduser("~/Musique")
DEFAULT_OUT = os.path.expanduser("~/Musique_ogg")

# Gabarit de renommage proposé au premier lancement : la même valeur que
# DEFAULT_RENAME_PATTERN du moteur (un test le vérifie).
DEFAULT_RENAME_PATTERN = "{track:02d}-{artist}-{title}"

MODE_CHOICES = ["compressidentify", "compress", "identify"]
BITRATE_CHOICES = [128, 160, 180, 256]

# Réglages de la dernière session (dossiers, mode, débit, cœurs…), rangés à
# côté du script : une copie du dossier emporte ses réglages et rien n'est
# écrit ailleurs sur la machine. Ce fichier est local, pas du code : il est
# ignoré par git (.gitignore). Si le dossier de l'application n'est pas
# inscriptible (installation système, /usr/local, dépôt en lecture seule),
# repli sur ~/.music_compress/gui.json.
SETTINGS_NAME = "gui.json"


def default_settings_path() -> str:
    """Fichier de réglages : à côté du script s'il est inscriptible."""
    if os.access(APP_DIR, os.W_OK):
        return os.path.join(APP_DIR, SETTINGS_NAME)
    return os.path.join(os.path.expanduser("~"), ".music_compress", SETTINGS_NAME)


SETTINGS_PATH = default_settings_path()

# Le moteur journalise « [12/345] … » : c'est ce qui alimente la progression.
PROGRESS_RE = re.compile(r"\[(\d+)/(\d+)\]")
# L'appli doit montrer qu'elle travaille au moins toutes les 5 s : un rappel
# par seconde réécrit la ligne « fichier en cours · temps écoulé ». Le journal,
# lui, reste propre : il ne reçoit plus de lignes de battement.
TICK_MS = 1000
# Lignes insérées par passage de la pompe : une rafale de milliers de lignes
# gelait la fenêtre plusieurs secondes (défilement recalculé à chaque ligne).
MAX_LINES_PER_PUMP = 400
# Tk garde le journal en mémoire : au-delà, les plus anciennes lignes sont
# oubliées (15 000 lignes ≈ plusieurs heures de traitement).
MAX_LOG_LINES = 15_000


# Rapport du dernier traitement, écrit par le moteur (--report) : il alimente
# le panneau d'échecs et le bouton « réessayer ». Rangé à côté de gui.json,
# donc il suit la même règle de repli (dossier de l'app ou ~/.music_compress).
def default_report_path() -> str:
    return os.path.join(os.path.dirname(SETTINGS_PATH), "report.json")


def prune_command(src: str, out: str, report: str, delete: bool = False) -> list:
    """Commande de balayage des copies sans source (`prune`).

    Sans `delete`, le moteur ne fait que lister : le dossier de sortie n'est
    pas modifié avant l'accord de l'utilisateur.
    """
    cmd = [sys.executable, "-u", SCRIPT, "prune", src, "-o", out,
           "--report", report]
    if delete:
        cmd.append("--delete")
    return cmd


def default_prune_report() -> str:
    return os.path.join(tempfile.gettempdir(), "simplyconvert_prune.json")


def tag_sources_command(src: str, out: str, report: str = "",
                        dry_run: bool = False) -> list:
    """Commande de taggage des ORIGINAUX (`tag-sources`).

    Les balises viennent des copies : dès que `dry_run` est faux, les
    originaux sont modifiés pour de bon, d'où la confirmation dans la fenêtre.
    """
    cmd = [sys.executable, "-u", SCRIPT, "tag-sources", src, "-o", out]
    if report:
        cmd += ["--report", report]
    if dry_run:
        cmd.append("--dry-run")
    return cmd


def rename_files_command(src: str, out: str, report: str = "",
                         pattern: str = "", dry_run: bool = False) -> list:
    """Commande de renommage des originaux et de leurs copies (`rename-files`).

    `pattern` est le gabarit montré dans la fenêtre (champs `track`, `disc`,
    `artist`, `title`, `album`, `year`) ; vide, le moteur reprend son défaut.
    """
    cmd = [sys.executable, "-u", SCRIPT, "rename-files", src, "-o", out]
    if report:
        cmd += ["--report", report]
    if pattern:
        cmd += ["--pattern", pattern]
    if dry_run:
        cmd.append("--dry-run")
    return cmd


def rename_pattern_error(pattern: str) -> str:
    """Message d'erreur d'un gabarit de nom, ou "" s'il est utilisable.

    Le contrôle est le même que celui du moteur : un champ inconnu est refusé
    avant de lancer quoi que ce soit.
    """
    from simplyconvert import RENAME_FIELDS
    if not (pattern or "").strip():
        return "Le gabarit est vide."
    try:
        pattern.format(track=0, disc=0, artist="a", title="t", album="",
                       year="")
    except (KeyError, IndexError, ValueError) as e:
        return (f"Gabarit invalide ({e}).\n\nChamps possibles : "
                + ", ".join(RENAME_FIELDS))
    return ""


def run_prune(src: str, out: str, report: str = "", delete: bool = False):
    """Lance le balayage : renvoie (plan, lignes du journal)."""
    report = report or default_prune_report()
    try:
        os.remove(report)
    except OSError:
        pass
    result = subprocess.run(prune_command(src, out, report, delete),
                            capture_output=True, text=True, encoding="utf-8",
                            errors="replace")
    lines = (result.stdout or "").splitlines()
    plan: dict = {}
    try:
        with open(report, encoding="utf-8") as f:
            plan = (json.load(f).get("prune") or {})
    except (OSError, json.JSONDecodeError, AttributeError):
        pass
    return plan, lines


def metadata_retry_args(report_path: str, pending: list) -> list:
    """Arguments de reprise des seules métadonnées incomplètes.

    Aucun réencodage : la reprise passe par `identify`, qui ne redemande que
    l'année/le genre manquants des copies listées par le rapport.
    """
    return ["--retry-report", report_path] if pending else []


# Mots qui signalent une ligne d'erreur du moteur dans le journal.
ERROR_WORDS = ("échec", "impossible", "illisible", "non écrite", "indisponible",
               "Erreur", "erreur", "introuvable")


def log_tag(line: str):
    """Tag Tk d'une ligne de journal : erreur, succès, ou grisé."""
    if any(word in line for word in ERROR_WORDS):
        return "err"
    if line.strip().startswith("→"):
        return "ok"
    if line.startswith("  "):
        return "dim"
    return None


def last_file_from(line: str) -> str:
    """Fichier cité par une ligne de progression du moteur.

    «   [12/345] conversion : Jazz/x.flac » -> « Jazz/x.flac » ;
    «   [12/345] Jazz/x.ogg » (identification) -> « Jazz/x.ogg ».
    """
    match = PROGRESS_RE.search(line)
    if not match:
        return ""
    rest = line[match.end():].strip()
    if not rest:
        return ""
    if " : " in rest:
        rest = rest.rsplit(" : ", 1)[1].strip()
    return rest


def pending_note(items: list) -> str:
    """« 3 copies aux métadonnées incomplètes — reprise prévue dans 1 h »."""
    items = [item for item in items or [] if isinstance(item, dict)]
    if not items:
        return ""
    count = len(items)
    plural = "s" if count > 1 else ""
    due = [int(item.get("next_try") or 0) for item in items]
    due = [stamp for stamp in due if stamp > 0]
    prefix = f"{count} copie{plural} aux métadonnées incomplètes"
    if not due:
        return f"{prefix} — reprise prévue"
    wait = max(0.0, min(due) - time.time())
    return f"{prefix} — reprise prévue dans {human_duration(wait)}"


# Copies fautives nommées dans le panneau : au-delà, le compte suffit à le
# rendre illisible (le journal, lui, garde toutes les lignes).
UNEXPECTED_NAMES_SHOWN = 3


def unexpected_failures(items: list) -> list:
    """Copies dont l'échec vient du garde-fou (entrée `unexpected: true`)."""
    names = []
    for item in items or []:
        if isinstance(item, dict) and item.get("unexpected"):
            name = item.get("output") or item.get("source")
            if name:
                names.append(str(name))
    return names


def failures_note(count: int, unexpected: int = 0, names=()) -> str:
    """« 4 échec(s) — voir le journal (dont 1 inattendu : bug probable) — a.ogg ».

    `unexpected` sépare les exceptions inattendues du moteur (bug ou fichier
    exotique) des échecs réseau passagers : les premières ne guériront pas
    d'un simple « réessayer », qui les relance pourtant comme les autres.
    `names` (voir `unexpected_failures`) nomme les copies fautives sur place,
    sans obliger à fouiller le journal.
    """
    try:
        count = int(count)
    except (TypeError, ValueError):
        return ""
    try:
        unexpected = int(unexpected or 0)
    except (TypeError, ValueError):
        unexpected = 0              # rapport ancien ou valeur inattendue
    if count <= 0:
        return ""
    note = f"{count} échec(s) — voir le journal"
    if unexpected > 0:
        note += (f" (dont {unexpected} inattendu(s) : bug probable, "
                 "pas une panne réseau)")
        names = [str(name) for name in names or () if name]
        shown = names[:UNEXPECTED_NAMES_SHOWN]
        if shown:
            note += " — " + ", ".join(shown)
            if len(names) > len(shown):
                note += f" (+{len(names) - len(shown)})"
    return note


def heartbeat_text(name: str, elapsed: float, tick: int) -> str:
    """Ligne « en cours » : l'icône alterne à chaque appel (preuve de vie)."""
    icon = "⏳" if tick % 2 else "⌛"
    return f"{icon} {name or 'en cours'} · {human_duration(elapsed)}"


def human_duration(seconds: float) -> str:
    """« 12 s », « 4 min 20 s », « 1 h 05 »."""
    total = int(round(seconds))
    if total < 60:
        return f"{total} s"
    minutes, secs = divmod(total, 60)
    if minutes < 60:
        return f"{minutes} min {secs:02d} s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes:02d}"


def default_jobs() -> int:
    """Parallélisme par défaut : un cœur laissé libre à la machine."""
    return max(1, (os.cpu_count() or 1) - 1)


def load_settings() -> dict:
    """Réglages de la dernière session ; dict vide au premier lancement."""
    try:
        with open(SETTINGS_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def save_settings(values: dict) -> None:
    """Écrit les réglages ; un échec d'écriture ne casse jamais l'interface."""
    try:
        os.makedirs(os.path.dirname(SETTINGS_PATH), exist_ok=True)
        tmp = SETTINGS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(values, f, indent=1, ensure_ascii=False)
        os.replace(tmp, SETTINGS_PATH)
    except OSError:
        pass


def resume_settings(saved: dict) -> dict:
    """Réglages de la dernière session, s'ils sont encore utilisables.

    Un dossier source déplacé ou supprimé (ou un gui.json hérité d'un autre
    emplacement) faisait ouvrir l'interface sur un chemin mort, avec ses
    anciens mode et nombre de cœurs : on repart alors entièrement des défauts
    (~/Musique -> ~/Musique_ogg, cœurs - 1) au lieu de les laisser écrasés.
    """
    src = str(saved.get("source") or "").strip()
    if not src or not os.path.isdir(os.path.expanduser(src)):
        return {}
    return saved


def follow_out_dir(old_src: str, new_src: str, current_out: str) -> str:
    """Dossier de sortie à utiliser quand la source change.

    Il suit la source tant qu'il n'a pas été choisi autrement : au démarrage il
    vaut « <source>_ogg », donc il est encore égal à « <ancienne source>_ogg ».
    Dès qu'un chemin différent a été tapé ou choisi dans Parcourir, il ne bouge
    plus (l'utilisateur a exprimé un choix qu'on n'écrase pas).
    """
    current = current_out.strip().rstrip("/")
    auto = old_src.strip().rstrip("/") + "_ogg"
    if not current or current == auto:
        return new_src.rstrip("/") + "_ogg"
    return current_out


BG = "#0D1220"        # SimplyPlay navy
PANEL = "#151D33"
TEXT = "#E8EEFA"
DIM = "#8A97B8"
ACCENT = "#4FC3F7"


class ApplyLog:
    """Thread-safe pipe between the engine subprocess and the Tk text widget."""

    def __init__(self, widget: tk.Text, q: queue.Queue,
                 on_line=None, on_finished=None):
        self.widget = widget
        self.q = q
        self.timer = None
        # Appelés depuis le thread Tk uniquement : le thread qui lit le
        # sous-processus ne touche jamais à un widget (un `after` depuis un
        # autre thread casse la boucle Tk : « main thread is not in main
        # loop », et tout le suivi du traitement était perdu).
        self.on_line = on_line
        self.on_finished = on_finished
        self.widget.tag_configure("dim", foreground=DIM)
        self.widget.tag_configure("err", foreground="#FF8A80")
        self.widget.tag_configure("ok", foreground="#8CE99A")

    def pump(self):
        # The Text is kept disabled (read-only look) — but Tk silently drops
        # insertions into a disabled widget, so enable around each batch.
        # La fenêtre peut avoir été fermée entre deux passages : le rappel
        # planifié doit s'arrêter proprement (sinon Tcl crie « invalid command
        # name …pump » à la sortie).
        try:
            if not self.widget.winfo_exists():
                return
            inserted = False
            # Suivre la fin seulement si la vue y est déjà : quelqu'un qui a
            # remonté le journal (molette, ascenseur, sélection) ne doit pas
            # être ramené en bas à chaque lot de lignes.
            follow = self.follows_end()
            self.widget.configure(state="normal")
            try:
                for _ in range(MAX_LINES_PER_PUMP):
                    item = self.q.get_nowait()
                    if isinstance(item, tuple):
                        # (« fin », code) : posé par le thread de lecture.
                        if self.on_finished:
                            self.on_finished(item[1])
                        continue
                    self.widget.insert(tk.END, item + "\n", log_tag(item))
                    if self.on_line:
                        self.on_line(item)
                    inserted = True
            except queue.Empty:
                pass
            if inserted:
                # Un seul défilement par lot : see() à chaque ligne rendait la
                # fenêtre pâteuse dès que le moteur écrivait vite.
                self._trim()
                if follow:
                    self.widget.see(tk.END)
            self.widget.configure(state="disabled")
            self.timer = self.widget.after(120, self.pump)
        except tk.TclError:
            return

    def follows_end(self) -> bool:
        """La vue est-elle collée à la dernière ligne ?

        `yview()` renvoie la fraction visible : 1.0 en bas. Une vue factice ou
        une fenêtre déjà fermée ne répond pas — on garde alors l'ancien
        comportement (suivre la fin).
        """
        try:
            return self.widget.yview()[1] >= 0.999
        except (tk.TclError, IndexError, TypeError, KeyError):
            return True

    def _trim(self):
        """Oublie les lignes les plus anciennes au-delà de MAX_LOG_LINES."""
        try:
            total = int(self.widget.index("end-1c").split(".")[0]) - 1
            if total > MAX_LOG_LINES:
                self.widget.delete("1.0", f"{total - MAX_LOG_LINES + 1}.0")
        except (tk.TclError, ValueError):
            return

    def stop(self):
        """Annule le rappel planifié : Tk crie « invalid command name » s'il
        se déclenche après la fermeture de la fenêtre."""
        if self.timer is not None:
            try:
                self.widget.after_cancel(self.timer)
            except tk.TclError:
                pass
            self.timer = None


class ManualTagDialog(tk.Toplevel):
    """Taggage à la main de ce que MusicBrainz n'a pas su compléter.

    Deux listes, lues dans le cache d'identification puis dans l'index des
    copies déjà vérifiées (aucun fichier relu) : l'index garde les copies dont
    l'entrée de cache a été purgée, rien n'est donc oublié.
    - les artistes dont des copies n'ont pas de genre, avec la liste des
      genres déjà présents dans la bibliothèque (modifiable, un genre nouveau
      s'écrit à la main) ;
    - les copies sans année, avec leur chemin complet. L'année saisie reste
      dans le champ et devient le défaut des saisies suivantes.

    Seules les copies du dossier de sortie sont écrites.
    """

    def __init__(self, parent, out_dir: str):
        super().__init__(parent)
        import simplyconvert as sc
        self.sc = sc
        self.out_dir = out_dir
        self.cache = sc.LookupCache(os.path.join(out_dir, sc.LOOKUP_CACHE_NAME))
        self.index = sc.TaggedIndex(os.path.join(out_dir, sc.TAGGED_INDEX_NAME))
        self.artist_items: list = []
        self.year_items: list = []
        self.title("Tagguer manuellement")
        self.configure(bg=BG)
        self.transient(parent)
        self.minsize(720, 520)
        self.bind("<Escape>", lambda _event: self.destroy())
        self._build()
        self.refresh()

    # -- construction ------------------------------------------------------

    def _build(self):
        pad = {"padx": 10, "pady": 6}

        genre_box = tk.LabelFrame(self, text=" Genre par artiste ", bg=PANEL,
                                  fg=TEXT, padx=8, pady=8)
        genre_box.pack(fill="both", expand=True, **pad)
        self.artist_lbl = tk.Label(genre_box, text="", bg=PANEL, fg=DIM,
                                   anchor="w")
        self.artist_lbl.pack(fill="x")
        self.artist_list = tk.Listbox(genre_box, height=7, bg=BG, fg=TEXT,
                                      relief="flat", exportselection=False)
        self.artist_list.pack(fill="both", expand=True)
        self.artist_list.bind("<<ListboxSelect>>", self._pick_artist)
        row = tk.Frame(genre_box, bg=PANEL)
        row.pack(fill="x", pady=(6, 0))
        tk.Label(row, text="Genre", bg=PANEL, fg=DIM).pack(side="left")
        self.genre_var = tk.StringVar()
        self.genre_combo = ttk.Combobox(row, textvariable=self.genre_var,
                                        width=30)
        self.genre_combo.pack(side="left", padx=6)
        self.genre_combo.bind("<Return>", self.apply_genre)
        tk.Button(row, text="Appliquer à l'artiste", command=self.apply_genre,
                  bg=PANEL, fg=TEXT, relief="flat", padx=10,
                  cursor="hand2").pack(side="left")
        self.genre_status = tk.Label(genre_box, text="", bg=PANEL, fg=ACCENT,
                                     anchor="w")
        self.genre_status.pack(fill="x", pady=(4, 0))

        year_box = tk.LabelFrame(self, text=" Année par chanson ", bg=PANEL,
                                 fg=TEXT, padx=8, pady=8)
        year_box.pack(fill="both", expand=True, **pad)
        self.year_lbl = tk.Label(year_box, text="", bg=PANEL, fg=DIM,
                                 anchor="w")
        self.year_lbl.pack(fill="x")
        list_row = tk.Frame(year_box, bg=PANEL)
        list_row.pack(fill="both", expand=True)
        self.year_list = tk.Listbox(list_row, height=8, bg=BG, fg=TEXT,
                                    relief="flat", exportselection=False)
        self.year_list.pack(side="top", fill="both", expand=True)
        year_scroll = ttk.Scrollbar(list_row, orient="horizontal",
                                    command=self.year_list.xview)
        self.year_list.configure(xscrollcommand=year_scroll.set)
        year_scroll.pack(side="bottom", fill="x")
        self.year_list.bind("<Double-Button-1>", self.apply_year)
        row = tk.Frame(year_box, bg=PANEL)
        row.pack(fill="x", pady=(6, 0))
        tk.Label(row, text="Année", bg=PANEL, fg=DIM).pack(side="left")
        self.year_var = tk.StringVar()
        self.year_entry = tk.Entry(row, textvariable=self.year_var, width=6,
                                   bg=BG, fg=TEXT, insertbackground=TEXT,
                                   relief="flat", highlightthickness=1,
                                   highlightbackground=DIM)
        self.year_entry.pack(side="left", padx=6)
        self.year_entry.bind("<Return>", self.apply_year)
        tk.Button(row, text="Appliquer", command=self.apply_year, bg=PANEL,
                  fg=TEXT, relief="flat", padx=10,
                  cursor="hand2").pack(side="left")
        self.year_status = tk.Label(year_box, text="", bg=PANEL, fg=ACCENT,
                                    anchor="w")
        self.year_status.pack(fill="x", pady=(4, 0))

    # -- données -----------------------------------------------------------

    def refresh(self):
        """Reconstruit les deux listes (cache d'identification, puis index)."""
        sc = self.sc
        records = self.cache.records()
        by_artist, copies, genres = sc.manual_tag_lists(records, self.index)
        self.artist_items = sorted(by_artist.items(),
                                  key=lambda kv: (-len(kv[1]), sc.fold(kv[0])))
        self.artist_list.delete(0, tk.END)
        for artist, paths in self.artist_items:
            suffix = "copie" if len(paths) == 1 else "copies"
            self.artist_list.insert(tk.END, f"{artist} — {len(paths)} {suffix}")
        self.artist_lbl.configure(
            text=f"{len(self.artist_items)} artiste(s) avec des copies sans "
                 "genre")
        ranked = sorted(genres.items(), key=lambda kv: (-kv[1], kv[0]))
        self.genre_combo.configure(values=[g for g, _ in ranked])

        self.year_items = list(copies)
        self.year_list.delete(0, tk.END)
        for path in copies:
            self.year_list.insert(tk.END, path)
        self.year_lbl.configure(
            text=f"{len(copies)} copie(s) sans année — double-clic ou Entrée "
                 "pour appliquer")
        if not self.artist_items and not self.year_items:
            self.artist_lbl.configure(
                text="Rien à compléter : toutes les copies connues ont un "
                     "genre et une année")

    def _pick_artist(self, _event=None):
        """Pré-remplit le genre avec celui de l'artiste s'il est connu."""
        selection = self.artist_list.curselection()
        if not selection:
            return
        artist, paths = self.artist_items[selection[0]]
        records = self.cache.records()
        known = {}
        for path in records:
            entry = records[path]
            if str(entry.get("artist") or "").strip() == artist:
                genre = str(entry.get("genre") or "").strip()
                if genre and not self.sc.is_unusable_genre(genre):
                    known[genre] = known.get(genre, 0) + 1
        if known:
            self.genre_var.set(max(known, key=lambda g: (known[g], g)))

    # -- écriture ----------------------------------------------------------

    def apply_genre(self, _event=None):
        sc = self.sc
        selection = self.artist_list.curselection()
        if not selection:
            self.genre_status.configure(text="Choisissez un artiste dans la "
                                             "liste.")
            return "break"
        artist, paths = self.artist_items[selection[0]]
        genre = self.genre_var.get().strip()
        if not genre:
            self.genre_status.configure(text="Écrivez ou choisissez un genre.")
            return "break"
        written = sc.tag_copies_manually(paths, "genre", genre, self.cache,
                                         self.index)
        self.cache.save()
        self.index.save()
        sc.write_tags_csv(self.out_dir, self.cache, self.index)
        self.genre_status.configure(
            text=f"{written} copie(s) de {artist} → {genre}"
                 + ("" if written == len(paths)
                    else f" ({len(paths) - written} non écrite(s))"))
        self.refresh()
        return "break"

    def apply_year(self, event=None):
        sc = self.sc
        year = sc.valid_year(self.year_var.get())
        if not year:
            self.year_status.configure(text="Année à quatre chiffres attendue "
                                             "(ex. 1998).")
            return "break"
        selection = self.year_list.curselection()
        if not selection:
            self.year_status.configure(text="Choisissez une chanson dans la "
                                             "liste.")
            return "break"
        index = selection[0]
        path = self.year_items[index]
        written = sc.tag_copies_manually([path], "year", year, self.cache,
                                         self.index)
        self.cache.save()
        self.index.save()
        sc.write_tags_csv(self.out_dir, self.cache, self.index)
        self.year_status.configure(
            text=(f"{os.path.basename(path)} → {year}" if written
                  else f"{os.path.basename(path)} : année non écrite"))
        # L'année saisie reste le défaut de la saisie suivante : on la garde
        # dans le champ et on enchaîne sur la copie suivante.
        self.year_var.set(year)
        self.refresh()
        if self.year_items:
            following = min(index, len(self.year_items) - 1)
            self.year_list.selection_clear(0, tk.END)
            self.year_list.selection_set(following)
            self.year_list.see(following)
        self.year_entry.focus_set()
        self.year_entry.icursor(tk.END)
        return "break"


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("SimplyConvert")
        self.configure(bg=BG)
        self.minsize(680, 660)
        self.proc = None
        self.cancelled = False
        self.force_timer = None
        self.tick_timer = None
        self.tick = 0
        self.current_file = ""
        self.paused = False
        self.cpu = os.cpu_count() or 1
        self.saved = resume_settings(load_settings())
        # Gabarit de renommage montré dans le dialogue RENOMMER LES FICHIERS :
        # celui de la dernière fois, sinon le défaut du moteur.
        self.rename_pattern = (str(self.saved.get("rename_pattern") or "").strip()
                               or DEFAULT_RENAME_PATTERN)
        # Rapport du dernier traitement (relu pour le panneau d'échecs) et
        # instants de départ pour l'ETA.
        self.report_path = default_report_path()
        self.t_start = time.monotonic()
        self._failures: list = []
        self.meta_pending: list = []

        pad = {"padx": 12, "pady": 6}
        frm = tk.Frame(self, bg=BG)
        frm.pack(fill="both", expand=True)

        # ------------------------------------------------------------------
        # Options panel
        # ------------------------------------------------------------------
        opts = tk.LabelFrame(frm, text=" Options ", bg=PANEL, fg=TEXT,
                             padx=10, pady=8)
        opts.pack(fill="x", **pad)

        def row(parent, r, label):
            tk.Label(parent, text=label, bg=PANEL, fg=DIM, anchor="w") \
                .grid(row=r, column=0, sticky="w", pady=3)
            return r

        row(opts, 0, "Dossier source")
        source = self.saved.get("source") or DEFAULT_SRC
        self.src_var = tk.StringVar(value=source)
        tk.Entry(opts, textvariable=self.src_var, bg=BG, fg=TEXT,
                 insertbackground=TEXT, relief="flat",
                 highlightthickness=1, highlightbackground=DIM) \
            .grid(row=0, column=1, sticky="ew", padx=6)
        tk.Button(opts, text="Parcourir…", command=self.pick_src,
                  bg=PANEL, fg=TEXT, activebackground=BG, activeforeground=TEXT,
                  relief="flat") \
            .grid(row=0, column=2)

        row(opts, 1, "Dossier de sortie")
        # Sans sortie mémorisée, elle suit la source (« Musique » ->
        # « Musique_ogg ») plutôt que de pointer sur un dossier sans rapport.
        self.out_var = tk.StringVar(
            value=self.saved.get("output") or source.rstrip("/") + "_ogg")
        tk.Entry(opts, textvariable=self.out_var, bg=BG, fg=TEXT,
                 insertbackground=TEXT, relief="flat",
                 highlightthickness=1, highlightbackground=DIM) \
            .grid(row=1, column=1, sticky="ew", padx=6)
        tk.Button(opts, text="Parcourir…", command=self.pick_out,
                  bg=PANEL, fg=TEXT, activebackground=BG, activeforeground=TEXT,
                  relief="flat") \
            .grid(row=1, column=2)

        row(opts, 2, "Mode")
        saved_mode = self.saved.get("mode")
        self.mode_var = tk.StringVar(
            value=saved_mode if saved_mode in MODE_CHOICES else "compressidentify")
        mode_box = ttk.Combobox(opts, textvariable=self.mode_var, state="readonly",
                                values=MODE_CHOICES,
                                width=22)
        mode_box.grid(row=2, column=1, sticky="w", padx=6)

        row(opts, 3, "Débit Ogg/Opus")
        # 128 kbps is the engine default (DEFAULT_BITRATE_KBPS in simplyconvert.py).
        saved_bitrate = self.saved.get("bitrate")
        self.br_var = tk.IntVar(
            value=saved_bitrate if saved_bitrate in BITRATE_CHOICES else 128)
        br_box = ttk.Combobox(opts, textvariable=self.br_var, state="readonly",                               values=BITRATE_CHOICES, width=22)
        br_box.grid(row=3, column=1, sticky="w", padx=6)

        self.auto_var = tk.BooleanVar(value=bool(self.saved.get("auto_volume", True)))
        tk.Checkbutton(opts, text="Volume automatique (ReplayGain, égalise la "
                       "loudness ; les originaux ne sont jamais modifiés)",
                       variable=self.auto_var, bg=PANEL, fg=TEXT,
                       activebackground=PANEL, activeforeground=TEXT,
                       selectcolor=BG, relief="flat", highlightthickness=0) \
            .grid(row=4, column=0, columnspan=3, sticky="w", pady=(6, 0))

        # Cœurs utilisés : le moteur encode plusieurs fichiers en parallèle
        # (--jobs). Défaut : un cœur laissé libre à la machine.
        row(opts, 5, "Cœurs utilisés")
        self.jobs_var = tk.IntVar(value=self._saved_jobs())
        jobs_row = tk.Frame(opts, bg=PANEL)
        jobs_row.grid(row=5, column=1, sticky="w", padx=6)
        tk.Spinbox(jobs_row, from_=1, to=self.cpu, textvariable=self.jobs_var,
                   width=4, bg=BG, fg=TEXT, insertbackground=TEXT,
                   relief="flat", highlightthickness=1,
                   highlightbackground=DIM) \
            .pack(side="left")
        tk.Label(jobs_row, text=f"1 à {self.cpu} (défaut : cœurs - 1)",
                 bg=PANEL, fg=DIM).pack(side="left", padx=(8, 0))

        # Vitesse maximale cochée par défaut : le moteur encode sans priorité
        # basse (pas d'os.nice), donc à pleine vitesse dès le lancement.
        self.fast_var = tk.BooleanVar(value=bool(self.saved.get("fast", True)))
        tk.Checkbutton(opts, text="Vitesse maximale (sans priorité basse — la "
                       "machine peut ralentir pendant la conversion)",
                       variable=self.fast_var, bg=PANEL, fg=TEXT,
                       activebackground=PANEL, activeforeground=TEXT,
                       selectcolor=BG, relief="flat", highlightthickness=0) \
            .grid(row=6, column=0, columnspan=3, sticky="w", pady=(6, 0))

        self.dry_var = tk.BooleanVar(value=bool(self.saved.get("dry_run", False)))
        tk.Checkbutton(opts, text="Simulation (--dry-run : rien n'est écrit)",
                       variable=self.dry_var, bg=PANEL, fg=TEXT,
                       activebackground=PANEL, activeforeground=TEXT,
                       selectcolor=BG, relief="flat", highlightthickness=0) \
            .grid(row=7, column=0, columnspan=3, sticky="w")

        opts.columnconfigure(1, weight=1)

        # ------------------------------------------------------------------
        # Actions
        # ------------------------------------------------------------------
        actions = tk.Frame(frm, bg=BG)
        actions.pack(pady=(2, 6))
        self.apply_btn = tk.Button(actions, text="APPLIQUER", command=self.apply,
                                   bg=ACCENT, fg="#062A3A",
                                   activebackground="#7AD4F9",
                                   activeforeground="#062A3A",
                                   relief="flat", font=("TkDefaultFont", 12, "bold"),
                                   padx=24, pady=8, cursor="hand2")
        self.apply_btn.pack(side="left", padx=(0, 8))
        self.open_btn = tk.Button(actions, text="OUVRIR LE DOSSIER",
                                  command=self.open_out_dir,
                                  bg=PANEL, fg=TEXT, activebackground=BG,
                                  activeforeground=TEXT, relief="flat",
                                  font=("TkDefaultFont", 11), padx=16, pady=8,
                                  cursor="hand2")
        self.open_btn.pack(side="left", padx=(0, 8))
        # Réessai : relance le moteur avec --retry-report sur le rapport du
        # dernier passage, donc seuls les fichiers en échec sont repris.
        self.retry_btn = tk.Button(actions, text="RÉESSAYER LES ÉCHECS",
                                   command=self.retry_failures,
                                   bg=PANEL, fg=TEXT, activebackground=BG,
                                   activeforeground=TEXT, relief="flat",
                                   font=("TkDefaultFont", 11), padx=16, pady=8,
                                   state="disabled")
        self.retry_btn.pack(side="left")
        # Cache d'identification : empreintes et pochettes. Le vider force le
        # prochain passage à réinterroger AcoustID (utile après un mauvais
        # taggage ou pour reprendre un album corrigé sur MusicBrainz).
        self.cache_btn = tk.Button(actions, text="VIDER LE CACHE",
                                   command=self.reset_cache,
                                   bg=PANEL, fg=TEXT, activebackground=BG,
                                   activeforeground=TEXT, relief="flat",
                                   font=("TkDefaultFont", 11), padx=16, pady=8,
                                   cursor="hand2")
        self.cache_btn.pack(side="left", padx=(8, 0))

        # Deuxième rangée : reprise des seules métadonnées manquantes (aucun
        # réencodage), taggage manuel et nettoyage des copies dont la source a
        # disparu. Trois boutons (638 px au total) : ils tiennent dans la
        # largeur minimale de la fenêtre (680 px).
        more = tk.Frame(frm, bg=BG)
        more.pack(pady=(0, 4))
        self.meta_btn = tk.Button(more, text="RÉESSAYER LES MÉTADONNÉES",
                                  command=self.retry_metadata,
                                  bg=PANEL, fg=TEXT, activebackground=BG,
                                  activeforeground=TEXT, relief="flat",
                                  font=("TkDefaultFont", 11), padx=16, pady=6,
                                  state="disabled")
        self.meta_btn.pack(side="left", padx=(0, 8))
        # Taggage à la main : MusicBrainz ne sait pas tout, et une reprise
        # n'est pas un genre. Le dialogue liste ce qui manque encore.
        self.manual_btn = tk.Button(more, text="TAGGUER MANUELLEMENT",
                                    command=self.manual_tag,
                                    bg=PANEL, fg=TEXT, activebackground=BG,
                                    activeforeground=TEXT, relief="flat",
                                    font=("TkDefaultFont", 11), padx=16, pady=6,
                                    cursor="hand2")
        self.manual_btn.pack(side="left", padx=(0, 8))
        # Nettoyage en dernier : c'est la seule action de cette rangée qui
        # supprime quelque chose (les copies sans source).
        self.prune_btn = tk.Button(more, text="NETTOYER",
                                   command=self.prune_copies,
                                   bg=PANEL, fg=TEXT, activebackground=BG,
                                   activeforeground=TEXT, relief="flat",
                                   font=("TkDefaultFont", 11), padx=16, pady=6,
                                   cursor="hand2")
        self.prune_btn.pack(side="left")
        # Troisième rangée : les deux actions qui écrivent dans le dossier
        # SOURCE (tag-sources, rename-files). Côte à côte avec les trois
        # précédentes, elles demandaient 1 108 px : la rangée unique débordait
        # la largeur minimale de la fenêtre et coupait les derniers boutons.
        more2 = tk.Frame(frm, bg=BG)
        more2.pack(pady=(0, 8))
        # Taggage des ORIGINAUX : recopie sur eux les balises que leur copie
        # porte en plus. C'est la seule action qui écrit dans la bibliothèque
        # source, donc elle demande confirmation avant de lancer.
        self.tag_src_btn = tk.Button(more2, text="TAGGUER LES ORIGINAUX",
                                     command=self.tag_sources,
                                     bg=PANEL, fg=TEXT, activebackground=BG,
                                     activeforeground=TEXT, relief="flat",
                                     font=("TkDefaultFont", 11), padx=16, pady=6,
                                     cursor="hand2")
        self.tag_src_btn.pack(side="left", padx=(0, 8))
        # Renommage : le gabarit est montré dans un champ modifiable avant
        # le lancement, parce qu'il décide du nom de chaque original.
        self.rename_btn = tk.Button(more2, text="RENOMMER LES FICHIERS",
                                    command=self.rename_files,
                                    bg=PANEL, fg=TEXT, activebackground=BG,
                                    activeforeground=TEXT, relief="flat",
                                    font=("TkDefaultFont", 11), padx=16, pady=6,
                                    cursor="hand2")
        self.rename_btn.pack(side="left")

        # ------------------------------------------------------------------
        # Progression + annulation
        # ------------------------------------------------------------------
        bar_row = tk.Frame(frm, bg=BG)
        bar_row.pack(fill="x", padx=12, pady=(0, 6))
        self.progress = ttk.Progressbar(bar_row, mode="determinate",
                                        maximum=100, value=0)
        self.progress.pack(side="left", fill="x", expand=True)
        self.progress_lbl = tk.Label(bar_row, text="", bg=BG, fg=DIM, width=50,
                                     anchor="e")
        self.progress_lbl.pack(side="left", padx=(10, 0))
        self.cancel_btn = tk.Button(bar_row, text="ANNULER", command=self.cancel,
                                    bg=PANEL, fg=TEXT, activebackground=BG,
                                    activeforeground=TEXT, relief="flat",
                                    state="disabled", padx=10)
        self.cancel_btn.pack(side="left", padx=(10, 0))
        # Pause : suspend le moteur ET ses ffmpeg (groupe de processus).
        self.pause_btn = tk.Button(bar_row, text="PAUSE",
                                   command=self.toggle_pause,
                                   bg=PANEL, fg=TEXT, activebackground=BG,
                                   activeforeground=TEXT, relief="flat",
                                   state="disabled", padx=10)
        self.pause_btn.pack(side="left", padx=(10, 0))

        # Fichier en cours + temps écoulé, réécrit chaque seconde : c'est ce
        # qui prouve que l'appli travaille pendant un long encodage (le
        # journal, lui, reste propre).
        self.run_lbl = tk.Label(frm, text="", bg=BG, fg=ACCENT, anchor="w")
        self.run_lbl.pack(fill="x", padx=12)
        # Dernier fichier terminé : le moteur journalise en fin de fichier (et
        # dans l'ordre des fichiers), donc on n'affiche jamais un faux « en
        # cours ». Le compteur, lui, reste alimenté par « [i/N] ».
        self.last_lbl = tk.Label(frm, text="", bg=BG, fg=DIM, anchor="w")
        self.last_lbl.pack(fill="x", padx=12)
        # Panneau d'échecs : alimenté par le rapport JSON du moteur.
        self.fail_lbl = tk.Label(frm, text="", bg=BG, fg="#FF8A80", anchor="w")
        self.fail_lbl.pack(fill="x", padx=12, pady=(0, 4))

        # ------------------------------------------------------------------
        # Log area
        # ------------------------------------------------------------------
        log_frame = tk.LabelFrame(frm, text=" Journal ", bg=PANEL, fg=TEXT,
                                  padx=6, pady=6)
        log_frame.pack(fill="both", expand=True, **pad)
        self.log_widget = tk.Text(log_frame, bg=BG, fg=TEXT, relief="flat",
                                  insertbackground=TEXT, wrap="word",
                                  height=12, state="disabled")
        scroll = ttk.Scrollbar(log_frame, command=self.log_widget.yview)
        self.log_widget.configure(yscrollcommand=scroll.set)
        self.log_widget.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        # Menu du journal : copier la sélection, le copier en entier, ou
        # l'enregistrer.
        self.log_menu = tk.Menu(self, tearoff=0, bg=PANEL, fg=TEXT)
        self.log_menu.add_command(label="Copier",
                                  command=self.copy_selection)
        self.log_menu.add_command(label="Copier tout le journal",
                                  command=self.copy_log)
        self.log_menu.add_command(label="Enregistrer le journal…",
                                  command=self.save_log)
        # Échap referme le menu sans rien choisir (certains gestionnaires de
        # fenêtres ne le font pas d'eux-mêmes).
        self.log_menu.bind("<Escape>", self._close_log_menu)
        self.log_widget.bind("<Button-3>", self._show_log_menu)
        self.log_widget.bind("<Escape>", self._close_log_menu)
        self.q = queue.Queue()
        self.pumper = ApplyLog(self.log_widget, self.q,
                               on_line=self._on_log_line,
                               on_finished=self._finished)
        self.pumper.timer = self.log_widget.after(120, self.pumper.pump)
        # Ligne « en cours » : sans elle, un encodage long ne change rien à
        # l'écran et l'appli paraît bloquée (voir _tick).
        self.tick_timer = self.after(TICK_MS, self._tick)

        # Le dossier de sortie suit la source quel que soit le moyen de la
        # changer : frappe dans le champ, collage, ou dialogue « Parcourir… ».
        # Une trace sur la variable couvre les trois cas — un rappel dans
        # pick_src ne voyait que le bouton, d'où le dossier de sortie qui ne
        # suivait pas quand la source était tapée à la main.
        self._last_src = self.src_var.get().strip()
        self.src_var.trace_add("write", self._on_src_changed)

        self.protocol("WM_DELETE_WINDOW", self.on_close)

        # Keep the engine's dependency check where the user can see it.
        if not self.check_engine():
            self.apply_btn.configure(state="disabled")

    # ----------------------------------------------------------------------

    def _saved_jobs(self) -> int:
        """Cœurs mémorisés, ramenés dans les bornes de la machine."""
        try:
            jobs = int(self.saved.get("jobs") or default_jobs())
        except (TypeError, ValueError):
            jobs = default_jobs()
        return max(1, min(self.cpu, jobs))

    def check_engine(self) -> bool:
        if not os.path.isfile(SCRIPT):
            messagebox.showerror(
                "SimplyConvert", f"Moteur introuvable :\n{SCRIPT}")
            return False
        r = subprocess.run([sys.executable, SCRIPT, "--help"],
                           capture_output=True)
        if r.returncode != 0:
            messagebox.showerror(
                "SimplyConvert",
                "Le moteur n'a pas démarré (mutagen/numpy manquants ?)\n"
                + r.stderr.decode(errors="replace")[:400])
            return False
        return True

    def _on_src_changed(self, *_):
        """La source vient de changer : faire suivre le dossier de sortie."""
        new = self.src_var.get().strip()
        old = self._last_src
        if new == old:
            return
        target = follow_out_dir(old, new, self.out_var.get())
        if target != self.out_var.get():
            self.out_var.set(target)
        self._last_src = new

    def pick_src(self):
        d = filedialog.askdirectory(title="Dossier source (musique)")
        if d:
            # La trace sur src_var met le dossier de sortie à jour.
            self.src_var.set(d)

    def pick_out(self):
        d = filedialog.askdirectory(title="Dossier de sortie (copies Ogg)")
        if d:
            self.out_var.set(d)

    # ----------------------------------------------------------------------
    # Réglages

    def current_settings(self) -> dict:
        return {
            "source": self.src_var.get().strip(),
            "output": self.out_var.get().strip(),
            "mode": self.mode_var.get(),
            "bitrate": int(self.br_var.get()),
            "auto_volume": bool(self.auto_var.get()),
            "fast": bool(self.fast_var.get()),
            "dry_run": bool(self.dry_var.get()),
            "jobs": self._clamped_jobs(),
            "rename_pattern": self.rename_pattern,
        }

    def _clamped_jobs(self) -> int:
        try:
            jobs = int(self.jobs_var.get())
        except (TypeError, ValueError):
            jobs = default_jobs()
        return max(1, min(self.cpu, jobs))

    def _signal_group(self, sig) -> bool:
        """Envoie un signal au groupe du moteur (ses ffmpeg inclus)."""
        if os.name == "nt" or not (self.proc and self.proc.poll() is None):
            return False
        try:
            os.killpg(os.getpgid(self.proc.pid), sig)
            return True
        except OSError:
            return False

    def toggle_pause(self):
        """Suspend puis reprend le traitement en cours."""
        if os.name == "nt":
            self.q.put("— pause non disponible sous Windows —")
            return
        if not (self.proc and self.proc.poll() is None):
            return
        sig = signal.SIGCONT if self.paused else signal.SIGSTOP
        if not self._signal_group(sig):
            self.q.put("— pause impossible (processus déjà terminé ?) —")
            return
        self.paused = not self.paused
        self.pause_btn.configure(text="REPRENDRE" if self.paused else "PAUSE")
        self.q.put("— traitement en pause —" if self.paused
                   else "— reprise du traitement —")

    def reset_cache(self):
        """Remet à zéro le cache d'identification du dossier de sortie.

        Seuls les caches sont supprimés (empreintes/requêtes et pochettes) :
        ni les originaux ni les copies ne sont touchés.
        """
        out = self.out_var.get().strip()
        if not out or not os.path.isdir(out):
            self.q.put("— dossier de sortie pas encore créé : cache déjà vide —")
            return
        from simplyconvert import COVER_CACHE_NAME, LOOKUP_CACHE_NAME
        targets = [os.path.join(out, LOOKUP_CACHE_NAME),
                   os.path.join(out, COVER_CACHE_NAME)]
        if not messagebox.askyesno(
                "SimplyConvert",
                "Supprimer le cache d'identification de ce dossier de sortie "
                "(empreintes, requêtes AcoustID et pochettes) ?\n\n"
                "Les morceaux ne sont pas touchés ; le prochain passage "
                "réinterrogera AcoustID."):
            return
        removed = 0
        for target in targets:
            try:
                if os.path.isdir(target):
                    shutil.rmtree(target)
                    removed += 1
                elif os.path.exists(target):
                    os.remove(target)
                    removed += 1
            except OSError as e:
                self.q.put(f"— cache non supprimé ({e}) —")
                return
        self.q.put(f"— cache d'identification vidé ({removed} élément(s)) —"
                   if removed else "— cache d'identification déjà vide —")

    def _show_log_menu(self, event):
        # « Copier » n'a de sens qu'avec une sélection : grisé sinon.
        try:
            self.log_widget.get("sel.first", "sel.last")
            state = "normal"
        except tk.TclError:
            state = "disabled"
        try:
            self.log_menu.entryconfigure("Copier", state=state)
        except tk.TclError:
            pass
        try:
            self.log_menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.log_menu.grab_release()

    def _close_log_menu(self, event=None):
        """Échap : referme le menu contextuel du journal."""
        try:
            self.log_menu.unpost()
        except tk.TclError:
            pass
        return "break"

    def copy_selection(self):
        """Copie la sélection du journal dans le presse-papier."""
        try:
            text = self.log_widget.get("sel.first", "sel.last")
        except tk.TclError:
            return              # rien de sélectionné
        try:
            self.clipboard_clear()
            self.clipboard_append(text)
        except tk.TclError:
            pass            # fenêtre déjà fermée

    def copy_log(self):
        """Copie tout le journal dans le presse-papier."""
        try:
            self.clipboard_clear()
            self.clipboard_append(self.log_widget.get("1.0", "end-1c"))
        except tk.TclError:
            pass            # fenêtre déjà fermée

    def save_log(self):
        """Enregistre le journal tel qu'il est affiché."""
        path = filedialog.asksaveasfilename(
            title="Enregistrer le journal", defaultextension=".txt",
            initialfile="simplyconvert-journal.txt",
            filetypes=[("Texte", "*.txt"), ("Tous les fichiers", "*.*")])
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(self.log_widget.get("1.0", "end-1c"))
        except OSError as e:
            messagebox.showwarning("SimplyConvert", f"Journal non écrit : {e}")

    def on_close(self):
        running = bool(self.proc and self.proc.poll() is None)
        if running and not messagebox.askyesno(
                "SimplyConvert",
                "Un traitement est en cours. L'arrêter et quitter ?"):
            return          # l'utilisateur veut laisser tourner : ne rien faire
        save_settings(self.current_settings())
        if running:
            self.proc.terminate()
        self.destroy()

    def destroy(self):
        # Les rappels planifiés doivent être annulés avant la destruction :
        # sinon Tk les déclenche sur des widgets qui n'existent plus.
        self.pumper.stop()
        if self.tick_timer is not None:
            try:
                self.after_cancel(self.tick_timer)
            except tk.TclError:
                pass
            self.tick_timer = None
        if self.force_timer is not None:
            try:
                self.after_cancel(self.force_timer)
            except tk.TclError:
                pass
            self.force_timer = None
        super().destroy()

    # ----------------------------------------------------------------------
    # Exécution

    def open_out_dir(self):
        """Ouvre le dossier de sortie dans le gestionnaire de fichiers.

        Sans dossier (pas encore créé), on le dit dans le journal plutôt que
        d'ouvrir autre chose à sa place.
        """
        out = self.out_var.get().strip()
        if not out or not os.path.isdir(out):
            self.q.put("— dossier de sortie pas encore créé : rien à ouvrir —")
            return
        try:
            if os.name == "nt":
                os.startfile(out)          # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", out])
            else:
                subprocess.Popen(["xdg-open", out],
                                 stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
            self.q.put(f"— dossier ouvert : {out} —")
        except OSError as e:
            self.q.put(f"— ouverture impossible : {e} —")

    def _read_report_list(self, key: str) -> list:
        """Liste d'objets d'une clé du rapport du moteur.

        Rapport absent, illisible ou d'un autre format : liste vide, jamais
        d'exception (le panneau ne doit pas casser la fenêtre).
        """
        try:
            with open(self.report_path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            return []
        items = data.get(key) if isinstance(data, dict) else None
        return [item for item in items or [] if isinstance(item, dict)]

    def _read_failures(self) -> list:
        return self._read_report_list("failures")

    def _read_meta_pending(self) -> list:
        return self._read_report_list("meta_pending")

    def _read_summary(self) -> dict:
        """Résumé chiffré du rapport ; dict vide s'il est absent ou illisible."""
        try:
            with open(self.report_path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            return {}
        summary = data.get("summary") if isinstance(data, dict) else None
        return summary if isinstance(summary, dict) else {}

    def _show_failures(self):
        """Échecs et métadonnées incomplètes, lus dans le rapport du moteur."""
        self._failures = self._read_failures()
        self.meta_pending = self._read_meta_pending()
        notes = []
        flagged = unexpected_failures(self._failures)
        note = failures_note(len(self._failures),
                             self._read_summary().get("unexpected")
                             or len(flagged), flagged)
        if note:
            notes.append(note)
        pending = pending_note(self.meta_pending)
        if pending:
            notes.append(pending)
        try:
            self.fail_lbl.configure(
                text=" · ".join(notes),
                fg="#FF8A80" if self._failures else "#FFC857")
            self.retry_btn.configure(
                state="normal" if self._failures else "disabled")
            self.meta_btn.configure(
                state="normal" if self.meta_pending else "disabled")
        except tk.TclError:
            pass        # fenêtre déjà fermée

    def retry_failures(self):
        """Relance seulement les fichiers listés en échec dans le rapport."""
        if self.proc and self.proc.poll() is None:
            return
        if not os.path.isfile(self.report_path):
            self._failures = []
            self.fail_lbl.configure(text="")
            self.retry_btn.configure(state="disabled")
            return
        self.apply(extra=["--retry-report", self.report_path])

    def retry_metadata(self):
        """Redemande les seuls champs manquants (année/genre) des copies.

        Passe en mode `identify` : rien n'est réencodé, seules les requêtes
        laissées en suspens par un 503 (ou une absence de correspondance)
        sont rejouées.
        """
        if self.proc and self.proc.poll() is None:
            return
        extra = metadata_retry_args(getattr(self, "report_path", ""),
                                    getattr(self, "meta_pending", []))
        if not extra or not os.path.isfile(extra[1]):
            self.q.put("— aucune métadonnée incomplète à reprendre —")
            return
        self.apply(extra=extra, mode="identify")

    def manual_tag(self):
        """Ouvre le taggage à la main (genre par artiste, année par copie)."""
        if self.proc and self.proc.poll() is None:
            messagebox.showinfo("SimplyConvert",
                                "Un traitement est déjà en cours.")
            return
        out = self.out_var.get().strip()
        if not out or not os.path.isdir(out):
            messagebox.showwarning("SimplyConvert",
                                   "Choisissez un dossier de sortie valide.")
            return
        ManualTagDialog(self, out)

    def tag_sources(self):
        """Complète les ORIGINAUX avec les balises que leurs copies portent.

        Seuls les champs vides sont remplis, et la pochette de la copie ne
        comble qu'un original qui n'en a pas : le dialogue le dit avant
        d'écrire, puisque c'est le seul bouton qui touche la source.
        """
        if self.proc and self.proc.poll() is None:
            messagebox.showinfo("SimplyConvert",
                                "Un traitement est déjà en cours.")
            return
        src = self.src_var.get().strip()
        out = self.out_var.get().strip()
        if not src or not os.path.isdir(src) or not out or not os.path.isdir(out):
            messagebox.showwarning(
                "SimplyConvert",
                "Choisissez un dossier source et un dossier de sortie valides.")
            return
        dry = bool(self.dry_var.get())
        if dry:
            question = ("Lister les originaux à compléter, sans rien écrire "
                        "(simulation) ?\n\nDossier source :\n" + src)
        else:
            question = (
                "Écrire dans les ORIGINAUX les balises que leurs copies "
                "portent en plus ?\n\n"
                "Seuls les champs vides sont remplis ; une pochette n'est "
                "ajoutée que si l'original n'en a pas. Aucun morceau n'est "
                "supprimé ni reconverti, et le journal "
                "(.simplyconvert_source_tags.json) permet de revenir en "
                "arrière (--revert).\n\n"
                "Dossier source :\n" + src)
        if not messagebox.askyesno("SimplyConvert", question):
            self.q.put("— taggage des originaux annulé, rien n'a été écrit —")
            return
        self.apply(command=tag_sources_command(src, out, self.report_path, dry))

    def rename_files(self):
        """Renomme les originaux et leurs copies sur un gabarit modifiable.

        Le gabarit s'ouvre dans un champ de texte : l'utilisateur le voit et le
        change avant tout lancement. Il est mémorisé dans gui.json.
        """
        if self.proc and self.proc.poll() is None:
            messagebox.showinfo("SimplyConvert",
                                "Un traitement est déjà en cours.")
            return
        src = self.src_var.get().strip()
        out = self.out_var.get().strip()
        if not src or not os.path.isdir(src) or not out or not os.path.isdir(out):
            messagebox.showwarning(
                "SimplyConvert",
                "Choisissez un dossier source et un dossier de sortie valides.")
            return
        pattern = simpledialog.askstring(
            "Renommer les fichiers",
            "Gabarit du nouveau nom (sans extension) :\n"
            "champs : track, disc, artist, title, album, year\n"
            "exemple : {track:02d}-{artist}-{title}",
            initialvalue=self.rename_pattern, parent=self)
        if pattern is None:
            self.q.put("— renommage annulé, rien n'a été renommé —")
            return
        pattern = " ".join(str(pattern).split())
        error = rename_pattern_error(pattern)
        if error:
            messagebox.showwarning("SimplyConvert", error)
            return
        self.rename_pattern = pattern
        save_settings(self.current_settings())
        dry = bool(self.dry_var.get())
        if dry:
            question = ("Lister les renommages sans rien changer "
                        "(simulation) ?\n\nGabarit :\n" + pattern
                        + "\n\nDossier source :\n" + src)
        else:
            question = (
                "Renommer les ORIGINAUX et leurs copies ?\n\n"
                "Gabarit :\n" + pattern + "\n\n"
                "Les noms viennent des balises des copies ; un artiste ou un "
                "titre manquant laisse le fichier tel quel. Aucun morceau "
                "n'est supprimé ni reconverti. Le plan est écrit avant le "
                "premier renommage et un arrêt se reprend en relançant."
                "\n\nDossier source :\n" + src)
        if not messagebox.askyesno("SimplyConvert", question):
            self.q.put("— renommage annulé, rien n'a été renommé —")
            return
        self.apply(command=rename_files_command(src, out, self.report_path,
                                                 pattern, dry))

    def prune_copies(self):
        """Liste les copies sans source, puis les supprime après accord."""
        if self.proc and self.proc.poll() is None:
            messagebox.showinfo("SimplyConvert",
                                "Un traitement est déjà en cours.")
            return
        src = self.src_var.get().strip()
        out = self.out_var.get().strip()
        if not src or not os.path.isdir(src) or not out or not os.path.isdir(out):
            self.q.put("— nettoyage impossible : dossiers source et de sortie "
                       "requis —")
            return
        self.q.put("— recherche des copies sans source… —")
        plan, lines = run_prune(src, out)
        for line in lines:
            self.q.put(line)
        copies = plan.get("copies") or []
        entries = plan.get("manifest_entries") or []
        if not copies and not entries:
            self.q.put("— rien à nettoyer —")
            return
        if not messagebox.askyesno(
                "SimplyConvert",
                f"Supprimer {len(copies)} copie(s) de sortie dont la source a "
                f"disparu, et {len(entries)} entrée(s) de manifeste ?\n\n"
                "Seul le dossier de sortie est modifié ; les originaux ne sont "
                "jamais touchés."):
            self.q.put("— nettoyage annulé, rien n'a été supprimé —")
            return
        done, lines = run_prune(src, out, delete=True)
        for line in lines:
            self.q.put(line)
        self.q.put(f"— nettoyage terminé : {len(done.get('copies') or [])} "
                   "copie(s) supprimée(s) —")

    def apply(self, extra=None, mode=None, command=None):
        src = self.src_var.get().strip()
        out = self.out_var.get().strip()
        if not src or not os.path.isdir(src):
            messagebox.showwarning("SimplyConvert", "Choisissez un dossier source valide.")
            return
        if not out:
            messagebox.showwarning("SimplyConvert", "Choisissez un dossier de sortie.")
            return
        if self.proc and self.proc.poll() is None:
            messagebox.showinfo("SimplyConvert", "Un traitement est déjà en cours.")
            return

        save_settings(self.current_settings())

        # Rapport du passage en cours, à un chemin stable qui appartient au
        # GUI : il sert au panneau d'échecs puis à --retry-report. Le rapport
        # précédent est effacé pour ne jamais être relu comme celui-ci — sauf
        # en reprise (--retry-report) : c'est justement lui qu'on relit.
        self.report_path = default_report_path()
        if not extra:
            try:
                os.remove(self.report_path)
            except OSError:
                pass
        self._failures = []
        self.meta_pending = []
        self.fail_lbl.configure(text="")
        self.retry_btn.configure(state="disabled")
        self.meta_btn.configure(state="disabled")
        self.last_lbl.configure(text="")
        self.t_start = time.monotonic()

        if command:
            # Commande imposée (tag-sources, rename-files) : ses options ne
            # sont pas celles de la conversion, donc rien n'est ajouté ici.
            cmd = list(command)
        else:
            mode = mode or self.mode_var.get()
            cmd = [sys.executable, "-u", SCRIPT, mode, src, "-o", out,
                   "--report", self.report_path]
            # Bitrate / auto-volume / speed / cores only exist for the compress
            # modes; the identify parser would reject them ("argument inconnu").
            if mode != "identify":
                cmd += ["--bitrate", str(self.br_var.get())]
                if not self.auto_var.get():
                    cmd.append("--no-auto-volume")
                if self.fast_var.get():
                    cmd.append("--fast")
                cmd += ["--jobs", str(self._clamped_jobs())]
            if self.dry_var.get():
                cmd.append("--dry-run")
        if extra:
            # Reprise ciblée : --retry-report ne retraite que les échecs.
            cmd += list(extra)

        self.log_widget.configure(state="normal")
        self.log_widget.delete("1.0", tk.END)
        self.log_widget.configure(state="disabled")
        self.tick = 0
        self.current_file = ""
        self.run_lbl.configure(text="")
        self.apply_btn.configure(state="disabled", text="EN COURS…")
        self.cancel_btn.configure(state="normal")
        self.pause_btn.configure(state="normal", text="PAUSE")
        self.paused = False
        self.cancelled = False
        self.progress.configure(value=0)
        self.progress_lbl.configure(text="0 / 0")
        # CREATE_NO_WINDOW: the engine must not flash a console on Windows.
        no_window = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        self.proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
            # Groupe de processus propre : la pause peut suspendre le moteur
            # et ses ffmpeg d'un seul signal (POSIX uniquement).
            start_new_session=(os.name != "nt"),
            creationflags=no_window)
        threading.Thread(target=self.drain, daemon=True).start()

    def cancel(self):
        """Interrompt le traitement : le fichier en cours est abandonné."""
        if not (self.proc and self.proc.poll() is None):
            return
        self.cancelled = True
        self.cancel_btn.configure(state="disabled")
        self.pause_btn.configure(state="disabled", text="PAUSE")
        if self.paused:
            # Un processus suspendu ne traite pas SIGTERM : on le réveille.
            self._signal_group(signal.SIGCONT)
            self.paused = False
        self.q.put("— annulation demandée, arrêt du fichier en cours… —")
        self.proc.terminate()

        def force():
            if self.proc and self.proc.poll() is None:
                self.proc.kill()

        self.force_timer = self.after(3000, force)

    def _tick(self):
        """Ligne de progression vivante, au moins une fois par seconde.

        Le journal reste propre (aucune ligne de battement) : c'est le fichier
        en cours et le temps écoulé qui changent à l'écran.
        """
        try:
            if self.proc and self.proc.poll() is None:
                if self.paused:
                    self.run_lbl.configure(
                        text=f"⏸ {self.current_file or 'traitement'} · en pause")
                else:
                    self.tick += 1
                    self.run_lbl.configure(text=heartbeat_text(
                        self.current_file,
                        time.monotonic() - self.t_start, self.tick))
            self.tick_timer = self.after(TICK_MS, self._tick)
        except tk.TclError:
            return          # fenêtre déjà fermée

    def _on_log_line(self, line: str):
        """Progression et dernier fichier, lus dans le journal (thread Tk)."""
        match = PROGRESS_RE.search(line)
        if not match:
            return
        self._set_progress(int(match.group(1)), int(match.group(2)))
        name = last_file_from(line)
        if name:
            self._set_last(name)
            self.current_file = name

    def _set_progress(self, done: int, total: int):
        pct = min(100, int(done * 100 / total)) if total else 0
        try:
            self.progress.configure(value=pct)
            parts = [f"{done} / {total}"]
            elapsed = time.monotonic() - self.t_start
            # ETA seulement quand la moyenne veut dire quelque chose : total
            # connu et au moins deux fichiers terminés (un seul, et le temps
            # mesuré est celui du démarrage du moteur, pas d'un encodage).
            if total and done >= 2 and elapsed > 0:
                per = elapsed / done
                parts.append(f"{per:.1f} s/piste")
                remaining = (total - done) * per
                if done < total and remaining >= 1:
                    parts.append(f"~{human_duration(remaining)} restantes")
            self.progress_lbl.configure(text=" · ".join(parts))
        except tk.TclError:
            pass        # fenêtre déjà fermée

    def _set_last(self, name: str):
        """Nom du dernier fichier terminé (le moteur journalise à la fin)."""
        try:
            if len(name) > 80:
                name = "…" + name[-79:]
            self.last_lbl.configure(text=f"Dernier terminé : {name}")
        except tk.TclError:
            pass        # fenêtre déjà fermée

    def _finished(self, rc: int):
        try:
            self.apply_btn.configure(state="normal", text="APPLIQUER")
            self.cancel_btn.configure(state="disabled")
            self.pause_btn.configure(state="disabled", text="PAUSE")
            self.paused = False
            self.run_lbl.configure(text="")
            if rc == 0 and not self.cancelled:
                self.progress.configure(value=100)
            self._show_failures()
        except tk.TclError:
            pass        # fenêtre déjà fermée

    def drain(self):
        """Lit le sous-processus et empile ses lignes ; le thread Tk affiche.

        Aucun appel Tk ici : `after()` depuis un autre thread casse la boucle
        (« main thread is not in main loop ») et tout le suivi du traitement
        était perdu. La fin du passage est empilée comme un tuple, traité par
        le pompeur.
        """
        assert self.proc and self.proc.stdout
        for line in self.proc.stdout:
            self.q.put(line.rstrip("\n"))
        rc = self.proc.wait()
        self.q.put("")
        self.q.put(f"— Terminé (code {rc}) —")
        self.q.put(("finished", rc))


if __name__ == "__main__":
    App().mainloop()
