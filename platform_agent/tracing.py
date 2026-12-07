"""Langfuse tracing for the LLM side of the agent: optional, off unless both keys are set.

    LANGFUSE_PUBLIC_KEY=pk-lf-...   LANGFUSE_SECRET_KEY=sk-lf-...
    LANGFUSE_BASE_URL=https://cloud.langfuse.com   LANGFUSE_TRACING_ENVIRONMENT=development

Trace shape for one `python -m platform_agent run`:

    run-platform-agent            agent       root: input = spec or description, output = run result
      platform-graph              chain       the LangGraph invocation (Langfuse CallbackHandler)
        intake-agent, ...         agent       one per LangGraph node
          generate-<role>         chain       one model request (retries inside)
            call-openai | call-langfuse-gateway | call-azure-openai     generation (tokens, cost)

Langfuse answers "what did the model see and say, and what did it cost". The OpenTelemetry side
(telemetry.py -> OTel Collector -> Jaeger/Prometheus/Loki) answers "how long did each step take, how
often do runs fail". The two are linked: the root carries the OTel trace id in metadata, and the OTel
root span carries the Langfuse trace id and URL as attributes.
"""

from __future__ import annotations

import os
import re
from contextlib import contextmanager
from typing import Any, Iterator, Optional

TRACE_NAME = "run-platform-agent"
_client = None

_SECRET_PATTERNS = [
    re.compile(r"(?i)((?:api[_-]?key|secret|password|passwd|token|client[_-]?secret)\s*[:=]\s*[\"']?)[A-Za-z0-9_\-./+~]{12,}"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)"),
    re.compile(r"\b(?:sk|pk|rk)[_-](?:live|test|lf)[_-][A-Za-z0-9_\-]{8,}"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}"),
    re.compile(r"(?i)AccountKey=[A-Za-z0-9+/=]{20,}"),
]


def enabled() -> bool:
    if (os.environ.get("LANGFUSE_TRACING_ENABLED") or "true").lower() in ("0", "false", "no"):
        return False
    return bool(os.environ.get("LANGFUSE_PUBLIC_KEY") and os.environ.get("LANGFUSE_SECRET_KEY"))


def environment() -> str:
    return os.environ.get("LANGFUSE_TRACING_ENVIRONMENT") or "development"


def mask_text(text: str) -> str:
    for pat in _SECRET_PATTERNS:
        text = pat.sub(lambda m: (m.group(1) if m.groups() else "") + "[REDACTED]", text)
    return text


def _mask_otel_spans(*, params):
    from langfuse.types import MaskOtelSpansResult, OtelSpanPatch
    patches = {}
    for ident, span in params.spans.items():
        changed = {k: mask_text(v) for k, v in span.attributes.items() if isinstance(v, str) and mask_text(v) != v}
        if changed:
            patches[ident] = OtelSpanPatch(set_attributes=changed)
    return MaskOtelSpansResult(span_patches=patches)


def client():
    global _client
    if _client is None and enabled():
        from langfuse import Langfuse
        _client = Langfuse(environment=environment(), mask_otel_spans=_mask_otel_spans)
    return _client


@contextmanager
def trace_run(run_id: str, llm_kind: str, inputs: dict, otel_trace_id: str = "") -> Iterator[Any]:
    lf = client()
    if lf is None:
        yield None
        return
    from langfuse import propagate_attributes
    with lf.start_as_current_observation(name=TRACE_NAME, as_type="agent", input=inputs,
                                         metadata={"run_id": run_id, "otel_trace_id": otel_trace_id}) as root:
        with propagate_attributes(trace_name=TRACE_NAME, session_id=run_id,
                                  tags=["platform-agent", f"llm-{llm_kind}"]):
            yield root


def trace_url(root) -> str:
    lf = client()
    if lf is None or root is None:
        return ""
    try:
        return lf.get_trace_url(trace_id=root.trace_id) or ""
    except Exception:  # noqa: BLE001 - observability never breaks a run
        return ""


def graph_callbacks() -> Optional[list]:
    if client() is None:
        return None
    from langfuse.langchain import CallbackHandler
    return [CallbackHandler()]


@contextmanager
def llm_request(role: str, payload: dict) -> Iterator[Any]:
    lf = client()
    if lf is None:
        yield None
        return
    with lf.start_as_current_observation(name=f"generate-{role}", as_type="chain",
                                         input={"role": role, "payload": payload}) as obs:
        yield obs


def llm_callbacks() -> Optional[list]:
    return graph_callbacks()


def outside_graph_callbacks(fn, *args: Any, **kwargs: Any) -> Any:
    """Run a LangChain call without inheriting the LangGraph node's callbacks, so the generation nests under
    `generate-<role>` once instead of appearing twice (see the SDLC orchestrator's tracing.py)."""
    import contextvars
    from langchain_core.runnables.config import var_child_runnable_config

    def call():
        var_child_runnable_config.set(None)
        return fn(*args, **kwargs)
    return contextvars.copy_context().run(call)


def event(name: str, level: str = "DEFAULT", **metadata: Any) -> None:
    lf = client()
    if lf is not None:
        lf.create_event(name=name, level=level, metadata=metadata)


def shutdown() -> None:
    if _client is not None:
        try:
            _client.shutdown()
        except Exception:  # noqa: BLE001
            pass
