import argparse
import asyncio
import signal
import sys
from typing import Any, NoReturn

from src.config.parser import AppConfig, load_config
from src.core.policies import AlertPolicy
from src.engine.executor import Executor
from src.engine.scheduler import Scheduler
from src.utils.exceptions import ConfigError
from src.utils.logger import configure_logging, get_logger

logger = get_logger("sentinelflow")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="SentinelFlow Observability Engine")
    parser.add_argument(
        "--config",
        type=str,
        default="config.yaml",
        help="Path to YAML configuration file",
    )
    return parser.parse_args()


async def async_main() -> int:
    args = parse_args()

    try:
        logger.info("Loading configuration...", extra={"config_path": args.config})
        config: AppConfig = load_config(args.config)
    except ConfigError as e:
        logger.error(str(e))
        return 1

    from src.config.settings import get_settings

    try:
        settings = get_settings()
    except ConfigError as e:
        logger.error(str(e))
        return 1

    cfg_dict = config.model_dump(by_alias=True)
    checks: list[dict[str, Any]] = cfg_dict.get("checks", []) if isinstance(cfg_dict.get("checks"), list) else []
    configured_handlers: set[str] = set()
    for chk in checks:
        if not isinstance(chk, dict):
            continue
        handlers_cfg = chk.get("handlers", [])
        if isinstance(handlers_cfg, list):
            for h in handlers_cfg:
                if isinstance(h, dict):
                    h_type = h.get("type")
                    if isinstance(h_type, str):
                        configured_handlers.add(h_type)

    missing_vars = settings.validate_required_integrations(list(configured_handlers))

    if missing_vars:
        logger.error(
            "Configuration incomplete.", extra={"error_code": "CONFIGURATION_INCOMPLETE", "missing": missing_vars}
        )
        return 1

    from observability.metrics import Metrics, start_metrics_server
    from observability.tracing import configure_tracing
    from runtime.admin_server import start_admin_server
    from runtime.readiness import Readiness
    from runtime.resilience import ResilienceManager

    global_cfg = config.global_config
    concurrency_limit: int = global_cfg.concurrency_limit
    scheduler_mode: str = global_cfg.scheduler_mode
    obs_cfg = global_cfg.observability

    if obs_cfg.tracing_enabled:
        configure_tracing(obs_cfg.service_name, obs_cfg.otlp_endpoint)

    metrics_client = Metrics()
    if obs_cfg.metrics_enabled:
        start_metrics_server(obs_cfg.metrics_port)

    readiness = Readiness()
    admin_runner = None

    try:
        admin_runner = await start_admin_server(obs_cfg.admin_port, readiness)
    except Exception as e:
        logger.error(f"Failed to start admin server: {e}")

    policy = AlertPolicy()
    resilience_manager = ResilienceManager()
    executor = Executor(
        concurrency_limit=concurrency_limit, policy=policy, metrics=metrics_client, resilience=resilience_manager
    )
    scheduler = Scheduler(executor=executor)

    shutdown_event = asyncio.Event()

    def _handle_signal() -> None:
        logger.info("Shutdown signal received.")
        shutdown_event.set()

    loop = asyncio.get_running_loop()

    # Register graceful shutdown signals (Unix only)
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _handle_signal)
        except NotImplementedError:
            pass  # add_signal_handler is not available on Windows

    exit_code = 0
    try:
        await executor.startup(config)
        readiness.set_ready()

        if scheduler_mode == "run_once":
            failed = await scheduler.run_once(config)
            if failed:
                # Non-zero exit so cron or CI notices that checks did not run cleanly.
                logger.error("Checks did not complete.", extra={"failed": failed})
                exit_code = 1

        elif scheduler_mode == "daemon":
            daemon_task = asyncio.create_task(scheduler.run_daemon(config))
            stop_task = asyncio.create_task(shutdown_event.wait())
            await asyncio.wait({daemon_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
            readiness.set_not_ready("Shutting down")

            if daemon_task.done():
                # The scheduler loop only ends on cancellation; anything else is a crash.
                stop_task.cancel()
                daemon_task.result()
            else:
                logger.info("Cancelling daemon scheduler...")
                daemon_task.cancel()
                try:
                    await daemon_task
                except asyncio.CancelledError:
                    logger.info("Daemon task cancelled successfully.")

        else:
            logger.error(
                "Invalid scheduler_mode detected.",
                extra={"scheduler_mode": scheduler_mode},
            )
            return 1

    except asyncio.CancelledError:
        logger.info("Application cancelled.")
    except Exception:
        logger.exception("Fatal application error.")
        return 1
    finally:
        try:
            await executor.shutdown(config)
            if admin_runner:
                await admin_runner.cleanup()
        except Exception:
            logger.exception("Error executing graceful shutdown routines.")

    logger.info("Application shutdown complete.")
    return exit_code


def main() -> NoReturn:
    configure_logging()

    try:
        exit_code = asyncio.run(async_main())
        sys.exit(exit_code)
    except KeyboardInterrupt:
        logger.info("KeyboardInterrupt received.")
        sys.exit(0)


if __name__ == "__main__":
    main()
