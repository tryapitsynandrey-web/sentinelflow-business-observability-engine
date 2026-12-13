import asyncio

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from observability.context import span


@pytest.mark.asyncio
async def test_span_records_name_and_attributes(finished_spans: InMemorySpanExporter) -> None:
    async with span("check.ingest", check_id="orders", skipped=None):
        await asyncio.sleep(0)

    (recorded,) = finished_spans.get_finished_spans()
    assert recorded.name == "check.ingest"
    assert recorded.attributes == {"check_id": "orders"}


@pytest.mark.asyncio
async def test_nested_spans_share_a_trace(finished_spans: InMemorySpanExporter) -> None:
    async with span("check.execute"):
        async with span("check.evaluate"):
            pass

    inner, outer = finished_spans.get_finished_spans()
    assert inner.context.trace_id == outer.context.trace_id
    assert inner.parent is not None and inner.parent.span_id == outer.context.span_id


@pytest.mark.asyncio
async def test_http_spans_do_not_record_the_url_path(finished_spans: InMemorySpanExporter) -> None:
    import aiohttp
    from aiohttp import web
    from aiohttp.test_utils import TestServer
    from opentelemetry.instrumentation.aiohttp_client import AioHttpClientInstrumentor

    from observability.tracing import instrument_http_client

    async def ok(_: web.Request) -> web.Response:
        return web.Response(text="ok")

    app = web.Application()
    app.router.add_post("/services/T000/B000/secret-token", ok)
    instrument_http_client()
    try:
        async with TestServer(app) as server, aiohttp.ClientSession() as session:
            async with session.post(server.make_url("/services/T000/B000/secret-token")) as response:
                assert response.status == 200
    finally:
        AioHttpClientInstrumentor().uninstrument()

    spans = finished_spans.get_finished_spans()
    assert spans, "the instrumented request produced no span"
    recorded = " ".join(str(v) for s in spans for v in (s.attributes or {}).values()) + " ".join(s.name for s in spans)
    assert "secret-token" not in recorded
    assert "127.0.0.1" in recorded
