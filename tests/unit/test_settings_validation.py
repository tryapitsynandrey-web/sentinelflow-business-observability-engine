import pytest
from pydantic import ValidationError

from src.config.settings import AppSettings


def test_missing_slack_webhook_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SLACK_WEBHOOK_URL", raising=False)
    settings = AppSettings(_env_file=None)  # type: ignore[call-arg]

    assert settings.validate_required_integrations(["slack_webhook"]) == ["SLACK_WEBHOOK_URL"]
    assert settings.validate_required_integrations(["log"]) == []


def test_plain_http_webhook_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "http://insecure.com")
    with pytest.raises(ValidationError):
        AppSettings(_env_file=None)  # type: ignore[call-arg]


def test_https_webhook_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://hooks.slack.com/services/test")
    settings = AppSettings(_env_file=None)  # type: ignore[call-arg]

    assert settings.validate_required_integrations(["slack_webhook"]) == []
    assert str(settings.slack_webhook_url) == "https://hooks.slack.com/services/test"


def test_invalid_webhook_error_does_not_echo_the_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.config.settings import get_settings
    from src.utils.exceptions import ConfigError

    monkeypatch.setenv("SLACK_WEBHOOK_URL", "http://hooks.slack.com/services/T000/B000/secret-token")
    get_settings.cache_clear()
    try:
        with pytest.raises(ConfigError, match="must use HTTPS") as exc_info:
            get_settings()
    finally:
        get_settings.cache_clear()

    assert "secret-token" not in str(exc_info.value)
