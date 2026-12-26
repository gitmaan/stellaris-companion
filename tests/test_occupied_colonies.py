"""Colonies held by the other side of a war still belong to their owner.

From 4.4 a country lists the colonies it owns in ``owned_planets`` and those it holds
in ``controlled_colonies``, which includes occupied enemy colonies. Reading the second
list gave the player enemy colonies and pops, and made a settled empire that occupied
an Arkship look like a Nomad.
"""

from __future__ import annotations

import json
import queue
import zipfile

import pytest

GAMESTATE = """version="Corona Borealis v4.6.2"
date="2300.01.01"
player={ { name="tester" country=0 } }
country={
	0={
		type="default"
		name={ key="Settlers" literal=yes }
		capital=10
		owned_planets={ 10 11 }
		controlled_colonies={ 10 20 }
		controlled_planets={ 1 }
	}
	1={
		type="default"
		name={ key="Wanderers" literal=yes }
		is_nomadic=yes
		capital=20
		owned_planets={ 20 }
		controlled_colonies={ 11 }
	}
}
colony={
	10={ carrier={ type=planet reference=1 } num_sapient_pops=1000 stability=70 }
	11={ carrier={ type=planet reference=2 } num_sapient_pops=500 stability=20 }
	20={ carrier={ type=ship reference=1 } num_sapient_pops=9000 stability=50 }
}
pop_groups={
	1={ key={ species=0 category="worker" } planet=10 size=1000 }
	2={ key={ species=0 category="worker" } planet=11 size=500 }
	3={ key={ species=0 category="worker" } planet=20 size=9000 }
}
planets={ planet={
	1={
		name={ key="Home" literal=yes } planet_class="pc_ocean" owner=0 controller=0
		coordinate={ x=0 y=0 origin=100 }
	}
	2={
		name={ key="Frontier" literal=yes } planet_class="pc_desert" owner=0 controller=1
		coordinate={ x=0 y=0 origin=101 }
	}
} }
ships={
	1={ name={ key="Ark" literal=yes } fleet=5 coordinate={ x=0 y=0 origin=200 } }
}
galactic_object={
	100={ name={ key="Home System" literal=yes } }
	101={ name={ key="Frontier System" literal=yes } }
	200={ name={ key="Ark System" literal=yes } }
}
war={
	0={
		name={ key="Test War" literal=yes }
		start_date="2299.01.01"
		attackers={ { country=0 call_type=primary } }
		defenders={ { country=1 call_type=primary } }
		attacker_war_goal={ type="wg_conquest" }
	}
}
"""


def _ingest_gamestate(tmp_path, gamestate: str) -> dict:
    pytest.importorskip("stellaris_companion.rust_bridge")
    from backend.core.ingestion_worker import _process_main

    path = tmp_path / "war.sav"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("gamestate", gamestate.encode("utf-8"))
        archive.writestr("meta", b'version="Corona Borealis v4.6.2"\nname="tester"\n')
    results: queue.Queue = queue.Queue()
    _process_main({"tier": "t2", "save_path": str(path), "requested_at": 0.0}, results)
    result = results.get_nowait()
    assert result["ok"], result
    return json.loads(result["payload"]["briefing_json"])


@pytest.fixture(scope="module")
def briefing(tmp_path_factory):
    return _ingest_gamestate(tmp_path_factory.mktemp("save"), GAMESTATE)


def test_only_owned_colonies_count_as_the_players(briefing):
    territory = briefing["territory"]
    assert [planet["name"] for planet in territory["planets"]["planets"]] == ["Home", "Frontier"]
    assert territory["planets"]["total_pops"] == 1500
    assert territory["colonies"]["total_count"] == 2
    assert briefing["economy"]["pop_statistics"]["total_pops"] == 1500


def test_an_own_colony_held_by_the_enemy_is_marked(briefing):
    home, frontier = briefing["territory"]["planets"]["planets"]
    assert "occupied_by_enemy" not in home
    assert frontier["occupied_by_enemy"] is True


def test_occupying_an_arkship_does_not_make_the_player_a_nomad(briefing):
    assert briefing["identity"]["is_nomadic"] is False
    assert "nomad" not in briefing


def test_an_occupied_arkship_capital_is_located_by_its_ship(briefing):
    [war] = briefing["military"]["wars"]["wars"]
    [capital] = war["strategic_control"]["enemy_capital_colonies_occupied_by_our_side"]
    # Ship 1 and planet 1 are different carriers with the same ID.
    assert (capital["empire"], capital["system_id"]) == ("Wanderers", "200")
    assert war["strategic_control"]["player_capital_colony_occupied_by_enemy_side"] is False


@pytest.mark.parametrize(
    "controlled_colonies",
    [
        pytest.param("controlled_colonies={ }", id="empty"),
        pytest.param("", id="missing"),
        pytest.param("controlled_colonies={ 20 }", id="enemy_only"),
    ],
)
def test_every_colony_occupied_is_marked_regardless_of_controlled_colonies(
    tmp_path, controlled_colonies
):
    gamestate = (
        GAMESTATE.replace("controlled_colonies={ 10 20 }", controlled_colonies)
        .replace("owner=0 controller=0", "owner=0 controller=1")
        .replace("controlled_colonies={ 11 }", "controlled_colonies={ 10 11 20 }")
    )
    result = _ingest_gamestate(tmp_path, gamestate)
    planets = result["territory"]["planets"]["planets"]
    assert [planet["name"] for planet in planets] == ["Home", "Frontier"]
    assert [planet.get("occupied_by_enemy") for planet in planets] == [True, True]


def test_missing_controlled_colonies_falls_back_to_planet_controller(tmp_path):
    gamestate = GAMESTATE.replace("controlled_colonies={ 10 20 }", "")
    result = _ingest_gamestate(tmp_path, gamestate)
    home, frontier = result["territory"]["planets"]["planets"]
    assert "occupied_by_enemy" not in home
    assert frontier["occupied_by_enemy"] is True
