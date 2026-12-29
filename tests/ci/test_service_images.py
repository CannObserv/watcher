"""No container image CI pulls comes from Docker Hub, and the script that starts
the databases is the skill's own (#552).

GitHub's runners share egress addresses, so Docker Hub's anonymous pull limit
is spent by strangers: on 2026-10-09 the ``integration`` and ``migrations``
jobs failed at *Initialize containers* with ``toomanyrequests`` twice running,
before a line of watcher's code ran. That moved them to ``mirror.gcr.io``. A
``services:`` block takes one image, though, so a mirror refusing the pull
(``Quota exceeded`` on a tag it hasn't cached) fails the job the same way. Both
jobs now start Postgres with ``scripts/ci_service.sh``, copied from the vendored
``init-project-fastapi`` skill (gregoryfoster/skills#854): it pulls from the
mirror, then ECR Public, never Docker Hub. The copy's header names its guard
``tests/ci/test_ci_workflow.py``; in this repo it is this file.

So this fails on: a ``services:`` or ``container:`` image from Docker Hub in
any workflow, an image named without a registry being one; an image handed to
``ci_service.sh`` that it would pull from Docker Hub, or refuses; and a copy of
the script edited by hand. A copy older than the vendored skill's warns. The
guards are ported from the skill's ``assets/test-ci-workflow.py``; the rest of
that file checks what this repo doesn't have. Pure file reads, plus
``ci_service.sh --refs``, which pulls nothing.
"""

import hashlib
import re
import shlex
import subprocess
import warnings
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
CI = WORKFLOWS / "ci.yml"
# Starts a job's service container from a second registry when the first
# refuses the pull (gregoryfoster/skills#854).
SERVICE = REPO_ROOT / "scripts" / "ci_service.sh"
VENDORED = "skills-vendor/*/skills/init-project-fastapi/assets"
# The scripts copied from the skill, each with words that every version of it
# has. They tell an edited copy whose marker is gone from a script of the
# repo's own, which is not held to the skill's. The skill also lists
# ci_tested.sh, which watcher doesn't use. To keep an edited copy, put this in
# place of its marker lines, with the reason:
#   # init-project-fastapi-ci-service: this repo's own, <reason>
COPIED = {"ci_service.sh": "gregoryfoster/skills#854"}

# When Docker Hub's token service, auth.docker.io, fails, every pull from Docker
# Hub fails at "Initialize containers", before any step runs (skills#793).
# Credentials don't help: they ask the same service.
DOCKER_HUB = {
    "docker.io",
    "index.docker.io",
    "registry-1.docker.io",
    "registry.hub.docker.com",
}
# An image this repo pulls from Docker Hub on purpose, the reason beside it.
DOCKER_HUB_ALLOWED: set[str] = set()
HUB_ADVICE = (
    "pulled from Docker Hub, whose limits and auth outages fail the job before any "
    "step runs; start it with scripts/ci_service.sh, or name it in DOCKER_HUB_ALLOWED"
)

# The jobs that need a database, and the variable that points them at it.
DATABASE_JOBS = {"integration": "TEST_DATABASE_URL", "migrations": "DATABASE_URL"}
POSTGRES_STEP = "postgres"
LOG_STEP_IF = "${{ !success() && steps.postgres.outcome == 'success' }}"


def _workflows() -> list[tuple[str, dict]]:
    return [
        (path.name, yaml.safe_load(path.read_text(encoding="utf-8")))
        for path in sorted(WORKFLOWS.glob("*.y*ml"))
    ]


def _ci_jobs() -> dict[str, dict]:
    return yaml.safe_load(CI.read_text(encoding="utf-8"))["jobs"]


def _registry(image: str) -> str:
    """Where an image is pulled from, by Docker's reference grammar: the first
    component names a registry only with a `.`, `:` or capital in it, or as
    `localhost` (distribution/reference's splitDockerDomain)."""
    first, slash, _ = image.partition("/")
    named = "." in first or ":" in first or first != first.lower()
    if slash and (named or first == "localhost"):
        return first
    return "docker.io"


def _image(spec: object) -> str | None:
    """The image a ``services.<id>`` or ``container`` value names."""
    if isinstance(spec, str):
        return spec
    if isinstance(spec, dict):
        return spec.get("image")
    return None


def _images() -> list[tuple[str, str]]:
    """``(workflow:job[:service], image)`` for every image a job pulls before its steps."""
    found = []
    for workflow, doc in _workflows():
        for name, job in (doc.get("jobs") or {}).items():
            if image := _image(job.get("container")):
                found.append((f"{workflow}:{name}", image))
            for service, spec in (job.get("services") or {}).items():
                if image := _image(spec):
                    found.append((f"{workflow}:{name}:{service}", image))
    return found


def _service_words(run: str) -> list[str]:
    """A step's ``run`` as words. An expression reads as `$EXPR`, which the
    script takes in a tag only."""
    run = re.sub(r"\$\{\{.*?\}\}", "$EXPR", run).replace("\\\n", " ")
    return shlex.split(run, comments=True)


def _asked_images() -> list[tuple[str, str]]:
    """Every `--image` a step gives ci_service.sh, as (workflow:job, image). An
    image in a step's own `docker run` or `docker pull` isn't read."""
    found = []
    for workflow, doc in _workflows():
        for name, job in (doc.get("jobs") or {}).items():
            for step in job.get("steps", []):
                run = str(step.get("run", ""))
                if SERVICE.name not in run:
                    continue
                words = _service_words(run)
                images = [b for a, b in zip(words, words[1:]) if a == "--image"]
                found += [(f"{workflow}:{name}", image) for image in images or [""]]
    return found


def _unreadable(image: str) -> bool:
    """An expression where the registry is named: nothing in the file says
    where it pulls from. One past the first `/` leaves the registry readable."""
    return "${{" in image.partition("/")[0]


def _from_docker_hub(image: str) -> bool:
    if image in DOCKER_HUB_ALLOWED:
        return False
    return _unreadable(image) or _registry(image) in DOCKER_HUB


def _refs(image: str) -> tuple[list[str], str | None]:
    """What ci_service.sh would pull for ``image``, in order, and its refusal."""
    asked = subprocess.run(["bash", str(SERVICE), "--refs", image], capture_output=True, text=True)
    return asked.stdout.split(), (asked.stderr.strip() if asked.returncode else None)


def _version(text: str, mark: str) -> int:
    """A copied script's version; 0 for one from before it had a marker."""
    found = re.search(rf"(?m)^{mark}: version (\d+)$", text)
    return int(found[1]) if found else 0


def _as_shipped(text: str, mark: str) -> bool:
    """The copy's recorded digest is its own, the digest line zeroed."""
    line = re.compile(rf"(?m)^({mark}-sha256: )(.*)$")
    recorded = line.search(text)
    zeroed = line.sub(rf"\g<1>{'0' * 64}", text)
    return bool(recorded) and recorded[2] == hashlib.sha256(zeroed.encode()).hexdigest()


def _mark(name: str) -> str:
    return f"# init-project-fastapi-{Path(name).stem.replace('_', '-')}"


def _postgres_step(job: dict) -> tuple[int, list[str]]:
    """Index and words of the job's ``start Postgres`` step."""
    (found,) = [
        (i, _service_words(str(step["run"])))
        for i, step in enumerate(job["steps"])
        if step.get("id") == POSTGRES_STEP
    ]
    return found


def _options(words: list[str], flag: str) -> list[str]:
    return [b for a, b in zip(words, words[1:]) if a == flag]


# --- The guard --------------------------------------------------------------


def test_no_image_is_pulled_from_docker_hub() -> None:
    pulled, refused = _images(), []
    for where, image in _asked_images():
        # The repo's own script says what it would pull, so an edit to its
        # registries is read too.
        refs, refusal = _refs(image)
        pulled += [(where, ref) for ref in refs]
        if refusal is not None:
            refused.append(f"{where}: {refusal}")
    assert not refused, "; ".join(refused)
    hub = []
    for where, image in pulled:
        if _from_docker_hub(image):
            unread = " (can't tell from the file)" if _unreadable(image) else ""
            hub.append(f"{where}: {image}{unread}")
    assert not hub, f"{HUB_ADVICE}: {'; '.join(hub)}"


@pytest.mark.parametrize("name", sorted(COPIED))
def test_a_copied_script_is_the_skills_own_and_current(name: str) -> None:
    """A copy is never edited here: the next one would drop the edit. A lag
    only warns, so a submodule bump's own pull request stays green, and it's
    seen only where skills-vendor/ is checked out."""
    script = REPO_ROOT / "scripts" / name
    if not script.is_file():
        pytest.skip(f"no scripts/{name}: no job runs it")
    text = script.read_text(encoding="utf-8")
    mark = _mark(name)
    if re.search(rf"(?m)^{mark}: this repo's own, [^\s<]", text):
        pytest.skip(f"scripts/{name} is declared this repo's own")
    if mark not in text and COPIED[name] not in text:
        pytest.skip(f"scripts/{name} is not the skill's")
    assert _as_shipped(text, mark), (
        f"{name} was edited by hand: restore it from {VENDORED}/{name}, and raise "
        "the change on gregoryfoster/skills. To keep the edit, put this in place of any marker "
        f"lines it has: {mark}: this repo's own, <reason>"
    )
    mine = _version(text, mark)
    for path in sorted(REPO_ROOT.glob(f"{VENDORED}/{name}")):
        theirs = _version(path.read_text(encoding="utf-8"), mark)
        if theirs > mine:
            has = f"is version {mine}" if mine else "has no version"
            warnings.warn(
                f"scripts/{name} {has}, the vendored skill's is version {theirs}: "
                f"cp {path.relative_to(REPO_ROOT)} scripts/{name}",
                stacklevel=1,
            )


# --- Guard the guard ---------------------------------------------------------


@pytest.mark.parametrize(
    "image", ["postgres:16", "library/postgres:16", "docker.io/library/postgres:16"]
)
def test_the_guard_reads_a_docker_hub_image_as_one(image: str) -> None:
    assert _from_docker_hub(image)


@pytest.mark.parametrize(
    "image", ["mirror.gcr.io/library/postgres:16", "public.ecr.aws/docker/library/postgres:16"]
)
def test_the_guard_accepts_both_registries(image: str) -> None:
    assert not _from_docker_hub(image)


def test_the_script_never_pulls_from_docker_hub() -> None:
    """Which registries, and in what order, is the skill's to change."""
    refs, refusal = _refs("postgres:16")
    assert refusal is None
    assert refs and not [ref for ref in refs if _from_docker_hub(ref)]


def test_the_script_refuses_an_image_that_names_a_registry() -> None:
    """``--image docker.io/library/postgres:16`` would reach the guard as a refusal."""
    _, refusal = _refs("docker.io/library/postgres:16")
    assert refusal is not None


def test_the_guard_reads_a_hand_edit_as_one() -> None:
    """On a made-up copy, so a copy declared this repo's own still passes here."""
    mark = _mark(SERVICE.name)
    blank = f"{mark}: version 1\n{mark}-sha256: {'0' * 64}\nWAIT=60\n"
    shipped = blank.replace("0" * 64, hashlib.sha256(blank.encode()).hexdigest())
    assert _as_shipped(shipped, mark)
    assert not _as_shipped(shipped.replace("WAIT=60", "WAIT=90"), mark)
    assert not _as_shipped(re.sub(rf"(?m)^{mark}-sha256: .*\n", "", shipped), mark)


def test_the_sweep_finds_the_database_steps() -> None:
    """Both database jobs hand ci_service.sh postgres:16, and the sweep sees it."""
    asked = set(_asked_images())
    assert {("ci.yml:integration", "postgres:16"), ("ci.yml:migrations", "postgres:16")} <= asked


# --- The database jobs ------------------------------------------------------


@pytest.mark.parametrize("name", sorted(DATABASE_JOBS))
def test_no_database_job_has_a_services_block(name: str) -> None:
    """``services:`` takes one image: its registry refusing fails the job before any step."""
    assert "services" not in _ci_jobs()[name]


@pytest.mark.parametrize(("name", "variable"), sorted(DATABASE_JOBS.items()))
def test_the_job_starts_the_database_its_url_names(name: str, variable: str) -> None:
    job = _ci_jobs()[name]
    _, words = _postgres_step(job)
    assert words[:2] == ["bash", f"$GITHUB_WORKSPACE/watcher/scripts/{SERVICE.name}"]
    assert _options(words, "--image") == ["postgres:16"]
    assert _options(words, "--name") == ["postgres"]
    assert _options(words, "--publish") == ["5432:5432"]
    env = dict(e.split("=", 1) for e in _options(words, "--env"))
    database = job["env"][variable].rsplit("/", 1)[1]
    assert env == {
        "POSTGRES_USER": "postgres",
        "POSTGRES_PASSWORD": "postgres",
        "POSTGRES_DB": database,
    }
    assert job["env"][variable].startswith("postgresql+asyncpg://postgres:postgres@localhost:5432/")
    (health,) = _options(words, "--health-cmd")
    assert shlex.split(health) == [
        *("pg_isready", "-h", "127.0.0.1"),
        *("-U", "postgres", "-d", database),
    ]


@pytest.mark.parametrize("name", sorted(DATABASE_JOBS))
def test_the_database_starts_after_the_sync_and_before_any_use(name: str) -> None:
    """After ``uv sync`` (the slow, independent part), and before the first step that connects."""
    steps = _ci_jobs()[name]["steps"]
    at, _ = _postgres_step(_ci_jobs()[name])
    names = [s.get("name", "") for s in steps]
    assert names.index("uv sync") < at
    uses = [i for i, s in enumerate(steps) if re.search(r"\b(pytest|alembic)\b", s.get("run", ""))]
    assert uses and at < min(uses)
    assert "if" not in steps[at], "nothing may let the job pass without a database"


@pytest.mark.parametrize("name", sorted(DATABASE_JOBS))
def test_the_servers_log_names_a_lock_a_test_waits_on(name: str) -> None:
    """Postgres 16 leaves ``log_lock_waits`` off, and then the log says nothing of
    the lock a timed-out test was stuck on (gregoryfoster/skills#919). Set before
    anything connects. Without ``ON_ERROR_STOP``, ``psql`` exits 0 on a failed ``-c``."""
    job = _ci_jobs()[name]
    at, _ = _postgres_step(job)
    step = job["steps"][at + 1]
    assert "if" not in step
    assert shlex.split(step["run"]) == [
        *("docker", "exec", "postgres"),
        *("psql", "-U", "postgres", "-d", "postgres", "-v", "ON_ERROR_STOP=1"),
        *("-c", "ALTER SYSTEM SET log_lock_waits = on"),
        *("-c", "SELECT pg_reload_conf()"),
    ]


@pytest.mark.parametrize("name", sorted(DATABASE_JOBS))
def test_a_failed_or_timed_out_job_prints_the_servers_log(name: str) -> None:
    """``services:`` printed it when the job ended; a step doesn't. Not
    ``failure()``: that is false in a job cancelled by ``timeout-minutes`` (#563)."""
    last = _ci_jobs()[name]["steps"][-1]
    assert last["if"] == LOG_STEP_IF
    assert last["run"].strip() == "docker logs postgres"
