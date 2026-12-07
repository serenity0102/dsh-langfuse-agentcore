# DSH on AgentCore Runtime + AgentCore Observability / self-hosted Langfuse (Ad-marketing agent demo)

An advertising / marketing agent built on **DeepSeek Harness (DSH)**
([deepseek-ai/deepseek-harness](https://github.com/deepseek-ai/deepseek-harness)),
running inside **Amazon Bedrock AgentCore Runtime**, using **Claude Opus 5.5 on Amazon Bedrock**
as the model, with observability in two backends:
**AgentCore Observability** (CloudWatch / X-Ray) and **self-hosted Langfuse on AWS**, same spans in both.

Dual export (`CW_OBSERVABILITY=on|off`, default `on`): every DSH span is exported twice (same trace / span ids) —
to Langfuse and to AgentCore Observability; Python spans come from ADOT; OTLP metrics (`dsh.agent.*`) go to CloudWatch
only and are queried with PromQL (Query Studio). Details: [`agent/README.md`](agent/README.md).

Tracing (stack parameter `TracingMode` in `agent/agent-stack.yaml`): **`plugin` is the default**. Langfuse tracing lives *inside* DSH: the plugin emits a nested trace
`enter_ai_application_system` → `invoke_agent deepseek-harness` → `react step` → `chat <model>` + tools; a small
`langfuse-attrs` glue maps `gen_ai.session.id` → `langfuse.session.id` + tags; `exportMetrics: false` (Langfuse derives
tokens / cost / latency from the GENERATION spans). The invoke response has `trace_id: null` — find the trace by
`sessionId` (= AgentCore session id). 

| Folder | Purpose |
|---|---|
| [`agent/`](agent/README.md) | AgentCore project: DSH entrypoint, marketing persona, sample data, Langfuse tracing (plugin default, adapter fallback) |
| [`infra/`](infra/README.md) | CloudFormation + scripts for self-hosted Langfuse (VPC, EC2, CloudFront VPC origin), only for LangFuse. |
| [`demo/`](demo/README.md) | Demo prompts + end-to-end checks (Langfuse, AgentCore Observability spans and metrics) |


Deploy (us-east-1; needs AWS CLI v2 + Docker with buildx):
```bash
./infra/01-deploy-langfuse.sh      # self-hosted Langfuse (~15 min) + secret langfuse-demo/api-keys
./agent/01-deploy-agent.sh         # agent: step 1 build image (ECR), step 2 create AgentCore Runtime, ~2 min
./demo/run-e2e-observability.sh    # end-to-end check: AgentCore Observability + Langfuse
```
See [RUNBOOK.md](RUNBOOK.md) for step-by-step reproduction, real results, verification and teardown.
