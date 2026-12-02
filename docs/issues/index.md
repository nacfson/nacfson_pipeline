# Filed GitHub issues

Navigation: [`INDEX.md`](../../INDEX.md) → this file → [`FIX_GithubIssue<number>.md`](FIX_GithubIssue57.md).

## Rule

When a GitHub issue is filed or analyzed:

1. Add `docs/issues/FIX_GithubIssue<number>.md`. Do not add a second `troubleshooting.md` per issue.
2. Add a row to this index. This file is the aggregate. The root [`INDEX.md`](../../INDEX.md) only links here.
3. If the issue changes a platform rule, update the live contract in [`contracts/`](../../contracts/) in the same change. Historical `specs/*/contracts/` notes do not override that live contract.
4. Say what was checked and what was not. A closed GitHub issue is not proof the cluster matches the note.

Opening this repo in OpenCode runs `scripts/hooks/sync-github-issues.py` once. That refreshes this index and creates a missing FIX_ file. It does not rewrite an existing FIX_ body and it does not edit contracts/.

## Index

| Issue | State | Note | Live contract |
| :--- | :--- | :--- | :--- |
| [#93](https://github.com/nacfson/nacfson_pipeline/issues/93) Login session refresh is a ~5 minute rolling window | CLOSED | [`FIX_GithubIssue93.md`](FIX_GithubIssue93.md) | [`CONTRACT_AUTH_DOOR.md`](../../contracts/CONTRACT_AUTH_DOOR.md) §5 |
| [#65](https://github.com/nacfson/nacfson_pipeline/issues/65) Add a static project hub page on the main domain (nacfson.cloud) that routes to every project in the cluster | CLOSED | [`FIX_GithubIssue65.md`](FIX_GithubIssue65.md) | [`CONTRACT_TLS_INGRESS.md`](../../contracts/CONTRACT_TLS_INGRESS.md) |
| [#63](https://github.com/nacfson/nacfson_pipeline/issues/63) Edge ingress: no defined load balancer in front of Traefik; 80/443 exposure relies on implicit k3s ServiceLB and hand-set firewall rules | CLOSED | [`FIX_GithubIssue63.md`](FIX_GithubIssue63.md) | [`CONTRACT_TLS_INGRESS.md`](../../contracts/CONTRACT_TLS_INGRESS.md) |
| [#62](https://github.com/nacfson/nacfson_pipeline/issues/62) proj-pn backend has no defined public egress; outbound internet paths are implicit or unrestricted | CLOSED | [`FIX_GithubIssue62.md`](FIX_GithubIssue62.md) | [`CONTRACT_ISOLATION_BUDGET.md`](../../contracts/CONTRACT_ISOLATION_BUDGET.md) |
| [#58](https://github.com/nacfson/nacfson_pipeline/issues/58) [bot-found] gateway: open redirect in POST /auth/logout (redirect_uri not validated against project return hosts) | CLOSED | [`FIX_GithubIssue58.md`](FIX_GithubIssue58.md) | [`CONTRACT_AUTH_DOOR.md`](../../contracts/CONTRACT_AUTH_DOOR.md) §3.4 |
| [#57](https://github.com/nacfson/nacfson_pipeline/issues/57) [bot-found] gateway: /auth/logout reports "revoked" even when Keycloak revocation fails, and revocation ignores session-revocation-client credentials | CLOSED | [`FIX_GithubIssue57.md`](FIX_GithubIssue57.md) | [`CONTRACT_AUTH_DOOR.md`](../../contracts/CONTRACT_AUTH_DOOR.md) §3.4 |
| [#54](https://github.com/nacfson/nacfson_pipeline/issues/54) KeyCloak login issue. | CLOSED | [`FIX_GithubIssue54.md`](FIX_GithubIssue54.md) | [`CONTRACT_AUTH_DOOR.md`](../../contracts/CONTRACT_AUTH_DOOR.md) §4 |
| [#48](https://github.com/nacfson/nacfson_pipeline/issues/48) Modifying GHCR Pull architecture | CLOSED | [`FIX_GithubIssue48.md`](FIX_GithubIssue48.md) | Not a live contract. Images are digest-pinned. |
| [#18](https://github.com/nacfson/nacfson_pipeline/issues/18) CI: GitOps Reconciliation Gate failing on main (test_14_project_pn_shared_door_accepted) | CLOSED | [`FIX_GithubIssue18.md`](FIX_GithubIssue18.md) | [`CONTRACT_AUTH_DOOR.md`](../../contracts/CONTRACT_AUTH_DOOR.md) §2 |
| [#4](https://github.com/nacfson/nacfson_pipeline/issues/4) The SSO pipeline | CLOSED | [`FIX_GithubIssue4.md`](FIX_GithubIssue4.md) | [`CONTRACT_AUTH_DOOR.md`](../../contracts/CONTRACT_AUTH_DOOR.md) §5 |
| [#69](https://github.com/nacfson/nacfson_pipeline/issues/69) On-demand network-policy check matching VPS/k3s rules, also small enough for CI | CLOSED | [`FIX_GithubIssue69.md`](FIX_GithubIssue69.md) | Not checked. |
| [#152](https://github.com/nacfson/nacfson_pipeline/issues/152) Local Web Migration Wizard (127.0.0.1 UI) for guided OCI -> GKE cutover (#144) | CLOSED | [`FIX_GithubIssue152.md`](FIX_GithubIssue152.md) | Not checked. |
| [#144](https://github.com/nacfson/nacfson_pipeline/issues/144) Migrate core platform to GKE and repurpose OCI (4 Free ARM VMs) for replicated Kafka + Flink log pipeline | CLOSED | [`FIX_GithubIssue144.md`](FIX_GithubIssue144.md) | Not checked. |
| [#143](https://github.com/nacfson/nacfson_pipeline/issues/143) Expand vps-k3s with dedicated homelab ZBOX worker node for UI-agnostic Kafka + Flink log pipeline | CLOSED | [`FIX_GithubIssue143.md`](FIX_GithubIssue143.md) | Not checked. |
| [#138](https://github.com/nacfson/nacfson_pipeline/issues/138) Platform Capability API: same functions for every project through one contract (Spec 012) | CLOSED | [`FIX_GithubIssue138.md`](FIX_GithubIssue138.md) | Not checked. |
| [#119](https://github.com/nacfson/nacfson_pipeline/issues/119) GitOps sync of Keycloak realm settings to the live realm (no restart, no manual SQL) | CLOSED | [`FIX_GithubIssue119.md`](FIX_GithubIssue119.md) | Not checked. |
| [#118](https://github.com/nacfson/nacfson_pipeline/issues/118) Live Keycloak realm still runs 30-minute SSO idle timeout; #93 values never reached the running server | CLOSED | [`FIX_GithubIssue118.md`](FIX_GithubIssue118.md) | Not checked. |
| [#100](https://github.com/nacfson/nacfson_pipeline/issues/100) Serve Project PN translation from a Raspberry Pi instead of the LLM API | CLOSED | [`FIX_GithubIssue100.md`](FIX_GithubIssue100.md) | Not checked. |
| [#94](https://github.com/nacfson/nacfson_pipeline/issues/94) Reduce the fluent-bit collector's remaining node grant | CLOSED | [`FIX_GithubIssue94.md`](FIX_GithubIssue94.md) | Not checked. |
| [#92](https://github.com/nacfson/nacfson_pipeline/issues/92) Manage memory capacity for each pod | CLOSED | [`FIX_GithubIssue92.md`](FIX_GithubIssue92.md) | Not checked. |
| [#76](https://github.com/nacfson/nacfson_pipeline/issues/76) Automated incident detection for the k3s cluster (alerts, SLOs, AI copilot response) | CLOSED | [`FIX_GithubIssue76.md`](FIX_GithubIssue76.md) | Not checked. |
| [#75](https://github.com/nacfson/nacfson_pipeline/issues/75) Log aggregation architecture for the k3s cluster (Alloy → Loki → Grafana) | CLOSED | [`FIX_GithubIssue75.md`](FIX_GithubIssue75.md) | Not checked. |
| [#180](https://github.com/nacfson/nacfson_pipeline/issues/180) Billing governance: apply missing Terraform $110/mo budget alert and verify GKE SKU breakdown | CLOSED | [`FIX_GithubIssue180.md`](FIX_GithubIssue180.md) | Not checked. |
| [#179](https://github.com/nacfson/nacfson_pipeline/issues/179) Cost optimization: replace GKE L4 Load Balancer with kubeip + hostPort edge ingress | OPEN | [`FIX_GithubIssue179.md`](FIX_GithubIssue179.md) | Not checked. |
| [#177](https://github.com/nacfson/nacfson_pipeline/issues/177) chore(pn): update frontend and backend image pins in deployment.yaml to ba95527 | CLOSED | [`FIX_GithubIssue177.md`](FIX_GithubIssue177.md) | Not checked. |
| [#176](https://github.com/nacfson/nacfson_pipeline/issues/176) Standardize CSV-driven UI translation (i18n) architecture and CI check across hosted projects | CLOSED | [`FIX_GithubIssue176.md`](FIX_GithubIssue176.md) | Not checked. |
| [#190](https://github.com/nacfson/nacfson_pipeline/issues/190) Add dedicated least-privilege governance/ai-readonly Kubernetes identity for debug MCP | OPEN | [`FIX_GithubIssue190.md`](FIX_GithubIssue190.md) | Not checked. |
| [#202](https://github.com/nacfson/nacfson_pipeline/issues/202) Error-to-GitHub-Issue pipeline: dedup → read-only agy -p diagnosis → gh issue create | OPEN | [`FIX_GithubIssue202.md`](FIX_GithubIssue202.md) | Not checked. |
| [#200](https://github.com/nacfson/nacfson_pipeline/issues/200) Add browser-based Kubernetes observability UI (logs, isolated from kubectl/API) | CLOSED | [`FIX_GithubIssue200.md`](FIX_GithubIssue200.md) | Not checked. |
| [#199](https://github.com/nacfson/nacfson_pipeline/issues/199) [nacfson/Project_PN#207] Practice: sidebar stays hidden after switching tabs quickly | OPEN | [`FIX_GithubIssue199.md`](FIX_GithubIssue199.md) | Not checked. |
| [#197](https://github.com/nacfson/nacfson_pipeline/issues/197) Blog analytics dashboard: daily unique visitors and page views from blog.analytics logs | OPEN | [`FIX_GithubIssue197.md`](FIX_GithubIssue197.md) | Not checked. |
