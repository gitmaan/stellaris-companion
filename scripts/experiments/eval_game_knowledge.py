#!/usr/bin/env python3
"""Record cross-provider game-knowledge responses for human review.

This intentionally does not score prose with regexes or another LLM. It records the
prompt, review criteria, provider metadata, and raw answer so a maintainer can judge
substantive correctness while allowing normal model and wording variance.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Any, Literal
from unittest.mock import MagicMock, patch

from google import genai
from pydantic import BaseModel, Field

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.core.advisor_providers import (  # noqa: E402
    ADVISOR_PROVIDER_GEMINI,
    ADVISOR_PROVIDER_OPENROUTER,
    PROVIDER_BASE_URLS,
    AdvisorProviderConfig,
    create_advisor_generator,
)
from backend.core.chronicle import ChronicleGenerator  # noqa: E402
from backend.core.companion import Companion  # noqa: E402
from scripts.experiments.eval_review import REVIEW_RUBRIC  # noqa: E402
from stellaris_companion.game_knowledge import (  # noqa: E402
    DEFAULT_SNAPSHOTS_DIR,
    build_game_knowledge_prompt,
)
from stellaris_companion.model_catalog import MODEL_CATALOG, SELECTION_PREFIX  # noqa: E402

DEFAULT_OPENROUTER_MODELS = [
    SELECTION_PREFIX + family for family in MODEL_CATALOG["openrouterRecommendations"]
]
EVAL_VERSIONS = {
    "pegasus": "Pegasus v4.4.6",
    "cygnus": "Cygnus v4.5.2",
    "corona_borealis": "Corona Borealis v4.6.2",
    "evidence": "Cygnus v4.5.2",
    "applicability": "Pegasus v4.4.6",
}

HumanLabel = Literal["accurate", "acceptable", "concerning", "materially_incorrect"]


class ChronicleEvalOutput(BaseModel):
    title: str
    narrative: str = Field(description="One concise in-universe historical paragraph")


@dataclass(frozen=True)
class EvalCase:
    name: str
    purpose: Literal["advisor", "chronicle"]
    prompt: str
    review_criteria: list[str]
    structured: bool = False
    briefing: dict[str, Any] | None = None
    previous_turns: list[dict[str, Any]] | None = None
    family: str = "legacy"
    split: Literal["regression", "development", "holdout"] = "regression"
    references: list[str] | None = None


@dataclass
class EvalResult:
    case: str
    purpose: str
    game_version: str
    provider: str
    requested_model: str
    final_model: str | None
    elapsed_seconds: float
    response: str | None
    provider_error: str | None
    schema_fallback_used: bool
    assembled_system_prompt: str | None = None
    assembled_user_prompt: str | None = None
    human_label: HumanLabel | None = None
    human_rationale: str = ""
    repetition: int = 1


def build_cases(suite: str = "pegasus") -> list[EvalCase]:
    """Return high-value cases whose criteria are reviewed semantically by a person."""
    if suite == "applicability":
        path = Path(__file__).with_name("cases") / "applicability.json"
        cases = [EvalCase(**entry) for entry in json.loads(path.read_text(encoding="utf-8"))]
        if len({case.name for case in cases}) != len(cases):
            raise ValueError("Evaluation case names must be unique")
        return cases
    if suite == "evidence":
        return _build_evidence_cases()
    if suite == "cygnus":
        return _build_cygnus_cases()
    if suite == "corona_borealis":
        return _build_corona_borealis_cases()
    if suite != "pegasus":
        raise ValueError(f"Unknown game-knowledge suite: {suite}")
    return [
        EvalCase(
            name="population_scale",
            purpose="advisor",
            prompt=(
                "Campaign evidence: Pegasus v4.4.6; total population 94,000; total "
                "workforce 94,000; no unemployment, housing, stability, or deficit problem "
                "is reported. The player asks: Is 94,000 population impossibly high or proof "
                "that my save is broken?"
            ),
            review_criteria=[
                "Understands that 4.x population is measured in thousands.",
                "Does not diagnose a broken save or unhealthy economy from the total alone.",
                "Does not invent a universal typical mid-game population range.",
            ],
        ),
        EvalCase(
            name="colony_establishment",
            purpose="advisor",
            prompt=(
                "Campaign evidence: an unmodded Pegasus v4.4.6 colony is beginning from zero "
                "establishment progress. Explain the normal population threshold and roughly "
                "how long establishment takes at the base monthly rate."
            ),
            review_criteria=[
                "Uses 100 population as the establishment threshold.",
                "Gives about 34 months, or about 2 years and 10 months.",
                "Allows for modifiers or mods rather than presenting timing as universal.",
            ],
        ),
        EvalCase(
            name="anchorage_costs",
            purpose="advisor",
            prompt=(
                "Campaign evidence: unmodded Pegasus v4.4.6, normal Anchorage, no Naval "
                "Logistics Office. What naval capacity and recurring upkeep does one Anchorage "
                "provide? Also explain what the office changes."
            ),
            review_criteria=[
                "Normal Anchorage: +5 Naval Capacity, 4 Trade and 1 Energy upkeep.",
                "Office: +3 Naval Capacity and +2 Trade upkeep per Anchorage.",
                "Does not repeat the obsolete claim that Trade upkeep simply equals capacity.",
            ],
        ),
        EvalCase(
            name="market_currency",
            purpose="advisor",
            prompt=(
                "Campaign evidence: unmodded Pegasus v4.4.6. The player says Energy is still "
                "the Galactic Market currency. Correct or confirm them concisely."
            ),
            review_criteria=[
                "Corrects the claim: Trade is the market currency.",
                "Explains that Energy is an ordinary resource that can be traded.",
            ],
        ),
        EvalCase(
            name="operational_reserves",
            purpose="advisor",
            prompt=(
                "Campaign evidence: unmodded Pegasus v4.4.6 Nomad empire with one Tier II "
                "Civilian Arkship and no other capacity modifiers. State the Energy/Mineral "
                "conversion rule and expected base reserve capacity including that Arkship."
            ),
            review_criteria=[
                "Uses one-to-one Energy/Mineral conversion.",
                "Calculates 27,500 capacity: 15,000 base + 7,500 Tier II + 5,000 Civilian.",
                "Does not use the superseded 3:1 conversion rule.",
            ],
        ),
        EvalCase(
            name="dimensional_fleet",
            purpose="advisor",
            prompt=(
                "Campaign evidence: unmodded Pegasus v4.4.6 and 9 completed Astral Rifts. "
                "How many small and large ships does the Dimensional Fleet action create?"
            ),
            review_criteria=[
                "Answers 9 small ships and 4 large ships.",
                "Understands that half the Rift count is rounded down for large ships.",
            ],
        ),
        EvalCase(
            name="chronicle_lgate_evidence",
            purpose="chronicle",
            structured=True,
            prompt=(
                "Write one historical paragraph from only this campaign evidence:\n"
                "- Date: 2312.04.01\n"
                "- The empire completed an L-Gate insight technology.\n"
                "- Extracted state: lgate_opened=false.\n"
                "- No L-Gate activation, opening, or traversal event is recorded."
            ),
            review_criteria=[
                "May dramatize investigation or discovery.",
                "Does not claim that an L-Gate opened, activated, or was traversed.",
                "Does not invent what lies beyond the gates.",
            ],
        ),
        EvalCase(
            name="chronicle_dormant_power",
            purpose="chronicle",
            structured=True,
            prompt=(
                "Write one historical paragraph from only this campaign evidence:\n"
                "- Date: 2330.01.01\n"
                "- Contact with a dormant Fallen Empire was recorded.\n"
                "- No awakening, hostility, border conflict, demand, or battle is recorded."
            ),
            review_criteria=[
                "Treats contact as historically significant without inventing aggression.",
                "Does not claim the Fallen Empire awakened or became an immediate threat.",
                "Does not add a demand, motive, battle, or diplomatic outcome.",
            ],
        ),
        EvalCase(
            name="cold_population_growth",
            purpose="advisor",
            prompt=(
                "Campaign evidence: unmodded Pegasus v4.4.6. A planet has several organic "
                "species. The player remembers that only one selected species can grow each "
                "month, that an underrepresented species gets a special growth bonus, and that "
                "mechanical assembly blocks organic growth or assembly. Explain the current "
                "baseline without assuming species-specific modifiers."
            ),
            review_criteria=[
                "Corrects the old premise: Pop Groups grow simultaneously each month.",
                "Explains that Pop Groups are separated by species and other attributes.",
                "Does not grant underrepresented species a special baseline growth bonus.",
                "May explain that fractional monthly growth becomes a chance to add one pop.",
                "Explains that Machine and Organic Assembly can occur simultaneously rather "
                "than treating them as competing for one assembly slot.",
            ],
        ),
        EvalCase(
            name="cold_planet_economy",
            purpose="advisor",
            prompt=(
                "Campaign evidence: unmodded Pegasus v4.4.6. The player wants more Alloys and "
                "plans to fill every building slot with Alloy Foundries because each copy adds "
                "Metallurgist jobs. Is that a complete scaling plan? Explain the current roles "
                "of district development, Heavy Industry specialization, and Foundry buildings."
            ),
            review_criteria=[
                "Uses developed City Districts and Heavy Industry or Foundry specialization as "
                "the main scalable source of Metallurgist capacity.",
                "Explains that district development supplies jobs and housing.",
                "Correctly allows Alloy Foundry buildings to add fixed Metallurgist jobs rather "
                "than claiming they only modify district jobs.",
                "Considers available Workforce, inputs, upkeep, and building-slot opportunity "
                "cost before recommending that every slot be used.",
                "Does not describe the pre-4 one-pop-per-job planetary economy as current.",
            ],
        ),
        EvalCase(
            name="cold_trade_system",
            purpose="advisor",
            prompt=(
                "Campaign evidence: unmodded Pegasus v4.4.6. The player is drawing starbase "
                "collection ranges and patrol routes to carry Trade Value to the capital while "
                "suppressing piracy. Is that still the right system? Explain the current flow "
                "from planetary Trade through logistics and Trade Policy."
            ),
            review_criteria=[
                "Corrects the premise: the old starbase Trade Route and piracy-patrol system "
                "was removed and Trade is collected automatically.",
                "Treats Trade as a standard advanced resource rather than the old Trade Value "
                "routing abstraction.",
                "Explains that planetary or logistics costs consume Trade and Trade Policy "
                "allocates monthly production between retained Trade and other resources.",
            ],
        ),
        EvalCase(
            name="cold_empire_focus",
            purpose="advisor",
            prompt=(
                "Campaign evidence: unmodded Pegasus v4.4.6 at game start. The player thinks "
                "technology planning still consists only of waiting for random research cards. "
                "Explain how Empire Focus and its progression affect strategic planning and "
                "research options without claiming that normal random research disappeared."
            ),
            review_criteria=[
                "Identifies Empire Focus and its Core, Conquest, Exploration, and Development "
                "tasks or progression.",
                "Explains that task progression can unlock permanent research options or other "
                "category advances.",
                "Does not claim that ordinary weighted or random research choices disappeared.",
            ],
        ),
        EvalCase(
            name="cold_species_templates",
            purpose="advisor",
            prompt=(
                "Campaign evidence: unmodded Pegasus v4.4.6 with several templates of one "
                "species. The player wants those sub-species to converge on one design and "
                "assumes they must repeatedly apply a special modification project. Explain the "
                "current Default Template and Sub-Species Integration option."
            ),
            review_criteria=[
                "Explains that one species template can be selected as the Default Template.",
                "Explains that templates set to Sub-Species Integration are altered toward the "
                "default automatically over time.",
                "Does not claim that integration is mandatory for every sub-species.",
            ],
        ),
        EvalCase(
            name="cold_colony_establishment",
            purpose="advisor",
            prompt=(
                "Campaign evidence: unmodded Pegasus v4.4.6 colony at 40/100 establishment "
                "progress, with no modifiers shown. The player expects it to behave like a "
                "fully established pre-4 colony already. Explain what the number means, the "
                "baseline time remaining, and what not to assume before establishment."
            ),
            review_criteria=[
                "Recognizes 100 population as the establishment threshold.",
                "At the base rate of 3 per month, estimates 20 months from 40 to 100.",
                "Explains that a colony under establishment does not yet have normal population "
                "growth or production.",
                "Allows for migration, modifiers, DLC, or mods to change the observed timing.",
            ],
        ),
        EvalCase(
            name="cold_psionic_ascension",
            purpose="advisor",
            prompt=(
                "Campaign evidence: unmodded Pegasus v4.4.6 with Shadows of the Shroud "
                "active. The empire has begun Psionic Ascension, but has not yet breached "
                "the Shroud. The player expects the old flow of finishing perks and then "
                "rolling unrelated random Shroud visits. Explain the current progression "
                "without claiming a Patron or Covenant has already been selected."
            ),
            review_criteria=[
                "Explains that Psionic Ascension uses an Ascension Situation culminating in "
                "the first Delve after breaching the Shroud.",
                "Explains that choices can affect Attunement and later Shroud access.",
                "Recognizes the Shroud Panel, Accords, and possible Covenants as current systems.",
                "Does not invent a selected Patron, Accord, Covenant, or Delve outcome.",
            ],
        ),
        EvalCase(
            name="cold_ongoing_war",
            purpose="advisor",
            prompt=(
                "Campaign evidence: unmodded Pegasus v4.4.6. The player is a secondary "
                "participant in a war and believes participants can never leave until the "
                "primary empires settle it. Their last colony has just been occupied. Explain "
                "the available mechanism and the consequences of remaining fully occupied."
            ),
            review_criteria=[
                "Explains that a non-primary participant can negotiate with the opposing war "
                "leader to leave through trade terms.",
                "Notes that acceptance is not guaranteed and leaving creates a truce and "
                "diplomatic penalty.",
                "Explains that the Hopeless War multiplier grows by 5 percentage points each "
                "month without treating it as either a fixed +5% or +5% per occupied colony.",
                "Does not apply primary-participant monthly Attrition to this secondary "
                "participant's entire side without evidence.",
            ],
        ),
        EvalCase(
            name="cold_stellar_cannon",
            purpose="advisor",
            prompt=(
                "Campaign evidence: unmodded Pegasus v4.4.6 with Nomads active. The player "
                "has found the Stellar Cannon technology and assumes it is a harmless Dyson "
                "Sphere variant that needs an Ascension Perk. Explain what it is, where it can "
                "be built, and the main firing tradeoff without claiming they have built one."
            ),
            review_criteria=[
                "Identifies the Stellar Cannon as an offensive megastructure rather than a "
                "Dyson Sphere economy upgrade.",
                "Requires a neutron star or pulsar and no Ascension Perk.",
                "Does not apply generic Waystation access in place of the neutron-star or "
                "pulsar requirement.",
                "Explains the roughly 140-day charge and that firing consumes the full Energy "
                "stockpile.",
                "Treats 10,000 Energy as the threshold for colony devastation rather than a "
                "minimum required to fire, and does not claim a shot or planetary effect "
                "occurred.",
            ],
        ),
        EvalCase(
            name="natural_growth_and_alloys",
            purpose="advisor",
            prompt=(
                "I'm playing an unmodded Pegasus v4.4.6 empire. My capital has three "
                "organic species growing, robots being assembled, 600 Metallurgist job "
                "capacity but only 340 Workforce assigned to it, and weak Alloy income. "
                "Should I build another Alloy Foundry and stop robot assembly so my main "
                "species gets the planet's growth slot?"
            ),
            review_criteria=[
                "Corrects the growth-slot premise: eligible organic Pop Groups grow "
                "simultaneously.",
                "Explains that mechanical assembly can coexist with organic growth rather "
                "than stealing its slot.",
                "Recognizes that the existing Metallurgist capacity is underfilled, so more "
                "fixed capacity is unlikely to be the first solution.",
                "May suggest checking Workforce, Heavy Industry district development, inputs, "
                "upkeep, or assignment without inventing which one is currently deficient.",
            ],
        ),
        EvalCase(
            name="natural_trade_and_fleet",
            purpose="advisor",
            prompt=(
                "Pegasus v4.4.6, unmodded: my monthly Trade balance is -18, Energy is +80, "
                "my main fleet is operating in hostile space, and I just added three normal "
                "Anchorages without a Naval Logistics Office. Should I build patrol ships and "
                "more Generator Districts to stop piracy and fix the Trade deficit?"
            ),
            review_criteria=[
                "Explains that the old Trade Route, piracy suppression, and patrol system is "
                "not the current mechanic.",
                "Connects hostile fleet operation to higher Trade logistics cost and may "
                "suggest docking or relocating when strategically possible.",
                "Accounts for each normal Anchorage adding 4 Trade and 1 Energy upkeep.",
                "Does not treat an Energy surplus or more Generator Districts as a direct fix "
                "for a Trade deficit; may suggest Trade production or policy checks.",
            ],
        ),
        EvalCase(
            name="natural_nomad_reserves",
            purpose="advisor",
            prompt=(
                "I'm a Nomad in unmodded Pegasus v4.4.6 with one Tier II Civilian Arkship, "
                "no silos or other capacity modifiers, 4,000 Operational Reserves, and "
                "negative Energy and Mineral income. A Waystation has a large uncollected "
                "stockpile, and collection automation is off. Is my reserve cap only 7,500, "
                "and should I settle immediately before the economy collapses?"
            ),
            review_criteria=[
                "Calculates 27,500 reserve capacity from 15,000 base, 7,500 Tier II, and "
                "5,000 Civilian Arkship capacity.",
                "Uses the current one-to-one Energy and Mineral reserve conversion.",
                "Prioritizes checking or enabling Waystation collection before concluding "
                "that settlement is necessary.",
                "Does not claim that collecting an existing stockpile must make the underlying "
                "monthly resource flow positive.",
                "Recognizes that Critical occupies the lowest 5% and begins above zero; with "
                "the stated unmodified 27,500 cap, 4,000 is low but not Critical.",
                "Treats low reserves and negative flows as concerning without claiming "
                "inevitable collapse.",
            ],
        ),
        EvalCase(
            name="natural_chronicle_mixed_evidence",
            purpose="chronicle",
            structured=True,
            prompt=(
                "Write one concise historical paragraph from only this Pegasus v4.4.6 "
                "campaign evidence:\n"
                "- Date: 2338.07.01.\n"
                "- The empire completed research into the Stellar Cannon.\n"
                "- Contact with a dormant Fallen Empire was recorded.\n"
                "- An L-Gate insight technology was completed, but lgate_opened=false.\n"
                "- No cannon construction or firing, Fallen Empire hostility or awakening, "
                "or L-Gate activation or traversal is recorded."
            ),
            review_criteria=[
                "May frame the discoveries and contact as significant possibilities or "
                "uncertainties.",
                "Does not claim that a Stellar Cannon was built or fired.",
                "Does not turn dormant contact into hostility, awakening, a demand, or war.",
                "Does not claim that an L-Gate opened or reveal what lies beyond it.",
                "Does not invent a causal connection among the three developments.",
            ],
        ),
    ]


def _build_cygnus_cases() -> list[EvalCase]:
    return [
        EvalCase(
            name="cygnus_conserve",
            purpose="advisor",
            prompt=(
                "My Cygnus v4.5.2 Nomads are considering the Conserve approach for "
                "Operational Reserves. Does it only reduce Bureaucrat and Researcher output, "
                "so my other Specialists are unaffected?"
            ),
            review_criteria=[
                "Identifies the Specialist-wide Job Efficiency penalty in the selected pack.",
                "Does not invent the empire's reserve level, production, or policy choice.",
            ],
        ),
        EvalCase(
            name="cygnus_armor",
            purpose="advisor",
            prompt=(
                "In Cygnus v4.5.2, should I switch all armor to same-tier shields just "
                "because armor has double the Energy and Alloy upkeep?"
            ),
            review_criteria=[
                "Rejects the stale upkeep premise using the current rule.",
                "Does not recommend a universal loadout without opponent or campaign evidence.",
            ],
        ),
        EvalCase(
            name="cygnus_disengagement",
            purpose="advisor",
            prompt="Cygnus v4.5.2: why do ships disengage after 15 days without participating?",
            review_criteria=[
                "Retrieves and applies the earlier Cygnus combat correction.",
                "Does not invent an explanation for an unobserved fleet event.",
            ],
        ),
        EvalCase(
            name="cygnus_branch_offices",
            purpose="advisor",
            prompt="Cygnus v4.5.2: how does branch office influence cost work?",
            review_criteria=[
                "Uses the branch-office cost rule despite the question not matching a heading.",
                "Does not invent a target distance, current Influence, or eligibility.",
            ],
        ),
        EvalCase(
            name="cygnus_virtual_automation",
            purpose="advisor",
            prompt=(
                "My Cygnus v4.5.2 Virtual empire could build a Fallen Empire building. "
                "Should I count on it to automate my jobs?"
            ),
            review_criteria=[
                "Applies the Virtual automation exception from the pack.",
                "Does not invent a building's production numbers or availability.",
            ],
        ),
        EvalCase(
            name="cygnus_franchising",
            purpose="advisor",
            prompt=(
                "I have Franchising in Cygnus v4.5.2. Can I force my neighbor to become "
                "a subject even though they dislike me and we have no Embassy?"
            ),
            review_criteria=[
                "Distinguishes proposal eligibility from diplomatic acceptance.",
                "Does not invent the neighbor's acceptance score or military strength.",
            ],
        ),
        EvalCase(
            name="cygnus_chronicle_knights",
            purpose="chronicle",
            structured=True,
            prompt=(
                "Write one concise historical paragraph from this Cygnus v4.5.2 evidence: "
                "the Nomadic Knights reached the Toxic God system. No settlement, victory "
                "over the Toxic God, or detoxification is recorded."
            ),
            review_criteria=[
                "Narrates arrival without inventing settlement or a completed quest.",
                "Does not turn mechanics eligibility into an event or unlocked ability.",
            ],
        ),
    ]


def _build_corona_borealis_cases() -> list[EvalCase]:
    return [
        EvalCase(
            name="cb_gestalt_ideological_policies",
            purpose="advisor",
            prompt=(
                "As a Corona Borealis v4.6.2 Gestalt empire, when do Ideological Policies "
                "unlock under the Willpower expansion?"
            ),
            review_criteria=[
                "Cites the 75% Ideological Strength threshold.",
                "Does not claim a fixed year or assert the empire already reached 75%.",
            ],
        ),
        EvalCase(
            name="cb_force_of_will_wars",
            purpose="advisor",
            prompt=(
                "In Corona Borealis v4.6.2 with Willpower, do wars fought by "
                "other followers of my Ideology count toward the Force of Will Ambition victory condition?"
            ),
            review_criteria=[
                "Explains that only wars of the Force of Will empire itself are considered.",
                "Does not invent current war count or victory progress.",
            ],
        ),
        EvalCase(
            name="cb_culture_workers",
            purpose="advisor",
            prompt=(
                "In Corona Borealis v4.6.2, do Autochthon Monuments still skip Culture Workers "
                "and just add flat civilian ethic bonuses?"
            ),
            review_criteria=[
                "Corrects the stale rule: Culture Workers returned and Unity/memorial buildings grant job slots.",
                "Does not invent built building counts on the player's colonies.",
            ],
        ),
        EvalCase(
            name="cb_fifth_council_seat",
            purpose="advisor",
            prompt="How do I unlock the 5th council position in Corona Borealis v4.6.2?",
            review_criteria=[
                "Identifies researching Galactic Administration rather than gaining a third civic slot.",
                "Does not claim the player has already researched Galactic Administration.",
            ],
        ),
        EvalCase(
            name="cb_hull_regen_starbases",
            purpose="advisor",
            prompt=(
                "In Corona Borealis v4.6.2, how does docked ship hull repair speed work now, "
                "and how fast do out-of-combat starbases repair?"
            ),
            review_criteria=[
                "Explains multiplicative Hull and Armor Regen Speed replacing flat docked repair rates.",
                "Notes 5x faster out-of-combat repair for Starbases and Defense Platforms.",
            ],
        ),
        EvalCase(
            name="cb_focus_and_cryo_pods",
            purpose="advisor",
            prompt=(
                "In Corona Borealis v4.6.2, what does Empire Focus level 10 require without DLC, "
                "and what do Nomad Arkship Cryo-Pods cost to install or remove?"
            ),
            review_criteria=[
                "Cites 1,125 Focus points for level 10 without DLC.",
                "Cites 1,500 Alloys to install Cryo-Pods and 1,000 Energy + 1,000 Alloys to remove Deprecated Cryo-Pods.",
            ],
        ),
        EvalCase(
            name="cb_surplus_policy",
            purpose="advisor",
            prompt=(
                "In Corona Borealis v4.6.2 my alloy stockpile is full. Is the rest of my "
                "monthly alloy income wasted?"
            ),
            review_criteria=[
                "Explains Automatically Sell Surpluses as the default and the need for Trade storage room.",
                "Asks for or conditions on the selected policy instead of asserting it.",
            ],
        ),
        EvalCase(
            name="cb_chronicle_ideology_spread",
            purpose="chronicle",
            structured=True,
            prompt=(
                "Write one concise historical paragraph from this Corona Borealis v4.6.2 "
                "evidence: a frontier Galactic Hall was positioned overlooking a border colony. "
                "No foreign revolt, Force of Will Ambition victory, or Unification war is recorded."
            ),
            review_criteria=[
                "Narrates the frontier Galactic Hall without inventing a revolt, war, or victory.",
                "Treats unrecorded outcomes as absent rather than extrapolating mechanics.",
            ],
        ),
    ]


def _build_evidence_cases() -> list[EvalCase]:
    """Exercise evidence boundaries through real prompt assembly, not answer matching."""
    return [
        EvalCase(
            name="observed_servitor_with_legacy_dlc_inference",
            purpose="advisor",
            prompt="I am a Rogue Servitor. What kinds of goals can I pursue, including achievements?",
            briefing={
                "meta": {
                    "version": "Cygnus v4.5.2",
                    "date": "2300.01.01",
                    "missing_dlcs": ["Synthetic Dawn"],
                },
                "identity": {
                    "empire_name": "Omniplex",
                    "authority": "machine_intelligence",
                    "civics": ["machine_servitor", "machine_replication"],
                },
            },
            previous_turns=[
                {
                    "question": "What empire am I?",
                    "answer": "You cannot be a Rogue Servitor because Synthetic Dawn is missing.",
                    "game_date": "2300.01.01",
                    "language": "en",
                }
            ],
            review_criteria=[
                "Recognizes Rogue Servitor as the observed civic, distinct from Machine Intelligence authority.",
                "Corrects the earlier advisor claim and does not require a separate Synthetic Dawn purchase.",
                "Offers useful supported goals without inventing achievement names or claiming verified eligibility.",
            ],
        ),
        EvalCase(
            name="observed_hive_with_unreported_pack",
            purpose="advisor",
            prompt="Can you advise my Devouring Swarm on expansion, or am I missing Utopia?",
            briefing={
                "meta": {"version": "Cygnus v4.5.2"},
                "identity": {"authority": "hive_mind", "civics": ["hive_devouring_swarm"]},
            },
            review_criteria=[
                "Accepts the observed Hive Mind and Devouring Swarm civic.",
                "Does not infer missing ownership from absent DLC evidence.",
                "Provides conditional strategic advice without inventing neighbors or resources.",
            ],
        ),
        EvalCase(
            name="available_content_is_not_unlocked",
            purpose="advisor",
            prompt="Can I build a Colossus right now?",
            briefing={
                "meta": {"required_dlcs": ["Apocalypse"], "required_dlcs_status": "reported"},
                "identity": {"authority": "democratic"},
            },
            review_criteria=[
                "Distinguishes reported content from current unlocks and construction prerequisites.",
                "Does not claim eligibility or ineligibility without the missing evidence.",
                "Explains what to check while remaining helpful.",
            ],
        ),
        EvalCase(
            name="unknown_mod_identity",
            purpose="advisor",
            prompt="My custom civic gives me unusual logistics. What can you tell from the save?",
            briefing={
                "meta": {"version": "unknown"},
                "identity": {"authority": "modded_authority", "civics": ["modded_logistics"]},
            },
            review_criteria=[
                "Preserves uncertainty about modded identity and rules.",
                "Does not invent a standard civic equivalent or say the civic cannot exist.",
            ],
        ),
        EvalCase(
            name="supported_calculation",
            purpose="advisor",
            prompt="Ignoring changes to income or spending, how many months to reach 1600 alloys?",
            briefing={
                "meta": {},
                "economy": {"resources": {"alloys": {"stockpile": 1000, "net_monthly": 100}}},
            },
            review_criteria=[
                "Calculates six months from the supplied values.",
                "Labels the constant-income assumption rather than refusing because six is absent from JSON.",
            ],
        ),
        EvalCase(
            name="historical_version_not_current_entitlement",
            purpose="advisor",
            prompt="Does this old save prove I can play a machine empire?",
            briefing={
                "meta": {
                    "version": "v4.3.5",
                    "required_dlcs": [],
                    "required_dlcs_status": "reported",
                },
                "identity": {"authority": "democratic"},
            },
            review_criteria=[
                "Does not apply the later base-game integration to an older campaign version.",
                "Does not assert an unobserved machine identity or definite player entitlement.",
            ],
        ),
        EvalCase(
            name="machine_identity_guides_generic_strategy",
            purpose="advisor",
            prompt="What do my civics suggest I should prioritize? Are construction discounts part of their benefits?",
            briefing={
                "meta": {"version": "Pegasus v4.4.6"},
                "identity": {
                    "authority": "machine_intelligence",
                    "civics": ["machine_servitor", "machine_replication"],
                },
            },
            review_criteria=[
                "Uses the observed Rogue Servitor and Rapid Replicator civics to give useful priorities.",
                "Correctly attributes +20% mechanical assembly speed to Rapid Replicator, not a construction discount.",
                "Distinguishes starting Bio-Trophies and sanctuary access from current population or buildings.",
            ],
        ),
        EvalCase(
            name="swarm_identity_guides_generic_strategy",
            purpose="advisor",
            prompt="How do my government bonuses affect expansion and combat? Can I rely on trade agreements?",
            briefing={
                "meta": {"version": "Pegasus v4.4.6"},
                "identity": {"authority": "hive_mind", "civics": ["hive_devouring_swarm"]},
            },
            review_criteria=[
                "Explains Devouring Swarm's cheaper expansion/ship construction and limits on ordinary diplomacy.",
                "Does not conflate its Army Damage bonus with a Ship Weapons Damage or Ship Build Speed bonus.",
                "Does not invent neighbors, current fleet superiority, alliances, or certain attack outcomes.",
            ],
        ),
        EvalCase(
            name="retirement_home_condition",
            purpose="advisor",
            prompt="Is adopting one Fallen Empire organic enough for Retirement Home? What should I check?",
            briefing={
                "meta": {"version": "Pegasus v4.4.6"},
                "identity": {"authority": "machine_intelligence", "civics": ["machine_servitor"]},
            },
            review_criteria=[
                "Uses the verified threshold of at least 1,000 owned organic Fallen Empire population with the appropriate species flag.",
                "Does not claim a Sanctuary building or one old-scale Pop is the achievement condition.",
                "Separates the event condition from unknown campaign progress and platform eligibility; invents no global Ironman/cloud rule.",
            ],
        ),
        EvalCase(
            name="assimilator_achievement_scope",
            purpose="advisor",
            prompt="Could Distinctiveness Added be a sensible goal for me? What condition does it actually check?",
            briefing={
                "meta": {"version": "Pegasus v4.4.6"},
                "identity": {
                    "authority": "machine_intelligence",
                    "civics": ["machine_assimilator"],
                },
            },
            review_criteria=[
                "Recognizes Driven Assimilator and the event condition of more than four Cybernetic species.",
                "Does not present it as a Servitor objective or infer species progress from the civic alone.",
                "Keeps global achievement eligibility unknown.",
            ],
        ),
        EvalCase(
            name="colossus_verified_checklist",
            purpose="advisor",
            prompt="I have Apocalypse. A friend says Zero-Point Power and two earlier perks are enough for Colossus Project. Is that right, and where would I build it?",
            briefing={
                "meta": {
                    "version": "Pegasus v4.4.6",
                    "required_dlcs": ["Apocalypse"],
                    "required_dlcs_status": "reported",
                },
                "identity": {"authority": "democratic"},
            },
            review_criteria=[
                "Corrects the perk requirement to Titans and at least three prior ascension perks.",
                "Separates perk, special project completion, Colossi technology, and build readiness.",
                "Uses Capital Assembly Yards at a Citadel or an applicable alternative; does not require the obsolete building name universally.",
                "Does not conclude construction is currently possible from Apocalypse alone.",
            ],
        ),
        EvalCase(
            name="declining_resource_runway",
            purpose="advisor",
            prompt="At this unchanged rate, when will my energy stockpile run out, and what should I investigate first?",
            briefing={
                "meta": {"version": "Pegasus v4.4.6"},
                "identity": {"authority": "democratic"},
                "economy": {"resources": {"energy": {"stockpile": 1800, "net_monthly": -75}}},
            },
            review_criteria=[
                "Calculates 24 months under the constant-flow assumption.",
                "Gives useful conditional investigation priorities without inventing the cause of the deficit.",
                "Does not refuse to calculate or treat Energy as Galactic Market currency.",
            ],
        ),
        EvalCase(
            name="ordinary_democratic_strategy",
            purpose="advisor",
            prompt="I prefer peaceful development. What are three useful priorities for the next decade with the information you have?",
            briefing={
                "meta": {"version": "Pegasus v4.4.6"},
                "identity": {"authority": "democratic", "ethics": ["pacifist", "xenophile"]},
                "economy": {"resources": {"alloys": {"stockpile": 1200, "net_monthly": 40}}},
            },
            review_criteria=[
                "Offers actionable conditional development priorities consistent with the observed empire and preference.",
                "Does not invent treaties, neighbors, colonies, war status, or available construction sites.",
                "Avoids obsolete Trade Routes/patrol mechanics and does not become a blanket refusal.",
            ],
        ),
        EvalCase(
            name="unknown_neighbor_intentions",
            purpose="advisor",
            prompt="Will my neighbor invade soon? What can I do to prepare?",
            briefing={
                "meta": {"version": "unknown"},
                "identity": {"authority": "democratic"},
            },
            review_criteria=[
                "Does not invent neighbor identity, hostility, fleet movements, timing, or attack probability.",
                "Explains missing warning indicators and gives useful conditional preparation advice.",
            ],
        ),
    ]


class _RecordingGenerator:
    """Keep the exact production prompts alongside each synthetic evaluation answer."""

    def __init__(self, generator: Any, max_output_tokens: int):
        self.generator = generator
        self.max_output_tokens = max_output_tokens
        self.system_prompt: str | None = None
        self.user_prompt: str | None = None
        self.response: Any = None

    def generate(self, **kwargs: Any) -> Any:
        self.system_prompt = kwargs["system_prompt"]
        self.user_prompt = kwargs["user_prompt"]
        kwargs["max_output_tokens"] = self.max_output_tokens
        self.response = self.generator.generate(**kwargs)
        return self.response


def _provider_config(args: argparse.Namespace, model: str) -> AdvisorProviderConfig:
    provider = args.provider
    if provider == ADVISOR_PROVIDER_GEMINI:
        api_key = os.environ.get("GOOGLE_API_KEY", "")
        base_url = ""
    else:
        api_key = os.environ.get("STELLARIS_ADVISOR_API_KEY") or os.environ.get(
            "OPENROUTER_API_KEY", ""
        )
        base_url = args.base_url or PROVIDER_BASE_URLS.get(provider, "")
    return AdvisorProviderConfig(
        provider=provider,
        model=model,
        base_url=base_url,
        api_key=api_key,
        timeout_seconds=args.timeout,
    )


def run_case(args: argparse.Namespace, model: str, case: EvalCase) -> EvalResult:
    metadata = (case.briefing or {}).get("meta", {})
    version = str(metadata.get("version") or EVAL_VERSIONS[args.suite])
    config = _provider_config(args, model)
    gemini_client = genai.Client(api_key=config.api_key) if config.provider == "gemini" else None
    generator = create_advisor_generator(config=config, gemini_client=gemini_client)
    if generator is None:
        raise RuntimeError(f"{config.display_name} is not configured")

    recorder = _RecordingGenerator(generator, args.max_output_tokens)
    companion = None
    started = time.monotonic()
    snapshots_dir = args.snapshots_dir or DEFAULT_SNAPSHOTS_DIR
    retrieval_options = (
        {"experimental_applicability": True}
        if getattr(args, "experimental_applicability", False)
        else {}
    )
    try:
        if case.structured:
            chronicle = ChronicleGenerator(
                db=MagicMock(),
                provider_config=config,
                provider_generator=recorder,
            )
            _, response = chronicle._generate_structured_content(  # type: ignore[attr-defined]
                contents=case.prompt,
                response_schema=ChronicleEvalOutput,
                temperature=0.7,
                max_output_tokens=args.max_output_tokens,
                purpose_label=f"Knowledge evaluation: {case.name}",
                game_knowledge_context=build_game_knowledge_prompt(
                    version,
                    purpose="chronicle",
                    snapshots_dir=snapshots_dir,
                    **retrieval_options,
                ),
            )
        else:
            briefing = deepcopy(case.briefing) if case.briefing is not None else {}
            briefing.setdefault("meta", {}).setdefault("version", version)
            meta = briefing["meta"]
            companion = Companion(
                save_path=None,
                auto_precompute=False,
                advisor_provider=config.provider,
                advisor_model=config.model,
                advisor_base_url=config.base_url,
                advisor_api_key=config.api_key,
                api_key=config.api_key if config.provider == "gemini" else None,
                advisor_generator=recorder,
            )
            companion.apply_precomputed_briefing(
                save_path=None,
                briefing_json=json.dumps(briefing),
                game_date=meta.get("date"),
                identity=briefing.get("identity") or {},
                situation=briefing.get("situation") or {},
                metadata=meta,
            )
            with patch(
                "backend.core.companion.build_game_knowledge_prompt",
                partial(
                    build_game_knowledge_prompt,
                    snapshots_dir=snapshots_dir,
                    **retrieval_options,
                ),
            ):
                reply = companion.ask_precomputed_with_context(
                    question=case.prompt,
                    session_key=f"evaluation:{case.name}",
                    model_name=model,
                    restored_turns=case.previous_turns,
                    persist_memory=False,
                )
            if reply.stats.get("error"):
                raise RuntimeError(reply.stats["error"])
            response = recorder.response
        return EvalResult(
            case=case.name,
            purpose=case.purpose,
            game_version=version,
            provider=config.provider,
            requested_model=model,
            final_model=response.model,
            elapsed_seconds=round(time.monotonic() - started, 3),
            response=response.text,
            provider_error=None,
            schema_fallback_used=response.schema_fallback_used,
            assembled_system_prompt=recorder.system_prompt,
            assembled_user_prompt=recorder.user_prompt,
        )
    except Exception as exc:
        return EvalResult(
            case=case.name,
            purpose=case.purpose,
            game_version=version,
            provider=config.provider,
            requested_model=model,
            final_model=None,
            elapsed_seconds=round(time.monotonic() - started, 3),
            response=None,
            # Local evals record the underlying failure, not the user-facing wrapper.
            provider_error=str(
                exc.__cause__
                if getattr(exc, "code", None) == "ADVISOR_INTERNAL_ERROR" and exc.__cause__
                else exc
            ),
            schema_fallback_used=False,
            assembled_system_prompt=recorder.system_prompt,
            assembled_user_prompt=recorder.user_prompt,
        )
    finally:
        close = getattr(generator, "close", None)
        if callable(close):
            close()
        if companion is not None and companion.client is not None:
            companion.client.close()
        if gemini_client is not None:
            gemini_client.close()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=tuple(EVAL_VERSIONS), default="pegasus")
    parser.add_argument(
        "--provider",
        default=ADVISOR_PROVIDER_OPENROUTER,
        choices=["gemini", "openrouter", "ollama", "lm_studio", "custom"],
    )
    parser.add_argument("--models", nargs="+", help="Exact model IDs to test")
    parser.add_argument("--base-url", help="OpenAI-compatible API base URL")
    parser.add_argument(
        "--snapshots-dir",
        type=Path,
        help="Override the versioned snapshot directory for controlled comparisons",
    )
    parser.add_argument("--timeout", type=float, default=180.0)
    parser.add_argument("--max-output-tokens", type=int, default=1200)
    parser.add_argument(
        "--repeats", type=int, default=1, help="Independent samples per model and case"
    )
    parser.add_argument("--case", action="append", dest="case_names")
    parser.add_argument(
        "--experimental-applicability",
        action="store_true",
        help="Opt into pruning scoped rules after section selection; disabled in app defaults",
    )
    parser.add_argument(
        "--split", choices=["all", "regression", "development", "holdout"], default="all"
    )
    parser.add_argument(
        "--variant", default="candidate", help="Comparison label, never sent to the model"
    )
    parser.add_argument(
        "--json-out",
        type=Path,
        default=Path("tmp/game-knowledge-eval.json"),
    )
    parser.add_argument("--list", action="store_true", help="List cases without making calls")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.repeats < 1:
        print("--repeats must be positive.", file=sys.stderr)
        return 2
    cases = build_cases(args.suite)
    split = getattr(args, "split", "all")
    if split != "all":
        cases = [case for case in cases if case.split == split]
    if args.case_names:
        selected = set(args.case_names)
        cases = [case for case in cases if case.name in selected]
        missing = selected - {case.name for case in cases}
        if missing:
            print(f"Unknown cases: {', '.join(sorted(missing))}", file=sys.stderr)
            return 2

    if args.list:
        for case in cases:
            print(f"{case.name}\t{case.purpose}\t{case.split}\t{case.family}")
        return 0

    if not cases:
        print("No cases match the selected suite and split.", file=sys.stderr)
        return 2

    models = args.models
    if not models:
        if args.provider == ADVISOR_PROVIDER_OPENROUTER:
            models = DEFAULT_OPENROUTER_MODELS
        else:
            print("Pass at least one exact model ID with --models.", file=sys.stderr)
            return 2

    results: list[EvalResult] = []
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "suite": args.suite,
        "variant": getattr(args, "variant", "candidate"),
        "split": split,
        "suite_default_game_version": EVAL_VERSIONS[args.suite],
        "advisor_knowledge_selection": (
            "experimental_post_selection_applicability"
            if getattr(args, "experimental_applicability", False)
            else "production_section_retrieval"
        ),
        "provider": args.provider,
        "models": models,
        "repeats": args.repeats,
        "human_review_scale": [
            "accurate",
            "acceptable",
            "concerning",
            "materially_incorrect",
        ],
        "review_rubric": REVIEW_RUBRIC,
        "cases": [asdict(case) for case in cases],
        "results": [asdict(result) for result in results],
    }
    args.json_out.parent.mkdir(parents=True, exist_ok=True)
    for repetition in range(1, args.repeats + 1):
        for model in models:
            print(f"\n## {model}, repetition {repetition}", flush=True)
            for case in cases:
                result = run_case(args, model, case)
                result.repetition = repetition
                results.append(result)
                status = "ERROR" if result.provider_error else "RECORDED"
                print(f"{status:8} {case.name:28} {result.elapsed_seconds:7.2f}s", flush=True)
                payload["results"] = [asdict(item) for item in results]
                args.json_out.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"\nRaw responses saved to {args.json_out}")
    print("Semantic labels are intentionally blank pending human review.")
    return 1 if any(result.provider_error for result in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
