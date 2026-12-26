from __future__ import annotations

import contextlib
import logging
from collections import Counter

# Rust bridge for Clausewitz parsing (required for session mode)
from stellaris_companion.rust_bridge import ParserError, _get_active_session

from .game_vocabulary import WAR_IN_HEAVEN_FLAG
from .geography import UNKNOWN_EMPIRE_NAME
from .save_values import (
    agreement_in_force,
    block,
    ethics_of,
    has_truce,
    is_yes,
    one,
    repeated,
    text,
)

logger = logging.getLogger(__name__)

# More than any player has. The history compares the whole list, so a cut one would show
# subjects as lost.
MAX_SUBJECTS = 500

# Treaties and stances between two empires, as (name here, key in the save's
# relation block). The save keys were read off real saves, except defensive_pact,
# which no available save contains and which follows the game's own trigger name
# (has_defensive_pact).
_TREATY_KEYS = (
    ("defensive_pact", "defensive_pact"),
    ("non_aggression_pact", "non_aggression_pledge"),
    ("commercial_pact", "commercial_pact"),
    ("migration_treaty", "migration_access"),
    ("closed_borders", "closed_borders"),
    ("rival", "is_rival"),
)

# The intel score at which the game shows each fact about another empire. Its files
# common/intel_levels and common/intel_categories (4.6.2) turn a score into a level for
# each category, and a level into what is shown.
INTEL_RIVALRIES = 20  # diplomacy 1: rivalries
INTEL_FLEET_COMPARISON = 30  # military 1: relative_fleet
INTEL_OPINIONS = 50  # diplomacy 2: opinion_breakdown
INTEL_ALL_FLEETS = 90  # military 3: intel_military_fleets
# RELATIVE_POWER_SUPERIOR and RELATIVE_POWER_OVERWHELMING in the game's defines.
_SUPERIOR = 1.5
_OVERWHELMING = 2.5
_OPINIONS_LISTED = 3

# Country types that count as diplomatic "empires" for the known-empires tally.
# Everything else in a relations_manager (enclaves, marauders, drones/space fauna,
# pre-FTL primitives, internal event factions) is a relation record but not an
# empire you've made contact with.
DIPLOMATIC_EMPIRE_TYPES = frozenset({"default", "fallen_empire", "awakened_fallen_empire"})


def _is_diplomatic_empire(country_type) -> bool:
    """True if a target country type counts as a known empire (not a special entity)."""
    return country_type in DIPLOMATIC_EMPIRE_TYPES


def _summarize_relation_types(relations: list[dict]) -> dict:
    """Count relations by target country type and how many are real empires.

    Returns ``{"empire_count": int, "by_type": {type: count}}``. ``empire_count`` is
    the count the in-game contacts list roughly reflects; ``relation_count`` (kept
    separately) remains the raw total including special entities.

    When relation entries include explicit ``has_contact`` flags, uncontacted
    entries are excluded from the contacted empire tally and breakdown.
    """
    has_contact_flags = any("has_contact" in rel for rel in relations)
    by_type: dict[str, int] = {}
    empire_count = 0
    for rel in relations:
        if has_contact_flags and not rel.get("has_contact"):
            continue
        ctype = rel.get("country_type") or "unknown"
        by_type[ctype] = by_type.get(ctype, 0) + 1
        if _is_diplomatic_empire(rel.get("country_type")):
            empire_count += 1
    return {"empire_count": empire_count, "by_type": by_type}


def _format_resolution_name(type_key: str) -> str:
    """Convert a resolution type key to a human-readable name.

    Examples:
        resolution_galactic_market_form → Galactic Market: Form
        resolution_greatergood_workers_rights → Greater Good: Workers Rights
        resolution_mutualdefense_the_readied_shield → Mutual Defense: The Readied Shield
        resolution_sanctions_administrative_2 → Sanctions: Administrative 2
        resolution_commerce_repeal_1 → Commerce: Repeal 1
    """
    # Strip "resolution_" prefix
    key = type_key.removeprefix("resolution_")
    if not key:
        return type_key

    # Known category prefixes (order matters — longest match first)
    categories = [
        ("galactic_market_ban_", "Galactic Market Ban: "),
        ("galactic_market_", "Galactic Market: "),
        ("galacticreforms_", "Galactic Reforms: "),
        ("galacticstudies_", "Galactic Studies: "),
        ("greatergood_", "Greater Good: "),
        ("mutualdefense_", "Mutual Defense: "),
        ("bureaucraticsurveillance_", "Bureaucratic Surveillance: "),
        ("defenseprivatization_", "Defense Privatization: "),
        ("intergalacticdirective_", "Intergalactic Directive: "),
        ("rulesofwar_", "Rules of War: "),
        ("commerce_", "Commerce: "),
        ("ecology_", "Ecology: "),
        ("industry_", "Industry: "),
        ("divinity_", "Divinity: "),
        ("sanctions_", "Sanctions: "),
        ("community_", "Community: "),
        ("development_", "Development: "),
        ("tiyanki_", "Tiyanki: "),
    ]

    for prefix, display in categories:
        if key.startswith(prefix):
            name_part = key[len(prefix) :]
            return display + name_part.replace("_", " ").title()

    # Fallback: just titlecase the whole thing
    return key.replace("_", " ").title()


def _number(value: object) -> float | None:
    try:
        return float(one(value))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _years_between(earlier: str | None, later: str | None) -> int | None:
    """Whole years from one save date ("2305.08.11") to another."""
    try:
        start = [int(part) for part in str(earlier).split(".")]
        end = [int(part) for part in str(later).split(".")]
    except ValueError:
        return None
    return end[0] - start[0] - (end[1:] < start[1:])


def _intel_scores(player_country: dict) -> dict[int, float]:
    """The player's intel on each empire, by country ID."""
    intel: dict[int, float] = {}
    for pair in repeated(block(player_country.get("intel_manager")).get("intel")):
        if isinstance(pair, list) and len(pair) == 2 and str(pair[0]).isdigit():
            score = _number(block(pair[1]).get("intel"))
            if score is not None:
                intel[int(pair[0])] = score
    return intel


def _fleet_comparison(power: float, our_power: float) -> str:
    if our_power:
        ratio = power / our_power
    else:
        ratio = _OVERWHELMING if power else 1.0
    if ratio >= _OVERWHELMING:
        return "much stronger than ours"
    if ratio >= _SUPERIOR:
        return "stronger than ours"
    if ratio <= 1 / _OVERWHELMING:
        return "much weaker than ours"
    if ratio <= 1 / _SUPERIOR:
        return "weaker than ours"
    return "equivalent to ours (neither is 1.5 times the other)"


def opinion_summary(relations: list[dict]) -> dict[str, int]:
    """Count relations by how the other side sees the player.

    Falls back to the player's own opinion of them when theirs is not recorded.
    Relations with neither are counted as ``unknown``, which is present only then.
    """
    counts = {"positive": 0, "negative": 0, "neutral": 0}
    for relation in relations:
        opinion = relation.get("opinion_of_player", relation.get("opinion"))
        if not isinstance(opinion, (int, float)) or isinstance(opinion, bool):
            counts["unknown"] = counts.get("unknown", 0) + 1
        elif opinion:
            counts["positive" if opinion > 0 else "negative"] += 1
        else:
            counts["neutral"] += 1
    return {**counts, "total_contacts": len(relations)}


class DiplomacyMixin:
    """Domain methods extracted from the original SaveExtractor."""

    def get_diplomacy(self, *, include_uncontacted: bool = False) -> dict:
        """Get the player's diplomatic relations.

        Requires Rust session mode to be active.

        Args:
            include_uncontacted: If False (default), gate relations on
                ``communications=yes`` when contact tracking is present in the
                save to prevent pre-contact spoilers.

        Returns:
            Dict with relations, treaties, and diplomatic status with other empires

        Raises:
            ParserError: If no Rust session is active
        """
        return self._get_diplomacy_rust(include_uncontacted=include_uncontacted)

    @staticmethod
    def _relation_toward(country: object, country_id: int) -> dict:
        """A country's relation entry for another one; ``{}`` when it has none."""
        manager = block(country.get("relations_manager")) if isinstance(country, dict) else {}
        for relation in repeated(manager.get("relation")):
            if isinstance(relation, dict) and str(relation.get("country")) == str(country_id):
                return relation
        return {}

    def _get_diplomacy_rust(self, *, include_uncontacted: bool = False) -> dict:
        """Get the player's relations and treaties from the parsed country entry."""
        result = {
            "relations": [],
            "treaties": [],
            "allies": [],
            "rivals": [],
            "federation": None,
            "defensive_pacts": [],
            "non_aggression_pacts": [],
            "closed_borders": [],
            "migration_treaties": [],
            "commercial_pacts": [],
        }

        player_id = self.get_player_empire_id()

        # Get country name mappings for resolving IDs to empire names
        country_names = self._get_country_names_map()

        # Get country authorities for megacorp detection
        country_authorities = self._get_country_authorities_map()

        # Get country ethics for diplomatic context
        country_ethics = self._get_country_ethics_map()

        # Use cached player country entry for federation ID lookup
        federation_id = None
        player_country = self._get_player_country_entry(player_id)
        if player_country and isinstance(player_country, dict):
            fed_val = player_country.get("federation")
            if fed_val and fed_val != "4294967295" and fed_val != 4294967295:
                with contextlib.suppress(ValueError, TypeError):
                    federation_id = int(fed_val)

        if not _get_active_session():
            raise ParserError("Rust session required for get_diplomacy()")
        if not isinstance(player_country, dict):
            result["error"] = "Could not find player country"
            return result
        relations_manager = player_country.get("relations_manager")
        if not isinstance(relations_manager, dict):
            result["error"] = "Could not find relations_manager section"
            return result

        contacted_ids = self._get_contacted_country_ids()

        relations_found: list[dict] = []
        allies: list[dict] = []
        treaties: list[dict] = []
        partners: dict[str, list[dict]] = {name: [] for name, _ in _TREATY_KEYS}

        for relation in repeated(relations_manager.get("relation")):
            if not isinstance(relation, dict) or str(relation.get("owner")) != str(player_id):
                continue
            try:
                target_country_id = int(relation["country"])
            except (KeyError, TypeError, ValueError):
                continue

            has_contact = is_yes(relation.get("communications")) or (
                contacted_ids is not None and target_country_id in contacted_ids
            )
            if not include_uncontacted and contacted_ids is not None and not has_contact:
                continue

            empire_name = country_names.get(target_country_id, f"Empire {target_country_id}")
            relation_info: dict = {"country_id": target_country_id, "empire_name": empire_name}

            # Record the target's country type so callers can distinguish real
            # empires from special entities (enclaves, marauders, primitives, etc.).
            target_country = self._get_countries_cached().get(str(target_country_id))
            if isinstance(target_country, dict):
                ctype = text(target_country.get("type"))
                if ctype:
                    relation_info["country_type"] = ctype

            # Add authority and megacorp detection
            authority = country_authorities.get(target_country_id)
            if authority:
                relation_info["authority"] = authority
                relation_info["is_megacorp"] = authority == "auth_corporate"

            # Add ethics
            ethics = country_ethics.get(target_country_id)
            if ethics:
                relation_info["ethics"] = ethics

            with contextlib.suppress(KeyError, TypeError, ValueError):
                relation_info["trust"] = int(float(relation["trust"]))
            with contextlib.suppress(KeyError, TypeError, ValueError):
                relation_info["opinion"] = int(float(relation["relation_current"]))

            # The other empire's own entry for the player: its opinion of the player and
            # the stances it took, which the player's entry does not hold.
            theirs = self._relation_toward(target_country, player_id)
            with contextlib.suppress(KeyError, TypeError, ValueError):
                relation_info["opinion_of_player"] = int(float(theirs["relation_current"]))
            if is_yes(theirs.get("is_rival")):
                relation_info["rivals_player"] = True
            if is_yes(theirs.get("closed_borders")):
                relation_info["closed_borders_to_player"] = True

            partner = {"id": target_country_id, "name": empire_name}
            # `alliance` marks an ally (a fellow federation member); it is not a
            # defensive pact, which has its own key.
            if is_yes(relation.get("alliance")):
                relation_info["alliance"] = True
                allies.append(partner)

            for treaty, save_key in _TREATY_KEYS:
                if not is_yes(relation.get(save_key)):
                    continue
                relation_info[treaty] = True
                partners[treaty].append(partner)
                treaties.append(
                    {"country_id": target_country_id, "empire_name": empire_name, "type": treaty}
                )

            if is_yes(relation.get("research_agreement")):
                relation_info["research_agreement"] = True
                treaties.append(
                    {
                        "country_id": target_country_id,
                        "empire_name": empire_name,
                        "type": "research_agreement",
                    }
                )
            if is_yes(relation.get("embassy")):
                relation_info["embassy"] = True
            if has_truce(relation):
                relation_info["has_truce"] = True
            if has_contact:
                relation_info["has_contact"] = True
            elif contacted_ids is not None:
                relation_info["has_contact"] = False

            relations_found.append(relation_info)

        # Build result
        result["relations"] = relations_found
        result["allies"] = allies
        result["rivals"] = partners["rival"]
        result["defensive_pacts"] = partners["defensive_pact"]
        result["non_aggression_pacts"] = partners["non_aggression_pact"]
        result["closed_borders"] = partners["closed_borders"]
        result["migration_treaties"] = partners["migration_treaty"]
        result["commercial_pacts"] = partners["commercial_pact"]
        result["treaties"] = treaties
        result["relation_count"] = len(relations_found)
        # Segment relations by target type: empire_count reflects actual known
        # empires (what the in-game contacts list roughly shows), while
        # relation_count stays the raw total including enclaves/marauders/etc.
        type_summary = _summarize_relation_types(relations_found)
        result["empire_count"] = type_summary["empire_count"]
        result["relations_by_type"] = type_summary["by_type"]
        result["federation"] = federation_id

        # Summarize by opinion
        result["summary"] = opinion_summary(relations_found)

        known_empires = self._known_empires(player_country, player_id, country_names)
        if known_empires:
            result["known_empires"] = known_empires

        return result

    def _known_empires(
        self, player_country: dict, player_id: int, country_names: dict[int, str]
    ) -> dict[str, dict]:
        """What the player's intel shows of each ordinary empire they have met.

        Its fleet beside the player's, its rivals, and how it and the other met empires
        see each other. ``relations`` only holds opinions that involve the player.
        """
        contacted = self._get_contacted_country_ids()
        intel = _intel_scores(player_country)
        if not contacted or not intel:
            return {}

        empires = {}
        for country_id in sorted(contacted - {player_id}):
            country = self._get_countries_cached().get(str(country_id))
            if isinstance(country, dict) and _is_diplomatic_empire(text(country.get("type"))):
                empires[country_id] = country

        names = {key: country_names.get(key, f"Empire {key}") for key in empires}
        shared = {name for name, count in Counter(names.values()).items() if count > 1}

        def name_of(country_id: int) -> str:
            # Two empires can share a name. The ID keeps their entries apart.
            name = names[country_id]
            return f"{name} ({country_id})" if name in shared else name

        # Who thinks what of whom, and who rivals whom, as far as intel shows it.
        opinions: list[tuple[int, int, int]] = []
        rivals: dict[int, list[str]] = {}
        opinions_of_player: dict[int, int] = {}
        for holder, country in empires.items():
            for relation in repeated(block(country.get("relations_manager")).get("relation")):
                if not isinstance(relation, dict) or not text(relation.get("country")).isdigit():
                    continue
                target = int(text(relation.get("country")))
                opinion = _number(relation.get("relation_current"))
                if target == player_id and opinion is not None:
                    opinions_of_player[holder] = int(opinion)
                if target not in empires:
                    continue
                seen_from = max(intel.get(holder, 0), intel.get(target, 0))
                if is_yes(relation.get("is_rival")) and seen_from >= INTEL_RIVALRIES:
                    rivals.setdefault(holder, []).append(name_of(target))
                if opinion and intel.get(holder, 0) >= INTEL_OPINIONS:
                    opinions.append((int(opinion), holder, target))
        opinions.sort()

        def strongest(rows: list[tuple[int, int, int]], side: int) -> dict[str, int]:
            return {name_of(row[side]): row[0] for row in rows[:_OPINIONS_LISTED]}

        our_power = _number(player_country.get("military_power"))
        found: dict[str, dict] = {}
        for country_id, country in empires.items():
            if text(country.get("type")) != "default":
                continue  # fallen empires have a section of their own
            score = intel.get(country_id, 0)
            entry: dict = {"country_id": country_id, "intel": int(score)}
            if country_id in opinions_of_player:
                entry["opinion_of_player"] = opinions_of_player[country_id]
            power = _number(country.get("military_power"))
            if power is not None and score >= INTEL_ALL_FLEETS:
                entry["military_power"] = round(power)
                if our_power:
                    entry["times_our_military_power"] = round(power / our_power, 2)
                capacity = _number(country.get("used_naval_capacity"))
                if capacity is not None:
                    entry["naval_capacity_used"] = int(capacity)
            elif None not in (power, our_power) and score >= INTEL_FLEET_COMPARISON:
                entry["fleet"] = _fleet_comparison(power, our_power)
            if rivals.get(country_id):
                entry["rivals"] = rivals[country_id]
            own = [row for row in opinions if row[1] == country_id]
            of_it = [row for row in opinions if row[2] == country_id]
            entry.update(
                {
                    key: value
                    for key, value in (
                        ("dislikes", strongest([row for row in own if row[0] < 0], 2)),
                        ("disliked_by", strongest([row for row in of_it if row[0] < 0], 1)),
                        ("liked_by", strongest([row for row in of_it[::-1] if row[0] > 0], 1)),
                    )
                    if value
                }
            )
            found[name_of(country_id)] = entry
        return found

    def get_federation_details(self) -> dict:
        """Get details for the player's federation (if any).

        Requires Rust session mode to be active.

        Raises:
            ParserError: If no Rust session is active
        """
        return self._get_federation_details_rust()

    def _get_federation_details_rust(self) -> dict:
        """Rust-optimized version using get_entry.

        Uses direct parsed JSON access instead of regex on raw gamestate.
        Benefits:
        - No regex parsing on raw text
        - No truncation limits
        - Handles nested structures correctly
        """
        session = _get_active_session()
        if not session:
            raise ParserError("Rust session required - use 'with session(save_path):' context")

        result = {
            "federation_id": None,
            "name": None,
            "type": None,
            "level": None,
            "cohesion": None,
            "experience": None,
            "laws": {},
            "members": [],
            "member_names": [],
            "president": None,
            "president_name": None,
        }

        # Get player's country entry via Rust session
        player_id = self.get_player_empire_id()
        player_country = self._get_player_country_entry(player_id)
        if not player_country or not isinstance(player_country, dict):
            return result

        # Get federation ID from player's country data
        fed_id = player_country.get("federation")
        if fed_id is None:
            return result

        try:
            fed_id = int(fed_id)
        except (ValueError, TypeError):
            return result

        # 4294967295 represents "none" in Stellaris
        if fed_id == 4294967295:
            return result

        result["federation_id"] = fed_id

        # Get federation entry directly by ID
        fed_entry = session.get_entry("federation", str(fed_id))
        if not fed_entry or not isinstance(fed_entry, dict):
            return result

        result["name"] = self.resolve_name(fed_entry.get("name"), default=None).display

        # Extract president (try 'leader' first, then 'president')
        leader = fed_entry.get("leader")
        if leader is not None:
            with contextlib.suppress(ValueError, TypeError):
                result["president"] = int(leader)
        president = fed_entry.get("president")
        if president is not None:
            with contextlib.suppress(ValueError, TypeError):
                result["president"] = int(president)

        # Extract members
        members = fed_entry.get("members")
        if members and isinstance(members, list):
            member_ids = []
            for m in members:
                try:
                    member_ids.append(int(m))
                except (ValueError, TypeError):
                    continue
            result["members"] = member_ids

        country_names = self._get_country_names_map()
        result["member_names"] = [
            country_names.get(member_id, f"Empire {member_id}") for member_id in result["members"]
        ]
        if result["president"] is not None:
            result["president_name"] = country_names.get(
                result["president"], f"Empire {result['president']}"
            )

        # Extract federation_progression data
        progression = fed_entry.get("federation_progression")
        if progression and isinstance(progression, dict):
            # Federation type
            fed_type = progression.get("federation_type")
            if not fed_type:
                fed_type = progression.get("type")
            if fed_type and isinstance(fed_type, str):
                result["type"] = fed_type

            # Experience (can be string or number)
            exp = progression.get("experience")
            if exp is not None:
                try:
                    exp_str = str(exp)
                    result["experience"] = float(exp_str) if "." in exp_str else int(exp_str)
                except (ValueError, TypeError):
                    pass

            # Cohesion (can be string or number)
            cohesion = progression.get("cohesion")
            if cohesion is not None:
                try:
                    coh_str = str(cohesion)
                    result["cohesion"] = float(coh_str) if "." in coh_str else int(coh_str)
                except (ValueError, TypeError):
                    pass

            # Level (try 'levels' first, then 'level')
            level = progression.get("levels")
            if level is None:
                level = progression.get("level")
            if level is not None:
                with contextlib.suppress(ValueError, TypeError):
                    result["level"] = int(level)

            # Laws
            laws = progression.get("laws")
            if laws and isinstance(laws, dict):
                for key, value in laws.items():
                    if isinstance(value, str):
                        result["laws"][key] = value
                    else:
                        result["laws"][key] = str(value)

        return result

    def get_galactic_community(
        self,
        limit_members: int = 50,
        limit_resolutions: int = 100,
        limit_council: int = 10,
    ) -> dict:
        """Get a compact summary of the Galactic Community and Council.

        Requires Rust session mode to be active.

        Raises:
            ParserError: If no Rust session is active
        """
        return self._get_galactic_community_rust(limit_members, limit_resolutions, limit_council)

    def _get_galactic_community_rust(
        self,
        limit_members: int = 50,
        limit_resolutions: int = 100,
        limit_council: int = 10,
    ) -> dict:
        """Rust-optimized version using extract_sections.

        Uses direct parsed JSON access instead of regex on raw gamestate.
        Benefits:
        - No regex parsing on raw text
        - No truncation limits
        - Handles nested structures correctly
        """
        session = _get_active_session()
        if not session:
            raise ParserError("Rust session required - use 'with session(save_path):' context")

        result = {
            "members": [],
            "members_count": 0,
            "player_is_member": False,
            "council_members": [],
            "council_positions": None,
            "council_veto": None,
            "emissaries_count": 0,
            "voting_resolution_id": None,
            "last_resolution_id": None,
            "days_until_election": None,
            "community_formed": None,
            "council_established": None,
            "proposed_count": 0,
            "passed_count": 0,
            "failed_count": 0,
            "resolutions": {
                "proposed": [],
                "passed": [],
                "failed": [],
            },
        }

        # Use extract_sections for this small top-level section
        data = session.extract_sections(["galactic_community"])
        gc = data.get("galactic_community")

        # Section might not exist if no galactic community formed
        if not gc or not isinstance(gc, dict):
            return result

        def parse_int_list(value) -> list[int]:
            """Convert parsed list of string IDs to integers, filtering invalid values."""
            if not value:
                return []
            if isinstance(value, list):
                result_list = []
                for v in value:
                    try:
                        int_val = int(v)
                        # Filter out 4294967295 (represents "none" in Stellaris)
                        if int_val != 4294967295:
                            result_list.append(int_val)
                    except (ValueError, TypeError):
                        continue
                return result_list
            return []

        # Extract member lists
        members = parse_int_list(gc.get("members"))
        council = parse_int_list(gc.get("council"))
        proposed = parse_int_list(gc.get("proposed"))
        passed = parse_int_list(gc.get("passed"))
        failed = parse_int_list(gc.get("failed"))
        emissaries = parse_int_list(gc.get("emissaries"))

        result["members_count"] = len(members)
        result["members"] = members[: max(0, int(limit_members))]
        result["council_members"] = council[: max(0, int(limit_council))]

        player_id = self.get_player_empire_id()
        result["player_is_member"] = player_id in members
        result["player_on_council"] = player_id in council
        if council:
            country_names = self._get_country_names_map()
            contacted = self._get_contacted_country_ids()
            result["council_member_names"] = [
                country_names.get(cid, f"Empire {cid}")
                if cid == player_id or contacted is None or cid in contacted
                else UNKNOWN_EMPIRE_NAME
                for cid in result["council_members"]
            ]

        result["proposed_count"] = len(proposed)
        result["passed_count"] = len(passed)
        result["failed_count"] = len(failed)

        # Resolve resolution IDs to type names from the `resolution` section
        all_ids = set(proposed + passed + failed)
        voting_raw = gc.get("voting")
        if voting_raw is not None:
            with contextlib.suppress(ValueError, TypeError):
                all_ids.add(int(voting_raw))
        all_ids.discard(4294967295)
        resolution_names = self._resolve_resolution_names(session, all_ids)

        def _named_resolutions(id_list: list[int], limit: int) -> list[dict]:
            """Convert ID list to list of {id, name} dicts."""
            out = []
            for rid in id_list[:limit]:
                entry: dict = {"id": rid}
                name = resolution_names.get(rid)
                if name:
                    entry["name"] = name
                out.append(entry)
            return out

        cap = max(0, int(limit_resolutions))
        result["resolutions"]["proposed"] = _named_resolutions(proposed, cap)
        result["resolutions"]["passed"] = _named_resolutions(passed, cap)
        result["resolutions"]["failed"] = _named_resolutions(failed, cap)

        # Extract scalar values from parsed dict
        voting = gc.get("voting")
        if voting is not None:
            with contextlib.suppress(ValueError, TypeError):
                vid = int(voting)
                if vid != 4294967295:
                    result["voting_resolution_id"] = vid
                    vname = resolution_names.get(vid)
                    if vname:
                        result["voting_resolution_name"] = vname

        last = gc.get("last")
        if last is not None:
            with contextlib.suppress(ValueError, TypeError):
                if int(last) != 4294967295:
                    result["last_resolution_id"] = int(last)

        days = gc.get("days")
        if days is not None:
            with contextlib.suppress(ValueError, TypeError):
                result["days_until_election"] = int(days)

        # String values
        community_formed = gc.get("community_formed")
        if community_formed and isinstance(community_formed, str):
            result["community_formed"] = community_formed

        council_established = gc.get("council_established")
        if council_established and isinstance(council_established, str):
            result["council_established"] = council_established

        # Integer values
        council_positions = gc.get("council_positions")
        if council_positions is not None:
            with contextlib.suppress(ValueError, TypeError):
                result["council_positions"] = int(council_positions)

        # Boolean value (stored as "yes"/"no" string)
        council_veto = gc.get("council_veto")
        if council_veto is not None:
            result["council_veto"] = council_veto == "yes"

        result["emissaries_count"] = len(emissaries)

        return result

    @staticmethod
    def _resolve_resolution_names(session, resolution_ids: set[int]) -> dict[int, str]:
        """Look up resolution type names from the `resolution` section.

        Fetches the resolution section and maps each ID to a cleaned-up
        human-readable name derived from the type key.

        Args:
            session: Active Rust parser session.
            resolution_ids: Set of resolution IDs to resolve.

        Returns:
            Dict mapping resolution ID to display name.
        """
        if not resolution_ids:
            return {}

        try:
            data = session.extract_sections(["resolution"])
            res_section = data.get("resolution")
            if not isinstance(res_section, dict):
                return {}
        except Exception:
            return {}

        names: dict[int, str] = {}
        for rid in resolution_ids:
            entry = res_section.get(str(rid))
            if not isinstance(entry, dict):
                continue
            type_key = entry.get("type")
            if not type_key or not isinstance(type_key, str):
                continue
            names[rid] = _format_resolution_name(type_key)

        return names

    def get_subjects(self, limit: int = 25) -> dict:
        """Get subject/overlord agreements involving the player.

        Parses the top-level `agreements` section (Overlord DLC style).
        Returns compact summaries only (no huge discrete term payloads).

        Requires Rust session mode to be active.

        Raises:
            ParserError: If no Rust session is active
        """
        return self._get_subjects_rust(limit)

    def _get_subjects_rust(self, limit: int = 25) -> dict:
        """Rust-optimized version using extract_sections.

        Uses direct parsed JSON access instead of regex on raw gamestate.
        Benefits:
        - No regex parsing on raw text
        - No truncation limits
        - Handles nested structures correctly
        """
        session = _get_active_session()
        if not session:
            raise ParserError("Rust session required - use 'with session(save_path):' context")

        result = {
            "player_id": self.get_player_empire_id(),
            "as_overlord": {"subjects": [], "count": 0},
            "as_subject": {"overlords": [], "count": 0},
            "unaccepted": [],
            "count": 0,
        }

        # Use extract_sections for this section
        data = session.extract_sections(["agreements"])
        agreements_section = data.get("agreements")

        # Section might not exist if no agreements
        if not agreements_section or not isinstance(agreements_section, dict):
            return result

        # The inner 'agreements' dict contains the actual entries
        inner_agreements = agreements_section.get("agreements")
        if not inner_agreements or not isinstance(inner_agreements, dict):
            return result

        player_id = result["player_id"]
        country_names = self._get_country_names_map()
        overlord_entries: list[dict] = []
        subject_entries: list[dict] = []
        unaccepted: list[dict] = []
        today = self.get_metadata().get("date")

        def parse_terms_rust(term_data: dict) -> dict:
            """Parse term_data from parsed dict structure."""
            if not isinstance(term_data, dict):
                return {}

            terms: dict = {}

            # Boolean fields (convert "yes"/"no" to bool)
            for bool_key in [
                "can_subject_be_integrated",
                "can_subject_do_diplomacy",
                "can_subject_vote",
                "has_access",
                "has_sensors",
                "has_cooldown_on_first_renegotiation",
            ]:
                val = term_data.get(bool_key)
                if val is not None:
                    terms[bool_key] = (val == "yes") if isinstance(val, str) else bool(val)

            # String fields
            for str_key in [
                "joins_overlord_wars",
                "calls_overlord_to_war",
                "subject_expansion_type",
            ]:
                val = term_data.get(str_key)
                if val and isinstance(val, str):
                    terms[str_key] = val

            # Agreement preset
            preset = term_data.get("agreement_preset")
            if preset and isinstance(preset, str):
                terms["agreement_preset"] = preset

            # Forced initial loyalty
            fil = term_data.get("forced_initial_loyalty")
            if fil is not None:
                with contextlib.suppress(ValueError, TypeError):
                    terms["forced_initial_loyalty"] = int(fil)

            # Discrete terms (list of {key, value} dicts)
            discrete_terms = term_data.get("discrete_terms")
            if discrete_terms and isinstance(discrete_terms, list):
                parsed_discrete = {}
                for item in discrete_terms:
                    if isinstance(item, dict):
                        k = item.get("key")
                        v = item.get("value")
                        if k and v:
                            parsed_discrete[str(k)] = str(v)
                if parsed_discrete:
                    terms["discrete_terms"] = parsed_discrete

            # Resource terms (list of {key, value} dicts)
            resource_terms = term_data.get("resource_terms")
            if resource_terms and isinstance(resource_terms, list):
                parsed_resource = {}
                for item in resource_terms:
                    if isinstance(item, dict):
                        k = item.get("key")
                        v = item.get("value")
                        if k and v is not None:
                            try:
                                parsed_resource[str(k)] = float(v)
                            except (ValueError, TypeError):
                                continue
                if parsed_resource:
                    terms["resource_terms"] = parsed_resource

            return terms

        # Iterate through all agreements
        for agreement_id, adata in inner_agreements.items():
            if not isinstance(adata, dict):
                continue

            # Get owner and target IDs
            owner = adata.get("owner")
            target = adata.get("target")
            if owner is None or target is None:
                continue

            try:
                owner_id = int(owner)
                target_id = int(target)
            except (ValueError, TypeError):
                continue

            # 4294967295 represents "none" in Stellaris
            if owner_id == 4294967295 or target_id == 4294967295:
                continue

            # Extract basic fields
            active_status = adata.get("active_status")
            date_added = adata.get("date_added")
            date_changed = adata.get("date_changed")

            # Parse term_data
            term_data_dict = adata.get("term_data", {})
            term_data = parse_terms_rust(term_data_dict) if isinstance(term_data_dict, dict) else {}

            # Parse subject_specialization
            specialization = None
            spec_level = None
            spec_data = adata.get("subject_specialization")
            if spec_data and isinstance(spec_data, dict):
                spec_type = spec_data.get("specialist_type")
                if spec_type and isinstance(spec_type, str):
                    specialization = spec_type
                level = spec_data.get("level")
                if level is not None:
                    try:
                        spec_level = int(level)
                    except (ValueError, TypeError):
                        spec_level = 0

            entry = {
                "agreement_id": str(agreement_id),
                "owner_id": owner_id,
                "owner_empire_name": country_names.get(owner_id, f"Empire {owner_id}"),
                "target_id": target_id,
                "target_empire_name": country_names.get(target_id, f"Empire {target_id}"),
                "active_status": (active_status if isinstance(active_status, str) else None),
                "date_added": date_added if isinstance(date_added, str) else None,
                "date_changed": date_changed if isinstance(date_changed, str) else None,
                "preset": term_data.get("agreement_preset"),
                "specialization": specialization,
                "specialization_level": spec_level,
                "terms": term_data,
            }

            if player_id in (owner_id, target_id) and not agreement_in_force(adata):
                entry["years_ago"] = _years_between(entry["date_changed"], today)
                unaccepted.append(entry)
                continue
            if owner_id == player_id:
                overlord_entries.append(entry)
            if target_id == player_id:
                subject_entries.append(entry)

        # Sort as in regex version
        overlord_entries.sort(key=lambda e: (e.get("preset") or "", e.get("target_id", 0)))
        subject_entries.sort(key=lambda e: (e.get("preset") or "", e.get("owner_id", 0)))

        result["as_overlord"]["count"] = len(overlord_entries)
        result["as_overlord"]["subjects"] = overlord_entries[
            : max(0, min(int(limit), MAX_SUBJECTS))
        ]
        result["as_subject"]["count"] = len(subject_entries)
        result["as_subject"]["overlords"] = subject_entries[: max(0, min(int(limit), MAX_SUBJECTS))]
        result["count"] = result["as_overlord"]["count"] + result["as_subject"]["count"]
        unaccepted.sort(key=lambda e: (e["years_ago"] is None, e["years_ago"] or 0))
        result["unaccepted"] = unaccepted

        return result

    def get_fallen_empires(self, *, include_uncontacted: bool = False) -> dict:
        """Get information about Fallen Empires (both dormant and awakened).

        Fallen Empires are ancient, powerful civilizations. They start dormant but can
        awaken in the late game, becoming major threats or allies.

        Requires Rust session mode to be active.

        Args:
            include_uncontacted: If False (default), gate Fallen Empires on
                ``communications=yes`` when contact tracking is present in the
                save to avoid spoiling uncontacted FEs.

        Returns:
            Dict with:
                - fallen_empires: List of visible FEs with status
                - dormant_count: Number still dormant
                - awakened_count: Number that have awakened
                - war_in_heaven: Whether War in Heaven is active

        Raises:
            ParserError: If no Rust session is active
        """
        return self._get_fallen_empires_rust(include_uncontacted=include_uncontacted)

    def _get_fallen_empires_rust(self, *, include_uncontacted: bool = False) -> dict:
        """Optimized Rust-based implementation of get_fallen_empires."""
        session = _get_active_session()
        if not session:
            raise ParserError("Rust session required - use 'with session(save_path):' context")

        result = {
            "fallen_empires": [],
            "dormant_count": 0,
            "awakened_count": 0,
            "total_count": 0,
            "war_in_heaven": False,
        }

        # Get player military power for comparison
        player_status = self.get_player_status()
        player_military = player_status.get("military_power", 0)
        player_id = self.get_player_empire_id()
        contacted_ids = None if include_uncontacted else self._get_contacted_country_ids()

        result["war_in_heaven"] = WAR_IN_HEAVEN_FLAG in self._get_global_flags()

        # FE archetype mapping by ethic and dormant/awakened status.
        fe_archetypes_dormant = {
            "xenophile": (
                "Enigmatic Observers",
                "Protect younger species, oppose purges and slavery",
            ),
            "xenophobe": (
                "Militant Isolationists",
                "Hostile if you colonize near them",
            ),
            "materialist": (
                "Keepers of Knowledge",
                "Hoard ancient technology and oppose dangerous AI research",
            ),
            "spiritualist": ("Holy Guardians", "Protect holy worlds, hate tomb worlds"),
        }
        fe_archetypes_awakened = {
            "xenophile": (
                "Benevolent Interventionists",
                'Awakened to "guide" and impose peace on younger races',
            ),
            "xenophobe": (
                "Jingoistic Reclaimers",
                "Awakened expansionists demanding submission",
            ),
            "materialist": (
                "Watchful Regulators",
                "Awakened empire policing advanced technology and AI",
            ),
            "spiritualist": (
                "Doctrinal Enforcers",
                "Awakened zealots enforcing spiritualist orthodoxy",
            ),
        }

        intel = _intel_scores(self._get_player_country_entry(player_id) or {})

        # Iterate countries once and filter for fallen empires
        # Uses cached country section to avoid redundant Rust IPC
        for cid, country in self._get_countries_cached().items():
            ctype = country.get("type")
            if ctype not in ("fallen_empire", "awakened_fallen_empire"):
                continue

            try:
                cid_int = int(cid)
            except (ValueError, TypeError):
                continue

            if contacted_ids is not None and cid_int not in contacted_ids:
                continue

            status = "awakened" if ctype == "awakened_fallen_empire" else "dormant"

            empire_info = {
                "country_id": cid_int,
                "name": self.resolve_name(
                    country.get("name"),
                    default="Unknown Fallen Empire",
                    context="country",
                ).display,
                "status": status,
                "archetype": "Unknown",
                "archetype_behavior": "",
                "military_power": 0,
                "power_ratio": 0.0,
                "ethics": None,
            }

            # A Fallen Empire is known by one ethic: the fanatic one when it has several.
            written = ethics_of(country)
            archetypes = fe_archetypes_awakened if status == "awakened" else fe_archetypes_dormant
            if written:
                empire_info["ethics"] = next((e for e in written if "fanatic" in e), written[0])
                ethic_str = empire_info["ethics"]
                if "gestalt" in ethic_str:
                    gov = country.get("government")
                    authority = text(gov.get("authority")) if isinstance(gov, dict) else ""
                    gov_type = text(gov.get("type")) if isinstance(gov, dict) else ""
                    if "hive" in authority or "hive" in gov_type:
                        empire_info["archetype"] = "Hive Fallen Empire"
                        empire_info["archetype_behavior"] = (
                            "Ancient fragmented hive consciousness guarding its territory"
                        )
                    else:
                        empire_info["archetype"] = "Ancient Caretakers"
                        empire_info["archetype_behavior"] = (
                            "Custodian machines monitoring the galaxy for threats"
                        )
                else:
                    for key, (archetype, behavior) in archetypes.items():
                        if key in ethic_str:
                            empire_info["archetype"] = archetype
                            empire_info["archetype_behavior"] = behavior
                            break

            # Extract military power
            mil_power = country.get("military_power")
            with contextlib.suppress(TypeError, ValueError):
                empire_info["military_power"] = float(one(mil_power))
                if player_military > 0:
                    empire_info["power_ratio"] = round(
                        empire_info["military_power"] / player_military, 1
                    )

            if intel:
                score = intel.get(cid_int, 0)
                empire_info["intel"] = int(score)
                if score >= INTEL_FLEET_COMPARISON and player_military > 0:
                    empire_info["fleet"] = _fleet_comparison(
                        empire_info["military_power"], player_military
                    )

            # Extract opinion of player from relations_manager
            # The save leaves the score out of some relation entries.
            with contextlib.suppress(KeyError, ValueError, TypeError):
                empire_info["opinion_of_player"] = int(
                    float(self._relation_toward(country, player_id)["relation_current"])
                )

            result["fallen_empires"].append(empire_info)

        # Count by status
        result["dormant_count"] = sum(
            1 for fe in result["fallen_empires"] if fe["status"] == "dormant"
        )
        result["awakened_count"] = sum(
            1 for fe in result["fallen_empires"] if fe["status"] == "awakened"
        )
        result["total_count"] = len(result["fallen_empires"])

        return result

    def get_espionage(self, limit: int = 20, *, include_all: bool = False) -> dict:
        """Get active espionage operations (summary-first, capped).

        Requires Rust session mode to be active.

        Args:
            limit: Maximum number of operations to return (1-50).
            include_all: If False (default), restrict operations to player-owned
                spy networks so AI-on-AI and enemy-on-player operations are not
                leaked.

        Raises:
            ParserError: If no Rust session is active
        """
        return self._get_espionage_rust(limit, include_all=include_all)

    def _get_espionage_rust(self, limit: int = 20, *, include_all: bool = False) -> dict:
        """Rust-optimized version using extract_sections."""
        session = _get_active_session()
        if not session:
            raise ParserError("Rust session required - use 'with session(save_path):' context")

        limit = max(1, min(int(limit or 20), 50))
        player_id = self.get_player_empire_id()

        result = {
            "player_id": player_id,
            "operations": [],
            "count": 0,
        }

        sections_to_fetch = ["espionage_operations"]
        if not include_all:
            sections_to_fetch.append("spy_networks")
        data = session.extract_sections(sections_to_fetch)
        espionage_section = data.get("espionage_operations")

        # Section might not exist if no espionage operations
        if not espionage_section or not isinstance(espionage_section, dict):
            return result

        # The inner 'operations' dict contains the actual entries
        operations_dict = espionage_section.get("operations")
        if not operations_dict or not isinstance(operations_dict, dict):
            return result

        player_network_ids: set[int] = set()
        if not include_all:
            spy_networks_sec = data.get("spy_networks")
            if isinstance(spy_networks_sec, dict):
                inner_networks = spy_networks_sec.get("spy_networks")
                if not isinstance(inner_networks, dict):
                    inner_networks = spy_networks_sec
                for net_id, net_data in inner_networks.items():
                    if not isinstance(net_data, dict):
                        continue
                    owner = net_data.get("owner")
                    if owner is not None and str(owner) == str(player_id):
                        with contextlib.suppress(ValueError, TypeError):
                            player_network_ids.add(int(net_id))
            # The country also lists the networks it owns, as bare IDs, under
            # espionage_manager.spy_networks.
            player_country = self._get_player_country_entry(player_id)
            espionage_manager = (
                player_country.get("espionage_manager")
                if isinstance(player_country, dict)
                else None
            )
            if isinstance(espionage_manager, dict):
                for raw_net in repeated(espionage_manager.get("spy_networks")):
                    with contextlib.suppress(ValueError, TypeError):
                        player_network_ids.add(int(raw_net))

        operations_found: list[dict] = []
        country_names = self._get_country_names_map()

        for op_id, op_data in operations_dict.items():
            # P010: Entry might be string "none" (deleted)
            if not isinstance(op_data, dict):
                continue

            spy_network_id: int | None = None
            spy_network = op_data.get("spy_network")
            if spy_network is not None:
                with contextlib.suppress(ValueError, TypeError):
                    spy_network_id = int(spy_network)

            if not include_all:
                op_owner = op_data.get("owner")
                owned_by_player = (
                    spy_network_id is not None and spy_network_id in player_network_ids
                ) or (op_owner is not None and str(op_owner) == str(player_id))
                if not owned_by_player:
                    continue

            entry = {
                "operation_id": op_id,
                "target_country_id": None,
                "spy_network_id": spy_network_id,
                "type": None,
                "difficulty": None,
                "days_left": None,
                "info": None,
                "log_entries": 0,
                "last_log": None,
            }

            # Extract target country ID and name
            target_data = op_data.get("target")
            if isinstance(target_data, dict):
                target_id = target_data.get("id")
                if target_id is not None:
                    with contextlib.suppress(ValueError, TypeError):
                        target_id_int = int(target_id)
                        entry["target_country_id"] = target_id_int
                        entry["target_empire_name"] = country_names.get(
                            target_id_int, f"Empire {target_id_int}"
                        )

            # Extract type
            op_type = op_data.get("type")
            if op_type and isinstance(op_type, str):
                entry["type"] = op_type

            # Extract numeric fields
            for key in ["difficulty", "days_left", "info"]:
                val = op_data.get(key)
                if val is not None:
                    with contextlib.suppress(ValueError, TypeError):
                        entry[key] = int(float(val))

            # Extract log entries
            log_data = op_data.get("log")
            if log_data and isinstance(log_data, list) and len(log_data) > 0:
                entry["log_entries"] = len(log_data)
                # Get last log entry
                last_entry = log_data[-1]
                if isinstance(last_entry, dict):
                    entry["last_log"] = {
                        "date": last_entry.get("date"),
                        "roll": None,
                        "skill": None,
                        "info": None,
                        "difficulty": None,
                    }
                    for log_key in ["roll", "skill", "info", "difficulty"]:
                        val = last_entry.get(log_key)
                        if val is not None:
                            with contextlib.suppress(ValueError, TypeError):
                                entry["last_log"][log_key] = int(float(val))

            operations_found.append(entry)
            if len(operations_found) >= limit:
                break

        result["operations"] = operations_found
        result["count"] = len(operations_found)
        return result

    def get_claims(self) -> dict:
        """Get territorial claims for the player empire.

        Requires Rust session mode to be active.

        Returns:
            Dict with:
              - player_claims: List of systems the player has claimed
              - claims_against_player: List of claims other empires have on player systems
              - player_claims_count: Number of systems player has claimed
              - claims_against_count: Number of claims against player

        Raises:
            ParserError: If no Rust session is active
        """
        return self._get_claims_rust()

    def _get_claims_rust(self) -> dict:
        """Rust-optimized version using iter_section('galactic_object').

        Uses direct parsed JSON access instead of regex on raw gamestate.
        Benefits:
        - No regex parsing on raw text
        - No truncation limits (10MB chunk limit in regex version)
        - Handles nested structures correctly
        - Uses sectors data for accurate system ownership (vs missing starbase_owner)
        """
        session = _get_active_session()
        if not session:
            raise ParserError("Rust session required - use 'with session(save_path):' context")

        result = {
            "player_claims": [],
            "claims_against_player": [],
            "player_claims_count": 0,
            "claims_against_count": 0,
        }

        player_id = self.get_player_empire_id()

        # Reuse cached starbase-chain system ownership map (stringify keys to match
        # galactic_object IDs) and always backfill any missing systems from sectors.
        system_owners = {
            str(sys_id): owner_id for sys_id, owner_id in self._get_system_owner_map().items()
        }
        sectors_data = self._extract_sections_if_session(["sectors"])
        sectors = sectors_data.get("sectors")
        if sectors and isinstance(sectors, dict):
            for sector_data in sectors.values():
                if not isinstance(sector_data, dict):
                    continue
                owner = sector_data.get("owner")
                systems = sector_data.get("systems", [])
                if owner is not None and isinstance(systems, list):
                    try:
                        owner_id = int(owner)
                        for sys_id in systems:
                            system_owners.setdefault(str(sys_id), owner_id)
                    except (ValueError, TypeError):
                        continue

        player_claims: list[dict] = []
        claims_against: list[dict] = []
        country_names = self._get_country_names_map()

        # Iterate galactic_object to find all systems with claims
        # Uses cached galactic_object section to avoid redundant Rust IPC
        for sys_id, sys_data in self._get_galactic_objects_cached().items():
            claims = sys_data.get("claims")
            if not claims or not isinstance(claims, list):
                continue

            system_name = self.resolve_name(
                sys_data.get("name"), default=f"System {sys_id}"
            ).display

            # Get system owner from our sectors map
            system_owner = system_owners.get(str(sys_id))

            # Process each claim entry
            for claim in claims:
                if not isinstance(claim, dict):
                    continue

                claim_owner = claim.get("owner")
                if claim_owner is None:
                    continue

                try:
                    claim_owner_id = int(claim_owner)
                except (ValueError, TypeError):
                    continue

                # Skip if owner is 4294967295 (none)
                if claim_owner_id == 4294967295:
                    continue

                claim_date = claim.get("date")
                claim_strength_raw = claim.get("claims")
                try:
                    strength = int(claim_strength_raw) if claim_strength_raw else 1
                except (ValueError, TypeError):
                    strength = 1

                claim_info = {
                    "system_id": str(sys_id),
                    "system_name": system_name,
                    "claimant_id": claim_owner_id,
                    "claimant_name": country_names.get(claim_owner_id, f"Empire {claim_owner_id}"),
                    "date": claim_date if isinstance(claim_date, str) else None,
                    "strength": strength,
                }

                # Is this player claiming someone else's system?
                if claim_owner_id == player_id:
                    claim_info["current_owner"] = system_owner
                    if system_owner is not None:
                        contacted = self._get_contacted_country_ids()
                        claim_info["current_owner_name"] = (
                            country_names.get(system_owner, f"Empire {system_owner}")
                            if system_owner == player_id
                            or contacted is None
                            or system_owner in contacted
                            else UNKNOWN_EMPIRE_NAME
                        )
                    player_claims.append(claim_info)
                # Is this someone claiming a player-owned system?
                elif system_owner == player_id:
                    contacted = self._get_contacted_country_ids()
                    if contacted is not None and claim_owner_id not in contacted:
                        claim_info["claimant_name"] = UNKNOWN_EMPIRE_NAME
                    claims_against.append(claim_info)

        # Sort by system name for readability
        player_claims.sort(key=lambda x: x.get("system_name", ""))
        claims_against.sort(key=lambda x: x.get("system_name", ""))

        result["player_claims"] = player_claims
        result["claims_against_player"] = claims_against
        result["player_claims_count"] = len(player_claims)
        result["claims_against_count"] = len(claims_against)

        return result
