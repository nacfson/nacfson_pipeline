# Code Review & Verification Rulebook (`REVIEW.md`)

This rulebook governs every local, pre-commit, PR, and Merge Queue review pass across all agent harnesses (`agy`, `omp`, `opencode`, `claude`, `codex`, `grok`, `cursor`) and human reviewers in `nacfson_pipeline`.

---

## 1. Domain Failure Modes ("What Failure Looks Like Here")

Reviewers MUST focus on concrete failure mechanisms specific to each subsystem:

- **`gateway/` & `deploy/platform/identity/`**:
  - Authentication or session-revocation bypass, open redirects, missing OIDC audience/issuer/host checks, cross-host cookie leakage, or adding third-party Go dependencies to `go.mod` (violating the Go `1.22` standard-library-only rule).
- **`deploy/platform/vault/`, `deploy/platform/database/`, & `services/vault-proxies/`**:
  - Plaintext secrets or credentials committed to Git or mounted into pods via Kubernetes `Secret` objects or environment variables, broken OpenBao transit/DB proxy boundaries, or non-stdlib Go imports.
- **`deploy/platform/cni/`, `deploy/platform/tls/`, & `deploy/platform/ingress/`**:
  - Overly permissive egress (`0.0.0.0/0` or unrestricted `world` without explicit FQDN/port lock), tenant TLS `Secret`/`Certificate`/`Issuer`/`TLSStore` resources inside `proj-*` namespaces, setting `tls.secretName` on project `IngressRoute` manifests, or bypassing `deploy/platform/ingress/ingress-allowlist.yaml`.
- **`deploy/projects/` & `clusters/`**:
  - Breaking $1/n$ resource budgets, missing Guaranteed QoS (`requests == limits`), privileged or root containers (`runAsNonRoot: true` required), non-`ClusterIP` services, mutable image tags instead of immutable `@sha256:...` digests, or coupled liveness/readiness probes (`livenessProbe` must remain process-local while `startupProbe`/`readinessProbe` verify upstream hops).
- **`docs/`, `contracts/`, & `docs/designs/`**:
  - Documentation or contract statements that contradict runtime manifests, `scripts/ci/platform-preflight.py`, `scripts/ci/render-invariants.py`, or `docs/platform-architecture.html`.
- **All code ("No Comments in Code", [`CONSTITUTION.md`](CONSTITUTION.md))**:
  - *Code* is every file a program reads, runs, or applies (source code, scripts, IaC, Kubernetes manifests, container build files, CI workflows, configuration files, and templates); *Documentation* (Markdown `.md` and HTML documentation pages such as `docs/platform-architecture.html` and `agy_plan/html/*.html`) is exempt. A comment added to code—line, block, or trailing comments, commented-out code, Python docstrings, Go doc comments, or a comment inside code embedded in a manifest or workflow—MUST be reported as `Important`; explanations belong in Markdown documents. Not findings: shebang lines, Go compiler directives (`//go:build`, `//go:embed`), container build parser directives (`# syntax=`), linter or analyzer directives (`# shellcheck`, `# noqa`, `//nolint`), text inside data such as printed help output, generated files (`.terraform.lock.hcl`, `go.sum`), and third-party files vendored unchanged from upstream (`deploy/platform/cni/upstream/`, `deploy/platform/cert-manager/upstream/`).

---

## 2. Severity Definitions

Every surviving finding MUST be assigned exactly one severity tag:

- **`Important`**: Blocking correctness bug, race condition, broken platform contract, $1/n$ budget/QoS violation, or behavioral regression introduced by the diff. Blocks commit and merge until fixed or explicitly resolved.
- **`Security`**: Blocking vulnerability, secret exposure, auth/OIDC/session bypass, privilege escalation, overly broad `CiliumNetworkPolicy` / RBAC rule, TLS boundary violation, or injection flaw. Blocks commit and merge until fixed or explicitly resolved.
- **`Nit`**: Non-blocking minor improvement with a concrete readability or maintainability benefit. Capped at **at most 2** per review pass and never blocks commit or merge.
- **`Pre-existing`**: Defect observed in adjacent untouched code that predates the current diff. Logged for visibility and never blocks the current change unless the diff worsens or depends on the defect.

---

## 3. Evidence, Signal & Convergence Rules

1. **Mandatory `file:line` Evidence**: Every finding MUST cite an exact `file:line` range (`line_start`–`line_end`) and explain the concrete failure mechanism. Never guess from variable or function names without reading the surrounding code context.
2. **Drop Style & Diagnostic Noise**: Formatting opinions, subjective naming preferences, and diagnostic/logging nitpicks MUST be dropped by the Verifier.
3. **Strict Nit Cap**: Report **at most 2** `Nit` findings per review pass. Drop lower-value nits beyond the top 2.
4. **Standard Summary Header**: Every review summary MUST begin with the exact finding counts in the format:
   `0 Important, 0 Security, N Nit, M Pre-existing`
   When `Important` and `Security` counts are both `0`, state plainly that nothing blocking needs fixing.
5. **Flag the Class of Bug**: When the same defect pattern appears in multiple places across the diff, group all occurrences into a single finding with a shared `class_of_bug` identifier so the author fixes the entire class in one round.
6. **Convergence Guardrails**: Automated review-fix cycles are capped at **3 rounds**. Round 1 reviews the full diff; Rounds 2 and 3 review only incremental changes plus open threads. Do not repeat findings already resolved (`false_positive`, `intentional`, `wont_fix`) at the same code location.

---

## 4. Skipped Paths

Automated review hunters MUST skip vendored upstream manifests unless a security gate specifically audits an upstream version upgrade:

- `deploy/platform/cert-manager/upstream/`
- `deploy/platform/cni/upstream/`
- `**/gotk-components.yaml`

---

## 5. Pre-Commit Gate

A `git commit` is blocked until the staged diff has a receipt with `"pipeline": "code-review"`. The code-review skill sets that field after its review stages. The agent hooks (`scripts/hooks/universal-agent-hook.py`, `.omp/extensions/arch-doc-sync.ts`, `.opencode/plugins/arch-doc-sync.js`) deny the commit and tell the agent to run [`.agents/skills/code-review/SKILL.md`](.agents/skills/code-review/SKILL.md) instead of calling `record-receipt` alone. The field is that skill's completion marker. The hook cannot prove subagents ran if the same agent writes the receipt. `.githooks/pre-commit` checks `review-cycle.py check-gate --scope staged --require-pipeline code-review`.

The review is optional per commit, and the user decides. Before each `git commit`, an agent classifies the staged diff (`review-cycle.py classify-risk --scope staged`) and asks the user to choose **`Skip`**, **`Quick`**, **`Standard`**, or **`Deep`** for the code-review skill, stating an explicit recommended level with a brief reason (`Low` → `Quick` or `Skip` for trivial docs/chore diffs; `Medium` → `Standard`; `High` → `Deep`, or `Standard` for small, tightly scoped diffs). The user may always pick any level. To skip, the agent commits with `SKIP_REVIEW_GATE=1` and adds `Review: skipped at the user's request.` to the commit message. An agent never skips on its own, and one answer covers one commit only.

---

## 6. Separated Review Levels & Effort Routing

To minimize token overhead while preserving primary model quality, [`.agents/skills/code-review/SKILL.md`](.agents/skills/code-review/SKILL.md) matches `DEPTH_BY_TIER` (`Quick`, `Standard`, `Deep`), coordinates **reasoning effort** per role (`thought_level` in Antigravity, `effort` in Claude Code), and **skips Stage 2 (`finding-verifier`) automatically when Stage 1 produces `0` candidate findings**:

- **`Skip`** (`SKIP_REVIEW_GATE=1`): `0` subagents (deterministic tests/preflight only).
- **`Quick`** (`Low` default): `1` hunter (`bug-reviewer` at `low`); Stage 2 (`finding-verifier` at `medium`) only if `>= 1` finding.
- **`Standard`** (`Medium` default, or focused `High`): `2` hunters (`bug-reviewer` + `security-reviewer` at `medium`); Stage 2 (`finding-verifier` at `high`) only if `>= 1` finding.
- **`Deep`** (`High` default): `4` hunters (`bug-reviewer` `medium`, `security-reviewer` `high`, `contract-reviewer` `medium`, `e2e-behavior` `medium`; `diff-simplifier` / `risk-classifier` optional); Stage 2 (`finding-verifier` at `high`) only if `>= 1` finding.

Models per stage:
- **Stage 1 hunters**: `gemini-4-hydrogen` (Antigravity) / `claude-sonnet-5-5` (Claude Code)
- **Stage 2 (`finding-verifier`, conditional)**: `gemini-4-carbon` (Antigravity) / `claude-opus-5-5` (Claude Code)

---

## 7. Merge Risk

Merge risk answers a question the findings do not: if this lands and is wrong, what happens, how far does it reach, and can it be undone? It never changes a finding's severity, never replaces the finding counts, and never blocks a commit on its own.

**Three orthogonal axes**, because "risk: medium" is not actionable:

- **Potential damage** — how bad a failure here would be. Taken from the path tier (`high_paths` in `config/review-policy.json`: auth, vault, admission, cluster scope, contracts; `low_paths`: documentation, tests). Business criticality lives here, not in blast radius.
- **Blast radius** — how many consumers the changed unit has. Counted deterministically from the repository itself: `git grep` over manifests and Go sources for the changed unit path, thresholds in `blast_radius`. Paths whose consumer set cannot be counted honestly (shared tooling such as `scripts/**` and `config/**`) carry a declared level in `blast_radius_overrides`, which acts as a **floor**: countable units in the same diff are still counted and the higher of the two wins, so a tooling file can never hide a wide-reaching change.
- **Behavioral complexity** — what kind of behaviour changes: concurrency, locking, ordering, transactions, schema migration. Size is not complexity; file and line counts only separate a mechanical change from a small one.
- **Revertibility** — a fourth question that changes the answer for everything else. `one_way_paths` (database state, OpenBao state) are not restored by reverting the commit; everything else applies and reverts from the manifest. When a one-way door is involved, the overall level escalates one step.

**Derived, never judged.** The overall level is the maximum of the three axes, escalated one step for a one-way door, computed by `derive_overall()`. An engine may report the axes, and may only raise them; the overall level is always recomputed in code, so a change annotated `low` next to a schema migration is escalated rather than believed. An axis that cannot be evidenced is `unknown`, and `unknown` forces `high` — an unscored change is never a low-risk change. That includes a branch diff git could not read: an unresolvable base ref scores every axis `unknown` and the tier `High`, and is never confused with an empty diff, which says "no files changed in this scope" and scores `low`.

```bash
python3 scripts/hooks/review-cycle.py merge-risk --scope branch --json
python3 scripts/hooks/review-cycle.py merge-risk --scope branch --axes-file engine.json
```

The first command computes every axis deterministically; the second accepts engine-reported axes (for example from the `risk-classifier` subagent) and applies the same composition rules.

**Relationship to the tier.** `required_human_approvals` and `review_depth` continue to follow `effective_tier` from the path-tier classifier. Merge risk is reported alongside them and is the signal a merge policy reads: low risk with no blocking finding is a candidate for auto-approval, high risk means a human reads the change and the plan behind it. A merge policy may never treat merge risk as evidence that a finding is invalid.

**Branch scope diffs against `origin/main`.** `_base_ref()` prefers `origin/HEAD` / `origin/main` over a local `main` because a clone whose local `main` was last fetched weeks ago turns every PR into a hundreds-of-files diff, which pins potential damage at `High` and makes the whole signal useless. If neither exists, it falls back to `main`.
