"""AgentCore Runtime entrypoint: a marketing agent running DeepSeek Harness (DSH) on
Amazon Bedrock Claude Opus 5.5, with every invocation traced to Langfuse.

Tracing (env TRACING_MODE, exactly one tracer is active):
  plugin  (default) @loongsuite/dsh-plugin inside DSH exports OTLP to Langfuse; trace_id is null
  adapter           tracing.py maps SDK notifications to Langfuse (Python SDK); trace_id is set
  off               no tracing
AgentCore Observability (env CW_OBSERVABILITY=on|off, independent of TRACING_MODE, see cw_observability.py):
  ADOT for this Python process + a copy of the DSH plugin spans via a 127.0.0.1 relay -> X-Ray OTLP (SigV4);
  agent metrics (cw_metrics.py) + the plugin's GenAI metrics via the same relay -> CloudWatch OTLP metrics.

Payload: {"prompt": str, "session_id"?: str}
Returns: {"final_response", "finish_reason", "session_id", "trace_id", "tracing", "plan_file"?, "plan_markdown"?}
"""

from __future__ import annotations

import logging
import os
import shutil
import threading
import time
import uuid
from pathlib import Path

from bedrock_agentcore.runtime import BedrockAgentCoreApp
from deepseek_harness import DeepSeekHarness
from deepseek_harness.errors import JsonRpcError

import aws_creds
import cw_metrics
import cw_observability
import plugin_tracing
import tracing

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(levelname)s %(name)s: %(message)s")
logging.getLogger("deepseek_harness.runtime").setLevel(logging.WARNING)  # dsh stderr is chatty at INFO
log = logging.getLogger("dsh-agent")

APP_DIR = Path(__file__).resolve().parent
PATCH_FILE = APP_DIR / "dsh" / "marketing.patch.yml"
CW_PATCH_FILE = APP_DIR / "dsh" / "cw-observability.patch.yml"
SEED_DIR = APP_DIR / "seed"
# DSH home with plugins pre-installed at image build time; copied into the writable DSH_HOME.
DSH_HOME_TEMPLATE = Path(os.environ.get("DSH_HOME_TEMPLATE", "/opt/dsh-home-template"))
ROOT = Path(os.environ.get("DSH_ROOT", "/tmp/dsh"))  # must be writable (AgentCore: /tmp)
WORKSPACE = ROOT / "workspace"
DSH_HOME = ROOT / "home"
MODEL = os.environ.get("DSH_MODEL", "us.anthropic.claude-opus-5-5")
REGION = os.environ.get("DSH_BEDROCK_REGION", "us-east-1")  # pinned; not inherited from AWS_REGION
PLAN_FILE = "output/marketing_plan.md"
TAGS = ["dsh", "agentcore", "bedrock", "marketing"]
TRACING_MODE = os.environ.get("TRACING_MODE", "plugin").strip().lower()
if TRACING_MODE not in ("plugin", "adapter", "off"):
    log.warning("Unknown TRACING_MODE=%r (expected plugin|adapter|off); tracing disabled", TRACING_MODE)
    TRACING_MODE = "off"

app = BedrockAgentCoreApp()
cw_observability.install_session_attributes(TAGS)  # before the first request span starts
if TRACING_MODE == "plugin":  # Python (ADOT) spans -> Langfuse too; adapter mode keeps its private provider only
    cw_observability.install_python_langfuse_export()

_lock = threading.Lock()
_harness: DeepSeekHarness | None = None
_live_sessions: set[str] = set()


def _prepare_workspace() -> None:
    """Copy the baked-in DSH home template and sample data into the writable root."""
    WORKSPACE.mkdir(parents=True, exist_ok=True)
    DSH_HOME.mkdir(parents=True, exist_ok=True)
    if DSH_HOME_TEMPLATE.is_dir():
        shutil.copytree(DSH_HOME_TEMPLATE, DSH_HOME, symlinks=True, dirs_exist_ok=True)
    shutil.copytree(SEED_DIR, WORKSPACE, dirs_exist_ok=True)
    (WORKSPACE / "output").mkdir(exist_ok=True)


def _plugin_setup() -> tuple[tuple[str, ...], dict[str, str]]:
    """Extra patches + child env for the plugins (Langfuse; CloudWatch copy). Explicitly disabled unless enabled."""
    installed = plugin_tracing.installed(DSH_HOME)
    if not installed and TRACING_MODE == "plugin":
        log.warning("TRACING_MODE=plugin but %s is not installed in %s; tracing disabled",
                    plugin_tracing.PACKAGE, DSH_HOME)
    # The CloudWatch copy hooks the Langfuse plugin's TracerProvider, so it needs plugin mode.
    cw_env = cw_observability.child_env(export_dsh=installed and TRACING_MODE == "plugin")
    if not installed:
        cw_observability.configure_python_langfuse_export(None, None)
        return (), cw_env
    env = plugin_tracing.child_env(enabled=TRACING_MODE == "plugin", tags=TAGS)
    cw_observability.configure_python_langfuse_export(env.get("DSH_LANGFUSE_OTLP_TRACES_ENDPOINT"),
                                                      env.get("DSH_LANGFUSE_OTLP_AUTHORIZATION"))
    # cw-observability.patch.yml resolves to `disabled: true` unless the relay endpoint is set (CW on + plugin mode).
    return (str(plugin_tracing.PATCH_FILE), str(CW_PATCH_FILE)), {**cw_env, **env}


def _get_harness() -> DeepSeekHarness:
    """One DSH runtime per container, started lazily and reused across invocations."""
    global _harness
    if _harness is None:
        _prepare_workspace()
        plugin_patches, plugin_env = _plugin_setup()
        env = {
            **plugin_env,  # first: ADOT scrub (blank values) must not override the settings below
            "AWS_REGION": REGION,
            # The container is the sandbox: full access inside it, no approval prompts (headless).
            "DSH_PERMISSION_MODE": "danger-full-access",
            # Opt out of DSH product telemetry to DeepSeek's collector.
            "DSH_TELEMETRY_DISABLED": "1",
            # Keep skill / instruction discovery inside our isolated home (not ~/.agents).
            "DSH_AGENTS_HOME": str(DSH_HOME / "agents"),
            # AgentCore: role credentials come from a metadata service -> expose them as a profile.
            **aws_creds.profile_env(DSH_HOME / "aws", REGION),
        }
        log.info("DSH AWS credential source: %s", env.get("AWS_PROFILE") or "inherited environment")
        harness = DeepSeekHarness(
            dsh_home=str(DSH_HOME), cwd=str(WORKSPACE), profile="sdk", patches=(str(PATCH_FILE), *plugin_patches),
            provider="amazon-bedrock", model=MODEL, max_tokens=32_000, env=env,
            initialize_timeout_seconds=90,
        )
        harness.start()
        log.info("DSH runtime started (model=%s, workspace=%s, tracing=%s, cw_observability=%s)",
                 MODEL, WORKSPACE, TRACING_MODE, cw_observability.MODE)
        _harness = harness
    return _harness


def _reset_harness() -> None:
    global _harness
    if _harness is not None:
        _harness.close()
    _harness = None
    _live_sessions.clear()


def _open_session(harness: DeepSeekHarness, session_id: str):
    """Continue a live session, resume a persisted one, or start a new one."""
    if session_id not in _live_sessions:
        try:
            session = harness.resume_session(session_id)
        except JsonRpcError:
            session = harness.start_session(session_id)
        _live_sessions.add(session_id)
        return session
    return harness.start_session(session_id)


def _read_plan(since: float) -> str | None:
    path = WORKSPACE / PLAN_FILE
    if path.is_file() and path.stat().st_mtime >= since:
        return path.read_text(encoding="utf-8")
    return None


@app.entrypoint
def invoke(payload, context):
    prompt = payload.get("prompt") if isinstance(payload, dict) else None
    if not isinstance(prompt, str) or not prompt.strip():
        return {"error": "payload must be a JSON object with a non-empty string 'prompt'"}
    session_id = payload.get("session_id") or getattr(context, "session_id", None) or f"local-{uuid.uuid4().hex}"
    if not isinstance(session_id, str):
        return {"error": "'session_id' must be a string"}

    cw_observability.tag_current_span(session_id, TAGS)
    trace = tracing.InvocationTrace(prompt=prompt, session_id=session_id, model=MODEL, tags=TAGS,
                                    enabled=TRACING_MODE == "adapter")
    events = cw_observability.DshEventSpans(capture_content=plugin_tracing.capture_content())
    metrics = cw_metrics.InvocationMetrics(model=MODEL, tracing_mode=TRACING_MODE)

    def on_notification(notification) -> None:
        trace.on_notification(notification)
        events.on_notification(notification)
        metrics.on_notification(notification)

    started = time.time()
    with _lock:  # one DSH turn at a time per container; AgentCore routes one session per microVM
        try:
            harness = _get_harness()
            result = _open_session(harness, session_id).run(prompt, on_notification=on_notification)
        except Exception as exc:
            log.exception("DSH run failed")
            trace.finish(output=None, finish_reason="error", error=f"{type(exc).__name__}: {exc}")
            metrics.finish(finish_reason="error", error=exc)
            if not isinstance(exc, JsonRpcError):
                _reset_harness()  # runtime may be dead; relaunch on next invocation
            return {"error": f"{type(exc).__name__}: {exc}", "session_id": session_id, "trace_id": trace.trace_id,
                    "tracing": TRACING_MODE}

    response = {
        "final_response": result.final_response,
        "finish_reason": result.finish_reason,
        "session_id": result.session_id,
        "trace_id": trace.trace_id,
        "tracing": TRACING_MODE,
    }
    plan = _read_plan(started)
    if plan is not None:
        response.update(plan_file=PLAN_FILE, plan_markdown=plan)
    trace.finish(output=response, finish_reason=result.finish_reason)
    metrics.finish(finish_reason=result.finish_reason)
    log.info("Invocation done: session=%s finish=%s trace=%s dsh_events=%s cw_relay=%s", session_id,
             result.finish_reason, trace.trace_id, events.counts, cw_observability.relay_stats())
    return response


if __name__ == "__main__":
    app.run()
