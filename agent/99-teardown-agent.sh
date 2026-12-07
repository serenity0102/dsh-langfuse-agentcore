#!/usr/bin/env bash
# DESTRUCTIVE: delete the agent stacks — runtime + execution role (agent-stack.yaml), then the ECR repository and
# its images (ecr-stack.yaml). Asks you to type the stack name. The runtime's CloudWatch log group is left in place.
set -euo pipefail
REGION="${AGENT_REGION:-us-east-1}"
NAME="${RUNTIME_NAME:-dshmarketing}"
STACK="${STACK_NAME:-dsh-agent-${NAME//_/-}}"
for s in "$STACK" "$STACK-ecr"; do
  aws cloudformation describe-stacks --region "$REGION" --stack-name "$s" --query 'Stacks[0].[StackName,StackStatus]' --output text
done
read -r -p "Type the stack name ($STACK) to delete $STACK and $STACK-ecr: " ans
[[ "$ans" == "$STACK" ]] || { echo "aborted"; exit 1; }
for s in "$STACK" "$STACK-ecr"; do   # runtime first: it references the image in the repository
  aws cloudformation delete-stack --region "$REGION" --stack-name "$s"
  aws cloudformation wait stack-delete-complete --region "$REGION" --stack-name "$s"
  echo "deleted $s"
done
