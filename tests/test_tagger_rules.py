"""Rules-only tagger backend (experimental, CYMATIX_TAGGER_IMPL=rules).

The rules backend stands in for the spaCy pipeline behind the same
duck-typed doc contract that CpuTagger's extractors read: ``doc.ents``
(``text``, ``label_``, ``start``, ``end``), ``doc.sents`` (``text``,
``start``, ``end``) and ``doc.noun_chunks`` (``text``, ``root.text``).
"""
from __future__ import annotations

import pytest

from cymatix_context.tagger_rules import RuleNlp


@pytest.fixture()
def nlp():
    return RuleNlp()


def test_sentences_split_on_terminal_punctuation_and_paragraphs(nlp):
    doc = nlp("Kenneth Lay met the board. The vote failed!\n\nNext item: budget review")
    sents = [s.text for s in doc.sents]
    assert sents == ["Kenneth Lay met the board.", "The vote failed!", "Next item: budget review"]


def test_abbreviations_do_not_split(nlp):
    doc = nlp("Mr. Skilling called Dr. Smith at 5 p.m. today. Then he left.")
    assert [s.text for s in doc.sents] == ["Mr. Skilling called Dr. Smith at 5 p.m. today.", "Then he left."]


def test_entities_are_capitalised_runs_not_sentence_initial_words(nlp):
    doc = nlp("Please send the Enron Broadband Services report to Jeff Skilling. Thanks.")
    ents = [e.text for e in doc.ents]
    assert "Enron Broadband Services" in ents
    assert "Jeff Skilling" in ents
    assert "Please" not in ents
    assert "Thanks" not in ents


def test_sentence_initial_word_kept_when_capitalised_elsewhere(nlp):
    doc = nlp("Enron filed today. Analysts said Enron would recover.")
    assert [e.text for e in doc.ents].count("Enron") == 2


def test_acronyms_and_connectors(nlp):
    doc = nlp("The filing went to the SEC and the Bank of America desk.")
    ents = [e.text for e in doc.ents]
    assert "SEC" in ents
    assert "Bank of America" in ents


def test_stoplisted_calendar_words_are_not_entities(nlp):
    doc = nlp("We meet on Monday in January with Sara.")
    ents = [e.text for e in doc.ents]
    assert "Monday" not in ents and "January" not in ents
    assert "Sara" in ents


def test_entity_offsets_fall_inside_their_sentence(nlp):
    doc = nlp("First line here. Then Jeff Skilling spoke to Ken Lay about it.")
    second = list(doc.sents)[1]
    inside = [e.text for e in doc.ents if e.start >= second.start and e.end <= second.end]
    assert inside == ["Jeff Skilling", "Ken Lay"]


def test_noun_chunks_break_on_function_words_and_keep_root(nlp):
    doc = nlp("The quarterly gas trading report shows a large loss in the western region.")
    chunks = {c.text: c.root.text for c in doc.noun_chunks}
    assert chunks.get("The quarterly gas trading report") == "report"
    assert chunks.get("a large loss") == "loss"
    assert chunks.get("the western region") == "region"


def test_project_vocabulary_patterns_are_entities(nlp):
    doc = nlp("we tuned fts5 and SPLADE for this run")
    ents = {e.text for e in doc.ents}
    assert "fts5" in ents and "SPLADE" in ents


def test_empty_text(nlp):
    doc = nlp("")
    assert list(doc.sents) == [] and list(doc.ents) == [] and list(doc.noun_chunks) == []


def test_env_switch_selects_rules_backend(monkeypatch):
    from cymatix_context import tagger as tg

    monkeypatch.setenv("CYMATIX_TAGGER_IMPL", "rules")
    monkeypatch.setattr(tg, "_nlp", None)
    assert isinstance(tg._get_nlp(), RuleNlp)
    monkeypatch.setattr(tg, "_nlp", None)


def test_unknown_impl_is_rejected(monkeypatch):
    from cymatix_context import tagger as tg

    monkeypatch.setenv("CYMATIX_TAGGER_IMPL", "bogus")
    monkeypatch.setattr(tg, "_nlp", None)
    with pytest.raises(ValueError):
        tg._get_nlp()
    monkeypatch.setattr(tg, "_nlp", None)


def test_cpu_tagger_pack_runs_on_rules_backend(monkeypatch):
    from cymatix_context import tagger as tg

    monkeypatch.setenv("CYMATIX_TAGGER_IMPL", "rules")
    monkeypatch.setattr(tg, "_nlp", None)
    gene = tg.CpuTagger().pack(
        "Jeff Skilling sent the quarterly trading report to Ken Lay. The redis cache failed at 5 pm.",
        source_id="mail/skilling/report_q3.txt",
    )
    assert "Jeff Skilling" in gene.promoter.entities
    assert "redis" in gene.promoter.domains or "cache" in gene.promoter.domains
    assert gene.codons and gene.complement
    monkeypatch.setattr(tg, "_nlp", None)
