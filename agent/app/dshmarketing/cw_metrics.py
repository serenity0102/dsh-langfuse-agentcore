"""Agent metrics -> AgentCore Observability (CloudWatch OTLP metrics, queried with PromQL). CW_OBSERVABILITY=on only.

Single source: the DSH notification stream (same one DshEventSpans / the plugin consume) + the invocation itself.
Path: private MeterProvider -> OTLP/HTTP protobuf -> 127.0.0.1 relay (cw_observability) -> SigV4 `monitoring` ->
https://monitoring.<region>.amazonaws.com/v1/metrics. Never the global ADOT MeterProvider (ADOT keeps its own
`awsemf` default untouched), never Langfuse (no OTLP metrics ingest there).

CloudWatch stores OTLP metrics in its OpenTelemetry metrics store: query them with PromQL (Query Studio, or
POST /api/v1/query), not ListMetrics / classic namespaces. Temporality is DELTA on purpose: every microVM reports the
same resource identity, so cumulative series of concurrent/consecutive sessions would interleave; delta points add up
correctly with `sum_over_time`. Labels are low-cardinality only (never session/trace ids or prompts).

Catalog (instrument, unit, labels):
  dsh.agent.invocations           Counter    {invocation}  finish_reason, tracing.mode, error.type (errors only)
  dsh.agent.invocation.duration   Histogram  s             finish_reason, tracing.mode
  dsh.agent.turn.steps            Histogram  {step}        finish_reason (DSH turn/end reason)
  dsh.agent.tool.calls            Counter    {call}        gen_ai.tool.name, error=true|false
  dsh.agent.tool.duration         Histogram  s             gen_ai.tool.name
  dsh.agent.llm.attempt_failures  Counter    {attempt}     gen_ai.request.model, error.type
  dsh.agent.llm.cache.tokens      Counter    {token}       gen_ai.request.model,
                                                           gen_ai.token.type=cache_read|cache_creation
  dsh.agent.job.duration          Histogram  s             job.kind, job.status
  dsh.observability.export.errors Counter    {error}       signal=traces|metrics (relay errors, incl. partial rejects)
Not emitted: context size (request/context only carries the static contextWindow). gen_ai.client.* come from the plugin.
"""

from __future__ import annotations

import logging
import re
import threading
import time

import cw_observability

log = logging.getLogger("dsh-agent.metrics")

EXPORT_INTERVAL_MS = 10_000  # demo-friendly; CloudWatch recommends 60 s for production (cost)
_SAFE = re.compile(r"^[A-Za-z0-9_.:/-]{1,64}$")

_lock = threading.Lock()
_provider = None
_instruments: dict | None = None
_initialized = False  # set once, success or not (a failed start is not retried per invocation)


def _label(value, default: str = "unknown") -> str:
    """Low-cardinality label value: short identifiers only, anything else collapses to `default`."""
    return value if isinstance(value, str) and _SAFE.match(value) else default


def _setup() -> dict | None:
    """Create the private pipeline once (lazy: the relay starts with the first invocation). None when disabled."""
    global _provider, _instruments, _initialized
    if not cw_observability.ENABLED:
        return None
    with _lock:
        if _initialized:
            return _instruments
        _initialized = True
        try:
            from opentelemetry.exporter.otlp.proto.http import Compression
            from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
            from opentelemetry.sdk.metrics import (Counter, Histogram, MeterProvider, ObservableCounter,
                                                   ObservableGauge, ObservableUpDownCounter, UpDownCounter)
            from opentelemetry.sdk.metrics.export import AggregationTemporality, PeriodicExportingMetricReader
            from opentelemetry.sdk.metrics.view import ExponentialBucketHistogramAggregation
            from opentelemetry.sdk.resources import Resource

            delta, cumulative = AggregationTemporality.DELTA, AggregationTemporality.CUMULATIVE
            exporter = OTLPMetricExporter(
                endpoint=cw_observability.metrics_endpoint(),  # loopback relay; it re-signs, headers are not forwarded
                headers={"Content-Type": "application/x-protobuf"},
                compression=Compression.NoCompression,  # the relay forwards the body without Content-Encoding
                timeout=5,  # also bounds the per-invocation force_flush (retries stop at the deadline)
                max_export_batch_size=1000,  # CloudWatch: at most 1,000 data points per request
                # Explicit, so ADOT's OTEL_EXPORTER_OTLP_METRICS_* defaults in os.environ never apply here.
                preferred_temporality={Counter: delta, Histogram: delta, ObservableCounter: delta,
                                       UpDownCounter: cumulative, ObservableUpDownCounter: cumulative,
                                       ObservableGauge: cumulative},
                preferred_aggregation={Histogram: ExponentialBucketHistogramAggregation()},
            )
            reader = PeriodicExportingMetricReader(exporter, export_interval_millis=EXPORT_INTERVAL_MS)
            # Resource.create reads OTEL_RESOURCE_ATTRIBUTES injected by AgentCore (service.name, cloud.resource_id).
            _provider = MeterProvider(resource=Resource.create(), metric_readers=[reader])
            meter = _provider.get_meter("dsh-agent.metrics", "1.0.0")
            _instruments = {
                "invocations": meter.create_counter("dsh.agent.invocations", "{invocation}", "Agent invocations"),
                "invocation_duration": meter.create_histogram("dsh.agent.invocation.duration", "s",
                                                              "Invocation wall time (DSH run)"),
                "turn_steps": meter.create_histogram("dsh.agent.turn.steps", "{step}", "ReAct steps per DSH turn"),
                "tool_calls": meter.create_counter("dsh.agent.tool.calls", "{call}", "Tool calls by tool and outcome"),
                "tool_duration": meter.create_histogram("dsh.agent.tool.duration", "s",
                                                        "Tool call -> tool result wall time"),
                "attempt_failures": meter.create_counter("dsh.agent.llm.attempt_failures", "{attempt}",
                                                         "Failed model attempts (DSH assistant/attempt)"),
                "cache_tokens": meter.create_counter("dsh.agent.llm.cache.tokens", "{token}",
                                                     "Prompt-cache tokens per model call"),
                "job_duration": meter.create_histogram("dsh.agent.job.duration", "s",
                                                       "DSH background job wall time (job/settled)"),
            }
            meter.create_observable_counter(
                "dsh.observability.export.errors", [_export_errors], "{error}",
                "AgentCore Observability relay forward errors (HTTP errors and OTLP partial rejections)")
            log.info("Agent metrics -> %s (OTLP delta, every %d s)", "relay /v1/metrics", EXPORT_INTERVAL_MS // 1000)
        except Exception:  # noqa: BLE001 - metrics must never affect the agent
            log.exception("Agent metrics pipeline failed to start; metrics disabled")
            _instruments = None
        return _instruments


def _export_errors(_options):
    from opentelemetry.metrics import Observation

    errors = cw_observability.relay_errors() or {}
    return [Observation(n, {"signal": signal}) for signal, n in errors.items()]


def force_flush() -> None:
    """Export now: AgentCore may freeze the microVM once the response is sent."""
    if _provider is not None:
        try:
            _provider.force_flush(timeout_millis=5_000)
        except Exception:  # noqa: BLE001
            log.debug("metrics flush failed", exc_info=True)


class InvocationMetrics:
    """Per invocation: consume DSH notifications, record on the fly; `finish()` records the invocation + flushes."""

    def __init__(self, *, model: str, tracing_mode: str) -> None:
        self._m = _setup()
        self._model = model
        self._mode = tracing_mode
        self._started = time.monotonic()
        self._tools: dict[str, tuple[str, float]] = {}  # callId -> (tool name, start)
        self._steps: dict[tuple, int] = {}  # (dsh session, turn) -> step/start count

    def on_notification(self, notification) -> None:
        if self._m is None or notification.method != "session.event":
            return
        try:
            payload = notification.payload or {}
            event = payload.get("event") or {}
            self._handle(payload.get("sessionId"), event.get("type"), event.get("data") or {})
        except Exception:  # noqa: BLE001 - never affect the run
            log.debug("metric mapping failed", exc_info=True)

    def _handle(self, session, kind, data: dict) -> None:
        m = self._m
        if kind == "step/start":
            key = (session, data.get("turn"))
            self._steps[key] = self._steps.get(key, 0) + 1
        elif kind == "turn/end":
            steps = self._steps.pop((session, data.get("turn")), 0)
            reason = data.get("reason") or {}
            m["turn_steps"].record(steps, {"finish_reason": _label(reason.get("kind"))})
        elif kind == "tool/call":
            self._tools[str(data.get("callId"))] = (_label(data.get("name")), time.monotonic())
        elif kind == "tool/result":
            message = data.get("message") or {}
            name, start = self._tools.pop(str(message.get("toolCallId")), ("unknown", None))
            m["tool_calls"].add(1, {"gen_ai.tool.name": name, "error": "true" if message.get("isError") else "false"})
            if start is not None:
                m["tool_duration"].record(time.monotonic() - start, {"gen_ai.tool.name": name})
        elif kind == "assistant/message":
            usage = data.get("usage") or {}
            model = _label(((data.get("message") or {}).get("source") or {}).get("model"), self._model)
            for key, token_type in (("cacheReadTokens", "cache_read"), ("cacheWriteTokens", "cache_creation")):
                value = usage.get(key)
                if isinstance(value, (int, float)) and value > 0:
                    m["cache_tokens"].add(int(value), {"gen_ai.request.model": model, "gen_ai.token.type": token_type})
        elif kind == "assistant/attempt":
            error = data.get("error")
            error = error if isinstance(error, dict) else {}
            error_type = error.get("kind") or error.get("code") or error.get("name")
            m["attempt_failures"].add(1, {"gen_ai.request.model": self._model, "error.type": _label(error_type)})
        elif kind == "job/settled":
            started, finished = data.get("startedAt"), data.get("finishedAt")
            if isinstance(started, (int, float)) and isinstance(finished, (int, float)) and finished >= started:
                labels = {"job.kind": _label(data.get("kind")), "job.status": _label(data.get("status"))}
                m["job_duration"].record((finished - started) / 1000.0, labels)

    def finish(self, *, finish_reason: str | None, error: Exception | None = None) -> None:
        if self._m is None:
            return
        try:
            for name, _start in self._tools.values():  # call without result (aborted run)
                self._m["tool_calls"].add(1, {"gen_ai.tool.name": name, "error": "true"})
            self._tools.clear()
            labels = {"finish_reason": _label(finish_reason), "tracing.mode": self._mode}
            self._m["invocation_duration"].record(time.monotonic() - self._started, labels)
            if error is not None:
                labels["error.type"] = type(error).__name__
            self._m["invocations"].add(1, labels)
        except Exception:  # noqa: BLE001
            log.debug("invocation metrics failed", exc_info=True)
        force_flush()
