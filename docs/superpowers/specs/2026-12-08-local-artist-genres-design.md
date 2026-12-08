# Genres manquants : propagation locale puis genre d'artiste MusicBrainz

Date : 2026-12-08 — projet SimplyConvert (`simplyconvert.py`, `simplyconvert_gui.py`).

## Contexte et pourquoi

Mesuré sur la bibliothèque réelle (index `.simplyconvert_tagged.json` v2 + `.simplyconvert_lookup_cache.json`) :

| état | copies |
|---|---|
| complètes | 7 746 |
| **sans genre** (MusicBrainz n'a rien pour ce release-group) | **1 124** (283 artistes, 541 release-groups) |
| sans année | 83 |
| sans correspondance AcoustID | 43 |

MusicBrainz a déjà été interrogé pour ces 1 124 copies (`release-group/…?inc=genres+tags`) et n'a rien
rendu. Elles sont écartées proprement à chaque passage — 0,5 s, trois lignes de journal — et le
resteront indéfiniment. Le but : leur donner **un** genre plausible, sans recalculer d'empreinte ni
refaire de requête AcoustID.

Deux constats mesurés orientent la solution :

- **642 copies (57 %) appartiennent à un artiste qui a déjà un genre ailleurs dans la bibliothèque**
  (69 artistes) et **160 copies** ont une autre copie du même release-group déjà taguée (32 albums) :
  l'information est déjà sur le disque, sans réseau.
- **482 copies (214 artistes)** n'ont aucune source locale. Pour celles-là seulement, un genre
  d'**artiste** MusicBrainz (`artist/<mbid>?inc=genres+tags`) est la seule réponse gratuite possible.
- Piège mesuré : **50 artistes portent plusieurs genres** dans la bibliothèque (compilations, invités) —
  il faut une règle de majorité, pas un premier-venu.

## Objectifs

- **A — propagation locale** : quand le genre manque, reprendre celui d'une autre copie du **même
  release-group**, sinon celui de l'**artiste** dans la bibliothèque (majorité stricte). Aucune requête.
- **B — genre d'artiste MusicBrainz** : pour ce qui reste, demander les genres de l'**artiste**
  (`artist/<mbid>?inc=genres+tags`), une fois par artiste, et les écrire.
- Mettre à jour le cache d'identification et l'index : la copie quitte `meta_pending` (plus de
  « année/genre introuvables » à chaque passage).
- Rien de payé deux fois : une réponse vide (artiste sans genre) est mémorisée avec une péremption.

## Non-objectifs

- Pas de Last.fm ni de seconde source externe (clé, mapping de tags, couche réseau supplémentaire) :
  écarté avec l'utilisateur au profit de A+B.
- Pas de traduction ni de normalisation de vocabulaire : on recopie le genre tel qu'il est déjà écrit
  dans la bibliothèque ou tel que MusicBrainz le donne.
- Pas de retouche du genre des copies qui en ont déjà un (même grossier) ; pas de fichier réécrit sans
  gain.
- Pas de bouton GUI nouveau, pas de commande nouvelle : tout se passe dans `identify`.

## Anti-objectifs (échec même si ça « marche »)

- Réécrire en masse des copies pour un genre inventé (hasard d'une compilation).
- Interroger MusicBrainz alors que la bibliothèque ou le release-group savait déjà.
- Repayer la même requête d'artiste à chaque passage pour un artiste qui n'a rien.
- Ralentir un passage de plusieurs heures, ou faire échouer une copie parce que l'artiste est introuvable.
- Faire tourner A sur les 8 000 copies : il ne doit ouvrir que celles qui gagnent un genre, et ne doit
  pas les laisser repartir dans la boucle réseau.

## Contraintes

- A lit le **cache d'identification** (`.simplyconvert_lookup_cache.json`), seule source bon marché :
  artiste, album, `group_id`, genre y sont déjà. Lire les balises des 8 000 copies coûterait les ~7 min
  que l'index existe pour éviter.
- Le cache est purgé au démarrage (`sweep()`) et ses clés valent chemin + taille + mtime. Écrire un
  genre à une copie change sa clé : l'entrée est **réécrite** (`put`) dans le même geste, comme le fait
  déjà le chemin d'écriture des balises.
- B passe par la seule porte réseau existante (`http_get_json` → `_request` : reprise 429/5xx,
  disjoncteur par hôte, cadence 1,1 s). Aucune dépendance nouvelle.
- `TAGGED_INDEX_VERSION` **inchangé** : la règle « qu'est-ce qu'une copie complète » ne bouge pas.
  A et B remplissent `pending`, elles ne redéfinissent pas « complète ».
- Les originaux ne sont jamais touchés : seules les copies du dossier de sortie sont lues/écrites.

## Approches

1. **Propagation seule (A).** 0 requête, ~642 copies remplies. Laisse 482 copies vides pour toujours :
   le problème n'est qu'aux trois quarts réglé.
2. **Genre d'artiste MusicBrainz seul (B).** 283 requêtes maximum (~5 min), une par artiste, mais
   interroge le réseau pour 69 artistes dont la bibliothèque connaît déjà le genre, et donne un genre
   d'artiste là où une autre copie du **même album** aurait été plus juste.
3. **A puis B (choix).** A d'abord (gratuit, exact au niveau de l'album quand c'est possible), B pour le
   reste. Coût réseau total : ~214 requêtes d'artiste au lieu de 283, et aucune pour les 642 copies que
   la bibliothèque savait déjà remplir.

Écartées : lire les balises de toutes les copies pour bâtir la table artiste→genre (exact, mais ~7 min
par passage, exactement ce que l'index évite) ; Last.fm (clé, tags bruités, couche réseau de plus) —
écarté avec l'utilisateur.

## Décisions prises avec l'utilisateur

- Faire **A et B**, sans source externe.
- Périmètre : remplir les genres **manquants**, pas enrichir les existants.

## Décisions laissées au builder (mes appels, corrigeables)

### A — propagation locale

- **Ordre de priorité** : genre du **release-group** (autre copie du même album) > genre **majoritaire
  de l'artiste** > rien.
- **Majorité** : genre le plus fréquent de l'artiste, retenu s'il représente **au moins 60 %** des
  copies de cet artiste qui ont un genre. En dessous, la copie reste vide : mieux vaut pas de genre
  qu'un genre faux. **Au moins deux copies sources** sont exigées (une seule copie ne fait pas une
  majorité ; B prendra le relais pour l'artiste).
- **Placement** : dans `identify`, **après** le chargement et la purge du cache (`lookup_cache.save()`,
  ≈ l.2709) et **après** la construction de la liste `pending` ; pas avant, sinon le cache n'est pas
  chargé et le pré-passe ne tourne jamais quand la bibliothèque est déjà complète.
- **Périmètre** : copies que l'index marque `pending: genre`, entrée d'index encore valable
  (`tagged.state()`) **et** entrée de cache valide. Aucune entrée de cache inventée : sans titre/album/
  année/`score`, une entrée fabriquée ferait mentir `missing_fields` et `tags_match_entry`.
- **Après A** : retirer de `pending` les copies remplies (sinon elles repartent dans la boucle réseau et
  se font rouvrir pour rien), re-journaliser le compte des candidates, puis
  `lookup_cache.put(path, entry)` avec le genre ajouté et `tagged.mark(path, missing_fields(entry),
  artiste)` — sans écraser un artiste déjà connu par du vide.
- **`--dry-run`** : A compte les copies qu'il remplirait mais **n'écrit rien**.
- **Hygiène** : les tables artiste→genre et groupe→genre ignorent les placeholders (« Inconnu »,
  « unknown ») que d'anciennes entrées de cache peuvent porter ; comparaison d'artistes via `fold()`
  (extraction du bloc inline de `ignored_artist()`, le nom n'existe pas encore dans le code).
- **Pochettes** : A n'en télécharge aucune (le genre ne change pas d'album).
- **Compteur** : `summary.genre_from_library`.

### B — genre d'artiste MusicBrainz

- **Identifiant d'artiste** : ajouter `artist-credits` à la requête de release-group déjà faite
  (`inc=genres+tags+artist-credits`) plutôt que de chercher l'artiste par son nom : la réponse est
  autoritaire et ne coûte aucune requête de plus. Cela **change la signature** de
  `fetch_group_extras` (elle renvoie aussi l'`mbid` d'artiste) et ses deux appelants (`fetch_album_info`,
  chemin cache). Repli quand le release-group est inconnu : `artist/?query=artist:"NOM"&fmt=json&limit=1`,
  retenu seulement si le nom correspond exactement après `fold()`.
- **Requête de genre** : `artist/<mbid>?fmt=json&inc=genres+tags`, genre choisi par `pick_android_genre`
  comme pour un release-group (genres votés d'abord, tags folksonomiques ensuite), en exigeant que le
  premier genre représente **≥ 60 %** des votes cumulés ; sinon vide (artiste éclectique : pas de
  genre faux).
- **Une fois par artiste** : cache mémoire par `mbid` pour le passage, et cache disque
  `.simplyconvert_artist_genres.json` (`{"version": 1, "entries": {mbid: {"genre": "", "at": …}}}`,
  écriture atomique, fusion entre exécutions, purge à 90 jours). **Une réponse vide est mémorisée**
  (`"genre": ""`) : sans cela l'artiste sans genre serait redemandé à chaque passage — exactement le
  coût que `no_match` et `meta_pending` viennent de supprimer. Un 404 « artiste inconnu » est mémorisé
  vide de la même façon.
- **Backoff** : B ne subit pas `meta_retry_due` **tant que le cache d'artiste n'a aucune entrée** pour
  cet artiste (une tentative par artiste, puis mémoire 90 jours). Sinon les 482 copies restantes
  attendraient 1 h → 6 h ou un clic sur « RÉESSAYER LES MÉTADONNÉES » pour rien : le pré-passe A vient
  de les rendre candidates maintenant.
- **Placement** : quand le genre est encore vide après A, après les extras MusicBrainz et la source, et
  **hors** de la condition `if group_id and missing and due` du chemin cache — B ne dépend que de
  l'artiste et du titre, une copie sans release-group doit y accéder.
- **Échec réseau** : un 503/timeout ne coûte que le genre (comme `fetch_group_extras`) ; la copie est
  taguée quand même et reste `pending: genre`, sans entrée de cache d'artiste (elle sera retentée).
- **Compteurs** : `summary.genre_from_artist` et `summary.artist_genres_skipped` ; `failed` inchangé —
  un genre est un bonus, pas une condition de succès.

### Commun

- **Fonctions** : `local_genre_plan(paths, tagged, lookup_cache)` (pur, testable sans réseau ni fichier
  audio), `artist_genre(mbid, cache)` (réseau isolé, stubable), `ArtistGenreCache` (le petit JSON
  ci-dessus), `fold()`. L'écriture reste le chemin existant (`desired`, `write_fields`, `drop_field` du
  placeholder).
- **Tests** : A — groupe prioritaire sur l'artiste, majorité 60 %, deux sources minimum, artiste ambigu
  laissé vide, aucune entrée valable → rien, aucun appel réseau ; B — un appel par artiste puis mémoire,
  réponse vide mémorisée et non redemandée, `artist-credits` réutilisé, repli par nom seulement si
  exact, genre non dominant → vide, échec réseau → copie conservée `pending` ; non-régression : copie
  déjà pourvue jamais interrogée, cache réécrit après écriture, `pending` vidé après A.
- **README** : section « Genres manquants : la bibliothèque d'abord, MusicBrainz ensuite » (deux règles,
  compteurs, péremption 90 jours, coût attendu).

## Ce qui reste au builder

- Libellés exacts des lignes de journal et ordre des compteurs dans le résumé.
- Découpage exact de `fold()` (extraction du bloc de `ignored_artist()`).
- Comportement du pré-passe A quand `--retry-report` restreint la liste des candidates.
- Sort de `.simplyconvert_artist_genres.json` dans `prune` (rien à supprimer : cache auto-purgé).
