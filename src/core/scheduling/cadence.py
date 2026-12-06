"""Cadence engine — interval parsing and next-check computation.

Temporal-profile evaluation (``resolve_effective_interval``, the per-type
resolvers, ``evaluate_post_actions``) and ``format_interval``, which rendered a
profile cadence, were removed in F2 (#375): Archiver evaluates profiles and
announces the resulting interval (CannObserv/archiver#364, #365).
``validate_optional_schedule_config``, the API's write-boundary check, went
with ``/api/v1`` (#378); the reconcile validates what Archiver announces.
"""

import re
from datetime import UTC, datetime, timedelta

DEFAULT_INTERVAL = timedelta(days=1)
# ASCII digits, whole string (#487): `$` admits a trailing newline and `\d` any
# Unicode digit, both of which `int` would then parse. Use with `fullmatch`.
INTERVAL_PATTERN = re.compile(r"([0-9]+)([smhd])")
INTERVAL_UNITS = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}


def parse_interval(value: str | None) -> timedelta:
    """Parse a human-readable interval string to timedelta.

    Supported: '30s', '15m', '6h', '1d'. Returns daily default for None.

    Raises ``ValueError`` for any other string, including a grammatical amount
    past ``timedelta``'s range (#487): the reconcile treats both alike, so an
    absurd announced interval gets the default cadence, not "never". A non-string
    raises ``TypeError``, which the reconcile also catches.
    """
    if value is None:
        return DEFAULT_INTERVAL
    match = INTERVAL_PATTERN.fullmatch(value)
    if not match:
        raise ValueError(f"Invalid interval: {value!r}. Use format like '30s', '15m', '6h', '1d'.")
    amount = int(match.group(1))
    unit = INTERVAL_UNITS[match.group(2)]
    try:
        return timedelta(**{unit: amount})
    except OverflowError as e:
        raise ValueError(f"Interval out of range: {value!r}.") from e


def compute_next_check(
    schedule_config: dict,
    last_checked_at: datetime | None,
    now: datetime | None = None,
) -> datetime:
    """Compute when a watch should next be checked: ``last_checked_at`` plus the
    config's interval, clamped to ``now`` when overdue or never checked.

    A sum past year 9999 is never due (#487): it clamps to an *aware*
    ``datetime.max``, since a naive one would raise ``TypeError`` against ``now``.
    """
    now = now or datetime.now(UTC)
    interval = parse_interval(schedule_config.get("interval"))
    if last_checked_at is None:
        return now
    try:
        next_due = last_checked_at + interval
    except OverflowError:
        return datetime.max.replace(tzinfo=UTC)
    if next_due <= now:
        return now
    return next_due
