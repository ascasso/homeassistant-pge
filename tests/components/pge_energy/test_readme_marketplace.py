"""The README keeps its install steps out of the Marketplace page (fork issue 153)."""

import re
from pathlib import Path

README = Path(__file__).resolve().parents[3] / "README.md"
START = "<!-- ha-marketplace:exclude-start -->"
END = "<!-- ha-marketplace:exclude-end -->"


def _scan() -> tuple[list[tuple[int, int]], dict[str, int]]:
    """Return the marked line ranges and the line of each `## ` heading.

    A marker inside a fenced code block is plain text, as in the Marketplace.
    """
    sections: list[tuple[int, int]] = []
    headings: dict[str, int] = {}
    start: int | None = None
    fenced = False
    for number, line in enumerate(README.read_text(encoding="utf-8").splitlines()):
        if re.match(r"\s*(```|~~~)", line):
            fenced = not fenced
        elif fenced:
            continue
        elif line.strip() == START:
            assert start is None, f"line {number + 1}: start marker before an end marker"
            start = number
        elif line.strip() == END:
            assert start is not None, f"line {number + 1}: end marker with no start marker"
            sections.append((start, number))
            start = None
        elif line.startswith("## "):
            headings[line] = number
    assert start is None, "a start marker with no end marker hides the rest of the README"
    return sections, headings


def _inside(line: int, sections: list[tuple[int, int]]) -> bool:
    return any(start < line < end for start, end in sections)


def test_markers_are_paired():
    sections, _ = _scan()
    assert sections


def test_installation_is_left_out_of_the_marketplace_page():
    sections, headings = _scan()
    assert _inside(headings["## Installation"], sections)


def test_setup_and_removal_stay_on_the_marketplace_page():
    sections, headings = _scan()
    for heading in ("## Setup", "## Removal"):
        assert not _inside(headings[heading], sections)
