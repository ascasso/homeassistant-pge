import re
from copy import deepcopy
from pathlib import Path

import pytest
import yaml

from scripts.bump_integration_version import bump_integration_version
from scripts.check_release_ci import (
    RELEASE_BRANCH,
    REQUIRED,
    next_patch,
    plan_release,
    release_ci_status,
    validate_release_ci,
)

SHA = "a" * 40
REPO = Path(__file__).resolve().parents[3]
RELEASE_WORKFLOW = ".github/workflows/release.yml"
_USES_LINE = re.compile(r"""^\s*(?:-\s+)?uses:\s*["']?(?P<ref>[^\s"'#]+)["']?\s*(?:#\s*(?P<note>\S.*))?$""")
_PINNED_ACTION = re.compile(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}")


def _triggers(path: str) -> dict:
    """The ``on:`` block of a workflow. YAML 1.1 reads the bare key ``on`` as True."""
    doc = yaml.safe_load((REPO / path).read_text())
    return doc["on"] if "on" in doc else doc[True]


def green_pages():
    return [
        {
            "workflow_runs": [
                {
                    "id": index,
                    "path": path,
                    "head_sha": SHA,
                    "event": "push",
                    "head_branch": RELEASE_BRANCH,
                    "status": "completed",
                    "conclusion": "success",
                }
                for index, path in enumerate(REQUIRED, 1)
            ]
        }
    ]


def test_all_required_runs_pass():
    validate_release_ci(green_pages(), SHA)


@pytest.mark.parametrize(
    "field,value",
    [
        ("head_sha", "b" * 40),
        ("event", "pull_request"),
        ("head_branch", "pr-59"),
        ("head_branch", "main"),
        ("head_branch", "develop"),
        ("status", "in_progress"),
        ("conclusion", "failure"),
        ("conclusion", "skipped"),
        ("conclusion", "cancelled"),
    ],
)
def test_non_success_evidence_fails_closed(field, value):
    pages = green_pages()
    pages[0]["workflow_runs"][0][field] = value
    with pytest.raises(ValueError):
        validate_release_ci(pages, SHA)


def test_missing_workflow_fails_closed():
    pages = green_pages()
    pages[0]["workflow_runs"].pop()
    with pytest.raises(ValueError):
        validate_release_ci(pages, SHA)


def test_newer_failure_beats_old_success_across_pages():
    pages = green_pages()
    newer = deepcopy(pages[0]["workflow_runs"][0])
    newer.update(id=100, conclusion="failure")
    pages.append({"workflow_runs": [newer]})
    with pytest.raises(ValueError):
        validate_release_ci(pages, SHA)


def test_newer_success_supersedes_old_failure():
    pages = green_pages()
    old = deepcopy(pages[0]["workflow_runs"][0])
    old.update(id=0, conclusion="failure")
    pages.append({"workflow_runs": [old]})
    validate_release_ci(pages, SHA)


def test_in_progress_run_waits():
    pages = green_pages()
    pages[0]["workflow_runs"][0]["status"] = "in_progress"
    assert release_ci_status(pages, SHA) == "wait"


def test_plan_publishes_skips_or_bumps():
    head = SHA
    assert plan_release("0.12.10", head, None) == "publish"
    assert plan_release("0.12.10", head, head) == "skip"
    assert plan_release("0.12.9", head, "b" * 40) == "bump"
    assert next_patch("0.12.9") == "0.12.10"


def test_bump_moves_version_and_cache_key(tmp_path):
    package = tmp_path / "custom_components" / "pge_energy"
    frontend = package / "frontend"
    frontend.mkdir(parents=True)
    (package / "const.py").write_text('VERSION = "0.12.9"\n')
    (package / "manifest.json").write_text('{\n  "version": "0.12.9"\n}\n')
    (tmp_path / "README.md").write_text("e.g. `0.12.9`\n")
    (frontend / "panel.js").write_text('import "./data.js?v=0.12.9";\n')
    bump_integration_version(tmp_path, "0.12.9", "0.12.10")
    assert 'VERSION = "0.12.10"' in (package / "const.py").read_text()
    assert '"version": "0.12.10"' in (package / "manifest.json").read_text()
    assert "`0.12.10`" in (tmp_path / "README.md").read_text()
    assert "?v=0.12.10" in (frontend / "panel.js").read_text()


def test_release_workflow_runs_only_for_the_release_branch():
    assert _triggers(RELEASE_WORKFLOW) == {"push": {"branches": [RELEASE_BRANCH]}}
    text = (REPO / RELEASE_WORKFLOW).read_text()
    assert f"-f event=push -f branch={RELEASE_BRANCH} " in text
    assert f"git fetch origin {RELEASE_BRANCH} --no-tags" in text
    assert f'git merge-base --is-ancestor "$RELEASE_SHA" origin/{RELEASE_BRANCH}' in text
    assert f'git push origin "HEAD:{RELEASE_BRANCH}"' in text
    # main and dev track upstream in this fork and must never publish.
    assert "main" not in text


@pytest.mark.parametrize("path", REQUIRED)
def test_required_workflows_run_for_a_release_branch_push(path):
    """The release waits for these runs, so they must start for a release-branch push."""
    assert RELEASE_BRANCH in _triggers(path)["push"]["branches"]


def test_workflow_actions_are_pinned_to_a_commit():
    """A branch or tag reference can change under the job (fork issue 11).

    Every action is named by a full commit SHA, with the version in a trailing
    comment so a reader can tell what the SHA is.
    """
    seen = 0
    total = 0
    problems = []
    for path in sorted((REPO / ".github" / "workflows").glob("*.y*ml")):
        for number, line in enumerate(path.read_text().splitlines(), start=1):
            total += "uses:" in line
            match = _USES_LINE.match(line)
            if match is None:
                continue
            seen += 1
            ref = match["ref"]
            if ref.startswith("./"):
                continue
            if not _PINNED_ACTION.fullmatch(ref):
                problems.append(f"{path.name}:{number} {ref} is not a full commit SHA")
            elif not match["note"]:
                problems.append(f"{path.name}:{number} {ref} has no version comment")
    assert seen, "no action reference found; the workflow files moved"
    assert seen == total, "a uses: line has a shape this check does not read"
    assert not problems, problems


def test_ci_runs_the_static_checks_with_a_read_only_token():
    """The type checks of fork issue 49 are wired into CI and into the local suite."""
    ci = yaml.safe_load((REPO / ".github/workflows/ci.yml").read_text())
    assert ci["permissions"] == {"contents": "read"}
    steps = [step.get("run", "") for step in ci["jobs"]["frontend-types"]["steps"]]
    assert "node scripts/check_frontend_types.mjs" in steps
    assert ci["jobs"]["frontend-types"]["permissions"] == {"contents": "read"}
    local = (REPO / "scripts/run_tests.sh").read_text()
    assert '"$PY" -m mypy\n' in local
    assert '"$PY" scripts/check_mypy_baseline.py\n' in local
    # The compiler comes from npm, so the offline local suite must not run it.
    assert "check_frontend_types" not in local
    requirements = (REPO / "requirements_test.txt").read_text().splitlines()
    assert any(re.fullmatch(r"mypy==\d+\.\d+\.\d+", line) for line in requirements)
