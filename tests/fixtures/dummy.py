import asyncio
from datetime import UTC, datetime
from typing import Any

from src.interfaces.evaluator import BaseEvaluator
from src.interfaces.handler import BaseHandler
from src.interfaces.ingestor import BaseIngestor
from src.models.entities import AlertEvent, MetricPayload


class DummyIngestor(BaseIngestor[dict[str, Any]]):
    def __init__(self) -> None:
        self.should_fail: bool = False
        self.return_value: float = 42.0
        self.delay: float = 0.0

    async def fetch(self, metric_id: str, config: dict[str, Any]) -> MetricPayload:
        if self.delay > 0:
            await asyncio.sleep(self.delay)
        if self.should_fail:
            raise ValueError("Simulated ingestion error")
        return MetricPayload(
            metric_id=metric_id,
            timestamp=datetime.now(UTC),
            value=self.return_value,
            raw_data={},
        )


class DummyEvaluator(BaseEvaluator[dict[str, Any]]):
    def __init__(self) -> None:
        self.should_breach: bool = False
        self.should_fail: bool = False
        self.severity: str = "high"

    def evaluate(self, payload: MetricPayload, config: dict[str, Any]) -> AlertEvent | None:
        if self.should_fail:
            raise RuntimeError("Simulated evaluator error")

        if self.should_breach:
            return AlertEvent(
                metric_id=payload.metric_id,
                evaluator_type="dummy",
                severity="high",
                message="Simulated breach",
                timestamp=datetime.now(UTC),
                context={"value": payload.value},
            )
        return None


class DummyHandler(BaseHandler[dict[str, Any]]):
    def __init__(self) -> None:
        self.should_fail: bool = False
        self.delay: float = 0.0
        self.dispatched_alerts: list[AlertEvent] = []

    async def dispatch(self, event: AlertEvent, config: dict[str, Any]) -> None:
        if self.delay > 0:
            await asyncio.sleep(self.delay)
        if self.should_fail:
            raise ConnectionError("Simulated dispatch error")
        self.dispatched_alerts.append(event)
