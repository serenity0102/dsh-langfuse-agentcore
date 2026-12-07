"""Langfuse tracing for DSH invocations.

One Langfuse trace per invocation ("dsh-invocation"). DSH session-tree notifications are
mapped onto child observations as they stream in:

  step/start .. assistant/message  -> generation (model, token usage, input/output summary)
  tool/call  .. tool/result        -> tool span (name, args, truncated result)
  assistant/attempt (failed try)   -> WARNING event
  turn/end                         -> event

Configuration: env LANGFUSE_HOST / LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY override the
Secrets Manager secret `langfuse-demo/api-keys` ({"host","public_key","secret_key"}).
Missing config disables tracing with a warning; tracing failures never fail an invocation.
This is the `TRACING_MODE=adapter` tracer; `load_config` is shared with plugin mode (plugin_tracing.py).
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from typing import Any

log = logging.getLogger("dsh-agent.tracing")

SECRET_ID = os.environ.get("LANGFUSE_SECRET_ID", "langfuse-demo/api-keys")
SECRET_REGION = os.environ.get("LANGFUSE_SECRET_REGION", "us-east-1")
RETRY_SECONDS = 300  # re-check a missing secret at most this often
MAX_CHARS = 4000


def _clip(value: Any, limit: int = MAX_CHARS) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= limit else f"{text[:limit]}... [truncated {len(text) - limit} chars]"


def _parse_json(raw: Any) -> Any:
    if not isinstance(raw, str):
        return raw
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def _text_blocks(content: Any) -> str:
    if not isinstance(content, list):
        return ""
    return "".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")


def load_config() -> dict[str, str] | None:
    """Return {host, public_key, secret_key} or None. Env vars win field by field."""
    config: dict[str, str] = {}
    env = {
        "host": os.environ.get("LANGFUSE_HOST"),
        "public_key": os.environ.get("LANGFUSE_PUBLIC_KEY"),
        "secret_key": os.environ.get("LANGFUSE_SECRET_KEY"),
    }
    if not all(env.values()):
        try:
            import boto3

            raw = boto3.client("secretsmanager", region_name=SECRET_REGION).get_secret_value(SecretId=SECRET_ID)
            config.update({k: v for k, v in json.loads(raw["SecretString"]).items() if isinstance(v, str)})
        except Exception as exc:  # noqa: BLE001 - any failure means "tracing disabled"
            log.warning("Langfuse secret %s unavailable (%s); tracing disabled", SECRET_ID, type(exc).__name__)
    config.update({k: v for k, v in env.items() if v})
    missing = [k for k in ("host", "public_key", "secret_key") if not config.get(k)]
    if not missing:
        return config
    log.warning("Langfuse config incomplete (missing/empty: %s); tracing disabled", ", ".join(missing))
    return None


class _Client:
    """Lazily builds the Langfuse client; retries a missing configuration every RETRY_SECONDS."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._langfuse = None
        self._next_check = 0.0

    def get(self):
        with self._lock:
            if self._langfuse is None and time.monotonic() >= self._next_check:
                self._next_check = time.monotonic() + RETRY_SECONDS
                config = load_config()
                if config:
                    from langfuse import Langfuse
                    from opentelemetry.sdk.trace import TracerProvider

                    # A private TracerProvider keeps Langfuse spans isolated from any global
                    # OTel provider (e.g. AgentCore ADOT), so nothing is double-exported.
                    self._langfuse = Langfuse(
                        public_key=config["public_key"],
                        secret_key=config["secret_key"],
                        host=config["host"].rstrip("/"),
                        tracer_provider=TracerProvider(),
                    )
                    log.info("Langfuse tracing enabled -> %s", config["host"])
            return self._langfuse


_client = _Client()


class InvocationTrace:
    """Maps one DSH run's notifications onto a Langfuse trace. No-op when tracing is disabled."""

    def __init__(self, *, prompt: str, session_id: str, model: str, tags: list[str], enabled: bool = True) -> None:
        self.model = model
        self.trace_id: str | None = None
        self._root = None
        self._generations: dict[tuple, Any] = {}
        self._tools: dict[str, Any] = {}
        self._pending_input: list[dict[str, Any]] = [{"role": "user", "content": _clip(prompt)}]
        self._counts = {"generations": 0, "tools": 0}
        langfuse = _client.get() if enabled else None
        if langfuse is None:
            return
        try:
            # Root is a span (not "agent"): LangfuseSpan.create_event parents events correctly,
            # whereas start_observation(as_type="event") in SDK v3 does not attach to the caller.
            self._root = langfuse.start_span(name="dsh-invocation", input=prompt)
            self._root.update_trace(
                name="dsh-invocation", session_id=session_id, input=prompt, tags=tags,
                metadata={"model": model, "harness": "deepseek-harness", "profile": "sdk"},
            )
            self.trace_id = self._root.trace_id
            self._langfuse = langfuse
        except Exception:
            log.exception("Langfuse trace start failed; continuing untraced")
            self._root = None

    # --- notification mapping -------------------------------------------------------------

    def on_notification(self, notification) -> None:
        if self._root is None or notification.method != "session.event":
            return
        try:
            self._handle(notification.payload.get("sessionId"), notification.payload.get("event") or {})
        except Exception:
            log.exception("Langfuse mapping failed for event %s", (notification.payload.get("event") or {}).get("type"))

    def _handle(self, session_id: str | None, event: dict[str, Any]) -> None:
        kind, data = event.get("type"), event.get("data") or {}
        if kind == "step/start":
            key = (session_id, data.get("turn"), data.get("step"))
            self._counts["generations"] += 1
            self._generations[key] = self._root.start_observation(
                name=f"model-step {data.get('turn')}.{data.get('step')}", as_type="generation",
                model=self.model, input=self._pending_input, metadata={"dsh_session_id": session_id},
            )
            self._pending_input = []
        elif kind == "assistant/message":
            self._end_generation(session_id, data)
        elif kind == "step/end":
            gen = self._generations.pop((session_id, data.get("turn"), data.get("step")), None)
            if gen is not None:
                gen.end()
        elif kind == "assistant/attempt":
            self._root.create_event(name="model-attempt-failed", level="WARNING", metadata=_clip(data, 2000))
        elif kind == "tool/call":
            self._counts["tools"] += 1
            self._tools[data.get("callId")] = self._root.start_observation(
                name=f"tool:{data.get('name')}", as_type="tool", input=_parse_json(data.get("arguments")),
                metadata={"call_id": data.get("callId"), "dsh_session_id": session_id},
            )
        elif kind == "tool/result":
            self._end_tool(data)
        elif kind == "turn/end":
            reason = data.get("reason") or {}
            level = "ERROR" if reason.get("kind") == "error" else "DEFAULT"
            self._root.create_event(name="turn-end", level=level, output=reason,
                                    metadata={"turn": data.get("turn"), "dsh_session_id": session_id})

    def _end_generation(self, session_id: str | None, data: dict[str, Any]) -> None:
        gen = self._generations.pop((session_id, data.get("turn"), data.get("step")), None)
        if gen is None:
            return
        message = data.get("message") or {}
        source = message.get("source") or {}
        output: dict[str, Any] = {"text": _clip(_text_blocks(message.get("content")))}
        calls = [{"name": b.get("name"), "arguments": _clip(b.get("arguments"), 1000)}
                 for b in message.get("content") or [] if isinstance(b, dict) and b.get("type") == "tool-call"]
        if calls:
            output["tool_calls"] = calls
        usage = data.get("usage") or {}
        usage_details = {
            "input": usage.get("inputTokens", 0),
            "output": usage.get("outputTokens", 0),
            "cache_read_input_tokens": usage.get("cacheReadTokens", 0),
            "cache_creation_input_tokens": usage.get("cacheWriteTokens", 0),
        }
        gen.update(model=source.get("model") or self.model, output=output,
                   usage_details={k: int(v) for k, v in usage_details.items() if isinstance(v, (int, float))},
                   metadata={"provider": source.get("provider"),
                             "stop_reason": ((source.get("replayState") or {}).get("response") or {}).get("stopReason")})
        gen.end()

    def _end_tool(self, data: dict[str, Any]) -> None:
        message = data.get("message") or {}
        call_id = message.get("toolCallId")
        result = _clip(_text_blocks(message.get("content")))
        self._pending_input.append({"role": "tool", "tool_call_id": call_id, "content": _clip(result, 1500)})
        span = self._tools.pop(call_id, None)
        if span is None:
            return
        is_error = bool(message.get("isError"))
        span.update(output=result, level="ERROR" if is_error else "DEFAULT", metadata={"meta": _clip(data.get("meta"), 1000)})
        span.end()

    # --- completion -----------------------------------------------------------------------

    def finish(self, *, output: Any, finish_reason: str | None, error: str | None = None) -> None:
        if self._root is None:
            return
        try:
            for obs in [*self._generations.values(), *self._tools.values()]:
                obs.end()
            level = "ERROR" if error or finish_reason == "error" else "DEFAULT"
            meta = {"finish_reason": finish_reason, **self._counts}
            self._root.update(output=output, level=level, status_message=error, metadata=meta)
            self._root.update_trace(output=output)
            self._root.end()
            self._langfuse.flush()
        except Exception:
            log.exception("Langfuse finish/flush failed")
