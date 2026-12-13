"""Tests for Executor using raw dict configs to bypass AppConfig validation."""

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from observability.metrics import Metrics
from runtime.resilience import ResilienceManager
from src.core.policies import AlertPolicy
from src.engine.executor import Executor
from src.engine.registry import Registry
from tests.fixtures.dummy import DummyEvaluator, DummyHandler, DummyIngestor


@pytest.fixture
def base_components() -> tuple[Executor, AlertPolicy, Metrics, ResilienceManager]:
    policy = AlertPolicy()
    metrics = Metrics()
    resilience_manager = ResilienceManager()

    executor = Executor(
        concurrency_limit=5,
        policy=policy,
        metrics=metrics,
        resilience=resilience_manager,
    )
    return executor, policy, metrics, resilience_manager


@pytest.fixture(autouse=True)
def inject_dummies() -> None:
    Registry.register_ingestor("dummy_api", DummyIngestor)
    Registry.register_evaluator("dummy_eval", DummyEvaluator)
    Registry.register_handler("dummy_webhook", DummyHandler)


@pytest.mark.asyncio
async def test_executor_successful_check(
    base_components: tuple[Executor, AlertPolicy, Metrics, ResilienceManager],
) -> None:
    executor, policy, metrics, resilience = base_components

    # Use raw dict to bypass AppConfig's strict schema validation.
    # Executor._execute_single_check works with Dict[str, Any] directly.
    check_config: dict[str, Any] = {
        "metric_id": "success_test",
        "ingestor": {"type": "dummy_api"},
        "evaluators": [{"type": "dummy_eval"}],
        "handlers": [{"type": "dummy_webhook"}],
        "resilience": {"timeout_seconds": 5.0},
    }

    await executor._execute_single_check(check_config, "run_once")

    # Verify history recorded the check
    recent = await executor.history.get_recent("success_test")
    assert len(recent) >= 1
    assert recent[-1]["success"] is True


@pytest.mark.asyncio
async def test_executor_ingestion_failure(
    base_components: tuple[Executor, AlertPolicy, Metrics, ResilienceManager],
) -> None:
    executor, policy, metrics, resilience = base_components

    # Pre-configure the dummy ingestor to fail
    ingestor = Registry.get_ingestor("dummy_api")
    assert isinstance(ingestor, DummyIngestor)
    ingestor.should_fail = True

    check_config: dict[str, Any] = {
        "metric_id": "fail_ingest_test",
        "ingestor": {"type": "dummy_api"},
        "evaluators": [{"type": "dummy_eval"}],
        "handlers": [{"type": "dummy_webhook"}],
    }

    # Should raise because ingestion fails and is not caught by gather
    with pytest.raises(ValueError, match="Simulated ingestion error"):
        await executor._execute_single_check(check_config, "run_once")

    # Reset state
    ingestor.should_fail = False


@pytest.mark.asyncio
async def test_executor_timeout_behavior(
    base_components: tuple[Executor, AlertPolicy, Metrics, ResilienceManager],
) -> None:
    executor, _, _, _ = base_components

    # Pre-configure the dummy ingestor to be slow
    ingestor = Registry.get_ingestor("dummy_api")
    assert isinstance(ingestor, DummyIngestor)
    ingestor.delay = 5.0

    check_config: dict[str, Any] = {
        "metric_id": "timeout_test",
        "ingestor": {"type": "dummy_api"},
        "evaluators": [{"type": "dummy_eval"}],
        "handlers": [{"type": "dummy_webhook"}],
        "resilience": {"timeout_seconds": 0.1},
    }

    # Should not raise — timeout is caught internally
    await executor._execute_single_check(check_config, "run_once")

    # Verify timeout was recorded
    recent = await executor.history.get_recent("timeout_test")
    assert len(recent) >= 1
    assert recent[-1]["success"] is False

    # Reset state
    ingestor.delay = 0.0


class _BatchConfig:
    """Stands in for AppConfig: execute_batch only reads model_dump()."""

    def __init__(self, checks: list[dict[str, Any]]) -> None:
        self._data = {"global": {"scheduler_mode": "run_once"}, "checks": checks}

    def model_dump(self, by_alias: bool = False) -> dict[str, Any]:
        return self._data


@pytest.mark.asyncio
async def test_batch_respects_concurrency_limit() -> None:
    executor = Executor(
        concurrency_limit=2,
        policy=AlertPolicy(),
        metrics=Metrics(),
        resilience=ResilienceManager(),
    )
    ingestor = Registry.get_ingestor("dummy_api")
    assert isinstance(ingestor, DummyIngestor)
    ingestor.delay = 0.1
    checks: list[dict[str, Any]] = [
        {
            "metric_id": f"concurrency_{i}",
            "ingestor": {"type": "dummy_api"},
            "evaluators": [{"type": "dummy_eval"}],
            "handlers": [{"type": "dummy_webhook"}],
        }
        for i in range(6)
    ]

    loop = asyncio.get_running_loop()
    started = loop.time()
    try:
        await executor.execute_batch(_BatchConfig(checks))  # type: ignore[arg-type]
    finally:
        ingestor.delay = 0.0
    elapsed = loop.time() - started

    # 6 checks x 0.1 s with 2 slots: three waves, not one and not six.
    assert 0.3 <= elapsed < 0.55


@pytest.mark.asyncio
async def test_repeated_breach_is_dispatched_once_inside_dedupe_window(
    base_components: tuple[Executor, AlertPolicy, Metrics, ResilienceManager],
) -> None:
    executor, _, _, _ = base_components
    evaluator = Registry.get_evaluator("dummy_eval")
    handler = Registry.get_handler("dummy_webhook")
    assert isinstance(evaluator, DummyEvaluator) and isinstance(handler, DummyHandler)
    evaluator.should_breach = True
    handler.dispatched_alerts.clear()
    check_config: dict[str, Any] = {
        "metric_id": "dedupe_test",
        "ingestor": {"type": "dummy_api"},
        "evaluators": [{"type": "dummy_eval"}],
        "alert_policy": {"dedupe_window_seconds": 3600},
        "handlers": [{"type": "dummy_webhook"}],
    }

    try:
        for _ in range(3):
            await executor._execute_single_check(check_config, "daemon")
    finally:
        evaluator.should_breach = False

    assert len(handler.dispatched_alerts) == 1
    recent = await executor.history.get_recent("dedupe_test")
    assert [r["success"] for r in recent] == [True, True, True]


@pytest.mark.asyncio
async def test_maintenance_drops_dedupe_state_older_than_a_day(
    base_components: tuple[Executor, AlertPolicy, Metrics, ResilienceManager],
) -> None:
    executor, policy, _, _ = base_components
    policy._last_seen["old:test:high"] = datetime.now(UTC) - timedelta(days=2)
    policy._last_dispatched["old:test:high"] = datetime.now(UTC) - timedelta(days=2)
    policy._last_seen["fresh:test:high"] = datetime.now(UTC)

    await executor.maintenance()

    assert list(policy._last_seen) == ["fresh:test:high"]
    assert "old:test:high" not in policy._last_dispatched


def _status_count(check_id: str, status: str) -> float:
    from prometheus_client import REGISTRY

    return REGISTRY.get_sample_value("sentinelflow_checks_total", {"check_id": check_id, "status": status}) or 0.0


@pytest.mark.asyncio
async def test_repeated_timeouts_open_the_circuit_and_later_runs_are_skipped(
    base_components: tuple[Executor, AlertPolicy, Metrics, ResilienceManager],
) -> None:
    executor, _, _, _ = base_components
    ingestor = Registry.get_ingestor("dummy_api")
    assert isinstance(ingestor, DummyIngestor)
    check_config: dict[str, Any] = {
        "metric_id": "breaker_timeout_test",
        "ingestor": {"type": "dummy_api"},
        "evaluators": [{"type": "dummy_eval"}],
        "handlers": [{"type": "dummy_webhook"}],
        "resilience": {
            "timeout_seconds": 0.05,
            "circuit_breaker": {"enabled": True, "failure_threshold": 2, "reset_timeout_seconds": 60},
        },
    }

    ingestor.delay = 0.5
    try:
        for _ in range(3):
            await executor._execute_single_check(check_config, "daemon")
    finally:
        ingestor.delay = 0.0

    assert _status_count("breaker_timeout_test", "timeout") == 2
    assert _status_count("breaker_timeout_test", "skipped") == 1
    assert _status_count("breaker_timeout_test", "cancelled") == 0
    assert [r["success"] for r in await executor.history.get_recent("breaker_timeout_test")] == [False] * 3


@pytest.mark.asyncio
async def test_undelivered_alert_is_sent_again_on_the_next_breach(
    base_components: tuple[Executor, AlertPolicy, Metrics, ResilienceManager],
) -> None:
    executor, _, _, _ = base_components
    evaluator = Registry.get_evaluator("dummy_eval")
    handler = Registry.get_handler("dummy_webhook")
    assert isinstance(evaluator, DummyEvaluator) and isinstance(handler, DummyHandler)
    handler.dispatched_alerts.clear()
    check_config: dict[str, Any] = {
        "metric_id": "redeliver_test",
        "ingestor": {"type": "dummy_api"},
        "evaluators": [{"type": "dummy_eval"}],
        "alert_policy": {"dedupe_window_seconds": 3600},
        "handlers": [{"type": "dummy_webhook"}],
    }

    evaluator.should_breach = True
    try:
        handler.should_fail = True
        await executor._execute_single_check(check_config, "daemon")
        handler.should_fail = False
        await executor._execute_single_check(check_config, "daemon")
        await executor._execute_single_check(check_config, "daemon")
    finally:
        evaluator.should_breach = False
        handler.should_fail = False

    # Run 1 failed to deliver, run 2 delivers, run 3 is a duplicate.
    assert len(handler.dispatched_alerts) == 1
    assert _status_count("redeliver_test", "passed") == 0


@pytest.mark.asyncio
async def test_batch_returns_the_number_of_checks_that_did_not_complete() -> None:
    executor = Executor(concurrency_limit=4, policy=AlertPolicy(), metrics=Metrics(), resilience=ResilienceManager())
    ingestor = Registry.get_ingestor("dummy_api")
    assert isinstance(ingestor, DummyIngestor)
    ok = {
        "ingestor": {"type": "dummy_api"},
        "evaluators": [{"type": "dummy_eval"}],
        "handlers": [{"type": "dummy_webhook"}],
    }

    assert await executor.execute_batch(_BatchConfig([{**ok, "metric_id": "batch_ok"}])) == 0  # type: ignore[arg-type]

    ingestor.should_fail = True
    try:
        failed = await executor.execute_batch(_BatchConfig([{**ok, "metric_id": "batch_fail"}]))  # type: ignore[arg-type]
    finally:
        ingestor.should_fail = False
    assert failed == 1


def _breaching_check(metric_id: str, timeout: float = 5.0) -> dict[str, Any]:
    return {
        "metric_id": metric_id,
        "ingestor": {"type": "dummy_api"},
        "evaluators": [{"type": "dummy_eval"}],
        "alert_policy": {"dedupe_window_seconds": 3600},
        "handlers": [{"type": "dummy_webhook"}],
        "resilience": {"timeout_seconds": timeout},
    }


@pytest.mark.asyncio
async def test_alert_cut_off_by_a_timeout_is_retried_on_the_next_breach(
    base_components: tuple[Executor, AlertPolicy, Metrics, ResilienceManager],
) -> None:
    executor, _, _, _ = base_components
    evaluator = Registry.get_evaluator("dummy_eval")
    handler = Registry.get_handler("dummy_webhook")
    assert isinstance(evaluator, DummyEvaluator) and isinstance(handler, DummyHandler)
    handler.dispatched_alerts.clear()

    evaluator.should_breach = True
    try:
        handler.delay = 0.5
        assert await executor._execute_single_check(_breaching_check("stalled_dispatch", 0.05), "daemon") is False
        handler.delay = 0.0
        assert await executor._execute_single_check(_breaching_check("stalled_dispatch", 0.05), "daemon") is True
    finally:
        evaluator.should_breach = False
        handler.delay = 0.0

    assert len(handler.dispatched_alerts) == 1


@pytest.mark.asyncio
async def test_check_whose_alert_was_not_delivered_counts_as_not_completed(
    base_components: tuple[Executor, AlertPolicy, Metrics, ResilienceManager],
) -> None:
    executor, _, _, _ = base_components
    evaluator = Registry.get_evaluator("dummy_eval")
    handler = Registry.get_handler("dummy_webhook")
    assert isinstance(evaluator, DummyEvaluator) and isinstance(handler, DummyHandler)

    evaluator.should_breach = True
    handler.should_fail = True
    try:
        failed = await executor.execute_batch(_BatchConfig([_breaching_check("undelivered_batch")]))  # type: ignore[arg-type]
    finally:
        evaluator.should_breach = False
        handler.should_fail = False

    assert failed == 1
    assert [r["success"] for r in await executor.history.get_recent("undelivered_batch")] == [False]
