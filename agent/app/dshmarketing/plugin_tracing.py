"""Plugin tracing mode: Langfuse via `@loongsuite/dsh-plugin` running inside the DSH (Node) process.

The plugin is baked into the image's DSH home template (see Dockerfile) and configured by the
`loongsuite-observability` row in `dsh/langfuse-plugin.patch.yml`, which reads the env vars built
here. Those vars go only into the dsh child env: never into os.environ, files or logs.
Session correlation: the glue plugin `dsh/plugin-profile/langfuse-attrs` copies the DSH session id
(= AgentCore session id, see main._open_session) to `langfuse.session.id` on every span.

The Langfuse config (secret / LANGFUSE_* env) is read once when the DSH runtime starts.
"""

from __future__ import annotations

import base64
import json
import logging
import os
from pathlib import Path

import tracing

log = logging.getLogger("dsh-agent.tracing")

PACKAGE = "@loongsuite/dsh-plugin"
PATCH_FILE = Path(__file__).resolve().parent / "dsh" / "langfuse-plugin.patch.yml"


def installed(dsh_home: Path, profile: str = "sdk") -> bool:
    """True when the plugin is a dependency of the profile in this DSH home."""
    try:
        manifest = json.loads((dsh_home / "profiles" / profile / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return PACKAGE in (manifest.get("dependencies") or {})


def capture_content() -> bool:
    return os.environ.get("DSH_TRACE_CAPTURE_CONTENT", "true").strip().lower() == "true"


def child_env(*, enabled: bool, tags: list[str]) -> dict[str, str]:
    """Env for the dsh child. Empty endpoint => the patch sets `enabled: false`."""
    capture = capture_content()
    env = {
        "DSH_LANGFUSE_OTLP_TRACES_ENDPOINT": "",
        "DSH_LANGFUSE_OTLP_AUTHORIZATION": "",
        "DSH_LANGFUSE_TRACE_TAGS": "[]",
        "DSH_TRACE_CAPTURE_CONTENT": "true" if capture else "false",
    }
    if not enabled:
        return env
    config = tracing.load_config()
    if config is None:
        return env  # load_config already logged why tracing is disabled
    token = base64.b64encode(f"{config['public_key']}:{config['secret_key']}".encode()).decode()
    endpoint = f"{config['host'].rstrip('/')}/api/public/otel/v1/traces"
    env.update({
        "DSH_LANGFUSE_OTLP_TRACES_ENDPOINT": endpoint,
        "DSH_LANGFUSE_OTLP_AUTHORIZATION": f"Basic {token}",
        "DSH_LANGFUSE_TRACE_TAGS": json.dumps(tags),
    })
    log.info("Langfuse plugin tracing enabled -> %s (content capture %s)", endpoint, "on" if capture else "off")
    return env
