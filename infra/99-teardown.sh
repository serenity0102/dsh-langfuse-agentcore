#!/usr/bin/env bash
# Tear down the Langfuse demo: deletes the CloudFormation stack (VPC, BPA exclusion,
# NAT, EC2 + all Langfuse data, VPC origin, CloudFront) and the langfuse-demo/* secrets.
# DESTRUCTIVE and irreversible. Requires typing the stack name to confirm.
set -euo pipefail
REGION="${LANGFUSE_REGION:-us-east-1}"   # deliberately NOT $AWS_REGION (may point elsewhere)
STACK="${STACK_NAME:-dsh-langfuse-demo}"
PREFIX="${SECRET_PREFIX:-langfuse-demo}"

echo "This deletes stack '$STACK' (incl. VPC BPA exclusion, EC2 and all trace data) and secrets $PREFIX/* in $REGION."
read -r -p "Type the stack name to confirm: " ans
[[ "$ans" == "$STACK" ]] || { echo "aborted"; exit 1; }

# CloudFront distribution disable + delete is handled by CloudFormation (takes ~5-15 min).
aws cloudformation delete-stack --region "$REGION" --stack-name "$STACK"
echo "waiting for stack delete..."
aws cloudformation wait stack-delete-complete --region "$REGION" --stack-name "$STACK"
echo "stack deleted (BPA exclusion removed with it)"

for s in app-secrets admin api-keys origin-verify; do
  aws secretsmanager delete-secret --region "$REGION" --secret-id "$PREFIX/$s" \
    --force-delete-without-recovery --query Name --output text || true
done
echo "teardown complete"
