"""A question finds the same game rules in every app language."""

import json
import re
from functools import lru_cache
from pathlib import Path

import pytest

from stellaris_companion.game_knowledge import (
    _select_relevant_sections,
    build_game_knowledge_prompt,
    load_game_knowledge,
    split_game_knowledge_prompt,
)
from stellaris_companion.knowledge_terms import GAME_TERMS, LANGUAGES, to_english_game_terms

QUESTIONS = json.loads(
    (Path(__file__).parent / "fixtures" / "multilingual_questions.json").read_text(encoding="utf-8")
)


@lru_cache
def _rules(version: str) -> str:
    return load_game_knowledge(version).content or ""


def _sections(version: str, question: str) -> list[str]:
    selected = _select_relevant_sections(_rules(version), to_english_game_terms(question), limit=3)
    return re.findall(r"(?m)^#{2,3} (.+)$", selected)


@pytest.mark.parametrize("version", ["Pegasus v4.4.6", "Corona Borealis v4.6.2"])
@pytest.mark.parametrize("language", LANGUAGES)
def test_translated_questions_find_the_same_sections_as_english(version, language):
    different = [
        row[language]
        for row in QUESTIONS
        if language in row and _sections(version, row[language]) != _sections(version, row["en"])
    ]
    assert different == []


@pytest.mark.parametrize(
    "question",
    [
        "Soll ich eine Ideologie gründen?",
        "Dois-je fonder une idéologie ?",
        "¿Debo fundar una ideología?",
        "Devo fundar uma ideologia?",
        "イデオロギーを創設すべき？",
        "我应该创立意识形态吗？",
    ],
)
def test_prompts_translate_the_question(question):
    prompt = build_game_knowledge_prompt("4.6.2", purpose="advisor", topics=question)
    assert "**Founding an Ideology:**" in prompt
    _, topic_block = split_game_knowledge_prompt("4.6.2", purpose="advisor", topics=question)
    assert "**Founding an Ideology:**" in topic_block


@pytest.mark.parametrize(
    "question",
    [
        "Danke, das war sehr hilfreich!",
        "Einen schönen Tag noch!",
        "Was soll ich anschließend tun?",
        "¡Súper, gracias!",
        "Super, danke!",
        "Kompakt",
        "Too fast",
        "That was fast, thanks!",
        "Das ist der Grund, warum ich frage.",
        "Merci, c'était très utile !",
        "Tu as un conseil ?",
        "What's going on?",
        "How’s it going?",
        "It's 2250, what now?",
        "I'd like advice",
        "Don't worry!",
        "Good morning!",
        "Is this good?",
        "¿Tienes algún consejo?",
        "Muito obrigado pela ajuda!",
        "どうもありがとう！",
        "你有什么建议吗？",
    ],
)
def test_small_talk_finds_no_rules(question):
    for version in ("4.4.6", "4.6.2"):
        assert _sections(version, question) == _sections(version, "")


def test_english_questions_are_left_alone():
    for row in QUESTIONS:
        assert to_english_game_terms(row["en"]) == row["en"]
    assert to_english_game_terms("What do Galactic Halls do?") == "What do Galactic Halls do?"


def test_english_names_survive_in_other_languages():
    assert "zanaam" in to_english_game_terms("Was bringt mir der Handel mit Zanaam?")


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("Wie krieg ich mehr Pops?", "pop"),
        ("Ich krieg keine Energie", "energy"),
        ("Ich kriege keine Energie", "energy"),
        ("poblacion", "poblacion population"),
        ("Meine Flottenstärke", "military power"),
        ("POPの幸福度", "pop happiness"),
        ("メガストラクチャー", "megastructure"),
    ],
)
def test_wording_matches(question, expected):
    assert to_english_game_terms(question) == expected


def test_term_table_is_complete():
    """Rows need all languages, and no wording may match everything."""
    for term, columns in GAME_TERMS.items():
        assert len(columns) == len(LANGUAGES), term
        assert any(columns), term
        for column in filter(None, columns):
            assert all(wording.strip("* ") for wording in column.split("|")), term


def test_rule_names_keep_their_words_when_typed_alone():
    """A bare English rule name has no grammar to show its language."""
    for version in ("4.4.6", "4.6.2"):
        for label in re.findall(r"(?m)^[*-]\s+\*\*([^\n*]+):\*\*", _rules(version)):
            assert _sections(version, label), label


@pytest.mark.parametrize(
    "question",
    [
        "War score",
        "Win war fast",
        "Best war strategy",
        "Help, losing war!",
        "AI war",
        "AI at war",
        "war type",
        "Enemy's war goals",
    ],
)
@pytest.mark.parametrize("version", ["4.4.6", "4.6.2"])
def test_short_english_war_questions_find_war_rules(version, question):
    war_sections = {
        "Combat, Wars & Strategic Threats",
        "Occupation and Surrender",
        "War Exhaustion and Peace",
    }
    assert war_sections & set(_sections(version, question))


def test_invading_a_planet_finds_the_surrender_rules():
    question = "How do I invade an enemy planet?"
    assert "Occupation and Surrender" in _sections("4.6.2", question)


@pytest.mark.parametrize(
    "phrase",
    ["Research rates low", "custodianship", "retirement home", "siege weapons", "rats"],
)
def test_short_english_phrases_gain_no_other_meaning(phrase):
    assert set(to_english_game_terms(phrase).lower().split()) == set(phrase.lower().split())


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("Was soll ich erforschen?", "research"),
        ("Wie soll ich meine Schiffe gestalten?", "ship"),
        ("¿Cómo establecer una colonia?", "colony establecer"),
        ("Como funciona a conquista de planetas?", "conquer planet"),
        ("¿Cómo va la conquista de planetas?", "conquer planet va"),
        ("Was ist das Kommandolimit?", "command limit"),
        ("Kann ich mich einer Föderation anschließen?", "federation join"),
        ("Was, wenn ich mich einer Föderation anschließe?", "federation join"),
        ("¿Qué pasa si superamos la capacidad naval?", "over naval capacity pasa"),
        ("Quelle est la limite de commandement ?", "command limit"),
        ("¿Qué es el límite de mando?", "command limit"),
        ("O que é o limite de comando?", "command limit"),
        ("指揮上限とは？", "command limit"),
        ("指挥上限是什么？", "command limit"),
        ("Warum habe ich so viele Zivilisten?", "civilian viele"),
        ("民間人がなぜ反乱を起こすの？", "civilian revolt"),
        ("为什么平民会叛乱？", "civilian revolt"),
    ],
)
def test_words_with_easily_confused_meanings(question, expected):
    assert to_english_game_terms(question) == expected


@pytest.mark.parametrize(
    "question",
    [
        "Soll ich Krieg führen?",
        "Kann ich Krieg erklären?",
        "Muss ich krieg anfangen?",
        "Wie gewinne ich Kriege?",
        "Tô em guerra",
        "Se for para a guerra",
    ],
)
def test_questions_about_war_are_not_mistaken_for_everyday_words(question):
    assert "war" in to_english_game_terms(question).split()


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("Quando for construir naves?", "ship"),
        ("Tô sem energia", "energy"),
        ("Tô perdendo ligas", "alloy"),
        ("Or, j'ai besoin d'énergie", "energy"),
    ],
)
def test_words_that_only_look_english_do_not_stop_the_translation(question, expected):
    assert expected in to_english_game_terms(question).split()


def _topic_rules(question: str, previous: str | None = None) -> str:
    return split_game_knowledge_prompt(
        "4.6.2", purpose="advisor", topics=question, previous_topics=previous
    )[1]


def test_a_follow_up_keeps_the_rules_of_the_question_before_it():
    for first, follow_up in (
        ("How do I found an ideology?", "how much does it cost?"),
        ("Wie gründe ich eine Ideologie?", "Was kostet das?"),
    ):
        assert "Founding an Ideology" not in _topic_rules(follow_up)
        assert "Founding an Ideology" in _topic_rules(follow_up, first)


@pytest.mark.parametrize(
    ("question", "term"),
    [
        ("Naval Capacityを増やすには？", "naval capacity"),
        ("如何提高Naval Capacity？", "naval capacity"),
        ("Was macht mein Archeschiff?", "arkship"),
        ("Wie ändere ich den Reichsfokus?", "focus"),
        ("Lohnt sich eine Weltraumzitadelle?", "citadel"),
    ],
)
def test_more_wordings_reach_their_english_term(question, term):
    assert term in to_english_game_terms(question).lower()


@pytest.mark.parametrize(
    "question", ["Was ist der beste Rat?", "Quel conseil me donnes-tu ?", "Mehr Unterhaltung?"]
)
def test_everyday_advice_and_entertainment_are_not_game_terms(question):
    terms = to_english_game_terms(question).lower().split()
    assert "council" not in terms
    assert "upkeep" not in terms


@pytest.mark.parametrize(
    ("question", "term"),
    [
        ("Est-ce que j'ai assez de main-d'œuvre ?", "workforce"),
        ("Comment construire une œcuménopole ?", "ecumenopolis"),
    ],
)
def test_french_ligatures_match_the_plain_spelling(question, term):
    plain = question.replace("œ", "oe")
    assert to_english_game_terms(question) == to_english_game_terms(plain)
    assert term in to_english_game_terms(question)


@pytest.mark.parametrize(
    ("question", "term"),
    [
        ("Wie soll ich handeln?", "trade"),
        ("Kann ich die Galaktische Halle verlagern?", "stockpile"),
        ("Pourquoi ça ne marche pas ?", "market"),
        ("敵に匹敵する艦種は？", "species"),
        ("主席是谁？", "seat"),
    ],
)
def test_more_everyday_words_are_not_game_terms(question, term):
    assert term not in to_english_game_terms(question).split()
