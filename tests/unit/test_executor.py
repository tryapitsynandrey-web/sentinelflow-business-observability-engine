"""Tests for Executor using raw dict configs to bypass AppConfig validation."""
import pytest
import asyncio
from typing import Any, Dict
from unittest.mock import AsyncMock, MagicMock

from src.engine.executor import Executor
from src.core.policies import AlertPolicy
from observability.metrics import Metrics
from runtime.resilience import ResilienceManager
from src.engine.registry import Registry
from tests.fixtures.dummy import DummyIngestor, DummyEvaluator, DummyHandler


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
    check_config: Dict[str, Any] = {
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

    check_config: Dict[str, Any] = {
        "metric_id": "fail_ingest_test",
        "ingestor": {"type": "dummy_api"},
        "evaluators": [{"type": "dummy_eval"}],
        "handlers": [{"type": "dummy_webhook"}],
    }

    # Should raise because ingestion fails and is not caught by gather
    with pytest.raises(Exception):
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

    check_config: Dict[str, Any] = {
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

    def __init__(self, checks: list[Dict[str, Any]]) -> None:
        self._data = {"global": {"scheduler_mode": "run_once"}, "checks": checks}

    def model_dump(self, by_alias: bool = False) -> Dict[str, Any]:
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
    checks: list[Dict[str, Any]] = [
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
    check_config: Dict[str, Any] = {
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
