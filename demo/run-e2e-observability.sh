#!/usr/bin/env bash
# End-to-end check of the dual export over a MULTI-TURN session: invoke the DSH marketing agent several times in ONE
# AgentCore session (initial task + follow-up questions), then verify BOTH backends hold the same session:
# (1) Langfuse groups every turn's traces under the sessionId (check-session.py), (2) AgentCore Observability
# (CloudWatch Transaction Search spans of the runtime log group) and (3) span-level parity Langfuse <-> CloudWatch
# (check-observability.py), (4) AgentCore Observability METRICS (CloudWatch OTLP metrics via PromQL, cross-checked
# against the spans of step 3: check-metrics.py). Langfuse keys are injected by asm-exec and never printed.
# Exit != 0 if any part fails.
# Needs CW_OBSERVABILITY=on and TRACING_MODE=plugin on the runtime (agent/agent-stack.yaml defaults): each turn then produces
# 2 traces (DSH plugin `enter_ai_application_system` + Python `POST /invocations`).
#   Prompts: demo/prompt-marketing.txt (one per turn, separated by "---"; edit that file, not this script).
#   SID=<id>    reuse/continue an existing session      TURNS=<n>  run only the first n prompts (default: all)
#   RUNTIME_NAME=<name>  AgentCore runtime to test (default: dshmarketing, as deployed by agent/01-deploy-agent.sh)
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OUT="$ROOT/demo/out-observability"; mkdir -p "$OUT"
SID_GIVEN="${SID:+1}"   # continuing a session: its earlier turns are outside this run's metrics window
SID="${SID:-dsh-obs-$(date +%s)-$(openssl rand -hex 8)}"
START="$(date +%s)"   # metrics window start (step 4)
ASM_EXEC="${ASM_EXEC:-$(command -v asm-exec || echo "$HOME/.claude/plugins/cache/agent-toolkit-for-aws/aws-core/1.1.0/skills/aws-secrets-manager/references/asm-exec")}"
export AWS_REGION=us-east-1
for v in $(env | grep -o '^OTEL_[A-Z_]*' || true); do unset "$v"; done   # keep the caller's OTel config out of the CLI

PROMPT_FILE="${PROMPT_FILE:-$ROOT/demo/prompt-marketing.txt}"   # all turns' prompts, separated by "---"
NPROMPTS="$(python3 "$ROOT/demo/prompts.py" count "$PROMPT_FILE")"
TURNS="${TURNS:-$NPROMPTS}"
[ "$TURNS" -le "$NPROMPTS" ] || { echo "TURNS=$TURNS but $PROMPT_FILE has only $NPROMPTS prompts"; exit 1; }
TRACES_PER_TURN=2   # DSH plugin trace + Python (ADOT) trace
RUNTIME_NAME="${RUNTIME_NAME:-dshmarketing}"

echo "== 1. invoke AgentCore Runtime $RUNTIME_NAME: $TURNS turn(s) in session $SID"
echo "$SID" > "$OUT/session_id"
for ((n = 1; n <= TURNS; n++)); do
  python3 "$ROOT/demo/prompts.py" get "$n" "$PROMPT_FILE" > "$OUT/prompt-$n.txt"
  echo "-- turn $n"
  start=$(date +%s)
  python3 -W ignore "$ROOT/demo/invoke.py" "$RUNTIME_NAME" "$SID" "$OUT/prompt-$n.txt" \
    > "$OUT/invoke-response-$n.raw" 2> "$OUT/invoke-$n.stderr"
  echo "   took $(( $(date +%s) - start ))s"
  python3 - "$OUT/invoke-response-$n.raw" "$OUT/invoke-response-$n.json" <<'PY'
import json, sys
raw = open(sys.argv[1]).read()
d = json.loads(raw[raw.index("{"): raw.rindex("}") + 1])
json.dump(d, open(sys.argv[2], "w"), ensure_ascii=False, indent=2)
print("   finish_reason:", d.get("finish_reason"), "| tracing:", d.get("tracing"), "| plan_file:", d.get("plan_file"))
print("   answer (first 200 chars):", (d.get("final_response") or d.get("error") or "")[:200].replace("\n", " "))
if d.get("finish_reason") != "completed" or d.get("tracing") != "plugin":
    sys.exit("FAIL: invocation did not complete in plugin tracing mode")
PY
done

LOG_GROUP="$(RUNTIME_NAME="$RUNTIME_NAME" python3 -W ignore - <<'PY'
import boto3, os
c = boto3.client("bedrock-agentcore-control", region_name="us-east-1")
rt = next(r for p in c.get_paginator("list_agent_runtimes").paginate() for r in p["agentRuntimes"]
          if r["agentRuntimeName"] == os.environ["RUNTIME_NAME"])
print(f"/aws/bedrock-agentcore/runtimes/{rt['agentRuntimeId']}-DEFAULT")
PY
)"
S=langfuse-demo/api-keys
lf() {
  LF_HOST="{{resolve:secretsmanager:$S:SecretString:host}}" \
  LF_PK="{{resolve:secretsmanager:$S:SecretString:public_key}}" \
  LF_SK="{{resolve:secretsmanager:$S:SecretString:secret_key}}" \
    "$ASM_EXEC" -- "$@"
}

EXPECTED=$((TURNS * TRACES_PER_TURN))
echo "== 2. Langfuse: traces in session $SID (expect $EXPECTED = $TURNS turn(s) x $TRACES_PER_TURN)"
lf python3 "$ROOT/demo/check-session.py" "$SID" "$EXPECTED" "$OUT/session.json"

echo "== 3. AgentCore Observability + parity (spans in $LOG_GROUP, stream spans; indexing takes a few minutes)"
lf python3 -W ignore "$ROOT/demo/check-observability.py" "$SID" "$LOG_GROUP" "$OUT"
echo "   AgentCore console: https://us-east-1.console.aws.amazon.com/cloudwatch/home?region=us-east-1#gen-ai-observability/agent-core"

RUNTIME_ID="${LOG_GROUP#/aws/bedrock-agentcore/runtimes/}"; RUNTIME_ID="${RUNTIME_ID%-DEFAULT}"
echo "== 4. AgentCore Observability metrics (CloudWatch OTLP metrics, PromQL; runtime $RUNTIME_ID, since $(date -u -r "$START" +%H:%M:%SZ))"
if [[ -n "$SID_GIVEN" ]]; then
  echo "   skipped: SID was given (the session's spans include turns before this run's metrics window)"
else
  python3 "$ROOT/demo/check-metrics.py" "$RUNTIME_ID" "$START" "$OUT" "$TURNS"
fi
echo "PASS"
