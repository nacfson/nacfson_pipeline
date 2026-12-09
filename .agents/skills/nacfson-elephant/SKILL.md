---
name: nacfson-elephant
description: >-
  EGM project-context loader ("Elephant") for nacfson_pipeline. Read this first
  when starting a design, brainstorm, or architecture review in this repository.
---

# nacfson_pipeline Context Loader (Elephant)

Load these authoritative entrypoints in order before designing changes, writing specifications, or modifying platform manifests and Go services:

1. **Supreme Governance (`v4.0.0`, `< 50` lines)**: [`CONSTITUTION.md`](../../../CONSTITUTION.md) — single-version top-level charter pointing to `docs/designs/` and `contracts/` for architectural definitions and exceptions.
2. **Repository Operating Guide**: [`AGENTS.md`](../../../AGENTS.md) — engineering rules, verification commands, review gates, and domain routing.
3. **Architecture & Dependencies**:
   - [`ARCHITECTURE.md`](../../../ARCHITECTURE.md) — cluster topology, Flux 14-layer DAG, auth/TLS/Vault flows.
   - [`DEPENDENCIES.md`](../../../DEPENDENCIES.md) — Go 1.22 stdlib-only invariant, pinned image tags, capacity envelopes, and hosted project contracts.
   - [`docs/platform-architecture.html`](../../../docs/platform-architecture.html) — canonical interactive handbook (must stay synchronized via `scripts/hooks/check-arch-doc-sync.py`).
4. **Live Enforced Contracts**: [`contracts/README.md`](../../../contracts/README.md) — active `CONTRACT_*.md` documents checked by `scripts/ci/platform-preflight.py`.
5. **EGM Design Specifications & Index**:
   - [`docs/designs/SITEMAP.md`](../../../docs/designs/SITEMAP.md) — chronological index of all platform design specifications (`Spec 001`–`015`+).
   - [`INDEX.md`](../../../INDEX.md) — full repository map.
6. **Code Review Policy**: [`REVIEW.md`](../../../REVIEW.md) — severity taxonomy, `file:line` evidence rules, and multi-agent review expectations.
