import asyncio
import time
from datetime import UTC, datetime
from typing import Any

from observability.context import span
from observability.metrics import Metrics
from runtime.resilience import CircuitBreakerOpenException, ResilienceManager
from src.config.parser import AppConfig
from src.core.history import ExecutionHistory
from src.core.policies import AlertPolicy
from src.engine.registry import Registry
from src.models.entities import AlertEvent, MetricPayload
from src.utils.logger import get_logger

logger = get_logger(__name__)


class Executor:
    """
    Runs checks with a global concurrency limit, a per-check timeout and circuit
    breaker, and records spans, metrics and an in-memory history for each run.
    """

    def __init__(
        self, concurrency_limit: int, policy: AlertPolicy, metrics: Metrics, resilience: ResilienceManager
    ) -> None:
        self._semaphore = asyncio.Semaphore(concurrency_limit)
        self._policy = policy
        self.history = ExecutionHistory(max_size=100)
        self.metrics = metrics
        self.resilience = resilience

    async def startup(self, config: AppConfig) -> None:
        cfg_dict = config.model_dump(by_alias=True)
        checks: Any = cfg_dict.get("checks", [])
        if not isinstance(checks, list):
            checks = []

        for chk in checks:
            if not isinstance(chk, dict):
                continue

            ing_cfg = chk.get("ingestor")
            if isinstance(ing_cfg, dict):
                i_type = ing_cfg.get("type")
                if isinstance(i_type, str):
                    try:
                        ingestor = Registry.get_ingestor(i_type)
                        if hasattr(ingestor, "startup"):
                            await ingestor.startup()
                    except Exception as e:
                        logger.error(f"Failed to startup ingestor {i_type}", extra={"error": str(e)})

            handlers_cfg = chk.get("handlers", [])
            if isinstance(handlers_cfg, list):
                for h_cfg in handlers_cfg:
                    if isinstance(h_cfg, dict):
                        h_type = h_cfg.get("type")
                        if isinstance(h_type, str):
                            try:
                                handler = Registry.get_handler(h_type)
                                if hasattr(handler, "startup"):
                                    await handler.startup()
                            except Exception as e:
                                logger.error(f"Failed to startup handler {h_type}", extra={"error": str(e)})

    async def shutdown(self, config: AppConfig) -> None:
        cfg_dict = config.model_dump(by_alias=True)
        checks: Any = cfg_dict.get("checks", [])
        if not isinstance(checks, list):
            checks = []

        for chk in checks:
            if not isinstance(chk, dict):
                continue

            ing_cfg = chk.get("ingestor")
            if isinstance(ing_cfg, dict):
                i_type = ing_cfg.get("type")
                if isinstance(i_type, str):
                    try:
                        ingestor = Registry.get_ingestor(i_type)
                        if hasattr(ingestor, "shutdown"):
                            await ingestor.shutdown()
                    except Exception as e:
                        logger.error(f"Failed to shutdown ingestor {i_type}", extra={"error": str(e)})

            handlers_cfg = chk.get("handlers", [])
            if isinstance(handlers_cfg, list):
                for h_cfg in handlers_cfg:
                    if isinstance(h_cfg, dict):
                        h_type = h_cfg.get("type")
                        if isinstance(h_type, str):
                            try:
                                handler = Registry.get_handler(h_type)
                                if hasattr(handler, "shutdown"):
                                    await handler.shutdown()
                            except Exception as e:
                                logger.error(f"Failed to shutdown handler {h_type}", extra={"error": str(e)})

    async def maintenance(self) -> None:
        """Called by the daemon scheduler after each batch; drops dedupe state for alerts not seen for a day."""
        self._policy.purge_old_state()

    async def _execute_single_check(self, check_config: dict[str, Any], scheduler_mode: str) -> bool:
        """Return False if the check timed out, was skipped or could not deliver an alert.

        Ingestion and evaluation errors propagate.
        """
        metric_id = check_config.get("metric_id")
        if not isinstance(metric_id, str) or not metric_id:
            metric_id = "unknown"

        resilience_cfg = check_config.get("resilience", {})
        if not isinstance(resilience_cfg, dict):
            resilience_cfg = {}

        check_resilience = await self.resilience.for_check(metric_id, resilience_cfg)

        async def run_pipeline() -> bool:
            self.metrics.inc_check(metric_id, "started")
            self.metrics.inflight_inc(metric_id)
            context_logger = get_logger(f"{__name__}.{metric_id}")
            start_time = time.perf_counter()

            async with span("check.execute", check_id=metric_id, scheduler_mode=scheduler_mode):
                try:
                    # INGESTION
                    ingestor_cfg = check_config.get("ingestor")
                    if not isinstance(ingestor_cfg, dict):
                        raise ValueError("Missing or invalid 'ingestor' config")

                    ingestor_type = ingestor_cfg.get("type")
                    if not isinstance(ingestor_type, str):
                        raise ValueError("Ingestor 'type' must be a string")

                    ingestor = Registry.get_ingestor(ingestor_type)

                    ingest_start = time.perf_counter()
                    async with span("check.ingest", check_id=metric_id):
                        payload: MetricPayload = await ingestor.fetch(metric_id, ingestor_cfg)
                    self.metrics.observe_ingest(metric_id, time.perf_counter() - ingest_start)

                    # EVALUATION
                    valid_events: list[AlertEvent] = []
                    evaluators_cfg = check_config.get("evaluators")
                    if not isinstance(evaluators_cfg, list):
                        evaluators_cfg = []

                    async with span("check.evaluate", check_id=metric_id):
                        for eval_cfg in evaluators_cfg:
                            if not isinstance(eval_cfg, dict):
                                continue
                            eval_type = eval_cfg.get("type")
                            if not isinstance(eval_type, str):
                                continue

                            evaluator = Registry.get_evaluator(eval_type)
                            event = evaluator.evaluate(payload, eval_cfg)
                            if event:
                                valid_events.append(event)

                    if not valid_events:
                        duration = time.perf_counter() - start_time
                        context_logger.info(
                            "Check passed.", extra={"check_id": metric_id, "duration_ms": duration * 1000}
                        )
                        await self.history.add_result(metric_id, True, duration * 1000)
                        self.metrics.observe_check_duration(metric_id, duration)
                        self.metrics.inc_check(metric_id, "passed")
                        self.metrics.record_success(metric_id, datetime.now(UTC).timestamp())
                        return True

                    # POLICY + DISPATCH
                    policy_cfg = check_config.get("alert_policy", {})
                    if not isinstance(policy_cfg, dict):
                        policy_cfg = {}

                    dedupe = int(policy_cfg.get("dedupe_window_seconds", 3600))

                    handlers_cfg = check_config.get("handlers", [])
                    if not isinstance(handlers_cfg, list):
                        handlers_cfg = []

                    all_delivered = True
                    for raw_event in valid_events:
                        alert_event = self._policy.admit(raw_event, dedupe)
                        if alert_event is None:
                            context_logger.info("Alert suppressed by policy.", extra={"check_id": metric_id})
                            self.metrics.inc_alert(
                                metric_id, raw_event.evaluator_type, raw_event.severity, "suppressed"
                            )
                            continue

                        dispatch_tasks = []
                        for handler_cfg in handlers_cfg:
                            if not isinstance(handler_cfg, dict):
                                continue
                            handler_type = handler_cfg.get("type")
                            if not isinstance(handler_type, str):
                                continue

                            async def run_dispatch(h: Any, evt: AlertEvent, cfg: dict[str, Any], h_type: str) -> None:
                                d_start = time.perf_counter()
                                async with span("check.dispatch", check_id=metric_id, handler=h_type):
                                    await h.dispatch(evt, cfg)
                                self.metrics.observe_dispatch(metric_id, h_type, time.perf_counter() - d_start)
                                self.metrics.inc_alert(metric_id, evt.evaluator_type, evt.severity, "dispatched")

                            handler = Registry.get_handler(handler_type)
                            dispatch_tasks.append(run_dispatch(handler, alert_event, handler_cfg, handler_type))

                        delivered = False
                        try:
                            results = await asyncio.gather(*dispatch_tasks, return_exceptions=True)
                            delivered = any(not isinstance(res, Exception) for res in results)
                        finally:
                            # Also runs when a timeout cancels the dispatch: an undelivered alert must not
                            # hold the dedupe window, or the next breach would be suppressed.
                            if not delivered:
                                self._policy.forget(raw_event)
                                all_delivered = False
                        for res in results:
                            if isinstance(res, Exception):
                                self.metrics.inc_alert(
                                    metric_id, alert_event.evaluator_type, alert_event.severity, "failed"
                                )
                                err_code = getattr(res, "error_code", "UNKNOWN_ERROR")
                                context_logger.error(
                                    "Handler dispatch failed.",
                                    extra={
                                        "check_id": metric_id,
                                        "error": str(res),
                                        "error_code": err_code,
                                        "duration_ms": (time.perf_counter() - start_time) * 1000,
                                    },
                                )

                    duration = time.perf_counter() - start_time
                    context_logger.info(
                        "Check completed with alerts.", extra={"check_id": metric_id, "duration_ms": duration * 1000}
                    )
                    await self.history.add_result(metric_id, all_delivered, duration * 1000)
                    self.metrics.observe_check_duration(metric_id, duration)
                    self.metrics.inc_check(metric_id, "alerted")
                    self.metrics.record_success(metric_id, datetime.now(UTC).timestamp())
                    return all_delivered

                except asyncio.CancelledError:
                    # Timeouts arrive here as cancellation; the caller records them once as "timeout".
                    context_logger.warning("Check cancelled.", extra={"check_id": metric_id})
                    raise

                except Exception as e:
                    duration = time.perf_counter() - start_time

                    err_code = getattr(e, "error_code", "EXECUTION_ERROR")
                    context_logger.error(
                        "Execution failed.",
                        extra={
                            "check_id": metric_id,
                            "duration_ms": duration * 1000,
                            "error_code": err_code,
                            "error": str(e),
                        },
                    )
                    await self.history.add_result(metric_id, False, duration * 1000)
                    self.metrics.observe_check_duration(metric_id, duration)
                    self.metrics.inc_check(metric_id, "failed")
                    raise
                finally:
                    self.metrics.inflight_dec(metric_id)

        start_outer = time.perf_counter()
        try:
            ok = await check_resilience.execute(run_pipeline)
        except CircuitBreakerOpenException:
            get_logger(f"{__name__}.{metric_id}").warning(
                "Check skipped: circuit open.",
                extra={"check_id": metric_id, "error_code": "CIRCUIT_OPEN", "status": "skipped"},
            )
            await self.history.add_result(metric_id, False, 0.0)
            self.metrics.inc_check(metric_id, "skipped")
            return False
        except TimeoutError:
            duration_outer = time.perf_counter() - start_outer
            get_logger(f"{__name__}.{metric_id}").error(
                "Check timed out.",
                extra={"check_id": metric_id, "duration_ms": duration_outer * 1000, "error_code": "TIMEOUT"},
            )
            await self.history.add_result(metric_id, False, duration_outer * 1000)
            self.metrics.inc_check(metric_id, "timeout")
            self.metrics.observe_check_duration(metric_id, duration_outer)
            return False
        return ok

    async def execute_batch(self, config: AppConfig) -> int:
        """Run every check once; return how many failed, timed out, were skipped or left an alert undelivered."""

        cfg_dict = config.model_dump(by_alias=True)
        checks: Any = cfg_dict.get("checks", [])
        if not isinstance(checks, list):
            checks = []

        global_cfg: Any = cfg_dict.get("global", {})
        if not isinstance(global_cfg, dict):
            global_cfg = {}

        scheduler_mode = str(global_cfg.get("scheduler_mode", "run_once"))

        async def _bounded_execute(check_cfg: dict[str, Any]) -> bool:
            async with self._semaphore:
                return await self._execute_single_check(check_cfg, scheduler_mode)

        tasks = [_bounded_execute(chk) for chk in checks]

        start_batch = time.perf_counter()
        logger.info(f"Starting batch execution of {len(tasks)} checks...")

        try:
            results = await asyncio.gather(*tasks, return_exceptions=True)
            for res in results:
                if isinstance(res, Exception):
                    logger.error("A check in the batch failed.", exc_info=res)

        except asyncio.CancelledError:
            logger.warning("Batch execution cancelled.")
            raise

        duration = (time.perf_counter() - start_batch) * 1000
        failed = sum(1 for res in results if res is not True)
        logger.info(
            "Batch execution completed.",
            extra={"duration_ms": duration, "tasks": len(tasks), "failed": failed},
        )
        return failed
