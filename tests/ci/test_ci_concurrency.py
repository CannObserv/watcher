"""Pin the ``concurrency`` key of ``ci.yml`` and ``audit.yml`` (#510).

**A push keys its group on the commit, not the ref.** A concurrency group holds
one *pending* run: a newer one cancels the older pending run, whatever
``cancel-in-progress`` says. Keyed on ``github.ref``, every push to ``main``
shared one group, so with one run in progress and two more pushes queued, the
middle commit ended ``cancelled``, with no verdict. ``github.sha`` gives each
``main`` commit its own group; a pull request still keys on ``head_ref``.

**Only a pull request cancels in progress.** A superseded PR run is waste; a
``main`` run is the protected branch's signal for that commit.

``context-cadence.yml`` is out of scope: it is rendered by ``install-cadence``,
and its single fixed group (one cadence run at a time) is deliberate.

Pure file reads — no network, no database.
"""

from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"
KEYED = (WORKFLOWS / "ci.yml", WORKFLOWS / "audit.yml")

GROUP = "${{ github.workflow }}-${{ github.head_ref || github.sha }}"
CANCEL = "${{ github.event_name == 'pull_request' }}"


def _concurrency(workflow: Path) -> dict:
    doc = yaml.safe_load(workflow.read_text(encoding="utf-8")) or {}
    block = doc.get("concurrency")
    assert isinstance(block, dict), f"{workflow.name}: no workflow-level concurrency block"
    return block


@pytest.mark.parametrize("workflow", KEYED, ids=lambda p: p.name)
def test_push_groups_on_the_commit(workflow: Path) -> None:
    """A push groups on its SHA; a pull request on its head ref."""
    group = _concurrency(workflow).get("group")
    assert group == GROUP, (
        f"{workflow.name} groups on {group!r}. A ref-keyed group holds one pending "
        f"run per branch and cancels the older one, so a main commit can end with "
        f"no verdict (#510)"
    )


@pytest.mark.parametrize("workflow", KEYED, ids=lambda p: p.name)
def test_only_pull_requests_cancel_in_progress(workflow: Path) -> None:
    """Only a pull request run cancels the run in progress."""
    cancel = _concurrency(workflow).get("cancel-in-progress")
    assert cancel == CANCEL, f"{workflow.name} cancel-in-progress is {cancel!r}, want {CANCEL!r}"
