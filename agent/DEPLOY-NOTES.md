# DEPLOY-NOTES — deploy the DSH marketing agent to AgentCore Runtime

One script, two CloudFormation steps (us-east-1). No agentcore CLI, CDK or Node needed.

## Prerequisites
- AWS CLI v2 with credentials; Docker with buildx (linux/arm64: native on Apple Silicon / Graviton, QEMU elsewhere).
- `infra/01-deploy-langfuse.sh` done (secret `langfuse-demo/api-keys`); Bedrock access to `us.anthropic.claude-opus-5-5`.
- CloudWatch Transaction Search enabled once per account/region (AgentCore Observability):
  `aws xray get-trace-segment-destination --region us-east-1` → `CloudWatchLogs` / `ACTIVE`; if not, see
  [Get started with AgentCore Observability](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/observability-get-started.html).

## Deploy
```bash
./agent/01-deploy-agent.sh            # from the repo root; idempotent, re-run after code changes
```
| Step | Template / command | Creates |
|---|---|---|
| 1. build the image | `ecr-stack.yaml` (stack `dsh-agent-<name>-ecr`), then `docker buildx build --platform linux/arm64 -f app/dshmarketing/Dockerfile app/dshmarketing --push` | ECR repository `<name>` + image `<repo>@sha256:<digest>` |
| 2. create the runtime | `agent-stack.yaml` (stack `dsh-agent-<name>`), `ImageUri=<repo>@sha256:<digest>` | execution role + AgentCore Runtime `<name>` |

Options: `RUNTIME_NAME=<name>` (default `dshmarketing`); `PARAMS_EXTRA="CaptureContent=false TracingMode=off CwObservability=off"`
(stack parameters; `CaptureContent=false` for production); `IMAGE_URI=<repo>@sha256:<digest>` skips step 1 (image
built and scanned by CI). Same code = same digest = "No changes to deploy"; new code = new digest = runtime update.

Execution role (least privilege): pull its own image; invoke only the Opus 5.5 inference profile + its foundation model;
read only `langfuse-demo/api-keys`; logs only on `/aws/bedrock-agentcore/runtimes/<name>-*`, including
`logs:PutResourcePolicy` — at runtime create/update AgentCore uses it to let X-Ray write spans into the runtime log
group (without it spans land in `aws/spans`); X-Ray + `cloudwatch:PutMetricData` for AgentCore Observability.
Inbound auth: AgentCore default SigV4 (IAM); network mode `PUBLIC` (outbound only).

Actual result (2026-12-07, `RUNTIME_NAME=dshmarketing_cfn`): from scratch step 1 1 m 18 s, step 2 49 s → `READY`;
re-run without changes 23 s. `./demo/run-e2e-observability.sh` on it: 3 turns PARITY OK (69/69 spans), METRICS OK, PASS.

## Verify
```bash
aws cloudformation describe-stacks --stack-name dsh-agent-dshmarketing --region us-east-1 --query 'Stacks[0].Outputs'
#   RuntimeId, RuntimeArn, LogGroup
aws logs describe-resource-policies --policy-scope RESOURCE --region us-east-1 \
  --resource-arn arn:aws:logs:us-east-1:<ACCOUNT_ID>:log-group:<LogGroup>   # → Sid XRayTransactionSearchAccess
./demo/run-e2e-observability.sh       # invoke + AgentCore Observability + Langfuse checks → PASS
```

## Teardown
```bash
./agent/99-teardown-agent.sh          # type the stack name; deletes the runtime stack, then the ECR stack + images
```
The runtime log group stays (delete it yourself if wanted).

## Alternative: AgentCore CLI quick start
To start a new agent from a template, `agentcore create` + `agentcore deploy` scaffold and deploy one in a few commands:
[Get started with the AgentCore CLI](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-get-started-cli.html).
