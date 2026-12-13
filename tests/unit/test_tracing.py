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
