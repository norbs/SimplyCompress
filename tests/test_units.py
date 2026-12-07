"""Tests unitaires — les règles qui ne demandent ni ffmpeg ni réseau.

Le CI vérifie déjà la chaîne complète sur un ton (compression, tags,
ReplayGain, débit). Ici on couvre ce que ce test de bout en bout ne peut pas
voir : le choix entre deux formats d'un même morceau, les alias de balises,
les valeurs par défaut et le suivi du dossier de sortie.

    python -m pytest -q tests/test_units.py
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import simplyconvert as sc          # noqa: E402

try:                                # tkinter n'est pas garanti partout
    import simplyconvert_gui as gui  # noqa: E402
except Exception:                   # pragma: no cover - dépend de la machine
    gui = None


# ---------------------------------------------------------------------------
# Défauts partagés
# ---------------------------------------------------------------------------

def test_default_bitrate_is_128():
    assert sc.DEFAULT_BITRATE_KBPS == 128


def test_default_jobs_leaves_one_core():
    cpus = os.cpu_count() or 1
    assert sc.default_jobs() == max(1, cpus - 1)


# ---------------------------------------------------------------------------
# Même morceau dans plusieurs formats
# ---------------------------------------------------------------------------

def test_pick_duplicate_prefers_lossless_over_high_bitrate_lossy():
    ordered = sc.pick_duplicate([
        ("/m/Titre.mp3", "mp3", False, 320000.0),
        ("/m/Titre.flac", "flac", True, 900000.0),
    ])
    assert ordered[0][0] == "/m/Titre.flac"


def test_pick_duplicate_ranks_lossless_formats():
    ordered = sc.pick_duplicate([
        ("/m/T.wav", "wav", True, 1411200.0),
        ("/m/T.alac", "alac", True, 900000.0),
        ("/m/T.flac", "flac", True, 800000.0),
    ])
    assert [c[1] for c in ordered] == ["flac", "alac", "wav"]


def test_pick_duplicate_uses_bitrate_between_lossy_sources():
    ordered = sc.pick_duplicate([
        ("/m/T.mp3", "mp3", False, 128000.0),
        ("/m/T.m4a", "m4a", False, 256000.0),
    ])
    assert ordered[0][0] == "/m/T.m4a"


def test_pick_duplicate_is_deterministic_for_equal_candidates():
    first = sc.pick_duplicate([("/m/b.mp3", "mp3", False, 192000.0),
                               ("/m/a.mp3", "mp3", False, 192000.0)])
    second = sc.pick_duplicate([("/m/a.mp3", "mp3", False, 192000.0),
                                ("/m/b.mp3", "mp3", False, 192000.0)])
    assert first[0][0] == second[0][0] == "/m/a.mp3"


def test_find_duplicate_stems_reports_the_loser():
    files = [
        ("/m/A.flac", "", "A", "flac"),
        ("/m/A.mp3", "", "A", "mp3"),
        ("/m/B.mp3", "", "B", "mp3"),
    ]
    probe = lambda path: {"format": {"bit_rate": "320000"}}   # noqa: E731
    losers = sc.find_duplicate_stems(files, probe_fn=probe)
    assert losers == {"/m/A.mp3": "/m/A.flac"}


def test_find_duplicate_stems_ignores_same_stem_in_other_folder():
    files = [
        ("/m/1/A.mp3", "1", "A", "mp3"),
        ("/m/2/A.flac", "2", "A", "flac"),
    ]
    assert sc.find_duplicate_stems(files, probe_fn=lambda p: {}) == {}


def test_find_duplicate_stems_does_not_probe_unique_files():
    calls = []

    def probe(path):
        calls.append(path)
        return {}

    files = [("/m/B.mp3", "", "B", "mp3"), ("/m/C.flac", "", "C", "flac")]
    sc.find_duplicate_stems(files, probe_fn=probe)
    assert calls == []


# ---------------------------------------------------------------------------
# Balises (§3.2 : un seul nom canonique par champ)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw, expected", [
    ("TIT2", "title"),
    ("TPE1", "artist"),
    ("TPE2", "albumartist"),
    ("TSRC", "isrc"),
    ("TRCK", "tracknumber"),
    ("TXXX:BARCODE", "barcode"),
    ("COMM::eng", "comment"),
    ("year", "date"),
    ("publisher", "label"),
])
def test_id3_key_maps_to_canonical_key(raw, expected):
    assert sc._id3_key(raw) == expected


def test_write_fields_replaces_id3_frames_without_duplicating():
    from mutagen.id3 import ID3

    class Fake:
        def __init__(self):
            self.tags = ID3()

        def add_tags(self):
            pass

    fake = Fake()
    sc.write_fields(fake, {"title": "A", "artist": "B", "album": "", "date": "2001"})
    sc.write_fields(fake, {"title": "A", "artist": "B"})
    assert len(fake.tags.getall("TIT2")) == 1
    assert fake.tags.getall("TIT2")[0].text == ["A"]
    assert not fake.tags.getall("TALB")
    # TDRC stocke des ID3TimeStamp, pas des str : on compare leur rendu.
    assert str(fake.tags.getall("TDRC")[0].text[0]) == "2001"


# ---------------------------------------------------------------------------
# ReplayGain
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("rms, peak", [
    (6537.0, 20000.0),      # ≈ 0 dB
    (50.0, 500.0),          # très faible → gain plafonné
    (20000.0, 32767.0),     # très fort → atténuation
])
def test_compute_gain_stays_within_bounds(rms, peak):
    gain = sc.compute_gain(rms, peak)
    assert sc.MIN_GAIN <= gain <= sc.MAX_GAIN


# ---------------------------------------------------------------------------
# GUI : suivi du dossier de sortie et réglages
# ---------------------------------------------------------------------------

@pytest.mark.skipif(gui is None, reason="tkinter indisponible")
def test_follow_out_dir_tracks_the_source():
    assert gui.follow_out_dir("/m/Musique", "/m/Jazz", "/m/Musique_ogg") \
        == "/m/Jazz_ogg"


@pytest.mark.skipif(gui is None, reason="tkinter indisponible")
def test_follow_out_dir_keeps_an_explicit_choice():
    assert gui.follow_out_dir("/m/Musique", "/m/Jazz", "/m/ailleurs") \
        == "/m/ailleurs"


@pytest.mark.skipif(gui is None, reason="tkinter indisponible")
def test_follow_out_dir_ignores_trailing_slashes():
    assert gui.follow_out_dir("/m/Musique/", "/m/Jazz/", "/m/Musique_ogg/") \
        == "/m/Jazz_ogg"


@pytest.mark.skipif(gui is None, reason="tkinter indisponible")
def test_gui_defaults_match_the_engine():
    assert 128 in gui.BITRATE_CHOICES
    assert gui.default_jobs() == sc.default_jobs()


@pytest.mark.skipif(gui is None, reason="tkinter indisponible")
def test_gui_settings_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(gui, "SETTINGS_PATH", str(tmp_path / "gui.json"))
    assert gui.load_settings() == {}
    gui.save_settings({"source": "/m/Musique", "jobs": 2})
    assert gui.load_settings()["jobs"] == 2


@pytest.mark.skipif(gui is None, reason="tkinter indisponible")
def test_settings_path_lives_next_to_the_app(tmp_path, monkeypatch):
    monkeypatch.setattr(gui, "APP_DIR", str(tmp_path))
    assert gui.default_settings_path() == str(tmp_path / "gui.json")


@pytest.mark.skipif(gui is None, reason="tkinter indisponible")
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0,
                    reason="root écrit dans un dossier en lecture seule")
def test_settings_path_falls_back_to_home(tmp_path, monkeypatch):
    """Dossier de l'app non inscriptible -> ~/.music_compress/gui.json."""
    ro = tmp_path / "app"
    ro.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    ro.chmod(0o500)
    try:
        monkeypatch.setattr(gui, "APP_DIR", str(ro))
        monkeypatch.setenv("HOME", str(home))
        assert gui.default_settings_path() == str(
            home / ".music_compress" / "gui.json")
    finally:
        ro.chmod(0o700)


@pytest.mark.skipif(gui is None, reason="tkinter indisponible")
def test_gui_ignores_settings_of_a_missing_source(tmp_path):
    """Une source disparue ne doit pas figer dossiers, mode et cœurs."""
    assert gui.resume_settings({"source": str(tmp_path / "absent"),
                                "jobs": 2}) == {}
    assert gui.resume_settings({"jobs": 2}) == {}
    keep = {"source": str(tmp_path), "jobs": 2}
    assert gui.resume_settings(keep) == keep


# ---------------------------------------------------------------------------
# Cache d'identification (point 9)
# ---------------------------------------------------------------------------

def test_lookup_cache_roundtrip(tmp_path):
    src = tmp_path / "copie.ogg"
    src.write_bytes(b"x")
    cache = sc.LookupCache(str(tmp_path / "cache.json"))
    assert cache.get(str(src)) is None
    cache.put(str(src), {"title": "T", "artist": "A", "album": "Al",
                         "year": "1999", "genre": "Rock", "score": 0.9,
                         "delta": 1, "group_id": "gid"})
    cache.save()

    reloaded = sc.LookupCache(str(tmp_path / "cache.json"))
    assert reloaded.get(str(src))["album"] == "Al"


def test_lookup_cache_key_follows_the_file(tmp_path):
    """Un fichier retagué (mtime différent) n'est pas servi depuis le cache."""
    src = tmp_path / "copie.ogg"
    src.write_bytes(b"x")
    cache = sc.LookupCache(str(tmp_path / "cache.json"))
    cache.put(str(src), {"album": "Al"})
    assert cache.get(str(src)) is not None
    os.utime(str(src), (1, 1))
    assert cache.get(str(src)) is None
