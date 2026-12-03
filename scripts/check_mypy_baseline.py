"""Run mypy without the baseline and compare the errors with the baseline in pyproject.toml.

The baseline is a list of ``[[tool.mypy.overrides]]`` blocks that carry ``disable_error_code``. Each listed
code has the number of errors it hides as a trailing comment::

    [[tool.mypy.overrides]]
    module = "custom_components.pge_energy.store"
    disable_error_code = [
      "union-attr",  # 2
    ]

A plain ``python -m mypy`` already fails on an error that the baseline does not hide. This script adds the other
direction, so the baseline can only shrink: it fails when a listed code produces fewer errors than the comment
says (lower or delete the entry), and when it produces more (fix the new error, do not raise the number).

Usage: ``python scripts/check_mypy_baseline.py [--emit]``. ``--emit`` prints the blocks for the current state of
the code, to paste into pyproject.toml after fixing errors.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import tomllib
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PYPROJECT = ROOT / "pyproject.toml"
PACKAGE_DIR = "custom_components/pge_energy"
_ERROR = re.compile(r"^(?P<path>[^:\n]+):(?P<line>\d+):(?:\d+:)? error: .*\s\[(?P<code>[a-z0-9-]+)\]$")
_MODULE_LINE = re.compile(r'^\s*module\s*=\s*"(?P<module>[^"]+)"\s*$')
_COUNT_LINE = re.compile(r'^\s*"(?P<code>[a-z0-9-]+)",?\s*#\s*(?P<count>\d+)\s*$')

Baseline = dict[str, dict[str, int]]


def module_for_path(path: str) -> str:
    """``custom_components/pge_energy/store.py`` -> ``custom_components.pge_energy.store``."""
    parts = Path(path).with_suffix("").parts
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def parse_errors(output: str) -> Counter[tuple[str, str]]:
    """Count mypy ``error:`` lines per (module, error code). A line without a code is a hard failure."""
    found: Counter[tuple[str, str]] = Counter()
    for line in output.splitlines():
        if " error: " not in line:
            continue
        match = _ERROR.match(line)
        if match is None:
            raise ValueError(f"mypy error line without an error code: {line}")
        found[(module_for_path(match["path"]), match["code"])] += 1
    return found


def _is_baseline_override(override: dict) -> bool:
    return "disable_error_code" in override


def load_baseline(text: str) -> Baseline:
    """Read the baseline overrides and their comment counts from the text of pyproject.toml."""
    data = tomllib.loads(text)
    declared: Baseline = {}
    for override in data["tool"]["mypy"].get("overrides", []):
        if not _is_baseline_override(override):
            continue
        module = override["module"]
        if not isinstance(module, str):
            raise ValueError(f"a baseline override names one module, got {module!r}")
        if module in declared:
            raise ValueError(f"{module} has two baseline overrides")
        declared[module] = dict.fromkeys(override["disable_error_code"], 0)

    commented: Baseline = {}
    current = None
    for line in text.splitlines():
        module_match = _MODULE_LINE.match(line)
        if module_match:
            current = module_match["module"]
            continue
        count_match = _COUNT_LINE.match(line)
        if count_match and current in declared:
            commented.setdefault(current, {})[count_match["code"]] = int(count_match["count"])
    for module, codes in declared.items():
        if set(codes) != set(commented.get(module, {})):
            raise ValueError(
                f'{module}: every disable_error_code entry needs a trailing comment with its count, as `"code",  # 3`'
            )
    return commented


def compare(baseline: Baseline, found: Counter[tuple[str, str]]) -> list[str]:
    """Return one message per difference between the baseline and the errors found without it."""
    problems = []
    listed = {(module, code) for module, codes in baseline.items() for code in codes}
    for (module, code), count in sorted(found.items()):
        if (module, code) not in listed:
            problems.append(f"{module}: {count} new [{code}] error(s) not in the baseline; fix them")
    for module, codes in sorted(baseline.items()):
        for code, expected in sorted(codes.items()):
            actual = found.get((module, code), 0)
            if actual == 0:
                problems.append(f'{module}: [{code}] is clean now; delete the "{code}" line (and the block if empty)')
            elif actual > expected:
                problems.append(
                    f"{module}: [{code}] has {actual} errors, the baseline allows {expected}; fix the new ones"
                )
            elif actual < expected:
                problems.append(
                    f"{module}: [{code}] has {actual} errors, the baseline says {expected}; lower the number"
                )
    return problems


def render_baseline(found: Counter[tuple[str, str]]) -> str:
    """The override blocks for the errors found, sorted by module."""
    by_module: dict[str, dict[str, int]] = {}
    for (module, code), count in found.items():
        by_module.setdefault(module, {})[code] = count
    blocks = []
    for module in sorted(by_module):
        lines = ["[[tool.mypy.overrides]]", f'module = "{module}"', "disable_error_code = ["]
        lines += [f'  "{code}",  # {count}' for code, count in sorted(by_module[module].items())]
        lines.append("]")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) + "\n" if blocks else ""


def _toml_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (str, list)):
        return json.dumps(value)  # JSON strings and arrays of strings are valid TOML
    raise ValueError(f"unsupported mypy option value {value!r}")


def config_without_baseline(text: str) -> str:
    """The mypy configuration of pyproject.toml with the baseline overrides removed, as TOML."""
    mypy = tomllib.loads(text)["tool"]["mypy"]
    lines = ["[tool.mypy]"]
    lines += [f"{key} = {_toml_value(value)}" for key, value in mypy.items() if key != "overrides"]
    for override in mypy.get("overrides", []):
        if _is_baseline_override(override):
            continue
        lines += ["", "[[tool.mypy.overrides]]"] + [f"{key} = {_toml_value(value)}" for key, value in override.items()]
    return "\n".join(lines) + "\n"


def run_mypy_without_baseline(text: str) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        config = Path(tmp) / "mypy-no-baseline.toml"
        config.write_text(config_without_baseline(text))
        result = subprocess.run(  # noqa: S603
            [
                sys.executable,
                "-m",
                "mypy",
                "--config-file",
                str(config),
                "--cache-dir",
                str(ROOT / ".mypy_cache" / "no-baseline"),
                "--no-error-summary",
                "--no-pretty",
                "--show-error-codes",
                PACKAGE_DIR,
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
    # Exit 1 means mypy found errors, but `python -m mypy` also exits 1 when
    # mypy is not installed; without this check every entry read as clean.
    if result.returncode not in (0, 1) or (result.returncode == 1 and not parse_errors(result.stdout)):
        raise RuntimeError(f"mypy failed with exit code {result.returncode}:\n{result.stdout}{result.stderr}")
    return result.stdout


def main(argv: list[str]) -> int:
    text = PYPROJECT.read_text()
    found = parse_errors(run_mypy_without_baseline(text))
    if "--emit" in argv:
        sys.stdout.write(render_baseline(found))
        return 0
    problems = compare(load_baseline(text), found)
    for problem in problems:
        print(problem, file=sys.stderr)
    if problems:
        print(
            "mypy baseline out of date. `python scripts/check_mypy_baseline.py --emit` prints the current blocks.",
            file=sys.stderr,
        )
        return 1
    print(f"mypy baseline matches: {sum(found.values())} known errors in {len({m for m, _ in found})} modules")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
