# DSH on AgentCore Runtime + self-hosted Langfuse (Ad-marketing agent demo)

An advertising / marketing agent built on **DeepSeek Harness (DSH)**
([deepseek-ai/deepseek-harness](https://github.com/deepseek-ai/deepseek-harness)),
running inside **Amazon Bedrock AgentCore Runtime**, using **Claude Opus 5.5 on Amazon Bedrock**
as the model, with observability in two backends: **self-hosted Langfuse on AWS** and
**AgentCore Observability** (CloudWatch / X-Ray), same spans in both.

```
caller ──SigV4──▶ AgentCore Runtime (arm64 container, us-east-1)
                   └─ Python entrypoint (BedrockAgentCoreApp)
                        ├─ plugin_tracing.py: Secrets Manager langfuse-demo/api-keys → DSH_LANGFUSE_* env (dsh child only)
                        └─ DSH Python SDK ──stdio JSON-RPC──▶ dsh --profile sdk (Node)
                                                                ├─ llm-pi-ai → Bedrock us.anthropic.claude-opus-5-5 (IAM role)
                                                                └─ @loongsuite/dsh-plugin@0.1.3 (OTel GenAI spans)
                                                                     └─ OTLP/HTTP <host>/api/public/otel/v1/traces
                                                                          ──▶ CloudFront ──VPC Origin──▶ EC2 (private subnet)
                                                                                                          └─ Langfuse v3 docker compose
                                                                └─ cw-export (2nd span processor) ──▶ 127.0.0.1 relay (cw_observability.py)
                        ADOT opentelemetry-instrument (Python spans) ─┐      └─ SigV4 (execution role)
                        cw_metrics.py (OTLP metrics) ─────────────────┴──▶ AgentCore Observability: X-Ray /v1/traces, CloudWatch /v1/metrics
```

Dual export (`CW_OBSERVABILITY=on|off`, default `on`): every DSH span is exported twice (same trace / span ids) —
to Langfuse and to AgentCore Observability; Python spans come from ADOT; OTLP metrics (`dsh.agent.*`) go to CloudWatch
only and are queried with PromQL (Query Studio). Details: [`agent/README.md`](agent/README.md).

Tracing (stack parameter `TracingMode` in `agent/agent-stack.yaml`): **`plugin` is the default and is deployed**
(since 2026-12-03 09:46Z). Langfuse tracing lives *inside* DSH: the plugin emits a nested trace
`enter_ai_application_system` → `invoke_agent deepseek-harness` → `react step` → `chat <model>` + tools; a small
`langfuse-attrs` glue maps `gen_ai.session.id` → `langfuse.session.id` + tags; `exportMetrics: false` (Langfuse derives
tokens / cost / latency from the GENERATION spans). The invoke response has `trace_id: null` — find the trace by
`sessionId` (= AgentCore session id). Fallback (备用, not deployed): `TRACING_MODE=adapter` — `tracing.py` maps DSH SDK
notifications with the Langfuse Python SDK into a flat `dsh-invocation` trace and returns its `trace_id`.

| Folder | Purpose |
|---|---|
| [`agent/`](agent/README.md) | AgentCore project: DSH entrypoint, marketing persona, sample data, Langfuse tracing (plugin default, adapter fallback) |
| [`infra/`](infra/README.md) | CloudFormation + scripts for self-hosted Langfuse (VPC, EC2, CloudFront VPC origin) |
| [`demo/`](demo/README.md) | Demo prompts + end-to-end checks (Langfuse, AgentCore Observability spans and metrics) |

Contract between the two parts: Secrets Manager secret `langfuse-demo/api-keys` (us-east-1)
with JSON `{"host","public_key","secret_key"}`.

Deploy (us-east-1; needs AWS CLI v2 + Docker with buildx):
```bash
./infra/01-deploy-langfuse.sh      # self-hosted Langfuse (~15 min) + secret langfuse-demo/api-keys
./agent/01-deploy-agent.sh         # agent: step 1 build image (ECR), step 2 create AgentCore Runtime, ~2 min
./demo/run-e2e-observability.sh    # end-to-end check: AgentCore Observability + Langfuse
```
See [RUNBOOK.md](RUNBOOK.md) for step-by-step reproduction, real results, verification and teardown.
