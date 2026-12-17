"""Pin CI's two checks on ``uv.lock`` (#518).

Since #513 a PR needn't be up to date with ``main`` before it merges, so two
``uv`` PRs can each pass alone and merge into a lock nobody resolved. ``main``'s
push run is the first to test that tree, and ``wait-main`` holds the host's pull
until it's green. These two checks make that run fail on a bad lock:

* **Every sync is ``--locked``.** A plain ``uv sync`` re-locks a lock that is
  stale against ``pyproject.toml`` and goes green; ``--locked`` refuses it, so
  CI tests the committed lock, never a re-lock (#518, measured case D).
* **``lint`` runs ``uv pip check`` after its sync.** A lock that parses and
  matches the project can still hold a package graph that conflicts: one
  package's pinned requirement beside another version. Neither ``uv lock
  --check`` nor any ``uv sync`` form reads each package's own requirements;
  ``uv pip check`` does, on the installed set (#518, measured case C). It needs
  no index, so no co-pypi token (``test_co_pypi_ci.py``). One job is enough:
  all four sync the same ``--group dev`` set.

Pure file reads: no network.
"""

from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
CI = REPO_ROOT / ".github" / "workflows" / "ci.yml"

SYNC = "uv sync --locked --group dev"
PIP_CHECK = "uv pip check"


def _jobs() -> dict:
    return yaml.safe_load(CI.read_text(encoding="utf-8"))["jobs"]


def _runs(job: dict) -> list[str]:
    return [step.get("run", "").strip() for step in job["steps"]]


def _syncing_jobs() -> list[str]:
    return [n for n, j in _jobs().items() if any(r.startswith("uv sync") for r in _runs(j))]


def test_the_sweep_finds_the_four_python_jobs():
    """Guard the guard: a renamed step would leave the sync check vacuous."""
    assert sorted(_syncing_jobs()) == ["integration", "lint", "migrations", "test"]


@pytest.mark.parametrize("name", _syncing_jobs())
def test_every_sync_is_locked(name: str):
    syncs = [r for r in _runs(_jobs()[name]) if r.startswith("uv sync")]
    assert syncs == [SYNC], f"{name}: a plain sync re-locks a stale uv.lock and passes (#518)"


def test_lint_runs_pip_check_right_after_its_sync():
    runs = _runs(_jobs()["lint"])
    assert runs.count(PIP_CHECK) == 1, f"lint must run `{PIP_CHECK}` once (#518)"
    assert runs.index(PIP_CHECK) == runs.index(SYNC) + 1, (
        f"`{PIP_CHECK}` reads the installed set: it belongs right after the sync"
    )
