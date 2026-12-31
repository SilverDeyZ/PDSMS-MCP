# Procédure d'intégration `hg-engine` / `pkHG-Re` (pour Dot & Alex)

PDSMS-MCP est conçu pour **ne jamais modifier `rom.nds`, `test.nds` ni déclencher de build automatiquement**. Il produit un bundle de patch déterministe et vérifiable qui s'insère dans le `Makefile` de `hg-engine`.

## 1. Cycle de travail recommandé

1. **Inspection & proposition (lecture seule) :**
   - `pdsms_open_project` sur un alias configuré (`projects.json`).
   - `pdsms_find_map` / `pdsms_inspect_map` / `pdsms_find_placement` / `pdsms_render`.
2. **Staging & validation isolée :**
   - `pdsms_begin_edit` → `pdsms_stage_ops` (`place_grass`, `place_prop`, etc.) → `pdsms_preview_diff` → `pdsms_validate`.
   - Vérifier **les deux indicateurs** dans `pdsms_validate` :
     - `geometry_valid`: validité binaire, Patricia `ResDict`, display lists GX, textures/palettes `BTX0`, `BDHC`, budget DS, oracle Nds4j et connectivité directionnelle.
     - `playable_ready`: `true` uniquement si aucun handoff gameplay bloquant (`playability_blockers`) ne reste ouvert (ex. `ENCOUNTER_HANDOFF_REQUIRED` si `walk_rate == 0`).
3. **Export du bundle :**
   - `pdsms_export_patch(tx_id, validation_digest, target="hg_engine")`.
   - Le dossier généré contient : `manifest.json` (incluant `geometry_valid`, `playable_ready`, `handoffs`), `operations.json`, `dependencies.json`, `edits/a_0_6_5_member_XXXX.bin`, `preview_before.png`, `preview_after.png`, `preview_before_3d.png`, `preview_after_3d.png`, `tile_diff.json`, `validation.json`, `replay.json`, `README.md`.

## 2. Hook Makefile dans `hg-engine` (branche / worktree isolé)

Placer un hook **après la copie/génération des NARC dans `$(FILESYS)` et avant le pack final de la ROM** :

```makefile
# Applique de façon idempotente les lots terrain approuvés sur $(FILESYS)/a/0/6/5
apply_map_edits:
	@for bundle in scripts/pkhg_re/map_edits/bundles/*; do \
		pdsms-cli apply-narc --bundle "$$bundle" --narc "$(FILESYS)/a/0/6/5"; \
		pdsms-cli verify-narc --bundle "$$bundle" --narc "$(FILESYS)/a/0/6/5"; \
	done
```

### Garanties du patcher (`pdsms-cli apply-narc` / `verify-narc`)
- **Vérification des empreintes `before_sha256`** : refuse d'appliquer sur un membre déjà modifié par un autre lot sans rebase.
- **Idempotence** : si `after_sha256` est déjà présent dans `a/0/6/5`, retourne `idempotent_noop: true` sans réécriture.
- **Isolation stricte** : vérifie que les **675 autres membres** de `a/0/6/5` restent **100 % identiques à l'octet** après écriture atomique.
- **Évolution des tests de régression** (`test_r7_terrain.py`) : passer d'une assertion « NARC `a/0/6/5` entièrement inchangé » à une **allowlist exacte des membres/sections** listés dans `manifest.json` (`write_set`).

## 3. Handoff gameplay (`DSPRE-MCP` / `hg-engine`) — Exemple P0.1 Cherrygrove City

- Pour une carte sans bank d'encounters walking actif (`walk_rate == 0`, comme **Cherrygrove City `header_id=67`, `wild_encounter_bank=2`**), PDSMS-MCP :
  - bloque par défaut (`ENCOUNTER_BANK_INVALID`) sous `encounter_policy="preserve_existing_nonzero_bank"` ;
  - sous `encounter_policy="require_handoff"`, injecte proprement la géométrie 3D + permission `0x0002`, valide `geometry_valid=true`, marque explicitement **`playable_ready=false`** et émet un handoff `encounter_table_update` dans `manifest.json` et `replay.json`.
- **Action requise côté `hg-engine` / `DSPRE-MCP` avant de déclarer Cherrygrove jouable :**
  1. Configurer dans les sources d'encounters de `pkHG-Re` (sans modifier la table d'une autre route si partagée) un `walk_rate > 0` (ex. `25`) et des slots matin/jour/nuit pour le bank de Cherrygrove (`bank 2`).
  2. Ne jamais éditer à la fois la source et le NARC généré séparément ; recompiler via la chaîne `hg-engine` isolée.

## 4. Checklist QA live sur Dragon — P0.1 Cherrygrove City (`PENDING_LOCAL_EMULATOR`)

- **Cible :** `Cherrygrove City` (`header_id=67`, `matrix_id=0`, `land_id=5`, `AreaData 2`, `map_tileset=2`).
- **Parcelle 3×2 :** `world_x=546..548, world_z=405..406` (`lx=2..4, lz=21..22`, pelouse sud-ouest, `Y=16.0`, hors warps/NPCs/props/fleurs/route principale).
- **Vérifications binaires pré-build :**
  - `pdsms-cli apply-narc` + `pdsms-cli verify-narc --baseline <clean_a065.narc>` : seul `member 5` modifié (`675/675` membres intacts), `BDHC`/`BLD`/`extra` de `member 5` byte-identiques.
- **Vérifications visuelles & matérielles (émulateur sur ROM candidate isolée, sans écraser `rom.nds` ni `test.nds`) :**
  1. Entrer à Cherrygrove City depuis Route 29 (et depuis une sauvegarde native hors chunk) : vérifier que le jeu charge sans freeze ni corruption de texture (`NNS_G3dGetResDataByName` résout `egrass` / `egrass_pl` via le Patricia trie injecté).
  2. Inspecter la parcelle `x=546..548, z=405..406` : 6 cases d'herbes hautes nettes à côté des fleurs, zéro z-fighting, zéro clipping des maisons/arbres/fleurs voisins.
  3. Marcher et courir dans la parcelle avec et sans Pokémon suiveur : vérifier l'animation de bruissement (*rustle*) et l'absence de collision indésirable autour de la parcelle.
  4. **Une fois le handoff encounters (`walk_rate > 0`) résolu dans `hg-engine` :** effectuer une trajectoire répétable (sans Repel) dans les 6 cases et confirmer au moins une rencontre sauvage issue de la table configurée, et **aucune** rencontre sur le chemin/pelouse hors parcelle.
  5. Sortir vers Route 29 / Route 30, rentrer dans un bâtiment (Poké Center), revenir à Cherrygrove, effectuer une **sauvegarde native** et recharger à froid (ne jamais migrer une savestate entre deux builds).

## 5. Durcissement verrous & concurrence (P0.1 Lot 2)

- Les verrous dans `.pdsms-mcp/locks/*.lock` embarquent un bail JSON (`pid`, `host`, `boot_id`, `process_start_id`, `lock_token`) publié atomiquement (`os.link`).
- Un processus tué brutalement (`SIGKILL` / crash / reboot / PID réutilisé) est récupéré automatiquement au prochain `acquire_lock`, sans jamais casser un verrou détenu par un processus vivant.
- Deux workers simultanés ciblant le même `land_id` sont sérialisés via `workspace_commit` : exactement un réussit, l'autre reçoit `TX_CONFLICT` de manière déterministe. Les snapshots immuables `revisions/r<N>_<tag>/` empêchent toute lecture d'état intermédiaire lors d'un crash.
