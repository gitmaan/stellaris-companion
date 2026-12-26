from pathlib import Path

import pytest

from stellaris_companion.game_knowledge import (
    _find_default_patches_dir,
    _partition_relevant_sections,
    _search_terms,
    build_game_knowledge_prompt,
    load_game_knowledge,
    split_game_knowledge_prompt,
)


def test_verified_identity_supplies_rules_for_generic_questions_without_crossing_versions():
    identity = {"authority": "hive_mind", "civics": ["hive_devouring_swarm"]}
    prompt = build_game_knowledge_prompt(
        "Pegasus v4.4.6",
        purpose="advisor",
        topics="What should I prioritize?",
        campaign_identity=identity,
    )
    assert "Hive Mind and Devouring Swarm" in prompt
    assert "Army Damage is not Ship Weapons Damage" in prompt
    assert "Colossus Project and Construction" not in prompt
    for version in ("v4.3.5", "Cygnus v4.5.2", "unknown"):
        prompt = build_game_knowledge_prompt(
            version,
            purpose="advisor",
            topics="What should I prioritize?",
            campaign_identity=identity,
        )
        assert "Army Damage is not Ship Weapons Damage" not in prompt


def test_unknown_identity_does_not_select_standard_rules_by_substring():
    prompt = build_game_knowledge_prompt(
        "Pegasus v4.4.6",
        purpose="advisor",
        topics="What should I prioritize?",
        campaign_identity={"civics": ["modded_rogue_servitor"]},
    )
    assert "Machine Intelligence Civics" not in prompt


@pytest.mark.parametrize("topic", ["", "이 수치로 무엇을 알 수 있나요?", "Explain this proposal."])
def test_unmatched_questions_keep_foundational_currency_and_quantity_meaning(topic):
    prompt = build_game_knowledge_prompt(
        "4.4.6", purpose="advisor", topics=topic, max_topic_sections=0
    )
    assert "## Critical 4.x Baseline" in prompt
    assert "Trade is the Galactic Market currency" in prompt
    assert "available Workforce, job capacity, and filled jobs are distinct" in prompt
    assert "## Economy, Trade & Empire Size" not in prompt
    assert "## Population, Workforce & Colonies" not in prompt


@pytest.mark.parametrize(
    ("topic", "section", "required_context"),
    [
        ("naval capacity and fleets", "Naval Capacity & Fleets", "paid in Trade"),
        ("automation reliability", "Automation & Reliability", "artificial Workforce"),
        ("population workforce", "Population, Workforce & Colonies", "artificial Workforce"),
        ("machine intelligence civics", "Machine Intelligence Civics", "consume Alloys"),
        ("Rogue Servitor organic care", "Machine Intelligence Civics", "consume Consumer Goods"),
    ],
)
def test_single_section_retrieval_retains_resource_and_workforce_meaning(
    topic, section, required_context
):
    prompt = build_game_knowledge_prompt(
        "4.4.6", purpose="advisor", topics=topic, max_topic_sections=1
    )

    assert f"## {section}" in prompt
    assert "## Economy, Trade & Empire Size" not in prompt
    assert required_context in prompt
    if section == "Naval Capacity & Fleets":
        assert "not a count of ships" in prompt
    # A self-contained Pegasus rule must still respect the breaking-version boundary.
    newer = build_game_knowledge_prompt(
        "4.5.2", purpose="advisor", topics=topic, max_topic_sections=1
    )
    assert required_context not in newer


def test_question_priority_keeps_achievement_conditions_and_civic_context():
    prompt = build_game_knowledge_prompt(
        "Pegasus v4.4.6",
        purpose="advisor",
        topics="What does Retirement Home require?",
        campaign_identity={"authority": "machine_intelligence", "civics": ["machine_servitor"]},
        max_topic_sections=1,
    )
    assert "Machine Achievements and Eligibility" in prompt
    assert "at least 1,000 owned organic Fallen Empire population" in prompt
    assert "Machine Intelligence Civics" in prompt
    assert "Colossus Project and Construction" not in prompt


def test_patch_resources_resolve_from_pyinstaller_sibling_layout(tmp_path: Path):
    package_dir = tmp_path / "stellaris_companion"
    package_dir.mkdir()
    patches_dir = tmp_path / "patches"
    patches_dir.mkdir()

    assert _find_default_patches_dir(package_dir / "game_knowledge.py") == patches_dir


def test_pegasus_uses_exact_compiled_snapshot():
    knowledge = load_game_knowledge("Pegasus v4.4.6 (fdde)")

    assert knowledge.status == "exact"
    assert knowledge.loaded_through == "4.4.6"
    assert "A normal Anchorage adds 5 Naval Capacity" in (knowledge.content or "")
    assert "Typical mid-game empire" not in (knowledge.content or "")
    assert "3:1 rule" not in (knowledge.content or "")


def test_pegasus_snapshot_is_self_sufficient_for_foundational_4x_mechanics():
    knowledge = load_game_knowledge("Pegasus v4.4.6")
    content = knowledge.content or ""

    assert "Critical 4.x Baseline" in content
    assert "Humanoids Species Pack are integrated into the current base game" in content
    assert "Every eligible Pop Group on a planet grows simultaneously" in content
    assert "Machine and Organic Assembly can occur simultaneously" in content
    assert "There is no current starbase collection-range" in content
    assert "Heavy Industry" in content
    assert "Focus progression unlocks permanent research options" in content
    assert "does not by itself change the draw weights" in content
    assert "Sub-Species Integration" in content


def test_pegasus_snapshot_covers_material_mechanics_through_4_4_6():
    knowledge = load_game_knowledge("Pegasus v4.4.6")
    content = knowledge.content or ""

    assert "logistic pressure cannot reduce growth below 10%" in content
    assert "Research Restriction policies" in content
    assert "Psionic Ascension proceeds through an Ascension Situation" in content
    assert "Gaia Worlds provide +15% Pop Growth" in content
    assert "one pop-limited Assault Army per 100 pops" in content
    assert "non-primary participant can negotiate" in content
    assert "+5% after the first month, +10% after the second" in content
    assert "fully occupied secondary participant does not trigger" in content
    assert "Stellar Cannon is an offensive megastructure" in content
    assert "10,000 is not the minimum needed to fire" in content
    assert "Tier III Arkship can equip the Stellar Engine" in content
    assert "Arkships have inherent 40% habitability" in content
    assert "15,000 + 7,500 + 5,000 = 27,500 capacity" in content
    assert "Critical stage occupies the lowest 5%" in content
    assert "4 Energy upkeep per 100 automated Worker" in content


def test_new_hotfix_uses_honestly_labeled_partial_coverage():
    prompt = build_game_knowledge_prompt("Pegasus v4.4.7", purpose="advisor")

    assert "coverage is verified only through 4.4.6" in prompt
    assert "do not assume older details remained unchanged" in prompt
    assert "Treat these as the current baseline" not in prompt


def test_cygnus_uses_partial_release_notes_without_stale_pegasus_mechanics():
    for version in ("Cygnus v4.5.0", "Cygnus v4.5.1", "Cygnus v4.5.2"):
        knowledge = load_game_knowledge(version)
        prompt = build_game_knowledge_prompt(version, purpose="chronicle")

        assert knowledge.status == "partial"
        assert "rather than splitting into separate groups" in prompt
        assert "Cybernetic Pops gain 10% Job Efficiency" in prompt
        assert "Building a Branch Office costs 75 Influence" in prompt
        assert "The Stellar Cannon is a Tier 3 technology" in prompt
        assert "Temporary Purge Vassals are special subjects" in prompt
        assert "Eligible Deep Scans can reveal anomalies" in prompt
        assert "Only the listed mechanics are verified" in prompt
        assert "other mechanics remain unverified" in prompt
        assert "Do not carry forward older-version rules" in prompt
        assert "A normal Anchorage adds 5 Naval Capacity" not in prompt
        assert "grouped for calculation by Species" not in prompt
        assert "Treat these as the current baseline" not in prompt


def test_cygnus_hotfix_only_applies_to_4_5_1_and_later():
    initial = load_game_knowledge("Cygnus v4.5.0")
    hotfix = load_game_knowledge("Cygnus v4.5.1")

    assert "Ships do not automatically disengage" not in (initial.content or "")
    assert "Ships do not automatically disengage" in (hotfix.content or "")
    assert hotfix.loaded_through == "4.5.1"


def test_cygnus_boundary_stays_safe_when_snapshot_resources_are_missing(tmp_path: Path):
    patches_dir = tmp_path / "patches"
    patches_dir.mkdir()
    (patches_dir / "4.4.md").write_text("obsolete Pegasus mechanic", encoding="utf-8")
    (patches_dir / "4.5.md").write_text("Cygnus pop groups", encoding="utf-8")

    knowledge = load_game_knowledge(
        "Cygnus v4.5.0",
        patches_dir=patches_dir,
        snapshots_dir=tmp_path / "missing_snapshots",
    )

    assert knowledge.status == "partial"
    assert knowledge.content == "Cygnus pop groups"


def test_unknown_newer_release_still_does_not_receive_old_mechanics():
    knowledge = load_game_knowledge("v4.7.0")
    prompt = build_game_knowledge_prompt("v4.7.0", purpose="advisor")

    assert knowledge.status == "unsupported_newer"
    assert knowledge.content is None
    assert "No verified mechanics pack covers v4.7.0" in prompt


def test_chronicle_prompt_keeps_mechanics_subordinate_to_recorded_evidence():
    prompt = build_game_knowledge_prompt("Pegasus v4.4.6", purpose="chronicle")

    assert "never as evidence that an event occurred" in prompt
    assert "Do not add a name, identity, participant, place, action" in prompt
    assert "Treat 'not recorded' as a limit of the supplied record" in prompt
    assert "Supplied save observations and recorded events are authoritative" in prompt
    assert "Mods can change baseline mechanics" in prompt


def test_advisor_prompt_does_not_extend_rules_into_unverified_outcomes():
    prompt = build_game_knowledge_prompt("Pegasus v4.4.6", purpose="advisor")

    assert "extend a listed rule into an unstated automatic outcome" in prompt
    assert "Verify arithmetic before using a calculated value" in prompt


def test_topic_focused_prompt_keeps_only_relevant_mechanics_and_guardrails():
    full_prompt = build_game_knowledge_prompt("Pegasus v4.4.6", purpose="advisor")
    focused_prompt = build_game_knowledge_prompt(
        "Pegasus v4.4.6",
        purpose="advisor",
        topics="Should I add anchorages before expanding my fleet and naval capacity?",
    )

    assert "A normal Anchorage adds 5 Naval Capacity" in focused_prompt
    assert "Critical 4.x Baseline" in focused_prompt
    assert "Interpretation Guardrails" in focused_prompt
    assert "Psionics & the Shroud" not in focused_prompt
    assert "Nomadic Empires & Arkships" not in focused_prompt
    assert len(focused_prompt) < len(full_prompt) / 2


def test_topic_focused_prompt_prefers_newer_overlay_sections():
    prompt = build_game_knowledge_prompt(
        "Pegasus v4.4.5",
        purpose="advisor",
        topics="operational reserves, resource abundance, and automation",
    )

    assert "Operational Reserves track Energy and Minerals one-to-one" in prompt
    assert "Resource Abundance slider" in prompt
    assert "uses a 3:1 rule rather than one-to-one conversion" not in prompt
    assert "Automated Science Ships return normally after exploring Astral Rifts" not in prompt


def test_topic_focused_prompt_does_not_misreport_available_older_coverage():
    prompt = build_game_knowledge_prompt(
        "Cetus v4.3.5",
        purpose="advisor",
        topics="What should I prioritize next?",
    )

    assert "Verified mechanics for Cetus v4.3.5" in prompt
    assert "## Critical 4.x Baseline" in prompt
    assert "Trade is the Galactic Market currency" in prompt
    assert "No topic-specific mechanics section matched" not in prompt
    assert "No verified mechanics pack covers" not in prompt


def test_topic_focused_cygnus_prompt_preserves_partial_coverage_and_filters_sections():
    prompt = build_game_knowledge_prompt(
        "Cygnus v4.5.1",
        purpose="advisor",
        topics="population and factions",
    )

    assert "Only the listed mechanics are verified through 4.5.1" in prompt
    assert "rather than splitting into separate groups" in prompt
    assert "Do not carry forward older-version rules" in prompt
    assert "A normal Anchorage adds 5 Naval Capacity" not in prompt
    assert "Building a Branch Office costs 75 Influence" not in prompt
    assert "Treat these as the current baseline" not in prompt


@pytest.mark.parametrize("version", ["4.5.0", "4.5.1", "4.5.2", "4.5.3"])
def test_452_rules_are_version_gated_and_remain_partial(version):
    knowledge = load_game_knowledge(version)

    assert knowledge.status == "partial"
    assert knowledge.notes_only is True
    assert ("-50% Specialist Job Efficiency" in knowledge.content) == (version >= "4.5.2")
    assert ("Betharian Processing" in knowledge.content) == (version >= "4.5.3")
    assert ("summed rather than multiplied" in knowledge.content) == (version >= "4.5.3")
    assert (
        knowledge.loaded_through
        == {"4.5.0": "4.5", "4.5.1": "4.5.1", "4.5.2": "4.5.2", "4.5.3": "4.5.3"}[version]
    )
    assert "A normal Anchorage adds 5 Naval Capacity" not in knowledge.content


@pytest.mark.parametrize(
    ("version", "expected_loaded", "expect_461", "expect_462"),
    [
        ("Corona Borealis v4.6.0", "4.6", False, False),
        ("Corona Borealis v4.6.1", "4.6.1", True, False),
        ("Corona Borealis v4.6.2", "4.6.2", True, True),
        ("Corona Borealis v4.6.3", "4.6.2", True, True),
    ],
)
def test_corona_borealis_and_willpower_rules_extend_cygnus_without_pegasus(
    version, expected_loaded, expect_461, expect_462
):
    knowledge = load_game_knowledge(version)
    prompt = build_game_knowledge_prompt(version, purpose="chronicle")

    assert knowledge.status == "partial"
    assert knowledge.notes_only is True
    assert knowledge.loaded_through == expected_loaded
    assert "Founding an Ideology" in (knowledge.content or "")
    assert "Pop Groups" in (knowledge.content or "")
    assert ("1,125 points" in (knowledge.content or "")) is expect_461
    assert ("75% Ideological Strength" in (knowledge.content or "")) is expect_461
    assert ("Install Cryo-Pods" in (knowledge.content or "")) is expect_461
    assert ("Automatically Sell Surpluses" in (knowledge.content or "")) is expect_462
    assert "A normal Anchorage adds 5 Naval Capacity" not in (knowledge.content or "")
    assert f"verified through {expected_loaded}" in prompt


@pytest.mark.parametrize(
    ("question", "expected_text"),
    [
        ("How do Ideologies and Galactic Halls spread?", "Ideological Reach"),
        ("How do I unlock the 5th council seat?", "Galactic Administration"),
        (
            "Do Autochthon Monuments still skip Culture Workers?",
            "Culture Worker jobs have returned",
        ),
        ("How does docked ship repair work now?", "Hull and Armor Regen Speed"),
        ("How do Arkship Cryo-Pods work?", "1,500 Alloys"),
    ],
)
def test_corona_borealis_questions_retrieve_expected_sections(question, expected_text):
    prompt = build_game_knowledge_prompt(
        "Corona Borealis v4.6.1",
        purpose="advisor",
        topics=question,
    )

    assert expected_text in prompt
    assert "Only the listed mechanics are verified through 4.6.1" in prompt


@pytest.mark.parametrize(
    "question",
    [
        "My energy stockpile is full. Am I wasting income?",
        "What does the surplus policy do?",
    ],
)
def test_462_surplus_policy_reaches_full_stockpile_questions(question):
    kwargs = {"purpose": "advisor", "topics": question}
    assert "Automatically Sell Surpluses" in build_game_knowledge_prompt("4.6.2", **kwargs)
    assert "Automatically Sell Surpluses" not in build_game_knowledge_prompt("4.6.1", **kwargs)


def test_462_authoritarian_force_of_will_question_gets_the_current_rule():
    prompt = build_game_knowledge_prompt(
        "4.6.2",
        purpose="advisor",
        topics="Can my authoritarian empire take Force of Will?",
    )
    assert "Authoritarian Ideologies are eligible" in prompt


def test_generic_war_question_is_not_crowded_out_by_ideology_rules():
    prompt = build_game_knowledge_prompt(
        "4.6.2", purpose="advisor", topics="How should I prepare my fleet for war?"
    )
    assert "**Fleet Doctrine:**" in prompt
    assert "**Unification Perk:**" not in prompt


@pytest.mark.parametrize(
    "question",
    ["Where should I assign my envoys?", "Should I use an envoy to improve relations?"],
)
def test_ordinary_envoy_question_gets_diplomacy_not_willpower_rules(question):
    prompt = build_game_knowledge_prompt("4.6.2", purpose="advisor", topics=question)

    assert "### Diplomacy and Subjugation" in prompt
    assert "### Ideologies and Willpower" not in prompt
    assert "### Ideology and Civic Updates" not in prompt


def test_cultural_envoy_question_still_gets_the_force_of_will_rule():
    prompt = build_game_knowledge_prompt(
        "4.6.2", purpose="advisor", topics="How do Cultural Envoys work?"
    )
    assert "**Cultural Envoys:**" in prompt


def test_bare_cultural_envoys_does_not_select_culture_workers():
    prompt = build_game_knowledge_prompt("4.6.2", purpose="advisor", topics="Cultural envoys")
    _, topic_block = split_game_knowledge_prompt(
        "4.6.2", purpose="advisor", topics="Cultural envoys"
    )
    for text in (prompt, topic_block):
        assert "**Cultural Envoys:**" in text
        assert "### Culture Workers, Leaders and Council" not in text


@pytest.mark.parametrize("question", ["Resource surpluses", "Surplus policy"])
def test_surplus_terms_match_resource_surpluses_section(question):
    assert _search_terms("surpluses") == _search_terms("surplus")
    prompt = build_game_knowledge_prompt("4.6.2", purpose="advisor", topics=question)
    assert "### Resource Surpluses and Trade" in prompt
    assert "**Surplus Policy:**" in prompt


def test_462_replaces_only_the_force_of_will_eligibility_rule():
    before = load_game_knowledge("4.6.1").content or ""
    after = load_game_knowledge("4.6.2").content or ""

    assert "not Militarist, Authoritarian, or Xenophobe" in before
    assert "not Militarist, Authoritarian, or Xenophobe" not in after
    assert "Authoritarian Ideologies are eligible" in after
    assert after.count("**Force of Will Eligibility:**") == 1
    assert "**Force of Will Victory:**" in after


@pytest.mark.parametrize("version", ["4.5.1", "4.5.2"])
@pytest.mark.parametrize(
    "question",
    [
        "Why do ships disengage after 15 days?",
        "My fleets disappear from combat. What should I do?",
    ],
)
def test_ship_questions_receive_the_existing_disengagement_correction(version, question):
    prompt = build_game_knowledge_prompt(version, purpose="advisor", topics=question)

    assert "Ships do not automatically disengage" in prompt
    assert "15 days" in prompt


def test_question_matches_rule_label_and_body_without_a_matching_heading():
    prompt = build_game_knowledge_prompt(
        "4.5.2", purpose="advisor", topics="How does branch office influence cost work?"
    )

    assert "Building a Branch Office costs 75 Influence" in prompt
    assert "5 Influence per jump" in prompt
    assert "Do not carry forward older-version rules" in prompt


@pytest.mark.parametrize(
    "question,expected",
    [
        (
            "Does Conserve only reduce Bureaucrat and Researcher output?",
            "-50% Specialist Job Efficiency",
        ),
        ("Do armor components have twice the upkeep of shields?", "equal Energy and Alloy upkeep"),
        (
            "Do Fallen Empire buildings automate my Virtual jobs?",
            "provide no automation for Virtual empires",
        ),
        (
            "Can Franchising force another empire to become my subject?",
            "without guaranteeing acceptance",
        ),
        (
            "Can my nomadic Knights detoxify a Toxic Terraforming Candidate?",
            "Taming or slaying the Toxic God",
        ),
    ],
)
def test_452_advice_questions_receive_decision_relevant_rules(question, expected):
    prompt = build_game_knowledge_prompt("4.5.2", purpose="advisor", topics=question)

    assert expected in prompt
    assert "Only the listed mechanics are verified through 4.5.2" in prompt


def test_unmatched_cygnus_question_does_not_imply_complete_coverage():
    prompt = build_game_knowledge_prompt(
        "4.5.2", purpose="advisor", topics="What should I prioritize next?"
    )

    assert "Only the listed mechanics are verified through 4.5.2" in prompt
    assert "other mechanics remain unverified" in prompt
    assert "## Critical 4.x Baseline" in prompt
    assert "### " not in prompt
    assert "Treat these as the current baseline" not in prompt


@pytest.fixture
def breaking_boundary_pack(tmp_path):
    patches = tmp_path / "patches"
    snapshots = patches / "snapshots"
    snapshots.mkdir(parents=True)
    (snapshots / "4.4.6.md").write_text("# Pegasus\nobsolete pre-Cygnus rule")
    (patches / "4.5.md").write_text("# Cygnus\nverified Cygnus change")
    (patches / "4.5.1.md").write_text("# Cygnus hotfix\nhotfix correction")
    return {"patches_dir": patches, "snapshots_dir": snapshots}


@pytest.mark.parametrize("future_version", ["4.5.2", "4.6.0"])
@pytest.mark.parametrize("save_version", ["4.5.0", "4.5.1"])
def test_future_snapshot_cannot_reintroduce_pre_boundary_mechanics(
    breaking_boundary_pack, future_version, save_version
):
    paths = breaking_boundary_pack
    (paths["snapshots_dir"] / f"{future_version}.md").write_text("future snapshot")

    knowledge = load_game_knowledge(save_version, **paths)
    prompt = build_game_knowledge_prompt(save_version, purpose="advisor", **paths)

    assert knowledge.status == "partial"
    assert knowledge.notes_only
    assert "verified Cygnus change" in prompt
    assert "obsolete pre-Cygnus rule" not in prompt
    assert "future snapshot" not in prompt
    assert "Only the listed mechanics are verified" in prompt
    assert "Treat these as the current baseline" not in prompt
    assert load_game_knowledge("4.4.6", **paths).status == "exact"


@pytest.mark.parametrize("snapshot_kind", ["empty", "comment_only", "unreadable"])
def test_unusable_snapshot_does_not_relax_the_boundary(breaking_boundary_pack, snapshot_kind):
    paths = breaking_boundary_pack
    snapshot = paths["snapshots_dir"] / "4.5.1.md"
    if snapshot_kind == "unreadable":
        snapshot.mkdir()  # Reading a directory raises OSError on every supported platform.
    else:
        snapshot.write_text("" if snapshot_kind == "empty" else "<!-- not audited yet -->")

    knowledge = load_game_knowledge("4.5.1", **paths)
    prompt = build_game_knowledge_prompt("4.5.1", purpose="advisor", **paths)

    assert knowledge.status == "partial"
    assert knowledge.notes_only
    assert "obsolete pre-Cygnus rule" not in prompt
    assert "Only the listed mechanics are verified" in prompt


def test_eligible_snapshot_covers_only_that_version_and_later(breaking_boundary_pack):
    paths = breaking_boundary_pack
    (paths["snapshots_dir"] / "4.5.2.md").write_text("complete Cygnus baseline")

    exact = load_game_knowledge("4.5.2", **paths)
    newer = load_game_knowledge("4.5.3", **paths)
    assert exact.status == "exact"
    assert not exact.notes_only
    assert exact.content == "complete Cygnus baseline"
    assert newer.status == "partial"
    assert newer.loaded_through == "4.5.2"
    assert newer.content == exact.content


def test_no_notes_before_future_snapshot_means_no_legacy_fallback(breaking_boundary_pack):
    paths = breaking_boundary_pack
    (paths["patches_dir"] / "4.5.md").unlink()
    (paths["patches_dir"] / "4.5.1.md").unlink()
    (paths["snapshots_dir"] / "4.5.2.md").write_text("future snapshot")

    knowledge = load_game_knowledge("4.5.1", **paths)

    assert knowledge.status == "unavailable"
    assert knowledge.content is None


def test_unknown_release_line_stays_unsupported_even_with_a_later_snapshot(breaking_boundary_pack):
    paths = breaking_boundary_pack
    (paths["snapshots_dir"] / "4.7.md").write_text("future snapshot")

    knowledge = load_game_knowledge("4.6.0", **paths)

    assert knowledge.status == "unsupported_newer"
    assert knowledge.loaded_through == "4.5.1"
    assert knowledge.content is None


def test_explicit_rule_replacement_keeps_unaffected_older_mechanics(tmp_path):
    snapshots = tmp_path / "snapshots"
    snapshots.mkdir()
    (tmp_path / "4.4.4.md").write_text(
        "# Old notes\n### Economy and Reserves\n"
        "* **Conversion:** Energy uses three-to-one conversion.\n"
        "  This continuation is also obsolete.\n"
        "* **Capacity:** Base reserve capacity is 15,000.\n"
    )
    (tmp_path / "4.4.5.md").write_text(
        "# New notes\n### Economy and Reserve Conversion\n"
        "<!-- supersedes-rule: Conversion -->\n"
        "* **Conversion:** Energy uses one-to-one conversion.\n"
    )
    paths = {"patches_dir": tmp_path, "snapshots_dir": snapshots}

    old = load_game_knowledge("4.4.4", **paths)
    prompt = build_game_knowledge_prompt(
        "4.4.5", purpose="advisor", topics="economy reserve conversion and capacity", **paths
    )
    chronicle = build_game_knowledge_prompt("4.4.5", purpose="chronicle", **paths)

    assert "three-to-one" in old.content
    for content in (prompt, chronicle):
        assert "one-to-one" in content
        assert "15,000" in content
        assert "three-to-one" not in content
        assert "continuation is also obsolete" not in content
        assert "supersedes-rule" not in content


def test_headingless_hotfix_body_is_searchable(tmp_path):
    (tmp_path / "4.4.md").write_text(
        "# Release notes\n* **Combat Disengagement:** Ships stay engaged after 15 days."
    )
    prompt = build_game_knowledge_prompt(
        "4.4",
        purpose="advisor",
        topics="Why do ships disengage?",
        patches_dir=tmp_path,
        snapshots_dir=tmp_path / "snapshots",
    )

    assert "Ships stay engaged" in prompt


def test_nomad_identity_brings_reserves_rules_to_generic_questions():
    def sections(identity):
        prompt = build_game_knowledge_prompt(
            "4.4.6",
            purpose="advisor",
            topics="What should I build next?",
            campaign_identity=identity,
        )
        return "## Operational Reserves & Nomad Economy" in prompt

    assert sections({"is_nomadic": True})
    assert not sections({"is_nomadic": False})
    assert not sections({})


@pytest.mark.parametrize("version", ["4.5.3", "4.6.2"])
@pytest.mark.parametrize("identity", [{"origin": "default"}, {"authority": "democratic"}])
def test_common_empires_bring_no_unrelated_rules(version, identity):
    def static(campaign_identity):
        return split_game_knowledge_prompt(
            version, purpose="advisor", topics="Hello", campaign_identity=campaign_identity
        )[0]

    assert static(identity) == static({})


_ENVOY_SECTIONS = """### Diplomacy and Subjects
* **Relations:** An empire can improve relations with another.

### Halls and Ideologies
* **Galactic Halls:** A Galactic Hall is built above a colony.

### Ambition
* **Cultural Envoys:** Cultural Envoys convert foreign colonies.
"""


@pytest.mark.parametrize(
    ("question", "excluded", "included"),
    [
        ("How do I send an envoy to the galactic community?", ["Halls", "Ambition"], []),
        ("Where do I build Galactic Halls?", ["Ambition"], ["Halls"]),
        ("What do Cultural Envoys do?", ["Halls"], ["Ambition"]),
    ],
)
def test_shared_words_do_not_select_unrelated_rules(question, excluded, included):
    _, selected = _partition_relevant_sections(_ENVOY_SECTIONS, question, limit=3)
    assert not [title for title in excluded if f"### {title}" in selected]
    assert all(f"### {title}" in selected for title in included)


@pytest.mark.parametrize("version", ["4.5.0", "4.5.3", "4.6.0", "4.6.2"])
@pytest.mark.parametrize(
    ("question", "expected_text"),
    [
        ("How do I raise my naval capacity?", "Each Anchorage module adds 5 Naval Capacity"),
        ("How do I reduce empire size?", "Each point above 100 adds 0.2% Technology cost"),
        ("Which district specialization should I pick?", "requires a Tier II capital building"),
        ("What should I research?", "grants bonus research options"),
        ("How do I force peace?", "Status Quo peace after 24 months"),
    ],
)
def test_foundations_answer_basic_questions_from_4_5_on(version, question, expected_text):
    prompt = build_game_knowledge_prompt(version, purpose="advisor", topics=question)

    assert expected_text in prompt
    assert "Population is counted in the thousands" in prompt
    assert "other mechanics remain unverified" in prompt


@pytest.mark.parametrize(
    ("version", "automates"),
    [("4.5.1", None), ("4.5.2", False), ("4.5.3", True), ("4.6.2", True)],
)
def test_virtual_automation_rule_follows_the_save_version(version, automates):
    content = load_game_knowledge(version).content or ""

    assert ("provide no automation for Virtual empires" in content) is (automates is False)
    assert ("give job automation to Virtual Synthetic empires" in content) is (automates is True)
