# RUNBOOK — DSH marketing agent on AgentCore Runtime → AgentCore Observability + self-hosted Langfuse

Reproduce the whole demo in order. Every step lists purpose, command, the **actual result** of the recorded run,
and how you verify it yourself. One demo script: `demo/run-e2e-observability.sh` (§3). Agent deploy: `agent/DEPLOY-NOTES.md`.

## 0. Prerequisites

| Item | Used |
|---|---|
| AWS account / region | demo account, **us-east-1**, Admin creds (`aws sts get-caller-identity`) |
| Bedrock model access | inference profile `us.anthropic.claude-opus-5-5` ACTIVE |
| Tools | AWS CLI v2, Docker with buildx (builds the linux/arm64 agent image), Python 3 + boto3 (demo checks). No agentcore CLI / CDK / Node needed |
| AgentCore Observability | CloudWatch Transaction Search enabled once per account/region: `aws xray get-trace-segment-destination` → `CloudWatchLogs` / `ACTIVE` ([how to enable](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/observability-get-started.html)) |
| Region pinning | Scripts pin us-east-1 (`LANGFUSE_REGION`, `DSH_BEDROCK_REGION`). **Do not rely on `$AWS_REGION`** — a stray `us-west-2` caused a mis-deploy once |
| VPC Block Public Access | Check: `aws ec2 describe-vpc-block-public-access-options --region us-east-1` → was `block-ingress`, exclusions allowed. The stack adds its own exclusions |

## 1. Deploy self-hosted Langfuse (`infra/`)

Deployed first because the agent reads the Langfuse keys (`langfuse-demo/api-keys`) when DSH starts;
AgentCore Observability needs no infrastructure of its own (§2a).

Purpose: Langfuse v3 (web, worker, Postgres, ClickHouse, Redis, MinIO) on EC2 in a private subnet, exposed only via
CloudFront VPC origin; signup disabled; org/project/admin/API keys seeded; keys in Secrets Manager.

```bash
cd infra && ./01-deploy-langfuse.sh      # idempotent; ~15 min (CloudFront dominates)
```

Actual result: stack `dsh-langfuse-demo` CREATE_COMPLETE 04:08Z; outputs
`CloudFrontUrl=https://<langfuse-cloudfront-domain>`, `InstanceId=<instance-id>`, `DistributionId=<distribution-id>`,
`VpcId=<vpc-id>`, BPA exclusions `<bpa-exclusion-vpc-id>` (VPC, allow-egress) and
`<bpa-exclusion-subnet-id>` (private subnet, allow-bidirectional). Secret `langfuse-demo/api-keys` = `{host, public_key, secret_key}`.

Two failures fixed on the way:
- CloudFront VPC origin rejected while the subnet is under BPA → subnet-level allow-bidirectional exclusion (subnet has no IGW route).
- origin-verify nginx crash loop (`map_hash_bucket_size`) → 504 → `if` comparison instead of `map`.

Verify yourself:
```bash
cd infra && ./02-verify-langfuse.sh
# expected: health 200 {"status":"OK","version":"3.227.1"}; projects without auth 401, with pk:sk 200 (dsh-demo);
#           signup 422 "Sign up is disabled."; OTLP POST 200 and trace readable; SG inbound only pl-3b927c52:3000;
#           request on the instance without X-Origin-Verify → 403
```
UI login: `https://<langfuse-cloudfront-domain>` with the creds in secret `langfuse-demo/admin` (read in the console; don't paste into chat/logs).

## 2. Build & deploy the DSH agent to AgentCore Runtime (`agent/`)

Purpose: arm64 container with a Python `BedrockAgentCoreApp` entrypoint driving DSH (`deepseek-harness-sdk==0.2.3a3` →
`dsh --profile sdk`), model Bedrock Opus 5.5 via `llm-pi-ai` with the execution role, marketing persona + seed data,
telemetry to AgentCore Observability (§2a) and Langfuse in `plugin` mode (§2b): `@loongsuite/dsh-plugin` inside the dsh child exports OTel spans to
`<host>/api/public/otel/v1/traces`; credentials from `langfuse-demo/api-keys`, read when the DSH runtime starts.

One script, two CloudFormation steps: step 1 builds the image (`agent/ecr-stack.yaml`: ECR repository; docker buildx
linux/arm64 + push), step 2 creates the runtime (`agent/agent-stack.yaml`: least-privilege execution role + AgentCore
Runtime, pinned to the image digest); parameters and IAM: `agent/DEPLOY-NOTES.md`.
```bash
./agent/01-deploy-agent.sh      # step 1 build image (ECR + buildx + push), step 2 create runtime (role + runtime); ~2 min
# options: RUNTIME_NAME=<name> (default dshmarketing), PARAMS_EXTRA="CaptureContent=false TracingMode=off",
#          IMAGE_URI=<repo>@sha256:<digest> (CI built the image: deploy only)
```
Actual result (2026-12-07, parallel test stacks `RUNTIME_NAME=dshmarketing_cfn`): from scratch step 1 1 m 18 s, step 2
49 s -> runtime `READY`; re-run without changes 23 s ("No changes to deploy");
log group `/aws/bedrock-agentcore/runtimes/<cfn-runtime-id>-DEFAULT`
with the AgentCore-managed X-Ray resource policy. IAM: Bedrock only the Opus 5.5 profile + its foundation model,
Secrets Manager only `langfuse-demo/api-keys-??????`, logs only the runtime's own log group.

Verify yourself:
```bash
aws bedrock-agentcore-control list-agent-runtimes --region us-east-1 \
  --query "agentRuntimes[?agentRuntimeName=='dshmarketing'].[agentRuntimeId,status]" --output text   # → <runtime-id> READY
echo "Create a file hello.py that prints the 10th Fibonacci number, run it, and tell me the output." > /tmp/p.txt
python3 demo/invoke.py dshmarketing "dsh-check-$(date +%s)-$(openssl rand -hex 8)" /tmp/p.txt
# expected: final_response contains 55, finish_reason "completed", tracing "plugin", trace_id null
#           (plugin mode: find the trace in Langfuse by sessionId = the session id above)
```

### 2a. AgentCore Observability — dual export (`CW_OBSERVABILITY=on`, default; deployed 2026-12-04 02:44Z, runtime v4)
Purpose: the same sessions/traces/spans in Langfuse AND CloudWatch GenAI Observability / X-Ray Transaction Search.
Design + IAM + pitfalls: `agent/README.md`; deploy: `agent/DEPLOY-NOTES.md`.

| Source | -> AgentCore Observability (CloudWatch runtime log group, stream `spans`) | -> Langfuse |
|---|---|---|
| Python (ADOT `opentelemetry-instrument`, `aws-opentelemetry-distro==0.24.0`) | ADOT SigV4 export (+ logs -> `otel-rt-logs`) | 2nd processor on the ADOT provider |
| DSH plugin spans (ENTRY/AGENT/STEP/LLM/TOOL) | `cw-export` glue -> 127.0.0.1 relay -> SigV4 -> X-Ray OTLP | plugin exporter (unchanged) |
| DSH notifications not mapped by the plugin (system prompt, failed attempts, jobs, ...) | `dsh.event *` Python spans | same |
| DSH GenAI metrics (`gen_ai.client.*`) + agent metrics (`dsh.agent.*`, `cw_metrics.py`, since runtime v5) | relay -> CloudWatch OTLP metrics (delta; query with **PromQL**, not ListMetrics) | n/a (Langfuse: traces only) |

IAM for it (in `agent/agent-stack.yaml`): `xray:PutTraceSegments`, `cloudwatch:PutMetricData`, log writes and
`logs:PutResourcePolicy` on the runtime's own log group only (AgentCore uses the latter to let X-Ray deliver spans into
that log group; without it they land in `aws/spans`).
Switch off: `PARAMS_EXTRA="CwObservability=off" ./agent/01-deploy-agent.sh` -> plain `python -m main` (ENTRYPOINT `otel-switch.sh`), Langfuse plugin only.
Verify yourself: runtime log group, a `runtime-logs` stream: `Invocation done ... cw_relay={'traces': N, 'metrics': M, 'errors': 0}`.

### 2b. Langfuse tracing modes (stack parameter `TracingMode`)

| Mode | How Langfuse is wired | trace_id in response |
|---|---|---|
| `plugin` (default since 2026-12-03 09:46Z) | **Injected into DSH (Node)**: `@loongsuite/dsh-plugin@0.1.3` (pinned + lockfile + integrity, `--ignore-scripts`, baked into the image) exports OTel GenAI traces; first-party `langfuse-attrs` glue maps `gen_ai.session.id` → `langfuse.session.id` | `null` (find by sessionId) |
| `adapter` (fallback / 备用, not deployed) | `tracing.py`: Python maps DSH SDK notifications via the Langfuse Python SDK into a flat `dsh-invocation` trace | returned (32-hex) |
| `off` | no tracing | `null` |

Keys: `plugin_tracing.py` (reusing the secret loader in `tracing.py`) reads `langfuse-demo/api-keys` and builds endpoint
`<host>/api/public/otel/v1/traces` + Basic auth; `main.py` passes them **only to the dsh child env** (`DSH_LANGFUSE_*`,
read by `!!js` expressions in `dsh/langfuse-plugin.patch.yml`; never written to files; generic
`OTEL_EXPORTER_OTLP_*` not used). `DSH_TRACE_CAPTURE_CONTENT=true` for the demo (prompts/tool I/O go to Langfuse) —
set `false` in production. `exportMetrics: false` — Langfuse derives tokens / cost / latency from the GENERATION
spans. A security review of the plugin was done (approve with conditions,
all applied: version pinned, lockfile + integrity, `--ignore-scripts`). Switch mode: `PARAMS_EXTRA="TracingMode=adapter" ./agent/01-deploy-agent.sh`.

## 3. End-to-end demo — `demo/run-e2e-observability.sh`

**Purpose**: invoke the deployed runtime with the prompts in `demo/prompt-marketing.txt` (3 turns in ONE AgentCore
session: full marketing task + 2 follow-up questions), then prove both backends hold the same session:
1. AgentCore Observability: CloudWatch spans of the runtime log group + span-level parity by span id with Langfuse (`check-observability.py`)
2. AgentCore Observability metrics: CloudWatch OTLP metrics, cross-checked against those spans (`check-metrics.py`)
3. Langfuse: every turn's traces grouped under the sessionId, 2 traces per turn (`check-session.py`)

(Script output order: step 2 Langfuse, step 3 AgentCore Observability + parity, step 4 metrics.) Exit != 0 if any turn fails,
any container-originated span is missing on either side, or a metric is missing / differs from the spans.
```bash
./demo/run-e2e-observability.sh            # all prompts (3 turns), ~5–6 min + indexing
TURNS=1 ./demo/run-e2e-observability.sh    # single turn, ~3 min + indexing
# keys injected via asm-exec, never printed; output -> demo/out-observability/ (created at run time)
```

**Actual result** (CloudFormation-deployed runtime, 2026-12-07 09:07–09:16 UTC, `RUNTIME_NAME=dshmarketing_cfn`, 3 turns,
session `dsh-obs-1796634384-e1f831fdaf074baf`):
```
turns: 161 s / 21 s / 76 s, all completed (plugin)
AgentCore Observability: 6 traces, container spans 69/69 (missing in CloudWatch 0, missing in Langfuse 0),
                         LLM spans 11/11, tokens in 284566/284566 out 22453/22453  -> PARITY OK
metrics:  dsh.agent.invocations sum{finish_reason=completed,tracing.mode=plugin} 3   dsh.agent.turn.steps count 3 / sum 11
          dsh.agent.tool.calls bash 6, read 2, write 1 (error=false)                 dsh.agent.job.duration count 6
          dsh.agent.llm.cache.tokens cache_read 250095, cache_creation 34443         dsh.agent.invocation.duration count 3 / sum 241.96 s
          gen_ai.client.operation.duration count{chat} 11                            gen_ai.client.token.usage input 284566, output 22453
          cross-checks vs spans: all OK  -> METRICS OK
Langfuse: 6 traces under the sessionId (2 per turn)  -> PASS
```
Same checks on the earlier agentcore-CLI deployment (2026-12-04, runtime v5): container spans 69/69, LLM spans 11/11,
19/19 metric cross-checks OK — the deploy path does not change the telemetry.

Each invocation = 2 traces in one session: Python `POST /invocations` (+ `dsh.event *`) and the DSH agent trace
(the plugin starts from ROOT_CONTEXT; DSH has no trace-context propagation) — correlated by `session.id`.
Follow-up turns keep the conversation context (same microVM, same DSH session; observed in the recorded runs): turn 2 re-allocates turn 1's budget,
turn 3 rewrites turn 1's 小红书 copy without re-reading the data.

**Verify yourself** (`<sid>` = session id printed in step 1 of the script):
- AgentCore Observability: CloudWatch console → GenAI Observability → Bedrock AgentCore → agent `dshmarketing` (your `RUNTIME_NAME`)
  → Sessions → `<sid>`; or Logs Insights on `/aws/bedrock-agentcore/runtimes/<runtime-id>-DEFAULT` (stack output `LogGroup`):
  `filter @logStream = "spans" and attributes.session.id = "<sid>" | stats count(*) by scope.name, name`.
- Metrics: OTLP metrics live in CloudWatch's OpenTelemetry metrics store, **PromQL only** (not in ListMetrics; needs
  `cloudwatch:GetMetricData` + `cloudwatch:ListMetrics`). Console CloudWatch → **Query Studio** → PromQL → **Editor** mode, e.g.
  `sum by ("gen_ai.tool.name") (sum_over_time({"dsh.agent.tool.calls", "@resource.cloud.resource_id"=~".*<runtime-id>.*"}[1h]))`
  or `sum by ("gen_ai.token.type") (histogram_sum(sum_over_time({"gen_ai.client.token.usage"}[1h])))`
  (delta series: `sum_over_time`, not `rate`; range at most 1 d, so run the demo first); API:
  `python3 demo/check-metrics.py <runtime-id> <start_epoch> <out_dir> 3`.
- Langfuse: UI → Sessions → `<sid>` (2 traces per turn; set the time range to cover the run).

## 4. Cost (estimate, us-east-1)

> **Disclaimer**: for reference only. Figures are rough estimates from public on-demand pricing at the time of writing
> (2026-12) for this demo's sizing; actual cost depends on usage, region and current AWS pricing, and **may change**.
> Check the [AWS Pricing Calculator](https://calculator.aws/) and the service pricing pages before relying on them.

| Item | Monthly |
|---|---|
| Langfuse EC2 t3.xlarge + 50 GB gp3 | ~$125 |
| NAT gateway (+ data) | ~$33 |
| CloudFront, Secrets Manager (4), public IP for NAT | ~$7–10 |
| AgentCore Runtime | pay per active vCPU/GB-second only (idle = ~$0) |
| AgentCore Observability | per use: X-Ray / Transaction Search span ingestion + CloudWatch Logs ingestion/storage of the runtime log group (measured: 46 spans = 0.58 MB of span JSON per marketing run, content capture on) + CloudWatch OTLP metrics (per-GB ingestion; demo exports every 10 s — use 60 s in production) |
| Bedrock Opus 5.5 | per run ~12–15k output + ~110–115k cached input tokens |
| **Total idle infra** | **≈ $165 / month (≈ $5.4 / day)** |

## 5. Teardown (destructive — confirm before running)

```bash
./agent/99-teardown-agent.sh                                 # asks for the stack name; deletes runtime stack, then ECR stack + images
cd infra && ./99-teardown.sh                              # asks you to type the stack name; deletes stack (VPC, EC2 + data,
                                                             # CloudFront, BPA exclusions) and langfuse-demo/* secrets
```
Left behind intentionally: CloudWatch log group of the runtime; account-level CloudWatch Transaction Search setting
(enabled once per account, see §0); the 3 pre-existing BPA exclusions in the account are untouched.
