#!/usr/bin/env bash
# Verify the Langfuse demo end to end. Prints status codes / IDs only, never secret values.
set -euo pipefail
umask 077
REGION="${LANGFUSE_REGION:-us-east-1}"   # deliberately NOT $AWS_REGION (may point elsewhere)
STACK="${STACK_NAME:-dsh-langfuse-demo}"
PREFIX="${SECRET_PREFIX:-langfuse-demo}"
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
FAIL=0
check() { if [[ "$2" == "$3" ]]; then echo "PASS  $1 (got $2)"; else echo "FAIL  $1 (expected $3, got $2)"; FAIL=1; fi; }
out() { aws cloudformation describe-stacks --region "$REGION" --stack-name "$STACK" \
  --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text; }

CF=$(out CloudFrontUrl); SG=$(out SecurityGroupId); INSTANCE_ID=$(out InstanceId)
echo "CloudFront: $CF   SG: $SG   Instance: $INSTANCE_ID"

# Basic-auth curl config file (keeps pk:sk out of argv and logs)
aws secretsmanager get-secret-value --region "$REGION" --secret-id "$PREFIX/api-keys" \
  --query SecretString --output text \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); print("user = \"%s:%s\"" % (d["public_key"], d["secret_key"]))' > "$TMP/auth.cfg"

echo "== 1. Health"
check "GET /api/public/health" "$(curl -s -o "$TMP/h" -w '%{http_code}' "$CF/api/public/health")" 200
echo "     body: $(cat "$TMP/h")"

echo "== 2. Anonymous access is gated"
check "GET /api/public/projects (no auth)" "$(curl -s -o /dev/null -w '%{http_code}' "$CF/api/public/projects")" 401
check "GET /api/public/traces (no auth)"   "$(curl -s -o /dev/null -w '%{http_code}' "$CF/api/public/traces")" 401
check "POST /api/public/otel/v1/traces (no auth)" "$(curl -s -o /dev/null -w '%{http_code}' -X POST \
  -H 'Content-Type: application/json' -d '{}' "$CF/api/public/otel/v1/traces")" 401
echo "     GET / (no auth) -> $(curl -s -o /dev/null -w '%{http_code}' "$CF/")   (Next.js shell only; client-side redirect to /auth/sign-in)"
check "POST /api/auth/signup (signup disabled)" "$(curl -s -o /dev/null -w '%{http_code}' -X POST -H 'Content-Type: application/json' \
  -d '{"name":"probe","email":"probe@example.com","password":"Probe-12345!"}' "$CF/api/auth/signup")" 422
check "tRPC projects.byId (no session)" "$(curl -s -o /dev/null -w '%{http_code}' \
  "$CF/api/trpc/projects.byId?batch=1&input=%7B%220%22%3A%7B%22json%22%3A%7B%22projectId%22%3A%22dsh-demo%22%7D%7D%7D")" 401
check "GET http:// redirects to https" "$(curl -s -o /dev/null -w '%{http_code}' "${CF/https:/http:}/api/public/health")" 301
check "GET /auth/sign-in" "$(curl -s -o /dev/null -w '%{http_code}' "$CF/auth/sign-in")" 200

echo "== 3. Authenticated API"
check "GET /api/public/projects (basic auth)" "$(curl -s -K "$TMP/auth.cfg" -o "$TMP/p" -w '%{http_code}' "$CF/api/public/projects")" 200
python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print("     projects:", [(p["id"], p["name"]) for p in d["data"]])' "$TMP/p"

echo "== 4. OTLP/HTTP JSON trace ingestion"
TRACE_ID=$(python3 -c 'import secrets; print(secrets.token_hex(16))')
SPAN_ID=$(python3 -c 'import secrets; print(secrets.token_hex(8))')
NOW=$(python3 -c 'import time; print(time.time_ns())')
cat > "$TMP/otlp.json" <<JSON
{"resourceSpans":[{"resource":{"attributes":[{"key":"service.name","value":{"stringValue":"langfuse-infra-verify"}}]},
 "scopeSpans":[{"scope":{"name":"02-verify-langfuse.sh"},"spans":[{
   "traceId":"$TRACE_ID","spanId":"$SPAN_ID","name":"infra-verify-span","kind":1,
   "startTimeUnixNano":"$((NOW-500000000))","endTimeUnixNano":"$NOW",
   "attributes":[{"key":"langfuse.trace.name","value":{"stringValue":"infra-verify"}},
                 {"key":"gen_ai.prompt","value":{"stringValue":"ping"}}]}]}]}]}
JSON
check "POST /api/public/otel/v1/traces" "$(curl -s -K "$TMP/auth.cfg" -o "$TMP/o" -w '%{http_code}' -X POST \
  -H 'Content-Type: application/json' --data-binary "@$TMP/otlp.json" "$CF/api/public/otel/v1/traces")" 200
echo "     traceId: $TRACE_ID   ingestion job: $(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("name"))' "$TMP/o")"
CODE=000
for _ in $(seq 1 24); do
  CODE=$(curl -s -K "$TMP/auth.cfg" -o "$TMP/t" -w '%{http_code}' "$CF/api/public/traces/$TRACE_ID")
  [[ "$CODE" == 200 ]] && break; sleep 5
done
check "GET /api/public/traces/$TRACE_ID" "$CODE" 200
[[ "$CODE" == 200 ]] && python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print("     trace:", d["id"], d.get("name"), "observations:", len(d.get("observations", [])))' "$TMP/t"
LIST=$(curl -s -K "$TMP/auth.cfg" "$CF/api/public/traces?limit=50" \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); print(any(t["id"]==sys.argv[1] for t in d["data"]))' "$TRACE_ID")
check "trace listed in GET /api/public/traces" "$LIST" True

echo "== 5. Security group has no 0.0.0.0/0 or ::/0 inbound"
OPEN=$(aws ec2 describe-security-groups --region "$REGION" --group-ids "$SG" \
  --query "length(SecurityGroups[0].IpPermissions[?IpRanges[?CidrIp=='0.0.0.0/0'] || Ipv6Ranges[?CidrIpv6=='::/0']])" --output text)
check "open inbound rules" "$OPEN" 0
aws ec2 describe-security-groups --region "$REGION" --group-ids "$SG" \
  --query 'SecurityGroups[0].IpPermissions[].{port:FromPort,prefixLists:PrefixListIds[].PrefixListId,cidrs:IpRanges[].CidrIp}' --output json
PUBIP=$(aws ec2 describe-instances --region "$REGION" --instance-ids "$INSTANCE_ID" \
  --query 'Reservations[0].Instances[0].[PublicIpAddress,MetadataOptions.HttpTokens]' --output text)
echo "     instance public IP / IMDS tokens: $PUBIP   (expect None / required)"

echo "== 6. Origin header gate on instance (request without X-Origin-Verify)"
CMD=$(aws ssm send-command --region "$REGION" --instance-ids "$INSTANCE_ID" --document-name AWS-RunShellScript \
  --parameters 'commands=["curl -s -o /dev/null -w \"%{http_code}\" http://localhost:3000/api/public/health; echo; cd /opt/langfuse && docker compose ps --format \"{{.Service}} {{.Status}} {{.Ports}}\""]' \
  --query Command.CommandId --output text)
sleep 6
aws ssm get-command-invocation --region "$REGION" --command-id "$CMD" --instance-id "$INSTANCE_ID" \
  --query StandardOutputContent --output text
echo "     (first line: expect 403 = header gate rejects non-CloudFront callers)"

[[ $FAIL == 0 ]] && echo "ALL CHECKS PASSED" || { echo "SOME CHECKS FAILED"; exit 1; }
