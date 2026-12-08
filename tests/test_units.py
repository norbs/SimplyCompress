"""Tests unitaires — les règles qui ne demandent ni ffmpeg ni réseau.

Le CI vérifie déjà la chaîne complète sur un ton (compression, tags,
ReplayGain, débit). Ici on couvre ce que ce test de bout en bout ne peut pas
voir : le choix entre deux formats d'un même morceau, les alias de balises,
les valeurs par défaut et le suivi du dossier de sortie.

    python -m pytest -q tests/test_units.py
"""

import json
import os
import queue
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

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
def test_gui_report_lives_next_to_the_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(gui, "SETTINGS_PATH", str(tmp_path / "gui.json"))
    assert gui.default_report_path() == str(tmp_path / "report.json")


@pytest.mark.skipif(gui is None, reason="tkinter indisponible")
def test_gui_log_colours_and_last_file():
    assert gui.log_tag("      échec : ffmpeg failed") == "err"
    assert gui.log_tag("      → Jazz/a.ogg (49 ko)") == "ok"
    assert gui.log_tag("  [1/2] conversion : a.flac") == "dim"
    assert gui.log_tag("Résumé : 2 convertis") is None

    assert gui.last_file_from("  [12/345] conversion : Jazz/x.flac") \
        == "Jazz/x.flac"
    assert gui.last_file_from("  [12/345] Jazz/x.ogg") == "Jazz/x.ogg"
    assert gui.last_file_from("Résumé : 2 convertis") == ""


@pytest.mark.skipif(gui is None, reason="tkinter indisponible")
def test_gui_failures_note_separates_unexpected_errors():
    # Un échec réseau et un bug du moteur ne se lisent pas pareil : seul le
    # second est annoncé comme inattendu (un bug, pas une panne réseau).
    assert gui.failures_note(0, 0) == ""
    assert gui.failures_note(2, 0) == "2 échec(s) — voir le journal"
    note = gui.failures_note(3, 1)
    assert note.startswith("3 échec(s) — voir le journal")
    assert "1 inattendu(s)" in note and "bug" in note
    assert gui.failures_note(1, "") == "1 échec(s) — voir le journal"

    # Les copies fautives sont nommées, sans noyer l'étiquette.
    assert gui.failures_note(3, 1, ["Jazz/a.ogg"]).endswith(" — Jazz/a.ogg")
    many = gui.failures_note(5, 4, [f"a{i}.ogg" for i in range(5)])
    assert "a0.ogg, a1.ogg, a2.ogg" in many and "(+2)" in many
    assert "a3.ogg" not in many
    # Un échec réseau n'est jamais nommé : seul le garde-fou l'est.
    assert gui.failures_note(1, 0, ["a.ogg"]) == "1 échec(s) — voir le journal"


def test_gui_names_the_copies_flagged_by_the_guard(tmp_path, monkeypatch):
    items = [{"output": "Jazz/a.ogg", "unexpected": True},
             {"output": "b.ogg", "reason": "503 MusicBrainz"},
             {"output": "c.ogg", "unexpected": False},
             {"source": "d.flac", "unexpected": True},
             "pas un dict"]
    assert gui.unexpected_failures(items) == ["Jazz/a.ogg", "d.flac"]
    assert gui.unexpected_failures([]) == []
    assert gui.unexpected_failures(None) == []


@pytest.mark.skipif(gui is None, reason="tkinter indisponible")
def test_gui_human_duration():
    assert gui.human_duration(12) == "12 s"
    assert gui.human_duration(260) == "4 min 20 s"
    assert gui.human_duration(3900) == "1 h 05"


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
# Sorties déjà présentes, garde-fous, espace, rapport (points 1, 2, 5)
# ---------------------------------------------------------------------------

def _wav(path, seconds=1.0, rate=8000):
    """Petit WAV silencieux : un audio que mutagen sait lire, sans ffmpeg."""
    import struct
    import wave
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(struct.pack("<h", 0) * int(seconds * rate))
    return str(path)


def test_output_problem_flags_empty_and_inconsistent_copies(tmp_path):
    empty = tmp_path / "vide.ogg"
    empty.write_bytes(b"")
    assert sc.output_problem(str(empty)) == "fichier vide"
    assert "illisible" in sc.output_problem(str(tmp_path / "absent.ogg"))

    good = _wav(tmp_path / "bon.wav", seconds=2.0)
    assert sc.output_problem(good) == ""
    assert sc.output_problem(good, 2.0) == ""

    short = _wav(tmp_path / "court.wav", seconds=1.0)
    assert "durée incohérente" in sc.output_problem(short, 30.0)


def test_guard_paths_refuses_overlapping_folders(tmp_path):
    src = tmp_path / "Musique"
    src.mkdir()
    inside = src / "Ogg"
    inside.mkdir()
    with pytest.raises(SystemExit):
        sc.guard_paths(str(src), str(src))
    with pytest.raises(SystemExit):
        sc.guard_paths(str(src), str(inside))
    with pytest.raises(SystemExit):
        sc.guard_paths(str(inside), str(src))
    with pytest.raises(SystemExit):
        sc.guard_paths(str(tmp_path / "absent"), str(tmp_path / "out"))
    sc.guard_paths(str(src), str(tmp_path / "Musique_ogg"))   # voisin : ok


def test_output_space_estimate_ignores_existing_copies(tmp_path):
    src = tmp_path / "Musique"
    src.mkdir()
    lossless = src / "a.flac"
    lossless.write_bytes(b"x" * 1000)
    lossy = src / "b.mp3"
    lossy.write_bytes(b"y" * 1000)
    out = tmp_path / "out"
    out.mkdir()
    files = [(str(lossless), "", "a", "flac"), (str(lossy), "", "b", "mp3")]
    assert sc.estimate_output_bytes(files, str(out)) == 300 + 1000
    (out / "a.ogg").write_bytes(b"z")
    assert sc.estimate_output_bytes(files, str(out)) == 1000


def test_free_space_refuses_a_disk_that_is_far_too_small(tmp_path):
    with pytest.raises(SystemExit):
        sc.check_free_space(str(tmp_path), 10 ** 18)


def test_report_roundtrip_and_retry_selection(tmp_path):
    report = {"version": 1, "command": "compress",
              "output": str(tmp_path), "summary": {"failed": 2},
              "failures": [
                  {"source": "A/x.flac", "output": None, "stage": "compress",
                   "reason": "boum"},
                  {"source": None, "output": "A/y.ogg", "stage": "identify",
                   "reason": "réseau"}]}
    path = tmp_path / "rapport.json"
    sc.write_report(str(path), report)
    assert json.loads(path.read_text(encoding="utf-8"))["summary"]["failed"] == 2
    assert sc.load_retry(str(path), "compress") == {"A/x.flac"}
    assert sc.load_retry(str(path), "identify") == {"A/y.ogg"}


# ---------------------------------------------------------------------------
# Cache d'identification (point 9) et robustesse des caches (point 4)
# ---------------------------------------------------------------------------

def test_cache_quarantines_a_corrupt_file(tmp_path):
    path = tmp_path / "cache.json"
    path.write_text("{pas du json", encoding="utf-8")
    cache = sc.LookupCache(str(path))
    assert cache.data == {}
    assert cache.error
    assert (tmp_path / "cache.json.bad").exists()
    assert not path.exists()


def test_cache_reads_the_old_flat_format(tmp_path):
    src = tmp_path / "copie.ogg"
    src.write_bytes(b"x")
    key = sc.RgCache(str(tmp_path / "neuf.json")).key(str(src))
    path = tmp_path / "cache.json"
    path.write_text(json.dumps({key: {"gain": 1.5, "peak": 100}}),
                    encoding="utf-8")
    assert sc.RgCache(str(path)).get(str(src))["gain"] == 1.5


def test_cache_save_writes_a_versioned_envelope(tmp_path):
    src = tmp_path / "copie.ogg"
    src.write_bytes(b"x")
    path = tmp_path / "cache.json"
    cache = sc.LookupCache(str(path))
    cache.put(str(src), {"album": "Al"})
    cache.save()
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["version"] == 1
    assert list(raw["entries"].values())[0]["album"] == "Al"


def test_cache_save_keeps_what_another_instance_wrote(tmp_path):
    mine_src = tmp_path / "mien.ogg"
    mine_src.write_bytes(b"x")
    theirs_src = tmp_path / "leur.ogg"
    theirs_src.write_bytes(b"y")
    path = tmp_path / "cache.json"
    mine = sc.LookupCache(str(path))
    theirs = sc.LookupCache(str(path))
    mine.put(str(mine_src), {"album": "Mien"})
    theirs.put(str(theirs_src), {"album": "Leur"})
    mine.save()
    theirs.save()
    reloaded = sc.LookupCache(str(path))
    assert reloaded.get(str(mine_src))["album"] == "Mien"
    assert reloaded.get(str(theirs_src))["album"] == "Leur"


def test_lookup_cache_forgets_old_entries(tmp_path):
    src = tmp_path / "copie.ogg"
    src.write_bytes(b"x")
    path = tmp_path / "cache.json"
    cache = sc.LookupCache(str(path))
    cache.put(str(src), {"album": "Al"})
    cache.data[cache.key(str(src))]["at"] = 1        # très vieux
    cache.save()
    assert json.loads(path.read_text(encoding="utf-8"))["entries"] == {}


# ---------------------------------------------------------------------------
# Cache d'identification (historique)
# ---------------------------------------------------------------------------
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


# ---------------------------------------------------------------------------
# Clé AcoustID : hors dépôt, résolue dans un ordre fixe
# ---------------------------------------------------------------------------

def test_acoustid_key_resolution_order(tmp_path, monkeypatch):
    """Env > acoustid.key du script > ~/.music_compress > clé de démo.

    Les valeurs sont factices : le dépôt est public, la vraie clé n'y est
    jamais et ce test ne doit pas en dépendre.
    """
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(sc, "SCRIPT_DIR", str(tmp_path))
    monkeypatch.setattr(sc.os.path, "expanduser", lambda p: str(home))
    monkeypatch.delenv("ACOUSTID_CLIENT_KEY", raising=False)

    # Aucune source : repli sur la clé de démonstration.
    assert sc.resolve_acoustid_client() == sc.ACOUSTID_DEMO_CLIENT

    # ~/.music_compress/acoustid.key, quand le dossier du script n'en a pas.
    home_key = home / ".music_compress" / "acoustid.key"
    home_key.parent.mkdir(parents=True)
    home_key.write_text("cle-maison-factice\n", encoding="utf-8")
    assert sc.resolve_acoustid_client() == "cle-maison-factice"

    # acoustid.key à côté du script gagne, et seule la première ligne compte.
    (tmp_path / "acoustid.key").write_text("cle-script-factice\nligne-ignoree\n",
                                           encoding="utf-8")
    assert sc.resolve_acoustid_client() == "cle-script-factice"

    # La variable d'environnement gagne sur les deux fichiers.
    monkeypatch.setenv("ACOUSTID_CLIENT_KEY", "cle-env-factice")
    assert sc.resolve_acoustid_client() == "cle-env-factice"


# ---------------------------------------------------------------------------
# Réseau : reprise des 503 et disjoncteur par hôte (serveur local seulement)
# ---------------------------------------------------------------------------

class _FlakyHandler(BaseHTTPRequestHandler):
    """503 les `fail_times` premières requêtes, puis `status` (200 = JSON)."""

    fail_times = 0
    status = 200
    retry_after = "0"
    calls = 0

    def do_GET(self):                # noqa: N802 - nom imposé par le module
        cls = type(self)
        cls.calls += 1
        if cls.calls <= cls.fail_times:
            self.send_response(503)
            self.send_header("Retry-After", cls.retry_after)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if cls.status != 200:
            self.send_response(cls.status)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = json.dumps({"ok": True}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):    # pytest n'a pas besoin du journal HTTP
        pass


@pytest.fixture
def flaky_server():
    """Serveur HTTP sur 127.0.0.1 — aucun accès au réseau réel."""
    started = []

    def start(fail_times=0, status=200, retry_after="0"):
        handler = type("Handler", (_FlakyHandler,),
                       {"fail_times": fail_times, "calls": 0,
                        "status": status, "retry_after": retry_after})
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        started.append(srv)
        return srv, handler

    yield start
    for srv in started:
        srv.shutdown()
        srv.server_close()


@pytest.fixture
def fast_retries(monkeypatch):
    """Délais nuls et disjoncteur neuf : test rapide et isolé."""
    monkeypatch.setattr(sc, "RETRY_BASE_DELAY_SEC", 0.0)
    monkeypatch.setattr(sc, "RETRY_BUDGET_SEC", 0.0)
    monkeypatch.setattr(sc, "MB_RATE_LIMIT_SEC", 0.0)
    monkeypatch.setattr(sc, "BREAKER", sc.HostBreaker())
    monkeypatch.setattr(sc, "NET", sc.NetStats())


def test_http_get_json_retries_503_then_succeeds(flaky_server, fast_retries):
    srv, handler = flaky_server(fail_times=2)
    url = f"http://127.0.0.1:{srv.server_port}/ws/2/release-group/abc?fmt=json"
    assert sc.http_get_json(url) == {"ok": True}
    assert handler.calls == 3                 # 503, 503, puis 200
    assert sc.NET.requests == 3 and sc.NET.retries == 2


def test_breaker_stops_hammering_an_unavailable_host(flaky_server, fast_retries):
    srv, handler = flaky_server(fail_times=10 ** 6)
    host = f"127.0.0.1:{srv.server_port}"
    url = f"http://{host}/ws/2/release-group/abc"
    with pytest.raises(OSError):
        sc.http_get_json(url)
    assert handler.calls == sc.RETRY_ATTEMPTS     # tout le cycle a échoué
    assert sc.BREAKER.opened[host] == 1           # une coupure, comptée
    with pytest.raises(sc.CircuitOpen):           # hôte coupé
        sc.http_get_json(url)
    assert handler.calls == sc.RETRY_ATTEMPTS     # plus aucune requête émise


def test_lookup_cache_keeps_the_per_field_status(tmp_path):
    src = tmp_path / "copie.ogg"
    src.write_bytes(b"x")
    cache = sc.LookupCache(str(tmp_path / "cache.json"))
    cache.put(str(src), {"title": "T", "artist": "A", "album": "Al",
                         "year": "", "genre": "pop", "group_id": "g"})
    entry = cache.get(str(src))
    assert sc.missing_fields(entry) == ["year"]
    entry["year"] = "1985"
    sc.mark_meta_retry(entry)
    cache.put(str(src), entry)
    saved = cache.get(str(src))
    assert sc.missing_fields(saved) == []         # plus rien à reprendre
    assert "meta_next_try" not in saved


def test_lookup_cache_backs_off_between_two_retries(tmp_path):
    src = tmp_path / "copie.ogg"
    src.write_bytes(b"x")
    cache = sc.LookupCache(str(tmp_path / "cache.json"))
    entry = sc.mark_meta_retry({"title": "T", "artist": "A", "album": "Al",
                                "year": "", "genre": "", "group_id": "g"})
    cache.put(str(src), entry)
    saved = cache.get(str(src))
    assert saved["meta_attempts"] == 1
    assert sc.meta_retry_due(saved) is False      # repoussée d'une heure
    assert sc.meta_retry_due(saved, now=saved["meta_next_try"] + 1) is True


def test_retry_after_beyond_the_budget_stops_at_once(flaky_server, fast_retries,
                                                     monkeypatch):
    """Une pause demandée plus longue que le budget : inutile d'insister."""
    monkeypatch.setattr(sc, "RETRY_BUDGET_SEC", 15.0)
    srv, handler = flaky_server(fail_times=10 ** 6, retry_after="3600")
    url = f"http://127.0.0.1:{srv.server_port}/ws/2/release-group/abc"
    with pytest.raises(OSError):
        sc.http_get_json(url)
    assert handler.calls == 1                  # pas quatre attentes d'une heure


def test_404_is_not_retried_and_does_not_trip_the_breaker(flaky_server,
                                                         fast_retries):
    """Une réponse définitive n'est ni une panne ni un motif de disjoncteur."""
    srv, handler = flaky_server(status=404)
    url = f"http://127.0.0.1:{srv.server_port}/release-group/abc/front-250"
    with pytest.raises(OSError):
        sc.http_get_json(url)
    assert handler.calls == 1                  # une seule tentative
    assert sc.BREAKER.fails == {} and sc.BREAKER.open_until == {}
    with pytest.raises(OSError):               # l'hôte reste joignable
        sc.http_get_json(url)
    assert handler.calls == 2


def test_breaker_allows_a_single_probe_after_the_cooldown(flaky_server,
                                                          fast_retries):
    srv, handler = flaky_server(fail_times=10 ** 6)
    host = f"127.0.0.1:{srv.server_port}"
    url = f"http://{host}/ws/2/release-group/abc"
    with pytest.raises(OSError):
        sc.http_get_json(url)                  # cycle raté → hôte coupé
    assert host in sc.BREAKER.open_until
    before = handler.calls

    # Fenêtre écoulée (simulée) : une sonde unique passe, pas un cycle entier.
    sc.BREAKER.open_until[host] = time.monotonic() - 1
    with pytest.raises(sc.CircuitOpen):
        sc.http_get_json(url)
    assert handler.calls == before + 1
    assert sc.BREAKER.open_until[host] > time.monotonic()   # recoupé aussitôt


def test_retagging_replaces_the_cache_key(tmp_path):
    """Retaguer change taille/mtime : l'ancienne entrée ne doit pas rester."""
    src = tmp_path / "copie.ogg"
    src.write_bytes(b"x")
    cache = sc.LookupCache(str(tmp_path / "cache.json"))
    cache.put(str(src), {"title": "T", "year": "", "genre": ""})
    old_key = cache.key(str(src))

    src.write_bytes(b"xx")                     # la copie est retaguée
    cache.put(str(src), {"title": "T", "year": "1985"}, drop_key=old_key)
    assert len(cache.data) == 1                # pas de doublon de clé
    assert cache.get(str(src))["year"] == "1985"


def test_dropped_cache_key_is_not_resurrected_by_the_save_merge(tmp_path):
    """save() fusionne le disque : la clé purgée ne doit pas revenir."""
    path = str(tmp_path / "cache.json")
    src = tmp_path / "copie.ogg"
    src.write_bytes(b"x")
    cache = sc.LookupCache(path)
    cache.put(str(src), {"title": "T"})
    cache.save()                               # l'ancienne clé est sur le disque
    old_key = cache.key(str(src))

    src.write_bytes(b"xx")                     # retaggage
    cache.put(str(src), {"title": "T", "year": "1985"}, drop_key=old_key)
    cache.save()

    reloaded = sc.LookupCache(path)
    assert old_key not in reloaded.data
    assert len(reloaded.data) == 1
    assert reloaded.get(str(src))["year"] == "1985"


# ---------------------------------------------------------------------------
# Journal du GUI : rafales bornées et battement de cœur
# ---------------------------------------------------------------------------

class _FakeText:
    """Widget Tk minimal : la pompe et le battement ne touchent que ceci."""

    def __init__(self):
        self.lines = []
        self.sees = 0
        self.state = "normal"

    def tag_configure(self, *args, **kwargs):
        pass

    def insert(self, index, text, tag=None):
        self.lines.append(text)

    def see(self, index):
        self.sees += 1

    def configure(self, **kwargs):
        self.state = kwargs.get("state", self.state)

    def winfo_exists(self):
        return True

    def index(self, spec):
        return f"{len(self.lines) + 1}.0"     # fin du texte (après le \n final)

    def delete(self, start, end):
        first = int(str(start).split(".")[0]) - 1
        last = int(str(end).split(".")[0]) - 1
        del self.lines[first:last]

    def after(self, ms, callback):
        return "timer"


@pytest.mark.skipif(gui is None, reason="tkinter indisponible")
def test_log_pump_bounds_a_burst_and_keeps_one_scroll():
    """Une rafale ne doit ni geler la fenêtre ni multiplier les défilements."""
    widget = _FakeText()
    log = gui.ApplyLog(widget, queue.Queue())
    log.q.put("début")
    log.pump()
    assert widget.sees == 1 and widget.lines == ["début\n"]

    for i in range(gui.MAX_LINES_PER_PUMP * 2):
        log.q.put(f"ligne {i}")
    log.pump()
    assert len(widget.lines) == 1 + gui.MAX_LINES_PER_PUMP
    assert log.q.qsize() == gui.MAX_LINES_PER_PUMP     # le reste attend
    assert widget.sees == 2                            # un seul see() par lot


@pytest.mark.skipif(gui is None, reason="tkinter indisponible")
def test_log_is_trimmed_to_max_lines():
    """Le journal Tk ne grossit pas sans fin, même sur une grosse bibliothèque."""
    widget = _FakeText()
    log = gui.ApplyLog(widget, queue.Queue())
    total = gui.MAX_LOG_LINES + 500
    for i in range(total):
        log.q.put(f"ligne {i}")
    for _ in range(total // gui.MAX_LINES_PER_PUMP + 2):
        log.pump()
    assert len(widget.lines) == gui.MAX_LOG_LINES
    assert widget.lines[-1] == f"ligne {total - 1}\n"       # la fin est gardée
    assert gui.MAX_LOG_LINES == 15_000


@pytest.mark.skipif(gui is None, reason="tkinter indisponible")
def test_heartbeat_names_the_current_file_and_blinks():
    """La ligne « en cours » change à chaque seconde (preuve de vie)."""
    a = gui.heartbeat_text("Jazz/x.flac", 12.4, 1)
    b = gui.heartbeat_text("Jazz/x.flac", 12.4, 2)
    assert "Jazz/x.flac" in a and "12 s" in a
    assert a != b                                   # l'icône alterne
    assert "en cours" in gui.heartbeat_text("", 0, 1)


def test_cover_cache_serves_the_next_copy_without_a_request(tmp_path,
                                                            monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("aucune requête attendue : pochette en cache")

    monkeypatch.setattr(sc, "_request", boom)
    cover_dir = tmp_path / "covers"
    cover_dir.mkdir()
    (cover_dir / "gid-1.jpg").write_bytes(b"\xff\xd8jpeg")
    assert sc.fetch_cover("gid-1", str(cover_dir)) == b"\xff\xd8jpeg"


@pytest.mark.parametrize("command", ["compress", "compressidentify",
                                      "identify"])
def test_missing_output_is_a_clear_error(tmp_path, monkeypatch, command):
    """Sans -o, chaque commande s'arrête sur un message, pas sur un TypeError.

    `sys.exit("texte")` met le texte dans SystemExit.code : l'interpréteur en
    fait un code 1 en l'affichant sur stderr.
    """
    monkeypatch.setattr(sys, "argv", ["simplyconvert.py", command,
                                      str(tmp_path)])
    with pytest.raises(SystemExit) as exc:
        sc.main()
    assert isinstance(exc.value.code, str)      # message, pas un code de succès
    assert command in exc.value.code and "-o/--output" in exc.value.code


def test_meta_pending_entry_lists_what_is_missing():
    entry = {"year": "1985", "genre": "", "meta_attempts": 2,
             "meta_next_try": 1_700_000_000}
    assert sc.meta_pending_entry("A/x.ogg", entry) == {
        "output": "A/x.ogg", "fields": ["genre"],
        "next_try": 1_700_000_000, "attempts": 2}
    assert sc.meta_pending_entry("A/x.ogg", {"year": "1", "genre": "pop"}) \
        is None


@pytest.mark.skipif(gui is None, reason="tkinter indisponible")
def test_pending_note_says_when_the_retry_is_planned():
    # Marge de 10 min : la troncature à la seconde ne fait pas basculer
    # l'arrondi d'une heure à l'autre (sinon le test dépend de l'instant).
    item = {"output": "x.ogg", "fields": ["genre"],
            "next_try": int(time.time()) + 3 * 3600 + 600}
    note = gui.pending_note([item])
    assert "métadonnées incomplètes" in note and "3 h" in note
    assert "reprise prévue dans" in note
    assert gui.pending_note([]) == ""
    assert "reprise prévue" in gui.pending_note([{"next_try": 0}])


def test_placeholder_genre_is_never_used():
    """« Inconnu » n'est ni repris de la source ni écrit depuis MusicBrainz."""
    assert sc.is_placeholder_genre("Inconnu")
    assert sc.is_placeholder_genre(" unknown ")
    assert not sc.is_placeholder_genre("pop rock")
    assert sc.pick_android_genre([], [{"name": "Inconnu", "count": 3}]) == ""
    assert sc.pick_android_genre([{"name": "pop rock", "count": 1}], []) \
        == "pop rock"


def test_tags_up_to_date_ignores_fields_still_unknown():
    """Un champ que l'identification n'a pas trouvé ne force pas une réécriture
    (sinon la copie incomplète serait retaguée à chaque passage)."""
    tags = {"title": ["T"], "artist": ["A"]}
    assert sc.tags_up_to_date(tags, {"title": "T", "artist": "A",
                                     "date": "", "genre": ""})
    assert not sc.tags_up_to_date(tags, {"title": "T", "artist": "B"})
    assert not sc.tags_up_to_date(tags, {"title": "T", "genre": "pop"})


def test_cache_sweep_forgets_stale_keys(tmp_path):
    """Une copie retaguée et un fichier disparu ne laissent pas d'orphelin."""
    src = tmp_path / "copie.ogg"
    src.write_bytes(b"x")
    cache = sc.LookupCache(str(tmp_path / "cache.json"))
    cache.put(str(src), {"title": "T"})
    src.write_bytes(b"xx")                      # clé taille/mtime périmée
    gone = tmp_path / "disparue.ogg"
    gone.write_bytes(b"x")
    cache.put(str(gone), {"title": "G"})
    gone.unlink()

    assert cache.sweep() == 2
    assert cache.data == {}
    assert cache.dirty is True


# ---------------------------------------------------------------------------
# Relance : une copie existante est adoptée, le manifeste survit au passage
# ---------------------------------------------------------------------------

def _run_compress(src, out, report, monkeypatch, *extra):
    monkeypatch.setattr(sys, "argv",
                        ["simplyconvert.py", "compress", str(src),
                         "-o", str(out), "--jobs", "1",
                         "--no-auto-volume", "--report", str(report),
                         *extra])
    sc.main()
    with open(str(report), encoding="utf-8") as f:
        return json.load(f)


def test_second_run_does_not_rewrite_existing_copies(tmp_path, monkeypatch):
    src = tmp_path / "Musique"
    out = tmp_path / "Musique_ogg"
    src.mkdir()
    out.mkdir()
    for i in range(3):
        _wav(src / f"{i:02d}.wav", seconds=0.4, rate=44100)
    report = tmp_path / "rapport.json"

    first = _run_compress(src, out, report, monkeypatch)
    assert first["summary"]["converted"] == 3
    copies = sorted(out.glob("*.ogg"))
    assert len(copies) == 3
    stamps = {p.name: p.stat().st_mtime_ns for p in copies}

    # Copie présente mais absente du manifeste (passage interrompu, ou copie
    # d'une version antérieure) : elle doit être adoptée, pas sondée à chaque
    # passage sans jamais être enregistrée.
    os.remove(os.path.join(str(out), sc.MANIFEST_NAME))
    second = _run_compress(src, out, report, monkeypatch)
    assert second["summary"]["dest_exists"] == 3
    with open(os.path.join(str(out), sc.MANIFEST_NAME), encoding="utf-8") as f:
        assert len(json.load(f)) == 3

    third = _run_compress(src, out, report, monkeypatch)
    assert third["summary"] == {"converted": 0, "copied": 0, "kept": 3,
                                "failed": 0, "dest_exists": 0, "same_track": 0}
    # Rien réécrit : ni nouveau fichier, ni date de copie modifiée.
    assert {p.name: p.stat().st_mtime_ns for p in copies} == stamps
    assert sorted(p.name for p in out.glob("*.ogg")) == sorted(stamps)


@pytest.mark.parametrize("interval,every",
                         [(0.0, 10 ** 9), (10 ** 9, 1)],
                         ids=["par-intervalle", "par-nombre"])
def test_manifest_is_written_before_the_run_ends(tmp_path, monkeypatch,
                                                 interval, every):
    src = tmp_path / "Musique"
    out = tmp_path / "Musique_ogg"
    src.mkdir()
    out.mkdir()
    for i in range(2):
        _wav(src / f"{i:02d}.wav", seconds=0.4, rate=44100)
    monkeypatch.setattr(sc, "MANIFEST_SAVE_INTERVAL_S", interval)
    monkeypatch.setattr(sc, "MANIFEST_SAVE_EVERY", every)
    real = sc.convert_to_ogg
    seen = {}

    def spy(path, dst, kbps):
        if path.endswith("01.wav"):
            mpath = os.path.join(str(out), sc.MANIFEST_NAME)
            if os.path.exists(mpath):
                with open(mpath, encoding="utf-8") as f:
                    seen.update(json.load(f))
        return real(path, dst, kbps)

    monkeypatch.setattr(sc, "convert_to_ogg", spy)
    _run_compress(src, out, tmp_path / "r.json", monkeypatch)
    assert "00.wav" in seen      # déjà écrit alors que le passage tourne


def _ffmpeg(*args):
    """Encode un fichier de test avec ffmpeg (flac, mp3…)."""
    import subprocess
    subprocess.run(["ffmpeg", "-y", "-v", "error", *map(str, args)],
                   check=True, capture_output=True)


def test_duplicate_format_loser_is_recorded_and_not_probed_again(tmp_path,
                                                                monkeypatch):
    src = tmp_path / "Musique"
    out = tmp_path / "Musique_ogg"
    src.mkdir()
    out.mkdir()
    wav = _wav(src / "Titre.wav", seconds=0.5, rate=44100)
    mp3 = src / "Titre.mp3"
    flac = src / "Titre.flac"
    _ffmpeg("-i", wav, "-c:a", "flac", flac)
    _ffmpeg("-i", wav, "-c:a", "libmp3lame", "-b:a", "128k", mp3)
    os.remove(wav)                     # ne reste que le doublon flac + mp3

    report = tmp_path / "rapport.json"
    first = _run_compress(src, out, report, monkeypatch)
    assert first["summary"]["converted"] == 1
    assert first["summary"]["same_track"] == 1

    with open(os.path.join(str(out), sc.MANIFEST_NAME), encoding="utf-8") as f:
        manifest = json.load(f)
    # Le doublon écarté pointe vers la copie du format retenu (le FLAC).
    assert manifest == {"Titre.flac": "Titre.ogg", "Titre.mp3": "Titre.ogg"}

    probes = []
    real_probe = sc.ffprobe_json
    monkeypatch.setattr(sc, "ffprobe_json",
                        lambda path: probes.append(path) or real_probe(path))
    second = _run_compress(src, out, report, monkeypatch)
    assert second["summary"]["kept"] == 2
    assert second["summary"]["same_track"] == 0
    assert second["summary"]["dest_exists"] == 0
    # Seule la sonde de classement des doublons reste, sur le MP3 : le FLAC et
    # le doublon écarté sont reconnus par le manifeste, sans sonde de sortie.
    assert probes == [str(mp3)]


# ---------------------------------------------------------------------------
# Reprise ciblée étendue (meta_pending) et nettoyage --prune
# ---------------------------------------------------------------------------

def test_retry_report_accepts_pending_metadata_copies(tmp_path, monkeypatch):
    src = tmp_path / "Musique"
    out = tmp_path / "Musique_ogg"
    src.mkdir()
    out.mkdir()
    for i in range(2):
        _wav(src / f"{i:02d}.wav", seconds=0.4, rate=44100)
    report = tmp_path / "rapport.json"
    _run_compress(src, out, report, monkeypatch)

    retry = tmp_path / "retry.json"
    retry.write_text(json.dumps({
        "version": 1, "command": "compressidentify", "failures": [],
        "meta_pending": [{"output": "01.ogg", "fields": ["year", "genre"],
                          "next_try": 0, "attempts": 0}]}), encoding="utf-8")
    assert sc.load_pending_outputs(str(retry)) == {"01.ogg"}

    resumed = _run_compress(src, out, tmp_path / "reprise.json", monkeypatch,
                            "--retry-report", str(retry))
    # Seule la copie citée par meta_pending revient, ramenée à sa source : le
    # reste du dossier n'est ni sondé ni réencodé.
    assert resumed["summary"]["kept"] == 1
    assert resumed["summary"]["converted"] == 0
    assert resumed["retry"] is True


def test_prune_lists_then_deletes_orphan_copies(tmp_path, monkeypatch):
    src = tmp_path / "Musique"
    out = tmp_path / "Musique_ogg"
    src.mkdir()
    out.mkdir()
    for i in range(2):
        _wav(src / f"{i:02d}.wav", seconds=0.4, rate=44100)
    report = tmp_path / "rapport.json"
    _run_compress(src, out, report, monkeypatch)
    assert sorted(p.name for p in out.glob("*.ogg")) == ["00.ogg", "01.ogg"]

    (src / "01.wav").unlink()          # la source disparaît

    listed = _run_compress(src, out, report, monkeypatch, "--prune")
    assert listed["prune"] == {"copies": ["01.ogg"],
                               "manifest_entries": ["01.wav"],
                               "deleted": False}
    # --dry-run par défaut : la copie orpheline est toujours là.
    assert (out / "01.ogg").exists()
    assert (out / "00.ogg").exists()

    done = _run_compress(src, out, report, monkeypatch,
                         "--prune", "--prune-delete")
    assert done["prune"]["deleted"] is True
    assert not (out / "01.ogg").exists()
    assert (out / "00.ogg").exists()          # la copie vivante reste
    assert (src / "00.wav").exists()          # aucun original touché
    with open(os.path.join(str(out), sc.MANIFEST_NAME), encoding="utf-8") as f:
        manifest = json.load(f)
    assert manifest == {"00.wav": "00.ogg"}

    again = _run_compress(src, out, report, monkeypatch, "--prune")
    assert again["prune"] == {"copies": [], "manifest_entries": [],
                              "deleted": False}


# ---------------------------------------------------------------------------
# Restes de plantage (.part), sous-commande prune et boutons du GUI
# ---------------------------------------------------------------------------

def test_compress_removes_leftover_part_files(tmp_path, monkeypatch):
    src = tmp_path / "Musique"
    out = tmp_path / "Musique_ogg"
    (src / "Sub").mkdir(parents=True)
    out.mkdir()
    _wav(src / "Sub" / "00.wav", seconds=0.4, rate=44100)
    # Restes d'un passage tué : à la racine et dans un sous-dossier.
    (out / "vieux.ogg.part").write_bytes(b"x" * 100)
    (out / "Sub").mkdir()
    (out / "Sub" / "autre.ogg.part").write_bytes(b"y" * 100)
    garde = out / "garde.ogg.part.txt"
    garde.write_bytes(b"z")

    _run_compress(src, out, tmp_path / "r.json", monkeypatch)
    assert list(out.rglob("*.part")) == []
    assert garde.exists()                 # seule l'extension .part est visée
    assert (out / "Sub" / "00.ogg").exists()


def test_prune_subcommand_lists_then_deletes(tmp_path, monkeypatch):
    src = tmp_path / "Musique"
    out = tmp_path / "Musique_ogg"
    src.mkdir()
    out.mkdir()
    for i in range(2):
        _wav(src / f"{i:02d}.wav", seconds=0.4, rate=44100)
    _run_compress(src, out, tmp_path / "r.json", monkeypatch)
    (src / "01.wav").unlink()

    report = tmp_path / "prune.json"
    monkeypatch.setattr(sys, "argv",
                        ["simplyconvert.py", "prune", str(src), "-o", str(out),
                         "--report", str(report)])
    sc.main()
    plan = json.loads(report.read_text(encoding="utf-8"))
    assert plan["command"] == "prune"
    assert plan["prune"] == {"copies": ["01.ogg"],
                             "manifest_entries": ["01.wav"],
                             "deleted": False}
    assert (out / "01.ogg").exists()      # simple liste : rien supprimé

    monkeypatch.setattr(sys, "argv",
                        ["simplyconvert.py", "prune", str(src), "-o", str(out),
                         "--report", str(report), "--delete"])
    sc.main()
    plan = json.loads(report.read_text(encoding="utf-8"))
    assert plan["prune"]["deleted"] is True
    assert not (out / "01.ogg").exists()
    assert (out / "00.ogg").exists()
    assert (src / "00.wav").exists()


def test_gui_prune_helpers_and_metadata_retry_args(tmp_path, monkeypatch):
    if gui is None:
        pytest.skip("tkinter indisponible")
    src = tmp_path / "Musique"
    out = tmp_path / "Musique_ogg"
    src.mkdir()
    out.mkdir()
    for i in range(2):
        _wav(src / f"{i:02d}.wav", seconds=0.4, rate=44100)
    _run_compress(src, out, tmp_path / "r.json", monkeypatch)
    (src / "01.wav").unlink()

    # Le balayage ne supprime rien : c'est ce que le bouton NETTOYER montre
    # avant de demander confirmation.
    plan, lines = gui.run_prune(str(src), str(out))
    assert plan["copies"] == ["01.ogg"]
    assert plan["deleted"] is False
    assert (out / "01.ogg").exists()
    assert any("copie orpheline" in line for line in lines)

    done, _ = gui.run_prune(str(src), str(out), delete=True)
    assert done["deleted"] is True
    assert not (out / "01.ogg").exists()

    assert "--delete" in gui.prune_command("s", "o", "r.json", delete=True)
    assert "--delete" not in gui.prune_command("s", "o", "r.json")
    assert gui.metadata_retry_args("r.json", []) == []
    assert gui.metadata_retry_args("r.json", [{"output": "x.ogg"}]) == \
        ["--retry-report", "r.json"]


# ---------------------------------------------------------------------------
# Identification : artistes exclus, pipeline d'empreintes, reprise forcée
# ---------------------------------------------------------------------------

def _identify(src, out, report, monkeypatch, *extra):
    monkeypatch.setattr(sys, "argv",
                        ["simplyconvert.py", "identify", str(src),
                         "-o", str(out), "--report", str(report), *extra])
    sc.main()
    with open(str(report), encoding="utf-8") as f:
        return json.load(f)


def _stub_identification(monkeypatch, called):
    monkeypatch.setattr(sc, "find_fpcalc", lambda: "fpcalc")
    monkeypatch.setattr(sc, "fingerprint",
                        lambda path, dur, fpcalc: called.append(path) or "FP")
    monkeypatch.setattr(sc, "acoustid_lookup", lambda fp, dur: {
        "status": "ok",
        "results": [{"score": 0.9, "recordings": [
            {"title": "Titre", "artists": [{"name": "Artiste"}],
             "duration": 1}]}]})
    monkeypatch.setattr(sc, "fetch_album_info",
                        lambda rec, **kw: (None, "", "", None, ""))


def test_artist_blocklist_skips_identification(tmp_path, monkeypatch):
    # La liste vit dans un fichier de configuration, pas dans le code.
    config = tmp_path / "skip_artists.txt"
    config.write_text("# disques parlés\n\nPierre Desproges  # comique\n",
                      encoding="utf-8")
    monkeypatch.setattr(sc, "skip_artists_paths", lambda: [str(config)])
    assert sc.load_skip_artists() == {"Pierre Desproges"}

    src = tmp_path / "Musique"
    out = tmp_path / "Musique_ogg"
    src.mkdir()
    out.mkdir()
    for i in range(2):
        _wav(src / f"{i:02d}.wav", seconds=0.4, rate=44100)
    _run_compress(src, out, tmp_path / "r.json", monkeypatch)

    copies = sorted(out.glob("*.ogg"))
    for path, artist in zip(copies, ["Pierre Desproges", "Autre Artiste"]):
        audio = sc.MutagenFile(str(path), easy=True)
        audio["artist"] = artist
        audio["title"] = "Titre"
        audio.save()

    called = []
    _stub_identification(monkeypatch, called)
    data = _identify(src, out, tmp_path / "id.json", monkeypatch)

    # Le disque parlé n'est même pas empreinté ; l'autre copie l'est.
    assert called == [str(copies[1])]
    assert data["summary"]["skipped_artists"] == 1
    assert data["summary"]["tagged"] == 1
    assert data["summary"]["unexpected"] == 0      # aucun bug signalé


def test_normalize_artist_and_extra_skip_list(tmp_path, monkeypatch):
    assert sc.normalize_artist("  Pierre Desproges ") == "pierre desproges"
    assert sc.normalize_artist("Jean-François") == "jean-francois"

    src = tmp_path / "Musique"
    out = tmp_path / "Musique_ogg"
    src.mkdir()
    out.mkdir()
    _wav(src / "00.wav", seconds=0.4, rate=44100)
    _run_compress(src, out, tmp_path / "r.json", monkeypatch)
    copy = sorted(out.glob("*.ogg"))[0]
    audio = sc.MutagenFile(str(copy), easy=True)
    audio["artist"] = "Gérard Depardieu"
    audio["title"] = "Titre"
    audio.save()

    assert sc.ignored_artist(str(copy), ("Pierre Desproges",)) == ""
    assert sc.ignored_artist(str(copy), ("Gerard Depardieu",)) == "Gérard Depardieu"
    # Aucun nom configuré : rien n'est exclu.
    assert sc.ignored_artist(str(copy)) == ""
    monkeypatch.setattr(sc, "skip_artists_paths", lambda: [])
    assert sc.load_skip_artists() == set()


def test_fingerprints_ahead_keeps_order_and_overlaps(monkeypatch):
    def slow(path, fpcalc):
        time.sleep(0.12)
        return (1, f"FP-{path}")

    monkeypatch.setattr(sc, "probe_and_fingerprint", slow)
    paths = [f"p{i}" for i in range(6)]
    started = time.monotonic()
    got = list(sc.fingerprints_ahead(paths, 3, "fpcalc"))
    elapsed = time.monotonic() - started

    assert [item[0] for item in got] == paths        # ordre des fichiers
    assert all(values == (1, f"FP-{path}") and error is None
               for path, values, error in got)
    assert elapsed < 0.55          # recouvrement réel (sériel : 0.72 s)


def test_fingerprints_ahead_reports_errors(monkeypatch):
    def boom(path, fpcalc):
        if path == "b":
            raise RuntimeError("fpcalc failed")
        return (1, "FP")

    monkeypatch.setattr(sc, "probe_and_fingerprint", boom)
    got = list(sc.fingerprints_ahead(["a", "b", "c"], 2, "fpcalc"))
    assert [item[0] for item in got] == ["a", "b", "c"]
    assert got[1][1] is None and "fpcalc failed" in str(got[1][2])


def test_retry_report_bypasses_pending_backoff(tmp_path, monkeypatch):
    src = tmp_path / "Musique"
    out = tmp_path / "Musique_ogg"
    src.mkdir()
    out.mkdir()
    _wav(src / "00.wav", seconds=0.4, rate=44100)
    _run_compress(src, out, tmp_path / "r.json", monkeypatch)
    copy = sorted(out.glob("*.ogg"))[0]

    entry = {"title": "Titre", "artist": "Artiste", "album": "", "year": "",
             "genre": "", "score": 0.9, "delta": 0, "group_id": "gid",
             "pending": ["album", "year", "genre"], "meta_attempts": 1}

    def arm_cache():
        cache = sc.LookupCache(os.path.join(str(out), sc.LOOKUP_CACHE_NAME))
        cache.put(str(copy), dict(entry, meta_next_try=int(time.time()) + 3600))
        cache.save()

    calls = []
    monkeypatch.setattr(sc, "fetch_group_extras",
                        lambda gid, **kw: calls.append(gid) or ("1990", "Rock"))
    monkeypatch.setattr(sc, "fetch_cover", lambda *a, **k: None)

    arm_cache()
    first = _identify(src, out, tmp_path / "a.json", monkeypatch)
    assert first["summary"]["cached"] == 1
    assert calls == []             # backoff d'une heure respecté

    arm_cache()
    retry = tmp_path / "retry.json"
    retry.write_text(json.dumps({"version": 1, "failures": [], "meta_pending": [
        {"output": "00.ogg", "fields": ["year", "genre"]}]}), encoding="utf-8")
    second = _identify(src, out, tmp_path / "b.json", monkeypatch,
                       "--retry-report", str(retry))
    assert calls == ["gid"]        # reprise explicite : backoff ignoré
    assert second["summary"]["meta_pending"] == 0     # année et genre obtenus
    audio = sc.MutagenFile(str(copy), easy=True)
    assert str(audio["date"][0]).startswith("1990")
    assert audio["genre"][0] == "Rock"


def test_embedded_cover_skips_the_download(tmp_path, monkeypatch):
    src = tmp_path / "Musique"
    out = tmp_path / "Musique_ogg"
    src.mkdir()
    out.mkdir()
    _wav(src / "00.wav", seconds=0.4, rate=44100)
    _run_compress(src, out, tmp_path / "r.json", monkeypatch)
    copy = sorted(out.glob("*.ogg"))[0]
    assert sc.has_embedded_cover(str(copy)) is False

    sc.set_cover(str(copy), b"\xff\xd8\xff\xe0fake-jpeg")
    assert sc.has_embedded_cover(str(copy)) is True

    monkeypatch.setattr(sc, "fetch_cover",
                        lambda *a, **k: pytest.fail("pochette téléchargée"))
    rec = {"releasegroups": [{"id": "gid", "title": "Alb",
                              "first-release-date": "1990"}]}
    album, year, genre, cover, gid = sc.fetch_album_info(
        rec, needs_year=False, needs_genre=False, need_cover=False)
    assert (album, year, genre, cover, gid) == ("Alb", "1990", "", None, "gid")


def test_lookup_cache_sweep_keeps_fresh_entries(tmp_path):
    """Régression : le sweep coupait mal la clé et vidait tout le cache."""
    out = tmp_path / "out"
    out.mkdir()
    copy = out / "00.ogg"
    copy.write_bytes(b"x" * 100)
    cache = sc.LookupCache(os.path.join(str(out), sc.LOOKUP_CACHE_NAME))
    cache.put(str(copy), {"title": "T", "group_id": "gid"})
    cache.save()

    reloaded = sc.LookupCache(os.path.join(str(out), sc.LOOKUP_CACHE_NAME))
    assert reloaded.sweep() == 0                  # entrée valide conservée
    assert reloaded.get(str(copy))["group_id"] == "gid"

    # Une copie disparue ou retaguée (nouvelle clé) est bien oubliée.
    cache = sc.LookupCache(os.path.join(str(out), sc.LOOKUP_CACHE_NAME))
    copy.write_bytes(b"x" * 200)
    assert cache.sweep() == 1
    os.remove(str(copy))
    assert cache.sweep() == 0


def test_artist_comes_from_the_original_when_the_copy_has_no_tag(tmp_path,
                                                                 monkeypatch,
                                                                 capsys):
    config = tmp_path / "skip_artists.txt"
    config.write_text("Pierre Desproges\n", encoding="utf-8")
    monkeypatch.setattr(sc, "skip_artists_paths", lambda: [str(config)])

    src = tmp_path / "Musique"
    out = tmp_path / "Musique_ogg"
    src.mkdir()
    out.mkdir()
    wav = _wav(src / "00.wav", seconds=0.4, rate=44100)
    flac = src / "00.flac"
    _ffmpeg("-i", wav, "-c:a", "flac", flac)
    os.remove(wav)
    original = sc.MutagenFile(str(flac), easy=True)
    original["artist"] = "Pierre Desproges"
    original["title"] = "Le Petit Chimiste"
    original.save()
    _run_compress(src, out, tmp_path / "r.json", monkeypatch)
    copy = sorted(out.glob("*.ogg"))[0]

    # La copie a bien hérité de l'artiste par recopie des balises…
    assert sc.file_artist_names(str(copy))[:1] == ["Pierre Desproges"]

    # … mais si elle n'en porte plus (taggage échoué, copie d'un vieux
    # passage), l'original via le manifeste décide quand même.
    audio = sc.MutagenFile(str(copy), easy=True)
    audio.pop("artist", None)
    audio.save()
    assert sc.file_artist_names(str(copy)) == []
    assert sc.ignored_artist(str(copy), {"Pierre Desproges"}) == ""
    assert sc.ignored_artist(str(copy), {"Pierre Desproges"},
                             str(flac)) == "Pierre Desproges"

    called = []
    _stub_identification(monkeypatch, called)
    monkeypatch.setattr(sys, "argv",
                        ["simplyconvert.py", "identify", str(src),
                         "-o", str(out), "--report",
                         str(tmp_path / "id.json")])
    sc.main()
    text = capsys.readouterr().out
    assert called == []                       # ni empreinte ni requête
    assert "1 copie(s) de « Pierre Desproges » ignorée(s)" in text


# ---------------------------------------------------------------------------
# Réponse tronquée : IncompleteRead est passager, jamais fatal
# ---------------------------------------------------------------------------

class _TruncatedHandler(BaseHTTPRequestHandler):
    """Annonce un corps plus gros qu'il n'en envoie (réponse coupée)."""

    truncate_times = 0
    calls = 0

    def do_GET(self):                # noqa: N802 - nom imposé par le module
        cls = type(self)
        cls.calls += 1
        if cls.calls <= cls.truncate_times:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "300000")
            self.end_headers()
            self.wfile.write(b'{"ok": ')
            self.wfile.flush()
            self.close_connection = True
            return
        body = json.dumps({"ok": True}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def truncated_server():
    import simplyconvert  # noqa: F401 - garde le module chargé pour le handler
    started = []

    def start(truncate_times=1):
        handler = type("Handler", (_TruncatedHandler,),
                       {"truncate_times": truncate_times, "calls": 0})
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        started.append(srv)
        return srv, handler

    yield start
    for srv in started:
        srv.shutdown()
        srv.server_close()


def test_truncated_response_is_retried(truncated_server, fast_retries):
    srv, handler = truncated_server(truncate_times=1)
    url = f"http://127.0.0.1:{srv.server_port}/ws/2/release-group/abc"
    assert sc.http_get_json(url) == {"ok": True}
    assert handler.calls == 2                 # coupé, puis complet
    assert sc.NET.retries == 1
    assert sc.BREAKER.opened == {}            # l'hôte reste utilisable


def test_truncated_response_ends_as_an_oserror(truncated_server, fast_retries):
    srv, handler = truncated_server(truncate_times=10 ** 6)
    url = f"http://127.0.0.1:{srv.server_port}/ws/2/release-group/abc"
    # CircuitOpen hérite d'OSError : acoustid_lookup et fetch_group_extras
    # l'attrapent, donc une copie ratée ne tue plus le passage.
    with pytest.raises(OSError) as err:
        sc.http_get_json(url)
    assert "tronquée" in str(err.value)
    assert handler.calls == sc.RETRY_ATTEMPTS


# ---------------------------------------------------------------------------
# Garde-fou par copie : une exception inattendue n'arrête plus le passage
# ---------------------------------------------------------------------------

def test_unexpected_exception_counts_one_failure(tmp_path, monkeypatch):
    src = tmp_path / "Musique"
    out = tmp_path / "Musique_ogg"
    src.mkdir()
    out.mkdir()
    for i in range(3):
        _wav(src / f"{i:02d}.wav", seconds=0.4, rate=44100)
    _run_compress(src, out, tmp_path / "r.json", monkeypatch)

    calls = []
    _stub_identification(monkeypatch, calls)
    lookups = {"n": 0}

    def lookup(fp, dur):
        lookups["n"] += 1
        if lookups["n"] == 1:          # première copie seulement
            raise ValueError("donnée inattendue")
        return {"status": "ok", "results": [{"score": 0.9, "recordings": [
            {"title": "Titre", "artists": [{"name": "Artiste"}],
             "duration": 1}]}]}

    monkeypatch.setattr(sc, "acoustid_lookup", lookup)
    data = _identify(src, out, tmp_path / "id.json", monkeypatch, "--jobs", "1")

    # La copie fautive compte un échec, les deux autres sont taguées et le
    # rapport est écrit : rien n'a interrompu le passage.
    assert lookups["n"] == 3
    assert data["summary"]["failed"] == 1
    assert data["summary"]["unexpected"] == 1
    # L'entrée de `failures` est marquée et nomme la copie fautive : le GUI
    # peut l'afficher sans relire le journal.
    assert data["failures"][0]["unexpected"] is True
    assert data["failures"][0]["output"].endswith(".ogg")
    assert data["summary"]["tagged"] == 2
    assert "ValueError" in data["failures"][0]["reason"]
    assert data["failures"][0]["stage"] == "identify"


# ---------------------------------------------------------------------------
# Annexes (scans, livrets) : recopiées seulement si elles ont changé
# ---------------------------------------------------------------------------

def test_annexe_files_are_recopied_only_when_stale(tmp_path, monkeypatch,
                                                   capsys):
    src = tmp_path / "Musique"
    out = tmp_path / "Musique_ogg"
    src.mkdir()
    out.mkdir()
    _wav(src / "00.wav", seconds=0.4, rate=44100)
    cover = src / "cover.jpg"
    cover.write_bytes(b"x" * 4000)
    (src / "notes.txt").write_text("livret", encoding="utf-8")
    report = tmp_path / "rapport.json"

    _run_compress(src, out, report, monkeypatch)
    assert (out / "cover.jpg").read_bytes() == b"x" * 4000
    assert (out / "notes.txt").read_text(encoding="utf-8") == "livret"
    text = capsys.readouterr().out
    # La phase est annoncée et ses fichiers partagent le compteur de progression
    # de l'encodage : elle ne ressemble plus à un gel muet.
    assert "1 fichier(s) audio à traiter" in text
    assert "2 fichier(s) annexe(s)" in text
    assert "[1/3] conversion" in text
    assert "[2/3] annexe : cover.jpg" in text
    assert "[3/3] annexe : notes.txt" in text

    stamp = (out / "cover.jpg").stat().st_mtime_ns
    _run_compress(src, out, report, monkeypatch)
    assert (out / "cover.jpg").stat().st_mtime_ns == stamp      # rien réécrit
    text = capsys.readouterr().out
    assert "2 annexe(s) déjà à jour" in text
    assert "annexe : cover.jpg" not in text

    cover.write_bytes(b"y" * 8000)                # source modifiée
    _run_compress(src, out, report, monkeypatch)
    text = capsys.readouterr().out
    assert (out / "cover.jpg").read_bytes() == b"y" * 8000
    assert "1 recopié(s), 1 déjà à jour" in text


def test_annexe_is_current_rules(tmp_path):
    src = tmp_path / "scan.jpg"
    src.write_bytes(b"abc")
    dst = tmp_path / "copie.jpg"
    assert sc.annexe_is_current(str(src), str(dst)) is False   # absente
    dst.write_bytes(b"abc")
    assert sc.annexe_is_current(str(src), str(dst)) is True
    dst.write_bytes(b"abcd")                                   # taille
    assert sc.annexe_is_current(str(src), str(dst)) is False
    dst.write_bytes(b"abc")
    os.utime(dst, (0, 0))                                      # plus ancienne
    assert sc.annexe_is_current(str(src), str(dst)) is False


# ---------------------------------------------------------------------------
# Copie complète pour nous : année/genre introuvables, ne pas la rejouer
# ---------------------------------------------------------------------------

def test_incomplete_copy_is_not_replayed_every_pass(tmp_path, monkeypatch,
                                                    capsys):
    src = tmp_path / "Musique"
    out = tmp_path / "Musique_ogg"
    src.mkdir()
    out.mkdir()
    _wav(src / "00.wav", seconds=0.4, rate=44100)
    _run_compress(src, out, tmp_path / "r.json", monkeypatch)

    called = []
    _stub_identification(monkeypatch, called)
    # Un groupe MusicBrainz qui n'a ni année ni genre pour ce disque.
    monkeypatch.setattr(sc, "fetch_album_info",
                        lambda rec, **kw: (None, "", "", None, "grp-1"))
    attempts = []
    monkeypatch.setattr(sc, "fetch_group_extras",
                        lambda *a, **k: (attempts.append(k), ("", ""))[1])
    covers = []
    monkeypatch.setattr(sc, "fetch_cover",
                        lambda gid, cache_dir="": covers.append(gid))

    first = _identify(src, out, tmp_path / "id.json", monkeypatch, "--jobs", "1")
    assert first["summary"]["tagged"] == 1
    assert first["summary"]["meta_pending"] == 1   # il manque année + genre
    capsys.readouterr()

    # 2e passage : la reprise est due, elle tente puis laisse la copie telle
    # quelle — sans réécrire les balises ni retélécharger la pochette.
    second = _identify(src, out, tmp_path / "id.json", monkeypatch, "--jobs", "1")
    text = capsys.readouterr().out
    assert attempts, "la tentative périodique doit avoir lieu"
    assert "année/genre introuvables : copie laissée telle quelle" in text
    assert covers == []                            # aucune pochette cherchée
    assert second["summary"]["tagged"] == 0
    assert second["summary"]["meta_pending"] == 1

    # 3e passage : le backoff court encore, la copie est ignorée sans aucune
    # ligne de traitement (ni empreinte, ni pochette, ni requête).
    monkeypatch.setattr(sc, "fetch_group_extras",
                        lambda *a, **k: pytest.fail("reprise non due"))
    third = _identify(src, out, tmp_path / "id.json", monkeypatch, "--jobs", "1")
    text = capsys.readouterr().out
    assert "1 copie(s) déjà taguée(s) mais sans année/genre" in text
    assert "[1/1]" not in text
    assert covers == []
    assert third["summary"]["meta_pending"] == 1    # toujours visible au rapport


def test_tagged_index_spares_tag_reads(tmp_path, monkeypatch):
    copy = tmp_path / "a.ogg"
    copy.write_bytes(b"x" * 10)
    index_path = tmp_path / "tagged.json"
    index = sc.TaggedIndex(str(index_path))
    assert index.state(str(copy)) is None        # rien de connu

    index.mark(str(copy), [], "Claude Nougaro")
    assert index.state(str(copy))["pending"] == []
    index.save()
    reloaded = sc.TaggedIndex(str(index_path))
    assert reloaded.state(str(copy))["artist"] == "Claude Nougaro"

    # Plus aucune lecture de balise n'est nécessaire pour ces deux filtres.
    monkeypatch.setattr(sc, "MutagenFile",
                        lambda *a, **k: pytest.fail("balises relues"))
    assert sc.needs_identification(str(copy), reloaded) is False
    assert sc.ignored_artist(str(copy), {"claude nougaro"},
                             known_artist="Claude Nougaro") \
        == "Claude Nougaro"
    assert sc.ignored_artist(str(copy), {"autre"},
                             known_artist="Claude Nougaro") == ""
    entry = {"title": "T", "artist": "A", "album": "",
             "year": "", "genre": ""}
    reloaded.mark(str(copy), ["year", "genre"], "A")
    assert sc.tags_match_entry(str(copy), entry, reloaded) is True

    # Copie réécrite : taille (ou date) différente, entrée périmée.
    copy.write_bytes(b"x" * 11)
    assert reloaded.state(str(copy)) is None


def test_second_identify_does_not_open_the_copies(tmp_path, monkeypatch,
                                                  capsys):
    src = tmp_path / "Musique"
    out = tmp_path / "Musique_ogg"
    src.mkdir()
    out.mkdir()
    for i in range(2):
        _wav(src / f"{i:02d}.wav", seconds=0.4, rate=44100)
    _run_compress(src, out, tmp_path / "r.json", monkeypatch)

    calls = []
    _stub_identification(monkeypatch, calls)
    # Album, année et genre fournis : les deux copies deviennent complètes.
    monkeypatch.setattr(sc, "fetch_album_info",
                        lambda rec, **kw: ("Album", "1999", "pop", None, ""))
    first = _identify(src, out, tmp_path / "id.json", monkeypatch, "--jobs", "1")
    assert first["summary"]["tagged"] == 2
    capsys.readouterr()

    real = sc.MutagenFile
    opened = []

    def counting(path, *args, **kwargs):
        opened.append(path)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(sc, "MutagenFile", counting)
    monkeypatch.setattr(sys, "argv",
                        ["simplyconvert.py", "identify", str(src),
                         "-o", str(out), "--report", str(tmp_path / "id2.json"),
                         "--jobs", "1"])
    sc.main()
    text = capsys.readouterr().out
    assert opened == []                  # plus une seule balise relue
    assert "reconnues par l'index, balises non relues" in text
    assert "Rien à identifier" in text


def test_index_fills_itself_from_copies_never_identified(tmp_path, monkeypatch,
                                                         capsys):
    """Le premier passage inscrit aussi les copies complètes d'origine.

    Elles n'écrivent jamais rien : sans ce marquage, l'index restait vide
    pour elles et chaque passage relisait leurs balises (constaté sur la
    bibliothèque réelle : 7 951 copies, aucune entrée d'index).
    """
    src = tmp_path / "Musique"
    out = tmp_path / "Musique_ogg"
    src.mkdir()
    out.mkdir()
    for i in range(2):
        _wav(src / f"{i:02d}.wav", seconds=0.4, rate=44100)
    _run_compress(src, out, tmp_path / "r.json", monkeypatch)

    # Copies complètes avant tout passage d'identification.
    for path in sorted(out.glob("*.ogg")):
        audio = sc.MutagenFile(str(path), easy=True)
        sc.write_fields(audio, {"title": "Titre", "artist": "Artiste",
                                "album": "Album", "date": "1999",
                                "genre": "pop"})
        audio.save()
    capsys.readouterr()

    monkeypatch.setattr(sc, "find_fpcalc",
                        lambda: pytest.fail("fpcalc demandé sans rien à faire"))
    monkeypatch.setattr(sys, "argv",
                        ["simplyconvert.py", "identify", str(src),
                         "-o", str(out)])
    sc.main()
    assert "Rien à identifier" in capsys.readouterr().out

    index = sc.TaggedIndex(os.path.join(str(out), sc.TAGGED_INDEX_NAME))
    assert len(index.data) == 2
    assert all(not entry["pending"] for entry in index.data.values())

    real = sc.MutagenFile
    opened = []

    def counting(path, *args, **kwargs):
        opened.append(path)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(sc, "MutagenFile", counting)
    sc.main()
    text = capsys.readouterr().out
    assert opened == []                  # index rempli : rien à relire
    assert "2 reconnues par l'index, balises non relues" in text


def test_delta_text_rounds_and_hides_unknown():
    assert sc.delta_text(1.3600000000000136) == "1.4 s"
    assert sc.delta_text(0) == "0.0 s"
    assert sc.delta_text(10 ** 9) == "?"          # durée inconnue
    assert sc.delta_text(None) == "?"
    assert sc.delta_text("12") == "12.0 s"
