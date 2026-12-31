# PDSMS-MCP — STATE.md

**Dernière mise à jour :** 2026-12-31  
**Version :** `0.1.0`  
**Dépôt :** `SilverDeyZ/PDSMS-MCP`

## 1. Versions & Références épinglées

| Composant | Version / Commit | Statut |
|---|---|---|
| Python core (`pdsms_mcp`) | Python 3.12, Pydantic 2.14, Pillow 13.0 | Testé & vert |
| Protocole MCP | `2025-11-25` (stdio JSON-RPC 2.0, 16 outils stricts) | Testé via subprocess stdio |
| Oracle 3D Java (`worker-java` + `Nds4j`) | `turtleisaac/Nds4j` commit `d6d1148966367250158101ab40eb8f90fc427a1e` (GPL-3.0, out-of-process), OpenJDK 21 | Compilé offline JDK 17/21 & validé |
| Fixture ROM locale (hors dépôt, lecture seule) | HeartGold US `IPKE`, CRC32 `C180A0E9`, SHA256 `65f02a56842b75aa92d775d56d657a56fe3fa993550b04dc20704ab82d760105` | Jamais modifiée, jamais committée |

## 2. Jalons accomplis

- [x] **Phase 0 — Spikes & ADR-001** :
  - Codecs lossless vérifiés sur **100 % du corpus HeartGold US** : `676/676` LandData chunks (no-op byte-exact, Chunk 112 `extra=96B` préservé), `676/676` BDHC (Route 46 `+32.0` / `+112.0` = `Δ+80.0`, Route 45 pont multi-surface `[24.0, 48.0]`), `288/288` matrices, `491/491` ZoneEvents, `142/142` Encounters, `ARM9` BLZ + table `MapHeader` à `0xF6BE0`.
  - Spike 3D natif validé sur Route 29 Chunk 1 (`a/0/6/5[1]` + `a/0/4/4[2]`) : ajout chirurgical dans `Shape[8]` (`egrass`, `+68B`, `+4` sommets, `Y = ground + 2.0`, `Z_shift = +2.0`, `16/16` autres meshes byte-identiques) confirmé par **Nds4j** (`ModelSet`, `SoftwareRenderer`, `GltfExporter`, `verts=992/992`, `777` pixels modifiés à `-55°`).
  - Découverte terrain réelle : `land_id=1` (Route 29 ouest) est **partagé** entre Matrix 0 `(18,12)` et Matrix 1 `(0,0)` — bloqué automatiquement par `SHARED_RESOURCE` sauf `scope="all_references"`, tandis que `land_id=2` et `land_id=3` sont non partagés.
- [x] **Phase 1 — Read-only & Protocole MCP/CLI** :
  - 16 outils MCP stricts (`additionalProperties: false`), `structuredContent`, `ImageContent`, annotations, schémas exportés dans `schemas/`, CLI `pdsms-cli`, rendu 2D annoté Pillow + rendu 3D Nds4j.
- [x] **Phase 2 — Transactions, Props & Validations** :
  - `EditEngine` persistant (crash-resumable), concurrence optimiste (`expected_tx_revision`), clés d'idempotence, verrouillage inter-transactions (`TX_CONFLICT`), undo avec recalcul depuis la base, validation déterministe (`validation_digest`) + graphe de connectivité directionnelle (ledges 1-way, Surf, Rock Climb sous ruleset `pkhg_re_r7_r8`).
- [x] **Phase 3 — Native Grass Patch (`place_grass` / `remove_grass`)** :
  - Écriture couplée géométrie NSBMD (`egrass` GX display list) + permission native `0x0002` + vérification banque d'encounters + préservation stricte de `BDHC`, `BLD`, `extra` et des autres meshes.
  - Blocage strict (`MODEL_BACKEND_UNVERIFIED`) sur les chunks sans shape `egrass` natif (ex. Chunk 113) — jamais de peinture de permissions sans modèle 3D.
- [x] **Phase 4 — Bundle reproductible & patcher `hg-engine`** :
  - Export complet (`manifest.json`, `operations.json`, `dependencies.json`, `edits/`, previews 2D/3D, `tile_diff.json`, `validation.json`, `replay.json`, `README.md`) + `pdsms-cli apply-narc` / `verify-narc` idempotent et atomique (`675/675` membres hors `write_set` vérifiés byte-identiques).

## 3. Résultats de tests & Preuves

| Suite | Commande | Résultat |
|---|---|---|
| CI offline (sans ROM : codecs synthétiques, transactions T05/T06/T08–T12, protocole MCP stdio) | `pytest -v` | **12 passed, 7 skipped (real-ROM)** |
| Intégration ROM réelle HeartGold US + Oracle 3D Nds4j (T01–T07, T11, T13) | `PDSMS_ROM_PATH=... PDSMS_NDS4J_CLASSES=... PDSMS_JAVA_WORKER_CLASSES=... pytest -v` | **19 / 19 passed (16.96s)** |

### Matrice des recettes (§11)
- **T01** (Index Routes 29/30/31/45/46) : **PASS** (ROM réelle)
- **T02** (No-op 676 chunks LandData + BDHC) : **PASS** (676/676 byte-exact)
- **T03** (Chunks 1, 112 `extra=96`, 113 tailles exactes) : **PASS** (ROM réelle)
- **T04** (BDHC Route 46 `+32`/`+112` et Route 45 pont multi-surface) : **PASS** (ROM réelle)
- **T05** (Placement prop natif 48B + garde `SHARED_RESOURCE`) : **PASS** (synthétique + ROM réelle)
- **T06** (Blocage prop incompatible `TEXTURE_MISSING`/`ASSET_INCOMPATIBLE`) : **PASS** (synthétique + ROM réelle)
- **T07** (Grass patch 3×2 Route 29 : NSBMD + `0x0002` + Nds4j oracle + renders + bundle) : **PASS (binaire + oracle 3D Nds4j)** · **QA émulateur live : `PENDING_LOCAL_EMULATOR`**
- **T08** (Split cross-chunk + refus pente / bank encounter / chunk partagé) : **PASS** (synthétique)
- **T09** (Blocage warp ou coupure de passage `REGION_DISCONNECTED`) : **PASS** (synthétique)
- **T10** (Double agent / conflit / idempotence) : **PASS** (synthétique)
- **T11** (Application idempotente NARC + `verify-narc` 675 membres intacts) : **PASS** (synthétique + ROM réelle)
- **T12** (Reprise après crash + `VALIDATION_STALE` après undo) : **PASS** (synthétique)
- **T13** (Régression badge ruleset `pkhg_re_r7_r8` Rock Climb Route 46) : **PASS** (ROM réelle)
- **T14** (Authoring `.pdsmap`/`.pdsts`, P1 Phase 5) : **NOT_STARTED (hors MVP P0)**

## 4. Blockers & Limites connues (honnêteté stricte)

1. **QA émulateur live (`T07` in-game) : `PENDING_LOCAL_EMULATOR`** — Aucun émulateur DS (DeSmuME/melonDS) ni build `hg-engine` n'est présent dans ce bac à sable cloud. Le bundle généré inclut `replay.json` et la procédure complète pour valider en jeu sur Dragon (Windows/WSL) : marche/course avec follower, rustle visuel, rencontre sauvage réelle, re-entry et sauvegarde native.
2. **Chunks sans shape `egrass` existant** (3 chunks sur 103 avec `0x0002`, et chunks sans herbes comme Chunk 113) : volontairement bloqués (`MODEL_BACKEND_UNVERIFIED`) jusqu'à un spike dédié d'injection de nouveau matériau/shape dans `MDL0`/`SBC`.
3. **Bordures décoratives `egrass_v`/`egrass_u`/`egrass_ro`** : le writer MVP ajoute le quad `egrass` principal ; les bordures 3D périmétriques optionnelles sont planifiées pour la passe qualité suivante après validation visuelle en émulateur.
4. **Phase 5 (Authoring PDSMS `.pdsmap`/`.pdsts` & édition relief BDHC inclinée)** : non implémentée (P1/P2).

## 5. Prochaine action recommandée

1. Sur Dragon (Windows/WSL), installer `pdsms-mcp`, exporter un bundle `T07` Route 29 (3×2 herbes hautes), l'appliquer sur une copie isolée `$(FILESYS)/a/0/6/5` via `pdsms-cli apply-narc` / `verify-narc`, compiler une ROM candidate isolée (sans écraser `rom.nds` ni `test.nds`) et exécuter la checklist `replay.json` en émulateur avec le harness `playtest_session.py`.
2. Une fois `T07` confirmé en jeu, passer à : bordures `egrass_v`/`egrass_u`, injection de matériau `egrass` sur chunks vierges, puis Phase 5 (authoring `.pdsmap`).
