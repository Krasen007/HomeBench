"""History: group run navigation and controls with the result score."""

from pathlib import Path


ROOT = Path(__file__).parents[1]
HTML = (ROOT / "static" / "index.html").read_text(encoding="utf-8")


def test_note_and_answer_actions_are_in_the_score_section():
    renderer = HTML.split("function renderDetailRun(r, index) {", 1)[1].split(
        "function buildPages(model)", 1
    )[0]
    score_section = renderer.split("const scoreSection =", 1)[1].split(
        "const itemPrompts =", 1
    )[0]

    assert "scoreSection.append(noteEl)" in score_section
    assert "el('span', 'Generated answer', 'section-title')" in renderer
    assert "d.append(outDiv, answerBar, scoreSection);" in renderer


def test_page_navigation_follows_result_score_and_note():
    show_detail = HTML.split("function showDetail(model, task)", 1)[1].split(
        "async function loadResults()", 1
    )[0]

    assert (
        "d.replaceChildren(header, el('label', 'Prompt'), promptDiv, "
        "runsContainer, pager);"
    ) in show_detail


def test_history_maps_the_result_control_layout_request():
    history = (ROOT / "History.md").read_text(encoding="utf-8")

    assert "Keep the score below the answer" in history
    assert "tests/test_history_105_detail_result_controls.py" in history
