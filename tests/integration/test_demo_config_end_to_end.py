"""Runs the shipped demo config against a local HTTP server: real ingestor, evaluator, policy and log handler."""

import logging
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from observability.metrics import Metrics
from runtime.resilience import ResilienceManager
from src.config.parser import load_config
from src.core.policies import AlertPolicy
from src.engine.executor import Executor

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.asyncio
async def test_demo_config_alerts_once_on_the_breaching_metric(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    demo_json = (ROOT / "infra" / "demo" / "metrics.json").read_text()

    async def metrics_json(_: web.Request) -> web.Response:
        return web.Response(text=demo_json, content_type="application/json")

    app = web.Application()
    app.router.add_get("/metrics.json", metrics_json)
    async with TestServer(app) as server:
        config_text = (
            (ROOT / "config.yaml").read_text().replace("http://localhost:8000", str(server.make_url("")).rstrip("/"))
        )
        config_path = tmp_path / "config.yaml"
        config_path.write_text(config_text)
        config = load_config(str(config_path))

        executor = Executor(
            concurrency_limit=config.global_config.concurrency_limit,
            policy=AlertPolicy(),
            metrics=Metrics(),
            resilience=ResilienceManager(),
        )
        with caplog.at_level(logging.WARNING, logger="sentinelflow.alerts"):
            await executor.execute_batch(config)
            await executor.execute_batch(config)

    alerts = [r for r in caplog.records if r.name == "sentinelflow.alerts"]
    assert len(alerts) == 1
    assert alerts[0].check_id == "payment_error_rate"  # type: ignore[attr-defined]
    assert "0.031" in alerts[0].getMessage()
    for check_id in ("orders_last_hour", "payment_error_rate"):
        assert [r["success"] for r in await executor.history.get_recent(check_id)] == [True, True]
