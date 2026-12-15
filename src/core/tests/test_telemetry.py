from multiprocessing import get_context
from unittest.mock import patch
from uuid import UUID

import sentry_sdk
from flask import Flask
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sentry_sdk.integrations.flask import FlaskIntegration
from sentry_sdk.transport import HttpTransport

from core.config import Config
from core.managers import telemetry_manager


def test_initialize_instruments_flask_requests(monkeypatch):
    endpoint = "http://collector:4318"
    service_name = "custom-core"
    monkeypatch.setattr(Config, "OTEL_EXPORTER_OTLP_ENDPOINT", endpoint)
    monkeypatch.setattr(Config, "OTEL_SERVICE_NAME", service_name)
    exporter = InMemorySpanExporter()
    metric_reader = InMemoryMetricReader()
    app = Flask(__name__)
    app.get("/test")(lambda: "ok")

    with (
        patch.object(telemetry_manager, "OTLPSpanExporter", return_value=exporter) as exporter_factory,
        patch.object(telemetry_manager, "OTLPMetricExporter") as metric_exporter_factory,
        patch.object(telemetry_manager, "BatchSpanProcessor", SimpleSpanProcessor),
        patch.object(telemetry_manager, "PeriodicExportingMetricReader", return_value=metric_reader),
    ):
        telemetry_manager.initialize(app)
        response = app.test_client().get("/test")

    spans = exporter.get_finished_spans()
    assert response.status_code == 200
    assert len(spans) == 1
    span = spans[0]
    assert span.attributes is not None
    assert span.attributes["http.route"] == "/test"
    assert span.resource.attributes["service.name"] == service_name
    instance_id = span.resource.attributes["service.instance.id"]
    assert isinstance(instance_id, str)
    assert UUID(instance_id).version == 4
    assert instance_id != service_name
    exporter_factory.assert_called_once_with(endpoint=f"{endpoint}/v1/traces")
    metric_exporter_factory.assert_called_once_with(endpoint=f"{endpoint}/v1/metrics")
    metrics_data = metric_reader.get_metrics_data()
    assert metrics_data is not None
    assert all(resource.resource.attributes["service.instance.id"] == instance_id for resource in metrics_data.resource_metrics)
    assert any(scope.metrics for resource in metrics_data.resource_metrics for scope in resource.scope_metrics)


def test_sentry_startup(monkeypatch):
    monkeypatch.setenv("TARANIS_CORE_SENTRY_DSN", "https://public@example.invalid/1")
    monkeypatch.setenv("SENTRY_ENABLE_LOGS", "true")
    monkeypatch.setenv("SENTRY_SEND_DEFAULT_PII", "true")
    monkeypatch.setenv("SENTRY_ENABLE_DB_QUERY_SOURCE", "true")

    # Sentry installs process-wide hooks that persist after the client closes.
    process = get_context("spawn").Process(target=_check_sentry_startup)
    process.start()
    process.join(timeout=30)
    if process.is_alive():
        process.kill()
        process.join()
        raise AssertionError("Sentry startup timed out")
    assert process.exitcode == 0


def _check_sentry_startup():
    with patch.object(HttpTransport, "capture_envelope"):
        telemetry_manager.initialize(Flask(__name__))
        assert sentry_sdk.is_initialized()
        with sentry_sdk.get_client() as client:
            assert client.get_integration(FlaskIntegration) is not None
            assert client.options["dsn"] == Config.TARANIS_CORE_SENTRY_DSN
            assert client.options["enable_db_query_source"] is True
            assert client.options["profile_lifecycle"] == "trace"
            assert client.options["data_collection"]["user_info"] is True
            assert client.options["data_collection"]["http_bodies"] == []
