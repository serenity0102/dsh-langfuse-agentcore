"""Dual export: every span from the container goes to BOTH Langfuse and AgentCore Observability (CloudWatch).

Switch: env CW_OBSERVABILITY=on|off (default on). `off` => the Dockerfile ENTRYPOINT (otel-switch.sh) drops
`opentelemetry-instrument` and this module does nothing: exactly the pre-ADOT behaviour (Langfuse plugin only).

  span source                          -> AgentCore Observability              -> Langfuse
  Python (ADOT auto-instrumentation)      ADOT's own X-Ray/CloudWatch export      install_python_langfuse_export()
  DSH Node (@loongsuite/dsh-plugin)       cw-export glue -> relay here -> X-Ray   the plugin's own exporter (unchanged)

The same span objects are exported twice (same trace/span ids), never re-created. Session correlation: every span
carries `session.id` (AgentCore convention) and `langfuse.session.id` + `langfuse.trace.tags`: Python spans via
SessionAttributes (below), Node spans via the langfuse-attrs glue. Python and DSH spans are separate traces of the
same session: the plugin starts its ENTRY span from ROOT_CONTEXT and DSH has no trace-context propagation.

Relay: 127.0.0.1-only OTLP/HTTP receiver (random port, random per-process token known only to the dsh child and this
process) that SigV4-signs (service `xray` / `monitoring`) with the execution-role credentials and forwards the
unmodified protobuf to the X-Ray OTLP endpoint (with AgentCore's span-destination headers) or the CloudWatch OTLP
metrics endpoint (DSH plugin GenAI metrics + cw_metrics.py). Node never sees AWS signing code or new dependencies.
A 200 response is decoded for OTLP partial-success rejections, which count as errors.

`child_env()` also scrubs what ADOT adds to os.environ (PYTHONPATH with its sitecustomize, OTEL_* defaults) from the
dsh child, so neither the Node plugin, the `credential_process` helper nor the agent's bash tool inherit it.
"""

from __future__ import annotations

import hmac
import logging
import os
import secrets
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from opentelemetry.sdk.trace import SpanProcessor  # opentelemetry-sdk: dependency of langfuse and ADOT

log = logging.getLogger("dsh-agent.cw")

MODE = os.environ.get("CW_OBSERVABILITY", "on").strip().lower()
if MODE not in ("on", "off"):
    log.warning("Unknown CW_OBSERVABILITY=%r (expected on|off); AgentCore Observability export disabled", MODE)
    MODE = "off"
ENABLED = MODE == "on"
REGION = os.environ.get("DSH_BEDROCK_REGION", "us-east-1")
MAX_BODY = 8 * 1024 * 1024
# Present in PID 1 before ADOT starts (set by AgentCore Runtime; probed). The dsh child keeps them
# so the Langfuse plugin sees exactly what it saw before ADOT was enabled; every other OTEL_* is ADOT's.
AGENTCORE_OTEL_ENV = ("OTEL_RESOURCE_ATTRIBUTES", "OTEL_EXPORTER_OTLP_TIMEOUT",
                      "OTEL_EXPORTER_OTLP_TRACES_HEADERS", "OTEL_EXPORTER_OTLP_LOGS_HEADERS")


def _kv_list(value: str) -> dict[str, str]:
    """Parse the OTel `k=v,k2=v2` env format (values are URL-decoded)."""
    from urllib.parse import unquote

    pairs = (item.split("=", 1) for item in value.split(",") if "=" in item)
    return {k.strip(): unquote(v.strip()) for k, v in pairs}


def _scrubbed_env() -> dict[str, str]:
    """Blank ADOT-added vars for the dsh child (the SDK merges os.environ, so blanking is how we remove them)."""
    names = [n for n in os.environ if n.startswith("OTEL_") and n not in AGENTCORE_OTEL_ENV]
    return {name: "" for name in (*names, "PYTHONPATH")}


class _Relay:
    """127.0.0.1-only OTLP/HTTP receiver -> SigV4 -> AWS OTLP endpoints (traces: X-Ray, metrics: CloudWatch).

    Auth: a random per-process token in the URL path (`/<token>/v1/traces`), known only to the dsh child. Incoming
    headers are never forwarded (the plugin's metrics exporter also carries the Langfuse Basic auth); each request is
    re-signed with the execution-role credentials. Never raises into the agent.
    """

    def __init__(self) -> None:
        self.token = secrets.token_urlsafe(32)
        self._credentials = None
        self._last_error_log = 0.0
        self.forwarded = {"traces": 0, "metrics": 0, "errors": 0}
        self.errors = {"traces": 0, "metrics": 0}  # per signal (dsh.observability.export.errors)
        # AgentCore's span destination (agent log group `spans` stream); X-Ray reads these headers.
        span_headers = {k: v for k, v in _kv_list(os.environ.get("OTEL_EXPORTER_OTLP_TRACES_HEADERS", "")).items()
                        if k.lower().startswith("x-aws-")}
        self.routes = {  # path -> (AWS endpoint, SigV4 service, extra headers)
            f"/{self.token}/v1/traces":
                ("traces", f"https://xray.{REGION}.amazonaws.com/v1/traces", "xray", span_headers),
            f"/{self.token}/v1/metrics":
                ("metrics", f"https://monitoring.{REGION}.amazonaws.com/v1/metrics", "monitoring", {}),
        }
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, name="cw-relay", daemon=True).start()
        self.port = self._server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}/{self.token}"

    def _handler(self):
        relay = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802 - http.server API
                route = next((r for path, r in relay.routes.items() if hmac.compare_digest(self.path, path)), None)
                if route is None:
                    return self._reply(403, b"")
                body = self._body()
                if body is None:
                    return self._reply(413, b"")
                self._reply(*relay.forward(route, body))

            def _body(self) -> bytes | None:
                if self.headers.get("Transfer-Encoding", "").lower() == "chunked":  # the JS exporter streams
                    chunks, size = [], 0
                    while (n := int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)) > 0:
                        size += n
                        if size > MAX_BODY:
                            return None
                        chunks.append(self.rfile.read(n))
                        self.rfile.readline()
                    self.rfile.readline()
                    return b"".join(chunks)
                length = int(self.headers.get("Content-Length") or 0)
                return self.rfile.read(length) if length <= MAX_BODY else None

            def _reply(self, status: int, data: bytes) -> None:
                self.send_response(status)
                self.send_header("Content-Type", "application/x-protobuf")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_args) -> None:  # keep request lines (they contain the token) out of the log
                pass

        return Handler

    def forward(self, route: tuple, body: bytes) -> tuple[int, bytes]:
        signal, url, service, headers = route
        try:
            status, data = self._post(url, service, headers, body)
            if status == 200:
                self.forwarded[signal] += 1
                rejected = _rejected(signal, data)
                if rejected:  # HTTP 200 can still carry an OTLP partial-success rejection
                    self._error(signal, f"{signal} -> {url} partially rejected: {rejected}")
                return status, data
            self._error(signal, f"{signal} -> {url} HTTP {status}: {data[:300]!r}")
            return status, data
        except Exception as exc:  # noqa: BLE001 - export must never affect the agent
            self._error(signal, f"{signal}: {type(exc).__name__}: {exc}")
            return 502, b""

    def _post(self, url: str, service: str, headers: dict[str, str], payload: bytes) -> tuple[int, bytes]:
        from botocore.auth import SigV4Auth
        from botocore.awsrequest import AWSRequest

        try:  # don't trace our own export (ADOT instruments urllib/botocore)
            from opentelemetry.instrumentation.utils import suppress_instrumentation
        except ImportError:  # ADOT not installed
            from contextlib import nullcontext as suppress_instrumentation
        with suppress_instrumentation():
            if self._credentials is None:
                import boto3

                self._credentials = boto3.Session().get_credentials()  # refreshable role credentials
            request = AWSRequest(method="POST", url=url, data=payload,
                                 headers={"Content-Type": "application/x-protobuf", **headers})
            SigV4Auth(self._credentials.get_frozen_credentials(), service, REGION).add_auth(request)
            http_req = urllib.request.Request(url, data=payload, method="POST", headers=dict(request.headers))
            try:
                with urllib.request.urlopen(http_req, timeout=10) as resp:
                    return resp.status, resp.read()
            except urllib.error.HTTPError as err:
                return err.code, err.read()

    def _error(self, signal: str, message: str) -> None:
        self.forwarded["errors"] += 1
        self.errors[signal] += 1
        if time.monotonic() - self._last_error_log > 60:  # rate-limited
            self._last_error_log = time.monotonic()
            log.warning("AgentCore Observability export failed: %s", message)


def _rejected(signal: str, body: bytes) -> str | None:
    """Decode the OTLP Export*ServiceResponse: `rejected_* N: message` when the backend dropped part of the batch."""
    if not body:
        return None
    try:
        if signal == "metrics":
            from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceResponse as R
            field = "rejected_data_points"
        else:
            from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceResponse as R
            field = "rejected_spans"
        partial = R.FromString(body).partial_success
        count = getattr(partial, field)
        return f"{field} {count}: {partial.error_message[:300]}" if count or partial.error_message else None
    except Exception:  # noqa: BLE001 - JSON or unexpected body: nothing to report
        return None


_relay: _Relay | None = None
_relay_lock = threading.Lock()


def _get_relay() -> _Relay:
    global _relay
    with _relay_lock:
        if _relay is None:
            _relay = _Relay()
            traces = _relay.routes[f"/{_relay.token}/v1/traces"]
            log.info("AgentCore Observability relay for DSH spans/metrics on 127.0.0.1:%s -> %s %s, %s",
                     _relay.port, traces[1], traces[3] or "(aws/spans)",
                     _relay.routes[f"/{_relay.token}/v1/metrics"][1])
        return _relay


def relay_stats() -> dict[str, int] | None:
    return dict(_relay.forwarded) if _relay is not None else None


def relay_errors() -> dict[str, int] | None:
    return dict(_relay.errors) if _relay is not None else None


def metrics_endpoint() -> str:
    """Loopback relay URL for OTLP metrics (starts the relay). Only call when ENABLED."""
    return f"{_get_relay().base}/v1/metrics"


def child_env(*, export_dsh: bool) -> dict[str, str]:
    """Env for the dsh child. Off => {} (exactly the pre-ADOT behaviour). Empty endpoints => cw-export row disabled
    and the plugin's metrics stay off (exportMetrics: false), as before. Metrics temporality: delta (see below)."""
    if not ENABLED:
        return {}
    env = {**_scrubbed_env(), "DSH_CW_OTLP_TRACES_ENDPOINT": "", "DSH_CW_OTLP_METRICS_ENDPOINT": ""}
    if export_dsh:
        try:
            relay = _get_relay()
            env.update(DSH_CW_OTLP_TRACES_ENDPOINT=f"{relay.base}/v1/traces",
                       DSH_CW_OTLP_METRICS_ENDPOINT=f"{relay.base}/v1/metrics",
                       # The plugin's GenAI metrics: delta like ours (the JS OTLP exporter reads this when the plugin
                       # sets no temporality). Every microVM has the same resource identity (host localhost, ~same
                       # pid), so cumulative series of different sessions would interleave in CloudWatch.
                       OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE="delta")
        except Exception:  # noqa: BLE001
            log.exception("AgentCore Observability relay failed to start; DSH spans not exported to CloudWatch")
    return env


# --- Python spans: session attributes (both backends) + Langfuse copy -------------------------------------------

class _SessionAttributes(SpanProcessor):
    """On span start: session.id (if ADOT's baggage processor did not set it), langfuse.session.id, tags."""

    def __init__(self, tags: list[str]) -> None:
        self._tags = tuple(tags)

    def on_start(self, span, parent_context=None) -> None:
        try:
            from bedrock_agentcore.runtime.context import BedrockAgentCoreContext
            from opentelemetry import baggage

            sid = (span.attributes or {}).get("session.id") or baggage.get_baggage("session.id", parent_context) \
                or BedrockAgentCoreContext.get_session_id()
            if not sid:
                return
            if "session.id" not in (span.attributes or {}):
                span.set_attribute("session.id", str(sid))
            span.set_attribute("langfuse.session.id", str(sid))
            span.set_attribute("langfuse.trace.tags", self._tags)
        except Exception:  # noqa: BLE001 - annotation must never affect the request
            pass

    def on_end(self, span) -> None:
        pass

    def shutdown(self) -> None:
        pass

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return True


def tag_current_span(session_id: str, tags: list[str]) -> None:
    """The ASGI server span starts before the handler knows the session (unless the caller sent session.id baggage):
    stamp it from inside the handler, while it is still recording."""
    if not ENABLED:
        return
    try:
        from opentelemetry import trace

        span = trace.get_current_span()
        if span.is_recording():
            span.set_attribute("session.id", session_id)
            span.set_attribute("langfuse.session.id", session_id)
            span.set_attribute("langfuse.trace.tags", tuple(tags))
    except Exception:  # noqa: BLE001
        pass


def _sdk_provider():
    """ADOT's global SDK TracerProvider, or None when not running under opentelemetry-instrument."""
    from opentelemetry import trace

    provider = trace.get_tracer_provider()
    return provider if hasattr(provider, "add_span_processor") else None


def install_session_attributes(tags: list[str]) -> None:
    """Call once at import time (before the first request span starts)."""
    provider = _sdk_provider() if ENABLED else None
    if provider is None:
        if ENABLED:
            log.warning("CW_OBSERVABILITY=on but no OTel SDK TracerProvider (not run via opentelemetry-instrument?)")
        return
    provider.add_span_processor(_SessionAttributes(tags))


class _DeferredLangfuseExporter:
    """SpanExporter whose target is known only after the Langfuse secret is read (first invocation).

    Spans that end before that (e.g. the Secrets Manager call that fetches the key) are buffered (bounded) and sent
    once configured; `drop()` discards them when Langfuse export turns out to be unavailable.
    """

    MAX_BUFFER = 2048

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._exporter = None
        self._buffer: list = []
        self._dropped = False

    def configure(self, endpoint: str, authorization: str) -> None:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        with self._lock:
            # Explicit headers: the exporter then ignores OTEL_EXPORTER_OTLP_*HEADERS, so the Basic auth goes only to
            # Langfuse and AgentCore's x-aws-* headers never go there.
            self._exporter = OTLPSpanExporter(endpoint=endpoint, headers={"Authorization": authorization}, timeout=10)

    def drop(self) -> None:
        with self._lock:
            self._dropped, self._buffer = True, []

    def export(self, spans):
        from opentelemetry.sdk.trace.export import SpanExportResult

        with self._lock:
            if self._dropped:
                return SpanExportResult.SUCCESS
            if self._exporter is None:
                self._buffer.extend(spans[: max(0, self.MAX_BUFFER - len(self._buffer))])
                return SpanExportResult.SUCCESS
            batch, self._buffer = [*self._buffer, *spans], []
            exporter = self._exporter
        return exporter.export(batch)

    def shutdown(self) -> None:
        if self._exporter is not None:
            self._exporter.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return True


_langfuse_exporter: _DeferredLangfuseExporter | None = None


def install_python_langfuse_export() -> None:
    """Plugin mode: send the Python (ADOT) spans to Langfuse too (same spans/ids as the CloudWatch export).

    Call at import time so no span is missed. Like ADOT's agent-observability export it ignores the sampled flag
    (ADOT records every span), so both backends receive the same set.
    """
    global _langfuse_exporter
    provider = _sdk_provider() if ENABLED else None
    if provider is None or _langfuse_exporter is not None:
        return
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    class _AllSpans(BatchSpanProcessor):
        def on_end(self, span) -> None:
            self._batch_processor.emit(span)  # sampled or not (mirrors ADOT's BatchUnsampledSpanProcessor)

    _langfuse_exporter = _DeferredLangfuseExporter()
    provider.add_span_processor(_AllSpans(_langfuse_exporter, schedule_delay_millis=1000))


def configure_python_langfuse_export(endpoint: str | None, authorization: str | None) -> None:
    if _langfuse_exporter is None:
        return
    if endpoint and authorization:
        _langfuse_exporter.configure(endpoint, authorization)
        log.info("Python (ADOT) spans also exported to Langfuse -> %s", endpoint)
    else:
        _langfuse_exporter.drop()


# --- DSH notifications the loongsuite plugin (0.1.3 on DSH 0.2.3a3) does not map ---------------------------------

# Session-event types the plugin turns into spans; everything else (system/message, assistant/attempt, compaction,
# jobs, ...) is recorded here as a short Python span, parented to the invocation span (same fan-out => both backends).
PLUGIN_EVENTS = frozenset({"turn/start", "turn/end", "step/start", "step/end", "user/message", "assistant/message",
                           "tool/call", "tool/result"})
MAX_EVENT_SPANS = 200  # per invocation
MAX_EVENT_CHARS = 8000


class DshEventSpans:
    """Per invocation: span `dsh.event <type>` for each unmapped DSH notification; counts every type seen."""

    def __init__(self, *, capture_content: bool) -> None:
        self.counts: dict[str, int] = {}
        self._emitted = 0
        self._capture = capture_content
        self._tracer = None
        if ENABLED and _sdk_provider() is not None:
            from opentelemetry import trace

            self._tracer = trace.get_tracer("dsh-agent.events")

    def on_notification(self, notification) -> None:
        try:
            payload = notification.payload or {}
            event = payload.get("event") if notification.method == "session.event" else None
            kind = (event or {}).get("type") if event else notification.method
            if not kind:
                return
            self.counts[kind] = self.counts.get(kind, 0) + 1
            if self._tracer is None or kind in PLUGIN_EVENTS or self._emitted >= MAX_EVENT_SPANS:
                return
            if notification.method in ("session.event", "session.status") or kind.startswith(("job", "subagent")):
                self._emit(kind, payload.get("sessionId"), (event or {}).get("data") if event else payload)
        except Exception:  # noqa: BLE001 - never affect the run
            log.debug("DSH event span failed", exc_info=True)

    def _emit(self, kind: str, dsh_session: str | None, data) -> None:
        import json

        self._emitted += 1
        attrs = {"dsh.event.type": kind}
        if dsh_session:
            attrs["dsh.session.id"] = str(dsh_session)
        if isinstance(data, dict):
            for key in ("turn", "step", "status", "reason", "attempt", "kind"):
                value = data.get(key)
                if isinstance(value, (str, int, float, bool)):
                    attrs[f"dsh.event.{key}"] = value
            attrs["dsh.event.keys"] = sorted(map(str, data))
            if self._capture:
                text = json.dumps(data, ensure_ascii=False, default=str)
                attrs["dsh.event.data"] = text[:MAX_EVENT_CHARS]
                if kind == "system/message":  # fills the plugin gap: system prompt is not on its LLM spans
                    attrs["gen_ai.system_instructions"] = text[:MAX_EVENT_CHARS]
        failed = kind == "assistant/attempt" or (isinstance(data, dict) and data.get("error"))
        with self._tracer.start_as_current_span(f"dsh.event {kind}", attributes=attrs) as span:
            if failed:
                from opentelemetry.trace import Status, StatusCode

                span.set_status(Status(StatusCode.ERROR, f"DSH {kind}"))
