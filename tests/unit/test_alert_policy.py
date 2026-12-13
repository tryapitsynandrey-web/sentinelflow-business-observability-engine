"""Tests for AlertPolicy deduplication."""
from datetime import datetime, timedelta, timezone

import pytest

from src.core.policies import AlertPolicy
from src.models.entities import AlertEvent


def make_alert(severity: str = "high", message: str = "Testing") -> AlertEvent:
    return AlertEvent(
        metric_id="test_metric",
        severity=severity,  # type: ignore[arg-type]
        message=message,
        evaluator_type="test",
        timestamp=datetime.now(timezone.utc),
        context={"value": 10.0},
    )


@pytest.fixture
def policy() -> AlertPolicy:
    return AlertPolicy()


def test_first_alert_is_dispatched_unchanged(policy: AlertPolicy) -> None:
    alert = make_alert()
    assert policy.admit(alert, dedupe_window_seconds=300) == alert


def test_repeat_inside_window_is_suppressed(policy: AlertPolicy) -> None:
    policy.admit(make_alert(), dedupe_window_seconds=300)
    assert policy.admit(make_alert(), dedupe_window_seconds=300) is None


def test_different_severity_has_its_own_window(policy: AlertPolicy) -> None:
    policy.admit(make_alert("high"), dedupe_window_seconds=300)
    assert policy.admit(make_alert("critical"), dedupe_window_seconds=300) is not None


def test_alert_after_window_reports_suppressed_count(policy: AlertPolicy) -> None:
    policy.admit(make_alert(), dedupe_window_seconds=300)
    policy.admit(make_alert(), dedupe_window_seconds=300)
    policy.admit(make_alert(), dedupe_window_seconds=300)
    policy._last_dispatched["test_metric:test:high"] -= timedelta(seconds=301)

    sent = policy.admit(make_alert(message="Still breaching"), dedupe_window_seconds=300)

    assert sent is not None
    assert sent.message == "Still breaching (suppressed 2 times since last alert)"
    assert policy.admit(make_alert(), dedupe_window_seconds=300) is None


def test_zero_window_never_suppresses(policy: AlertPolicy) -> None:
    policy.admit(make_alert(), dedupe_window_seconds=0)
    assert policy.admit(make_alert(), dedupe_window_seconds=0) is not None


def test_purge_old_state(policy: AlertPolicy) -> None:
    policy.admit(make_alert(), dedupe_window_seconds=300)
    assert "test_metric:test:high" in policy._last_dispatched

    policy.purge_old_state(max_age_seconds=0)

    assert policy._last_dispatched == {}
    assert policy._last_seen == {}
