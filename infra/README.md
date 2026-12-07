# infra/ — self-hosted Langfuse v3 for the DSH AgentCore demo

## Purpose
Runs a private Langfuse v3 instance that the AgentCore Runtime agent (`../agent/`) sends
OpenTelemetry traces to. Demo/sandbox only (single EC2, no HA, no backups).

```
Internet ──HTTPS──▶ CloudFront (default cert, redirect-to-https, CachingDisabled,
                    AllViewerExceptHostHeader, adds X-Origin-Verify)
                      └─VPC Origin (service ENI in private subnet) ──HTTP:3000──▶
EC2 t3.xlarge, private subnet, no public IP, IMDSv2 (hop limit 1), SSM only, 50 GB gp3 encrypted
  └─ docker compose: origin-proxy(nginx :3000, validates X-Origin-Verify) ─▶ langfuse-web
                     langfuse-worker, postgres, clickhouse, redis, minio  (no published ports)
Egress: private subnet ─▶ NAT GW (public subnet) ─▶ IGW   (image pulls, SSM, Secrets Manager)
```

## Files
| File | What it does |
|---|---|
| `langfuse-stack.yaml` | CloudFormation: VPC, VPC BPA exclusions (VPC egress + private-subnet bidirectional), IGW, NAT, 1 public + 1 private subnet (same AZ), SG, IAM role, launch template, EC2, CloudFront VPC origin + distribution |
| `instance/docker-compose.yml` | Langfuse v3 compose (adapted from upstream; no default creds, no published ports except the proxy) |
| `instance/nginx/default.conf.template` | Origin proxy: 403 unless `X-Origin-Verify` matches the secret (mounted as a directory) |
| `instance/bootstrap.sh` | Runs on EC2 via SSM: renders `.env` (mode 600) from Secrets Manager, `docker compose up -d` |
| `01-deploy-langfuse.sh` | Idempotent deploy/update: secrets → stack → contract secret host → push bundle via SSM → wait healthy |
| `02-verify-langfuse.sh` | Health, anonymous 401s, authenticated project lookup, OTLP ingest round-trip, SG/IMDS/header-gate checks |
| `99-teardown.sh` | Deletes stack + secrets (asks for confirmation). Not run automatically |
| `DEPLOY-NOTES.md` | Actual commands and outputs from the deployment (no secret values) |

## Boundaries / contract
- Owns only resources tagged `Project=dsh-langfuse-demo` in stack `dsh-langfuse-demo`, plus secrets `langfuse-demo/*`.
- Does not touch `../agent/`. The agent consumes **`langfuse-demo/api-keys`** (us-east-1):
  `{"host": "https://<cloudfront-domain>", "public_key": "pk-lf-...", "secret_key": "sk-lf-..."}`.
  OTLP endpoint: `<host>/api/public/otel/v1/traces`, header `Authorization: Basic base64(pk:sk)`.
- Admin UI login: **`langfuse-demo/admin`** `{"email","password"}`. Other secrets:
  `langfuse-demo/app-secrets` (NEXTAUTH_SECRET, SALT, ENCRYPTION_KEY, DB/ClickHouse/Redis/MinIO passwords),
  `langfuse-demo/origin-verify` (`{"value"}` for the CloudFront custom header).

## Security conventions
- **Audience gate** = Langfuse's own auth: UI login (signup disabled, `AUTH_DISABLE_SIGNUP=true`; single
  admin created via `LANGFUSE_INIT_*`) and API Basic auth with project keys. Anonymous callers get the
  sign-in page / HTTP 401.
- **Network**: SG inbound is only TCP 3000 from `com.amazonaws.global.cloudfront.origin-facing`
  (`pl-3b927c52` in us-east-1); never `0.0.0.0/0`. Egress only TCP 443. No SSH, no key pair, no public IP.
- **Defense in depth**: CloudFront injects `X-Origin-Verify`; the nginx origin proxy on the instance
  returns 403 when it is missing or wrong (so even another CloudFront distribution in the prefix list
  cannot use this origin). The header is stripped before reaching Langfuse.
- **Datastores** (postgres, clickhouse, redis, minio) publish no host ports; reachable only on the compose network.
- **Secrets** are generated once by `01-deploy-langfuse.sh` (Python `secrets`), stored in Secrets Manager,
  passed via `file://` (never argv), and never printed. CloudFront reads the header value via a
  CloudFormation `{{resolve:secretsmanager:...}}` dynamic reference.
- **IMDSv2 required, hop limit 1** — containers cannot obtain the instance role credentials.
- **VPC Block Public Access**: the account has BPA `block-ingress` in us-east-1. The stack creates two
  `AWS::EC2::VPCBlockPublicAccessExclusion` resources:
  - VPC-wide `allow-egress` — outbound via NAT for image pulls / SSM / Secrets Manager.
  - **Private subnet only** `allow-bidirectional` — required by CloudFront VPC origins, which refuse to
    place their service ENI in a subnet still under BPA (`allow-egress` was tried first and failed; see
    DEPLOY-NOTES Issue 3). The private subnet has no IGW route and no public IPs, so no internet ingress
    path is opened; the public (NAT) subnet stays egress-only.
  NAT, routes and the EC2 instance `DependsOn` the VPC exclusion; the VPC origin `DependsOn` the subnet
  exclusion. The 3 pre-existing account exclusions are untouched. Both are deleted with the stack.
- **Region pinning**: scripts use `LANGFUSE_REGION` (default `us-east-1`), deliberately not `AWS_REGION`.

## Known limitations (demo)
- Single instance / single AZ, local Docker volumes: no HA, no backups. For production use the Langfuse
  AWS reference (ECS/EKS + Aurora + ElastiCache + ClickHouse + S3).
- Browser media uploads (presigned MinIO URLs) are not exposed; trace/observation ingestion is unaffected.
- No CloudFront access logs / WAF configured.
- Images use moving tags (`langfuse:3`, `clickhouse-server` latest) like upstream; pin digests for repeatability.

## Usage
```bash
./01-deploy-langfuse.sh   # deploy or update (idempotent)
./02-verify-langfuse.sh   # verify
./99-teardown.sh          # destroy (interactive confirm)
```
Troubleshoot on the instance (no SSH): `aws ssm start-session --target <instance-id>` then
`cd /opt/langfuse && sudo docker compose ps && sudo docker compose logs --tail 100 langfuse-web`.
