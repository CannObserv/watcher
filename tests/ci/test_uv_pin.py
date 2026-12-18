"""Every ``setup-uv`` step pins the host's uv (#522).

**CI judges ``uv.lock`` with the uv the host runs.** #518 made CI's ``uv sync
--locked`` and ``uv pip check`` the lock's gate, and the host's unit runs
``uv sync --locked --offline`` before every start. Unpinned, ``setup-uv``
installs the latest release, so a uv that reads the lock differently could turn
``main`` red with no change here, or pass a lock the host's uv refuses.

**An exact ``version:`` on each step, never ``[tool.uv] required-version``:**
uv enforces that everywhere it runs (the unit, every dev shell, Dependabot's
updater), so a host upgrade without a pin move would stop the service.

**The removal trigger is this file**, as #365's is for the runner image: on the
host, ``test_ci_uv_matches_the_hosts`` fails until the pin follows the uv the
installed unit names. Off the host it skips, in the ``test`` job's standing
skip set.

Pure file reads, plus the host's uv binary on the host.
"""

import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
REPO_UNIT = ROOT / "deploy" / "watcher.service"
INSTALLED_UNIT = Path("/etc/systemd/system/watcher.service")
SETUP_UV = "astral-sh/setup-uv@"
EXACT = re.compile(r"\d+\.\d+\.\d+")
#: systemd's executable prefixes (``-``, ``+``, ``@``, ``:``, ``!``, ``!!``).
EXEC_PREFIXES = "-+@:!"


def _on_host() -> bool:
    return INSTALLED_UNIT.exists()


def _setup_uv_versions() -> dict[str, object]:
    """Every workflow's ``setup-uv`` steps: ``<workflow>:<job>:<step index>`` → ``version``."""
    found: dict[str, object] = {}
    for workflow in sorted([*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml")]):
        jobs = yaml.safe_load(workflow.read_text(encoding="utf-8"))["jobs"]
        for job_id, job in jobs.items():
            for index, step in enumerate(job.get("steps", [])):
                if str(step.get("uses", "")).startswith(SETUP_UV):
                    found[f"{workflow.name}:{job_id}:{index}"] = (step.get("with") or {}).get(
                        "version"
                    )
    return found


def _pin() -> str:
    versions = _setup_uv_versions()
    distinct = {str(v) for v in versions.values()}
    assert len(distinct) == 1, f"one uv for every setup-uv step, found {versions}"
    (version,) = distinct
    return version


def _unit_uv(unit: str) -> str:
    """The one absolute uv every ``ExecStartPre=``/``ExecStart=`` line runs."""
    paths = set()
    for line in unit.splitlines():
        key, sep, command = line.partition("=")
        # An empty ``ExecStart=`` is systemd's reset, not a command.
        if not sep or key not in ("ExecStartPre", "ExecStart") or not command.strip():
            continue
        executable = command.split(maxsplit=1)[0].lstrip(EXEC_PREFIXES)
        if Path(executable).name == "uv":
            paths.add(executable)
    assert len(paths) == 1, f"the unit runs one uv, found {paths or 'none'}"
    (path,) = paths
    assert Path(path).is_absolute(), f"{path}: the unit names uv by absolute path"
    return path


def _uv_version(binary: str) -> str:
    """``X.Y.Z`` from ``<binary> --version`` (``uv 0.13.5 (x86_64-unknown-linux-gnu)``)."""
    out = subprocess.run([binary, "--version"], capture_output=True, text=True, check=True).stdout
    found = re.match(r"uv (\d+\.\d+\.\d+)\b", out)
    assert found, f"{binary} --version printed {out!r}"
    return found[1]


def test_every_setup_uv_step_pins_one_exact_version() -> None:
    versions = _setup_uv_versions()
    assert versions, "no setup-uv step found — the derivation broke"
    unpinned = sorted(step for step, version in versions.items() if version is None)
    assert not unpinned, f"setup-uv installs the latest uv without version: {unpinned}"
    version = _pin()
    assert EXACT.fullmatch(version), f"{version!r}: an exact X.Y.Z, never a range or latest"


def test_the_unit_runs_one_absolute_uv() -> None:
    _unit_uv(REPO_UNIT.read_text(encoding="utf-8"))


def test_ci_uv_matches_the_hosts() -> None:
    if not _on_host():
        pytest.skip(f"{INSTALLED_UNIT} not present: not a host running the service")
    binary = _unit_uv(INSTALLED_UNIT.read_text(encoding="utf-8"))
    host = _uv_version(binary)
    assert _pin() == host, (
        f"the host's {binary} is {host}, CI's setup-uv steps pin {_pin()}: move every "
        f"setup-uv version: to {host!r} in the same change (#522)"
    )


@pytest.mark.parametrize(
    ("unit", "path"),
    [
        (
            "ExecStartPre=/usr/local/bin/uv sync --locked\nExecStart=/usr/local/bin/uv run x\n",
            "/usr/local/bin/uv",
        ),
        ("ExecStartPre=-/bin/bash -c 'uv x'\nExecStart=!/opt/uv/bin/uv run x\n", "/opt/uv/bin/uv"),
        ("ExecStart=\nExecStart=/usr/local/bin/uv run x\n", "/usr/local/bin/uv"),
    ],
)
def test_unit_uv_takes_the_executable_past_any_prefix(unit: str, path: str) -> None:
    assert _unit_uv(unit) == path


@pytest.mark.parametrize(
    "unit",
    [
        "ExecStartPre=/usr/local/bin/uv sync\nExecStart=/home/x/.local/bin/uv run y\n",
        "ExecStart=uv run y\n",
        "ExecStart=/usr/bin/python3 -m y\n",
    ],
)
def test_unit_uv_refuses_two_a_relative_or_no_uv(unit: str) -> None:
    with pytest.raises(AssertionError):
        _unit_uv(unit)


def test_a_host_that_moves_no_longer_matches(tmp_path: Path) -> None:
    """The pretend host: the check the real one runs, against a uv one patch release on.

    Derived from the pin, so moving the pin never turns this red.
    """
    major, minor, patch = _pin().split(".")
    moved = tmp_path / "uv"
    moved.write_text(f'#!/bin/sh\necho "uv {major}.{minor}.{int(patch) + 1} (x86_64-linux)"\n')
    moved.chmod(0o755)
    assert _uv_version(str(moved)) != _pin()
