"""Brand images meet hassfest's size rules (fork issue 158)."""

import struct
from pathlib import Path

import pytest

BRAND = Path(__file__).resolve().parents[3] / "custom_components" / "pge_energy" / "brand"
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _size(name: str) -> tuple[int, int]:
    """Width and height from the PNG header (IHDR is always the first chunk)."""
    data = (BRAND / name).read_bytes()[:24]
    assert data[:8] == PNG_SIGNATURE, f"{name} is not a PNG"
    assert data[12:16] == b"IHDR"
    width, height = struct.unpack(">II", data[16:24])
    return width, height


@pytest.mark.parametrize(("name", "side"), [("icon.png", 256), ("icon@2x.png", 512)])
def test_icon_is_square_at_its_size(name: str, side: int) -> None:
    assert _size(name) == (side, side)


@pytest.mark.parametrize(("name", "low", "high"), [("logo.png", 128, 256), ("logo@2x.png", 256, 512)])
def test_logo_shortest_side_is_in_range(name: str, low: int, high: int) -> None:
    assert low <= min(_size(name)) <= high
