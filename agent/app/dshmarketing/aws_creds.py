"""AWS `credential_process` helper for the DSH runtime.

Why: pi-ai's `amazon-bedrock` route only counts as configured when it sees an AWS credential env
var (AWS_PROFILE, AWS_ACCESS_KEY_ID, AWS_CONTAINER_CREDENTIALS_*, ...). AgentCore Runtime serves
the execution-role credentials through a metadata service instead, so `profile_env()` points DSH
at a generated profile whose credential_process is this script; the AWS SDK inside DSH re-runs it
whenever the credentials near expiry.

Run as a script: prints boto3's current credentials in the credential_process JSON format.

The profile runs it as `python -I`: with ADOT on, PID 1 is started by `opentelemetry-instrument`, which puts its
sitecustomize directory on PYTHONPATH; without isolation every credential refresh (a python started by the AWS SDK
inside DSH) would boot ADOT too (instrumentation, exporters, extra spans for the STS/metadata calls, slower refresh).
`-I` ignores PYTHON* env vars and the user site; the venv's site-packages (boto3) still resolve via pyvenv.cfg.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

PROFILE = "dsh-agentcore"
# Env names pi-ai's amazon-bedrock route accepts as "ambient credentials are available".
AMBIENT_ENV = (
    "AWS_BEARER_TOKEN_BEDROCK", "AWS_PROFILE", "AWS_ACCESS_KEY_ID",
    "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI", "AWS_CONTAINER_CREDENTIALS_FULL_URI", "AWS_WEB_IDENTITY_TOKEN_FILE",
)


def profile_env(config_dir: Path, region: str) -> dict[str, str]:
    """Return extra env for the DSH child: empty when ambient env credentials already exist."""
    if any(os.environ.get(name) for name in AMBIENT_ENV):
        return {}
    config_dir.mkdir(parents=True, exist_ok=True)
    config_file = config_dir / "config"
    config_file.write_text(
        f"[profile {PROFILE}]\nregion = {region}\n"
        f"credential_process = {sys.executable} -I {Path(__file__).resolve()}\n",
        encoding="utf-8",
    )
    return {"AWS_PROFILE": PROFILE, "AWS_CONFIG_FILE": str(config_file)}


def main() -> None:
    # Drop our own profile so boto3 resolves the real chain (env / metadata service) without recursion.
    for name in ("AWS_PROFILE", "AWS_CONFIG_FILE"):
        os.environ.pop(name, None)
    import boto3

    creds = boto3.Session().get_credentials()
    if creds is None:
        sys.exit("no AWS credentials available")
    frozen = creds.get_frozen_credentials()
    out = {"Version": 1, "AccessKeyId": frozen.access_key, "SecretAccessKey": frozen.secret_key}
    if frozen.token:
        out["SessionToken"] = frozen.token
    expiry = getattr(creds, "_expiry_time", None)  # set for refreshable (role) credentials
    if expiry is not None:
        out["Expiration"] = expiry.isoformat()
    print(json.dumps(out))


if __name__ == "__main__":
    main()
