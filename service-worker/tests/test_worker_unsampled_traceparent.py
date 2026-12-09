"""Unsampled SQS traceparents stay the parent of worker-process.

A traceparent whose flags are ``00`` is a real trace that the caller chose not
to sample. The worker must still run the job on that trace and must not swap
in a new sampled trace. The default SDK sampler does not export that child, so
one test reads the live span context. A second test forces the span to be
recorded so the remote parent span id is visible.
"""

import json
from unittest.mock import MagicMock, patch

from opentelemetry import context as otel_context
from opentelemetry import trace as otel_trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.sdk.trace.sampling import ALWAYS_ON

from worker_app.worker import handle_message


def _message(traceparent: str, job_id: str, s3_key: str) -> dict:
    body = json.dumps(
        {
            "s3_key": s3_key,
            "idempotency_key": job_id,
            "uploaded_at": "2024-06-13T00:00:00+00:00",
        }
    )
    return {
        "Body": body,
        "MessageAttributes": {
            "traceparent": {"StringValue": traceparent, "DataType": "String"},
        },
    }


def test_unsampled_traceparent_does_not_start_a_new_sampled_trace():
    """Flag 00 keeps the worker on the caller's trace and still processes the job.

    Under the SDK default sampler the child is not exported. A handler that
    dropped this header would export a new sampled root on some other trace id.
    """
    trace_id_hex = "ab00c0de11e50000a11c0de00ff1ce00"
    parent_span_hex = "0a11c0de00ff1ce0"
    traceparent = f"00-{trace_id_hex}-{parent_span_hex}-00"
    expected_trace_id = int(trace_id_hex, 16)
    expected_parent_span_id = int(parent_span_hex, 16)
    job_id = "job-unsampled-traceparent"
    s3_key = "reports/unsampled-traceparent.txt"

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("test-worker-unsampled-traceparent")
    seen: dict = {}

    def capture(*_args, **_kwargs):
        current = otel_trace.get_current_span().get_span_context()
        seen["context"] = current

    token = otel_context.attach(otel_context.Context())
    try:
        with patch("worker_app.worker.trace.get_tracer", return_value=tracer), patch(
            "worker_app.worker.get_dynamodb_resource"
        ) as dynamo, patch(
            "worker_app.worker.try_claim_job", return_value="claimed"
        ), patch(
            "worker_app.worker.process_job_body", side_effect=capture
        ) as proc:
            table = MagicMock()
            dynamo.return_value.Table.return_value = table
            handle_message(_message(traceparent, job_id, s3_key))
            proc.assert_called_once_with(job_id, s3_key, table)
            leftover = otel_trace.get_current_span().get_span_context()
    finally:
        otel_context.detach(token)
        provider.shutdown()

    current = seen["context"]
    assert current.is_valid
    assert current.is_remote is False
    assert current.trace_id == expected_trace_id
    assert current.span_id != expected_parent_span_id
    assert current.trace_flags.sampled is False

    assert leftover.is_valid is False
    assert leftover.trace_id == 0

    for span in exporter.get_finished_spans():
        assert span.name == "worker-process"
        assert span.context.trace_id == expected_trace_id
        assert span.context.trace_flags.sampled is False


def test_unsampled_traceparent_is_the_remote_parent_span():
    """The worker-process parent span id is the unsampled traceparent's span id.

    ALWAYS_ON is only here so the SDK exports the span. The parent flags stay
    unsampled; this does not assert that the child itself is unsampled.
    """
    trace_id_hex = "ab00c0de11e50000a11c0de00ff1ce01"
    parent_span_hex = "0a11c0de00ff1ce1"
    traceparent = f"00-{trace_id_hex}-{parent_span_hex}-00"
    expected_trace_id = int(trace_id_hex, 16)
    expected_parent_span_id = int(parent_span_hex, 16)
    job_id = "job-unsampled-parent-link"
    s3_key = "reports/unsampled-parent-link.txt"

    exporter = InMemorySpanExporter()
    provider = TracerProvider(sampler=ALWAYS_ON)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("test-worker-unsampled-parent-link")

    token = otel_context.attach(otel_context.Context())
    try:
        with patch("worker_app.worker.trace.get_tracer", return_value=tracer), patch(
            "worker_app.worker.get_dynamodb_resource"
        ) as dynamo, patch(
            "worker_app.worker.try_claim_job", return_value="claimed"
        ), patch("worker_app.worker.process_job_body") as proc:
            table = MagicMock()
            dynamo.return_value.Table.return_value = table
            handle_message(_message(traceparent, job_id, s3_key))
            proc.assert_called_once_with(job_id, s3_key, table)
            leftover = otel_trace.get_current_span().get_span_context()
    finally:
        otel_context.detach(token)
        provider.shutdown()

    assert leftover.is_valid is False
    assert leftover.trace_id == 0

    spans = exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]
    assert span.name == "worker-process"
    assert span.context.trace_id == expected_trace_id
    assert span.context.is_remote is False
    assert span.context.span_id != expected_parent_span_id
    parent = span.parent
    assert parent is not None
    assert parent.is_remote is True
    assert parent.trace_id == expected_trace_id
    assert parent.span_id == expected_parent_span_id
    assert parent.trace_flags.sampled is False
