# SentinelFlow

[![CI](https://github.com/tryapitsynandrey-web/sentinelflow-business-observability-engine/actions/workflows/ci.yml/badge.svg)](https://github.com/tryapitsynandrey-web/sentinelflow-business-observability-engine/actions/workflows/ci.yml)

SentinelFlow watches business metrics that live behind HTTP APIs: orders in the last hour, payment error rate, queue depth. You describe each check in YAML; the engine fetches the number, compares it with a rule, holds back repeat alerts and sends the rest to a log or to Slack. Every run is counted in Prometheus and, when a collector is configured, traced with OpenTelemetry, so the monitor itself can be monitored.

It is a personal project built to practise the reliability side of analytics work: bounded concurrency, timeouts, circuit breakers, alert deduplication and honest telemetry. It has not run in production.

![Grafana dashboard of the demo stack: checks run, failure share, alerts sent and suppressed, outcomes per minute, p95 latency, time since last success](docs/images/dashboard.png)

*The demo stack over half an hour: one healthy check, one breaching check whose repeat alerts are suppressed for five minutes at a time, and a two-minute outage of the source around 11:24 (failed runs, then skipped runs once the circuit opened; the latency spike is the retries). The tiles count since the last engine restart.*

## How a check runs

```mermaid
flowchart LR
    S[Scheduler<br/>run once or every N s] --> E[Executor<br/>semaphore, per-check timeout<br/>and circuit breaker]
    E --> I[HTTP ingestor<br/>JSON value at json_path]
    I --> V[Evaluators<br/>threshold, freshness]
    V -->|breach| P[Alert policy<br/>dedupe window]
    P -->|new or window passed| H[Handlers<br/>log, Slack]
    P -->|duplicate| X[counted as suppressed]
    E -.-> M[(Prometheus metrics<br/>OTLP traces)]
```

- **Isolation.** Each check runs under its own timeout and circuit breaker; a global semaphore caps how many run at once. A slow or failing API never blocks the other checks, and timeouts count towards opening the breaker.
- **Deduplication.** An alert is identified by metric, evaluator and severity. Repeats inside `dedupe_window_seconds` (up to a day) are counted, not sent; the first alert after the window says how many were held back. If no handler delivers an alert (errors, or a timeout during delivery), the next breach is sent again instead of being suppressed.
- **Telemetry.** Counters for check outcomes and alerts, histograms for check, fetch and dispatch time, a last-success timestamp per check, and a span for every stage.

## Quick start

Needs Python 3.11+.

```bash
python -m venv .venv && source .venv/bin/activate
pip install ".[dev]"

# terminal 1: serve the sample metrics (infra/demo/metrics.json)
make demo-source

# terminal 2: run both checks once
make run
```

`payment_error_rate` is 0.031 against a `> 0.02` rule, so you get one alert as a JSON log line on the `sentinelflow.alerts` logger; `orders_last_hour` (42, alert below 20) passes. In `run_once` mode the process exits after one batch, with code 1 if any check failed, timed out, was skipped or could not deliver its alert, so it can run from cron or CI. The Docker stack below keeps it running so you can watch the metrics.

### Full stack with Prometheus and Grafana

```bash
docker compose -f infra/docker-compose.yml up --build
```

This starts the engine in daemon mode (every 15 s, `infra/config.compose.yaml`), an nginx container serving the sample metrics, Prometheus, an OpenTelemetry collector that prints received spans, and Grafana with the dashboard above at <http://localhost:3000> (anonymous read-only access, ports bound to 127.0.0.1). `docker compose -f infra/docker-compose.yml logs -f otel-collector` shows the traces arriving.

## Configuration

`config.yaml` defines the checks; pydantic validates it on start and rejects unknown keys. Secrets come from the environment or `.env` (see `.env.example`); only `SLACK_WEBHOOK_URL` is read, and only when a check uses the Slack handler.

```yaml
checks:
  - metric_id: "payment_error_rate"
    ingestor:
      type: "http_api"
      url: "http://localhost:8000/metrics.json"
      json_path: "payment_error_rate"   # dot path, list indexes allowed: "data.0.value"
    evaluators:
      - type: "threshold"
        operator: ">"                   # <, <=, >, >=, between ([low, high])
        value: 0.02
        severity: "high"
    alert_policy:
      dedupe_window_seconds: 300
    handlers:
      - type: "log"                     # or: type: "slack_webhook", webhook_url_env_key: "SLACK_WEBHOOK_URL"
    resilience:
      timeout_seconds: 10.0
      circuit_breaker: {enabled: true, failure_threshold: 5, reset_timeout_seconds: 30}
```

The `global` block sets the concurrency limit, `run_once` or `daemon` mode, the polling interval, and the metrics (9108), admin (9109) and OTLP/HTTP (4318) endpoints. Set `tracing_enabled: false` when no collector is running; the local `config.yaml` does.

| Endpoint | Purpose |
|---|---|
| `:9108/metrics` | Prometheus scrape target |
| `:9109/healthz`, `:9109/readyz` | liveness and readiness (not ready while a daemon shuts down) |

Main metrics: `sentinelflow_checks_total{check_id,status}` (started, passed, alerted, failed, timeout, skipped), `sentinelflow_alerts_total{action}` (dispatched, suppressed, failed), `sentinelflow_check_duration_seconds`, `sentinelflow_ingest_duration_seconds`, `sentinelflow_dispatch_duration_seconds`, `sentinelflow_last_success_timestamp`.

## Development

```bash
make check        # ruff, mypy --strict, pytest
make coverage
```

76 tests that need nothing outside the machine: unit tests for evaluators, the alert policy, the executor (concurrency limit, timeouts opening the breaker, redelivery after a failed or timed-out dispatch), the circuit breaker and config validation; integration tests for the HTTP ingestor and Slack handler, including checks that the webhook URL never reaches errors or spans, and one that runs the shipped `config.yaml` against a local HTTP server. Line coverage is 70%; `src/main.py` and the admin server are exercised only by the Docker stack. CI runs the checks on Python 3.11, 3.12 and 3.13 and builds the image.

## Design notes

- **Config is the contract.** Ingestors, evaluators and handlers are looked up by `type` in a small registry, and the YAML schema is a pydantic discriminated union, so a typo fails at start-up rather than at 3 a.m.
- **One dedupe window instead of cooldown plus dedupe.** Two overlapping timers were hard to reason about and only one was ever applied.
- **Alerts are immutable.** `AlertEvent` is a frozen model; the policy returns a copy when it adds the suppressed count. An earlier version edited the event in place and crashed the first time a suppressed alert came back.
- **Secrets stay out of telemetry.** The Slack webhook URL is the credential, so HTTP spans keep only scheme and host, and HTTP errors report the status code rather than the URL.
- **The log handler is a real handler,** not a test double: it lets the demo and CI run without credentials, and its output is structured JSON that a log pipeline can route.

## Limitations

- State is in memory. Restarting the engine resets dedupe windows and circuit breakers, so the first breach after a restart always alerts.
- `freshness` compares against the time of the fetch, not a timestamp from the source, so it cannot yet catch a source that keeps serving old data.
- One ingestor (HTTP + JSON) and two handlers (log, Slack). The Slack handler has its own circuit breaker class, separate from the one the executor uses.
- Latency histograms use the Prometheus default buckets (5, 10, 25, 50 ms and up). For checks that take about 20 ms the p95 is an interpolation inside one bucket, not a precise figure.
- The Slack handler reads the webhook only from `SLACK_WEBHOOK_URL`; `webhook_url_env_key` cannot point at another variable yet.
- The metrics and admin endpoints have no authentication; keep them on a private network.

## Next steps

- Read the event time from the payload (`timestamp_path`) so freshness checks mean something.
- Merge the two circuit breaker implementations after adding failure and recovery tests for the Slack path.
- A rolling z-score evaluator for metrics without a fixed threshold.
- Persist dedupe state (SQLite or Redis) for multi-instance runs.

## License

MIT, see [LICENSE](LICENSE).
