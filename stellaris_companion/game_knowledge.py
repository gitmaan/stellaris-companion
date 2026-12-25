"""Versioned, provider-neutral Stellaris mechanics for model prompts."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .campaign_evidence import english_identity_names, resolve_content_availability
from .evidence_policy import build_evidence_prompt
from .knowledge_applicability import (
    APPLICABILITY_PATTERN,
    KnowledgeScope,
    load_scope_registry,
)
from .paths import get_repo_root


def _find_default_patches_dir(module_file: Path = Path(__file__)) -> Path:
    """Find source, package-local, or PyInstaller-sibling knowledge resources."""
    package_dir = module_file.resolve().parent
    candidates = (
        get_repo_root(module_file) / "patches",
        package_dir / "patches",
        package_dir.parent / "patches",
    )
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return package_dir / "patches"


DEFAULT_PATCHES_DIR = _find_default_patches_dir()
DEFAULT_SNAPSHOTS_DIR = DEFAULT_PATCHES_DIR / "snapshots"

# Cygnus changed the Pop Group data model, so Pegasus' compiled mechanics cannot
# serve as its baseline. Add future release lines here only after a breaking audit.
BREAKING_SNAPSHOT_BOUNDARIES = frozenset({(4, 5)})

_VERSION_PATTERN = re.compile(r"(\d+)\.(\d+)(?:\.(\d+))?")
_MARKDOWN_SECTION_PATTERN = re.compile(r"(?m)^(#{1,3})\s+(.+?)\s*$")
_SUPERSEDES_RULE_PATTERN = re.compile(r"<!--\s*supersedes-rule:\s*([^\n]+?)\s*-->")
_RULE_PATTERN = re.compile(r"(?m)^[*-]\s+\*\*(?P<label>[^\n*]+):\*\*[^\n]*(?:\n[ \t]+[^\n]*)*")
_SEARCH_STOP_WORDS = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "been",
        "before",
        "but",
        "by",
        "can",
        "could",
        "current",
        "do",
        "does",
        "for",
        "from",
        "game",
        "get",
        "give",
        "had",
        "has",
        "have",
        "how",
        "i",
        "if",
        "in",
        "into",
        "is",
        "it",
        "its",
        "me",
        "more",
        "most",
        "my",
        "next",
        "no",
        "not",
        "of",
        "on",
        "or",
        "our",
        "should",
        "so",
        "some",
        "still",
        "than",
        "that",
        "the",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "through",
        "to",
        "up",
        "use",
        "using",
        "was",
        "we",
        "were",
        "what",
        "when",
        "where",
        "which",
        "who",
        "why",
        "will",
        "with",
        "work",
        "would",
        "you",
        "your",
        "prioritize",
        "priority",
        "advice",
        "explain",
        "tell",
        # Part of many unrelated names: Community, Market, Administration, Halls.
        "galactic",
    ]
)
_SEARCH_ALIASES: dict[str, tuple[str, ...]] = {
    "pop": ("population", "workforce", "colony"),
    "growth": ("population", "workforce", "colony"),
    "job": ("population", "workforce"),
    "district": ("planet", "development", "production"),
    "building": ("planet", "development", "production"),
    "resource": ("economy", "trade", "production", "reserve"),
    "energy": ("economy", "production", "reserve"),
    "mineral": ("economy", "production", "reserve"),
    "alloy": ("economy", "production"),
    "food": ("economy", "production"),
    "technology": ("research", "science", "focus"),
    "tech": ("research", "science", "focus"),
    "scientist": ("research", "science"),
    "ship": ("naval", "fleet", "starbase"),
    "anchorage": ("naval", "fleet", "starbase"),
    "psi": ("psionic", "shroud"),
    "gaia": ("infernal", "hot"),
    "battle": ("combat", "war", "threat"),
    "army": ("combat", "war", "military"),
    "invasion": ("combat", "war", "military"),
    "occupation": ("combat", "war"),
    "ideology": ("willpower", "tenet", "momentum", "reach", "faction", "directive"),
    "ideologies": ("ideology", "willpower", "tenet", "momentum", "reach"),
    "tenet": ("ideology", "willpower", "momentum"),
    "momentum": ("ideology", "willpower", "faction"),
    "directive": ("ideology", "willpower", "gestalt", "policy"),
    "religion": ("ideology", "willpower", "spiritualist"),
    "instinct": ("ideology", "willpower", "hive"),
    "envoy": ("diplomacy",),
    "willpower": ("ideology", "force", "tenet", "hall"),
    "hall": ("galactic", "ideology", "willpower", "reach"),
    "culture": ("worker", "unity", "monument", "memorial"),
    "regen": ("repair", "hull", "armor", "starbase", "fleet"),
    "repair": ("regen", "hull", "armor", "starbase", "fleet"),
    "council": ("administration", "leader", "agenda", "seat"),
    "surplus": ("trade", "stockpile", "policy"),
    "stockpile": ("surplus",),
    "cryo": ("arkship", "nomad", "deep", "sleep"),
    "arkship": ("nomad", "logistics"),
    "waystation": ("nomad", "logistics", "contract"),
    "wayline": ("nomad", "logistics"),
    "cargo": ("reserve", "economy", "logistics"),
    "abundance": ("reserve", "economy"),
    "astral": ("automation", "reliability", "science"),
    "rift": ("automation", "reliability", "science"),
    "automated": ("automation", "reliability"),
    "disengage": ("disengagement", "combat"),
    "disappear": ("disengagement", "combat"),
    # Core Stellaris gameplay terms
    "vassal": ("subject", "subjugation", "diplomacy", "overlord"),
    "subject": ("subjugation", "diplomacy", "overlord", "vassal"),
    "overlord": ("subject", "subjugation", "diplomacy"),
    "subjugation": ("subject", "diplomacy", "vassal"),
    "federation": ("diplomacy", "alliance", "pact", "war"),
    "crisis": ("threat", "combat", "war", "cosmogenesis", "endgame"),
    "fallen": ("dormant", "threat", "awakened", "combat"),
    "awakened": ("fallen", "dormant", "threat", "combat"),
    "megastructure": ("cannon", "gateway", "colossus", "combat"),
    "espionage": ("diplomacy", "intel", "contact"),
    "tradition": ("ascension", "focus", "unity"),
    "ascension": ("psionic", "cybernetic", "biomorphosis", "shroud", "perk"),
    "armor": ("shield", "fleet", "starbase", "combat", "upkeep"),
    "shield": ("armor", "fleet", "starbase", "combat", "upkeep"),
    # Multilingual aliases: German (DE)
    "flotte": ("fleet", "naval", "combat", "ship"),
    "flottenkapazität": ("naval", "fleet", "capacity", "anchorage"),
    "raumstation": ("starbase", "fleet", "defense"),
    "sternbasis": ("starbase", "fleet", "defense"),
    "handel": ("trade", "economy", "market"),
    "handelswert": ("trade", "economy", "market"),
    "wirtschaft": ("economy", "trade", "production"),
    "ressource": ("economy", "production", "reserve"),
    "ressourcen": ("economy", "production", "reserve"),
    "energie": ("energy", "economy", "production"),
    "mineralien": ("mineral", "economy", "production"),
    "legierungen": ("alloy", "economy", "production"),
    "bevölkerung": ("population", "workforce", "colony"),
    "forschung": ("research", "science", "technology"),
    "technologie": ("research", "science", "technology"),
    "krieg": ("war", "combat", "threat"),
    "kampf": ("combat", "war", "fleet"),
    "vasall": ("subject", "subjugation", "diplomacy"),
    "vasallen": ("subject", "subjugation", "diplomacy"),
    "untertan": ("subject", "subjugation", "diplomacy"),
    "föderation": ("federation", "diplomacy", "pact"),
    "krise": ("crisis", "threat", "combat"),
    "gefallenes": ("fallen", "dormant", "threat"),
    "megastruktur": ("megastructure", "cannon", "gateway"),
    "spionage": ("espionage", "diplomacy"),
    "aufstieg": ("ascension", "psionic", "cybernetic"),
    "panzerung": ("armor", "shield", "fleet", "combat"),
    "schild": ("shield", "armor", "fleet", "combat"),
    "schilde": ("shield", "armor", "fleet", "combat"),
    "bezirk": ("district", "planet", "development"),
    "bezirke": ("district", "planet", "development"),
    "kolonie": ("colony", "planet", "population"),
    # Multilingual aliases: French (FR)
    "capacité": ("naval", "fleet", "capacity"),
    "navale": ("naval", "fleet", "capacity"),
    "commerce": ("trade", "economy", "market"),
    "marché": ("market", "trade", "economy"),
    "économie": ("economy", "trade", "production"),
    "énergie": ("energy", "economy", "production"),
    "minéraux": ("mineral", "economy", "production"),
    "alliages": ("alloy", "economy", "production"),
    "recherche": ("research", "science", "technology"),
    "guerre": ("war", "combat", "threat"),
    "vassaux": ("subject", "subjugation", "diplomacy"),
    "sujet": ("subject", "subjugation", "diplomacy"),
    "fédération": ("federation", "diplomacy", "pact"),
    "crise": ("crisis", "threat", "combat"),
    "déchu": ("fallen", "dormant", "threat"),
    "mégastructure": ("megastructure", "cannon", "gateway"),
    "espionnage": ("espionage", "diplomacy"),
    "blindage": ("armor", "shield", "fleet", "combat"),
    "bouclier": ("shield", "armor", "fleet", "combat"),
    "quartier": ("district", "planet", "development"),
    "colonie": ("colony", "planet", "population"),
    # Multilingual aliases: Spanish (ES)
    "flota": ("fleet", "naval", "combat", "ship"),
    "comercio": ("trade", "economy", "market"),
    "mercado": ("market", "trade", "economy"),
    "economía": ("economy", "trade", "production"),
    "energía": ("energy", "economy", "production"),
    "minerales": ("mineral", "economy", "production"),
    "aleaciones": ("alloy", "economy", "production"),
    "población": ("population", "workforce", "colony"),
    "investigación": ("research", "science", "technology"),
    "tecnología": ("research", "science", "technology"),
    "guerra": ("war", "combat", "threat"),
    "vasallo": ("subject", "subjugation", "diplomacy"),
    "súbdito": ("subject", "subjugation", "diplomacy"),
    "federación": ("federation", "diplomacy", "pact"),
    "caído": ("fallen", "dormant", "threat"),
    "megaestructura": ("megastructure", "cannon", "gateway"),
    "espionaje": ("espionage", "diplomacy"),
    "tradición": ("tradition", "ascension"),
    "ascensión": ("ascension", "psionic", "cybernetic"),
    "blindaje": ("armor", "shield", "fleet", "combat"),
    "escudo": ("shield", "armor", "fleet", "combat"),
    "distrito": ("district", "planet", "development"),
    "colonia": ("colony", "planet", "population"),
    # Multilingual aliases: Brazilian Portuguese (PT-BR)
    "frota": ("fleet", "naval", "combat", "ship"),
    "comércio": ("trade", "economy", "market"),
    "economia": ("economy", "trade", "production"),
    "energia": ("energy", "economy", "production"),
    "minérios": ("mineral", "economy", "production"),
    "ligas": ("alloy", "economy", "production"),
    "população": ("population", "workforce", "colony"),
    "pesquisa": ("research", "science", "technology"),
    "tecnologia": ("research", "science", "technology"),
    "vassalo": ("subject", "subjugation", "diplomacy"),
    "súdito": ("subject", "subjugation", "diplomacy"),
    "federação": ("federation", "diplomacy", "pact"),
    "megaestrutura": ("megastructure", "cannon", "gateway"),
    "espionagem": ("espionage", "diplomacy"),
    "tradição": ("tradition", "ascension"),
    "ascensão": ("ascension", "psionic", "cybernetic"),
    "blindagem": ("armor", "shield", "fleet", "combat"),
    "colônia": ("colony", "planet", "population"),
}

# CJK terms appear inside unsegmented sentences, so match them by substring.
_CJK_SEARCH_ALIASES: dict[str, tuple[str, ...]] = {
    # Japanese (JA)
    "艦隊": ("fleet", "naval", "combat", "ship"),
    "海軍": ("naval", "fleet", "capacity"),
    "星系基地": ("starbase", "fleet", "defense"),
    "交易": ("trade", "economy", "market"),
    "市場": ("market", "trade", "economy"),
    "経済": ("economy", "trade", "production"),
    "人口": ("population", "workforce", "colony"),
    "研究": ("research", "science", "technology"),
    "戦争": ("war", "combat", "threat"),
    "戦闘": ("combat", "war", "fleet"),
    "属国": ("subject", "subjugation", "diplomacy", "vassal"),
    "従属": ("subject", "subjugation", "diplomacy", "vassal"),
    "連邦": ("federation", "diplomacy", "pact"),
    "危機": ("crisis", "threat", "combat"),
    "没落": ("fallen", "dormant", "threat"),
    "巨大構造物": ("megastructure", "cannon", "gateway"),
    "メガストラクチャー": ("megastructure", "cannon", "gateway"),
    "諜報": ("espionage", "diplomacy"),
    "伝統": ("tradition", "ascension"),
    "アセンション": ("ascension", "psionic", "cybernetic"),
    "装甲": ("armor", "shield", "fleet", "combat"),
    "シールド": ("shield", "armor", "fleet", "combat"),
    "区域": ("district", "planet", "development"),
    "植民地": ("colony", "planet", "population"),
    "遊牧": ("nomad", "arkship", "reserve"),
    # Simplified Chinese (ZH-Hans)
    "舰队": ("fleet", "naval", "combat", "ship"),
    "海军": ("naval", "fleet", "capacity"),
    "恒星基地": ("starbase", "fleet", "defense"),
    "贸易": ("trade", "economy", "market"),
    "星海市场": ("market", "trade", "economy"),
    "经济": ("economy", "trade", "production"),
    "科研": ("research", "science", "technology"),
    "科技": ("research", "science", "technology"),
    "战争": ("war", "combat", "threat"),
    "战斗": ("combat", "war", "fleet"),
    "附庸": ("subject", "subjugation", "diplomacy", "vassal"),
    "联邦": ("federation", "diplomacy", "pact"),
    "天灾": ("crisis", "threat", "combat"),
    "危机": ("crisis", "threat", "combat"),
    "堕落": ("fallen", "dormant", "threat"),
    "巨构": ("megastructure", "cannon", "gateway"),
    "谍报": ("espionage", "diplomacy"),
    "间谍": ("espionage", "diplomacy"),
    "传统": ("tradition", "ascension"),
    "飞升": ("ascension", "psionic", "cybernetic"),
    "护盾": ("shield", "armor", "fleet", "combat"),
    "护甲": ("armor", "shield", "fleet", "combat"),
    "区划": ("district", "planet", "development"),
    "殖民地": ("colony", "planet", "population"),
    "游牧": ("nomad", "arkship", "reserve"),
}

KnowledgeStatus = Literal["exact", "partial", "unsupported_newer", "unavailable"]
KnowledgePurpose = Literal["advisor", "chronicle"]


@dataclass(frozen=True)
class GameKnowledgeContext:
    """Resolved mechanics and their coverage for one game version."""

    requested_version: str
    target_version: str | None
    loaded_through: str | None
    status: KnowledgeStatus
    content: str | None
    notes_only: bool = False
    annotated_content: str | None = None


def parse_version(version: str) -> tuple[int, int, int] | None:
    """Parse a major.minor[.patch] version into a sortable tuple."""
    match = re.fullmatch(r"(\d+)\.(\d+)(?:\.(\d+))?", str(version or "").strip())
    if not match:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3) or 0)


def extract_version(version: str) -> str | None:
    """Extract the most specific numeric version from a display string."""
    match = _VERSION_PATTERN.search(str(version or ""))
    if not match:
        return None
    parts = [match.group(1), match.group(2)]
    if match.group(3) is not None:
        parts.append(match.group(3))
    return ".".join(parts)


def clean_knowledge_content(content: str, *, keep_applicability: bool = False) -> str:
    """Remove maintainer comments while retaining model-useful Markdown structure."""
    if not keep_applicability:
        # Optional annotations must not alter even the default prompt's whitespace.
        content = re.sub(r"(?m)^[ \t]*" + APPLICABILITY_PATTERN.pattern + r"[ \t]*\n?", "", content)
        content = re.sub(APPLICABILITY_PATTERN.pattern + r"[ \t]*", "", content)
    cleaned = re.sub(
        r"<!--.*?-->",
        lambda match: (
            match[0] if keep_applicability and APPLICABILITY_PATTERN.fullmatch(match[0]) else ""
        ),
        content,
        flags=re.DOTALL,
    )
    lines = [line.rstrip() for line in cleaned.splitlines()]
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines)


def list_versioned_markdown(directory: Path) -> list[str]:
    """List version-named Markdown files in numeric order."""
    if not directory.exists():
        return []
    versions: list[tuple[tuple[int, int, int], str]] = []
    for file_path in directory.glob("*.md"):
        parsed = parse_version(file_path.stem)
        if parsed is not None:
            versions.append((parsed, file_path.stem))
    versions.sort(key=lambda item: item[0])
    return [version for _, version in versions]


def _load_file(version: str, directory: Path) -> str | None:
    path = directory / f"{version}.md"
    if not path.exists():
        return None
    try:
        content = path.read_text(encoding="utf-8")
        return content if clean_knowledge_content(content) else None
    except OSError:
        return None


def _combine_knowledge(parts: list[str], *, keep_applicability: bool = False) -> str | None:
    """Apply explicit rule replacements without discarding unrelated older facts."""
    content = ""
    for part in parts:
        replaced_labels = set(_SUPERSEDES_RULE_PATTERN.findall(part))
        if replaced_labels:
            content = _RULE_PATTERN.sub(
                lambda match, labels=replaced_labels: "" if match["label"] in labels else match[0],
                content,
            )
        content += f"\n\n{clean_knowledge_content(part, keep_applicability=keep_applicability)}"
    return clean_knowledge_content(content, keep_applicability=keep_applicability) or None


def _apply_applicability(
    content: str,
    *,
    topics: str | None,
    identity: dict | None,
    scopes: dict[str, KnowledgeScope],
) -> str:
    """Keep observed or explicitly requested scopes, with their conditions intact.

    An annotation before a section's first rule scopes the section. An inline
    annotation belongs to that rule, so replacements remove its metadata too.
    Full-reference consumers retain all resolved scopes as conditional context.
    """

    def scope_note(name: str) -> str | None:
        scope = scopes.get(name)
        if scope is None:
            return None
        status = scope.assess(identity)
        if topics is not None and status != "supported" and not scope.requested_by(topics):
            return None
        return scope.reference_note(status)

    def render_section(section: str) -> str:
        first_rule = _RULE_PATTERN.search(section)
        intro = section[: first_rule.start()] if first_rule else section
        section_scope = APPLICABILITY_PATTERN.search(intro)
        if section_scope:
            note = scope_note(section_scope[1])
            if note is None:
                return ""
            section = section.replace(section_scope[0], note, 1)

        def render_rule(match: re.Match) -> str:
            annotation = APPLICABILITY_PATTERN.search(match[0])
            if not annotation:
                return match[0]
            note = scope_note(annotation[1])
            if note is None:
                return ""
            return match[0].replace(annotation[0], f"({note})", 1)

        rendered = _RULE_PATTERN.sub(render_rule, section)
        # Do not leave an empty scoped section competing for retrieval slots.
        if first_rule and not _RULE_PATTERN.search(rendered):
            return ""
        return rendered.strip()

    headings = list(_MARKDOWN_SECTION_PATTERN.finditer(content))
    if not headings:
        return clean_knowledge_content(render_section(content))
    sections = [content[: headings[0].start()].strip()]
    for index, match in enumerate(headings):
        end = headings[index + 1].start() if index + 1 < len(headings) else len(content)
        sections.append(render_section(content[match.start() : end]))
    return clean_knowledge_content("\n\n".join(section for section in sections if section))


def _search_terms(text: str, *, expand_aliases: bool = True) -> set[str]:
    # Cultural Envoys are ships, not the envoys sent on diplomatic missions.
    lowered = text.lower().replace("cultural envoy", "culturalenvoy")
    terms = {
        term
        for term in re.findall(r"[^\W_]+", lowered)
        if term not in _SEARCH_STOP_WORDS and not term.isdigit()
    }
    singular_terms = {
        f"{term[:-3]}y" if term.endswith("ies") else term[:-1]
        for term in terms
        if len(term) > 3 and term.endswith(("ies", "s"))
    }
    terms.update(singular_terms)
    if expand_aliases:
        for term in tuple(terms):
            terms.update(_SEARCH_ALIASES.get(term, ()))
        if any(ord(ch) > 0x2E7F for ch in lowered):
            for cjk_term, targets in _CJK_SEARCH_ALIASES.items():
                if cjk_term in lowered:
                    terms.update(targets)
    return terms


def _partition_relevant_sections(
    content: str, topics: str, *, limit: int, identity: str = ""
) -> tuple[str, str]:
    """Split selected mechanics into campaign-static and per-question sections.

    The static half contains always-on baselines plus at most one campaign-identity
    section (independent of ``topics`` so it stays prefix-cache-stable across
    consecutive questions). The dynamic half contains only additional sections
    matched by ``topics``.
    """
    headings = list(_MARKDOWN_SECTION_PATTERN.finditer(content))
    if not headings:
        return content, ""

    topic_terms = _search_terms(topics, expand_aliases=False)
    alias_terms = _search_terms(topics) - topic_terms
    static_selected: set[int] = set()
    candidates: list[tuple[int, int]] = []
    identity_terms = _search_terms(identity, expand_aliases=False)
    identity_candidates: list[tuple[int, int]] = []

    for index, match in enumerate(headings):
        title = match.group(2).strip()
        normalized_title = title.lower()
        if (
            "critical 4.x baseline" in normalized_title
            or "interpretation guardrails" in normalized_title
        ):
            static_selected.add(index)
            continue

        end = headings[index + 1].start() if index + 1 < len(headings) else len(content)
        # Score gameplay text, never maintainer metadata or generated scope notes.
        body = clean_knowledge_content(content[match.end() : end]).strip()
        if not body:
            continue  # Document titles are not mechanics sections.
        title_terms = _search_terms(title, expand_aliases=False)
        body_terms = _search_terms(body, expand_aliases=False)
        label_terms = _search_terms(
            " ".join(rule["label"] for rule in _RULE_PATTERN.finditer(body)),
            expand_aliases=False,
        )
        score = (
            4 * len(topic_terms & title_terms)
            + 3 * len(topic_terms & label_terms)
            + len(topic_terms & body_terms)
            + 2 * len(alias_terms & title_terms)
            + len(alias_terms & label_terms)
        )
        if score:
            candidates.append((score, index))
        identity_score = 2 * len(identity_terms & title_terms) + len(identity_terms & label_terms)
        if identity_score:
            identity_candidates.append((identity_score, index))

    # Preserve question priority. At most one additional identity section can
    # supply civic mechanics for a generic question without flooding the prompt.
    if limit > 0 and identity_candidates:
        static_selected.add(max(identity_candidates)[1])

    topic_selected: set[int] = set()
    # Recency breaks ties; sharing a topic does not make an older section obsolete.
    # Actual superseded rules have already been removed by _combine_knowledge.
    candidates.sort(reverse=True)
    if candidates and limit > 0:
        # An incidental body mention should not fill a spare slot beside a strong
        # rule/title match (e.g. Hedonists mentioning population in an ethics query).
        minimum_score = candidates[0][0] / 4
        topic_selected.update(
            index
            for score, index in candidates[:limit]
            if score >= minimum_score and index not in static_selected
        )

    def _render_indices(indices: set[int]) -> str:
        sections: list[str] = []
        for index in sorted(indices):
            start = headings[index].start()
            end = headings[index + 1].start() if index + 1 < len(headings) else len(content)
            sections.append(content[start:end].strip())
        return "\n\n".join(sections)

    return _render_indices(static_selected), _render_indices(topic_selected)


def _select_relevant_sections(content: str, topics: str, *, limit: int, identity: str = "") -> str:
    """Keep safety baselines plus the few mechanics sections relevant to a request."""
    headings = list(_MARKDOWN_SECTION_PATTERN.finditer(content))
    if not headings:
        return content

    topic_terms = _search_terms(topics, expand_aliases=False)
    alias_terms = _search_terms(topics) - topic_terms
    selected: set[int] = set()
    candidates: list[tuple[int, int]] = []
    identity_terms = _search_terms(identity, expand_aliases=False)
    identity_candidates: list[tuple[int, int]] = []

    for index, match in enumerate(headings):
        title = match.group(2).strip()
        normalized_title = title.lower()
        if (
            "critical 4.x baseline" in normalized_title
            or "interpretation guardrails" in normalized_title
        ):
            selected.add(index)
            continue

        end = headings[index + 1].start() if index + 1 < len(headings) else len(content)
        # Score gameplay text, never maintainer metadata or generated scope notes.
        body = clean_knowledge_content(content[match.end() : end]).strip()
        if not body:
            continue  # Document titles are not mechanics sections.
        title_terms = _search_terms(title, expand_aliases=False)
        body_terms = _search_terms(body, expand_aliases=False)
        label_terms = _search_terms(
            " ".join(rule["label"] for rule in _RULE_PATTERN.finditer(body)),
            expand_aliases=False,
        )
        score = (
            4 * len(topic_terms & title_terms)
            + 3 * len(topic_terms & label_terms)
            + len(topic_terms & body_terms)
            + 2 * len(alias_terms & title_terms)
            + len(alias_terms & label_terms)
        )
        if score:
            candidates.append((score, index))
        identity_score = 2 * len(identity_terms & title_terms) + len(identity_terms & label_terms)
        if identity_score:
            identity_candidates.append((identity_score, index))

    # Recency breaks ties; sharing a topic does not make an older section obsolete.
    # Actual superseded rules have already been removed by _combine_knowledge.
    candidates.sort(reverse=True)
    if candidates:
        # An incidental body mention should not fill a spare slot beside a strong
        # rule/title match (e.g. Hedonists mentioning population in an ethics query).
        minimum_score = candidates[0][0] / 4
        selected.update(index for score, index in candidates[:limit] if score >= minimum_score)
    # Preserve question priority. At most one additional identity section can
    # supply civic mechanics for a generic question without flooding the prompt.
    if limit > 0 and identity_candidates:
        selected.add(max(identity_candidates)[1])

    sections: list[str] = []
    for index in sorted(selected):
        start = headings[index].start()
        end = headings[index + 1].start() if index + 1 < len(headings) else len(content)
        sections.append(content[start:end].strip())
    return "\n\n".join(sections)


def load_game_knowledge(
    version: str,
    *,
    cumulative: bool = True,
    prefer_snapshot: bool = True,
    patches_dir: Path = DEFAULT_PATCHES_DIR,
    snapshots_dir: Path = DEFAULT_SNAPSHOTS_DIR,
) -> GameKnowledgeContext:
    """Resolve mechanics without presenting stale knowledge as current truth."""
    target_version = extract_version(version)
    target_key = parse_version(target_version) if target_version else None
    if target_key is None or target_version is None:
        return GameKnowledgeContext(version, None, None, "unavailable", None)

    patch_versions = list_versioned_markdown(patches_dir)
    snapshot_versions = list_versioned_markdown(snapshots_dir)
    known_versions = patch_versions + snapshot_versions
    known_keys = [parse_version(item) for item in known_versions]
    comparable_keys = [item for item in known_keys if item is not None]
    known_line = any(key[:2] == target_key[:2] for key in comparable_keys)
    earlier_key = max((key for key in comparable_keys if key <= target_key), default=None)
    if not known_line and earlier_key is not None:
        return GameKnowledgeContext(
            version,
            target_version,
            ".".join(str(part) for part in earlier_key),
            "unsupported_newer",
            None,
        )

    # A snapshot is usable only for this save and only on this side of the latest
    # breaking release. Future, unreadable, or empty snapshots cannot relax it.
    boundary = max(
        (
            (major, minor, 0)
            for major, minor in BREAKING_SNAPSHOT_BOUNDARIES
            if (major, minor, 0) <= target_key
        ),
        default=None,
    )
    snapshot_key: tuple[int, int, int] | None = None
    snapshot_content = None
    snapshot_version = None
    if cumulative and prefer_snapshot:
        for candidate in reversed(snapshot_versions):
            key = parse_version(candidate)
            if key is None or key > target_key or (boundary is not None and key < boundary):
                continue
            content = _load_file(candidate, snapshots_dir)
            if content:
                snapshot_key, snapshot_version, snapshot_content = key, candidate, content
                break
    notes_only_line = boundary is not None and snapshot_key is None

    if not cumulative:
        content_parts: list[str] = []
        loaded_version: str | None = None
        for patch_version in patch_versions:
            patch_key = parse_version(patch_version)
            if patch_key is None:
                continue
            if patch_key[:2] == target_key[:2] and patch_key <= target_key:
                content = _load_file(patch_version, patches_dir)
                if content:
                    content_parts.append(content)
                    loaded_version = patch_version
        status: KnowledgeStatus = (
            "exact" if loaded_version == target_version and not notes_only_line else "partial"
        )
        annotated = _combine_knowledge(content_parts, keep_applicability=True)
        return GameKnowledgeContext(
            version,
            target_version,
            loaded_version,
            status if content_parts else "unavailable",
            clean_knowledge_content(annotated) if annotated else None,
            notes_only=notes_only_line,
            annotated_content=annotated,
        )

    content_parts = []
    loaded_version = None
    if snapshot_content:
        content_parts.append(snapshot_content)
        loaded_version = snapshot_version

    for patch_version in patch_versions:
        patch_key = parse_version(patch_version)
        if patch_key is None or patch_key > target_key:
            continue
        if boundary is not None and patch_key < boundary:
            continue
        if snapshot_key is not None and patch_key <= snapshot_key:
            continue
        content = _load_file(patch_version, patches_dir)
        if content:
            content_parts.append(content)
            loaded_version = patch_version

    status = "exact" if loaded_version == target_version and not notes_only_line else "partial"
    annotated = _combine_knowledge(content_parts, keep_applicability=True)
    return GameKnowledgeContext(
        version,
        target_version,
        loaded_version,
        status if content_parts else "unavailable",
        clean_knowledge_content(annotated) if annotated else None,
        notes_only=notes_only_line,
        annotated_content=annotated,
    )


def build_content_evidence_prompt(metadata: dict) -> str:
    """Always retain content-access evidence, independent of topic retrieval."""
    return (
        "[INTERNAL CONTENT EVIDENCE - not proof of current unlocks or eligibility]\n"
        + json.dumps(resolve_content_availability(metadata), ensure_ascii=False)
    )


def build_game_knowledge_prompt(
    version: str,
    *,
    purpose: KnowledgePurpose,
    topics: str | None = None,
    campaign_metadata: dict | None = None,
    campaign_identity: dict | None = None,
    experimental_applicability: bool = False,
    max_topic_sections: int = 3,
    patches_dir: Path = DEFAULT_PATCHES_DIR,
    snapshots_dir: Path = DEFAULT_SNAPSHOTS_DIR,
) -> str:
    """Build shared evidence rules and verified mechanics for a model system prompt."""
    knowledge = load_game_knowledge(
        version,
        patches_dir=patches_dir,
        snapshots_dir=snapshots_dir,
    )
    lines = [
        "[INTERNAL GAME KNOWLEDGE - never mention this block to the user]",
        build_evidence_prompt(purpose),
        build_content_evidence_prompt({**(campaign_metadata or {}), "version": version}),
    ]

    # Held out of app defaults pending demonstrated answer-quality benefit.
    knowledge_content = (
        knowledge.annotated_content if experimental_applicability else knowledge.content
    )
    if knowledge_content and topics is not None:
        identity_names = " ".join(english_identity_names(campaign_identity))
        if isinstance(campaign_identity, dict) and campaign_identity.get("is_nomadic") is True:
            # A Nomad's economy questions need the reserves rules, whatever the wording.
            identity_names = f"{identity_names} Operational Reserves Nomad Economy".strip()
        knowledge_content = _select_relevant_sections(
            knowledge_content,
            topics,
            limit=max(0, max_topic_sections),
            identity=identity_names,
        )

    # Preserve the baseline's section selection. Pruning a specialised rule must
    # not promote a different section, and scope notes must never affect ranking.
    if (
        experimental_applicability
        and knowledge_content
        and APPLICABILITY_PATTERN.search(knowledge_content)
    ):
        knowledge_content = _apply_applicability(
            knowledge_content,
            topics=topics,
            identity=campaign_identity,
            scopes=load_scope_registry(patches_dir / "applicability.json"),
        )

    if knowledge_content and knowledge.status == "exact":
        lines.extend(
            [
                "",
                f"Verified mechanics for {version}:",
                "Treat these as the current baseline. Do not discuss patches or changes.",
                "",
                knowledge_content,
            ]
        )
    elif knowledge_content:
        if knowledge.notes_only:
            lines.extend(
                [
                    "",
                    f"Only the listed mechanics changes are verified through {knowledge.loaded_through}.",
                    f"The campaign reports {version}; other mechanics remain unverified for this version.",
                    "Do not carry forward older-version rules without campaign evidence.",
                    "Use the following only when it agrees with supplied campaign evidence:",
                    "",
                    knowledge_content,
                ]
            )
        else:
            lines.extend(
                [
                    "",
                    f"Mechanics coverage is verified only through {knowledge.loaded_through}.",
                    f"The campaign reports {version}; do not assume older details remained unchanged.",
                    "Use the following only when it agrees with supplied campaign evidence:",
                    "",
                    knowledge_content,
                ]
            )
    elif knowledge.content and topics is not None:
        lines.extend(
            [
                "",
                f"Mechanics coverage is {knowledge.status}, through {knowledge.loaded_through}.",
                "No topic-specific mechanics section matched this request; this is not proof that no rule applies.",
                "Do not assume unlisted or older-version mechanics are verified.",
                "Rely on supplied campaign evidence and the evidence policy above.",
            ]
        )
    else:
        lines.extend(
            [
                "",
                f"No verified mechanics pack covers {version}.",
                "Be conservative about version-specific mechanics and rely on campaign evidence.",
            ]
        )

    return "\n".join(lines)


def split_game_knowledge_prompt(
    version: str,
    *,
    purpose: KnowledgePurpose,
    topics: str,
    campaign_metadata: dict | None = None,
    campaign_identity: dict | None = None,
    experimental_applicability: bool = False,
    max_topic_sections: int = 3,
    patches_dir: Path = DEFAULT_PATCHES_DIR,
    snapshots_dir: Path = DEFAULT_SNAPSHOTS_DIR,
) -> tuple[str, str]:
    """Load game knowledge once and split into prefix-cache-stable + per-question blocks.

    Returns ``(static_system_block, dynamic_topic_block)``:
    - ``static_system_block`` is strictly independent of ``topics`` so the system
      prompt stays byte-identical across consecutive questions on the same save.
      It always carries evidence rules, content availability, honest coverage
      caveats for ``version`` (without claiming nothing matched when topic rules
      may be supplied below), always-on baselines, and at most one static
      empire-identity section.
    - ``dynamic_topic_block`` carries only extra per-question topic sections,
      headed with the exact status-appropriate coverage caveat (never escalating
      partial or notes-only rules to full authority).
    """
    knowledge = load_game_knowledge(
        version,
        patches_dir=patches_dir,
        snapshots_dir=snapshots_dir,
    )
    static_lines = [
        "[INTERNAL GAME KNOWLEDGE - never mention this block to the user]",
        build_evidence_prompt(purpose),
        build_content_evidence_prompt({**(campaign_metadata or {}), "version": version}),
    ]

    raw_content = knowledge.annotated_content if experimental_applicability else knowledge.content
    static_content = ""
    topic_content = ""
    if raw_content:
        identity_names = " ".join(english_identity_names(campaign_identity))
        if isinstance(campaign_identity, dict) and campaign_identity.get("is_nomadic") is True:
            identity_names = f"{identity_names} Operational Reserves Nomad Economy".strip()
        static_content, topic_content = _partition_relevant_sections(
            raw_content,
            topics,
            limit=max(0, max_topic_sections),
            identity=identity_names,
        )
        if experimental_applicability:
            scopes = load_scope_registry(patches_dir / "applicability.json")
            if static_content and APPLICABILITY_PATTERN.search(static_content):
                static_content = _apply_applicability(
                    static_content,
                    topics=None,
                    identity=campaign_identity,
                    scopes=scopes,
                )
            if topic_content and APPLICABILITY_PATTERN.search(topic_content):
                topic_content = _apply_applicability(
                    topic_content,
                    topics=topics,
                    identity=campaign_identity,
                    scopes=scopes,
                )

    dynamic_lines: list[str] = []
    if knowledge.content and knowledge.status == "exact":
        if static_content:
            static_lines.extend(
                [
                    "",
                    f"Verified mechanics for {version}:",
                    "Treat these as the current baseline. Do not discuss patches or changes.",
                    "",
                    static_content,
                ]
            )
        else:
            static_lines.extend(
                [
                    "",
                    f"Mechanics coverage is exact for {version}.",
                    "Any question-specific verified mechanics are provided in GAME MECHANICS SUPPLEMENT when matched.",
                ]
            )
        if topic_content:
            dynamic_lines.extend(
                [
                    "GAME MECHANICS SUPPLEMENT:",
                    f"Verified mechanics for {version} matching this question.",
                    "Treat these as the current baseline. Do not discuss patches or changes.",
                    "",
                    topic_content,
                ]
            )
    elif knowledge.content:
        if knowledge.notes_only:
            static_lines.extend(
                [
                    "",
                    f"Only the listed mechanics changes are verified through {knowledge.loaded_through}.",
                    f"The campaign reports {version}; other mechanics remain unverified for this version.",
                    "Do not carry forward older-version rules without campaign evidence.",
                    "Use any listed or supplemental mechanics below only when they agree with supplied campaign evidence.",
                ]
            )
            if static_content:
                static_lines.extend(["", static_content])
            if topic_content:
                dynamic_lines.extend(
                    [
                        "GAME MECHANICS SUPPLEMENT:",
                        f"Only the listed mechanics changes are verified through {knowledge.loaded_through}.",
                        f"The campaign reports {version}; other mechanics remain unverified for this version.",
                        "Do not carry forward older-version rules without campaign evidence.",
                        "Use the following only when it agrees with supplied campaign evidence:",
                        "",
                        topic_content,
                    ]
                )
        else:
            static_lines.extend(
                [
                    "",
                    f"Mechanics coverage is verified only through {knowledge.loaded_through}.",
                    f"The campaign reports {version}; do not assume older details remained unchanged.",
                    "Use any listed or supplemental mechanics below only when they agree with supplied campaign evidence.",
                ]
            )
            if static_content:
                static_lines.extend(["", static_content])
            if topic_content:
                dynamic_lines.extend(
                    [
                        "GAME MECHANICS SUPPLEMENT:",
                        f"Mechanics coverage is verified only through {knowledge.loaded_through}.",
                        f"The campaign reports {version}; do not assume older details remained unchanged.",
                        "Use the following only when it agrees with supplied campaign evidence:",
                        "",
                        topic_content,
                    ]
                )
    else:
        static_lines.extend(
            [
                "",
                f"No verified mechanics pack covers {version}.",
                "Be conservative about version-specific mechanics and rely on campaign evidence.",
            ]
        )

    return "\n".join(static_lines), "\n".join(dynamic_lines)
