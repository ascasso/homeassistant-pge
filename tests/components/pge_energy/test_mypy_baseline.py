"""Logic of scripts/check_mypy_baseline.py. mypy itself runs in scripts/run_tests.sh and CI, not here."""

import subprocess
from collections import Counter
from pathlib import Path

import pytest

import scripts.check_mypy_baseline as baseline_script
from scripts.check_mypy_baseline import (
    PYPROJECT,
    ROOT,
    compare,
    config_without_baseline,
    load_baseline,
    module_for_path,
    parse_errors,
    render_baseline,
    run_mypy_without_baseline,
)

PYPROJECT_TEXT = """\
[tool.mypy]
strict = true
files = ["custom_components/pge_energy"]

[[tool.mypy.overrides]]
module = "voluptuous.*"
follow_imports = "skip"

# the baseline
[[tool.mypy.overrides]]
module = "custom_components.pge_energy.store"
disable_error_code = [
  "arg-type",  # 2
  "union-attr",  # 1
]

[[tool.mypy.overrides]]
module = "custom_components.pge_energy"
disable_error_code = [
  "assignment",  # 4
]
"""

OUTPUT = """\
custom_components/pge_energy/store.py:805: error: Item "None" of "Task | None" has no attribute "done"  [union-attr]
custom_components/pge_energy/store.py:806: note: something
custom_components/pge_energy/__init__.py:248: error: Incompatible types in assignment (a: "x", b: "y")  [assignment]
custom_components/pge_energy/store.py:900:12: error: Argument 4 to "f" has incompatible type  [arg-type]
"""


def test_module_for_path():
    assert module_for_path("custom_components/pge_energy/store.py") == "custom_components.pge_energy.store"
    assert module_for_path("custom_components/pge_energy/__init__.py") == "custom_components.pge_energy"


def test_parse_errors_counts_per_module_and_code_and_skips_notes():
    assert parse_errors(OUTPUT) == Counter(
        {
            ("custom_components.pge_energy.store", "union-attr"): 1,
            ("custom_components.pge_energy.store", "arg-type"): 1,
            ("custom_components.pge_energy", "assignment"): 1,
        }
    )


def test_parse_errors_rejects_an_error_without_a_code():
    with pytest.raises(ValueError):
        parse_errors("custom_components/pge_energy/store.py:1: error: invalid syntax\n")


def test_load_baseline_reads_counts_and_ignores_other_overrides():
    assert load_baseline(PYPROJECT_TEXT) == {
        "custom_components.pge_energy.store": {"arg-type": 2, "union-attr": 1},
        "custom_components.pge_energy": {"assignment": 4},
    }


def test_load_baseline_requires_a_count_comment_per_code():
    text = PYPROJECT_TEXT.replace('"union-attr",  # 1', '"union-attr",')
    with pytest.raises(ValueError, match="trailing comment"):
        load_baseline(text)


def test_compare_accepts_the_exact_baseline():
    baseline = {"m.a": {"arg-type": 2}}
    assert compare(baseline, Counter({("m.a", "arg-type"): 2})) == []


def test_compare_reports_new_grown_shrunk_and_clean():
    baseline = {"m.a": {"arg-type": 2, "union-attr": 1, "assignment": 3}}
    found = Counter(
        {
            ("m.a", "arg-type"): 3,  # grew
            ("m.a", "assignment"): 1,  # shrank
            ("m.b", "operator"): 1,  # new module
            ("m.a", "call-overload"): 1,  # new code in a baseline module
        }
    )
    problems = compare(baseline, found)
    assert len(problems) == 5
    joined = "\n".join(problems)
    assert "m.b: 1 new [operator]" in joined
    assert "m.a: 1 new [call-overload]" in joined
    assert "m.a: [arg-type] has 3 errors, the baseline allows 2" in joined
    assert "m.a: [assignment] has 1 errors, the baseline says 3" in joined
    assert "m.a: [union-attr] is clean now" in joined


def test_render_baseline_round_trips_through_load_baseline():
    found = Counter(
        {("custom_components.pge_energy.store", "arg-type"): 2, ("custom_components.pge_energy", "assignment"): 4}
    )
    text = "[tool.mypy]\nstrict = true\n\n" + render_baseline(found)
    assert load_baseline(text) == {
        "custom_components.pge_energy.store": {"arg-type": 2},
        "custom_components.pge_energy": {"assignment": 4},
    }


def test_config_without_baseline_keeps_only_the_other_overrides():
    config = config_without_baseline(PYPROJECT_TEXT)
    assert "strict = true" in config
    assert 'files = ["custom_components/pge_energy"]' in config
    assert 'module = "voluptuous.*"' in config
    assert 'follow_imports = "skip"' in config
    assert "disable_error_code" not in config
    assert "pge_energy.store" not in config


def test_real_baseline_names_existing_modules_and_has_counts():
    baseline = load_baseline(PYPROJECT.read_text())
    for module, codes in baseline.items():
        path = Path(ROOT, *module.split("."))
        assert path.with_suffix(".py").is_file() or (path / "__init__.py").is_file(), module
        assert all(count > 0 for count in codes.values()), module


def _completed(returncode: int, stdout: str, stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def test_run_fails_when_mypy_is_not_installed(monkeypatch):
    # `python -m mypy` without mypy exits 1, the same code as "errors found";
    # read as no errors, every baseline entry looked clean.
    monkeypatch.setattr(
        baseline_script.subprocess,
        "run",
        lambda *a, **k: _completed(1, "", "/usr/bin/python: No module named mypy\n"),
    )
    with pytest.raises(RuntimeError, match="No module named mypy"):
        run_mypy_without_baseline(PYPROJECT_TEXT)


def test_run_returns_output_when_mypy_reports_errors(monkeypatch):
    monkeypatch.setattr(baseline_script.subprocess, "run", lambda *a, **k: _completed(1, OUTPUT))
    assert run_mypy_without_baseline(PYPROJECT_TEXT) == OUTPUT
