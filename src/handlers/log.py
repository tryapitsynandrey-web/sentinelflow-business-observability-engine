from typing import Any, Dict

from src.interfaces.handler import BaseHandler
from src.models.entities import AlertEvent
from src.utils.logger import get_logger

logger = get_logger("sentinelflow.alerts")


class LogHandler(BaseHandler[Dict[str, Any]]):
    """Writes the alert as a structured log line. Needs no credentials, so the demo runs anywhere."""

    async def dispatch(self, event: AlertEvent, config: Dict[str, Any]) -> None:
        logger.warning(
            event.message,
            extra={
                "check_id": event.metric_id,
                "evaluator": event.evaluator_type,
                "severity": event.severity,
                "alert_context": event.context,
            },
        )
