#!/usr/bin/env python3
"""SimplyConvert GUI — single-window front-end for simplyconvert.py.

One screen: source folder, output folder, mode, bitrate, auto-volume,
dry-run — and an Apply button that streams the engine's log live into the
window. Pure tkinter (Python stdlib): no extra dependency, identical on
Linux, macOS and Windows.

Run it with `python3 simplyconvert_gui.py` (or via run_gui.sh / run_gui.bat).
"""

import os
import queue
import shutil
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "simplyconvert.py")

# Dossiers pré-remplis au démarrage : la bibliothèque et son arbre de sortie
# Ogg, à côté d'elle ("Musique" -> "Musique_ogg", le suffixe déjà utilisé par
# le bouton Parcourir). expanduser garde le même chemin sur macOS/Windows.
DEFAULT_SRC = os.path.expanduser("~/Musique")
DEFAULT_OUT = os.path.expanduser("~/Musique_ogg")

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
        self.widget.tag_configure("dim", foreground=DIM)

    def pump(self):
        # The Text is kept disabled (read-only look) — but Tk silently drops
        # insertions into a disabled widget, so enable around each batch.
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
        self.widget.after(120, self.pump)


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("SimplyConvert")
        self.configure(bg=BG)
        self.minsize(680, 560)
        self.proc = None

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
        self.src_var = tk.StringVar(value=DEFAULT_SRC)
        tk.Entry(opts, textvariable=self.src_var, bg=BG, fg=TEXT,
                 insertbackground=TEXT, relief="flat",
                 highlightthickness=1, highlightbackground=DIM) \
            .grid(row=0, column=1, sticky="ew", padx=6)
        tk.Button(opts, text="Parcourir…", command=self.pick_src,
                  bg=PANEL, fg=TEXT, activebackground=BG, activeforeground=TEXT,
                  relief="flat") \
            .grid(row=0, column=2)

        row(opts, 1, "Dossier de sortie")
        self.out_var = tk.StringVar(value=DEFAULT_OUT)
        tk.Entry(opts, textvariable=self.out_var, bg=BG, fg=TEXT,
                 insertbackground=TEXT, relief="flat",
                 highlightthickness=1, highlightbackground=DIM) \
            .grid(row=1, column=1, sticky="ew", padx=6)
        tk.Button(opts, text="Parcourir…", command=self.pick_out,
                  bg=PANEL, fg=TEXT, activebackground=BG, activeforeground=TEXT,
                  relief="flat") \
            .grid(row=1, column=2)

        row(opts, 2, "Mode")
        self.mode_var = tk.StringVar(value="compressidentify")
        mode_box = ttk.Combobox(opts, textvariable=self.mode_var, state="readonly",
                                values=["compressidentify", "compress", "identify"],
                                width=22)
        mode_box.grid(row=2, column=1, sticky="w", padx=6)

        row(opts, 3, "Débit Ogg/Opus")
        # 128 kbps is the engine default (DEFAULT_BITRATE_KBPS in simplyconvert.py).
        self.br_var = tk.IntVar(value=128)
        br_box = ttk.Combobox(opts, textvariable=self.br_var, state="readonly",                               values=[128, 160, 180, 256], width=22)
        br_box.grid(row=3, column=1, sticky="w", padx=6)

        self.auto_var = tk.BooleanVar(value=True)
        tk.Checkbutton(opts, text="Volume automatique (ReplayGain, égalise la "
                       "loudness ; les originaux ne sont jamais modifiés)",
                       variable=self.auto_var, bg=PANEL, fg=TEXT,
                       activebackground=PANEL, activeforeground=TEXT,
                       selectcolor=BG, relief="flat", highlightthickness=0) \
            .grid(row=4, column=0, columnspan=3, sticky="w", pady=(6, 0))

        # Vitesse maximale cochée par défaut : le moteur encode sans priorité
        # basse (pas d'os.nice), donc à pleine vitesse dès le lancement.
        self.fast_var = tk.BooleanVar(value=True)
        tk.Checkbutton(opts, text="Vitesse maximale (sans priorité basse — la "
                       "machine peut ralentir pendant la conversion)",
                       variable=self.fast_var, bg=PANEL, fg=TEXT,
                       activebackground=PANEL, activeforeground=TEXT,
                       selectcolor=BG, relief="flat", highlightthickness=0) \
            .grid(row=6, column=0, columnspan=3, sticky="w", pady=(6, 0))

        self.dry_var = tk.BooleanVar(value=False)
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
        self.log_widget.after(120, self.pumper.pump)

        # Le dossier de sortie suit la source quel que soit le moyen de la
        # changer : frappe dans le champ, collage, ou dialogue « Parcourir… ».
        # Une trace sur la variable couvre les trois cas — un rappel dans
        # pick_src ne voyait que le bouton, d'où le dossier de sortie qui ne
        # suivait pas quand la source était tapée à la main.
        self._last_src = self.src_var.get().strip()
        self.src_var.trace_add("write", self._on_src_changed)

        # Keep the engine's dependency check where the user can see it.
        if not self.check_engine():
            self.apply_btn.configure(state="disabled")

    # ----------------------------------------------------------------------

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

        mode = self.mode_var.get()
        cmd = [sys.executable, "-u", SCRIPT, mode, src, "-o", out]
        # Bitrate / auto-volume / speed only exist for the compress modes;
        # the identify parser would reject them ("argument inconnu").
        if mode != "identify":
            cmd += ["--bitrate", str(self.br_var.get())]
            if not self.auto_var.get():
                cmd.append("--no-auto-volume")
            if self.fast_var.get():
                cmd.append("--fast")
        if self.dry_var.get():
            cmd.append("--dry-run")

        self.log_widget.configure(state="normal")
        self.log_widget.delete("1.0", tk.END)
        self.log_widget.configure(state="disabled")
        self.apply_btn.configure(state="disabled", text="EN COURS…")
        # CREATE_NO_WINDOW: the engine must not flash a console on Windows.
        no_window = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        self.proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
            creationflags=no_window)
        threading.Thread(target=self.drain, daemon=True).start()

    def drain(self):
        assert self.proc and self.proc.stdout
        for line in self.proc.stdout:
            self.q.put(line.rstrip("\n"))
        rc = self.proc.wait()
        self.q.put("")
        self.q.put(f"— Terminé (code {rc}) —")
        self.after(0, lambda: self.apply_btn.configure(
            state="normal", text="APPLIQUER"))


if __name__ == "__main__":
    App().mainloop()
