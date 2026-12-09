# Vérifications locales, sans passer par GitHub.
#
#   make test   — les tests unitaires (rapides, ni ffmpeg ni réseau)
#   make ci     — rejoue les étapes de `.github/workflows/ci.yml` (ffmpeg,
#                 ffprobe, AcoustID ; PyYAML requis)
#   make check  — les deux, dans l'ordre du workflow
PYTHON ?= python3

.PHONY: check test ci

check: test ci

test:
	$(PYTHON) -m pytest -q tests/test_units.py

ci:
	$(PYTHON) tests/run_ci.py
