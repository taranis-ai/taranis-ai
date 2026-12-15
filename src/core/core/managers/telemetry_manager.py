import logging
from uuid import uuid4

import sentry_sdk
from flask import Flask
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.flask import FlaskInstrumentor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import SERVICE_NAME, Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from sentry_sdk.integrations.logging import LoggingIntegration

from core.config import Config


def initialize(app: Flask):
    _initialize_sentry()
    _initialize_opentelemetry(app)


def _initialize_sentry():
    if not (dsn := Config.TARANIS_CORE_SENTRY_DSN):
        return

    sentry_sdk.init(
        dsn=dsn,
        traces_sample_rate=1.0,
        profile_session_sample_rate=1.0,
        profile_lifecycle="trace",
        integrations=[LoggingIntegration(level=logging.INFO if Config.SENTRY_ENABLE_LOGS else None, event_level=logging.ERROR)],
        enable_db_query_source=Config.SENTRY_ENABLE_DB_QUERY_SOURCE,
        data_collection={
            "user_info": Config.SENTRY_SEND_DEFAULT_PII,
            "cookies": {"mode": "off"},
            "http_headers": {"request": {"mode": "off"}},
            "url_query_params": {"mode": "off"},
            "http_bodies": [],
            "stack_frame_variables": False,
            "database_query_data": False,
            "queues": False,
            "gen_ai": {"inputs": False, "outputs": False},
            "mcp": {"inputs": False, "outputs": False},
            "graphql": {"document": False, "variables": False},
        },
    )


def _initialize_opentelemetry(app: Flask):
    if not (endpoint := Config.OTEL_EXPORTER_OTLP_ENDPOINT):
        return

    service_name = Config.OTEL_SERVICE_NAME
    resource = Resource.create({SERVICE_NAME: service_name, "service.instance.id": str(uuid4())})
    tracer_provider = TracerProvider(resource=resource)
    tracer_provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=f"{endpoint}/v1/traces")))
    meter_provider = MeterProvider(
        resource=resource,
        metric_readers=[
            PeriodicExportingMetricReader(
                OTLPMetricExporter(endpoint=f"{endpoint}/v1/metrics"),
                export_interval_millis=Config.OTEL_METRIC_EXPORT_INTERVAL,
            )
        ],
    )
    FlaskInstrumentor().instrument_app(app, tracer_provider=tracer_provider, meter_provider=meter_provider)
