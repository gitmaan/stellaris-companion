"""The player's resources are read as the save lists them, whatever they are.

Stockpiles and monthly income were kept only for eighteen named resources. The
game defines more (Trade, Nanites, Biomass, ...) and a mod can add its own, and
all of those were left out before the Advisor saw them.
"""

from __future__ import annotations

import json
import queue
import zipfile

import pytest

GAMESTATE = """version="Cygnus v4.5.3"
date="2300.01.01"
player=
{
	{
		name="tester"
		country=0
	}
}
country=
{
	0=
	{
		type="default"
		budget=
		{
			current_month=
			{
				income=
				{
					country_base=
					{
						energy=20
						minerals=20
					}
					planet_jobs=
					{
						energy=30.5
						trade=12
						nanites=1
						giga_sr_negative_mass=0.25
					}
				}
				expenses=
				{
					ships=
					{
						energy=10
						trade=4
					}
				}
			}
		}
		modules=
		{
			standard_economy_module=
			{
				resources=
				{
					energy=1000
					trade=8717.42046
					nanites=3
					giga_sr_negative_mass=5.5
				}
			}
		}
	}
}
"""


@pytest.fixture(scope="module")
def resources(tmp_path_factory):
    rust_bridge = pytest.importorskip("stellaris_companion.rust_bridge")
    from stellaris_save_extractor import SaveExtractor

    path = tmp_path_factory.mktemp("save") / "resources.sav"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("gamestate", GAMESTATE.encode("utf-8"))
        archive.writestr("meta", b'version="Cygnus v4.5.3"\nname="tester"\n')
    with rust_bridge.session(path):
        yield SaveExtractor(str(path)).get_resources()


def test_every_stockpile_the_save_lists_is_kept(resources):
    assert resources["stockpiles"] == {
        "energy": 1000.0,
        "trade": 8717.42046,
        "nanites": 3.0,
        "giga_sr_negative_mass": 5.5,
    }


def test_income_and_expenses_cover_every_resource_in_the_budget(resources):
    assert resources["monthly_income"] == {
        "energy": 50.5,
        "minerals": 20.0,
        "trade": 12.0,
        "nanites": 1.0,
        "giga_sr_negative_mass": 0.25,
    }
    assert resources["monthly_expenses"] == {"energy": 10.0, "trade": 4.0}
    assert resources["net_monthly"] == {
        "energy": 40.5,
        "minerals": 20.0,
        "trade": 8.0,
        "nanites": 1.0,
        "giga_sr_negative_mass": 0.25,
    }


def test_the_named_summary_is_unchanged(resources):
    assert resources["summary"]["energy_net"] == 40.5
    assert resources["summary"]["minerals_net"] == 20.0


# The game keeps recurring market trades beside income and expenses, not in them.
TRADES = """
				trade_income=
				{
					monthly_trades=
					{
						alloys=20
						food=-3
					}
				}
				trade_expenses=
				{
					monthly_trades=
					{
						energy=183
						trade=6
					}
					none=
					{
					}
				}
"""


@pytest.fixture(scope="module")
def trading_briefing(tmp_path_factory):
    pytest.importorskip("stellaris_companion.rust_bridge")
    from backend.core.ingestion_worker import _process_main

    end_of_expenses = "\t\t\t\t}\n\t\t\t}\n\t\t}\n\t\tmodules="
    assert GAMESTATE.count(end_of_expenses) == 1
    gamestate = GAMESTATE.replace(
        end_of_expenses, end_of_expenses.replace("}\n", "}\n" + TRADES, 1)
    )
    path = tmp_path_factory.mktemp("save") / "trades.sav"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("gamestate", gamestate.encode("utf-8"))
        archive.writestr("meta", b'version="Cygnus v4.5.3"\nname="tester"\n')
    results: queue.Queue = queue.Queue()
    _process_main({"tier": "t2", "save_path": str(path), "requested_at": 0.0}, results)
    result = results.get_nowait()
    assert result["ok"], result
    return json.loads(result["payload"]["briefing_json"])


def test_monthly_market_trades_count_towards_the_balance(trading_briefing):
    resources = trading_briefing["economy"]["resources"]
    # 50.5 earned, 10 spent and 183 sold to the market every month.
    assert resources["net_monthly"]["energy"] == -142.5
    assert resources["summary"]["energy_net"] == -142.5
    assert resources["net_monthly"]["alloys"] == 20.0
    assert resources["net_monthly"]["trade"] == 2.0
    # Listed as negative income, so it is an expense.
    assert resources["net_monthly"]["food"] == -3.0
    assert resources["monthly_expenses"]["food"] == 3.0
    assert "food" not in resources["monthly_income"]


def test_monthly_market_trades_are_named_in_the_breakdown(trading_briefing):
    economy = trading_briefing["economy"]
    by_resource = economy["budget_breakdown"]["by_resource"]
    assert by_resource["energy"]["top_expenses"][0] == {"source": "monthly_trades", "amount": 183.0}
    assert by_resource["alloys"]["top_income"] == [{"source": "monthly_trades", "amount": 20.0}]
    for resource, entry in by_resource.items():
        assert entry["net"] == economy["resources"]["net_monthly"].get(resource, 0)


def test_a_deficit_caused_by_a_monthly_trade_reaches_the_advisor(trading_briefing):
    from backend.core.model_briefing import _resource_estimates, deficit_summary

    assert trading_briefing["situation"]["economy"]["deficit_resources"] == ["energy", "food"]
    summary = deficit_summary(trading_briefing, _resource_estimates(trading_briefing))
    assert "Largest recorded expense: monthly trades (183/month)" in summary
