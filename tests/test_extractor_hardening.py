"""Regression and unit tests for save extractor accuracy, visibility gating, and bridge hardening."""

from __future__ import annotations

import contextlib
import io
import json
import os
import queue
import subprocess
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

import stellaris_save_extractor.base as base_mod
from stellaris_companion import game_folders, game_names, rust_bridge, save_loader, stored_names
from stellaris_companion.game_install import GameInstall, _enabled_mod_dirs, _resolve_mod_path
from stellaris_companion.game_knowledge import (
    BREAKING_SNAPSHOT_BOUNDARIES,
    _search_terms,
    build_game_knowledge_prompt,
    load_game_knowledge,
)
from stellaris_companion.game_names import GameNames, read_localisation
from stellaris_save_extractor import SaveExtractor, qa_export
from stellaris_save_extractor.colony_resolver import candidate_carrier_ids
from stellaris_save_extractor.player import player_override
from stellaris_save_extractor.validation import ExtractionValidator
from tests.report_regressions._synthetic import (
    SyntheticSession,
    country,
    synthetic_meta,
    write_meta_only_save,
)


class SpySession(SyntheticSession):
    """SyntheticSession that records calls to verify narrow IPC queries."""

    def __init__(self, sections: dict, *, save_path: Path | None = None) -> None:
        super().__init__(sections)
        if save_path is not None:
            self._save_path = save_path
        self.iter_calls: list[str] = []
        self.get_entries_calls: list[tuple[str, list[str], list[str] | None]] = []
        self.contains_kv_calls: list[list[tuple[str, str]]] = []
        self.extract_sections_calls: list[list[str]] = []

    def extract_sections(self, sections: list[str]) -> dict:
        self.extract_sections_calls.append(list(sections))
        return super().extract_sections(sections)

    def iter_section(self, section: str, batch_size: int = 100, **options):
        self.iter_calls.append(section)
        yield from super().iter_section(section, batch_size=batch_size, **options)

    def get_entries(
        self, section: str, keys: list[str], fields: list[str] | None = None
    ) -> list[dict]:
        self.get_entries_calls.append((section, list(keys), list(fields) if fields else None))
        return super().get_entries(section, keys, fields=fields)

    def contains_kv(self, pairs: list[tuple[str, str]]) -> dict:
        self.contains_kv_calls.append(list(pairs))
        return super().contains_kv(pairs)


@contextlib.contextmanager
def _with_session(tmp_path: Path, sections: dict, *, meta: str | None = None):
    save_path = write_meta_only_save(
        tmp_path / "sample.sav",
        meta or synthetic_meta(version="Cygnus v4.5.3"),
    )
    sess = SpySession(sections, save_path=save_path)
    prev = getattr(rust_bridge._tls, "session", None)
    rust_bridge._tls.session = sess
    try:
        yield SaveExtractor(str(save_path)), sess, save_path
    finally:
        rust_bridge._tls.session = prev


# ---------------------------------------------------------------------------
# Linux save folders (XDG_DATA_HOME, Flatpak, Snap Steam)
# ---------------------------------------------------------------------------


def test_linux_user_dirs_include_xdg_flatpak_and_snap_steam(tmp_path, monkeypatch):
    home = tmp_path / "home"
    xdg_data = tmp_path / "custom-xdg-share"
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg_data))

    dirs = game_folders.user_dirs()
    assert dirs[0] == xdg_data / "Paradox Interactive" / "Stellaris"
    assert (
        home
        / ".var"
        / "app"
        / "com.valvesoftware.Steam"
        / "data"
        / "Paradox Interactive"
        / "Stellaris"
    ) in dirs
    assert (
        home
        / "snap"
        / "steam"
        / "common"
        / ".local"
        / "share"
        / "Paradox Interactive"
        / "Stellaris"
    ) in dirs


# ---------------------------------------------------------------------------
# Extractor accuracy fixes
# ---------------------------------------------------------------------------


def test_fallen_empire_archetypes_and_name_resolution(tmp_path):
    sections = {
        "player": [{"name": "Tester", "country": "0"}],
        "country": {
            "0": country(
                "United Earth",
                relations_manager={
                    "relation": [
                        {"owner": "0", "country": str(cid), "communications": "yes"}
                        for cid in (1, 2, 3, 4, 5)
                    ]
                },
            ),
            "1": {
                "type": "fallen_empire",
                "name": {"key": "Tebrid Archivists", "literal": "yes"},
                "ethos": {"ethic": "ethic_fanatic_materialist"},
            },
            "2": {
                "type": "fallen_empire",
                "name": {"key": "Caretaker Matrix", "literal": "yes"},
                "ethos": {"ethic": "ethic_gestalt_consciousness"},
                "government": {"authority": "auth_machine_intelligence"},
            },
            "3": {
                "type": "fallen_empire",
                "name": {"key": "Benevolent Watch", "literal": "yes"},
                "ethos": {"ethic": "ethic_fanatic_xenophile"},
            },
            "4": {
                "type": "awakened_fallen_empire",
                "name": {"key": "Awakened Watch", "literal": "yes"},
                "ethos": {"ethic": "ethic_fanatic_xenophile"},
            },
            "5": {
                "type": "fallen_empire",
                "name": {"key": "Ancient Hive", "literal": "yes"},
                "ethos": {"ethic": "ethic_gestalt_consciousness"},
                "government": {"authority": "auth_hive_mind"},
            },
        },
    }
    with _with_session(tmp_path, sections) as (ext, _, _):
        fe = ext.get_fallen_empires()

    by_id = {entry["country_id"]: entry for entry in fe["fallen_empires"]}
    assert by_id[1]["name"] == "Tebrid Archivists"
    assert by_id[1]["archetype"] == "Keepers of Knowledge"
    assert by_id[2]["name"] == "Caretaker Matrix"
    assert by_id[2]["archetype"] == "Ancient Caretakers"
    assert by_id[3]["archetype"] == "Enigmatic Observers"
    assert by_id[4]["archetype"] == "Benevolent Interventionists"
    assert by_id[5]["archetype"] == "Hive Fallen Empire"


def test_occupied_starbases_support_4x_and_legacy_orbital_station(tmp_path):
    sections = {
        "player": [{"name": "Tester", "country": "0"}],
        "country": {
            "0": country(
                "United Earth",
                fleets_manager={
                    "owned_fleets": [
                        {"fleet": "100", "ownership_status": "lost_control", "debtor": "1"},
                        {"fleet": "101", "ownership_status": "lost_control", "debtor": "1"},
                        {"fleet": "102", "ownership_status": "lost_control", "debtor": "1"},
                    ]
                },
            ),
            "1": country("Rival Empire"),
        },
        "war": {
            "10": {
                "name": {"key": "Border War", "literal": "yes"},
                "attackers": [{"country": "1"}],
                "defenders": [{"country": "0"}],
            }
        },
        "fleet": {
            # 4.x starbase fleet: ship_class=shipclass_starbase without orbital_station=yes
            "100": {
                "name": {"key": "Sol Station", "literal": "yes"},
                "ship_class": "shipclass_starbase",
                "movement_manager": {"coordinate": {"origin": "50"}},
            },
            # Legacy starbase fleet: orbital_station=yes
            "101": {
                "name": {"key": "Legacy Bastion", "literal": "yes"},
                "orbital_station": "yes",
                "movement_manager": {"coordinate": {"origin": "51"}},
            },
            # Combat fleet: should NOT be counted as an occupied starbase
            "102": {
                "name": {"key": "1st Fleet", "literal": "yes"},
                "civilian": "no",
                "military_power": "500",
            },
        },
        "galactic_object": {
            "50": {"name": {"key": "Sol", "literal": "yes"}, "starbase": "500"},
            "51": {"name": {"key": "Alpha", "literal": "yes"}, "starbase": "501"},
        },
    }
    with _with_session(tmp_path, sections) as (ext, _, _):
        wars = ext.get_wars()

    control = wars["wars"][0]["strategic_control"]
    assert control["our_starbase_assets_controlled_by_enemy_side"] == 2
    assert {s["system_name"] for s in control["our_systems_controlled_by_enemy_side"]} == {
        "Sol",
        "Alpha",
    }


def test_current_month_legacy_fallback_in_resources_and_budget(tmp_path):
    # Legacy save layout: income/expenses directly under budget (no current_month block)
    sections = {
        "player": [{"name": "Tester", "country": "0"}],
        "country": {
            "0": country(
                "United Earth",
                budget={
                    "income": {"planet_jobs": {"energy": "50", "trade": "12"}},
                    "expenses": {"ships": {"energy": "10", "trade": "3"}},
                },
            )
        },
    }
    with _with_session(tmp_path, sections) as (ext, _, _):
        resources = ext.get_resources()
        budget = ext.get_budget_breakdown()

    assert resources["net_monthly"]["energy"] == 40.0
    assert resources["net_monthly"]["trade"] == 9.0
    assert budget["by_resource"]["energy"]["net"] == 40.0
    assert budget["by_resource"]["energy"]["income_total"] == 50.0


def test_espionage_filters_to_player_owned_spy_networks(tmp_path):
    sections = {
        "player": [{"name": "Tester", "country": "0"}],
        "country": {
            # The player's own list of networks (as real saves write it) names one
            # whose spy_networks entry is missing here.
            "0": country("United Earth", espionage_manager={"spy_networks": ["10", "30"]}),
            "1": country("Rival", espionage_manager={"spy_networks": ["20"]}),
            "2": country("Third"),
        },
        "spy_networks": {
            "10": {"owner": "0", "target": "1"},
            "20": {"owner": "1", "target": "2"},
        },
        "espionage_operations": {
            "operations": {
                "100": {
                    "type": "operation_gather_information",
                    "spy_network": "10",
                    "target": {"id": "1"},
                    "days_left": "30",
                },
                "300": {
                    "type": "operation_sabotage_starbase",
                    "spy_network": "30",
                    "target": {"id": "2"},
                    "days_left": "60",
                },
                "200": {
                    "type": "operation_steal_technology",
                    "spy_network": "20",
                    "target": {"id": "2"},
                    "days_left": "45",
                },
            }
        },
    }
    with _with_session(tmp_path, sections) as (ext, _, _):
        player_only = ext.get_espionage()
        all_ops = ext.get_espionage(include_all=True)

    assert sorted(op["operation_id"] for op in player_only["operations"]) == ["100", "300"]
    by_id = {op["operation_id"]: op for op in player_only["operations"]}
    assert by_id["100"]["target_country_id"] == 1
    assert sorted(op["operation_id"] for op in all_ops["operations"]) == ["100", "200", "300"]


def test_species_template_variables_and_rights_name(tmp_path):
    game_names.use_names(GameNames({"SPECIES_FMT": "Neo-$1$", "ROOT_NAME": "Terran"}))
    sections = {
        "player": [{"name": "Tester", "country": "0"}],
        "country": {
            "0": country(
                "United Earth",
                founder_species_ref="1",
                species_rights=[
                    {
                        "species_index": "1",
                        "citizenship": "citizenship_full",
                        "living_standard": "living_normal",
                    }
                ],
            )
        },
        "species_db": {
            "1": {
                "name": {
                    "key": "SPECIES_FMT",
                    "variables": [{"key": "1", "value": {"key": "ROOT_NAME"}}],
                },
                "class": "HUM",
                "traits": {"trait": ["trait_adaptive"]},
            }
        },
    }
    try:
        with _with_session(tmp_path, sections) as (ext, _, _):
            names = ext._get_species_names()
            rights = ext.get_species_rights()
    finally:
        game_names.use_names(None)

    assert names["1"] == "Neo-Terran"
    assert rights["rights"][0]["species_name"] == "Neo-Terran"


def test_projects_baol_days_left_zero_and_active_key(tmp_path):
    sections = {
        "player": [{"name": "Tester", "country": "0"}],
        "country": {
            "0": country(
                "United Earth",
                flags={"baol_intro": "1", "baol_colony_1": "1", "inetian_1": "1"},
                events={
                    "special_project": [
                        {"id": "1", "project": "SPECIAL_PROJECT_ALPHA", "days_left": "0"},
                        {"id": "2", "project": "SPECIAL_PROJECT_BETA", "days_left": "15.0"},
                    ]
                },
            )
        },
    }
    with _with_session(tmp_path, sections) as (ext, _, _):
        projects = ext.get_special_projects()

    assert "baol" in projects["precursor_progress"]
    assert "inetian" in projects["precursor_progress"]
    assert projects["soonest_expiry_days"] == 0
    assert projects["active_projects"][0]["key"] == "SPECIAL_PROJECT_ALPHA"


def test_endgame_menace_relics_float_safe_and_defense_buildings(tmp_path):
    sections = {
        "player": [{"name": "Tester", "country": "0"}],
        "country": {
            "0": country(
                "United Earth",
                fleets_manager={"owned_fleets": [{"fleet": "500"}]},
                num_sapient_pops="123.5",
                used_naval_capacity="45.2",
                fleet_size="120.0",
                starbase_capacity="12.0",
                starbase_capacity_used="9.0",
                ascension_perks=["ap_cosmogenesis"],
                menace="4200.75",
                crisis_level="3.0",
                relics=["r_rubricator"],
                relic_cooldown="1800.0",
                last_activated_relic="r_rubricator",
                owned_armies=["1"],
            )
        },
        "ships": {"5000": {"fleet": "500"}},
        "galactic_object": {"10": {"name": {"key": "Sol", "literal": "yes"}, "starbases": ["5"]}},
        "starbase_mgr": {
            "starbases": {
                "5": {
                    "owner": "0",
                    "system": "10",
                    "station": "5000",
                    "level": "starbase_level_starhold",
                    "buildings": {"0": "nebula_refinery", "1": "target_uplink_computer"},
                    "modules": {"0": "gun_battery"},
                }
            }
        },
        "army": {
            "1": {
                "owner": "0",
                "type": "assault_army",
                "health": "250.5",
                "max_health": "300.0",
                "experience": "42.5",
            }
        },
        "leaders": {
            "10": {
                "country": "0",
                "class": "commander",
                "level": "4.0",
                "age": "55.0",
                "name": {
                    "full_names": {
                        "key": "%FIRST% %SECOND%",
                        "variables": [{"key": "2", "value": {"key": "Vance", "literal": "yes"}}],
                    }
                },
            }
        },
    }
    with _with_session(tmp_path, sections) as (ext, _, _):
        menace = ext.get_menace()
        relics = ext.get_relics()
        starbases = ext.get_starbases()
        armies = ext.get_armies()
        leaders = ext.get_leaders()

    assert menace["has_crisis_perk"] is True
    assert menace["crisis_path"] == "cosmogenesis"
    assert menace["menace_level"] == 4200
    assert menace["crisis_level"] == 3
    assert relics["activation_cooldown_days"] == 1800
    assert "nebula_refinery" not in starbases["starbases"][0]["defense_buildings"]
    assert "target_uplink_computer" in starbases["starbases"][0]["defense_buildings"]
    assert armies["count"] == 1
    assert leaders["leaders"][0]["name"] == "Vance"


def test_crisis_level_and_progress_come_from_the_path_the_player_chose(tmp_path):
    sections = {
        "player": [{"name": "Tester", "country": "0"}],
        "country": {
            "0": country(
                "United Earth",
                ascension_perks=["ap_cosmogenesis"],
                modules={"standard_economy_module": {"resources": {"advanced_logic": "4321"}}},
                crisis_progression={
                    "path": "cosmogenesis_path",
                    "level": ["crisis_cosmogenesis_level_1", "crisis_cosmogenesis_level_2"],
                },
            ),
        },
    }
    with _with_session(tmp_path, sections) as (ext, _, _):
        menace = ext.get_menace()

    assert menace["crisis_level"] == 2
    assert (menace["crisis_currency"], menace["menace_level"]) == ("advanced_logic", 4321)


def test_player_country_cache_is_keyed_by_player_id(tmp_path):
    sections = {
        "player": [{"name": "Tester", "country": "0"}],
        "country": {"0": country("Alpha"), "1": country("Beta")},
    }
    with _with_session(tmp_path, sections) as (ext, _, _):
        c0 = ext._get_player_country_entry(0)
        c1 = ext._get_player_country_entry(1)
    assert c0["name"]["key"] == "Alpha"
    assert c1["name"]["key"] == "Beta"


def test_claims_reuse_system_owner_map(tmp_path):
    sections = {
        "player": [{"name": "Tester", "country": "0"}],
        "country": {
            "0": country("United Earth"),
            "1": country("Rival", fleets_manager={"owned_fleets": [{"fleet": "100"}]}),
        },
        "ships": {"1000": {"fleet": "100"}},
        "starbase_mgr": {"starbases": {"10": {"owner": "1", "system": "55", "station": "1000"}}},
        "galactic_object": {
            "55": {
                "name": {"key": "Vega", "literal": "yes"},
                "starbases": ["10"],
                "claims": [{"owner": "0", "claims": "2"}],
            }
        },
    }
    with _with_session(tmp_path, sections) as (ext, _, _):
        claims = ext.get_claims()

    assert claims["player_claims_count"] == 1
    assert claims["player_claims"][0]["system_id"] == "55"
    assert claims["player_claims"][0]["system_name"] == "Vega"
    assert claims["player_claims"][0]["current_owner"] == 1
    assert claims["player_claims"][0]["strength"] == 2


# ---------------------------------------------------------------------------
# Spoiler-safe visibility baseline
# ---------------------------------------------------------------------------


def test_spoiler_safe_gating_across_diplomacy_megastructures_leviathans_geography_species_briefing(
    tmp_path,
):
    sections = {
        "player": [{"name": "Tester", "country": "0"}],
        "country": {
            "0": country(
                "United Earth",
                founder_species_ref="1",
                fleets_manager={"owned_fleets": [{"fleet": "100"}]},
                visited_objects=["10", "11"],
                surveyed=["100"],
                relations_manager={
                    "relation": [
                        {
                            "owner": "0",
                            "country": "1",
                            "communications": "yes",
                            "alliance": "yes",
                            "relation_current": "150",
                        },
                        {
                            "owner": "0",
                            "country": "2",
                            "contact": "yes",
                            "relation_current": "-50",
                            "pre_communications_name": {
                                "key": "%ADJ%",
                                "variables": [
                                    {
                                        "key": "1",
                                        "value": {
                                            "key": "Upsilon",
                                            "variables": [{"key": "1", "value": {"key": "Aliens"}}],
                                        },
                                    }
                                ],
                            },
                        },
                        {
                            "owner": "0",
                            "country": "3",
                            "communications": "yes",
                        },
                        {
                            "owner": "0",
                            "country": "4",
                            "communications": "no",
                        },
                        {
                            "owner": "0",
                            "country": "5",
                            "communications": "no",
                        },
                    ]
                },
                budget={
                    "current_month": {
                        "income": {"planet_jobs": {"energy": "10", "trade": "2"}},
                        "expenses": {"ships": {"energy": "20", "trade": "8"}},
                    }
                },
            ),
            "1": country(
                "Allied Republic",
                founder_species_ref="2",
                fleets_manager={"owned_fleets": [{"fleet": "101"}]},
            ),
            "2": country(
                "Secret Empire",
                founder_species_ref="3",
                fleets_manager={"owned_fleets": [{"fleet": "102"}]},
            ),
            "3": {
                "type": "fallen_empire",
                "name": {"key": "Known FE", "literal": "yes"},
                "ethos": {"ethic": "ethic_fanatic_materialist"},
            },
            "4": {
                "type": "fallen_empire",
                "name": {"key": "Hidden FE", "literal": "yes"},
                "ethos": {"ethic": "ethic_fanatic_spiritualist"},
            },
            "5": {
                "type": "dormant_marauders",
                "name": {"key": "Hidden Horde", "literal": "yes"},
            },
            "6": {
                "type": "guardian_dragon",
                "name": {"key": "NAME_Grand_Dragon"},
                "fleets_manager": {"owned_fleets": [{"fleet": "600"}]},
            },
            "7": {
                "type": "guardian_sphere",
                "name": {"key": "NAME_Infinity_Machine"},
                "fleets_manager": {"owned_fleets": [{"fleet": "700"}]},
            },
        },
        "fleet": {
            "600": {"movement_manager": {"coordinate": {"origin": "11"}}},
            "700": {"movement_manager": {"coordinate": {"origin": "99"}}},
        },
        "ships": {
            "1000": {"fleet": "100"},
            "1001": {"fleet": "101"},
            "1002": {"fleet": "102"},
        },
        "starbase_mgr": {
            "starbases": {
                "10": {
                    "owner": "0",
                    "system": "10",
                    "station": "1000",
                    "level": "starbase_level_starport",
                },
                "11": {
                    "owner": "1",
                    "system": "11",
                    "station": "1001",
                    "level": "starbase_level_starport",
                },
                "12": {
                    "owner": "2",
                    "system": "12",
                    "station": "1002",
                    "level": "starbase_level_starport",
                },
            }
        },
        "galactic_object": {
            "10": {
                "name": {"key": "Sol", "literal": "yes"},
                "starbases": ["10"],
                "hyperlane": [{"to": "11"}, {"to": "12"}],
            },
            "11": {
                "name": {"key": "Ally Border", "literal": "yes"},
                "starbases": ["11"],
                "hyperlane": [{"to": "10"}],
            },
            "12": {
                "name": {"key": "Uncontacted Border", "literal": "yes"},
                "starbases": ["12"],
                "hyperlane": [{"to": "10"}],
            },
            "99": {"name": {"key": "Far Nebula", "literal": "yes"}},
        },
        "megastructures": {
            "1": {
                "type": "dyson_sphere_ruined",
                "coordinate": {"origin": "10"},
            },
            "2": {
                "type": "science_nexus_ruined",
                "coordinate": {"origin": "99"},
            },
        },
        "species_db": {
            "1": {"name": {"key": "Human", "literal": "yes"}, "class": "HUM"},
            "2": {"name": {"key": "Vulcan", "literal": "yes"}, "class": "HUM"},
            "3": {"name": {"key": "Hidden Species", "literal": "yes"}, "class": "FUN"},
        },
    }

    with _with_session(tmp_path, sections) as (ext, _, _):
        diplomacy = ext.get_diplomacy()
        fe = ext.get_fallen_empires()
        khan = ext.get_great_khan()
        megas = ext.get_megastructures()
        levs = ext.get_leviathans()
        geo = ext.get_strategic_geography()
        species = ext.get_species_for_briefing(contacted_country_ids=[1])
        briefing = ext.get_complete_briefing()

    # Diplomacy gates uncontacted empires
    assert [r["country_id"] for r in diplomacy["relations"]] == [1, 3]
    assert diplomacy["empire_count"] == 2

    # Fallen empires gated on contact
    assert [entry["country_id"] for entry in fe["fallen_empires"]] == [3]

    # Dormant marauders gated on contact
    assert khan["marauders_present"] is False
    assert khan["marauder_count"] == 0

    # Ruined megastructures restricted to owned/visited/surveyed systems
    assert [m["id"] for m in megas["ruined_available"]] == ["1"]

    # Leviathans: no spoiler rewards, and unvisited guardian (system 99) hidden
    assert [g["type"] for g in levs["leviathans"]] == ["ether_drake"]
    assert "reward" not in levs["leviathans"][0]

    # Geography: uncontacted neighbor (2) listed under the game's pre-contact
    # name only, and the ally (1) is NOT in enemy_neighbors
    assert [
        (n["empire_name"], n["empire_id"], n["has_contact"], n["is_friendly"])
        for n in geo["border_neighbors"]
    ] == [("Allied Republic", 1, True, True), ("Upsilon Aliens", 2, False, False)]
    assert geo["chokepoints"][0]["enemy_neighbors"] == ["Upsilon Aliens"]
    assert geo["chokepoints"][0]["allied_neighbors"] == ["Allied Republic"]
    assert "Secret Empire" not in json.dumps(geo)

    # Species briefing omits galaxy_summary spoiler counts
    assert "galaxy_summary" not in species

    # Briefing: trade included in deficit tracking, no verbatim net_monthly duplicate in situation
    sit_econ = briefing["situation"]["economy"]
    assert sit_econ["resources_in_deficit"] == 2
    assert "trade" in sit_econ["deficit_resources"]
    assert "energy" in sit_econ["deficit_resources"]
    assert "net_monthly" not in sit_econ


def _border_sections(*, contacted: bool) -> dict:
    relation = {"owner": "0", "country": "2", "contact": "yes"}
    if contacted:
        relation["communications"] = "yes"
    return {
        "player": [{"name": "Tester", "country": "0"}],
        "country": {
            "0": country(
                "United Earth",
                fleets_manager={"owned_fleets": [{"fleet": "100"}]},
                visited_objects=["10"],
                relations_manager={"relation": [relation]},
            ),
            "2": country("Secret Empire", fleets_manager={"owned_fleets": [{"fleet": "102"}]}),
        },
        "ships": {"1000": {"fleet": "100"}, "1002": {"fleet": "102"}},
        "starbase_mgr": {
            "starbases": {
                "10": {"owner": "0", "system": "10", "station": "1000"},
                "12": {"owner": "2", "system": "12", "station": "1002"},
            }
        },
        "galactic_object": {
            "10": {
                "name": {"key": "Sol", "literal": "yes"},
                "starbases": ["10"],
                "coordinate": {"x": 0, "y": 0},
                "hyperlane": [{"to": "12"}],
            },
            "12": {
                "name": {"key": "Their Border", "literal": "yes"},
                "starbases": ["12"],
                "coordinate": {"x": 0, "y": 50},
                "hyperlane": [{"to": "10"}],
            },
        },
        "agreements": {},
    }


def _contact_sections(relation: dict | None = None, wars: dict | None = None) -> dict:
    """Three empires with contact tracking; none has recorded communications."""
    relations = [{"owner": "0", "country": cid} for cid in ("1", "2", "3")]
    relations[0].update(relation or {})
    return {
        "player": [{"name": "Tester", "country": "0"}],
        "country": {
            "0": country(
                "United Earth", visited_objects=[], relations_manager={"relation": relations}
            ),
            "1": country("Known Empire"),
            "2": country("Second Empire"),
            "3": country("Secret Empire"),
        },
        "war": wars or {},
    }


def _model_view(tmp_path, sections: dict) -> dict:
    from backend.core.model_briefing import build_model_briefing

    with _with_session(tmp_path, sections) as (ext, _, _):
        return build_model_briefing({"diplomacy": ext.get_diplomacy()})["diplomacy"]


@pytest.mark.parametrize("player_side", ["attackers", "defenders"])
def test_a_war_opponent_counts_as_met_without_communications(tmp_path, player_side):
    other_side = "defenders" if player_side == "attackers" else "attackers"
    wars = {
        "1": {
            player_side: [{"country": "0"}, {"country": "2"}],
            other_side: [{"country": "1"}],
        },
        # A war between others, and an ended war, say nothing about contact.
        "2": {"attackers": [{"country": "2"}], "defenders": [{"country": "3"}]},
        "3": "none",
    }

    diplomacy = _model_view(tmp_path, _contact_sections(wars=wars))

    [met] = diplomacy["relations"]
    assert (met["empire_name"], met["has_contact"]) == ("Known Empire", True)
    assert diplomacy["empire_count"] == 1
    assert "Secret Empire" not in json.dumps(diplomacy)


@pytest.mark.parametrize(
    ("relation", "met"),
    [
        ({"is_rival": "yes"}, True),
        ({"non_aggression_pledge": "yes"}, True),
        ({"migration_access": "yes"}, True),
        ({"truce": "7"}, True),
        ({"truce": "4294967295"}, False),
        ({"closed_borders": "yes"}, False),
        ({"is_rival": "no"}, False),
        ({}, False),
    ],
)
def test_a_diplomatic_tie_counts_as_met_without_communications(tmp_path, relation, met):
    relations = _model_view(tmp_path, _contact_sections(relation))["relations"]

    assert [r["empire_name"] for r in relations] == (["Known Empire"] if met else [])


def test_uncontacted_border_neighbor_is_listed_without_its_identity(tmp_path):
    from backend.core.events import compute_events

    # No pre_communications_name in the save: generic placeholder.
    with _with_session(tmp_path, _border_sections(contacted=False)) as (ext, _, _):
        before = ext.get_strategic_geography()
    with _with_session(tmp_path, _border_sections(contacted=True)) as (ext, _, _):
        after = ext.get_strategic_geography()

    [unknown] = before["border_neighbors"]
    assert unknown["empire_name"] == "Unknown Empire"
    assert unknown["has_contact"] is False
    assert before["chokepoints"][0]["enemy_neighbors"] == ["Unknown Empire"]
    assert "Secret Empire" not in json.dumps(before)

    [known] = after["border_neighbors"]
    assert (known["empire_name"], known["has_contact"]) == ("Secret Empire", True)

    def snapshot(geography: dict | None) -> dict:
        history = {"geography": geography} if geography else {}
        return {"meta": {"date": "2230.01.01"}, "history": history}

    # A newly visible border is reported, under the placeholder name...
    first = compute_events(
        prev=snapshot({"border_neighbors": []}),
        curr=snapshot(before),
        from_snapshot_id=1,
        to_snapshot_id=2,
    )
    new = [e.data["empire_name"] for e in first if e.event_type == "new_border_contact"]
    assert new == ["Unknown Empire"]

    # ...and making contact later reveals the name without a second "new neighbour".
    second = compute_events(
        prev=snapshot(before), curr=snapshot(after), from_snapshot_id=2, to_snapshot_id=3
    )
    assert not [e for e in second if e.event_type == "new_border_contact"]


# ---------------------------------------------------------------------------
# Cygnus breaking boundary, multilingual search aliases, mod safety
# ---------------------------------------------------------------------------


def test_cygnus_boundary_and_multilingual_search_aliases():
    assert set(BREAKING_SNAPSHOT_BOUNDARIES) == {(4, 5)}

    knowledge = load_game_knowledge("Cygnus v4.5.2")
    assert knowledge.status == "partial"
    assert knowledge.notes_only is True
    assert knowledge.loaded_through == "4.5.2"

    # Core English terms expand meaningfully
    for term in (
        "vassal",
        "subject",
        "federation",
        "crisis",
        "fallen",
        "megastructure",
        "espionage",
        "tradition",
        "ascension",
        "armor",
        "shield",
    ):
        assert len(_search_terms(term)) > 1

    # End-to-end retrieval for a Chinese trade question on Pegasus 4.4.6 finds Trade mechanics
    retrieved = build_game_knowledge_prompt(
        "Pegasus v4.4.6", purpose="advisor", topics="贸易作为市场货币怎么运作？"
    )
    assert "Trade" in retrieved


def test_modded_save_adds_mods_to_naval_cap_unresolved_families(tmp_path):
    sections = {
        "player": [{"name": "Tester", "country": "0"}],
        "country": {
            "0": country(
                "Modded Empire",
                used_naval_capacity="20",
                fleet_size="100",
            )
        },
    }
    meta = synthetic_meta(version="Cygnus v4.5.3", mods=["Gigastructural Engineering"])
    with _with_session(tmp_path, sections, meta=meta) as (ext, _, _):
        naval = ext.get_naval_capacity()

    assert "mods" in naval["analysis"]["unresolved_source_families"]


# ---------------------------------------------------------------------------
# Narrow IPC scans, Rust-session market/trade, bridge & hardening
# ---------------------------------------------------------------------------


def test_narrow_ipc_scans_for_ships_pop_jobs_leaders_wars_and_lgate(tmp_path):
    sections = {
        "player": [{"name": "Tester", "country": "0"}],
        "galaxy": {"lgate_enabled": "yes"},
        "country": {
            "0": country(
                "United Earth",
                fleets_manager={"owned_fleets": [{"fleet": "10"}]},
                owned_leaders=["50"],
                owned_planets=["1"],
                used_naval_capacity="10",
                fleet_size="50",
            )
        },
        "fleet": {
            "10": {
                "name": {"key": "1st Fleet", "literal": "yes"},
                "ships": ["100"],
                "military_power": "500",
                "civilian": "no",
            }
        },
        "ships": {"100": {"ship_design": "200", "fleet": "10"}},
        "ship_design": {"200": {"ship_size": "corvette", "name": "Alpha"}},
        "planets": {"planet": {"1": {"owner": "0", "pop_jobs": ["300"]}}},
        "pop_jobs": {
            "300": {"type": "soldier", "workforce": "100"},
            "999": {"type": "soldier", "workforce": "9000"},
        },
        "leaders": {
            "50": {"country": "0", "class": "commander", "level": "3"},
            "51": {"country": "0", "class": "scientist", "level": "1"},
        },
        "war": {
            "1": {
                "attackers": [{"country": "2"}],
                "defenders": [{"country": "3"}],
            }
        },
    }
    with _with_session(tmp_path, sections) as (ext, sess, _):
        comp = ext.get_fleet_composition()
        naval = ext.get_naval_capacity()
        leaders = ext.get_leaders()
        wars = ext.get_wars()
        lgate = ext.get_lgate_status()

    assert comp["fleet_count"] == 1
    assert comp["fleets"][0]["total_ships"] == 1
    assert comp["by_class_total"] == {"corvette": 1}
    assert leaders["count"] == 1
    assert wars["count"] == 0
    assert lgate["lgate_enabled"] is True
    assert naval["used"] == 10

    # None of the huge galaxy-wide sections were scanned via iter_section
    assert "ships" not in sess.iter_calls
    assert "ship_design" not in sess.iter_calls
    assert "leaders" not in sess.iter_calls
    assert "fleet" not in sess.iter_calls
    assert sess.contains_kv_calls == []

    # Targeted get_entries calls were issued with exact IDs
    entries_sections = [sec for sec, _, _ in sess.get_entries_calls]
    assert "ships" in entries_sections
    assert "ship_design" in entries_sections
    assert "pop_jobs" in entries_sections
    assert "leaders" in entries_sections


def test_market_and_trade_value_use_rust_session_without_gamestate(tmp_path):
    sections = {
        "player": [{"name": "Tester", "country": "0"}],
        "country": {
            "0": country(
                "Trade League",
                active_policies=[{"policy": "trade_policy", "selected": "trade_policy_default"}],
                trade_conversions={"energy": "0.5", "consumer_goods": "0.25"},
                budget={
                    "current_month": {
                        "income": {"trade_policy": {"energy": "25.0", "trade": "200.0"}},
                        "expenses": {},
                    }
                },
            )
        },
        "market": {
            "enabled": "yes",
            "country": "0",
            "id": ["0"],
            "galactic_market_access": ["1"],
            "fluctuations": ["0", "0.5", "0.25", "1.25"],
            "galactic_market_resources": ["0", "1", "1", "1"],
        },
    }
    with _with_session(tmp_path, sections) as (ext, _, _):
        market = ext.get_market()
        trade = ext.get_trade_value()

    assert ext._gamestate is None
    assert market["enabled"] is True
    assert market["galactic_market_host_country_id"] == 0
    assert market["player_has_galactic_access"] is True
    assert market["resources"]["minerals"]["fluctuation"] == 0.5
    assert trade["trade_policy"] == "trade_policy_default"
    assert trade["trade_policy_income"]["energy"] == 25.0
    assert trade["trade_value"] == 200.0


def test_colony_resolver_filters_player_colonies_first():
    colonies = {
        "10": {"owner": "0", "ship": "88"},
        "20": {"owner": "9", "ship": "99"},
    }
    carriers = candidate_carrier_ids(
        colonies,
        country={"controlled_colonies": ["10"]},
        player_id=0,
    )
    assert carriers == ["88"]


def test_rust_bridge_close_cleanup_drain_and_save_path_validation(tmp_path, monkeypatch):
    # 1. close() sends {"op": "close"} BEFORE marking _closed=True, and _cleanup closes pipes & waits after kill
    written: list[bytes] = []
    closed_pipes: list[str] = []

    class FakePipe:
        def __init__(self, name: str) -> None:
            self.name = name

        def write(self, data: bytes) -> int:
            written.append(data)
            return len(data)

        def flush(self) -> None:
            pass

        def close(self) -> None:
            closed_pipes.append(self.name)

    class StubbornProc:
        def __init__(self) -> None:
            self.stdin = FakePipe("stdin")
            self.stdout = FakePipe("stdout")
            self.stderr = FakePipe("stderr")
            self.killed = False
            self.wait_calls = 0
            self.terminated = False

        def poll(self):
            return None if not self.killed else -9

        def terminate(self):
            self.terminated = True

        def kill(self):
            self.killed = True

        def wait(self, timeout=None):
            self.wait_calls += 1
            if not self.killed:
                raise subprocess.TimeoutExpired("parser", timeout or 1)
            return -9

    sess = object.__new__(rust_bridge.RustSession)
    sess._save_path = tmp_path / "a.sav"
    sess._timeout = 0.05
    sess._proc = StubbornProc()
    sess._closed = False
    sess._in_stream = False
    sess._response_queue = queue.Queue()
    sess._stderr_lines = []
    sess._reader_thread = None
    sess._stderr_thread = None

    sess.close()
    assert any(b'"op":"close"' in chunk.replace(b" ", b"") for chunk in written)
    assert sess._closed is True
    assert sess._proc.killed is True
    assert sess._proc.wait_calls >= 3  # close wait + terminate wait + post-kill wait
    assert set(closed_pipes) == {"stdin", "stdout", "stderr"}

    # 2. _drain_stream poisons and closes the session on timeout
    sess2 = object.__new__(rust_bridge.RustSession)
    sess2._save_path = tmp_path / "a.sav"
    sess2._timeout = 0.01
    sess2._proc = None
    sess2._closed = False
    sess2._in_stream = True
    sess2._response_queue = queue.Queue()
    sess2._stderr_lines = []
    sess2._reader_thread = None
    sess2._stderr_thread = None

    with pytest.raises(rust_bridge.ParserError, match="desynchronized"):
        sess2._drain_stream()
    assert sess2._closed is True

    # 3. extract_sections & iter_section_entries check save_path before reusing thread-local session
    save_a = tmp_path / "a.sav"
    save_b = tmp_path / "b.sav"
    save_a.write_bytes(b"")
    save_b.write_bytes(b"")
    fake_active = SpySession({"galaxy": {"from": "a"}}, save_path=save_a)
    spawned_calls: list[Path] = []
    monkeypatch.setattr(
        rust_bridge,
        "_spawn_extract_sections",
        lambda path, secs: (spawned_calls.append(Path(path)), {"galaxy": {"from": "b"}})[1],
    )
    prev = getattr(rust_bridge._tls, "session", None)
    rust_bridge._tls.session = fake_active
    try:
        assert rust_bridge.extract_sections(save_a, ["galaxy"]) == {"galaxy": {"from": "a"}}
        assert rust_bridge.extract_sections(save_b, ["galaxy"]) == {"galaxy": {"from": "b"}}
    finally:
        rust_bridge._tls.session = prev
    assert spawned_calls == [save_b]


def test_spawn_iter_section_entries_cleans_up_on_early_break(tmp_path, monkeypatch):
    save_file = tmp_path / "s.sav"
    save_file.write_bytes(b"")
    fake_bin = tmp_path / "stellaris-parser"
    fake_bin.write_bytes(b"")

    terminated = {"called": False}

    class FakePopen:
        def __init__(self, *args, **kwargs):
            self.stdout = io.BytesIO(b'{"key":"1","value":{"a":1}}\n{"key":"2","value":{"a":2}}\n')
            self.stderr = io.BytesIO(b"progress log\n")
            self.returncode = None

        def poll(self):
            return self.returncode

        def terminate(self):
            terminated["called"] = True
            self.returncode = -15

        def wait(self, timeout=None):
            if self.returncode is None:
                self.returncode = 0
            return self.returncode

        def kill(self):
            self.returncode = -9

    monkeypatch.setattr(rust_bridge, "_get_binary_path", lambda: fake_bin)
    monkeypatch.setattr(subprocess, "Popen", FakePopen)

    gen = rust_bridge._spawn_iter_section_entries(save_file, "country")
    first = next(gen)
    gen.close()

    assert first == ("1", {"a": 1})
    assert terminated["called"] is True


def test_hardening_meta_size_guard_and_escape_safe_mod_names(tmp_path, monkeypatch):
    # Decompression size guard rejects oversized meta files
    big_save = tmp_path / "big_meta.sav"
    with zipfile.ZipFile(big_save, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("meta", "x" * 2048)
        zf.writestr("gamestate", "")
    monkeypatch.setattr(base_mod, "_MAX_META_BYTES", 512)
    with pytest.raises(ValueError, match="exceeds maximum allowed size"):
        SaveExtractor(str(big_save))

    # Escape and brace-safe mod name parsing
    mod_save = tmp_path / "mods_tricky.sav"
    tricky_meta = (
        'version="Cygnus v4.5.3"\n'
        'name="Empire"\n'
        'mods={\n\t"Gigastructures {4.5}"\n\t"The \\"Best\\" Mod"\n}\n'
    )
    write_meta_only_save(mod_save, tricky_meta)
    meta = SaveExtractor(str(mod_save)).get_metadata()
    assert meta["mods"] == ["Gigastructures {4.5}", 'The "Best" Mod']


@pytest.mark.skipif(
    sys.platform == "win32", reason="Proton Z:/ POSIX paths require a POSIX filesystem"
)
def test_hardening_proton_mod_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    mod_dir = tmp_path / "workshop" / "mod_z"
    mod_dir.mkdir(parents=True)
    drive_c = tmp_path / "compatdata" / "281990" / "pfx" / "drive_c"
    user_dir = drive_c / "users" / "steamuser" / "Documents" / "Paradox Interactive" / "Stellaris"
    local_mod = user_dir / "mod" / "local_mod"
    local_mod.mkdir(parents=True)

    assert _resolve_mod_path(f"Z:{mod_dir.as_posix()}", user_dir) == mod_dir
    # On a case-insensitive filesystem (macOS APFS) the Wine "C:\\Users" spelling
    # exists as-is and may be returned instead of "users"; compare the directory
    # actually reached rather than its spelling.
    resolved_local = _resolve_mod_path(
        "C:\\Users\\steamuser\\Documents\\Paradox Interactive\\Stellaris\\mod\\local_mod",
        user_dir,
    )
    assert resolved_local is not None and resolved_local.samefile(local_mod)

    (user_dir / "mod" / "z.mod").write_text(f'path="Z:{mod_dir.as_posix()}"\n')
    (user_dir / "dlc_load.json").write_text(json.dumps({"enabled_mods": ["mod/z.mod"]}))
    assert _enabled_mod_dirs(user_dir) == (mod_dir,)


def test_hardening_game_names_regex_quotes_and_disk_cache(tmp_path, monkeypatch):
    # Escaped quote + quoted trailing comments + length filter + disk cache invalidation
    game_dir = tmp_path / "Stellaris"
    loc = game_dir / "localisation" / "english"
    loc.mkdir(parents=True)
    yml = loc / "test_l_english.yml"
    yml.write_text(
        f"l_english:\n"
        f' tricky:0 "Say \\"#1\\" now" # trailing comment\n'
        f' inner_quote:0 "The "Old" Guard" # trailing comment\n'
        f' quoted_comment:0 "Name" # the "old" name\n'
        f' sol_comment:0 "Sol" # formerly "Terra"\n'
        f' trailing_quote_comment:0 "EndQuote" # "\n'
        f' trailing_slash:0 "Path ends in \\"\n'
        f' mod_evicted:0 "Short Vanilla"\n'
        f' too_long:0 "{"A" * 250}"\n',
        encoding="utf-8-sig",
    )
    scanned = read_localisation(game_dir, "english", max_length=160)
    assert scanned == {
        "tricky": 'Say \\"#1\\" now',
        "inner_quote": 'The "Old" Guard',
        "quoted_comment": "Name",
        "sol_comment": "Sol",
        "trailing_quote_comment": "EndQuote",
        "trailing_slash": "Path ends in \\",
        "mod_evicted": "Short Vanilla",
    }

    mod_dir = tmp_path / "mod_override"
    mod_loc = mod_dir / "localisation" / "english"
    mod_loc.mkdir(parents=True)
    (mod_loc / "override_l_english.yml").write_text(
        f'l_english:\n mod_evicted:0 "{"B" * 250}"\n',
        encoding="utf-8-sig",
    )

    cache_dir = tmp_path / "names-cache"
    monkeypatch.setenv("STELLARIS_GAME_NAMES_CACHE_DIR", str(cache_dir))
    install = GameInstall(
        game_dir=game_dir,
        version="Cygnus v4.5.3",
        language="english",
        mod_dirs=(mod_dir,),
    )
    names1 = GameNames.from_install(install)
    assert names1.name("tricky") == 'Say "#1" now'
    assert names1.name("quoted_comment") == "Name"
    assert names1.name("sol_comment") == "Sol"
    assert names1.name("trailing_quote_comment") == "EndQuote"
    assert names1.name("too_long") is None
    assert names1.name("mod_evicted") is None
    cache_files = list(cache_dir.glob("*.json"))
    assert cache_files

    # Cache hit skips _read_localisation_into
    monkeypatch.setattr(
        game_names,
        "_read_localisation_into",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should hit disk cache")),
    )
    names2 = GameNames.from_install(install)
    assert names2.name("tricky") == 'Say "#1" now'

    # A changed entry in the cache file is rejected cleanly
    stored = cache_files[0].read_bytes()
    assert b'"EndQuote"' in stored
    cache_files[0].write_bytes(stored.replace(b'"EndQuote"', b"1234567890"))
    monkeypatch.undo()
    monkeypatch.setenv("STELLARIS_GAME_NAMES_CACHE_DIR", str(cache_dir))
    names_rebuilt = GameNames.from_install(install)
    assert names_rebuilt.name("tricky") == 'Say "#1" now'
    assert names_rebuilt.name("trailing_quote_comment") == "EndQuote"

    # Modifying the yml invalidates the cache
    yml.write_text('l_english:\n tricky:0 "Updated #2 Name"\n', encoding="utf-8-sig")
    names3 = GameNames.from_install(install)
    assert names3.name("tricky") == "Updated #2 Name"


def test_hardening_save_loader_stored_names_validation_and_qa_export(tmp_path, monkeypatch):
    # save_loader skips .venv / node_modules / target and deep repo trees
    (tmp_path / "top.sav").write_bytes(b"")
    (tmp_path / "empire").mkdir()
    (tmp_path / "empire" / "autosave.sav").write_bytes(b"")
    (tmp_path / ".venv" / "pkg").mkdir(parents=True)
    (tmp_path / ".venv" / "pkg" / "hidden.sav").write_bytes(b"")
    (tmp_path / "a" / "b" / "c" / "d").mkdir(parents=True)
    (tmp_path / "a" / "b" / "c" / "nested_ok.sav").write_bytes(b"")
    (tmp_path / "a" / "b" / "c" / "d" / "too_deep.sav").write_bytes(b"")

    found_names = {entry["name"] for entry in save_loader.find_all_saves([tmp_path])}
    assert found_names == {"top", "autosave", "nested_ok"}

    # stored_names guards against modulus=0 and base=0 ZeroDivisionError
    assert stored_names._rule_applies("%0+1", 5) is False
    assert stored_names._digits("(0:a b c)", 5) is None

    # validation._get_raw_war_participants handles nested braces across multiple participants
    war_section = """
\t0=
\t{
\t\tattackers=
\t\t{
\t\t\t{
\t\t\t\tcountry=0
\t\t\t\twar_goal={ type="wg_conquest" }
\t\t\t}
\t\t\t{
\t\t\t\tcountry=4
\t\t\t}
\t\t}
\t\tdefenders=
\t\t{
\t\t\t{
\t\t\t\tcountry=1
\t\t\t}
\t\t\t{
\t\t\t\tcountry=2
\t\t\t}
\t\t\t{
\t\t\t\tcountry=3
\t\t\t}
\t\t}
\t}
"""
    validator = object.__new__(ExtractionValidator)
    attackers, defenders = validator._get_raw_war_participants(war_section, 0)
    assert attackers == [0, 4]
    assert defenders == [1, 2, 3]

    # qa_export.run_full_export uses thread-local player_override instead of mutating os.environ
    monkeypatch.delenv("STELLARIS_PLAYER_NAME", raising=False)
    monkeypatch.delenv("STELLARIS_PLAYER_COUNTRY_ID", raising=False)
    observed_env: dict[str, str | None] = {}

    class FakeExtractor:
        def __init__(self, path):
            self.path = path

        def get_player_empire_id(self):
            observed_env["env_id"] = os.environ.get("STELLARIS_PLAYER_COUNTRY_ID")
            observed_env["env_name"] = os.environ.get("STELLARIS_PLAYER_NAME")
            with player_override():
                return 7

        def get_player_empire_name(self):
            return "Overridden"

        def is_multiplayer_save(self):
            return True

        def get_metadata(self):
            return {"ok": True}

    @contextlib.contextmanager
    def fake_session(path):
        yield SimpleNamespace(extract_sections=lambda secs: {})

    import stellaris_save_extractor.extractor as extractor_mod

    monkeypatch.setattr(rust_bridge, "session", fake_session)
    monkeypatch.setattr(extractor_mod, "SaveExtractor", FakeExtractor)

    save_path = write_meta_only_save(tmp_path / "qa.sav", synthetic_meta())
    export = qa_export.run_full_export(
        save_path,
        include_audit=False,
        player_name="Commander",
        player_country_id=7,
        methods=[("get_metadata", {})],
        raw_sections=[],
    )
    assert export["metadata"]["override_player_country_id"] == 7
    assert observed_env == {"env_id": None, "env_name": None}
    assert "STELLARIS_PLAYER_NAME" not in os.environ
    assert "STELLARIS_PLAYER_COUNTRY_ID" not in os.environ


def test_rust_session_recv_and_stream_header_timeout_closes_session():
    sess = object.__new__(rust_bridge.RustSession)
    sess._save_path = Path("dummy.sav")
    sess._timeout = 0.01
    sess._proc = None
    sess._closed = False
    sess._poisoned = False
    sess._in_stream = False
    sess._response_queue = queue.Queue()
    sess._stderr_lines = []
    sess._reader_thread = None
    sess._stderr_thread = None

    with pytest.raises(rust_bridge.ParserError, match="timed out"):
        sess._recv()
    assert sess._closed is True

    # iter_section timeout on stream header closes the session as well
    sess_header = object.__new__(rust_bridge.RustSession)
    sess_header._save_path = Path("dummy.sav")
    sess_header._timeout = 0.01
    sess_header._proc = None
    sess_header._closed = False
    sess_header._poisoned = False
    sess_header._in_stream = False
    sess_header._response_queue = queue.Queue()
    sess_header._stderr_lines = []
    sess_header._reader_thread = None
    sess_header._stderr_thread = None
    sess_header._send = lambda req: None

    with pytest.raises(rust_bridge.ParserError, match="timed out"):
        next(sess_header.iter_section("country", timeout=0.01))
    assert sess_header._closed is True


def test_leviathans_defeated_and_system_visibility(tmp_path, monkeypatch):
    with _with_session(
        tmp_path,
        {
            "country": {
                "0": {
                    **country(name="Player Empire"),
                    # Country omits visited_objects/surveyed/intel_manager/relations_manager
                },
                "10": {
                    "name": "Ether Drake",
                    "type": "guardian_dragon",
                    "fleets_manager": {"owned_fleets": [{"fleet": 50}]},
                },
                "11": {
                    "name": "Dimensional Horror",
                    "type": "guardian_horror",
                    "fleets_manager": {"owned_fleets": [{"fleet": 51}]},
                },
                "12": {
                    "name": "Stellarite Devourer",
                    "type": "guardian_stellarite",
                    "starting_system": 1,
                    "fleets_manager": {"owned_fleets": []},
                },
                "13": {
                    "name": "Enigmatic Fortress",
                    "type": "guardian_fortress",
                    "starting_system": 2,
                    "fleets_manager": {"owned_fleets": []},
                },
                # Like real space-fauna countries: no starting_system, and once
                # its last fleet dies no relation with the player remains.
                "14": {
                    "name": "Space Amoeba",
                    "type": "amoeba",
                    "fleets_manager": {"owned_fleets": []},
                },
                "15": {
                    "name": "Crystalline Entities",
                    "type": "crystal",
                    "fleets_manager": {"owned_fleets": [{"fleet": 52}]},
                },
            },
            "fleet": {
                "50": {"movement_manager": {"coordinate": {"origin": 1}}},
                "51": {"movement_manager": {"coordinate": {"origin": 2}}},
                "52": {"movement_manager": {"coordinate": {"origin": 2}}},
            },
            "galactic_object": {
                "1": {"name": "Visited System", "visited_by": [0]},
                "2": {"name": "Hidden System"},
            },
        },
    ) as (extractor, _, _):
        monkeypatch.setattr(extractor, "get_player_empire_id", lambda: 0)

        # System-level visited_by enables visibility gating without country keys:
        # alive guardian in visited system (Ether Drake) and defeated guardian in
        # visited system (Stellarite) appear; alive guardian (Dimensional Horror)
        # and defeated guardian (Enigmatic Fortress) in unvisited systems stay hidden.
        # A defeated kind with no recorded home (Space Amoeba) leaves nothing to
        # locate, so it is still reported; a living one never seen stays hidden.
        levs = extractor.get_leviathans()
        by_type = {entry["type"]: entry for entry in levs["leviathans"]}
        assert by_type["ether_drake"]["status"] == "alive"
        assert by_type["stellarite"]["status"] == "defeated"
        assert by_type["amoeba"]["status"] == "defeated"
        assert "dimensional_horror" not in by_type
        assert "enigmatic_fortress" not in by_type
        assert "crystal" not in by_type
        assert levs["defeated_count"] == 2
        assert levs["alive_count"] == 1


def test_untracked_megastructures_keeps_ruined(tmp_path, monkeypatch):
    with _with_session(
        tmp_path,
        {
            "country": {"0": country(name="Player Empire")},
            "megastructures": {
                "1": {
                    "type": "ring_world_ruined",
                    "owner": "4294967295",
                    "coordinate": {"origin": 9},
                }
            },
            "galactic_object": {"9": {"name": "Far Star"}},
            "starbase_mgr": {"starbases": {}},
        },
    ) as (extractor, _, _):
        monkeypatch.setattr(extractor, "get_player_empire_id", lambda: 0)
        megas = extractor.get_megastructures()
        assert len(megas["ruined_available"]) == 1


def test_cross_save_session_isolation(tmp_path, monkeypatch):
    save_a = write_meta_only_save(tmp_path / "a.sav", synthetic_meta(name="Empire A"))
    save_b = write_meta_only_save(tmp_path / "b.sav", synthetic_meta(name="Empire B"))

    sess_a = SpySession(
        {"planets": {"planet": {"1": {"name": "Planet From Save A"}}}},
        save_path=save_a,
    )
    sess_b = SpySession(
        {"planets": {"planet": {"1": {"name": "Planet From Save B"}}}},
        save_path=save_b,
    )

    active = {"sess": sess_a}
    monkeypatch.setattr(rust_bridge, "_get_active_session", lambda: active["sess"])
    monkeypatch.setattr(base_mod, "_get_active_session", lambda: active["sess"])
    monkeypatch.setattr(
        base_mod,
        "extract_sections",
        lambda path, secs: (
            sess_b.extract_sections(secs) if Path(path) == save_b else sess_a.extract_sections(secs)
        ),
    )

    ext_b = SaveExtractor(str(save_b))
    # While Save A's session is active, Save B must NOT cache Save A's planet names.
    assert ext_b._get_planet_names_map()["1"] == "Planet From Save B"

    active["sess"] = sess_b
    assert ext_b._get_planet_names_map()["1"] == "Planet From Save B"


def test_economy_single_record_claims_sectors_and_chokepoint_tiebreak(tmp_path, monkeypatch):
    with _with_session(
        tmp_path,
        {
            "country": {
                "0": country(name="Player Empire"),
                "2": {
                    **country(name="Neighbor"),
                    "founder_species_ref": 100,
                },
            },
            "species_db": {
                "10": {"class": "HUM", "name": "Human"},
                "100": {"class": "ART", "name": "Secret Alien"},
            },
            "market": {
                "enabled": "yes",
                "id": [0],
                "fluctuations": [10.0],
                "galactic_market_resources": [1],
                "galactic_market_access": [1],
                "resources_bought": {"country": 0, "amount": [42]},
                "resources_sold": {"country": 0, "amount": [7]},
                "internal_market_fluctuations": {"country": 0, "resources": {"minerals": 12}},
            },
            "starbase_mgr": {"starbases": {}},
            "galactic_object": {
                "10": {
                    "name": "Border System",
                    "hyperlane": [{"to": 20}],
                    "claims": [{"owner": 2}],
                },
                "20": {"name": "Neighbor Core", "hyperlane": [{"to": 10}], "claims": []},
                "30": {"name": "Tie B", "hyperlane": [{"to": 40}]},
                "31": {"name": "Tie A", "hyperlane": [{"to": 41}]},
                "40": {"name": "Unowned 40", "hyperlane": [{"to": 30}]},
                "41": {"name": "Unowned 41", "hyperlane": [{"to": 31}]},
            },
            "sectors": {
                "1": {"owner": 0, "systems": [10]},
                "2": {"owner": 2, "systems": [20]},
            },
            "agreements": {},
        },
    ) as (ext, _, _):
        monkeypatch.setattr(ext, "get_player_empire_id", lambda: 0)

        # Single-record market dicts parse bought/sold volumes and internal fluctuations
        market = ext.get_market()
        assert market["resources"]["energy"]["player_bought"] == 42
        assert market["resources"]["energy"]["player_sold"] == 7
        assert market["internal_market_fluctuations"] == {"minerals": 12}

        # Partial starbase map (unrelated system 99) still backfills system 10 from sectors for claims
        ext._system_owner_map_cache = {"99": 2}
        claims = ext.get_claims()
        assert claims["claims_against_count"] == 1

        # Chokepoints use system_id tie-breaker deterministically (30 before 31)
        ext._system_owner_map_cache = {"30": 0, "31": 0, "40": 2, "41": 2}
        geos = ext.get_strategic_geography()
        assert [c["system_id"] for c in geos["chokepoints"]] == [30, 31]


def test_briefing_zero_contacts_species_gate(tmp_path, monkeypatch):
    with _with_session(
        tmp_path,
        {
            "country": {
                "0": {
                    **country(name="Player Empire"),
                    "founder_species_ref": 10,
                    "intel_manager": {},
                    "relations_manager": {"relation": [{"owner": 0, "country": 2}]},
                },
                "2": {
                    **country(name="Uncontacted Empire"),
                    "founder_species_ref": 100,
                },
            },
            "species_db": {
                "10": {"class": "HUM", "name": "Human"},
                "100": {"class": "ART", "name": "Secret Alien"},
            },
        },
    ) as (ext, _, _):
        monkeypatch.setattr(ext, "get_player_empire_id", lambda: 0)
        monkeypatch.setattr(
            ext, "get_metadata", lambda: {"name": "Player Empire", "date": "2201.01.01"}
        )
        monkeypatch.setattr(ext, "get_player_status", lambda: {})
        monkeypatch.setattr(ext, "get_empire_identity", lambda: {"empire_name": "Player Empire"})
        monkeypatch.setattr(ext, "get_active_policies", lambda: {})
        monkeypatch.setattr(ext, "get_resources", lambda: {})
        monkeypatch.setattr(ext, "get_nomad_economy", lambda: {})
        monkeypatch.setattr(
            ext,
            "get_diplomacy",
            lambda: {"relations": [{"country_id": 2, "empire_name": "Uncontacted Empire"}]},
        )
        monkeypatch.setattr(ext, "get_fallen_empires", lambda: {"fallen_empires": [], "count": 0})
        monkeypatch.setattr(ext, "get_crisis_status", lambda: {"active": False})
        monkeypatch.setattr(ext, "get_wars", lambda: {"wars": [], "count": 0})
        monkeypatch.setattr(ext, "_build_situation_from_data", lambda *a: {})
        for name in (
            "get_planets",
            "get_starbases",
            "get_leaders",
            "get_technology",
            "get_fleets",
            "get_naval_capacity",
            "get_megastructures",
            "get_species_rights",
            "get_claims",
            "get_armies_summary",
            "get_lgate_status",
            "get_menace",
            "get_great_khan",
            "get_special_projects",
            "get_leviathans",
            "get_ascension_perks",
            "get_traditions",
            "get_galactic_community",
            "get_federation_details",
        ):
            monkeypatch.setattr(ext, name, lambda: {})

        briefing = ext.get_complete_briefing()
        assert briefing["species"]["known_empire_species"] == []


def test_save_depth3_and_iter_wait_timeout_reaps(tmp_path, monkeypatch):
    deep_dir = tmp_path / "a" / "b" / "c"
    deep_dir.mkdir(parents=True)
    nested_sav = deep_dir / "deep_latest.sav"
    nested_sav.write_bytes(b"")
    assert save_loader.find_most_recent_save_in_directory(tmp_path) == nested_sav

    fake_bin = tmp_path / "stellaris-parser"
    fake_bin.write_text("#!/bin/sh\n")
    monkeypatch.setattr(rust_bridge, "_get_binary_path", lambda: fake_bin)

    class HangingProc:
        def __init__(self):
            self.stdout = io.BytesIO(b'{"key":"0","value":{"ok":true}}\n')
            self.stderr = io.BytesIO(b"")
            self.returncode = 0
            self.terminated = False
            self.killed = False
            self._alive = True

        def poll(self):
            return None if self._alive else self.returncode

        def wait(self, timeout=None):
            if not self.terminated and timeout == 5:
                raise subprocess.TimeoutExpired(cmd="parser", timeout=5)
            self._alive = False
            self.returncode = 0
            return 0

        def terminate(self):
            self.terminated = True

        def kill(self):
            self.killed = True

    hanging = HangingProc()
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: hanging)
    entries = list(rust_bridge._spawn_iter_section_entries(nested_sav, "country"))
    assert entries == [("0", {"ok": True})]
    assert hanging.terminated is True


def test_newest_save_needs_no_path_lookup_per_file(tmp_path, monkeypatch):
    for campaign in range(3):
        folder = tmp_path / f"campaign_{campaign}"
        folder.mkdir()
        for month in range(1, 4):
            save = folder / f"autosave_{month}.SAV"
            save.write_bytes(b"")
            os.utime(save, (1000 * campaign + month, 1000 * campaign + month))
    (tmp_path / "campaign_2" / "folder.sav").mkdir()

    looked_up = []
    original = Path.stat

    def recording_stat(self, **kwargs):
        looked_up.append(self)
        return original(self, **kwargs)

    monkeypatch.setattr(Path, "stat", recording_stat)
    newest = save_loader.find_most_recent_save_in_directory(tmp_path)

    assert newest == tmp_path / "campaign_2" / "autosave_3.SAV"
    assert isinstance(newest, Path)
    assert [path for path in looked_up if path.suffix.lower() == ".sav"] == []
