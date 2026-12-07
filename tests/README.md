# tests/

Les vérifications du projet. Le CI (`.github/workflows/ci.yml`) les rejoue sur
ubuntu / macOS / Windows ; tout est aussi lançable à la main ici.

| fichier | rôle |
|---|---|
| `run_ci.py` | rejoue **toutes les étapes shell du workflow** (job Linux) dans un dossier temporaire, sans recopier les commandes : il lit `ci.yml`. C'est la façon de vérifier une modification avant de pousser. |
| `bench_opus.py` | compare les encodeurs Ogg/Opus (ffmpeg+libopus, opus-tools, GStreamer) sur le jeu de référence, à cible et réglages égaux ; mesure le débit du **flux audio seul**, le SNR et la distance spectrale. |
| `benchmark_tracks.txt` | les 30 titres de référence (chemins relatifs à `--root`), la même liste à chaque campagne — voir `BENCHMARK_30.md`. |

```bash
pip install pyyaml                 # pour run_ci.py uniquement
python3 tests/run_ci.py            # tout le CI en local (~1 min)
python3 tests/run_ci.py --list     # noms des étapes
python3 tests/run_ci.py --step "Verify the converted copy"

python3 tests/bench_opus.py --limit 3          # fumée : 3 titres
python3 tests/bench_opus.py --json /tmp/r.json # les 30 titres (~10 min)
```

`opusenc` vient de `opus-tools`, la chaîne GStreamer de `gst-plugins-base` : les
outils absents sont ignorés avec un message, sans faire échouer la mesure.

Note : `run_ci.py` ne démarre que le job Linux ; les spécificités macOS/Windows
(chemins, encodage de la console) ne sont couvertes que sur GitHub Actions.
