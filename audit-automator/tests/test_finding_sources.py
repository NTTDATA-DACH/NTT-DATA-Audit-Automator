"""Tests for the subchapter numbers and short titles findings are named by."""
from src.audit.finding_sources import feststellung_reference, section_number, short_title


def test_section_numbers_follow_the_template():
    assert section_number("Chapter-1", ("informationsverbund",)) == "1.4"
    assert section_number("Chapter-3", ("aktualitaetDerReferenzdokumente",)) == "3.1"
    assert section_number("Chapter-3", ("bereinigterNetzplan",)) == "3.3.2"
    assert section_number("Chapter-3", ("stichprobenDokuSchutzbedarf",)) == "3.4.7"
    assert section_number("Chapter-3", ("detailsZumItGrundschutzCheck",)) == "3.6.1"
    assert section_number("Chapter-3", ("risikoanalyseA5",)) == "3.7"
    assert section_number("Chapter-5", ("risikoanalyseA5", "zusammenfassungDerRisikoanalyse")) == "5.6.1"


def test_unknown_or_missing_section_falls_back_to_the_chapter():
    assert section_number("Chapter-3", ()) == "3"
    assert section_number("Chapter-3", ("unbekannt",)) == "3"
    assert section_number("Chapter-7", ()) == "7"


def test_short_title_prefers_the_given_one_and_otherwise_uses_the_first_sentence():
    assert short_title({"short_title": "  Netzplan  veraltet ", "description": "Lang. Text."}) == "Netzplan veraltet"
    assert short_title({"description": "Der Netzplan ist veraltet, z. B. fehlt NET-07. Weitere Belege."}) == (
        "Der Netzplan ist veraltet, z. B. fehlt NET-07."
    )


def test_a_long_first_sentence_is_cut_at_a_word():
    title = short_title({"description": "Wort " * 60})
    assert title.endswith(" …") and len(title) <= 102
    assert "Wor …" not in title


def test_feststellung_reference():
    assert feststellung_reference("AG-3", {"short_title": "Netzplan veraltet"}) == "[AG-3] Netzplan veraltet"
