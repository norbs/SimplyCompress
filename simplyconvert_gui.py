#!/usr/bin/env python3
"""SimplyConvert GUI — single-window front-end for simplyconvert.py.

One screen: source folder, output folder, mode, bitrate, cores, auto-volume,
dry-run — and an Apply button that streams the engine's log live into the
window, with a progress bar and a Cancel button. Pure tkinter (Python
stdlib): no extra dependency, identical on Linux, macOS and Windows.

Run it with `python3 simplyconvert_gui.py` (or via run_gui.sh / run_gui.bat).
"""

import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

APP_DIR = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(APP_DIR, "simplyconvert.py")

# Dossiers pré-remplis au démarrage : la bibliothèque et son arbre de sortie
# Ogg, à côté d'elle ("Musique" -> "Musique_ogg", le suffixe déjà utilisé par
# le bouton Parcourir). expanduser garde le même chemin sur macOS/Windows.
DEFAULT_SRC = os.path.expanduser("~/Musique")
DEFAULT_OUT = os.path.expanduser("~/Musique_ogg")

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

    def __init__(self, widget: tk.Text, q: queue.Queue):
        self.widget = widget
        self.q = q
        self.timer = None
        self.widget.tag_configure("dim", foreground=DIM)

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
            self.widget.configure(state="normal")
            try:
                while True:
                    line = self.q.get_nowait()
                    tag = "dim" if line.startswith("  ") else None
                    self.widget.insert(tk.END, line + "\n", tag)
                    self.widget.see(tk.END)
                    inserted = True
            except queue.Empty:
                pass
            if inserted:
                self.widget.see(tk.END)
            self.widget.configure(state="disabled")
            self.timer = self.widget.after(120, self.pump)
        except tk.TclError:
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


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("SimplyConvert")
        self.configure(bg=BG)
        self.minsize(680, 620)
        self.proc = None
        self.cancelled = False
        self.force_timer = None
        self.cpu = os.cpu_count() or 1
        self.saved = resume_settings(load_settings())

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
        # Apply button
        # ------------------------------------------------------------------
        self.apply_btn = tk.Button(frm, text="APPLIQUER", command=self.apply,
                                   bg=ACCENT, fg="#062A3A",
                                   activebackground="#7AD4F9",
                                   activeforeground="#062A3A",
                                   relief="flat", font=("TkDefaultFont", 12, "bold"),
                                   padx=24, pady=8, cursor="hand2")
        self.apply_btn.pack(pady=(2, 6))

        # ------------------------------------------------------------------
        # Progression + annulation
        # ------------------------------------------------------------------
        bar_row = tk.Frame(frm, bg=BG)
        bar_row.pack(fill="x", padx=12, pady=(0, 6))
        self.progress = ttk.Progressbar(bar_row, mode="determinate",
                                        maximum=100, value=0)
        self.progress.pack(side="left", fill="x", expand=True)
        self.progress_lbl = tk.Label(bar_row, text="", bg=BG, fg=DIM, width=16,
                                     anchor="e")
        self.progress_lbl.pack(side="left", padx=(10, 0))
        self.cancel_btn = tk.Button(bar_row, text="ANNULER", command=self.cancel,
                                    bg=PANEL, fg=TEXT, activebackground=BG,
                                    activeforeground=TEXT, relief="flat",
                                    state="disabled", padx=10)
        self.cancel_btn.pack(side="left", padx=(10, 0))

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
        self.q = queue.Queue()
        self.pumper = ApplyLog(self.log_widget, self.q)
        self.pumper.timer = self.log_widget.after(120, self.pumper.pump)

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
        }

    def _clamped_jobs(self) -> int:
        try:
            jobs = int(self.jobs_var.get())
        except (TypeError, ValueError):
            jobs = default_jobs()
        return max(1, min(self.cpu, jobs))

    def on_close(self):
        save_settings(self.current_settings())
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
        self.destroy()

    def destroy(self):
        # Les rappels planifiés doivent être annulés avant la destruction :
        # sinon Tk les déclenche sur des widgets qui n'existent plus.
        self.pumper.stop()
        if self.force_timer is not None:
            try:
                self.after_cancel(self.force_timer)
            except tk.TclError:
                pass
            self.force_timer = None
        super().destroy()

    # ----------------------------------------------------------------------
    # Exécution

    def apply(self):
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

        mode = self.mode_var.get()
        cmd = [sys.executable, "-u", SCRIPT, mode, src, "-o", out]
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

        self.log_widget.configure(state="normal")
        self.log_widget.delete("1.0", tk.END)
        self.log_widget.configure(state="disabled")
        self.apply_btn.configure(state="disabled", text="EN COURS…")
        self.cancel_btn.configure(state="normal")
        self.cancelled = False
        self.progress.configure(value=0)
        self.progress_lbl.configure(text="")
        # CREATE_NO_WINDOW: the engine must not flash a console on Windows.
        no_window = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        self.proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
            creationflags=no_window)
        threading.Thread(target=self.drain, daemon=True).start()

    def cancel(self):
        """Interrompt le traitement : le fichier en cours est abandonné."""
        if not (self.proc and self.proc.poll() is None):
            return
        self.cancelled = True
        self.cancel_btn.configure(state="disabled")
        self.q.put("— annulation demandée, arrêt du fichier en cours… —")
        self.proc.terminate()

        def force():
            if self.proc and self.proc.poll() is None:
                self.proc.kill()

        self.force_timer = self.after(3000, force)

    def _set_progress(self, done: int, total: int):
        pct = min(100, int(done * 100 / total)) if total else 0
        try:
            self.progress.configure(value=pct)
            self.progress_lbl.configure(text=f"{done} / {total}")
        except tk.TclError:
            pass        # fenêtre déjà fermée

    def _finished(self, rc: int):
        try:
            self.apply_btn.configure(state="normal", text="APPLIQUER")
            self.cancel_btn.configure(state="disabled")
            if rc == 0 and not self.cancelled:
                self.progress.configure(value=100)
        except tk.TclError:
            pass        # fenêtre déjà fermée

    def drain(self):
        assert self.proc and self.proc.stdout
        for line in self.proc.stdout:
            match = PROGRESS_RE.search(line)
            if match:
                done, total = int(match.group(1)), int(match.group(2))
                try:
                    self.after(0, lambda d=done, t=total: self._set_progress(d, t))
                except tk.TclError:
                    return      # fenêtre fermée pendant le traitement
            self.q.put(line.rstrip("\n"))
        rc = self.proc.wait()
        self.q.put("")
        self.q.put(f"— Terminé (code {rc}) —")
        try:
            self.after(0, lambda: self._finished(rc))
        except tk.TclError:
            pass


if __name__ == "__main__":
    App().mainloop()
