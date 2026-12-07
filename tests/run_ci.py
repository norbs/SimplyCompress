#!/usr/bin/env python3
"""Run the GitHub workflow's shell steps locally (Linux job, bash).

`tests/` holds the checks; this script replays exactly what CI does instead of
keeping a second, divergent copy of the commands. It reads
`.github/workflows/ci.yml`, then executes every step that has a `run:` block in
a scratch workspace holding a copy of the project's Python files — the same
files a checkout would give the runner.

Steps named `Install ...` are skipped: they install ffmpeg/chromaprint through
apt, brew or choco, which a contributor already has (the script checks the
binaries it needs instead). Only the Linux matrix entry is simulated.

Requires PyYAML (`pip install pyyaml`) and ffmpeg/chromaprint in PATH.

Usage:
  python3 tests/run_ci.py                 # all runnable steps
  python3 tests/run_ci.py --list          # show step names
  python3 tests/run_ci.py --step "Verify the converted copy"
  python3 tests/run_ci.py --keep          # keep the scratch workspace
"""
import argparse
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
WORKFLOW = os.path.join(ROOT, ".github", "workflows", "ci.yml")


def load_steps():
    try:
        import yaml
    except ImportError:
        sys.exit("PyYAML manquant : pip install pyyaml")
    with open(WORKFLOW, encoding="utf-8") as f:
        data = yaml.safe_load(f)
    return data["jobs"]["test"]["steps"]


def prepare(workspace):
    """Give the scratch workspace the files a checkout would provide."""
    for name in os.listdir(ROOT):
        if name.endswith(".py"):
            shutil.copy(os.path.join(ROOT, name), workspace)
    # L'étape « Unit tests » lance `python -m pytest tests/test_units.py` :
    # sans le dossier tests/ elle échouait ici (« file or directory not
    # found ») alors qu'elle passe sur GitHub.
    shutil.copytree(os.path.join(ROOT, "tests"), os.path.join(workspace, "tests"),
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    # La clé AcoustID vit hors dépôt (acoustid.key, ignoré par git comme dans
    # l'app) : un runner GitHub n'en a pas et identifie avec la clé de démo.
    # En local, l'étape « compressidentify » doit interroger AcoustID avec la
    # vraie clé, donc le dossier de travail la reçoit aussi.
    key_file = os.path.join(ROOT, "acoustid.key")
    if os.path.isfile(key_file):
        shutil.copy(key_file, os.path.join(workspace, "acoustid.key"))


def report_acoustid_key(workspace):
    """Dit si le dossier de travail a trouvé la clé locale (jamais sa valeur)."""
    local = os.path.isfile(os.path.join(ROOT, "acoustid.key"))
    r = subprocess.run(
        [sys.executable, "-c",
         "import simplyconvert as s;"
         " print('demo' if s.ACOUSTID_CLIENT == s.ACOUSTID_DEMO_CLIENT"
         " else 'cle')"],
        cwd=workspace, capture_output=True, text=True,
        encoding="utf-8", errors="replace")
    found = (r.stdout or "").strip() == "cle"
    if not local:
        print("--- clé AcoustID : pas de acoustid.key local (clé de démo)")
    elif found:
        print("--- clé AcoustID : clé locale trouvée par le dossier de travail")
    else:
        print("--- clé AcoustID : ECHEC — le dossier de travail ne voit pas acoustid.key")
        err = (r.stderr or "").strip().splitlines()
        if err:
            print(f"    ! {err[-1]}")
    return 0 if (found or not local) else 1


def main():
    ap = argparse.ArgumentParser(description="Replay the CI workflow locally")
    ap.add_argument("--list", action="store_true", help="lister les étapes")
    ap.add_argument("--step", help="ne lancer qu'une étape (nom exact)")
    ap.add_argument("--keep", action="store_true", help="garder le dossier de travail")
    args = ap.parse_args()

    if not shutil.which("bash"):
        sys.exit("bash introuvable : ce lanceur rejoue les étapes shell du CI")

    steps = load_steps()
    if args.list:
        for s in steps:
            print(("run  " if "run" in s else "skip ") + str(s.get("name")))
        return 0

    workspace = tempfile.mkdtemp(prefix="ci_local_")
    prepare(workspace)
    key_rc = report_acoustid_key(workspace)
    ran = failed = 0
    try:
        for step in steps:
            name = str(step.get("name"))
            if "run" not in step:
                continue
            if name.startswith("Install"):
                print(f"--- {name} (ignoré : dépendances système déjà installées)")
                continue
            if args.step and name != args.step:
                continue
            if step.get("shell") not in (None, "bash"):
                print(f"--- {name} (ignoré : shell {step.get('shell')})")
                continue
            print(f"--- {name}")
            r = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", step["run"]],
                               cwd=workspace, capture_output=True, text=True,
                               encoding="utf-8", errors="replace")
            tail = (r.stdout or "").strip().splitlines()[-4:]
            for line in tail:
                print(f"    {line}")
            ran += 1
            if r.returncode != 0:
                failed += 1
                print(f"    ECHEC (code {r.returncode})")
                for line in (r.stderr or "").strip().splitlines()[-15:]:
                    print(f"    ! {line}")
                break
    finally:
        if args.keep:
            print(f"\n(dossier de travail conservé : {workspace})")
        else:
            shutil.rmtree(workspace, ignore_errors=True)

    print(f"\n{ran - failed}/{ran} étape(s) OK" if ran else "\naucune étape exécutée")
    return 1 if failed or not ran or key_rc else 0


if __name__ == "__main__":
    sys.exit(main())
