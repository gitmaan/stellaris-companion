"""Population is counted in every save format, and Civilians are not workers.

Before 4.0 each pop is an entry of its own in ``pop``, and a planet lists its
buildings in ``buildings``. Only the 4.x sections were read, so an older campaign
had 0 pops and no buildings.
"""

from __future__ import annotations

import json
import queue
import zipfile

import pytest

COMMON = """date="2300.01.01"
player={ { name="tester" country=0 } }
country={
	0={ type="default" name={ key="Player" literal=yes } owned_planets={ 5 6 } }
	1={ type="default" name={ key="Rival" literal=yes } owned_planets={ 7 } }
}
species_db={ 1={ name={ key="Humans" literal=yes } } 2={ name={ key="Robots" literal=yes } } }
buildings={
	0={ type="building_capital" position=0 }
	1={ type="building_foundry_1" position=1 }
}
"""

BEFORE_4 = """version="Pyxis v3.10.4"
planets={ planet={
	5={ name={ key="Home" literal=yes } planet_class="pc_ocean" owner=0 buildings={ 0 1 } }
	6={ name={ key="Frontier" literal=yes } planet_class="pc_arid" owner=0 }
	7={ name={ key="Elsewhere" literal=yes } planet_class="pc_arid" owner=1 }
} }
pop={
	1={ planet=5 species=1 category="specialist" job="researcher" happiness=0.5 }
	2={ planet=5 species=1 category="worker" job="miner" happiness=0.7 }
	3={ planet=6 species=2 category="worker" }
	4={ planet=7 species=1 category="ruler" job="politician" }
	5=none
}
"""

FROM_4 = """version="Corona Borealis v4.6.2"
planets={ planet={
	5={ name={ key="Home" literal=yes } planet_class="pc_ocean" owner=0 buildings_cache={ 0 1 } }
	6={ name={ key="Frontier" literal=yes } planet_class="pc_arid" owner=0 }
	7={ name={ key="Elsewhere" literal=yes } planet_class="pc_arid" owner=1 }
} }
pop_groups={
	1={ planet=5 size=400 key={ species=1 category="specialist" } happiness=0.5 }
	2={ planet=5 size=300 key={ species=1 category="civilian" } happiness=0.5 }
	3={ planet=6 size=20 key={ species=2 category="worker_unemployment" } }
	4={ planet=7 size=900 key={ species=1 category="ruler" } }
}
"""


@pytest.fixture(scope="module")
def read(tmp_path_factory):
    pytest.importorskip("stellaris_companion.rust_bridge")
    from backend.core.ingestion_worker import _process_main

    def read(gamestate: str) -> dict:
        version = gamestate.splitlines()[0]
        path = tmp_path_factory.mktemp("save") / "population.sav"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("gamestate", (gamestate + COMMON).encode("utf-8"))
            archive.writestr("meta", f'{version}\nname="tester"\n'.encode())
        results: queue.Queue = queue.Queue()
        _process_main({"tier": "t2", "save_path": str(path), "requested_at": 0.0}, results)
        result = results.get_nowait()
        assert result["ok"], result
        return json.loads(result["payload"]["briefing_json"])

    return read


def test_pops_and_buildings_are_read_before_4_0(read):
    briefing = read(BEFORE_4)
    pops = briefing["economy"]["pop_statistics"]
    assert pops["total_pops"] == 3
    assert pops["by_species"] == {"Humans": 2, "Robots": 1}
    assert pops["by_job_category"] == {"specialist": 1, "worker": 1, "worker_unemployment": 1}
    assert (pops["employed_pops"], pops["civilian_pops"], pops["unemployed_pops"]) == (2, 0, 1)
    assert pops["happiness_avg"] == 60.0

    home, frontier = briefing["territory"]["planets"]["planets"]
    assert (home["population"], frontier["population"]) == (2, 1)
    assert home["buildings"] == ["capital", "foundry_1"]
    assert "buildings" not in frontier
    assert briefing["territory"]["planets"]["total_pops"] == 3


def test_civilians_are_neither_employed_nor_unemployed(read):
    briefing = read(FROM_4)
    pops = briefing["economy"]["pop_statistics"]
    assert pops["total_pops"] == 720
    assert (pops["employed_pops"], pops["civilian_pops"], pops["unemployed_pops"]) == (400, 300, 20)
    assert briefing["territory"]["planets"]["planets"][0]["buildings"] == ["capital", "foundry_1"]
