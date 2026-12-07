#!/usr/bin/env bash
# Deploy / update the self-hosted Langfuse demo. Idempotent: re-run any time.
#   1. ensure Secrets Manager secrets exist (generated once, never printed)
#   2. deploy CloudFormation stack (VPC, BPA exclusion, NAT, EC2, VPC origin, CloudFront)
#   3. write the CloudFront URL into langfuse-demo/api-keys.host (contract with agent/)
#   4. push instance/ files via SSM and (re)start the docker compose stack
#   5. wait for https://<cf>/api/public/health == 200
set -euo pipefail
umask 077

REGION="${LANGFUSE_REGION:-us-east-1}"   # deliberately NOT $AWS_REGION (may point elsewhere)
STACK="${STACK_NAME:-dsh-langfuse-demo}"
PREFIX="${SECRET_PREFIX:-langfuse-demo}"
AZ_ID="${AZ_ID:-use1-az4}"           # VPC origins are not supported in use1-az3
INSTANCE_TYPE="${INSTANCE_TYPE:-t3.xlarge}"
HERE="$(cd "$(dirname "$0")" && pwd)"
TAGS=(Key=Project,Value=dsh-langfuse-demo)
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT

log() { printf '\n[%s] %s\n' "$(date -u +%H:%M:%SZ)" "$*"; }

# ---------------------------------------------------------------- 1. secrets
gen_secret_json() {  # $1 = kind; prints JSON to stdout (only ever redirected to a file)
  python3 - "$1" <<'PY'
import json, secrets, sys, uuid
kind = sys.argv[1]
h = secrets.token_hex
if kind == "app-secrets":
    v = {"nextauth_secret": h(32), "salt": h(32), "encryption_key": h(32),
         "postgres_password": h(24), "clickhouse_password": h(24),
         "redis_password": h(24), "minio_password": h(24)}
elif kind == "admin":
    v = {"email": "langfuse-admin@example.com",
         "password": "Lf-" + secrets.token_urlsafe(18) + "#9a"}
elif kind == "api-keys":
    v = {"host": "", "public_key": f"pk-lf-{uuid.uuid4()}", "secret_key": f"sk-lf-{uuid.uuid4()}"}
elif kind == "origin-verify":
    v = {"value": h(32)}
print(json.dumps(v))
PY
}

ensure_secret() {
  local kind="$1" name="$PREFIX/$1"
  if aws secretsmanager describe-secret --region "$REGION" --secret-id "$name" >/dev/null 2>&1; then
    echo "secret exists: $name"
  else
    gen_secret_json "$kind" > "$TMP/$kind.json"
    aws secretsmanager create-secret --region "$REGION" --name "$name" \
      --description "dsh-langfuse-demo $kind" --tags "${TAGS[@]}" \
      --secret-string "file://$TMP/$kind.json" --query Name --output text
    rm -f "$TMP/$kind.json"
  fi
}

log "1. Ensuring secrets under $PREFIX/"
for k in app-secrets admin api-keys origin-verify; do ensure_secret "$k"; done

# ---------------------------------------------------------------- 2. stack
log "2. Deploying stack $STACK"
PL_ID=$(aws ec2 describe-managed-prefix-lists --region "$REGION" \
  --filters Name=prefix-list-name,Values=com.amazonaws.global.cloudfront.origin-facing \
  --query 'PrefixLists[0].PrefixListId' --output text)
AZ_NAME=$(aws ec2 describe-availability-zones --region "$REGION" \
  --filters Name=zone-id,Values="$AZ_ID" --query 'AvailabilityZones[0].ZoneName' --output text)
echo "CloudFront prefix list: $PL_ID   AZ: $AZ_NAME ($AZ_ID)"
[[ "$PL_ID" == pl-* && "$AZ_NAME" == "$REGION"* ]] || { echo "prefix list / AZ lookup failed"; exit 1; }

STATUS=$(aws cloudformation describe-stacks --region "$REGION" --stack-name "$STACK" \
  --query 'Stacks[0].StackStatus' --output text 2>/dev/null || echo NONE)
if [[ "$STATUS" == ROLLBACK_COMPLETE ]]; then  # failed first create leaves an empty stack that cannot be updated
  echo "stack is ROLLBACK_COMPLETE (empty); deleting before re-create"
  aws cloudformation delete-stack --region "$REGION" --stack-name "$STACK"
  aws cloudformation wait stack-delete-complete --region "$REGION" --stack-name "$STACK"
fi

aws cloudformation deploy --region "$REGION" --stack-name "$STACK" \
  --template-file "$HERE/langfuse-stack.yaml" \
  --capabilities CAPABILITY_IAM --no-fail-on-empty-changeset \
  --parameter-overrides CloudFrontPrefixListId="$PL_ID" AvailabilityZone="$AZ_NAME" \
      InstanceType="$INSTANCE_TYPE" SecretPrefix="$PREFIX" \
  --tags Project=dsh-langfuse-demo

out() { aws cloudformation describe-stacks --region "$REGION" --stack-name "$STACK" \
  --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text; }
CF_URL=$(out CloudFrontUrl); INSTANCE_ID=$(out InstanceId)
echo "CloudFront URL: $CF_URL   Instance: $INSTANCE_ID"

# ---------------------------------------------------------------- 3. contract secret
log "3. Setting $PREFIX/api-keys.host"
aws secretsmanager get-secret-value --region "$REGION" --secret-id "$PREFIX/api-keys" \
  --query SecretString --output text > "$TMP/keys.json"
if python3 -c 'import json,sys; sys.exit(0 if json.load(open(sys.argv[1]))["host"]==sys.argv[2] else 1)' \
     "$TMP/keys.json" "$CF_URL"; then
  echo "host already up to date"
else
  python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); d["host"]=sys.argv[2]; open(sys.argv[1],"w").write(json.dumps(d))' \
    "$TMP/keys.json" "$CF_URL"
  aws secretsmanager put-secret-value --region "$REGION" --secret-id "$PREFIX/api-keys" \
    --secret-string "file://$TMP/keys.json" --query Name --output text
fi
rm -f "$TMP/keys.json"

# ---------------------------------------------------------------- 4. push + start compose
log "4. Waiting for SSM agent on $INSTANCE_ID"
for _ in $(seq 1 60); do
  PING=$(aws ssm describe-instance-information --region "$REGION" \
    --filters Key=InstanceIds,Values="$INSTANCE_ID" \
    --query 'InstanceInformationList[0].PingStatus' --output text 2>/dev/null || true)
  [[ "$PING" == "Online" ]] && break; sleep 10
done
[[ "$PING" == "Online" ]] || { echo "SSM agent not online"; exit 1; }

run_ssm() {  # $1 = shell script text; prints stdout/stderr; returns non-zero on failure
  local cmd_id status
  python3 -c 'import json,sys; print(json.dumps({"commands": [sys.stdin.read()], "executionTimeout": ["1800"]}))' \
    <<<"$1" > "$TMP/ssm-params.json"
  cmd_id=$(aws ssm send-command --region "$REGION" --instance-ids "$INSTANCE_ID" \
    --document-name AWS-RunShellScript --timeout-seconds 600 \
    --parameters "file://$TMP/ssm-params.json" --query Command.CommandId --output text)
  while :; do
    sleep 5
    status=$(aws ssm get-command-invocation --region "$REGION" --command-id "$cmd_id" \
      --instance-id "$INSTANCE_ID" --query Status --output text 2>/dev/null || echo Pending)
    [[ "$status" == Pending || "$status" == InProgress || "$status" == Delayed ]] || break
  done
  aws ssm get-command-invocation --region "$REGION" --command-id "$cmd_id" \
    --instance-id "$INSTANCE_ID" --query '[StandardOutputContent,StandardErrorContent]' --output text
  [[ "$status" == Success ]]
}

BUNDLE=$(COPYFILE_DISABLE=1 tar --no-xattrs -C "$HERE/instance" -czf - . | base64 | tr -d '\n')
log "Pushing instance bundle and starting Langfuse (first run pulls images, ~3-5 min)"
for attempt in 1 2 3 4 5 6; do
  if run_ssm "set -euo pipefail
test -f /opt/langfuse/.host-ready || { echo 'UserData not finished'; exit 1; }
echo '$BUNDLE' | base64 -d | tar --no-same-owner -xzf - -C /opt/langfuse && chmod 700 /opt/langfuse
bash /opt/langfuse/bootstrap.sh '$REGION' '$PREFIX'"; then break; fi
  [[ $attempt -lt 6 ]] || { echo "bootstrap failed"; exit 1; }
  echo "retrying in 30s (attempt $attempt)"; sleep 30
done

# ---------------------------------------------------------------- 5. health
log "5. Waiting for $CF_URL/api/public/health"
for _ in $(seq 1 60); do
  CODE=$(curl -s -o /dev/null -w '%{http_code}' --max-time 15 "$CF_URL/api/public/health" || true)
  echo "health: $CODE"; [[ "$CODE" == 200 ]] && break; sleep 15
done
[[ "$CODE" == 200 ]] || { echo "Langfuse not healthy; inspect: docker compose -f /opt/langfuse/docker-compose.yml logs (via SSM)"; exit 1; }
log "Done. Langfuse: $CF_URL   (admin creds: secret $PREFIX/admin, API keys: $PREFIX/api-keys)"
