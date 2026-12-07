"""OpenTelemetry for the agent itself: traces, metrics and logs over OTLP. Optional, off by default.

Turn it on by pointing the agent at an OpenTelemetry Collector:

    OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318      # the collector's OTLP/HTTP port
    OTEL_SERVICE_NAME=platform-agent                       # optional
    OTEL_RESOURCE_ATTRIBUTES=deployment.environment=dev    # optional, standard OTel variable

The collector fans out: traces -> Jaeger, metrics -> Prometheus, logs -> Loki, all viewed in Grafana.
The same collector config is used locally (observability/local) and in AKS (the platform's otel-collector
Argo CD app), so the agent and the services it deploys are observed the same way.

What is emitted:
  traces   one root span per run (`platform-agent.run`) and one child per LangGraph node (`node.<name>`),
           with run id, service name, LLM kind and the Langfuse trace id/URL as attributes.
  metrics  platform_agent_runs_total{status}, platform_agent_node_duration_seconds{node,status},
           platform_agent_checks_total{check,result}, platform_agent_llm_tokens_total{role,provider,type},
           platform_agent_llm_calls_total{role,provider}
  logs     the agent's Python logging records, stamped with the active trace and span ids
           (so Grafana can jump from a Loki log line to the Jaeger trace).

Everything here degrades to no-ops when the endpoint is unset or the SDK is missing.
"""

from __future__ import annotations

import logging
import os
from contextlib import contextmanager
from typing import Any, Iterator, Optional

log = logging.getLogger("platform_agent")

_state: dict[str, Any] = {"ready": False, "tracer": None, "meter_provider": None, "tracer_provider": None,
                          "logger_provider": None, "instruments": {}}


def enabled() -> bool:
    return bool(os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") or os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"))


def setup() -> bool:
    """Create the providers once. Uses its own (non-global) providers so it never interferes with
    Langfuse's OpenTelemetry pipeline, which runs side by side in the same process."""
    if _state["ready"]:
        return _state["tracer"] is not None
    _state["ready"] = True
    if not enabled():
        return False
    try:
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
    except ImportError:
        log.warning("OTEL_EXPORTER_OTLP_ENDPOINT is set but opentelemetry-sdk is not installed; telemetry off")
        return False
    from . import __version__
    resource = Resource.create({"service.name": os.environ.get("OTEL_SERVICE_NAME", "platform-agent"),
                                "service.version": __version__})
    tp = TracerProvider(resource=resource)
    tp.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    reader = PeriodicExportingMetricReader(OTLPMetricExporter(), export_interval_millis=10000)
    mp = MeterProvider(resource=resource, metric_readers=[reader])
    _state.update(tracer_provider=tp, tracer=tp.get_tracer("platform_agent"), meter_provider=mp)
    meter = mp.get_meter("platform_agent")
    _state["instruments"] = {
        "runs": meter.create_counter("platform_agent_runs", unit="1", description="Agent runs by final status"),
        "node": meter.create_histogram("platform_agent_node_duration", unit="s",
                                       description="Duration of each LangGraph node"),
        "checks": meter.create_counter("platform_agent_checks", unit="1",
                                       description="Validation checks by name and result"),
        "tokens": meter.create_counter("platform_agent_llm_tokens", unit="1", description="LLM tokens"),
        "llm_calls": meter.create_counter("platform_agent_llm_calls", unit="1", description="LLM calls"),
    }
    _setup_logs(resource)
    return True


def _setup_logs(resource) -> None:
    try:
        from opentelemetry.sdk.logs import LoggerProvider
        from opentelemetry.sdk.logs.export import BatchLogRecordProcessor
        from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
    except ImportError:          # older SDKs keep logs under a private module; logs are optional
        return
    lp = LoggerProvider(resource=resource)
    lp.add_log_record_processor(BatchLogRecordProcessor(OTLPLogExporter()))
    _state["logger_provider"] = lp
    logging.getLogger("platform_agent").addHandler(_OTelLogHandler(lp.get_logger("platform_agent")))


class _OTelLogHandler(logging.Handler):
    """Bridges Python logging to the OTel logs pipeline (the current span's context is attached)."""

    def __init__(self, otel_logger) -> None:
        super().__init__(level=logging.INFO)
        self.otel_logger = otel_logger

    def emit(self, record: logging.LogRecord) -> None:
        try:
            from opentelemetry.logs import SeverityNumber
            sev = {logging.DEBUG: SeverityNumber.DEBUG, logging.INFO: SeverityNumber.INFO,
                   logging.WARNING: SeverityNumber.WARN, logging.ERROR: SeverityNumber.ERROR}.get(
                record.levelno, SeverityNumber.INFO)
            attrs = {k: v for k, v in getattr(record, "otel", {}).items() if isinstance(v, (str, int, float, bool))}
            attrs["code.function"] = record.funcName
            self.otel_logger.emit(severity_number=sev, severity_text=record.levelname,
                                  body=record.getMessage(), attributes=attrs)
        except Exception:  # noqa: BLE001 - logging must never raise
            pass


@contextmanager
def span(name: str, **attributes: Any) -> Iterator[Optional[Any]]:
    tracer = _state["tracer"]
    if tracer is None:
        yield None
        return
    with tracer.start_as_current_span(name, attributes={k: v for k, v in attributes.items() if v is not None}) as s:
        yield s


def trace_id_hex(s) -> str:
    if s is None:
        return ""
    return format(s.get_span_context().trace_id, "032x")


def set_attributes(s, **attributes: Any) -> None:
    if s is not None:
        for k, v in attributes.items():
            if isinstance(v, (str, int, float, bool)) and v != "":
                s.set_attribute(k, v)


def mark_error(s, message: str) -> None:
    if s is not None:
        from opentelemetry.trace import Status, StatusCode
        s.set_status(Status(StatusCode.ERROR, message[:200]))


def _inst(name: str):
    return _state["instruments"].get(name)


def record_run(status: str) -> None:
    if _inst("runs"):
        _inst("runs").add(1, {"status": status})


def record_node(node: str, status: str, seconds: float) -> None:
    if _inst("node"):
        _inst("node").record(seconds, {"node": node, "status": status})


def record_check(check: str, result: str) -> None:
    if _inst("checks"):
        _inst("checks").add(1, {"check": check, "result": result})


def record_llm(role: str, provider: str, usage: Optional[dict]) -> None:
    if _inst("llm_calls"):
        _inst("llm_calls").add(1, {"role": role, "provider": provider})
    if _inst("tokens") and usage:
        for kind in ("input_tokens", "output_tokens"):
            if usage.get(kind):
                _inst("tokens").add(usage[kind], {"role": role, "provider": provider, "type": kind.split("_")[0]})


def shutdown() -> None:
    for key in ("tracer_provider", "meter_provider", "logger_provider"):
        provider = _state.get(key)
        if provider is not None:
            try:
                provider.shutdown()
            except Exception:  # noqa: BLE001
                pass
