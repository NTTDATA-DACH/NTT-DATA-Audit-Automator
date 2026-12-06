"""Regression checks for print_report.html and report_editor.html data-structure support."""
import re
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]


def test_print_report_supports_dates_562_abweichungen_552_toc_and_pre_line():
    html = (REPO_ROOT / "print_report.html").read_text(encoding="utf-8")
    assert "</h2>;" not in html
    assert "item.answerType === 'date'" in html
    assert "['Abweichungen/Empfehlungen', pruefung.abweichungen]" in html
    assert "item.type === 'prose' || item.type === 'finding'" in html
    assert "Array.isArray(currentObject)" in html
    assert "pruefung.subchapterNumber" in html
    assert "whiteSpace = 'pre-line'" in html


def test_report_editor_syncs_finding_references_and_records_exact_subchapters():
    html = (REPO_ROOT / "report_editor.html").read_text(encoding="utf-8")
    assert "syncFindingReferencesMetadata" in html
    assert "removeDeletedFindingReference" in html
    assert "subchapter: pruefung.subchapterNumber || '5.5.2'" in html
    assert "subchapter: '5.6.2'" in html
    # Both HTML files contain a balanced <script> block.
    for filename in ("print_report.html", "report_editor.html"):
        text = (REPO_ROOT / filename).read_text(encoding="utf-8")
        assert len(re.findall(r"<script>", text)) == len(re.findall(r"</script>", text)) == 1
