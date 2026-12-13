import pytest
from pydantic import ValidationError

from src.config.parser import AppConfig


def test_valid_minimal_config():
    data = {
        "global": {
            "concurrency_limit": 5,
            "default_timeout_seconds": 10.0,
            "scheduler_mode": "run_once",
            "interval_seconds": 60,
        },
        "checks": [
            {
                "metric_id": "test_metric",
                "ingestor": {"type": "http_api", "url": "http://example.com"},
                "evaluators": [{"type": "threshold", "operator": ">", "value": 100}],
                "alert_policy": {"dedupe_window_seconds": 0},
                "handlers": [{"type": "slack_webhook", "webhook_url_env_key": "TEST_KEY"}],
            }
        ],
    }

    config = AppConfig(**data)
    assert config.global_config.concurrency_limit == 5
    assert len(config.checks) == 1
    assert config.checks[0].ingestor.type == "http_api"


def test_config_missing_required_fields():
    data = {"global": {}}
    with pytest.raises(ValidationError) as exc_info:
        AppConfig(**data)
    assert "checks" in str(exc_info.value)


def test_config_invalid_enum():
    data = {
        "checks": [
            {
                "metric_id": "test",
                "ingestor": {"type": "invalid_type", "url": "http://x.com"},
                "evaluators": [{"type": "threshold", "operator": ">", "value": 1}],
                "handlers": [{"type": "slack_webhook", "webhook_url_env_key": "X"}],
            }
        ]
    }
    with pytest.raises(ValidationError) as exc_info:
        AppConfig(**data)
    assert "invalid_type" in str(exc_info.value)


def test_threshold_evaluator_invalid_operator():
    data = {
        "checks": [
            {
                "metric_id": "t",
                "ingestor": {"type": "http_api", "url": "http://x"},
                "evaluators": [{"type": "threshold", "operator": "INVALID", "value": 1}],
                "handlers": [{"type": "slack_webhook", "webhook_url_env_key": "X"}],
            }
        ]
    }
    with pytest.raises(ValidationError):
        AppConfig(**data)


def test_unknown_alert_policy_key_is_rejected():
    data = {
        "checks": [
            {
                "metric_id": "t",
                "ingestor": {"type": "http_api", "url": "http://x"},
                "evaluators": [{"type": "threshold", "operator": ">", "value": 1}],
                "alert_policy": {"cooldown_seconds": 60},
                "handlers": [{"type": "slack_webhook", "webhook_url_env_key": "X"}],
            }
        ]
    }
    with pytest.raises(ValidationError, match="cooldown_seconds"):
        AppConfig(**data)


@pytest.mark.parametrize("path", ["config.yaml", "infra/config.compose.yaml"])
def test_shipped_configs_are_valid(path: str) -> None:
    from pathlib import Path

    from src.config.parser import load_config

    root = Path(__file__).resolve().parents[2]
    config = load_config(str(root / path))
    assert [c.metric_id for c in config.checks] == ["orders_last_hour", "payment_error_rate"]


def _check_with(evaluator: dict, alert_policy: dict | None = None) -> dict:
    check = {
        "metric_id": "t",
        "ingestor": {"type": "http_api", "url": "http://x"},
        "evaluators": [evaluator],
        "handlers": [{"type": "log"}],
    }
    if alert_policy is not None:
        check["alert_policy"] = alert_policy
    return {"checks": [check]}


def test_list_threshold_with_scalar_operator_is_rejected():
    with pytest.raises(ValidationError, match="single number"):
        AppConfig(**_check_with({"type": "threshold", "operator": ">", "value": [1, 2]}))


def test_dedupe_window_longer_than_a_day_is_rejected():
    with pytest.raises(ValidationError, match="dedupe_window_seconds"):
        AppConfig(**_check_with({"type": "threshold", "operator": ">", "value": 1}, {"dedupe_window_seconds": 90000}))
