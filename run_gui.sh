#!/usr/bin/env bash
# SimplyConvert GUI launcher — Linux / macOS
#
# Lancé depuis un terminal, il rend la main immédiatement ; lancé depuis
# Nautilus (qui exécute les scripts dans un terminal qu'il referme aussitôt),
# l'application survit à la fermeture de cette fenêtre.
#
# Sous Linux, l'application part dans une unité systemd transitoire
# (`systemd-run --user`). Un simple « & » ou `setsid` ne suffisait pas : le
# terminal appartient à un scope systemd qui est tué à sa fermeture, et
# l'enfant meurt avec lui (constaté : fenêtre qui s'ouvre puis se ferme,
# journal vide). Une unité séparée n'a pas ce lien.
# Ailleurs (macOS, système sans systemd), l'application reste au premier plan.
set -eu
DIR="$(cd "$(dirname "$0")" && pwd)"

if ! command -v python3 >/dev/null 2>&1; then
    echo "SimplyConvert : python3 introuvable." >&2
    exit 1
fi

if command -v systemd-run >/dev/null 2>&1 \
   && systemctl --user show-environment >/dev/null 2>&1 \
   && systemd-run --user --quiet --collect \
        --description="SimplyConvert" \
        --working-directory="$DIR" \
        /usr/bin/env python3 simplyconvert_gui.py 2>/dev/null; then
    exit 0
fi

# Repli : premier plan (le terminal reste attaché à l'application).
cd "$DIR"
exec python3 simplyconvert_gui.py
