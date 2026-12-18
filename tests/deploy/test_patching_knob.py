"""The patching-hosts knob reads clean, and keeps the decisions it records (#382).

``.skills/patching-hosts`` tells the vendored ``patching-hosts`` skill what only
this repo's owner knows: the window, the backup that stands in for a dump, the
command that says whether a job is running. **A malformed line makes the host
report-only** until it is fixed, which reads as "nothing to do" at the next
weekly run rather than as an error, so the skill's own reader is run here.

The reader ships in the submodule, which CI's checkout does not initialise: off
the host that is a skip, on it a failure. The rest are pure parses of the
tracked files, run everywhere, plus the installed apt pins on the host:

- **The run is weekly** (decided 2026-11-13, #438), declared by the knob's own
  ``cadence`` line rather than left to the skill's default, which happens to
  agree today.
- **The window is Mon 01:00-03:00 UTC**, the owner's Sun 17:00-19:00 Pacific
  once DST ends (decided 2026-10-23, epic #394), and clear of the backup's
  timer and the disk GC's (#385), each under a quiet line.
- **No knob command escalates**: ``inflight`` and ``health`` run as the
  invoking user by design, so a ``sudo`` in one hands root to the knob's
  committers.
- **``inflight`` is ``src.ops.inflight``**, from the venv, reading the URL from
  the env file: never ``uv run``, which syncs the service's environment.
- **The backup stands in for ``watcher`` alone.** A ``backup`` line covers a
  whole datastore unit, and ``watcher-backup.service`` dumps one database, so
  the cluster's other two are exceptions, not declared databases.
- **Each followed origin is scoped by a tracked pin file**, catch-all below
  500 and its packages above (the skill's ``policy.md``, Two lanes).
- **A comment can't cut an exception short.** ``#`` after whitespace opens a
  comment, so ``(#331, #347)`` in a reason silently ends it at ``(#331,``.
- **The backup's service is not a restarter**: it runs unprivileged and
  starts nothing, which the probe can't read through a Python module, so it
  is a ``not-restarter`` exception, pinned here to the unit facts that make it
  true. The disk GC's units live under ``/usr/local/lib``, which the probe's
  restarter scan doesn't read, so they need none (#385).
- **The tree's owner is named**: the remote is the deploy key's SSH alias
  (``github-watcher:``), which the probe can't read as a GitHub repo.
- **So is the host's uv** (#525): ``/usr/local/bin/uv`` and ``uvx``, by exact
  path. The unit runs it and CI pins it (#522), so its upgrade is this repo's.
- **No ``image-owner`` and no private ``caller``**: this repo is public
  (gregoryfoster/skills#350).
- **A prune's soak ending is not a lapse** (#440). Past its review-by date, a
  ``disabled:`` or ``removed:`` line is ``expired`` with the finding
  ``soak-ended``: the prompt for the next stage (gregoryfoster/skills#636).
  Only those two pass; ``expired-exception`` fails on every other line,
  ``purged:`` included, so a lapsed deviation still turns the host suite red.
"""

import json
import math
import re
import subprocess
from datetime import date, timedelta
from fnmatch import fnmatchcase
from pathlib import Path

import pytest

from tests.deploy.systemd_units import directive_values, unit_uv

REPO_ROOT = Path(__file__).resolve().parents[2]
KNOB = REPO_ROOT / ".skills" / "patching-hosts"
READ_KNOB = REPO_ROOT / "skills" / "patching-hosts" / "scripts" / "read-knob.sh"
INSTALLED_UNIT = Path("/etc/systemd/system/watcher.service")
UNIT = REPO_ROOT / "deploy" / "watcher.service"
#: What uv's standalone installer puts in place, its receipt's ``binaries``
#: (``/root/.config/uv/uv-receipt.json``, which exedev can't read; #525).
UV_BINARIES = ("uv", "uvx")
#: The cohort disk GC's timer, installed from its layer, never from deploy/ (#385).
GC_TIMER = Path("/usr/local/lib/systemd/system/cannobserv-disk-gc.timer")
GC_TIMER_DROPIN = Path("/etc/systemd/system/cannobserv-disk-gc.timer.d")
PINS = REPO_ROOT / "deploy" / "apt-preferences.d"
INSTALLED_PINS = Path("/etc/apt/preferences.d")
HOST = "co-watcher"

#: Each followed origin's pin file, and the packages it was added for.
FOLLOWED = {
    "deb.nodesource.com": ("nodesource.pref", {"nodejs"}),
    "pkgs.tailscale.com": ("tailscale.pref", {"tailscale", "tailscale-archive-keyring"}),
}


#: Every Exec directive besides ExecStart= that a service unit can carry.
_OTHER_EXEC = (
    "ExecCondition",
    "ExecStartPre",
    "ExecStartPost",
    "ExecReload",
    "ExecStop",
    "ExecStopPost",
)


def _on_host() -> bool:
    return INSTALLED_UNIT.exists()


def _strip_comment(raw: str) -> str:
    """The directive part of a line: ``#`` opens a comment at a line's start or
    after whitespace (the skill's knob.md), so a command keeps a bare ``#``."""
    words = []
    for word in raw.split():
        if word.startswith("#"):
            break
        words.append(word)
    return " ".join(words)


def _named(directive: str) -> list[list[str]]:
    lines = (_strip_comment(raw).split() for raw in KNOB.read_text().splitlines())
    return [words[1:] for words in lines if words and words[0] == directive]


def _minutes(hhmm: str) -> int:
    hours, minutes = hhmm.split(":")
    return int(hours) * 60 + int(minutes)


def _span_minutes(value: str) -> float:
    """A timer's one-unit span (``10min``, ``1800``, ``1h``) in minutes."""
    match = re.fullmatch(r"(\d+)\s*(s|sec|min|m|h)?", value.strip())
    assert match, f"unsupported span {value!r}"
    scale = {None: 1 / 60, "s": 1 / 60, "sec": 1 / 60, "min": 1, "m": 1, "h": 60}
    return int(match.group(1)) * scale[match.group(2)]


def _timer_span(path: Path) -> tuple[str | None, int, int]:
    """A timer's weekday (or None), its first and last start minute.

    An unset ``AccuracySec=`` is systemd's default, one minute: the GC's timer
    sets none, so its starts run a minute past its randomized delay.
    """
    text = path.read_text()
    (calendar,) = directive_values(text, "OnCalendar")
    match = re.fullmatch(r"(?:(\w{3}) |\*-\*-\* )?(\d\d:\d\d):00(?: UTC)?", calendar)
    assert match, f"{path.name}: unexpected OnCalendar={calendar}"
    start = _minutes(match.group(2))
    slack = sum(_span_minutes(v) for v in directive_values(text, "RandomizedDelaySec"))
    slack += sum(_span_minutes(v) for v in directive_values(text, "AccuracySec") or ["1min"])
    return match.group(1), start, start + math.ceil(slack)


def _pins(path: Path) -> list[dict[str, str]]:
    stanzas = []
    for block in re.split(r"\n\s*\n", path.read_text()):
        fields = dict(
            line.split(": ", 1)
            for line in block.splitlines()
            if line.strip() and not line.startswith("#")
        )
        if fields:
            stanzas.append(fields)
    return stanzas


#: The prune stages whose review-by date is a soak, not a deviation's lapse.
SOAK_STAGES = ("disabled:", "removed:")


def _read_knob(config: Path = KNOB, today: str | None = None) -> dict:
    """The skill's own reader's JSON for ``config``, as of ``today`` (UTC)."""
    if not READ_KNOB.is_file():
        if _on_host():
            pytest.fail(f"{READ_KNOB} missing on the host: git submodule update --init")
        pytest.skip("patching-hosts submodule not initialised")
    argv = ["bash", str(READ_KNOB), "--config", str(config), "--host", HOST]
    if today is not None:
        argv += ["--today", today]
    out = subprocess.run(argv, capture_output=True, text=True, check=True).stdout
    return json.loads(out)


def _failing(knob: dict) -> list[str]:
    """Every finding and expired exception that fails the knob.

    A ``disabled:`` or ``removed:`` line past its date is a soak that ended:
    its ``soak-ended`` finding and its ``expired`` flag pass, on that line only.
    """
    soaks = {e["line"] for e in knob["exception"] if e["what"].startswith(SOAK_STAGES)}
    failing = [
        f"line {f['line']}: {f['kind']}: {f['message']}"
        for f in knob["findings"]
        if not (f["kind"] == "soak-ended" and f["line"] in soaks)
    ]
    failing += [
        f"line {e['line']}: {e['what']} expired"
        for e in knob["exception"]
        if e["expired"] and e["line"] not in soaks
    ]
    return failing


def _knob_plus(tmp_path: Path, line: str) -> Path:
    config = tmp_path / "patching-hosts"
    config.write_text(KNOB.read_text() + line + "\n")
    return config


@pytest.mark.parametrize("stage", ["disabled", "removed"])
def test_a_soak_ending_is_not_a_failure(tmp_path: Path, stage: str) -> None:
    knob = _read_knob(
        _knob_plus(tmp_path, f"exception {stage}:qdrant 2000-01-01 a soak"), today="2000-01-02"
    )
    assert [f["kind"] for f in knob["findings"]] == ["soak-ended"]
    assert _failing(knob) == []


@pytest.mark.parametrize(
    "what", ["purged:qdrant", "keep:qdrant", "database:watcher_scratch", "disabledx:qdrant"]
)
def test_any_other_lapsed_exception_fails(tmp_path: Path, what: str) -> None:
    knob = _read_knob(_knob_plus(tmp_path, f"exception {what} 2000-01-01 a lapse"), "2000-01-02")
    assert [f["kind"] for f in knob["findings"]] == ["expired-exception"]
    added = len(KNOB.read_text().splitlines()) + 1
    failing = _failing(knob)
    assert len(failing) == 2 and all(f.startswith(f"line {added}: ") for f in failing), failing


def test_the_knob_reads_clean() -> None:
    knob = _read_knob()
    assert _failing(knob) == []
    assert knob["report_only"] is False, knob["report_only_reasons"]
    assert knob["class"]["value"] == "production"
    assert knob["posture"]["value"] == "scheduled"
    # From the knob's own line, not the skill's default (#438).
    assert knob["cadence"]["value"] == "weekly"
    assert knob["cadence"]["line"] is not None, "cadence is the skill's default, not declared"
    assert [(w["weekday"], w["start"], w["end"]) for w in knob["window"]] == [
        ("Mon", "01:00", "03:00")
    ]
    # The reader's reason is the whole raw reason: no comment cut one short.
    raw = {words[0]: " ".join(words[2:]) for words in _named("exception")}
    assert {e["what"]: e["reason"] for e in knob["exception"]} == raw


def test_the_knob_stays_clean_once_a_soak_ends() -> None:
    """The day after each soak's review-by date, the host suite stays green."""
    for what, review_by, *_ in _named("exception"):
        if what.startswith(SOAK_STAGES):
            today = (date.fromisoformat(review_by) + timedelta(days=1)).isoformat()
            assert _failing(_read_knob(today=today)) == [], f"{what} past {review_by}"


def test_nginx_is_pruned_as_drift_from_the_image() -> None:
    """Pruned on this host while the image ships it (#440): one stage line,
    moved along as the prune goes, never ``keep:``."""
    stages = [words[0] for words in _named("exception") if words[0].endswith(":nginx")]
    assert len(stages) == 1, stages
    assert stages[0] in ("disabled:nginx", "removed:nginx", "purged:nginx")


def test_no_exception_reason_is_cut_short_by_a_comment() -> None:
    for raw in KNOB.read_text().splitlines():
        if raw.startswith("exception "):
            assert _strip_comment(raw) == " ".join(raw.split()), (
                f"' #' opens a comment, cutting this reason short: {raw}"
            )


def test_the_run_is_weekly() -> None:
    """Declared, not defaulted (#438): the reader's check above skips in CI."""
    assert _named("cadence") == [["weekly"]]


def test_the_window_is_the_owners_slot_in_utc() -> None:
    assert _named("window") == [["Mon", "01:00-03:00"]]


def _assert_quiet_and_outside_the_window(timer: Path) -> None:
    weekday, first, last = _timer_span(timer)
    quiet = [
        (_minutes(q[0].split("-")[0]), _minutes(q[0].split("-")[1]), q[1:]) for q in _named("quiet")
    ]
    assert any(
        start <= first and last <= end and days in ([], [weekday]) for start, end, days in quiet
    ), f"{timer.name} starts {first}-{last} min past midnight, and no quiet line covers it"
    (window,) = _named("window")
    w_start, w_end = (_minutes(t) for t in window[1].split("-"))
    if weekday in (None, window[0]):
        assert last <= w_start or first >= w_end, f"{timer.name} runs inside the window"


def test_the_backup_timer_is_quiet_and_outside_the_window() -> None:
    _assert_quiet_and_outside_the_window(REPO_ROOT / "deploy" / "watcher-backup.timer")


def test_the_disk_gc_timer_is_quiet_and_outside_the_window() -> None:
    """Read from the installed layer: the repo carries no copy of it (#385)."""
    if not _on_host():
        pytest.skip(f"{INSTALLED_UNIT} not present: not a host running the service")
    assert GC_TIMER.is_file(), f"{GC_TIMER} missing: the disk GC isn't installed (#385)"
    # The layer invites an OnCalendar= drop-in; one would move the timer off
    # the file read here, so the quiet line would be checked against nothing.
    assert not GC_TIMER_DROPIN.exists(), f"{GC_TIMER_DROPIN}: re-derive the quiet line from it"
    _assert_quiet_and_outside_the_window(GC_TIMER)


#: The public name a ``health`` line resolves: the nightly backup's GCS upload,
#: the service's one public dependency (``src/ops/backup.py``). Tailnet names
#: keep resolving when tailscaled loses public DNS, so only a public one
#: catches it (#473, CannObserv/provisioner#250).
PUBLIC_NAME = "storage.googleapis.com"
TAILSCALE_DOC = REPO_ROOT / "docs" / "reference" / "tailscale.md"


def test_a_health_line_resolves_a_public_name() -> None:
    """A patch reboot is a tailscaled start, the one that can lose public DNS
    (#473): post-boot polls every ``health`` line, so one must need it. A
    lookup only, with no request: every probe runs it (#423)."""
    lookups = [w for w in _named("health") if w[:2] == ["getent", "ahosts"]]
    assert lookups == [["getent", "ahosts", PUBLIC_NAME, ">/dev/null"]], lookups
    assert "from google.cloud import storage" in (REPO_ROOT / "src/ops/backup.py").read_text()


def test_the_dns_triage_names_the_failure_signature() -> None:
    """The knob's lookup points here; the section reads the two signs."""
    assert "docs/reference/tailscale.md" in KNOB.read_text()
    text = TAILSCALE_DOC.read_text()
    assert "\n## DNS triage\n" in text, "no DNS triage section"
    section = text.split("\n## DNS triage\n", 1)[1].split("\n## ", 1)[0]
    for sign in ("resolvconf=openresolv", "dns-read-os-config-failed", "provisioner#250"):
        assert sign in section, sign


def test_no_knob_command_escalates() -> None:
    commands = [" ".join(words) for words in _named("health") + _named("inflight")]
    assert commands, "the knob declares no command"
    for command in commands:
        for word in ("sudo", "runuser", "pkexec", "doas", "su ", "systemd-run"):
            assert word not in command, f"{word!r} in a knob command: {command}"


def test_inflight_reads_the_queue_from_the_venv() -> None:
    (inflight,) = _named("inflight")
    command = " ".join(inflight)
    assert command == (
        "cd /home/exedev/watcher && WATCHER_ALLOW_PRODUCTION_DB=1 "
        ".venv/bin/python -m src.ops.inflight --env-file /etc/watcher/.env"
    )
    assert (REPO_ROOT / "src" / "ops" / "inflight.py").is_file()


def test_the_backup_stands_in_for_the_watcher_database_alone() -> None:
    assert _named("datastore") == [["postgres", "postgresql@16-main", "watcher"]]
    assert _named("backup") == [["watcher-backup.service", "postgresql@16-main"]]
    unit = (REPO_ROOT / "deploy" / "watcher-backup.service").read_text()
    (start,) = directive_values(unit, "ExecStart")
    assert start.endswith("-m src.ops.backup --database watcher")
    excepted = {words[0] for words in _named("exception")}
    assert {"database:watcher_dev", "database:watcher_test"} <= excepted


@pytest.mark.parametrize(("unit", "user"), [("watcher-backup.service", "watcher_backup")])
def test_each_timer_service_is_an_unprivileged_non_restarter(unit: str, user: str) -> None:
    """The exception is the owner's word; these are the facts it rests on.
    A unit that gains root, or a script that gains ``systemctl``, fails here
    before the knob goes on vouching for it."""
    excepted = {words[0] for words in _named("exception")}
    assert f"not-restarter:{unit}" in excepted
    text = (REPO_ROOT / "deploy" / unit).read_text()
    assert directive_values(text, "User") == [user]
    starts = directive_values(text, "ExecStart")
    assert all(not start.startswith("+") for start in starts), f"{unit}: a root ExecStart"
    # The other Exec lines may run as root, so none of them may start
    # anything either.
    for directive in _OTHER_EXEC:
        for line in directive_values(text, directive):
            assert "systemctl" not in line, f"{unit}: {directive}= calls systemctl"
    for start in starts:
        target = start.split()[0]
        if target.endswith(".sh"):
            source = (REPO_ROOT / "scripts" / Path(target).name).read_text()
        else:
            module = start.split("-m ", 1)[1].split()[0]
            source = (REPO_ROOT / Path(*module.split("."))).with_suffix(".py").read_text()
        assert "systemctl" not in source, f"{unit} runs something that calls systemctl"


def test_the_repo_owns_its_own_tree() -> None:
    assert ["/home/exedev/watcher", "self"] in _named("owner")


def test_the_repo_owns_the_hosts_uv() -> None:
    """The unit runs it and CI pins it (#522), so its upgrade is this repo's (#525).

    Exact paths, never a ``uv*`` glob, which would claim any later tool."""
    uv = Path(unit_uv(UNIT.read_text()))
    owned = {glob for glob, owner in _named("owner") if owner == "self"}
    assert {str(uv.parent / name) for name in UV_BINARIES} <= owned


def test_each_owned_binary_is_on_the_host() -> None:
    """A line that matches nothing is the probe's ``owner:<glob>`` finding (#508),
    which the reader doesn't evaluate."""
    if not _on_host():
        pytest.skip("not the host")
    binaries = [str(p) for p in Path("/usr/local/bin").iterdir() if p.is_file()]
    for glob, _ in _named("owner"):
        if glob.startswith("/usr/local/bin/"):
            # The knob's globs take ``*`` and ``?``, as fnmatch does.
            assert any(fnmatchcase(b, glob) for b in binaries), f"owner {glob}: no such binary"


def test_the_service_is_the_runbook_service() -> None:
    assert _named("service") == [["watcher.service"]]


def test_each_followed_origin_has_a_scoping_pin_file() -> None:
    followed = {words[0] for words in _named("origin") if words[1] == "follow"}
    assert followed == set(FOLLOWED)
    for origin, (name, packages) in FOLLOWED.items():
        stanzas = _pins(PINS / name)
        assert all(s["Pin"] == f"origin {origin}" for s in stanzas), name
        by_package = {s["Package"]: int(s["Pin-Priority"]) for s in stanzas}
        assert by_package.pop("*") < 500, f"{name}: the catch-all must sit below 500"
        assert set(" ".join(by_package).split()) == packages
        assert all(priority > 500 for priority in by_package.values()), name


def test_tailscale_restarts_in_its_own_step() -> None:
    assert ["tailscale", "tailscale-archive-keyring", "tailscale"] in _named("hold")


def test_no_private_name_is_published() -> None:
    assert _named("image-owner") == []
    assert _named("caller") == []


@pytest.mark.parametrize("name", sorted(name for name, _ in FOLLOWED.values()))
def test_installed_pins_match_tracked(name: str) -> None:
    """Gated on the host, not on the file: gating on the file under test would
    pass silently on exactly the host that never received it."""
    if not _on_host():
        pytest.skip(f"{INSTALLED_UNIT} not present: not a host running the service")
    installed = INSTALLED_PINS / name
    hint = f"Install with:\n  sudo install -m 644 {PINS / name} {installed}"
    assert installed.exists(), f"{installed} is missing.\n{hint}"
    assert installed.read_text() == (PINS / name).read_text(), f"{installed} drifted.\n{hint}"
