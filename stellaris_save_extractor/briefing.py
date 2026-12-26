from __future__ import annotations

import contextlib

# Rust bridge for Clausewitz parsing (required for session mode)
from stellaris_companion.rust_bridge import ParserError, _get_active_session

from .diplomacy import MAX_SUBJECTS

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
        active_situations = self.get_active_situations()
        if active_situations:
            situation["active_situations"] = active_situations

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
        ideology = self.get_ideology_state()
        relics = self.get_relics()
        strategic_geography = self.get_strategic_geography()
        fleet_composition = self.get_fleet_composition(limit=50)
        pop_statistics = self.get_pop_statistics()
        archaeology = self.get_archaeology(limit=None)

        # Compact strategic enrichments from already-built extractors (best-effort so
        # partial/mock saves degrade cleanly without breaking briefing generation).
        budget_breakdown = self._compact_budget_breakdown_for_briefing()
        market_summary = self._compact_market_for_briefing(
            player_id=player.get("player_id"),
            contacted_country_ids=contacted_country_ids,
        )
        subjects_summary = self._compact_subjects_for_briefing()
        espionage_summary = self._compact_espionage_for_briefing(contacted_country_ids)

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
                "empire_size": player_clean.get("empire_size"),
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
                **({"budget_breakdown": budget_breakdown} if budget_breakdown else {}),
                **({"market": market_summary} if market_summary else {}),
            },
            "territory": {
                "celestial_bodies_in_territory": player_clean.get("celestial_bodies_in_territory"),
                "colonies": player_clean.get("colonies", {}),
                "planets": planets,
                "claims": claims,
                "archaeology": arch_sites,
            },
            "diplomacy": {
                **diplomacy,
                **({"subjects": subjects_summary} if subjects_summary else {}),
                **({"espionage": espionage_summary} if espionage_summary else {}),
            },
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
            **({"ideology": ideology} if ideology else {}),
        }

    def _compact_budget_breakdown_for_briefing(self) -> dict | None:
        """Build a compact, player-only per-resource budget breakdown (top 4 drivers)."""
        getter = getattr(self, "get_budget_breakdown", None)
        if not callable(getter):
            return None
        try:
            raw = getter(top_n_sources=4)
        except Exception:
            return None
        if not isinstance(raw, dict) or raw.get("error"):
            return None
        by_res = raw.get("by_resource")
        if not isinstance(by_res, dict):
            return None
        compact_by_res: dict[str, dict] = {}
        for resource, entry in by_res.items():
            if not isinstance(entry, dict):
                continue
            inc = entry.get("income_total") or 0
            exp = entry.get("expenses_total") or 0
            if inc == 0 and exp == 0:
                continue
            compact_by_res[str(resource)] = {
                "income_total": inc,
                "expenses_total": exp,
                "net": entry.get("net", 0),
                "top_income": (entry.get("top_income_sources") or [])[:4],
                "top_expenses": (entry.get("top_expense_sources") or [])[:4],
            }
        return {"by_resource": compact_by_res} if compact_by_res else None

    def _compact_market_for_briefing(
        self,
        *,
        player_id: int | None,
        contacted_country_ids: set[int] | None,
    ) -> dict | None:
        """Build a compact, spoiler-safe market overview for the Advisor briefing."""
        getter = getattr(self, "get_market", None)
        if not callable(getter):
            return None
        try:
            raw = getter(top_n=4)
        except Exception:
            return None
        if not isinstance(raw, dict) or raw.get("error"):
            return None

        has_galactic = bool(raw.get("player_has_galactic_access"))
        summary: dict = {
            "enabled": bool(raw.get("enabled")),
            "player_has_galactic_access": raw.get("player_has_galactic_access"),
        }
        host_id = raw.get("galactic_market_host_country_id")
        host_name = raw.get("galactic_market_host_name")
        if has_galactic and host_id is not None and host_name:
            host_visible = (
                contacted_country_ids is None
                or host_id == player_id
                or host_id in contacted_country_ids
            )
            if host_visible:
                summary["galactic_market_host_country_id"] = host_id
                summary["galactic_market_host_name"] = host_name

        internal = raw.get("internal_market_fluctuations")
        if isinstance(internal, dict) and internal:
            summary["internal_market_fluctuations"] = internal

        resources = raw.get("resources")
        if isinstance(resources, dict):
            player_trades: dict[str, dict] = {}
            for res, entry in resources.items():
                if not isinstance(entry, dict):
                    continue
                bought = entry.get("player_bought") or 0
                sold = entry.get("player_sold") or 0
                if bought != 0 or sold != 0:
                    trade_item: dict = {"bought": bought, "sold": sold}
                    if has_galactic and entry.get("fluctuation") is not None:
                        trade_item["fluctuation"] = entry["fluctuation"]
                    player_trades[str(res)] = trade_item
            if player_trades:
                summary["player_trades"] = player_trades

        if has_galactic:
            overpriced = [
                item
                for item in (raw.get("top_overpriced") or [])
                if isinstance(item, dict)
                and isinstance(item.get("fluctuation"), (int, float))
                and float(item["fluctuation"]) > 0.01
                and not (
                    isinstance(resources, dict)
                    and isinstance(resources.get(item.get("resource")), dict)
                    and resources[item["resource"]].get("is_galactic") is False
                )
            ][:4]
            underpriced = [
                item
                for item in (raw.get("top_underpriced") or [])
                if isinstance(item, dict)
                and isinstance(item.get("fluctuation"), (int, float))
                and float(item["fluctuation"]) < -0.01
                and not (
                    isinstance(resources, dict)
                    and isinstance(resources.get(item.get("resource")), dict)
                    and resources[item["resource"]].get("is_galactic") is False
                )
            ][:4]
            if overpriced:
                summary["top_overpriced"] = overpriced
            if underpriced:
                summary["top_underpriced"] = underpriced

        return summary if len(summary) > 2 or summary.get("enabled") else None

    def _compact_subjects_for_briefing(self) -> dict | None:
        """Build a compact summary of player subject/overlord agreements.

        Preserves the full agreement set (up to ``MAX_SUBJECTS``)
        so ``_BriefingBackedExtractor.get_subjects()`` retains every subject ID
        for Chronicle history diffing; ``model_briefing.py`` bounds the list
        further for LLM prompt size.
        """
        getter = getattr(self, "get_subjects", None)
        if not callable(getter):
            return None
        try:
            raw = getter(limit=MAX_SUBJECTS)
        except Exception:
            return None
        if not isinstance(raw, dict) or not (raw.get("count") or raw.get("unaccepted")):
            return None

        def _trim_agreement(item: dict) -> dict:
            terms = item.get("terms") if isinstance(item.get("terms"), dict) else {}
            trimmed: dict = {
                "owner_id": item.get("owner_id"),
                "owner_empire_name": item.get("owner_empire_name"),
                "target_id": item.get("target_id"),
                "target_empire_name": item.get("target_empire_name"),
                "preset": item.get("preset"),
            }
            if item.get("specialization"):
                trimmed["specialization"] = item["specialization"]
                if item.get("specialization_level") is not None:
                    trimmed["specialization_level"] = item["specialization_level"]
            if item.get("active_status"):
                trimmed["active_status"] = item["active_status"]
            compact_terms = {
                k: terms[k]
                for k in (
                    "resource_terms",
                    "joins_overlord_wars",
                    "calls_overlord_to_war",
                    "subject_expansion_type",
                    "can_subject_be_integrated",
                    "can_subject_do_diplomacy",
                    "can_subject_vote",
                )
                if k in terms and terms[k] is not None
            }
            if compact_terms:
                trimmed["terms"] = compact_terms
            return trimmed

        as_overlord = raw.get("as_overlord") if isinstance(raw.get("as_overlord"), dict) else {}
        as_subject = raw.get("as_subject") if isinstance(raw.get("as_subject"), dict) else {}
        return {
            "count": int(raw.get("count") or 0),
            "as_overlord": {
                "count": int(as_overlord.get("count") or 0),
                "subjects": [
                    _trim_agreement(e)
                    for e in (as_overlord.get("subjects") or [])
                    if isinstance(e, dict)
                ],
            },
            "as_subject": {
                "count": int(as_subject.get("count") or 0),
                "overlords": [
                    _trim_agreement(e)
                    for e in (as_subject.get("overlords") or [])
                    if isinstance(e, dict)
                ],
            },
            # Demands that never took effect. Their terms are left out: they do not apply.
            **(
                {
                    "unaccepted": [
                        {
                            key: e.get(key)
                            for key in (
                                "owner_id",
                                "owner_empire_name",
                                "target_id",
                                "target_empire_name",
                                "preset",
                                "active_status",
                                "date_changed",
                                "years_ago",
                            )
                        }
                        for e in raw["unaccepted"][:5]
                        if isinstance(e, dict)
                    ]
                }
                if raw.get("unaccepted")
                else {}
            ),
        }

    def _compact_espionage_for_briefing(
        self, contacted_country_ids: set[int] | None
    ) -> dict | None:
        """Build a compact summary of player-owned espionage operations only."""
        getter = getattr(self, "get_espionage", None)
        if not callable(getter):
            return None
        try:
            raw = getter(limit=12, include_all=False)
        except Exception:
            return None
        if not isinstance(raw, dict):
            return None
        ops = raw.get("operations")
        if not isinstance(ops, list) or not ops:
            return None
        visible_ops: list[dict] = []
        for op in ops[:12]:
            if not isinstance(op, dict):
                continue
            target_id = op.get("target_country_id")
            if (
                contacted_country_ids is not None
                and target_id is not None
                and int(target_id) not in contacted_country_ids
            ):
                continue
            compact_op = {
                k: op[k]
                for k in (
                    "operation_id",
                    "type",
                    "target_country_id",
                    "target_empire_name",
                    "difficulty",
                    "days_left",
                )
                if op.get(k) is not None
            }
            if compact_op:
                visible_ops.append(compact_op)
        if not visible_ops:
            return None
        return {"count": len(visible_ops), "operations": visible_ops}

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
                for key in (
                    "id",
                    "name",
                    "our_side",
                    "war_goal",
                    "our_war_goal",
                    "their_war_goal",
                    "status",
                )
                if key in war
            }
            for war in wars.get("wars", [])
            if isinstance(war, dict)
        ]

        # Check diplomatic situation
        result["contact_count"] = diplomacy.get("relation_count", 0)
        # contact_count includes enclaves, pirates and space fauna.
        result["empire_count"] = diplomacy.get("empire_count", 0)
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
