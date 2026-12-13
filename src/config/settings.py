from functools import lru_cache

from pydantic import AnyHttpUrl, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class AppSettings(BaseSettings):
    """Secrets from the environment or .env. Everything else lives in config.yaml."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    slack_webhook_url: AnyHttpUrl | None = None

    @model_validator(mode="after")
    def validate_https(self) -> "AppSettings":
        if self.slack_webhook_url and self.slack_webhook_url.scheme != "https":
            raise ValueError("Slack webhook URL must use HTTPS.")
        return self

    def validate_required_integrations(self, configured_handlers: list[str]) -> list[str]:
        missing = []
        if "slack_webhook" in configured_handlers and not self.slack_webhook_url:
            missing.append("SLACK_WEBHOOK_URL")
        return missing


@lru_cache
def get_settings() -> AppSettings:
    return AppSettings()
