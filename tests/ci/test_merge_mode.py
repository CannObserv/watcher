"""Work reaches ``main`` by merge-commit PR, and the automated pushers know it (#445, #500).

``.skills/merge_mode`` set to ``pr`` switches ``shipping-work``, the daily
skills refresh and the weekly ``context-cadence`` workflow from a direct push
to a pull request. The ruleset on ``main`` (no bypass) refuses every direct
push, so a knob that drifted back to ``direct``, or a cadence workflow rendered
for ``direct``, fails at its next run rather than here.

The parses of the tracked files run everywhere. The vendored readers ship in
the submodule, which CI's checkout does not initialise: off the host that is a
skip, on it a failure, as ``tests/deploy/test_patching_knob.py`` does.
"""

import re
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
KNOB = REPO_ROOT / ".skills" / "merge_mode"
CADENCE = REPO_ROOT / ".github" / "workflows" / "context-cadence.yml"
MERGE_MODE_SH = REPO_ROOT / "skills" / "shipping-work" / "scripts" / "merge-mode.sh"
INSTALL_CADENCE_SH = REPO_ROOT / "skills" / "curating-context" / "scripts" / "install-cadence.sh"
INSTALLED_UNIT = Path("/etc/systemd/system/watcher.service")
DEPENDENCIES_MD = REPO_ROOT / "docs" / "DEPENDENCIES.md"
SQUASH_MERGE = re.compile(r"gh pr merge\b[^\n]*--squash\b")
EXPRESSION = re.compile(r"\$\{\{\s*(.*?)\s*\}\}")


def _vendored(script: Path) -> Path:
    if not script.is_file():
        if INSTALLED_UNIT.exists():
            pytest.fail(f"{script} missing on the host: git submodule update --init")
        pytest.skip("skills submodule not initialised")
    return script


def test_the_knob_says_pr() -> None:
    """One word, no comments: the readers' grammar allows more, this repo needs none."""
    assert KNOB.read_text().split() == ["pr"]


def test_the_cadence_is_rendered_for_pr() -> None:
    """The ``pr`` render: a PR from ``context/weekly-measurement``, never a push to ``main``."""
    text = CADENCE.read_text()
    workflow = yaml.safe_load(text)
    assert workflow["permissions"] == {"contents": "write", "pull-requests": "write"}
    measure = workflow["jobs"]["measure"]
    assert "permissions" not in measure, "a job-level block would replace the workflow's"
    assert "Read the merge mode" in [step.get("name") for step in measure["steps"]]
    assert "PR_BRANCH=context/weekly-measurement" in text


def test_the_cadence_starts_its_own_pr_checks() -> None:
    """``start-checks`` approves the CI GitHub holds on the weekly PR (#539).

    Its token may approve, dispatch and cancel any run here, so what this pins is
    the isolation: that one permission, no checkout, no action, no secret.
    Without ``!cancelled()``, a ``measure`` that fails late skips the job and
    leaves the PR's CI held (#549).
    """
    workflow = yaml.safe_load(CADENCE.read_text())
    assert set(workflow["jobs"]) == {"measure", "start-checks"}
    assert "env" not in workflow, "a workflow-level env would reach start-checks"
    assert workflow["jobs"]["measure"]["outputs"] == {
        "pushed": "${{ steps.commit.outputs.pushed }}"
    }
    job = workflow["jobs"]["start-checks"]
    assert job["permissions"] == {"actions": "write"}
    assert job["needs"] == "measure"
    assert job["if"] == "${{ !cancelled() && needs.measure.outputs.pushed != '' }}"
    assert [step["uses"] for step in job["steps"] if "uses" in step] == []
    assert set(EXPRESSION.findall(yaml.safe_dump(job, width=10_000))) == {
        "github.token",
        "!cancelled() && needs.measure.outputs.pushed != ''",
        "needs.measure.outputs.pushed",
    }


def test_the_cadence_approves_only_its_own_push() -> None:
    """The repo is public: a run held on a fork's PR is never this job's to approve."""
    (step,) = yaml.safe_load(CADENCE.read_text())["jobs"]["start-checks"]["steps"]
    assert step["env"]["PUSHED"] == "${{ needs.measure.outputs.pushed }}"
    (listing,) = re.findall(r"HELD=\$\(gh api .*?\) \|\| \{", step["run"], re.DOTALL)
    assert "head_sha=$PUSHED&" in listing
    assert r"select(.head_repository.full_name == \"$GITHUB_REPOSITORY\")" in listing
    assert re.findall(r"for ID in (.*?);", step["run"]) == ["$HELD"]


def test_the_vendored_reader_prints_pr() -> None:
    """``shipping-work``'s own reader, run in this repo whatever pytest's cwd."""
    out = subprocess.run(
        ["bash", str(_vendored(MERGE_MODE_SH))],
        capture_output=True,
        text=True,
        check=True,
        cwd=REPO_ROOT,
    )
    assert out.stdout.strip() == "pr"


def test_the_cadence_install_checks_clean() -> None:
    """Upstream's own check: exit 0 means every guarantee holds, a ``pr`` knob included."""
    out = subprocess.run(
        ["bash", str(_vendored(INSTALL_CADENCE_SH)), "--check"],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
    )
    assert out.returncode == 0, out.stdout + out.stderr
    assert "merge mode:         pr" in out.stdout, out.stdout


def _guidance() -> list[Path]:
    """Every tracked file an agent follows to land a PR: the policy file, docs, workflows.

    A pathspec ``*`` crosses ``/``, so the archival ``docs/plans/`` is excluded by name.
    """
    out = subprocess.run(
        ["git", "ls-files", "-z", "AGENTS.md", "docs/*.md", ".github/", ":(exclude)docs/plans/"],
        capture_output=True,
        text=True,
        check=True,
        cwd=REPO_ROOT,
    )
    return [REPO_ROOT / name for name in out.stdout.split("\0") if name]


def test_no_guidance_lands_a_pr_by_squash() -> None:
    """``main`` takes merge commits only (#500): a ``--squash`` merge is refused."""
    files = _guidance()
    assert DEPENDENCIES_MD in files
    offenders = [
        f"{path.relative_to(REPO_ROOT)}:{n}"
        for path in files
        for n, line in enumerate(path.read_text().splitlines(), 1)
        if SQUASH_MERGE.search(line)
    ]
    assert offenders == []


def test_the_dependabot_recipe_lands_by_merge_commit() -> None:
    """The landing recipe in docs/DEPENDENCIES.md names the one allowed method."""
    assert "gh pr merge <N> --merge" in DEPENDENCIES_MD.read_text()
