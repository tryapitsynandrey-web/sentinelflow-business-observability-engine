from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.aiohttp_client import AioHttpClientInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from yarl import URL


def redact_url(url: URL) -> str:
    """Slack webhook URLs carry their secret in the path, so HTTP spans keep only scheme, host and port."""
    return str(url.origin())


def instrument_http_client() -> None:
    AioHttpClientInstrumentor().instrument(url_filter=redact_url)


def configure_tracing(service_name: str, otlp_endpoint: str) -> None:
    resource = Resource.create({"service.name": service_name})
    provider = TracerProvider(resource=resource)

    exporter = OTLPSpanExporter(endpoint=f"{otlp_endpoint}/v1/traces")
    processor = BatchSpanProcessor(exporter)
    provider.add_span_processor(processor)

    trace.set_tracer_provider(provider)

    instrument_http_client()


def get_tracer() -> trace.Tracer:
    return trace.get_tracer("sentinelflow")
