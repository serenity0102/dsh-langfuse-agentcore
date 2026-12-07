#!/usr/bin/env bash
# Deploy / update the DSH marketing agent on AgentCore Runtime. Idempotent: re-run any time.
#   Step 1. build the image: ECR repository (ecr-stack.yaml) -> docker buildx linux/arm64 of app/dshmarketing/Dockerfile -> push
#   Step 2. create / update the runtime: execution role + runtime (agent-stack.yaml), pinned to the image digest
# CI: set IMAGE_URI=<repo>@sha256:<digest> (image built + scanned by the pipeline) to run step 2 only.
# Needs: AWS CLI v2, Docker with buildx (arm64; native on Apple Silicon / Graviton, QEMU elsewhere).
# Prerequisite: infra/01-deploy-langfuse.sh (secret langfuse-demo/api-keys) and CloudWatch Transaction Search
# enabled once per account/region (see DEPLOY-NOTES.md).
set -euo pipefail

REGION="${AGENT_REGION:-us-east-1}"          # deliberately NOT $AWS_REGION (may point elsewhere)
NAME="${RUNTIME_NAME:-dshmarketing}"          # runtime + ECR repository name (lowercase, digits, _)
STACK="${STACK_NAME:-dsh-agent-${NAME//_/-}}"
ECR_STACK="$STACK-ecr"
HERE="$(cd "$(dirname "$0")" && pwd)"
read -r -a EXTRA <<< "${PARAMS_EXTRA:-}"      # extra overrides: PARAMS_EXTRA="TracingMode=off CaptureContent=false"

log() { printf '\n[%s] %s\n' "$(date -u +%H:%M:%SZ)" "$*"; }
deploy() {  # $1 = stack, $2 = template, rest = parameter overrides
  local stack="$1" template="$2"; shift 2
  aws cloudformation deploy --region "$REGION" --stack-name "$stack" --template-file "$HERE/$template" \
    --capabilities CAPABILITY_IAM --no-fail-on-empty-changeset --tags Project=dsh-langfuse-demo \
    --parameter-overrides "$@"
}
output() {  # $1 = stack, $2 = output key
  aws cloudformation describe-stacks --region "$REGION" --stack-name "$1" \
    --query "Stacks[0].Outputs[?OutputKey=='$2'].OutputValue" --output text
}

build_image() {  # sets IMAGE_URI=<repo>@sha256:<digest>
  log "Step 1. build the image: ECR repository (stack $ECR_STACK), linux/arm64 build, push"
  deploy "$ECR_STACK" ecr-stack.yaml "RepositoryName=$NAME"
  local repo meta
  repo="$(output "$ECR_STACK" RepositoryUri)"
  aws ecr get-login-password --region "$REGION" | docker login --username AWS --password-stdin "${repo%%/*}"
  meta="$(mktemp)"
  docker buildx build --platform linux/arm64 --provenance=false --push \
    -f "$HERE/app/dshmarketing/Dockerfile" -t "$repo:$(date -u +%Y%m%dT%H%M%SZ)" --metadata-file "$meta" \
    "$HERE/app/dshmarketing"   # build context = the agent app (Dockerfile, code, seed data)
  IMAGE_URI="$repo@$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["containerimage.digest"])' "$meta")"
  rm -f "$meta"
}

IMAGE_URI="${IMAGE_URI:-}"
if [[ -z "$IMAGE_URI" ]]; then
  build_image
else
  log "Step 1. skipped: IMAGE_URI given ($IMAGE_URI)"
fi

log "Step 2. create / update the runtime (stack $STACK) with $IMAGE_URI"
deploy "$STACK" agent-stack.yaml "RuntimeName=$NAME" "ImageUri=$IMAGE_URI" ${EXTRA[@]+"${EXTRA[@]}"}
RT_ID="$(output "$STACK" RuntimeId)"
aws bedrock-agentcore-control get-agent-runtime --region "$REGION" --agent-runtime-id "$RT_ID" \
  --query '{status:status,version:agentRuntimeVersion}' --output text
log "done. runtime $RT_ID  arn $(output "$STACK" RuntimeArn)  log group $(output "$STACK" LogGroup)"
