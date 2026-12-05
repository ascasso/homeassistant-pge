"""Release refuses to run when manifest.json and const.py disagree."""

from __future__ import annotations

import json
import re
from pathlib import Path

from custom_components.pge_energy.const import VERSION

ROOT = Path(__file__).resolve().parents[3]
COMPONENT = ROOT / "custom_components" / "pge_energy"
FRONTEND_MODULES = (
    COMPONENT / "frontend" / "pge-panel.js",
    COMPONENT / "frontend" / "chart-gallery.js",
    COMPONENT / "frontend" / "chart-series.js",
    COMPONENT / "frontend" / "charts.js",
)


def test_manifest_version_matches_const() -> None:
    manifest = json.loads((COMPONENT / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["version"] == VERSION


def test_frontend_cache_query_matches_const() -> None:
    """panel.py loads pge-panel.js?v=VERSION, so imported modules must use the same query."""
    found = False
    for path in FRONTEND_MODULES:
        versions = re.findall(r"\?v=([0-9]+\.[0-9]+\.[0-9]+)", path.read_text(encoding="utf-8"))
        assert versions, path.name
        assert set(versions) == {VERSION}
        found = True
    assert found


def test_manifest_keys_follow_hassfest_order_and_shape() -> None:
    """hassfest sorts domain, name, then the rest; categories and connectivity must be valid (fork issue 152)."""
    manifest = json.loads((COMPONENT / "manifest.json").read_text(encoding="utf-8"))
    keys = list(manifest)
    assert keys[:2] == ["domain", "name"]
    assert keys[2:] == sorted(keys[2:])

    categories = manifest["categories"]
    assert 1 <= len(categories) <= 3
    assert len(set(categories)) == len(categories)
    # A category may not sit next to its own subcategory (energy and energy.meters_monitoring).
    assert not any(a.startswith(f"{b}.") for a in categories for b in categories)

    connectivity = manifest["connectivity"]
    assert isinstance(connectivity, list)
    assert connectivity
    assert len(set(connectivity)) == len(connectivity)
