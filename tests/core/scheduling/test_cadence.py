"""Tests for scheduler — compute next check time from schedule_config."""

import inspect
from datetime import UTC, datetime, timedelta

import pytest

from src.core.scheduling import cadence
from src.core.scheduling.cadence import compute_next_check, parse_interval


class TestParseInterval:
    def test_parse_seconds(self):
        assert parse_interval("30s") == timedelta(seconds=30)

    def test_parse_minutes(self):
        assert parse_interval("15m") == timedelta(minutes=15)

    def test_parse_hours(self):
        assert parse_interval("6h") == timedelta(hours=6)

    def test_parse_days(self):
        assert parse_interval("1d") == timedelta(days=1)

    def test_default_is_daily(self):
        assert parse_interval(None) == timedelta(days=1)

    def test_invalid_raises(self):
        with pytest.raises(ValueError, match="Invalid interval"):
            parse_interval("abc")

    @pytest.mark.parametrize("value", ["1d\n", "\u0661d", "1d ", " 1d"])
    def test_the_whole_string_must_be_ascii_grammar(self, value):
        """#487 CR 1: ``$`` let ``"1d\\n"`` through and ``\\d`` let non-ASCII digits
        through (``int`` parses both). The contract is ``^[0-9]+[smhd]$`` read
        strictly — the same anchoring fix as co-core's ``FINGERPRINT_RE``."""
        with pytest.raises(ValueError, match="Invalid interval"):
            parse_interval(value)

    @pytest.mark.parametrize("value", ["1000000000d", f"{10**40}s", f"{10**40}m"])
    def test_out_of_range_is_invalid_not_overflow(self, value):
        """#487: grammatical but past ``timedelta``'s range. ``OverflowError`` escaped
        the reconcile's ``(TypeError, ValueError)`` guard and failed the
        announcement; as a ``ValueError`` it falls back like any unparseable value."""
        with pytest.raises(ValueError, match="out of range"):
            parse_interval(value)


class TestComputeNextCheck:
    def test_no_previous_check_returns_now(self):
        now = datetime.now(UTC)
        cfg = {"interval": "1h"}
        result = compute_next_check(schedule_config=cfg, last_checked_at=None, now=now)
        assert result <= now

    def test_interval_from_last_check(self):
        now = datetime.now(UTC)
        last = now - timedelta(minutes=30)
        cfg = {"interval": "1h"}
        result = compute_next_check(schedule_config=cfg, last_checked_at=last, now=now)
        expected = last + timedelta(hours=1)
        assert result == expected

    def test_overdue_returns_now(self):
        now = datetime.now(UTC)
        last = now - timedelta(hours=2)
        cfg = {"interval": "1h"}
        result = compute_next_check(schedule_config=cfg, last_checked_at=last, now=now)
        assert result <= now

    def test_default_interval_daily(self):
        now = datetime.now(UTC)
        last = now - timedelta(hours=12)
        result = compute_next_check(schedule_config={}, last_checked_at=last, now=now)
        expected = last + timedelta(days=1)
        assert result == expected

    def test_an_interval_past_year_9999_is_not_due(self):
        """#487: ``2932896d`` parses, but ``last_checked_at + interval`` passes
        ``datetime.max``. Not due — and comparable with an aware ``now``, since a
        naive clamp would only trade the ``OverflowError`` for a ``TypeError``."""
        now = datetime(2026, 12, 6, tzinfo=UTC)
        result = compute_next_check(
            schedule_config={"interval": "2932896d"}, last_checked_at=now, now=now
        )
        assert result.tzinfo is not None
        assert result > now


class TestProfileEvaluationIsGone:
    """#375: Archiver evaluates temporal profiles and announces the result
    (CannObserv/archiver#364, #365), so Watcher no longer can."""

    @pytest.mark.parametrize(
        "name",
        [
            "resolve_effective_interval",
            "evaluate_post_actions",
            "_resolve_single_profile",
            "format_interval",
        ],
    )
    def test_the_profile_evaluator_is_removed(self, name):
        assert not hasattr(cadence, name)

    def test_compute_next_check_takes_no_profile_override(self):
        params = inspect.signature(compute_next_check).parameters
        assert "profiles" not in params
        assert "profile_interval" not in params
