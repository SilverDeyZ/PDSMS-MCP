# Procédure d'intégration `hg-engine` / `pkHG-Re` (pour Dot & Alex)

PDSMS-MCP est conçu pour **ne jamais modifier `rom.nds`, `test.nds` ni déclencher de build automatiquement**. Il produit un bundle de patch déterministe et vérifiable qui s'insère dans le `Makefile` de `hg-engine`.

## 1. Cycle de travail recommandé

1. **Inspection & proposition (lecture seule) :**
   - `pdsms_open_project` sur un alias configuré (`projects.json`).
   - `pdsms_find_map` / `pdsms_inspect_map` / `pdsms_find_placement` / `pdsms_render`.
2. **Staging & validation isolée :**
   - `pdsms_begin_edit` → `pdsms_stage_ops` (`place_grass`, `place_prop`, etc.) → `pdsms_preview_diff` → `pdsms_validate`.
   - Vérifier que `status == "valid"` et relever `validation_digest`.
3. **Export du bundle :**
   - `pdsms_export_patch(tx_id, validation_digest, target="hg_engine")`.
   - Le dossier généré contient : `manifest.json`, `operations.json`, `dependencies.json`, `edits/a_0_6_5_member_XXXX.bin`, `preview_before.png`, `preview_after.png`, `preview_before_3d.png`, `preview_after_3d.png`, `tile_diff.json`, `validation.json`, `replay.json`, `README.md`.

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
- **Évolution des tests de régression** (`test_r7_terrain.py`) : passer d'une assertion "NARC `a/0/6/5` entièrement inchangé" à une **allowlist exacte des membres/sections** listés dans `manifest.json` (`write_set`).

## 3. Handoff gameplay (`DSPRE-MCP` / `hg-engine`)
- Pour une route sans bank d'encounters actif (`walk_rate == 0`) ou un bâtiment avec porte, PDSMS-MCP **n'invente ni encounters ni warps** : il émet un objet `handoff` structuré dans `manifest.json` destiné au propriétaire des sources gameplay (`data/eventdata/zone_event`, tables d'encounters).

## 4. QA émulateur (Dragon Windows/WSL)
Après compilation isolée d'une ROM candidate (`test_candidate.nds`) :
1. Exécuter `replay.json` avec le harness existant (`plan_field_path.py`, `load_battery_save.py`, `playtest_session.py`).
2. Vérifier en jeu : chargement fresh, marche/course avec et sans follower sur la parcelle, rustle visuel, absence de clipping/z-fighting, au moins une rencontre sauvage naturelle, sortie/ré-entrée de zone et sauvegarde native + rechargement.
3. Ne jamais migrer une savestate entre deux ROMs compilées différentes.
