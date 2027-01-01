# PDSMS-MCP — STATE.md

**Dernière mise à jour :** 2027-01-01
**Version :** `0.3.0` (jalon **P0.3 Native Terrain Editing**)
**Dépôt :** `SilverDeyZ/PDSMS-MCP` · **Branche active :** `feat/p03-native-terrain` (depuis P0.2 `72bde35`)

## 1. Versions & Références épinglées

| Composant | Version / Commit | Statut |
|---|---|---|
| Python core (`pdsms_mcp`) | Python 3.12, Pydantic 2.14, Pillow 13.0 | Testé & vert |
| Protocole MCP | `2025-11-25` (stdio JSON-RPC 2.0, 17 outils stricts, 100 % rétro-compatible P0) | Testé via subprocess stdio |
| Oracle 3D Java (`worker-java` + `Nds4j`) | `turtleisaac/Nds4j` commit `d6d1148966367250158101ab40eb8f90fc427a1e` (GPL-3.0, out-of-process), OpenJDK 21 | Compilé offline JDK 17/21 & enrichi vérif textures/palettes |
| Fixture ROM locale (hors dépôt, lecture seule) | HeartGold US `IPKE`, CRC32 `C180A0E9`, SHA256 `65f02a56842b75aa92d775d56d657a56fe3fa993550b04dc20704ab82d760105` | Jamais modifiée, jamais committée |

## 2. Jalons accomplis

- [x] **P0 (`c28f3e1`)** : Codecs lossless (`676/676` LandData & BDHC, `288/288` matrices, `491/491` events, `142/142` encounters), append `egrass` existant sur Route 29 (`land_id=2`), audit Dragon `pkHG-Re R7` (`CRC32 3C537D9A`) 19/19 verts.
- [x] **P0.1 — Lot 1 : Injection `egrass` sur chunks vierges (Cherrygrove City + contrôle Route 46 Chunk 113)** :
  - Constructeur **Patricia trie NNS G3D** (`build_nns_dict` / `patricia_lookup_nns_dict` dans `hgss/nsbtx.py`), auto-vérifié sur chaque clé comme `NNS_G3dGetResDataByName`.
  - `inject_egrass_material_and_shape` dans `hgss/nsbmd.py` : extrait le `ResMatData` donneur (`44B`) depuis un chunk partageant la même `AreaData` (avec fallback canonique vérifié), reconstruit les 4 `ResDict` Patricia (`mat`, `tex_to_mat`, `pal_to_mat`, `shp`), insère `MAT + SHP` dans `SBC` avant `SCALEUP`/`RET`, génère le display list GX `egrass`, et préserve **100 % des nodes, `ResMatData` existants, display lists existants, `BDHC`, `BLD` et `extra` byte-identiques**.
  - **Cherrygrove City (`hdr=67`, `matrix=0`, `land_id=5`, `AreaData 2`, `map_tileset=2` contenant déjà `egrass` + `egrass_pl`)** :
    - Parcelle 3×2 retenue : **`x=546..548, z=405..406`** (`lx=2..4, lz=21..22`, pelouse sud-ouest plate `Y=16.0`, hors warps, props, NPCs, routes principales et fleurs).
    - **Validation géométrique (`geometry_valid=true`)** : `land_id=5` `28028→28260B` (`+232B`), `before_sha256=5a1d9f2c...`, `after_sha256=217c3dd7...`, `extra`/`buildings`/`bdhc` byte-identiques ; oracle **Nds4j** : `1876→1880` sommets (`vertex_count_exact=true`), `20→21` meshes, `26→27` matériaux, **`20/20` autres meshes byte-identiques**, `0` texture/palette manquante, `edited_material="egrass"`, `edited_texture="egrass"`, `edited_palette="egrass_pl"`.
    - **Jouabilité (`playable_ready=false`)** : Cherrygrove a `encounters bank 2` avec `walk_rate=0`. Refus strict (`ENCOUNTER_BANK_INVALID`) sous `preserve_existing_nonzero_bank` ; sous `require_handoff`, émet `ENCOUNTER_HANDOFF_REQUIRED` (`playability_blockers` + `handoffs` vers `hg-engine/DSPRE`). **Non annoncé jouable tant que le handoff n'est pas résolu.**
    - Bundle privé généré hors Git (`/home/antigravity/local_bundles/cherrygrove_p01/bundles/bundle_tx_e8737ebec34c_r1_25c53e`), `apply-narc` idempotent et `verify-narc` confirmant `675/675` autres membres intacts.
  - **Seconde région de contrôle (`Route 46 Chunk 113`, `hdr=48`, `AreaData 9`, `map_tileset=9`, sans `egrass` natif, `walk_rate=25`)** :
    - Injection validée par Nds4j (`2932→2936` sommets, `20/20` autres meshes intacts, `0` texture/palette manquante), **`geometry_valid=true` ET `playable_ready=true`**.
- [x] **P0.1 — Lot 2 : Durcissement verrous & publication atomique des révisions** :
  - `TransactionWorkspace.acquire_lock` (`io/workspace.py`) : publication atomique par hardlink (`os.link`) d'un bail JSON complet (`lock_token`, `pid`, `host`, `boot_id`, `process_start_id`), détection des verrous morts (`SIGKILL`, zombies `/proc/<pid>/stat` `'Z'`, PID réutilisé via `starttime` / `GetProcessTimes`, reboot via `boot_id` / `GetTickCount64`), éviction sûre par token/tombstone (ne supprime **jamais** un verrou vivant).
  - `EditEngine` (`edit/engine.py`) : snapshots immuables par révision (`revisions/r<N>_<tag>/land_<id>.bin`) écrits et fsync avant remplacement atomique unique de `state.json` (incluant `active_revision_dir` + `idempotency_log`), plus verrou `workspace_commit` sérialisant les vérifications de conflits inter-processus sur le même `land_id`.

## 3. Résultats de tests & Preuves

| Suite | Commande | Résultat |
|---|---|---|
| CI offline (sans ROM : codecs synthétiques + Patricia trie + injection + Lot 2 `SIGKILL`/live/PID-reuse/reboot/crash-points/multi-workers + MCP stdio) | `pytest -v` | **20 passed, 9 skipped (real-ROM)** |
| Suite complète ROM réelle HeartGold US + Oracle 3D Nds4j (`T01`–`T13` + Cherrygrove + contrôle Route 46 Chunk 113 + Lot 2) | `PDSMS_ROM_PATH=... PDSMS_NDS4J_CLASSES=... PDSMS_JAVA_WORKER_CLASSES=... pytest -v` | **29 / 29 passed** |

## 4. Limites connues & État QA live

1. **Cherrygrove City — Jouabilité rencontres sauvages : `BLOCKED_ON_HANDOFF` (`playable_ready=false`)** — La géométrie 3D + permission `0x0002` est validée, mais `Encounters bank 2` a `walk_rate=0`. Dot / `hg-engine` doit d'abord configurer une table walking/grass non nulle pour Cherrygrove (voir `docs/INTEGRATION-DOT.md`).
2. **QA émulateur live (Route 29, Cherrygrove City, Route 46 Chunk 113) : `PENDING_LOCAL_EMULATOR`** — À exécuter sur Dragon (Windows/WSL) sur une ROM candidate isolée, sans écraser `rom.nds` ni `test.nds`.
3. **Chunks dont le `map_tileset` (`BTX0`) ne contient pas `egrass` / `egrass_pl`** : volontairement bloqués avec `TEXTURE_MISSING` (aucune modification silencieuse de packs de textures partagés).
4. **Bordures décoratives 3D** : implémentées en P0.2 (voir §6). Phase 5 authoring PDSMS et QA émulateur restent à faire.

## 5. Prochaine action recommandée (Dragon / Dot)

1. Sur Dragon (`pkHG-Re R7`), reproduire le workflow Cherrygrove (`x=546..548, z=405..406`, `encounter_policy="require_handoff"`) et appliquer le bundle sur une copie isolée `$(FILESYS)/a/0/6/5`.
2. Résoudre le handoff encounters Cherrygrove (`bank 2`, `walk_rate > 0` + slots d'espèces) dans les sources `hg-engine` / `DSPRE-MCP` sur branche isolée.
3. Compiler une ROM candidate isolée et valider la checklist live dans [docs/INTEGRATION-DOT.md](docs/INTEGRATION-DOT.md) (rendu 3D DS réel, Patricia lookup hardware, rustle, rencontre sauvage, follower, re-entry, sauvegarde native).

## 6. P0.2 — Smart Drawing natif (Dot / Dragon, 31 décembre 2026)

- Règles mesurées sur six chunks HeartGold US (1,2,3,8,10,18) : **771/771 types** de demi-tiles (8 unités) concordent ; **768/771 orientations UV canoniques** concordent, les 3 restantes sont des strips natifs retournés. Les UV/positions/normales des quads non touchés sont préservés sémantiquement, même lorsqu'une ancienne strip doit être scindée.
- Quatre textures / matériaux natifs vérifiés : egrass_u horizontal (wrap U seulement), egrass_v vertical (wrap V seulement), egrass_ro coins convexes et egrass_ri coins concaves (clamp). Recalcul de voisinage sur demi-tiles, fusion des strips ; aucune permission de rencontre ajoutée aux contours.
- Activation explicite smart_drawing=true pour find_placement, place_grass et remove_grass ; P0.1 reste rétro-compatible. Ajout partiellement superposé et retrait sur pelouse sont idempotents ; undo reconstruit exactement depuis la base. Mélange legacy/smart dans le même chunk refusé.
- **Cherrygrove R7** : header 67 / matrix 0 / land 5 / Area 2, parcelle déplacée de z405..406 à **z404..405**, x546..548, car le précédent contour aurait chevauché une rangée de collisions d'arbres à z407. 6 cases, 1 quad egrass + 4 strips + 4 coins externes (9 quads, 36 sommets). Nds4j : 1876→1912 sommets, 20 meshes originaux intacts, textures/palettes résolues. Retrait d'un coin crée 1 coin interne ; réajout supprime son rendu et rétablit exactement la même couverture. Sur Route 29 chunk 2, raccord avec l'herbe native et recalcul d'un coin initialement manquant ; autres contours hors halo préservés.
- Le bundle enregistre le SHA256 du membre map_tileset et les textures/palettes requises. Archive a/0/6/5 : seul member 5 modifié, autres 675 intacts, fichier d'origine et BDHC/BLD/extra préservés. Handoff Cherrygrove bank 2 toujours requis (walk_rate=0). Handoff supprimé lorsque toutes les nouvelles cases d'herbe sont effacées.
- Support : terrain plat, une seule surface, chunk non partagé, halo intérieur, atlas complet présent, aucun obstacle/NPC/warp dans les contours. Les contours aux frontières de chunk et relief non vérifié refusent proprement. Pas de peinture approximative de terrain.
- **QA R7** : 44 tests (29 historiques + 15 Smart Drawing) exécutés avec Python 3.12 / Nds4j indépendant via Java existant sur Dragon. Le rendu est un aperçu logiciel, pas une capture DS. La preuve live (rencontre, rustle/follower, réentrée/sauvegarde) est encore PENDING_LOCAL_EMULATOR. Aucun build ni changement pkHG-Re.


## 7. P0.3 — Édition native de terrain

- Sélection en lecture seule liée au SHA de la ROM, du chunk, au header/matrix, à la région et à la géométrie. Forêt native tree01 : arbre isolé (empreinte 2x2, front complet 64 texels) ou paire (4x2, deux caps et remplissage arrière natifs). Les troncs/feuillages ne sont jamais retaillés; seule la pelouse horizontale peut être scindée par interpolation UV affine.
- Opérations transactionnelles remove/move/replace et remplacement d'une paire par un seul arbre + pelouse à partir de deux donneurs distincts. Les permissions sont obligatoirement une copie exacte des empreintes donneuses. Métadonnées, BDHC, BLD et meshes non ciblés conservés. Préflight des surfaces, événements/props, canopée, composants et connexions directionnelles sans et avec badges; les flags dynamiques exigent encore la QA en jeu.
- Preuves réelles R9 Route29 land2: arbre (620–621,404–405), donor pelouse (631–632,402–403), destination sûre (631–632,403–404), remplacement via arbre (614–615,390–391). Suppression, déplacement, remplacement, preview 2D/3D, validation indépendante Nds4j et undo. La destination précédente est correctement rejetée pour chevauchement de canopée. À Violet City, la paire native land22 local21–24,30–31 est reconnue; une demi-paire est refusée.
- Une lisière complexe multi-chunk peut nécessiter une recette examinée manuellement: la v0.3 généraliste ne supporte pas encore la transformation des strips fusionnés 6x2, l'injection de pelouse sur une forme non-quad, les nouvelles canopées au-delà du chunk ou Smart Drawing cross-seam. Ne pas confondre une preuve de rendu privée avec un build ou un test DS.
- Aucun build, ROM, contenu extrait propriétaire ni sauvegarde dans le dépôt. Voir docs/NATIVE-TERRAIN.md.
