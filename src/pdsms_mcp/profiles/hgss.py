"""HGSS versioned ROM profiles & configurable pkHG-Re badge progression rulesets."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from pdsms_mcp.models import ErrorCode, PdsmsError


# Configurable HM-to-badge rulesets (§8.3: never hardcode vanilla mapping!)
# pkHG-Re R7/R8: Rock Smash after Falkner, Cut after Bugsy, Rock Climb after Whitney,
# Surf after Morty, Whirlpool after Jasmine, Strength after Pryce, Waterfall after Clair.
PKHG_RE_R7_BADGE_RULESET: dict[str, dict[str, Any]] = {
    "name": "pkhg_re_r7_r8",
    "badges_ordered": [
        "zephyr",    # Falkner
        "hive",      # Bugsy
        "plain",     # Whitney
        "fog",       # Morty
        "storm",     # Chuck
        "mineral",   # Jasmine
        "glacier",   # Pryce
        "rising",    # Clair
    ],
    "hm_requirements": {
        "rock_smash": "zephyr",
        "cut": "hive",
        "rock_climb": "plain",
        "surf": "fog",
        "whirlpool": "mineral",
        "strength": "glacier",
        "waterfall": "rising",
    },
    "move_not_required_hm_field": ["rock_smash", "cut", "rock_climb", "strength"],
}

VANILLA_HGSS_BADGE_RULESET: dict[str, dict[str, Any]] = {
    "name": "vanilla_hgss",
    "badges_ordered": [
        "zephyr",
        "hive",
        "plain",
        "fog",
        "storm",
        "mineral",
        "glacier",
        "rising",
    ],
    "hm_requirements": {
        "rock_smash": "zephyr",
        "cut": "hive",
        "surf": "fog",
        "fly": "storm",
        "whirlpool": "glacier",
        "waterfall": "rising",
        "rock_climb": "earth",  # 16 badges in vanilla HGSS
    },
    "move_not_required_hm_field": [],
}


def get_badge_ruleset(name: str = "pkhg_re_r7_r8") -> dict[str, Any]:
    if name in ("pkhg_re_r7_r8", "pkhg_re", "r7", "r8"):
        return PKHG_RE_R7_BADGE_RULESET
    if name in ("vanilla", "vanilla_hgss"):
        return VANILLA_HGSS_BADGE_RULESET
    raise PdsmsError(
        ErrorCode.PROFILE_UNSUPPORTED,
        f"Unknown badge ruleset: {name!r}",
        details={"supported_rulesets": ["pkhg_re_r7_r8", "vanilla_hgss"]},
    )


@dataclass(frozen=True)
class RomProfile:
    """Explicitly verified HGSS ROM profile. Unknown ROMs are refused."""

    profile_id: str
    game_name: str
    game_code: str
    rom_version: int
    arm9_header_table_offset: int
    header_count_hint: int
    land_data_narc: str = "a/0/6/5"
    map_matrix_narc: str = "a/0/4/1"
    area_data_narc: str = "a/0/4/2"
    area_building_list_narc: str = "a/0/4/3"
    map_textures_narc: str = "a/0/4/4"
    building_textures_narc: str = "a/0/7/0"
    exterior_models_narc: str = "a/0/4/0"
    exterior_models_mirror: str = "fielddata/build_model/bm_field.narc"
    interior_models_narc: str = "a/1/4/8"
    interior_models_mirror: str = "fielddata/build_model/bm_room.narc"
    zone_events_narc: str = "a/0/3/2"
    encounters_narc: str = "a/0/3/7"
    scripts_narc: str = "a/0/1/2"
    texts_narc: str = "a/0/2/7"
    animations_narc: str = "a/1/0/6"
    exterior_anim_list_narc: str = "a/1/0/7"
    interior_anim_list_narc: str = "a/1/0/8"
    editable_archives: tuple[str, ...] = field(
        default_factory=lambda: ("a/0/6/5",)
    )
    default_ruleset: str = "pkhg_re_r7_r8"
    # DS practical per-chunk geometry budgets (calibrated from retail HGSS maxima)
    ds_budget_warn_verts: int = 2400
    ds_budget_max_verts: int = 4096
    ds_budget_warn_polys: int = 1200
    ds_budget_max_polys: int = 2048
    ds_budget_max_chunk_bytes: int = 131072


HG_US_PROFILE = RomProfile(
    profile_id="hg_us_ipke",
    game_name="Pokemon HeartGold (US)",
    game_code="IPKE",
    rom_version=0,
    arm9_header_table_offset=0xF6BE0,
    header_count_hint=540,
    encounters_narc="a/0/3/7",
)

SS_US_PROFILE = RomProfile(
    profile_id="ss_us_ipge",
    game_name="Pokemon SoulSilver (US)",
    game_code="IPGE",
    rom_version=0,
    arm9_header_table_offset=0xF6BE0,
    header_count_hint=540,
    encounters_narc="a/1/3/6",
)


def detect_profile(
    game_code: str,
    title: str,
    rom_version: int,
    available_files: set[str],
    *,
    is_hg_engine_hint: bool = False,
) -> RomProfile:
    """Detect and validate a supported HGSS profile; refuse unknown ROMs."""
    base: RomProfile | None = None
    if game_code == "IPKE" and rom_version == 0:
        base = HG_US_PROFILE
    elif game_code == "IPGE" and rom_version == 0:
        base = SS_US_PROFILE
    else:
        raise PdsmsError(
            ErrorCode.PROFILE_UNSUPPORTED,
            f"Unsupported NDS ROM: title={title!r}, game_code={game_code!r}, version={rom_version}. "
            "PDSMS-MCP refuses to guess ARM9/NARC offsets for unverified ROM versions.",
            details={
                "game_code": game_code,
                "title": title,
                "rom_version": rom_version,
                "supported_game_codes": ["IPKE", "IPGE"],
            },
        )

    required = [
        base.land_data_narc,
        base.map_matrix_narc,
        base.area_data_narc,
        base.area_building_list_narc,
        base.map_textures_narc,
        base.building_textures_narc,
        base.exterior_models_narc,
        base.zone_events_narc,
        base.encounters_narc,
    ]
    missing = [p for p in required if p not in available_files]
    if missing:
        raise PdsmsError(
            ErrorCode.PROFILE_UNSUPPORTED,
            f"ROM matches {base.profile_id} header but is missing required archives: {missing}",
            details={"missing_archives": missing},
        )

    if is_hg_engine_hint and base.game_code == "IPKE":
        return RomProfile(
            profile_id="hg_engine_ipke",
            game_name="Pokemon HeartGold (US / hg-engine)",
            game_code=base.game_code,
            rom_version=base.rom_version,
            arm9_header_table_offset=base.arm9_header_table_offset,
            header_count_hint=base.header_count_hint,
            encounters_narc=base.encounters_narc,
        )
    return base
