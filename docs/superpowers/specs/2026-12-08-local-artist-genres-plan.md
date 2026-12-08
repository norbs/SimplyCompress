# Plan — genres manquants (A puis B)

Réf. : `2026-12-08-local-artist-genres-design.md` (approuvé). Un seul fichier de production :
`simplyconvert.py`, plus `tests/test_units.py` et `README.md`. Aucun original touché, aucune écriture
hors du dossier de sortie, pas de commit.

## 1. Outils partagés (`simplyconvert.py`)

- [ ] Constantes : `ARTIST_GENRE_CACHE_NAME`, `ARTIST_GENRE_TTL_DAYS = 90`,
      `LOCAL_GENRE_MIN_SOURCES = 2`, `LOCAL_GENRE_MAJORITY = 0.6`.
- [ ] `fold(text)` : extraction du bloc inline de `normalize_artist()` (qui l'appelle).
- [ ] `majority_genre(votes, minimum, share)` : genre majoritaire ou `""` (seuil + sources minimum).
- [ ] `local_genre_plan(paths, entries)` : vote par release-group puis par artiste, album prioritaire ;
      ignore les placeholders ; n'invente jamais d'entrée.
- [ ] `pick_dominant_genre(genres, tags)` : `pick_android_genre` + exigence de 60 % des votes.
- [ ] `ArtistGenreCache(RgCache)` : clé = nom plié, `{genre, mbid, at}`, purge 90 jours, fusion.
- [ ] `find_artist_mbid(name)` : recherche MusicBrainz, nom identique après `fold()` seulement.
- [ ] `artist_genre(artist, cache, mbid="")` : cache d'abord, sinon requête `artist/<mbid>?inc=genres+tags`,
      réponse vide mémorisée, panne réseau jamais mémorisée.

## 2. MusicBrainz

- [ ] `fetch_group_extras` renvoie `(année, genre, artiste_id)` ; `inc=genres+tags+artist-credits`
      (aucune requête de plus).
- [ ] `fetch_album_info` renvoie 6 valeurs (album, année, genre, pochette, groupe, artiste_id).

## 3. `identify`

- [ ] Pré-passe A après chargement/purge du cache et construction de `pending` : candidates =
      `pending: genre` + entrée de cache valide ; écriture, `lookup_cache.put` (nouvelle clé),
      `tagged.mark`, retrait de `pending`, `lookup_cache.save()` ; rien écrit en `--dry-run`.
- [ ] B dans le chemin neuf : si le genre manque après source + release-group, `artist_genre`.
- [ ] B dans le chemin cache : hors de la condition `group_id`, sans attendre le backoff tant que
      l'artiste n'a aucune entrée de cache.
- [ ] `LookupCache.records()` : table chemin → résultat, sans relire un fichier.
- [ ] Compteurs `genre_from_library`, `genre_from_artist`, `artist_genres_skipped` ; `summary` + rapport ;
      `artist_cache.save()` en fin de passage.

## 4. Tests (`tests/test_units.py`)

- [ ] Mettre à jour `_stub_identification` et le stub de `fetch_album_info` (6 valeurs).
- [ ] `local_genre_plan` : album prioritaire, 60 % + 2 sources, placeholders et copie inconnue ignorés.
- [ ] `pick_dominant_genre` : dominant accepté, éclectique refusé.
- [ ] `artist_genre` : une requête par artiste, réponse vide mémorisée, panne non mémorisée.
- [ ] Intégration : deux copies, cache + index à la main, `identify` remplit le genre depuis la
      bibliothèque **sans empreinte ni réseau**.

## 5. README

- [ ] Section « Genres manquants : la bibliothèque d'abord, MusicBrainz ensuite » + une ligne dans
      « Réseau, reprise et métadonnées ».

## 6. Vérification

- [ ] `python3 -m pytest -q tests/test_units.py` (99 + nouveaux).
- [ ] `python3 tests/run_ci.py`.
