#!/bin/bash
# Runs ON the EC2 instance (as root, via SSM send-command from 01-deploy-langfuse.sh).
# Renders /opt/langfuse/.env from Secrets Manager and (re)starts the compose stack.
# Never echoes secret values. Idempotent: safe to re-run.
set -euo pipefail
umask 077
REGION="${1:?region}"
PREFIX="${2:?secret prefix}"
cd /opt/langfuse
rm -f nginx-default.conf.template   # superseded by nginx/default.conf.template

test -f .host-ready || { echo "host not ready yet (UserData still running)"; exit 1; }

export REGION PREFIX
python3 - <<'PY'
import json, os, subprocess
region, prefix = os.environ["REGION"], os.environ["PREFIX"]

def secret(name):
    out = subprocess.check_output(
        ["aws", "secretsmanager", "get-secret-value", "--region", region,
         "--secret-id", f"{prefix}/{name}", "--query", "SecretString", "--output", "text"])
    return json.loads(out)

app, admin, keys, ov = (secret(n) for n in ("app-secrets", "admin", "api-keys", "origin-verify"))
if not keys.get("host", "").startswith("https://"):
    raise SystemExit("api-keys.host is not set to the CloudFront https URL yet")
env = {
    "NEXTAUTH_URL": keys["host"],
    "NEXTAUTH_SECRET": app["nextauth_secret"],
    "SALT": app["salt"],
    "ENCRYPTION_KEY": app["encryption_key"],
    "POSTGRES_PASSWORD": app["postgres_password"],
    "CLICKHOUSE_PASSWORD": app["clickhouse_password"],
    "REDIS_AUTH": app["redis_password"],
    "MINIO_ROOT_PASSWORD": app["minio_password"],
    "LANGFUSE_PUBLIC_KEY": keys["public_key"],
    "LANGFUSE_SECRET_KEY": keys["secret_key"],
    "ADMIN_EMAIL": admin["email"],
    "ADMIN_PASSWORD": admin["password"],
    "ORIGIN_VERIFY": ov["value"],
}
with open(".env", "w") as f:
    for k, v in env.items():
        f.write(f"{k}={v}\n")
print("rendered .env with", len(env), "keys")
PY
chmod 600 .env

docker compose pull -q
docker compose up -d --remove-orphans
docker compose restart origin-proxy   # re-render nginx template from current files/.env
docker compose ps --format 'table {{.Service}}\t{{.Status}}'
