from __future__ import annotations

import contextlib

# Rust bridge for Clausewitz parsing (required for session mode)
from stellaris_companion.rust_bridge import ParserError, _get_active_session

_DEFAULT_MID_GAME_YEAR = 2300
_DEFAULT_END_GAME_YEAR = 2400


def _compute_game_phase(
    year: int,
    *,
    mid_game_year: int = _DEFAULT_MID_GAME_YEAR,
    end_game_year: int = _DEFAULT_END_GAME_YEAR,
) -> str:
    """Classify the campaign year relative to the galaxy's mid/end-game thresholds."""
    mid = mid_game_year if mid_game_year >= 2200 else _DEFAULT_MID_GAME_YEAR
    end = end_game_year if end_game_year >= mid else max(mid, _DEFAULT_END_GAME_YEAR)

    if year >= end:
        return "endgame"
    if year >= mid:
        mid_span = end - mid
        mid_halfway = mid + max(1, mid_span // 2)
        return "mid_late" if year < mid_halfway else "late"

    early_span = mid - 2200
    early_cutoff = 2200 + max(1, int(early_span * 0.3))
    return "early" if year < early_cutoff else "mid_early"


class BriefingMixin:
    """Domain methods extracted from the original SaveExtractor."""

    def _get_galaxy_phase_years(self) -> tuple[int, int]:
        """Return ``(mid_game_year, end_game_year)`` from the save's galaxy settings.

        Reuses the extractor's ``_galaxy_section_cache`` via ``_get_galaxy_section_cached()``
        and never memoizes defaults when no Rust session is active or extraction fails.
        """
        mid_year = _DEFAULT_MID_GAME_YEAR
        end_year = _DEFAULT_END_GAME_YEAR
        get_galaxy_fn = getattr(self, "_get_galaxy_section_cached", None)
        if callable(get_galaxy_fn):
            with contextlib.suppress(Exception):
                galaxy = get_galaxy_fn()
                if isinstance(galaxy, dict):
                    raw_mid = galaxy.get("mid_game_start")
                    raw_end = galaxy.get("end_game_start")
                    with contextlib.suppress(TypeError, ValueError):
                        if raw_mid is not None:
                            mid_year = 2200 + int(raw_mid)
                    with contextlib.suppress(TypeError, ValueError):
                        if raw_end is not None:
                            end_year = 2200 + int(raw_end)

        return mid_year, end_year

    def search(self, query: str, max_results: int = 5, context_chars: int = 500) -> dict:
        """Search the full gamestate for specific text.

        Args:
            query: Text to search for
            max_results: Maximum number of results to return (capped at 10)
            context_chars: Characters of context around each match (capped at 500)

        Returns:
            Dict with search results (total output capped at ~4000 chars)
        """
        # Cap parameters to prevent context overflow
        max_results = min(max_results, 10)
        context_chars = min(context_chars, 500)
        MAX_TOTAL_OUTPUT = 4000  # Hard limit on total context returned

        result = {"query": query, "matches": [], "total_found": 0}

        # Sanitize query - remove any potential injection characters
        # Allow only alphanumeric, spaces, underscores, and common punctuation
        sanitized_query = "".join(c for c in query if c.isalnum() or c in " _-.,'\"")
        if not sanitized_query:
            result["error"] = "Query contains no valid search characters"
            return result

        query_lower = sanitized_query.lower()
        gamestate_lower = self.gamestate.lower()

        total_context_size = 0
        start = 0

        while len(result["matches"]) < max_results:
            pos = gamestate_lower.find(query_lower, start)
            if pos == -1:
                break

            result["total_found"] += 1

            # Get context
            context_start = max(0, pos - context_chars // 2)
            context_end = min(len(self.gamestate), pos + len(query) + context_chars // 2)

            context = self.gamestate[context_start:context_end]

            # Sanitize context output - escape special characters that could
            # be interpreted as instructions
            context = context.replace("{{", "{ {").replace("}}", "} }")

            # Check if adding this context would exceed our limit
            if total_context_size + len(context) > MAX_TOTAL_OUTPUT:
                result["truncated"] = True
                break

            total_context_size += len(context)

            result["matches"].append({"position": pos, "context": context})

            start = pos + 1

        # Count total matches (without retrieving context)
        while True:
            pos = gamestate_lower.find(query_lower, start)
            if pos == -1:
                break
            result["total_found"] += 1
            start = pos + 1

        return result

    def _extract_campaign_id(self) -> str | None:
        """Extract the campaign ID (galaxy name UUID) from the save.

        Requires Rust session mode. Reads the save's text only when the session
        fails to return the galaxy section.
        """
        session = _get_active_session()
        if not session:
            raise ParserError("Rust session required for _extract_campaign_id")

        try:
            galaxy = self._get_galaxy_section_cached()
            if isinstance(galaxy, dict):
                name = galaxy.get("name")
                if isinstance(name, str) and name:
                    return name
            return None
        except Exception:
            # The campaign ID decides which campaign a save belongs to, so a session
            # error here is answered from the save's text and not with no ID.
            return self._extract_campaign_id_regex()

    def _extract_campaign_id_regex(self) -> str | None:
        """Extract campaign ID using regex (fallback)."""
        # Stellaris saves include a top-level galaxy block with name="<uuid>".
        start = self.gamestate.find("\ngalaxy=")
        if start == -1:
            if self.gamestate.startswith("galaxy="):
                start = 0
            else:
                return None
        window = self.gamestate[start : start + 20000]
        key = 'name="'
        pos = window.find(key)
        if pos == -1:
            return None
        end = window.find('"', pos + len(key))
        if end == -1:
            return None
        value = window[pos + len(key) : end].strip()
        return value or None

    def get_complete_briefing(self) -> dict:
        """Get a complete, untruncated briefing for /ask injection.

        This is intended for full precompute (Option B): one background extraction
        produces a single JSON blob that contains the full state needed to answer
        most questions without any tool calls.

        Returns:
            Dictionary containing full lists (leaders, planets, relations, fleets,
            starbases, wars, etc.) with no top-k truncation.
        """
        meta = self.get_metadata()
        player = self.get_player_status()
        identity = self.get_empire_identity()
        identity["active_policies"] = self.get_active_policies()
        resources = self.get_resources()
        nomad = self.get_nomad_economy()
        if nomad.get("is_nomadic") is not None:
            # Knowledge applicability keys Nomad rules on this flag.
            identity["is_nomadic"] = nomad["is_nomadic"]

        # Call methods that get_situation() would call - we'll build situation inline
        diplomacy = self.get_diplomacy()
        fallen = self.get_fallen_empires()
        crisis = self.get_crisis_status()
        wars = self.get_wars()

        # Build situation inline from already-fetched data (saves ~1s vs calling get_situation)
        situation = self._build_situation_from_data(
            meta, wars, diplomacy, resources, crisis, fallen
        )

        planets = self.get_planets()
        starbases = self.get_starbases()
        leaders = self.get_leaders()
        technology = self.get_technology()
        fleets = self.get_fleets()
        naval_capacity = self.get_naval_capacity()
        megastructures = self.get_megastructures()
        # Trimmed species: player species + contacted empire founders only
        # (no uncontacted empire species or galaxy-wide species spoiler counts)
        get_contacted = getattr(self, "_get_contacted_country_ids", None)
        contacted_country_ids = get_contacted() if callable(get_contacted) else None
        if contacted_country_ids is None:
            relations_list = diplomacy.get("relations", [])
            contacted_country_ids = set()
            for rel in relations_list:
                if not isinstance(rel, dict):
                    continue
                if rel.get("has_contact") is False:
                    continue
                cid = rel.get("country_id")
                if cid is not None:
                    contacted_country_ids.add(int(cid))
        species = self.get_species_for_briefing(contacted_country_ids)
        species_rights = self.get_species_rights()
        claims = self.get_claims()
        # Trimmed armies: enriched summary by type/location
        # (~300 tokens instead of ~17.5k for individual entries)
        armies = self.get_armies_summary()
        lgate = self.get_lgate_status()
        menace = self.get_menace()
        great_khan = self.get_great_khan()
        projects = self.get_special_projects()
        leviathans = self.get_leviathans()
        ascension_perks = self.get_ascension_perks()
        traditions = self.get_traditions()
        galactic_community = self.get_galactic_community()
        federation_details = self.get_federation_details()
        factions = self.get_factions()
        relics = self.get_relics()
        strategic_geography = self.get_strategic_geography()
        fleet_composition = self.get_fleet_composition(limit=50)
        pop_statistics = self.get_pop_statistics()
        archaeology = self.get_archaeology(limit=None)

        # Merge ship_classes from fleet_composition into fleet entries
        comp_by_id = {f["fleet_id"]: f["ship_classes"] for f in fleet_composition.get("fleets", [])}
        fleet_list = fleets.get("fleets", [])
        for fleet_entry in fleet_list:
            classes = comp_by_id.get(fleet_entry.get("id"))
            if classes:
                # Filter out transport-only noise
                combat_classes = {k: v for k, v in classes.items() if k != "transport"}
                if combat_classes:
                    fleet_entry["ship_classes"] = combat_classes
        # Build rollup excluding transports
        ship_class_totals = {
            k: v for k, v in fleet_composition.get("by_class_total", {}).items() if k != "transport"
        }

        # Filter archaeology to player-visible sites only
        arch_sites = [s for s in archaeology.get("sites", []) if s.get("player_visible")]

        player_clean = self._strip_previews(player)

        return {
            "meta": {
                "empire_name": player_clean.get("empire_name") or meta.get("name"),
                "date": player_clean.get("date") or meta.get("date"),
                "version": meta.get("version"),
                "required_dlcs": meta.get("required_dlcs", []),
                "required_dlcs_status": meta.get("required_dlcs_status", "not_recorded"),
                # Present only for a save made with mods; an unmodded save has no such block.
                **({"mods": meta["mods"]} if meta.get("mods") else {}),
                "player_id": player_clean.get("player_id"),
                "campaign_id": self._extract_campaign_id(),
            },
            "identity": identity,
            "situation": situation,
            # Preserve the "briefing schema" used elsewhere, but without list truncation.
            "military": {
                "military_power": player_clean.get("military_power"),
                "military_fleets": player_clean.get("military_fleet_count"),
                "military_ships": player_clean.get("military_ships"),
                "fleet_size": player_clean.get("fleet_size"),
                "victory_rank": player_clean.get("victory_rank"),
                "naval_capacity": naval_capacity,
                "fleets": fleets,
                "ship_classes": ship_class_totals,
                "wars": wars,
                "megastructures": megastructures,
                "armies": armies,
            },
            "economy": {
                "economy_power": player_clean.get("economy_power"),
                "tech_power": player_clean.get("tech_power"),
                "resources": resources,
                "net_monthly": resources.get("net_monthly", {}),
                "key_resources": {
                    "energy": resources.get("net_monthly", {}).get("energy"),
                    "minerals": resources.get("net_monthly", {}).get("minerals"),
                    "alloys": resources.get("net_monthly", {}).get("alloys"),
                    "consumer_goods": resources.get("net_monthly", {}).get("consumer_goods"),
                    "research_total": resources.get("summary", {}).get("research_total"),
                },
                "pop_statistics": pop_statistics,
            },
            "territory": {
                "celestial_bodies_in_territory": player_clean.get("celestial_bodies_in_territory"),
                "colonies": player_clean.get("colonies", {}),
                "planets": planets,
                "claims": claims,
                "archaeology": arch_sites,
            },
            "diplomacy": diplomacy,
            "federation_details": federation_details,
            "defense": starbases,
            "leadership": leaders,
            "technology": technology,
            "fallen_empires": fallen,
            "species": {
                **species,
                "rights": species_rights,
            },
            "endgame": {
                "crisis": crisis,
                "lgate": lgate,
                "menace": menace,
                "great_khan": great_khan,
            },
            "leviathans": leviathans,
            "projects": projects,
            "progression": {
                "ascension_perks": ascension_perks,
                "traditions": traditions,
                "galactic_community": galactic_community,
                "factions": factions,
                "relics": relics,
            },
            "strategic_geography": strategic_geography,
            **({"nomad": nomad} if nomad.get("is_nomadic") else {}),
        }

    def _build_situation_from_data(
        self,
        meta: dict,
        wars: dict,
        diplomacy: dict,
        resources: dict,
        crisis: dict,
        fallen: dict,
    ) -> dict:
        """Build situation dict from pre-fetched data (avoids redundant calls).

        This is an internal optimization for get_complete_briefing() which already
        has all the data needed to compute the situation.
        """
        result = {
            "game_phase": "early",
            "year": 2200,
            "at_war": False,
            "war_count": 0,
            "contacts_made": False,
            "contact_count": 0,
            "rivals": [],
            "allies": [],
            "crisis_active": False,
        }

        # Get game date and calculate year
        date_str = meta.get("date", "2200.01.01")
        mid_game_year, end_game_year = self._get_galaxy_phase_years()
        try:
            year = int(date_str.split(".")[0])
            result["year"] = year
            result["game_phase"] = _compute_game_phase(
                year,
                mid_game_year=mid_game_year,
                end_game_year=end_game_year,
            )
            if (mid_game_year, end_game_year) != (_DEFAULT_MID_GAME_YEAR, _DEFAULT_END_GAME_YEAR):
                result["mid_game_year"] = mid_game_year
                result["end_game_year"] = end_game_year
        except (ValueError, IndexError):
            pass

        # Check war status (compact summary — full war details live under military.wars.wars)
        result["war_count"] = wars.get("count", 0)
        result["at_war"] = wars.get("player_at_war", False)
        result["wars"] = [
            {
                key: war[key]
                for key in ("id", "name", "our_side", "war_goal", "status")
                if key in war
            }
            for war in wars.get("wars", [])
            if isinstance(war, dict)
        ]

        # Check diplomatic situation
        result["contact_count"] = diplomacy.get("relation_count", 0)
        result["contacts_made"] = result["contact_count"] > 0
        result["allies"] = diplomacy.get("allies", [])
        result["rivals"] = diplomacy.get("rivals", [])

        # Economy summary (full monthly net values live under economy.net_monthly)
        net_monthly = resources.get("net_monthly", {})
        deficit_keys = ("energy", "minerals", "food", "consumer_goods", "alloys", "trade")
        deficit_resources = [res for res in deficit_keys if net_monthly.get(res, 0) < 0]
        result["economy"] = {
            "resources_in_deficit": len(deficit_resources),
            "deficit_resources": deficit_resources,
        }

        # Check for crisis
        result["crisis_active"] = crisis.get("crisis_active", False)
        if result["crisis_active"]:
            result["crisis_type"] = crisis.get("crisis_type")
        if crisis.get("crises_defeated"):
            result["crises_defeated"] = crisis["crises_defeated"]

        # Check for Fallen Empires (counts only — full list lives under fallen_empires)
        if fallen.get("total_count", 0) > 0:
            result["fallen_empires"] = {
                "total_count": fallen["total_count"],
                "dormant_count": fallen["dormant_count"],
                "awakened_count": fallen["awakened_count"],
                "war_in_heaven": fallen["war_in_heaven"],
            }

        return result

    def get_situation(self) -> dict:
        """Analyze current game situation for personality tone modifiers.

        This analyzes the current game state to determine appropriate
        tone adjustments for the advisor personality.

        Returns:
            Dictionary with game phase, war status, economy state, and diplomatic situation
        """
        result = {
            "game_phase": "early",
            "year": 2200,
            "at_war": False,
            "war_count": 0,
            "contacts_made": False,
            "contact_count": 0,
            "rivals": [],
            "allies": [],
            "crisis_active": False,
        }

        # Get game date and calculate year
        meta = self.get_metadata()
        date_str = meta.get("date", "2200.01.01")
        mid_game_year, end_game_year = self._get_galaxy_phase_years()
        try:
            year = int(date_str.split(".")[0])
            result["year"] = year
            result["game_phase"] = _compute_game_phase(
                year,
                mid_game_year=mid_game_year,
                end_game_year=end_game_year,
            )
            if (mid_game_year, end_game_year) != (_DEFAULT_MID_GAME_YEAR, _DEFAULT_END_GAME_YEAR):
                result["mid_game_year"] = mid_game_year
                result["end_game_year"] = end_game_year
        except (ValueError, IndexError):
            pass

        # Check war status - use the improved player-specific war detection
        wars = self.get_wars()
        result["war_count"] = wars.get("count", 0)
        result["at_war"] = wars.get("player_at_war", False)
        result["wars"] = wars.get("wars", [])

        # Check diplomatic situation
        diplomacy = self.get_diplomacy()
        result["contact_count"] = diplomacy.get("relation_count", 0)
        result["contacts_made"] = result["contact_count"] > 0
        result["allies"] = diplomacy.get("allies", [])
        result["rivals"] = diplomacy.get("rivals", [])

        # Get economy data - provide raw values, let the model interpret
        # based on context (empire size, game phase, stockpiles)
        resources = self.get_resources()
        net_monthly = resources.get("net_monthly", {})

        # Provide key resource net values for the model to interpret
        result["economy"] = {
            "energy_net": net_monthly.get("energy", 0),
            "minerals_net": net_monthly.get("minerals", 0),
            "alloys_net": net_monthly.get("alloys", 0),
            "consumer_goods_net": net_monthly.get("consumer_goods", 0),
            "research_net": (
                net_monthly.get("physics_research", 0)
                + net_monthly.get("society_research", 0)
                + net_monthly.get("engineering_research", 0)
            ),
            "_note": "Raw monthly net values - interpret based on empire size and game phase",
        }

        # Count negative resources (including Trade, the 4.x market/logistics currency)
        deficit_keys = ("energy", "minerals", "food", "consumer_goods", "alloys", "trade")
        deficit_resources = [res for res in deficit_keys if net_monthly.get(res, 0) < 0]

        result["economy"]["resources_in_deficit"] = len(deficit_resources)
        result["economy"]["deficit_resources"] = deficit_resources

        # Check for crisis using dedicated extractor
        crisis_status = self.get_crisis_status()
        result["crisis_active"] = crisis_status.get("crisis_active", False)
        if result["crisis_active"]:
            result["crisis_type"] = crisis_status.get("crisis_type")
        if crisis_status.get("crises_defeated"):
            result["crises_defeated"] = crisis_status["crises_defeated"]

        # Check for Fallen Empires (both dormant and awakened)
        fallen = self.get_fallen_empires()
        if fallen.get("total_count", 0) > 0:
            result["fallen_empires"] = {
                "total_count": fallen["total_count"],
                "dormant_count": fallen["dormant_count"],
                "awakened_count": fallen["awakened_count"],
                "war_in_heaven": fallen["war_in_heaven"],
                "empires": [
                    {
                        "name": e["name"],
                        "status": e["status"],
                        "archetype": e["archetype"],
                        "power_ratio": e["power_ratio"],
                    }
                    for e in fallen["fallen_empires"]
                ],
            }

        return result
