# Draft Lite: Declarative Lint & CI/CD Standardization (Spec 019 Candidate)

Status: **Draft Lite (Decisions Locked, Goldfish-Reviewed)** — Prerequisites: merge `chore/organize-files` before PR 1, confirm the external Claude `image-bump` routine is disabled before deleting `.claude/` in PR 1, and land PR 0 (2-manifest GKE remediation) before PR 3 enables `SEC-01`/`TLS-05`. Promoted to `docs/designs/spec019-declarative-ci-lint.md` in PR 4.

---

## 1. Purpose, Scope, Non-Goals & Contributor Map

`nacfson_pipeline`'s lint, hook, preflight, and GitHub Actions layers grew incrementally ("add, add, add"), leaving stale targets, disconnected scripts, silent skips, and local-vs-CI drift. Spec 019 replaces that sprawl with **one orchestrator** (`mise.toml` + `mise.lock`, paired with `pyproject.toml` + `uv.lock`), **three cohesive single-purpose configs** (`config/gitops-policy.yaml`, `config/build-images.yaml`, [review-policy.json](../../config/review-policy.json)), and **one focused GitOps validator** (`scripts/ci/gitops-check.py`).

Terminology used below: **GAR** (Google Artifact Registry), **GHCR** (GitHub Container Registry), **OCI** (Open Container Initiative for image labels; Oracle Cloud Infrastructure for `infra/oci/`), **Restricted PSS** (Kubernetes Pod Security Standards), **PEP 735** (`[dependency-groups]` in `pyproject.toml`), **`1/n` compute slice** (equal tenant share per [CONTRACT_ISOLATION_BUDGET.md](../../contracts/CONTRACT_ISOLATION_BUDGET.md)), **`merge_group`** (GitHub merge-queue event), and **Antigravity `protojson`** (strict camelCase JSON hook protocol).

### In-Scope (PR 0 Prerequisite + 4 Independently Revertible PRs)

1. **PR 0 — Two-Manifest Live Remediation**: Verify the running `vault-ai-proxy` digest via `nacfson-debug` MCP, pin [ai-proxy.yaml](../../deploy/platform/vault-proxies/ai-proxy.yaml) (`L31`) from `:latest` to `@sha256`, and remove obsolete `forward-auth` from [traefik-middleware.yaml](../../deploy/platform/ingress/traefik-middleware.yaml) (`L4`).

2. **PR 1 — Prune Dead Surfaces & Fix Broken Hooks/Tests**: Relocate `ansible-core==2.21.4` to temporary `infra/oci/ansible/requirements.txt`; delete `bootstrap/`, [cloudbuild.yaml](../../deploy/gcp/cloudbuild.yaml) (keeping live [gar-cleanup-policy.json](../../deploy/gcp/gar-cleanup-policy.json)), `clusters/{vps-k3s,local-k3s}/`, 6 non-Antigravity dot-dirs + `opencode.json`, [image-bump-gate.py](../../scripts/hooks/image-bump-gate.py), [sync-github-issues.py](../../scripts/hooks/sync-github-issues.py), and `tests/issues/`. Fix [.agents/hooks.json](../../.agents/hooks.json), [universal-agent-hook.py](../../scripts/hooks/universal-agent-hook.py), [agent-start-git-fetch.py](../../scripts/hooks/agent-start-git-fetch.py), [check-arch-doc-sync.py](../../scripts/hooks/check-arch-doc-sync.py), [review-cycle.py](../../scripts/hooks/review-cycle.py), `gofmt` drift in [server_test.go](../../services/status-page/internal/web/server_test.go), [docs/platform-architecture.html](../platform-architecture.html) (`kafka-ca`/`oci-link`), and coupled tests.

3. **PR 2 — Declarative Toolchain, Thin Hardened Actions & Pre-Commit Cleanup**: Add `mise.toml` + `mise.lock` (`linux-x64,linux-arm64`), `pyproject.toml` + `uv.lock`, `.yamllint`, `.shellcheckrc`, `config/build-images.yaml`, `.github/actions/setup-tools/action.yml`, and `.github/dependabot.yml`. Delete temporary `infra/oci/ansible/requirements.txt`, [requirements-preflight.txt](../../scripts/ci/requirements-preflight.txt), and [review-gate.yaml](../../.github/workflows/review-gate.yaml). Wire `mise.toml` `tasks.gitops` to legacy scripts until PR 3; refactor [ci.yaml](../../.github/workflows/ci.yaml) (`ci-gate`), [build-images.yaml](../../.github/workflows/build-images.yaml), and [secret-scan.yaml](../../.github/workflows/secret-scan.yaml) (`name: gitleaks`); replace [.githooks/pre-commit](../../.githooks/pre-commit) (pure secret + staged-fmt hook, no review gate); unwrap `mise`/`uv` in [check-cluster-cli-guard.py](../../scripts/hooks/check-cluster-cli-guard.py); and switch `review-cycle.py verify` to `mise run`.

4. **PR 3 — Render-Once Unified GitOps Validator**: Add `config/gitops-policy.yaml`, `scripts/ci/gitops-check.py` + `scripts/ci/gitops_check/`, and a closed-world parity test. Switch `mise.toml` `tasks.gitops` and `.agents/skills/network-policy/scripts/check.sh` to `gitops-check.py`; migrate preflight/observability tests; switch [check-version-labels.py](../../scripts/ci/check-version-labels.py) from `skopeo` to `crane`; auto-generate cross-tenant pairwise `proj-*` `must_deny` edges; delete [render-validate.sh](../../scripts/ci/render-validate.sh), [platform-preflight.py](../../scripts/ci/platform-preflight.py), [render-invariants.py](../../scripts/ci/render-invariants.py), [kustomize_render.py](../../scripts/ci/kustomize_render.py), and [gke_edge.py](../../scripts/ci/gke_edge.py); and move [crd-to-jsonschema.py](../../scripts/ci/crd-to-jsonschema.py) to `scripts/optional/`.

5. **PR 4 — Canonical Documentation, Constitution Alignment & Spec Promotion**: Align [CONSTITUTION.md](../governance/CONSTITUTION.md) (Rules 7–9), [AGENTS.md](../../AGENTS.md), [README.md](../../README.md), [DEPENDENCIES.md](../reference/DEPENDENCIES.md), [ARCHITECTURE.md](../reference/ARCHITECTURE.md), [contracts/](../../contracts/README.md), [REVIEW.md](../governance/REVIEW.md), [INDEX.md](../INDEX.md), [SITEMAP.md](SITEMAP.md), and [docs/platform-architecture.html](../platform-architecture.html), and promote this draft to `docs/designs/spec019-declarative-ci-lint.md`.

### Non-Goals

- **No Turing-complete YAML DSL and no hollow YAML stubs**: `config/gitops-policy.yaml` contains only parametric data where editing YAML changes enforcement with zero Python edits. Multi-object/algorithmic invariants live as typed `@rule(id, contract)` Python checks inside `scripts/ci/gitops_check/`.

- **No second orchestrator or extra wrappers**: No `scripts/ci/check.py` mega-CLI, no `lefthook.yml`, `Makefile`, `Taskfile.yml`, classic `pre-commit`, `Dagger`, `Earthly`, `Nix`/`devbox`, `super-linter`/`megalinter`, `trunk`, `pinact` in CI, OPA/Rego, CUE/Timoni, or duplicate in-cluster CEL `ValidatingAdmissionPolicy` rules.

- **Zero live cluster mutations inside PRs 1–4**: Live manifest fixes are isolated to PR 0. Leave [apis.tf](../../infra/gcp/project/apis.tf) (`cloudbuild.googleapis.com`), `deploy/platform/cni/`, VictoriaLogs manifests, and `fluent-bit/legacy-containers.txt` + [log_contract.lua](../../deploy/platform/observability/fluent-bit/log_contract.lua) to dedicated future PRs.

- **Constitution Core Rule 8 compliance**: New TOML, YAML, Python, and workflow files contain zero `#` comments — relying on structured `description`, `contract`, and `reason` data fields instead.

### How to Extend (Contributor Map)

| Change | Files to Edit | Automatically Handled |
| :--- | :--- | :--- |
| **Add a Go service** | `services/<name>/go.mod` + `config/build-images.yaml` (if built) + `docs/platform-architecture.html` | `gofmt`, `go vet`, `go test -race`, `build-images.yaml` trigger & matrix |
| **Add a Python test suite** | `tests/<suite>/test_*.py` (+ `pyproject.toml` if new dep) | `test:python` discovery & CI execution |
| **Add a hosted project `proj-<slug>`** | `deploy/projects/<slug>/`, `clusters/gke/layers.yaml`, `config/network-connectivity.json` (`must_allow`), `config/image-pin-sources.json`, `deploy/platform/tls/`, `status-page` RBAC, `docs/platform-architecture.html` | Pairwise cross-tenant `must_deny`, Restricted PSS, `:latest`/digest & `prune: disabled` Namespace checks |
| **Add a GitOps policy rule** | Parametric rule → `config/gitops-policy.yaml`; complex/cross-doc rule → `@rule(id, contract)` in `scripts/ci/gitops_check/` + unit test | Non-short-circuiting execution & unified `Finding` JSON/text output |

---

## 2. Empirical Baseline Audit

1. **Tool drift & silent skips**: Missing locally: `shellcheck`, `yamllint`, `ansible-lint`, `gitleaks`, `luajit`, `skopeo`, `duckdb`. Version drift: Go (`1.27.3` vs `1.22`/`1.26.9`), Python (`3.13`/`3.14` vs `3.12`), `kubeconform` (`v0.8.0` vs `v0.6.7`). `core.hooksPath` is unset locally. Silent skips: [render-validate.sh](../../scripts/ci/render-validate.sh) (`L109-118`, `kubeconform`), [test_wireguard_declarations.py](../../tests/infra/test_wireguard_declarations.py) (`L48-60,L137-158`, Jinja2), [ci.yaml](../../.github/workflows/ci.yaml) (`L106-110`, Lua `if [ -f ... ]`), and [check-version-labels.py](../../scripts/ci/check-version-labels.py) (`L112-125`, `GHCR_TOKEN` vs `GITHUB_TOKEN` skipping `project-pn-*` on `403`).

2. **Hardcoded lists & skipped suites**: 5 of 11 `tests/*` dirs never run in CI (`tests/hooks` — failing today in [test_agent_start_git_fetch.py](../../tests/hooks/test_agent_start_git_fetch.py) `L109-118` because [agent-start-git-fetch.py](../../scripts/hooks/agent-start-git-fetch.py) `L194-197` omits `--no-prune` — plus `tests/issues`, `tests/debug_signin`, `tests/analytics`, `tests/kafka`). `shellcheck` scans only `./scripts` (missing 7 scripts incl. [.githooks/pre-commit](../../.githooks/pre-commit)); `yamllint` scans only `deploy/ clusters/`; `gateway` & `wg-slot-agent` omit `-race`; `gofmt` drift exists in [server_test.go](../../services/status-page/internal/web/server_test.go) (`L555-563`).

3. **Monolithic preflight & live holes**: [platform-preflight.py](../../scripts/ci/platform-preflight.py) (2,766 LOC) short-circuits at `L2364,L2388,L2408,L2492`, duplicates helpers across 5 scripts, misses live `:latest` in [ai-proxy.yaml](../../deploy/platform/vault-proxies/ai-proxy.yaml) (`L31`), and omits contracted `proj-*` Restricted PSS and several `CiliumNetworkPolicy` bans. [kustomize_render.py](../../scripts/ci/kustomize_render.py) ignores Kustomize `images:`. [ci.yaml](../../.github/workflows/ci.yaml) (`L305-331`) runs [verify-network-policies.py](../../scripts/ci/verify-network-policies.py) 3 times per `gitops-gke` run.

4. **Stale topologies, dead code & unhardened workflows**: [check-arch-doc-sync.py](../../scripts/hooks/check-arch-doc-sync.py) (`L75-86,L124-128`) parses `clusters/vps-k3s/layers.yaml`, checks obsolete `"1395"`/`"5920"`, and lacks a `--branch` diff mode for CI. [review-gate.yaml](../../.github/workflows/review-gate.yaml) (`L25-36`) runs `tests/review_cycle` + `eval` plus exit-0 `classify-risk`/`circuit-breaker` prints and a nightly static-fixture cron. [secret-scan.yaml](../../.github/workflows/secret-scan.yaml) (`L5-7,L10-11`) targets `master`/`001-*`, lacks `merge_group:`, and uses display name `Scan for Leaked Secrets (Gitleaks)`. Zero actions are SHA-pinned (`ludeeus/action-shellcheck@master`).

5. **Broken hooks & worktree crashes**: [.agents/hooks.json](../../.agents/hooks.json) + [universal-agent-hook.py](../../scripts/hooks/universal-agent-hook.py) (`L54-88,L91-113,L148-154,L186-189`) fail open under Antigravity (missing `toolCall.args.CommandLine`, emitting invalid `systemMessage`, plain-text `SessionStart`, wrong `cwd`, hardcoded `.git/review-cycle/receipt.json`). [review-cycle.py](../../scripts/hooks/review-cycle.py) (`L21-22`) also hardcodes `REPO_ROOT / ".git"`, crashing in linked `.worktrees/*`.

---

## 3. Target Declarative Architecture

```mermaid
flowchart LR
  subgraph Configs["Human-Readable Configs (No Comments)"]
    Mise["mise.toml + mise.lock"]
    Py["pyproject.toml + uv.lock"]
    GP["config/gitops-policy.yaml"]
    BI["config/build-images.yaml"]
    RP["config/review-policy.json"]
  end

  subgraph Entry["Shared Entrypoints"]
    Local["Local Dev (mise run ci)"]
    Hook["2-line .githooks/pre-commit"]
    GHA["Sliced Thin GHA (setup-tools -> jobs -> ci-gate)"]
  end

  subgraph Engine["Focused Validator + Standalone Scripts"]
    GitOps["gitops-check.py (kustomize+flux -> kubeconform -> rules -> netpol)"]
    Solo["select-build-images, check-version-labels, shared-values, kafka, wg, doc-sync"]
  end

  Configs --> Entry --> Engine
```

### 3.1 `mise.toml` + `mise.lock` & `pyproject.toml` + `uv.lock`

`mise.toml` is the **sole** orchestrator (Rule 8: zero `#` comments):

```toml
[tools]
go = "1.26.9"
python = "3.12"
uv = "0.7"
terraform = "1.17.2"
flux2 = "2.9.5"
kustomize = "5.6.0"
kubeconform = "0.6.7"
crane = "0.20.3"
shellcheck = "0.11.0"
actionlint = "1.7"
zizmor = "1.7"
gitleaks = "8.24"

[tasks.bootstrap]
description = "Install locked tools, sync Python venv, Ansible collections, and enable git hooks"
run = [
  "mise install --locked",
  "uv sync --locked --all-groups",
  "uv run ansible-galaxy collection install -r infra/oci/ansible/requirements.yml",
  "git config core.hooksPath .githooks",
]

[tasks.doctor]
description = "Verify core mise and uv binaries (opt-in checks for luajit and podman)"
run = "uv run python -c \"import shutil, sys; req=['go','python','uv','terraform','flux','kustomize','kubeconform','crane','shellcheck','actionlint','zizmor','gitleaks']; miss=[t for t in req if not shutil.which(t)]; sys.exit(f'Missing: {miss}' if miss else 0)\""

[tasks.pre-commit]
description = "Fast staged commit hygiene: WireGuard-aware gitleaks and staged fmt check"
depends = ["lint:secrets-staged", "fmt:staged"]

[tasks.lint]
description = "All static checks: fmt, Go vet, Ruff, ShellCheck, yamllint, workflows, Ansible"
depends = ["fmt:check", "lint:go", "lint:python", "lint:shell", "lint:yaml", "lint:workflows", "lint:ansible"]

[tasks.test]
description = "All offline unit tests: Go (-race), Python (auto-discovered), and Lua contract"
depends = ["test:go", "test:python", "test:lua"]

[tasks.declarations]
description = "Validate Terraform roots, GCP shared values, Kafka, and WireGuard declarations plus drift"
depends = ["declarations:terraform", "declarations:platform"]

[tasks.gitops]
description = "Render GKE manifests once -> kubeconform -> policy -> budget and single-pass netpol"
run = "uv run python scripts/ci/gitops-check.py --env gke"

[tasks.ci]
description = "Full local=CI PR gate (terraform init and kubeconform may use cached network schemas)"
depends = ["lint", "test", "declarations", "gitops"]

[tasks."test:integration"]
description = "Opt-in Podman rehearsal suites (tests/kafka)"
run = "uv run python -m unittest discover -s tests/kafka"
```

- **`.githooks/pre-commit`**: Pure fast commit hygiene — guards missing `mise` with an explicit install message, then runs `exec mise run pre-commit` (`gitleaks git --pre-commit --staged` + staged-only `fmt:staged` with `set -o pipefail` printing offending filenames). **Does NOT run `review-cycle.py check-gate`** — commit review rules are owned by project/agent rules ([AGENTS.md](../../AGENTS.md), [REVIEW.md](../governance/REVIEW.md), and Antigravity `PreToolUse`).

- **`.gitleaks.toml` WireGuard rules**: Add custom `[[rules]]` matching `PrivateKey`/`private_key` assignments and bare 44-char base64 lines in `*.key`/`*.conf` files so switching to `gitleaks git --pre-commit --staged` preserves full WireGuard leak blocking.

- **`pyproject.toml` + `uv.lock`**: PEP 735 groups `preflight` (`PyYAML`, `jinja2`), `analytics` (`duckdb`), `ansible` (`ansible-core==2.21.4`, `ansible-lint==26.10.1`), and `lint` (`ruff`, `yamllint`), plus `[tool.ruff]` (`select = ["E9", "F"]` initially). Generate `mise.lock` with `mise lock --platform linux-x64,linux-arm64`.

- **Auto-discovery & fail-loudly semantics**: `test:go` loops over `*/go.mod` with `-race` + `go vet` (plus `tests/kafka/fakenotify/main.go`; verify `go 1.22` stdlib compatibility); `test:python` loops over `tests/*/` excluding `kafka`, `fixtures`, and `review-evals` via `uv run python -m unittest discover -s "$d"`; `lint:shell` scans all tracked shell scripts incl. `.githooks/pre-commit`; `lint:yaml` uses root `.yamllint` (ignoring `**/gotk-components.yaml`); `lint:workflows` runs `actionlint` + `zizmor` (no `pinact` in CI); `test:lua` fails loudly if `luajit` or the Lua test file is missing; `declarations:platform` retains Kafka & WireGuard render-drift checks (`git status --porcelain`).

### 3.2 Three Cohesive Configs (No God-Config, No Hollow Stubs)

1. **`config/gitops-policy.yaml`** — Strictly parametric Kubernetes policy tables (Rule 8: zero `#` comments; editing YAML directly changes enforcement):

```yaml
forbid_kinds:
  - id: ISOL-02
    contract: contracts/CONTRACT_ISOLATION_BUDGET.md
    scope: all
    kinds: [CiliumNetworkPolicy]
  - id: TLS-01
    contract: contracts/CONTRACT_TLS_INGRESS.md
    scope: proj-*
    kinds: [Certificate, TLSStore, Ingress, Secret:kubernetes.io/tls]
    forbid_service_types: [LoadBalancer, NodePort]

image_digests:
  id: SEC-01
  contract: CONSTITUTION.md
  forbid_latest_everywhere: true
  reject_all_zero_sha256: true
  require_sha256_namespaces: [proj-*]
  require_sha256_prefixes:
    - ghcr.io/nacfson/
    - asia-northeast3-docker.pkg.dev/nacfson-pipeline/nacfson-public/

pod_security:
  id: ISOL-01
  contract: contracts/CONTRACT_ISOLATION_BUDGET.md
  scope: proj-*
  pod:
    runAsNonRoot: true
    automountServiceAccountToken: false
    forbidProjectedServiceAccountToken: true
    seccompProfile: RuntimeDefault
  container:
    allowPrivilegeEscalation: false
    readOnlyRootFilesystem: true
    dropCapabilities: [ALL]

ingress_rules:
  id: TLS-05
  contract: contracts/CONTRACT_TLS_INGRESS.md
  require_entrypoints: [websecure]
  require_tls: true
  exempt_routes: [platform/http-to-https]
  require_strip_forged_headers_scopes: [proj-*, platform/status-page]
  forbid_middlewares: [forward-auth]
  forbid_match_template_syntax: true

probe_rules:
  id: PROBE-01
  contract: contracts/CONTRACT_PROBES_READINESS.md
  require_restart_always_kinds: [Deployment]
  scope: proj-*
  origin_env_pair_when_present: [PUBLIC_APP_URL, ALLOWED_ORIGINS]

flux_rules:
  id: FLUX-01
  contract: CONSTITUTION.md
  namespace_prune_disabled: all_rendered
  protected_pvcs:
    - postgres-data-postgres-0
    - postgres-backup-pvc
    - openbao-backup-pvc
    - status-page-data
  force_sync_jobs:
    - postgres-init-job

host_rights_allowlist:
  - namespace: observability
    kind: DaemonSet
    name: fluent-bit
    runAsUser: 0
    privileged: false
    hostPaths:
      - path: /var/log/pods
        readOnly: true
      - path: /var/lib/fluent-bit-state
        readOnly: false
    reason: Reads node container logs and persists offsets
    contract: contracts/CONTRACT_LOG_SCHEMA.md
  - namespace: oci-link
    kind: DaemonSet
    name: wg-slot-agent
    runAsUser: 0
    hostNetwork: true
    addCapabilities: [NET_ADMIN]
    hostPaths:
      - path: /var/lib/fluent-bit-state
        readOnly: true
    reason: Manages WireGuard slot tunnel and reads state metadata
    contract: docs/designs/spec013-oci-kafka-cluster.md
  - namespace: observability
    kind: Deployment
    name: ops-relay
    hostNetwork: true
    reason: Connects over node WireGuard tunnel to OCI Kafka
    contract: docs/designs/spec013-oci-kafka-cluster.md
```

2. **`config/build-images.yaml`** — Strictly the 10 real buildable images (`platform-auth-gateway`, `vault-db-proxy`, `vault-ai-proxy` using `services/vault-proxies/Dockerfile.ai-proxy`, `vault-notify-proxy`, `error-detector`, `ops-relay`, `logcheck` using `services/error-pipeline/Dockerfile.logcheck`, `wg-slot-agent`, `blog-content-mirror`, `status-page`), using simple convention watch paths (`<module>/` for single-image modules; `[<dockerfile>, <module>/go.mod, <module>/go.sum, <module>/cmd/<svc>/, <module>/internal/]` for the 2 multi-binary modules).

3. **[review-policy.json](../../config/review-policy.json)** — Remains sole owner of review risk tiers. PR 1 removes `docs/platform-architecture.html` and `bootstrap/**`; PR 2 adds `mise.toml`, `mise.lock`, `.github/actions/**`, `config/gitops-policy.yaml`, and `config/build-images.yaml`, preserving all existing security `high_paths` (incl. `services/vault-proxies/**`, `.github/workflows/**`, `clusters/**`, `scripts/ci/**`, `deploy/platform/{traefik,ingress,database,status-page,observability}/**`).

### 3.3 Focused GitOps Engine (`scripts/ci/gitops-check.py`) & Standalone Scripts

- **Collapse only shared-stream manifest validators into `scripts/ci/gitops-check.py` + `scripts/ci/gitops_check/`**: Replaces [render-validate.sh](../../scripts/ci/render-validate.sh), [platform-preflight.py](../../scripts/ci/platform-preflight.py), [render-invariants.py](../../scripts/ci/render-invariants.py), [kustomize_render.py](../../scripts/ci/kustomize_render.py) (deleted in favor of ~40 lines calling real `mise`-pinned `kustomize build` + `flux build`), and [gke_edge.py](../../scripts/ci/gke_edge.py). Supports `--env gke` and fixture mode `--candidate <file> --capacity <file> [--baseline <file>] --json` emitting `{"ok": bool, "findings": [{"rule_id", "contract", "object", "detail"}], "summary": {...}}` (exit `0`/`1`/`2`).

- **Render-once 4-stage pipeline**: (1) Hydrate `candidate.yaml` once with real `kustomize`+`flux`, and hydrate detached `baseline.yaml` (`--render-only`, always using the current renderer, cleaned up via `try/finally: git worktree remove --force`); (2) `kubeconform -strict`; (3) Non-short-circuiting evaluation of parametric `config/gitops-policy.yaml` tables plus flat `@rule(id, contract)` domain checks preserving **1-to-1 parity** with all existing contracts (DB, AI/notify gateways, `status-page`, doors, translation/DNS egress, Guaranteed QoS & unbounded containers, spot-pool RWO ban & `50m / 192Mi` backup headroom, `ValidatingAdmissionPolicy`/`ClusterRoleBinding` governance, `projects/` Kustomization kinds & explicit `metadata.namespace`, GKE single L4 LB, and log v3 annotations / env bans); (4) Budget freeze delta + single-pass [verify-network-policies.py](../../scripts/ci/verify-network-policies.py) `--baseline` (auto-generating cross-namespace pairwise `proj-*` `must_deny` rules while retaining the 21 platform/egress/metadata rows in [network-connectivity.json](../../config/network-connectivity.json)).

- **Retained standalone single-purpose scripts (called directly by `mise.toml`)**: [select-build-images.py](../../scripts/ci/select-build-images.py) (reads `config/build-images.yaml`), [check-version-labels.py](../../scripts/ci/check-version-labels.py) (inspects rendered **`proj-*` tenant workloads** via `crane`, NOT platform services), [check-gcp-shared-values.py](../../scripts/ci/check-gcp-shared-values.py) (10 remaining live checks), [kafka-declarations.py](../../scripts/ci/kafka-declarations.py), [wireguard-declarations.py](../../scripts/ci/wireguard-declarations.py), and [check-arch-doc-sync.py](../../scripts/hooks/check-arch-doc-sync.py) (with new `--branch --base origin/main` CI mode). Move [crd-to-jsonschema.py](../../scripts/ci/crd-to-jsonschema.py) to `scripts/optional/`.

- **Closed-world parity test**: One lightweight unit test asserts (a) zero orphan files under `scripts/ci/` or unexpected agent dot-dirs, (b) every `config/build-images.yaml` path and `host_rights_allowlist` entry matches live files/rendered objects, (c) `ci.yaml` `tools:`/`uv-groups:` slices exist in `mise.toml`/`pyproject.toml`, and (d) `infra/gcp/.terraform-version` matches `mise.toml`.

### 3.4 Thin, Sliced & Hardened GitHub Actions Workflows

- **`.github/actions/setup-tools/action.yml`**: Accepts `tools:`, `uv-groups:`, `install-luajit:`, and `install-ansible-collections:` inputs; passes `github_token: ${{ secrets.GITHUB_TOKEN }}` to `jdx/mise-action` (preventing 403 rate limits); caches Go and `~/.ansible/collections` cleanly per job slice.

- **[ci.yaml](../../.github/workflows/ci.yaml)**: Triggers on `push`, `pull_request`, and `merge_group:`. Top-level `permissions: contents: read`, `timeout-minutes` on every job, and safe concurrency (`group: ${{ github.workflow }}-${{ github.event.pull_request.number || github.ref }}`, `cancel-in-progress: ${{ github.event_name == 'pull_request' }}`). Parallel sliced jobs (`lint`, `go-test`, `python-test`, `infra-declarations`, `gitops-gke` running `doc-sync --branch`, and `version-labels` path-scoped to `deploy/projects/**`) funnel into static **`ci-gate`** (`if: always()`, asserting **every** required `needs.<job>.result == 'success'`, closing the `skipped` hole). `version-labels` uses `GHCR_TOKEN` for private `project-pn-*`/`health-*` packages (failing closed on non-fork PRs, explicit skip for forks/Dependabot, never blocking rollbacks on GHCR outages).

- **[build-images.yaml](../../.github/workflows/build-images.yaml)**: Drops hardcoded `on.push.paths:` (letting fast `detect` own filtering 100%), adds OCI labels (`source`, `revision`, `version: sha-${{ github.sha }}`), scopes `packages: write` to `build-and-push`, and SHA-pins actions.

- **[secret-scan.yaml](../../.github/workflows/secret-scan.yaml)**: Sets `name: gitleaks` (matching `main_PR` required check name!), runs pinned `mise` `gitleaks git` over explicit event commit ranges on `push: [main]`, `pull_request: [main]`, and `merge_group:`, with `permissions: contents: read`, concurrency, and `timeout-minutes`.

- **`.github/dependabot.yml`**: Automated `github-actions` 40-char SHA updates. Retire [review-gate.yaml](../../.github/workflows/review-gate.yaml). Post-PR-2: verify exact check-run names in GitHub's PR Checks tab, then require only **`ci-gate`** and **`gitleaks`** in `main_PR` ruleset `24767920`.

### 3.5 Antigravity-Only Agent Hooks & Review Governance

- **[.agents/hooks.json](../../.agents/hooks.json)** (sole active harness, `SessionStart` + `PreToolUse` only, no `Stop`, `cwd = .agents/` — validate live top-level key in PR 1).

- **[universal-agent-hook.py](../../scripts/hooks/universal-agent-hook.py)**: Read `toolCall.args.CommandLine` (accepting `toolInput.CommandLine` only until tests update); emit strict camelCase protojson (`SessionStart`: `{}` or `injectSteps`; `PreToolUse`: `{"decision": "allow"}` or `{"decision": "deny", "reason": "..."}` with zero `systemMessage`); call `review_cycle.get_receipt_path()` at `L186-189` (fixing linked worktrees); remove `check-arch-doc-sync` from `PreToolUse`.

- **[check-cluster-cli-guard.py](../../scripts/hooks/check-cluster-cli-guard.py)** (PR 2): Unwrap `mise exec`/`mise x`/`mise run --` and `uv run`/`uvx` so sub-commands cannot bypass cluster CLI protections (with unit tests).

- **[agent-start-git-fetch.py](../../scripts/hooks/agent-start-git-fetch.py)** (PR 1): Pass `--no-prune` when `AGENT_START_FETCH_PRUNE` is unset (`L194-197`), fixing both production and [test_agent_start_git_fetch.py](../../tests/hooks/test_agent_start_git_fetch.py) (`L109-118`).

- **[check-arch-doc-sync.py](../../scripts/hooks/check-arch-doc-sync.py)** (PR 1): Derive Flux layers from `clusters/gke/layers.yaml`, validate `clusters/gke/capacity.yaml` allocatable (`2870`/`7158`), and add `--branch --base origin/main` CI mode.

- **[review-cycle.py](../../scripts/hooks/review-cycle.py)**: In PR 1, resolve `.git` via `git rev-parse --absolute-git-dir`, delete `_detect_static_findings()` and its unused fallback calls in `run_eval_suite()` (verified: all 4 `tests/review-evals/` fixtures supply explicit `candidate_findings`), delete `specs/**`, and stop unconditional `circuit-breaker` disk writes. In PR 2, delegate `verify` to `mise run` and remove dead `--markdown`.

---

## 4. Industry & OSS Precedents

| Pattern / Tool | Precedent | Verdict |
| :--- | :--- | :--- |
| **`mise` + `uv` + sliced GHA `setup-tools`** | [GitLab GDK `mise`](https://gitlab.com/gitlab-org/gitlab-development-kit/-/blob/main/doc/howto/mise.md), [`jdx/mise-action`](https://github.com/jdx/mise-action), [Astral `uv`](https://docs.astral.sh/uv/) | **Adopted** (with `kustomize` + `crane` pinned, eliminating Python Kustomize emulation & OS `skopeo`) |
| **Static `ci-gate` + SHA pins + `actionlint` + `zizmor`** | [GitHub Rulesets troubleshooting](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets-for-your-repository/troubleshooting-required-status-checks), [Grafana May 2025 post-incident review](https://grafana.com/blog/2025/05/15/grafana-security-update-post-incident-review-for-github-workflow-vulnerability-and-whats-next/), [`zizmor`](https://docs.zizmor.sh/) | **Adopted** (`pinact` dropped from CI — `zizmor` + Dependabot cover it) |
| **Render-once `hydrate -> schema -> rules -> graph`** | [FluxCD](https://github.com/fluxcd/flux2-kustomize-helm-example/blob/main/scripts/validate.sh), [Config Sync](https://cloud.google.com/kubernetes-engine/enterprise/config-sync/docs), [IBM NP-Guard](https://github.com/IBM/network-config-analyzer) | **Adopted** (parametric YAML + flat `@rule` Python checks + single-pass netpol) |
| **`super-linter`/`megalinter`/`Earthly`/`Dagger`/`Nix`/`lefthook`/`pre-commit`/`Rego`/`CUE`/CEL VAPs** | Industry tools | **Rejected/Deferred** (bloat, shutdown, extra layers, extra languages, or split sources of truth) |

---

## 5. Locked Architecture Decisions (`D1–D8`)

| ID | Decision | Choice |
| :--- | :--- | :--- |
| **D1** | **Orchestrator & configs** | `mise.toml` (`+ mise.lock`) + `pyproject.toml` (`+ uv.lock`) + 3 cohesive configs (`gitops-policy.yaml`, `build-images.yaml`, `review-policy.json`); no god-config, no `check.py` mega-CLI |
| **D2** | **Core linters** | `gofmt`, uniform `go test -race`, repo-wide `shellcheck`, expanded `yamllint`, `ruff` (`E9`,`F`), `actionlint`, `zizmor`, WireGuard-aware `gitleaks` (no `pinact` in CI) |
| **D3** | **GitOps engine** | One focused `scripts/ci/gitops-check.py` using real `kustomize`+`flux` (deleting `kustomize_render.py`), parametric YAML + `@rule` Python checks, closed-world parity test |
| **D4** | **GitHub Actions** | Sliced `setup-tools`, 40-char SHA pins + Dependabot, `ci-gate` checking `== 'success'`, `secret-scan.yaml` `name: gitleaks`, `version-labels` on `deploy/projects/**` with `crane` |
| **D5** | **Pre-commit boundary** | `.githooks/pre-commit` runs only WireGuard-aware `gitleaks git --pre-commit --staged` + staged `fmt`; commit review rules stay in `AGENTS.md` / `REVIEW.md` / Antigravity `PreToolUse` |
| **D6** | **Legacy & orphan cleanup** | Delete `cloudbuild.yaml` (keep `gar-cleanup-policy.json`), `bootstrap/`, `clusters/{vps-k3s,local-k3s}/`, 6 dot-dirs + `opencode.json`, `image-bump-gate.py`, `sync-github-issues.py`, and `tests/issues/` |
| **D7** | **Active AI harness** | Antigravity (`.agents/`) only, strict protojson, `mise`/`uv` unwrapped in `check-cluster-cli-guard.py` |
| **D8** | **Governance & live fixes** | Isolate live manifest fixes in PR 0; fix `check-arch-doc-sync.py` for GKE + `--branch`, drop from `high_paths` & `Stop`; retire `review-gate.yaml`; fix worktree paths in both `review-cycle.py` and `universal-agent-hook.py` |

---

## 6. Verified Blast-Radius Checklist

- **`deploy/gcp/cloudbuild.yaml`** (PR 1): **KEEP** [gar-cleanup-policy.json](../../deploy/gcp/gar-cleanup-policy.json); update [check-gcp-shared-values.py](../../scripts/ci/check-gcp-shared-values.py) (`L19,L68,L153-159`) and [test_check_gcp_shared_values.py](../../tests/infra/test_check_gcp_shared_values.py) (`L18,L137-139`).

- **`bootstrap/`** (PR 1): Relocate `ansible-core==2.21.4` to temporary `infra/oci/ansible/requirements.txt` and update [ci.yaml](../../.github/workflows/ci.yaml) (`L208`) first; remove refs in [CODEOWNERS](../../.github/CODEOWNERS) (`L5`), [review-policy.json](../../config/review-policy.json) (`L23`), [check-arch-doc-sync.py](../../scripts/hooks/check-arch-doc-sync.py) (`L21`), [review-cycle.py](../../scripts/hooks/review-cycle.py) (`L286`), [AGENTS.md](../../AGENTS.md) (`L39`), `.agents/review-prompts/contract-reviewer.md:21`, and `.agents/skills/explain-slice/SKILL.md:21`.

- **`clusters/{vps-k3s,local-k3s}/`** (PR 1): Update [test_observability_manifests.py](../../tests/observability/test_observability_manifests.py) (`L546-572,L705-723`), [test_platform_preflight.py](../../tests/preflight/test_platform_preflight.py) (`L440-538` — remove `if env == "gke": continue` at `L493` so `test_26` tests `gke`), [test_status_page_contract.py](../../tests/preflight/test_status_page_contract.py) (`L113,L129-134,L263-271` — convert non-GKE checks to synthetic fixtures), [test_verify_network_policies.py](../../tests/preflight/test_verify_network_policies.py) (`L251-256,L264-270`), [network-connectivity.json](../../config/network-connectivity.json) (`L96-135`), `.agents/skills/network-policy/scripts/check.sh:7`, `.agents/skills/{image-bump-decision/SKILL.md:88,update-project-images/SKILL.md:114-116,network-policy/SKILL.md:3}`, and [PULL_REQUEST_TEMPLATE.md](../../.github/PULL_REQUEST_TEMPLATE.md) (`L12`). Keep workstation `scripts/mcp/` untouched.

- **6 non-Antigravity dot-dirs + `opencode.json` + orphan hook scripts** (PR 1): Confirm external Claude `image-bump` routine is disabled first; delete `.claude/`, `.codex/`, `.cursor/`, `.grok/`, `.omp/`, `.opencode/`, `opencode.json`, [image-bump-gate.py](../../scripts/hooks/image-bump-gate.py), [test_image_bump_gate.py](../../tests/hooks/test_image_bump_gate.py), [sync-github-issues.py](../../scripts/hooks/sync-github-issues.py), and `tests/issues/`; update [test_hooks_integration.py](../../tests/review_cycle/test_hooks_integration.py) (`L13-91`), [test_prompts_and_skills.py](../../tests/review_cycle/test_prompts_and_skills.py) (`L44-48`), [test_agent_start_git_fetch.py](../../tests/hooks/test_agent_start_git_fetch.py) (`L209-243`), [test_cluster_cli_guard.py](../../tests/hooks/test_cluster_cli_guard.py) (`L377-424`), [.dockerignore](../../.dockerignore) (`L9-10`), and update/retire `image-bump-decision/SKILL.md` + `docs/explanation/image-bump-dispatch.md`. **KEEP** `scripts/comprehension/*.py`.

- **PR 2 couplings**: [test_ci_and_evals.py](../../tests/review_cycle/test_ci_and_evals.py) (`L28-45`, `review-gate.yaml`), [test_hooks_integration.py](../../tests/review_cycle/test_hooks_integration.py) (`L57-91`, `.githooks/pre-commit`), [test_wireguard_declarations.py](../../tests/infra/test_wireguard_declarations.py) (`L1501-1563`, WireGuard `.gitleaks.toml` rule), [test_select_build_images.py](../../tests/preflight/test_select_build_images.py) (`L96-134`, `build-images.yaml`), [test_review_engine.py](../../tests/review_cycle/test_review_engine.py) (`L296-305`, `verify` commands), [PULL_REQUEST_TEMPLATE.md](../../.github/PULL_REQUEST_TEMPLATE.md) (`L32`, `--markdown`), and `.agents/skills/pre-pr-verify/SKILL.md:32`.

- **PR 3 couplings**: 8 test suites importing deleted scripts (`test_platform_preflight.py`, `test_status_page_contract.py`, `test_ai_gateway_contract.py`, `test_notify_gateway_contract.py`, `test_select_build_images.py`, `test_observability_manifests.py`, `test_check_gcp_shared_values.py`, `test_verify_network_policies.py`), plus [test_cluster_cli_guard.py](../../tests/hooks/test_cluster_cli_guard.py) (`L296-297`), [review-cycle.py](../../scripts/hooks/review-cycle.py) (`L1103`), `.agents/skills/network-policy/scripts/check.sh:33-38`, and [rollback-change.sh](../../scripts/optional/ops/rollback-change.sh).

---

## 7. Non-Circular Rollout (PR 0 + PR 1–PR 4) & Rollback

1. **PR 0**: Verify live `vault-ai-proxy` digest via `nacfson-debug` MCP, pin [ai-proxy.yaml](../../deploy/platform/vault-proxies/ai-proxy.yaml) (`L31`), and delete `forward-auth` in [traefik-middleware.yaml](../../deploy/platform/ingress/traefik-middleware.yaml) (`L4`).

2. **PR 1**: Execute PR 1 cleanup items (Section 6), update [docs/platform-architecture.html](../platform-architecture.html) (`kafka-ca` + `oci-link` in `DAG_LAYERS`), fix `check-arch-doc-sync.py` (GKE + `--branch`), `review-policy.json` (drop `docs/platform-architecture.html` + `bootstrap/**`), `.agents/hooks.json` + `universal-agent-hook.py` (incl. `get_receipt_path()`), `agent-start-git-fetch.py` (`--no-prune`), `review-cycle.py` (worktree + `_detect_static_findings()`, keeping `verify` on legacy commands until PR 2), and `gofmt -w` on `server_test.go`. Gate: existing CI + `unittest discover` on `hooks`, `review_cycle`, `preflight`, `infra`, `observability`, and `check-arch-doc-sync.py --worktree`.

3. **PR 2**: Add `mise.toml` + `mise.lock` (`linux-x64,linux-arm64`), `pyproject.toml` + `uv.lock`, `.yamllint`, `.shellcheckrc`, `config/build-images.yaml`, `setup-tools/action.yml`, and `.github/dependabot.yml`; delete temporary `infra/oci/ansible/requirements.txt`, `requirements-preflight.txt`, and `review-gate.yaml`; wire `tasks.gitops` to legacy scripts until PR 3; add WireGuard `[[rules]]` to `.gitleaks.toml`; replace `.githooks/pre-commit`; unwrap `mise`/`uv` in `check-cluster-cli-guard.py`; switch `review-cycle.py verify` to `mise run` and drop `--markdown`; refactor `ci.yaml` (`ci-gate`), `build-images.yaml`, `secret-scan.yaml` (`name: gitleaks`); update [REVIEW.md](../governance/REVIEW.md) §5, [CODEOWNERS](../../.github/CODEOWNERS), and `review-policy.json`. Gate: `mise run doctor && mise run ci` + green `ci-gate`/`gitleaks`. Post-merge: require `ci-gate` and `gitleaks` in `main_PR`.

4. **PR 3** (after PR 0): Add `config/gitops-policy.yaml`, `scripts/ci/gitops-check.py` / `scripts/ci/gitops_check/`, and closed-world parity test; switch `tasks.gitops` and `network-policy` skill to `gitops-check.py`; migrate preflight/observability tests; switch `check-version-labels.py` to `crane`; auto-generate pairwise cross-tenant `proj-*` `must_deny` (removing the 6 cross-tenant rows from `config/network-connectivity.json`); delete legacy scripts listed below; move `crd-to-jsonschema.py` to `scripts/optional/`. Gate: `mise run ci` + single-pass `verify-network-policies.py` in `gitops-gke`.

5. **PR 4**: Sync [CONSTITUTION.md](../governance/CONSTITUTION.md), [AGENTS.md](../../AGENTS.md), [README.md](../../README.md), [DEPENDENCIES.md](../reference/DEPENDENCIES.md), [ARCHITECTURE.md](../reference/ARCHITECTURE.md), `contracts/`, [REVIEW.md](../governance/REVIEW.md), [INDEX.md](../INDEX.md), [SITEMAP.md](SITEMAP.md), and [docs/platform-architecture.html](../platform-architecture.html); promote draft to `docs/designs/spec019-declarative-ci-lint.md`. Gate: `mise run ci` + `check-arch-doc-sync.py`.

### Files Deleted / Replaced vs Retained

- **Deleted in PR 1**: `bootstrap/`, `deploy/gcp/cloudbuild.yaml`, `clusters/{vps-k3s,local-k3s}/`, `.claude/`, `.codex/`, `.cursor/`, `.grok/`, `.omp/`, `.opencode/`, `opencode.json`, [image-bump-gate.py](../../scripts/hooks/image-bump-gate.py), [test_image_bump_gate.py](../../tests/hooks/test_image_bump_gate.py), [sync-github-issues.py](../../scripts/hooks/sync-github-issues.py), and `tests/issues/`.

- **Deleted / Replaced in PR 2**: Delete [review-gate.yaml](../../.github/workflows/review-gate.yaml), [requirements-preflight.txt](../../scripts/ci/requirements-preflight.txt), and temporary `infra/oci/ansible/requirements.txt`; replace [ci.yaml](../../.github/workflows/ci.yaml) and [.githooks/pre-commit](../../.githooks/pre-commit).

- **Deleted / Replaced in PR 3**: Delete [render-validate.sh](../../scripts/ci/render-validate.sh), [platform-preflight.py](../../scripts/ci/platform-preflight.py), [render-invariants.py](../../scripts/ci/render-invariants.py), [kustomize_render.py](../../scripts/ci/kustomize_render.py), and [gke_edge.py](../../scripts/ci/gke_edge.py); move [crd-to-jsonschema.py](../../scripts/ci/crd-to-jsonschema.py) to `scripts/optional/`.

- **Retained Python Code (and Why)**: `scripts/ci/gitops-check.py` + `scripts/ci/gitops_check/` (real `kustomize`+`flux` wrapper, parametric YAML evaluator, `@rule` domain checks, `1/n` budget/freeze math), [verify-network-policies.py](../../scripts/ci/verify-network-policies.py) (L3/L4 graph solver), [select-build-images.py](../../scripts/ci/select-build-images.py), [check-version-labels.py](../../scripts/ci/check-version-labels.py) (`crane`), [check-gcp-shared-values.py](../../scripts/ci/check-gcp-shared-values.py), [kafka-declarations.py](../../scripts/ci/kafka-declarations.py), [wireguard-declarations.py](../../scripts/ci/wireguard-declarations.py), [check-arch-doc-sync.py](../../scripts/hooks/check-arch-doc-sync.py), and runtime Antigravity hooks ([universal-agent-hook.py](../../scripts/hooks/universal-agent-hook.py), [check-cluster-cli-guard.py](../../scripts/hooks/check-cluster-cli-guard.py), [agent-start-git-fetch.py](../../scripts/hooks/agent-start-git-fetch.py), [review-cycle.py](../../scripts/hooks/review-cycle.py)).

### Safe Rollback

Every PR is independently revertible via `git revert`: PR 0 isolates live cluster manifest changes, PR 1–PR 4 make zero live cluster mutations (remove `ci-gate`/`gitleaks` from `main_PR` only if reverting PR 2).
