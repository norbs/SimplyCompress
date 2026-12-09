# SimplyConvert — PC companion of SimplyPlay

[![CI](https://github.com/norbs/SimplyCompress/actions/workflows/ci.yml/badge.svg)](https://github.com/norbs/SimplyCompress/actions/workflows/ci.yml)

Applies the same compression (Ogg/Opus with ReplayGain) and online
identification (AcoustID/MusicBrainz) engines as the Android app to a PC
music folder. **Originals are never touched**, except by the explicit
`tag-sources` action (button **TAGGUER LES ORIGINAUX**) and the
`rename-files` one (button **RENOMMER LES FICHIERS**), both with
confirmation; results land in a separate output tree.

## Install

| OS | Steps |
|---|---|
| **Linux** | `sudo apt install ffmpeg python3-numpy python3-mutagen libchromaprint-tools` |
| **macOS** | `brew install ffmpeg chromaprint` then `pip3 install numpy mutagen` |
| **Windows** | Install [Python](https://python.org) (check "Add to PATH"), then `choco install ffmpeg chromaprint` (or put `fpcalc.exe` next to the script), then `pip install numpy mutagen` |

## GUI (recommended)

```bash
python3 simplyconvert_gui.py      # Linux / macOS
python simplyconvert_gui.py       # Windows
```

or launch `run_gui.sh` (Linux/macOS) / `run_gui.bat` (Windows).

Sous Linux, `run_gui.sh` rend la main immédiatement : l'application part dans
une unité systemd transitoire (`systemd-run --user`), donc la fermeture du
terminal — y compris celui que le gestionnaire de fichiers ouvre quand on
double-clique le script — ne l'arrête pas. Sorties et erreurs vont alors dans
`journalctl --user --grep SimplyConvert`. Sans systemd, le script relance au
premier plan.

One window: source folder, output folder, mode, bitrate, cores, auto-volume,
dry-run — and an **APPLIQUER** button with a live log, a progress bar and an
**ANNULER** button. Pendant un traitement : compteur, rythme (s/piste) et
temps restant estimé, dernier fichier terminé, erreurs colorées dans le
journal. Après : **OUVRIR LE DOSSIER** pour la sortie, et **RÉESSAYER LES
ÉCHECS** qui ne relance que les fichiers ratés (via le rapport du moteur) ; le
panneau d'échecs précise combien d'entre eux sont des erreurs **inattendues**
(`unexpected` du rapport), donc un bug ou un fichier exotique plutôt qu'une
panne réseau passagère, et nomme les copies fautives (trois au plus) ; le
bouton les relance comme les autres.
- **PAUSE / REPRENDRE** suspend le moteur et ses `ffmpeg` (groupe de
  processus, POSIX) ; l'annulation réveille le processus avant de l'arrêter.
  Sous Windows, la pause n'est pas disponible et le dit dans le journal.
- **RÉESSAYER LES MÉTADONNÉES** ne rejoue que les copies dont l'année ou le
  genre manque encore (`meta_pending` du rapport). Il passe par `identify` :
  aucune conversion ni empreinte refaite, juste les requêtes en suspens.
- **VIDER LE CACHE** supprime le cache d'identification du dossier de sortie
  (empreintes/requêtes et pochettes) après confirmation ; ni les originaux ni
  les copies ne sont touchés.
- **NETTOYER** liste les copies de sortie dont la source a disparu et les
  entrées de manifeste orphelines, affiche la liste dans le journal puis, après
  confirmation, les supprime (`prune` / `--delete`). Annuler ne supprime rien ;
  les originaux ne sont jamais touchés.
- **TAGGUER MANUELLEMENT** ouvre ce que MusicBrainz n'a pas su compléter : les
  artistes dont des copies n'ont pas de genre (avec la liste des genres déjà
  présents dans la bibliothèque, modifiable — un genre nouveau s'écrit à la
  main) et les copies sans année, avec leur chemin complet, triées. Les listes
  viennent du cache d'identification **et** de l'index des copies déjà
  vérifiées : une copie dont l'entrée de cache a été purgée reste proposée (ni
  fichier relu, ni oubli). Chaque
  application écrit la balise sur les copies concernées, met à jour le cache
  d'identification et l'index, et l'année saisie reste dans le champ comme
  défaut des saisies suivantes. Seules les copies sont modifiées.
- **TAGGUER LES ORIGINAUX** complète les originaux avec les balises que leurs
  copies portent en plus (`tag-sources`). C'est la seule action qui écrit dans
  la bibliothèque source, donc elle demande confirmation : seuls les champs
  vides sont remplis, une pochette n'est ajoutée que si l'original n'en a pas,
  et les dates ne changent pas (rien à reconvertir). Le journal
  `.simplyconvert_source_tags.json` permet de revenir en arrière ; en mode
  simulation, le bouton ne fait que lister les fichiers à compléter.
- **RENOMMER LES FICHIERS** ouvre le gabarit de `rename-files` dans un champ
  modifiable (`{track:02d}-{artist}-{title}` au départ, champs `track`,
  `disc`, `artist`, `title`, `album`, `year`), le mémorise dans `gui.json`,
  puis demande confirmation : les originaux **et** leurs copies prennent le
  même nom, un champ inconnu est refusé avant le lancement, et un artiste ou
  un titre manquant laisse le fichier tel quel. Aucun morceau n'est supprimé
  ni reconverti ; en mode simulation, le bouton ne fait que lister le plan.
- Le journal est borné à 15 000 lignes, avec un menu (clic droit) pour le
  copier ou l'enregistrer ; une ligne `⏳ fichier · 12 s` indique en permanence
  le fichier en cours, sans ajouter de lignes au journal pendant un long
  encodage.

Fermer la fenêtre pendant un traitement demande confirmation. Les réglages
(dossiers, mode, débit, cœurs, options) sont
mémorisés dans `gui.json`, à côté du script (fichier local, ignoré par git ; si
ce dossier n'est pas inscriptible, dans `~/.music_compress/gui.json`), et
rechargés au lancement — sauf si le dossier source mémorisé n'existe plus :
l'interface repart alors des défauts (`~/Musique` → `~/Musique_ogg`, cœurs − 1).

## Command line

```bash
python3 simplyconvert.py compressidentify ~/Musique -o ~/Musique_Ogg
```

- `compress` — convert to Ogg/Opus (lossless always; lossy only if smaller —
  when the result is bigger, the original is copied as-is to the output tree)
- default target: **128 kbps, constrained VBR** (`--bitrate 128|160|180|256`).
  Measured on dense and dynamic music, `-vbr on` writes 146–160 kbps when asked
  for 128 (+14–25 %) for only +0.4–0.7 dB; constrained VBR lands at 129.6 kbps
  with quality on par with CBR, so it is what the tool uses.
- `identify` — fingerprint + tag artist/title/album/date/cover on the
  **copies** (converted files and copied originals)
- `prune` — liste les copies de sortie dont la source a disparu et les entrées
  de manifeste orphelines ; `--delete` les supprime. Sans `--delete`, rien
  n'est modifié. Seul le dossier de sortie est touché, jamais les originaux.
- `repair` — remet sur chaque copie l'artiste, le titre et l'album de son
  **original** quand AcoustID avait accroché une reprise (même empreinte,
  même durée) : `Adele/21/Rolling in the Deep` était devenu « JAMIE — SBS K팝
  스타 Special No.2 ». Ne corrige que les cas où l'artiste de l'original est
  corroboré par le chemin (voir ci-dessous) : une compilation n'est jamais
  réécrite. Un champ que l'original n'a pas (titre d'une reprise, album)
  est retiré plutôt que conservé. Oublie aussi l'entrée de cache et d'index de
  la copie, pour qu'un `identify` la reprenne avec le garde-fou. `--dry-run`
  liste les copies douteuses sans rien écrire ; sinon seules les copies sont
  modifiées.
- `tag-sources` — recopie sur les **originaux** les balises que leur copie
  porte en plus (artiste, album, année, genre, piste, isrc, label…), et la
  pochette de la copie quand l'original n'en a pas. Une valeur déjà présente
  n'est jamais remplacée (`--overwrite` le fait exprès) ; le genre placeholder
  et ReplayGain ne sont jamais écrits. Chaque fichier passe par une copie
  temporaire contrôlée puis `os.replace`, et sa date d'origine est rendue :
  `--only-newer` ne reconvertit donc rien. Journal
  `.simplyconvert_source_tags.json` (reprise, et `--revert` remet les balises
  d'avant) ; `--dry-run` liste, `--limit N` s'arrête après N couples.
- `rename-files` — renomme chaque original et sa copie sur le même modèle
  (`{track:02d}-{artist}-{title}` ; `--pattern` pour changer). Les noms
  viennent des balises de la copie ; un artiste ou un titre manquant laisse le
  fichier tel quel, et deux homonymes prennent ` (2)`. Les `.lrc` suivent, et
  la ligne `FILE` des `.cue` est réécrite. Manifeste, caches et `tags.csv`
  suivent dans le même passage (taille et date inchangées : rien n'est
  réidentifié). Le nom est utilisable partout : `<`, `>`, `:`, `"`, `/`, `\`,
  `|`, `?`, `*` et les sauts de ligne deviennent `_`, un point ou une espace
  de fin tombe, les noms refusés par Windows (`CON`, `NUL`, `COM1`…) reçoivent
  un `_`, et un nom que le système refuse quand même laisse le fichier sous son
  nom d'origine (aucun `.rvtmp` oublié). Le plan est écrit avant le premier
  `rename` : `--dry-run` le liste dans `rename_plan.tsv`. Chaque fichier
  renommé s'affiche avec son numéro (`[12/8996] renommage : ancien → nouveau`),
  donc la barre de progression suit. Un arrêt se reprend en relançant : les
  renommages en attente sont terminés, le manifeste et les caches passent aux
  noms déjà pris, puis le reste est renommé. Sans cette remise à jour, les
  couples déjà renommés sortiraient du manifeste (entrées mortes). Un cache
  ne garde pas l'ancienne clé en plus de la nouvelle, et le journal de reprise
  est effacé quand tout le plan est terminé.
- `compressidentify` — both in one pass
- `--jobs N` — encode N fichiers en parallèle (défaut : cœurs − 1, un cœur
  laissé libre à la machine).
- un seul passage à la fois par dossier de sortie : `<sortie>/.simplyconvert.lock`
  porte le PID et disparaît à la fin. Un second lancement (GUI laissée ouverte,
  commande dans un terminal) s'arrête avec un message au lieu de réécrire par
  dessus le manifeste, `tags.csv` ou le journal de renommage. Un verrou laissé
  par un processus mort est repris ; `--dry-run` et `prune` sans `--delete` ne
  prennent pas le verrou.
- un même morceau présent en plusieurs formats dans un dossier (« Titre.flac »
  + « Titre.mp3 ») n'est converti qu'une fois, depuis la source la plus
  fidèle (FLAC > ALAC > WAV > débit le plus élevé) ; les autres sont sautées
  et comptées dans le résumé, jamais supprimées.
- les analyses ReplayGain et les identifications sont mises en cache dans le
  dossier de sortie (`.simplyconvert_rg_cache.json`,
  `.simplyconvert_lookup_cache.json`, plus `.simplyconvert_covers/` pour les
  pochettes) : relancer ne rejoue ni l'analyse, ni les requêtes
  AcoustID/MusicBrainz, ni les téléchargements d'image déjà faits. Caches
  versionnés, fusionnés entre exécutions simultanées ; un fichier illisible
  est conservé en `.bad` au lieu d'être vidé en silence, et les identifications
  de plus de 30 jours sont oubliées.
- `tags.csv` — tableau de contrôle dans le dossier de sortie : une ligne par
  copie et toutes ses balises : chemin, artiste, albumartiste, titre,
  album, piste, pistes_totales, disque, disques_totaux, année, genre,
  compositeur, commentaire, paroles, bpm, isrc, label, catalognumero,
  codebarre, copyright, les quatre gains ReplayGain, `pending` (champs
  encore manquants) et `autres` (toute balise sans colonne, en `clé=valeur`
  séparés par ` | ` ; les images de pochette ne sont pas écrites, ce sont des
  octets), séparateur `;`, BOM UTF-8 pour Excel et LibreOffice. Réécrit en
  entier après chaque passage qui change une copie (compression, nettoyage,
  identification, `repair`, taggage à la main). Les valeurs viennent du cache, de
  l'index et du fichier (numéro de piste compris) ; un fichier n'est relu que s'il est nouveau dans le tableau
  (ou réécrit par `repair`), sinon il garde ses valeurs : 6 500 relectures
  coûteraient ~5 min à chaque passage.
- `--only-newer` — relance incrémentale : ne traite que les sources plus
  récentes que leur copie. Un simple `stat` par fichier remplace la sonde
  ffprobe et l'analyse ReplayGain, donc une relance sur une grosse
  bibliothèque est quasi instantanée (0,17 s pour 3 pistes contre 4,7 s).
  Sans ce drapeau, une copie devenue plus ancienne que sa source est
  désormais **reconvertie** au lieu d'être sautée comme « destination
  présente ».
- une sortie déjà présente n'est **pas** crue sur parole : une copie vide,
  tronquée ou d'une autre durée est refaite (sinon une piste manquante
  passerait pour convertie à chaque reprise).
- les copies reconnues par le garde-fou « destination déjà présente » sont
  adoptées dans le manifeste (`.simplyplay_manifest.json`), comme les doublons
  de format écartés : sans cela elles revenaient, sondées et journalisées, à
  chaque exécution. Le manifeste est réécrit **pendant** le passage (toutes les
  200 copies ou toutes les 60 s, écriture atomique `tmp` + `rename`, plus une
  écriture finale) : un Ctrl-C, un Stop ou un plantage ne perd plus les
  conversions déjà faites. Les `*.part` laissés par un arrêt brutal sont
  supprimés au démarrage du passage suivant (le compteur est journalisé).
- garde-fous avant le premier fichier : une sortie égale à la source, ou à
  l'intérieur d'elle (et l'inverse), est refusée ; l'espace disque nécessaire
  est estimé et comparé au libre avant de démarrer.
- `--report FICHIER` — rapport JSON de fin (résumé, espace gagné, doublons
  sautés, liste des échecs avec leur raison). Le compteur `failed` compte tous
  les échecs ; `unexpected`, à côté, ne compte que les exceptions inattendues
  de l'identification, et chaque entrée correspondante de `failures` porte
  `unexpected: true` avec la copie fautive dans `output`. Par défaut :
  `<sortie>/.simplyconvert_report.json`.
- `--retry-report FICHIER` — ne retraite que ce que le rapport précédent
  laisse en suspens, au lieu de toute la bibliothèque : les échecs (y compris
  les erreurs inattendues), et les copies aux métadonnées incomplètes
  (`meta_pending`, année/genre manquants),
  retrouvées via le manifeste. `compressidentify --retry-report` redemande
  ainsi le seul tag manquant sans réencoder ni re-sonder le reste. Une reprise
  explicite **ignore le backoff** d'une heure : sans cela le bouton
  « réessayer » ne ferait rien tant que l'heure n'est pas écoulée.
- `identify --jobs N` — identification en **pipeline** : les empreintes
  `fpcalc` des copies suivantes sont calculées d'avance (2 × N en avance,
  défaut `min(4, cœurs)`) pendant que le fil principal interroge AcoustID et
  MusicBrainz. Les requêtes restent une à une (la cadence MusicBrainz est une
  limite), donc aucune rafale et le journal reste dans l'ordre des fichiers.
- `identify --skip-artist NOM` — ne jamais identifier cet artiste (répétable,
  sans toucher au fichier de configuration). La liste des artistes exclus vit
  **hors du code**, dans `skip_artists.txt` : un nom par ligne, `#` pour
  commenter, cherché d'abord à côté du script, puis dans
  `~/.music_compress/skip_artists.txt`. La comparaison ignore casse et accents.
  Ces copies ne sont ni empreintées, ni interrogées, ni retaguées (comptées
  `skipped_artists` dans le rapport) : utile aux disques parlés, que
  MusicBrainz rapproche d'enregistrements musicaux et que l'identification
  affublait de fausses balises. L'artiste est lu sur la copie et, si elle n'a
  aucune balise (taggage raté, vieille copie), sur son **original via le
  manifeste**.
- fichiers annexes (scans `jpg/jpeg`, `txt`, paroles `lrc`, `doc/docx/odt`,
  `xls/xlsx/ods`) :
  recopiés à l'identique dans l'arbre de sortie, mais **seulement s'ils ont
  changé** (même taille et date au moins aussi récente : la copie est laissée
  intacte). Ils comptent dans la progression (`[42/11622] annexe :
  scans/front.jpg`) au lieu d'allonger en silence la fin du passage — la
  recopie systématique coûtait ~30 s par passage sur 1 282 scans identiques
  (86 Mo, disque mécanique).
- index « déjà taguée » (`.simplyconvert_tagged.json` dans le dossier de
  sortie, à côté du manifeste) : pour chaque copie, sa taille, sa date, les
  champs encore manquants et son artiste. `identify` s'en sert pour écarter
  une copie complète ou une copie incomplète mais à jour **sans ouvrir le
  fichier** — relire les balises de 10 000 copies coûtait plusieurs minutes à
  chaque passage. Une copie réécrite change de taille ou de date : l'entrée
  est ignorée et les balises relues. Le supprimer ne coûte qu'un passage plus
  lent, jamais une identification erronée. Le premier passage sur un dossier
  déjà tagué remplit l'index en lisant chaque copie **une seule fois** (les
  deux filtres, artiste exclu et champs à remplir, partagent cette lecture) ;
  les suivants journalisent « N copie(s) déjà taguée(s) — ignorées, aucun
  téléchargement (N reconnues par l'index, balises non relues) ». Mesuré sur
  la bibliothèque réelle (7 951 copies) : remplissage ~5 min une fois, puis
  plus aucune balise relue. Une entrée peut aussi porter `no_match` (date de
  la dernière absence de correspondance) : tant qu'elle n'est pas périmée, la
  copie n'est ni empreintée ni interrogée. L'index porte aussi un numéro de
  version : quand les règles changent (le genre « Inconnu » a cessé de compter
  comme rempli en version 2), les verdicts « complète » d'avant sont ignorés
  et l'index se reconstruit une fois — les absences de correspondance, elles,
  sont conservées (elles ne dépendent pas des balises).
- `--prune` — liste, en fin de passage, les copies de sortie dont la source a
  disparu et les entrées de manifeste orphelines. `--prune --prune-delete`
  les supprime ; sans `--prune-delete` rien n'est touché (`--dry-run` par
  défaut). Les suppressions ne sortent jamais du dossier de sortie et les
  originaux ne sont jamais modifiés.

## Réseau, reprise et métadonnées

- Toute requête (AcoustID, MusicBrainz, Cover Art Archive) passe par une seule
  couche : 429/5xx et pannes réseau sont retentés (4 essais, backoff 1/2/4 s
  avec jitter), `Retry-After` est respecté, et une pause demandée au-delà de
  15 s fait abandonner la copie au lieu d'attendre. Les réponses définitives
  (404 « pas de pochette », 400) ne sont jamais réessayées. Une **réponse
  tronquée** (`IncompleteRead` : corps plus court que le `Content-Length`
  annoncé, courant derrière un proxy) est traitée comme une panne passagère et
  réessayée ; si les quatre essais échouent, la copie est comptée en échec et
  le passage continue au lieu de s'arrêter sur une trace.
- Une exception inattendue pendant l'identification d'une copie (bug, format
  exotique) n'arrête pas le passage : elle est journalisée, listée dans
  `failures` (entrée marquée `unexpected: true`, copie fautive dans `output`)
  et comptée à part dans `unexpected`, puis les copies suivantes sont
traittées. Un échec réseau passager, lui, remplit `failed` sans
  `unexpected`. Le compteur ne change pas la reprise : « RÉESSAYER LES ÉCHECS »
  (`--retry-report`) relance ces copies comme les autres. Il sert à voir, dans
  le panneau et le rapport, combien d'échecs sont des bugs plutôt que du
  réseau.
- Un disjoncteur par hôte coupe MusicBrainz 5 minutes après un cycle de
  reprise entièrement raté : la bibliothèque ne paie pas un backoff par
  morceau et l'identification AcoustID continue. À l'expiration, une seule
  sonde repasse ; un 404 n'ouvre jamais le disjoncteur.
- Un 503 ne coûte que l'année et le genre : ces champs sont suivis
  individuellement (`pending` dans le cache). La copie est taguée quand même,
  puis les champs manquants sont redemandés seuls au passage suivant — sans
  nouvelle empreinte ni requête AcoustID — avec un backoff d'une heure, doublé
  jusqu'à 6 h. Quand MusicBrainz n'a décidément rien à donner (ni année ni
  genre pour ce release-group), la copie n'est plus rejouée à chaque passage :
  un seul récapitulatif la signale (« N copie(s) déjà taguée(s) mais sans
  année/genre : ignorée(s) »), elle reste dans `meta_pending` du rapport et
  « réessayer les métadonnées » la redemande. Auparavant chacune coûtait
  ~0,5 s et trois lignes de journal par passage, indéfiniment.
- L'année et le genre déjà portés par l'original sont repris en priorité :
  aucune requête MusicBrainz si la source les fournit.
- Un genre sans contenu (« Inconnu », « unknown », « ? ») n'est ni recopié ni
  conservé : la balise est retirée quand l'identification n'a rien de mieux.
  Il **compte comme un genre manquant** (index et `missing_fields` compris) :
  la copie qui le porte reste candidate, MusicBrainz est interrogé pour un
  vrai genre, au lieu de la figer à jamais sur « Inconnu ».
- Une copie **sans correspondance AcoustID** est mémorisée dans l'index avec
  sa date : les passages suivants ne recalculent ni son empreinte ni sa
  requête (« N copie(s) sans correspondance mémorisée(s) », `no_match_cached`
  dans le rapport) pendant `NO_MATCH_RETRY_DAYS` (30 jours), le temps que la
  base s'enrichisse. Elle redevient candidate ensuite, et un `--retry-report`
  la redemande tout de suite.
- Un genre **manquant** est d'abord cherché dans la bibliothèque : le genre
d'une autre copie du **même album** s'il existe, sinon le genre **majoritaire
de l'artiste**, à condition qu'au moins deux copies le portent et qu'il
dépasse 60 % d'entre elles. Aucune requête, et aucune balise relue pour les
copies qui ne gagnent rien (`genre_from_library` dans le rapport) : les
1 124 copies sans genre de la bibliothèque de référence en regagnent 57 %
sans réseau. Ce qui reste est demandé à MusicBrainz **au niveau de
l'artiste** (`artist/<mbid>?inc=genres+tags`, une fois par artiste ;
`artist-credits` vient de la requête de release-group déjà faite, donc sans
requête de plus), retenu seulement s'il domine 60 % des votes — un artiste
éclectique reste sans genre plutôt que d'étiqueter faux. Les étiquettes de
maintenance de MusicBrainz (« special purpose artist », « various artists »,
« compilation »…) ne sont jamais un genre : « Various Artists » en porte
72 voix, et c'est son MBID que renvoie le release-group d'une compilation.
Quand l'entité interrogée est de ce type, le genre est redemandé à
l'**artiste de la piste** (recherche par son nom) ; une copie qui porte déjà
une de ces étiquettes compte comme sans genre, donc reste à compléter, et une
entrée de cache qui en porte une est redemandée au lieu d'être servie 90
jours. Une réponse vide est
mémorisée 90 jours dans `<sortie>/.simplyconvert_artist_genres.json` : un
artiste qui n'a rien n'est plus redemandé à chaque passage. Compteurs :
`genre_from_artist`, `artist_genres_skipped`.
- AcoustID ne rend pas **un** enregistrement mais un groupe qui partage la
  même empreinte — l'original et ses reprises — avec le même score. Le tri
  d'origine (durée cohérente, puis score, puis écart de durée) choisissait
  donc la reprise tombant à quelques dixièmes de seconde de la copie :
  « Rolling in the Deep » d'Adele devenait la cover de JAMIE (durée exacte au
  millième), et « Someone Like You » un tout autre morceau. Les balises et le
  chemin de l'**original** départagent désormais les candidats à score quasi
  égal (`CANDIDATE_SCORE_SLACK`) : la durée ne tranche plus qu'entre candidats
  également conformes. Et si le candidat retenu contredit l'artiste que la
  source annonce, rien n'est réécrit : la copie garde ses balises, l'empreinte
  est marquée « sans correspondance » pour 30 jours, et la copie apparaît dans
  le taggage manuel (`dubious` dans le résumé du rapport). L'artiste de la
  source ne fait référence que s'il est **corroboré** par le chemin — dossier
  *et* nom de fichier (`Adele/21/Adele - 01 - …`) : une compilation
  (« Various Artists/…/007 - Kassav' - … »), une arborescence classée par
  genre ou un original mal tagué ne contredisent jamais un candidat, et
  « Kassav’ » reste « KASSAV' » (apostrophes et ponctuation ignorées).
- Les pochettes sont mises en cache dans `<sortie>/.simplyconvert_covers/`,
  une image par album : la même pochette n'est plus téléchargée pour chaque
  copie ni à chaque passage.
- Une copie dont les tags sont déjà justes n'est pas réécrite, ce qui garde sa
  clé de cache (taille/mtime) stable d'un passage à l'autre.
- Une pochette déjà embarquée dans la copie n'est pas retéléchargée (utile aux
  originaux recopiés tels quels, qui portent déjà la leur).
- Au démarrage, les entrées de cache orphelines (fichier disparu ou retagué)
  sont oubliées automatiquement — les entrées **valides**, elles, sont
  conservées : une erreur de découpage de clé les jetait toutes à chaque
  passage, ce qui refaisait toutes les empreintes à chaque exécution.

## Clé AcoustID (identification)

`identify` interroge [AcoustID](https://acoustid.org/new-application), qui
identifie une application par une clé. Comme dans l'app SimplyPlay, cette clé
**n'est pas dans le dépôt** : un dépôt public en donnerait la propriété à ses
lecteurs, sans possibilité de rotation. Elle est lue au démarrage, dans cet
ordre :

1. la variable d'environnement `ACOUSTID_CLIENT_KEY` ;
2. `acoustid.key` à côté du script (une ligne, ignoré par git) ;
3. `~/.music_compress/acoustid.key` (si le dossier du script est en lecture
   seule).

Sans aucune des trois, la clé de démonstration d'AcoustID est utilisée : elle
fonctionne, mais elle est partagée et limitée en débit.

## Tests

```bash
pip install pytest
python -m pytest -q tests/test_units.py   # règles pures, ni réseau ni ffmpeg
python tests/run_ci.py                    # rejoue les étapes du workflow
make check                                # les deux, sans passer par GitHub
```

`make check` enchaîne `make test` (les tests unitaires) et `make ci`
(`tests/run_ci.py`, qui demande ffmpeg, `fpcalc` et PyYAML). Utile quand la
CI GitHub n'est pas consultable. `gh run list` la montre quand `gh` est
installé et connecté.
