"""Spec-invalid SQS traceparents must not block the job or join that trace.

W3C forbids a trace-id of all zeros and forbids version ``ff``. Both strings
are non-empty, so the worker still hands them to the propagator. They must
not become the parent of ``worker-process``, and the job must still run.
"""

import json
from unittest.mock import MagicMock, patch

from opentelemetry import context as otel_context
from opentelemetry import trace as otel_trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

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


def _assert_invalid_header_starts_a_new_root(
    traceparent: str,
    *,
    forbidden_trace_id: int,
    forbidden_span_id: int,
    job_id: str,
    s3_key: str,
) -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("test-worker-invalid-traceparent")
    seen: dict = {}

    def capture(*_args, **_kwargs):
        seen["context"] = otel_trace.get_current_span().get_span_context()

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
    assert current.trace_id != 0
    assert current.trace_id != forbidden_trace_id
    assert current.span_id != forbidden_span_id
    assert current.trace_flags.sampled is True

    assert leftover.is_valid is False
    assert leftover.trace_id == 0

    spans = exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]
    assert span.name == "worker-process"
    assert span.context.trace_id == current.trace_id
    assert span.context.is_remote is False
    assert span.context.trace_flags.sampled is True
    assert span.parent is None


def test_all_zero_trace_id_does_not_parent_worker_process():
    """A zero trace-id is invalid and must not replace a normal worker root.

    The header is still non-empty, so dropping the job or raising would leave
    a valid document stuck on the queue.
    """
    span_hex = "0ff1ce00a11c0de3"
    traceparent = f"00-{'0' * 32}-{span_hex}-01"
    _assert_invalid_header_starts_a_new_root(
        traceparent,
        forbidden_trace_id=0,
        forbidden_span_id=int(span_hex, 16),
        job_id="job-invalid-zero-trace",
        s3_key="reports/invalid-zero-trace.txt",
    )


def test_forbidden_traceparent_version_does_not_parent_worker_process():
    """Version ``ff`` is reserved and must not be parsed as a remote parent.

    Joining that trace id would attach the document to a header the spec says
    to ignore. The job still has to be processed.
    """
    trace_hex = "a11c0ffe11e50000a11c0de00ff1ceff"
    span_hex = "0ff1ce00a11c0de2"
    traceparent = f"ff-{trace_hex}-{span_hex}-01"
    _assert_invalid_header_starts_a_new_root(
        traceparent,
        forbidden_trace_id=int(trace_hex, 16),
        forbidden_span_id=int(span_hex, 16),
        job_id="job-invalid-ff-traceparent",
        s3_key="reports/invalid-ff-traceparent.txt",
    )
