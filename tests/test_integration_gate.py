"""Pin what the ``integration`` and ``live`` marks mean and where each runs (#353).

``integration`` used to be documented as "hits live external services" and was
excluded from every gate, so about 40% of the suite ran only when someone typed
``-m integration`` by hand. Run with nothing but ``TEST_DATABASE_URL`` and no
outbound network, every integration test but one passed: the mark means
*connects to the test database*. The one exception read real GCS, so it carried
``live`` instead — excluded by default and from CI. It went with the blob reader
(#379); the mark stays registered for the next test that needs a real service.

So: CI runs ``integration`` in its own job against its own ``postgres:16``,
which a step starts (#552; ``tests/ci/test_service_images.py``), with the same
setup as the ``test`` job otherwise, and fails on a skip as well as a
failure (``scripts/check_no_skips.py``); no CI job selects ``live``. Pure file
reads — no CI, no database.
"""

import shlex
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
CI_YML = REPO_ROOT / ".github" / "workflows" / "ci.yml"
PYPROJECT = REPO_ROOT / "pyproject.toml"
# The step that starts the job's database (#552).
POSTGRES_STEP = "postgres"
LOCK_LOG_STEP = "log lock waits"


@pytest.fixture(scope="module")
def jobs() -> dict:
    return yaml.safe_load(CI_YML.read_text(encoding="utf-8"))["jobs"]


def _pytest_ini() -> dict:
    return tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["tool"]["pytest"]["ini_options"]


def _marker_expression(argv: list[str]) -> str:
    return argv[argv.index("-m") + 1]


def _pytest_step(job: dict) -> tuple[int, list[str]]:
    """Return the index and argv of the job's single ``pytest`` step."""
    found = [
        (i, shlex.split(step["run"]))
        for i, step in enumerate(job["steps"])
        if "pytest" in shlex.split(step.get("run", ""))
    ]
    assert len(found) == 1, f"expected one pytest step, found {len(found)}"
    return found[0]


class TestMarkers:
    def test_both_marks_are_registered(self) -> None:
        names = {m.split(":", 1)[0].strip() for m in _pytest_ini()["markers"]}
        assert {"integration", "live"} <= names

    def test_integration_no_longer_claims_live_services(self) -> None:
        (integration,) = [m for m in _pytest_ini()["markers"] if m.startswith("integration:")]
        assert "live external" not in integration
        assert "TEST_DATABASE_URL" in integration

    def test_the_default_run_excludes_both(self) -> None:
        argv = shlex.split(_pytest_ini()["addopts"])
        expression = _marker_expression(argv)
        assert "not integration" in expression and "not live" in expression


class TestCiJobs:
    def test_the_test_job_excludes_integration_and_live(self, jobs: dict) -> None:
        _, argv = _pytest_step(jobs["test"])
        assert _marker_expression(argv) == "not integration and not live"

    def test_the_test_job_has_no_database(self, jobs: dict) -> None:
        """CR 2: the boundary enforces itself. conftest needs the variable set
        (and ``_test``-suffixed), never a server — so an unmarked test that
        connects fails here, in the job that names the wrong half."""
        job = jobs["test"]
        assert "services" not in job
        url = urlsplit(job["env"]["TEST_DATABASE_URL"])
        assert url.path == "/watcher_test"
        assert (url.hostname, url.port) == ("127.0.0.1", 1), "must point at nothing"

    def test_an_integration_job_exists_with_a_postgres_16_database(self, jobs: dict) -> None:
        job = jobs["integration"]
        assert job["env"]["TEST_DATABASE_URL"].endswith("/watcher_test")
        (start,) = [s for s in job["steps"] if s.get("id") == POSTGRES_STEP]
        argv = shlex.split(start["run"])
        assert argv[argv.index("--image") + 1] == "postgres:16"
        assert "POSTGRES_DB=watcher_test" in argv

    def test_the_integration_job_runs_the_integration_mark(self, jobs: dict) -> None:
        _, argv = _pytest_step(jobs["integration"])
        assert _marker_expression(argv) == "integration"

    def test_the_integration_job_sets_up_like_the_test_job(self, jobs: dict) -> None:
        """Same checkout, uv, Python, WIF auth and ``uv sync`` with the index token.

        The two steps the test job hasn't start its database and have it log
        lock waits (#563).
        """
        test_at, _ = _pytest_step(jobs["test"])
        integration_at, _ = _pytest_step(jobs["integration"])
        setup = jobs["integration"]["steps"][:integration_at]
        database = [
            s for s in setup if s.get("id") == POSTGRES_STEP or s.get("name") == LOCK_LOG_STEP
        ]
        assert [s["name"] for s in database] == ["start Postgres", LOCK_LOG_STEP]
        assert [s for s in setup if s not in database] == jobs["test"]["steps"][:test_at]
        assert jobs["integration"]["permissions"] == jobs["test"]["permissions"]

    def test_the_integration_job_fails_on_a_skip(self, jobs: dict) -> None:
        steps = jobs["integration"]["steps"]
        at, argv = _pytest_step(jobs["integration"])
        report = next(a.split("=", 1)[1] for a in argv if a.startswith("--junitxml="))
        checks = [
            shlex.split(s["run"])
            for s in steps[at + 1 :]
            if "scripts/check_no_skips.py" in s.get("run", "")
        ]
        assert checks, "no scripts/check_no_skips.py step after the integration pytest step"
        assert checks[0][-1] == report

    def test_no_job_selects_live(self, jobs: dict) -> None:
        for name, job in jobs.items():
            for step in job.get("steps", []):
                argv = shlex.split(step.get("run", ""))
                if "pytest" in argv and "-m" in argv:
                    expression = _marker_expression(argv)
                    assert expression == "integration" or "not live" in expression, name
