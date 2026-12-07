# dsh/plugin-profile — pinned DSH plugin set for the `sdk` profile

Purpose: the exact plugin dependency tree baked into the image's DSH home template (`/opt/dsh-home-template`).

| File | Role |
|---|---|
| `package.json` | Profile manifest: `@loongsuite/dsh-plugin` 0.1.3 + `dsh-langfuse-attrs` + `dsh-cw-export` (`file:`), bundle order, `pnpm.overrides` pinning every transitive package to the plugin authors' tested set |
| `pnpm-lock.yaml` | Frozen lockfile (integrity for every package); `install.sh` also checks the two reviewed LoongSuite hashes |
| `install.sh` | `install.sh <dsh> <home>`: init profile, copy manifest/lock/glue, `dsh plugin --profile sdk install --frozen-lockfile --ignore-scripts`, assert both rows are in the composed profile |
| `langfuse-attrs/` | First-party glue plugin: `gen_ai.session.id` -> `langfuse.session.id` + `session.id`, adds `langfuse.trace.tags` |
| `cw-export/` | First-party glue plugin: second BatchSpanProcessor + OTLP proto exporter (already-pinned OTel modules, no new packages) copying the plugin's spans to the loopback relay in `cw_observability.py` (AgentCore Observability) |

Boundaries: build-time only (Dockerfile `dsh-plugins` stage or a local template); runtime never runs npm/pnpm.
Configuration lives in `../langfuse-plugin.patch.yml` / `../cw-observability.patch.yml`, not here (`cordis.patch.yml` of the profile stays empty).

Conventions: any version change = regenerate the lock in a scratch DSH home and re-run the security review
(integrity, lifecycle scripts, network egress of the new versions).
