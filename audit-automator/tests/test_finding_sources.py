"""Tests for subchapter provenance and Chapter-3 summary scopes."""
from src.audit.finding_sources import CHAPTER_3_SUMMARY_SCOPES, section_number, source_key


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
    assert source_key(("risikoanalyseA5", "zusammenfassungDerRisikoanalyse")) == "risikoanalyseA5.zusammenfassungDerRisikoanalyse"


def test_every_chapter_3_summary_has_disjoint_subtree_and_full_3_9_coverage():
    sub_scopes = [
        CHAPTER_3_SUMMARY_SCOPES[k]
        for k in (
            "ergebnisDerStrukturanalyse",
            "ergebnisDerSchutzbedarfsfeststellung",
            "ergebnisDerModellierung",
            "ergebnisItGrundschutzCheck",
            "risikoanalyse",
            "realisierungsplan",
        )
    ]
    flat = [s for group in sub_scopes for s in group]
    assert len(flat) == len(set(flat))
    assert set(flat).issubset(set(CHAPTER_3_SUMMARY_SCOPES["ergebnisDerDokumentenpruefung"]))
