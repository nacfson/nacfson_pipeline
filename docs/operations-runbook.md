# Platform Operations Runbook

**Feature**: `004-flux-gitops-reconciliation`, `012-gke-platform-migration`  
**System**: Personal Project Platform GitOps Operations  
**Target Environments**: `local-k3s`, `gke` (primary cloud target in `nacfson-pipeline` / `asia-northeast3-a`), `vps-k3s` (transitional until Gate 4 cutover)  
**Governing Specs**: [`spec004-flux-gitops-reconciliation.md`](designs/spec004-flux-gitops-reconciliation.md), [`spec012-gke-platform-migration.md`](designs/spec012-gke-platform-migration.md), [`CONTRACT_ISOLATION_BUDGET.md`](../contracts/CONTRACT_ISOLATION_BUDGET.md)

---

## 1. Overview & Operational Principles

The Personal Project Platform is managed strictly through continuous GitOps reconciliation using in-cluster Flux 2.9.5 controllers. Manual manifest deployment has been completely retired.

All cluster interactions follow two distinct tiers:

| Access | Location | Can Write? | Authorization |
| :--- | :--- | :--- | :--- |
| **Read-only** | Workstation. On this machine use [`scripts/ops/open-observe.sh`](../scripts/ops/open-observe.sh) (`127.0.0.1:16443`). Do not bind `6443`; local k3s owns it. A machine that does not run local k3s may use `ssh -L 6443:127.0.0.1:6443 <vm>`. | No | `ServiceAccount governance/operator-readonly` via short-lived (≤24h) token; ClusterRole `view` |
| **Break-glass** | On K3s node over SSH, or GKE cluster-admin break-glass impersonation | Yes | Deliberate impersonation of group `platform:break-glass` via admin credentials |

### Key Invariants
1. **Git as Single Source of Truth**: The `main` branch defines desired state. Changes are delivered via Pull Requests passing automated CI gates.
2. **Cluster Rejection of Manual Changes**: Kubernetes `ValidatingAdmissionPolicy` intercepts and rejects manual mutations (`CREATE`, `UPDATE`, `DELETE`) across all managed namespaces (`default`, `flux-system`, `governance`, `identity`, `platform`, `vault`, `observability`, `proj-*`, `cert-manager`) and critical cluster kinds, while allowlisting K3s and GKE control-plane principals.
3. **Residual Risk - `kube-system` (R16)**: To prevent disrupting core control plane components (CoreDNS, metrics-server, GKE/K3s node agents), `kube-system` is not gated by the manual-change policy. A root user on the host node could run workloads directly in `kube-system`. This residual risk is bounded by restricting SSH/root node access and eliminating cluster-admin credentials from workstations.
4. **Verification Scripts Under Break-Glass**: Verification scripts that execute active probe pod creation (such as `scripts/verify/verify-isolation.sh`) must run in break-glass mode (`BREAK_GLASS=1`) to bypass the admission policy and exercise Pod Security Admission directly.

---

## 2. Publication Precondition (One-Time Setup)

The repository must be public before clusters can pull without stored credentials:

1. **Credential Rotation**: Rotate any credentials that appeared in historical commits (commit `be85073`):
   - Google OAuth client secret (Google Cloud Console).
   - Keycloak bootstrap admin credentials.
2. **Secret Scan Verification**:
   ```bash
   gitleaks git . --log-opts="--all"
   ```
   Confirm zero unresolved findings.
3. **Repository Visibility**: Change repository visibility to Public on GitHub.
4. **Branch Protection on `main`**:
   Require pull requests before merging, require status checks to pass before merging:
   - `render-validate (local-k3s)`
   - `render-validate (gke)`
   - `render-validate (vps-k3s)` *(until Gate 4 retirement)*
   - `platform-preflight (local-k3s)`
   - `platform-preflight (gke)`
   - `lint` (yamllint, shellcheck, Go tests, Ansible syntax)
   - `Scan for Leaked Secrets (Gitleaks)`
5. **Exit Criterion**:
   ```bash
   git ls-remote https://github.com/nacfson/nacfson_pipeline main
   ```
   Must succeed without any credentials.

---

## 3. Capacity Measurement (Whenever Host Node Changes)

Whenever a node or GKE node pool is provisioned, resized, or upgraded:

1. Retrieve node allocatable resources:
   ```bash
   kubectl get node <node-name> -o jsonpath='{.status.allocatable}'
   ```
   Convert CPU to millicores (`cpuMillicores`) and memory to MiB (`memoryMib`).
2. Sum live resource requests of `kube-system` pods per node pool to establish `systemReserved`.
3. Commit `clusters/<env>/capacity.yaml` via Pull Request (multi-node environments declare `nodeCount` and per-pool `pools` entries whose sums match top-level `allocatable` and `systemReserved`):
   ```yaml
   environment: <env>
   nodeName: <node-name>
   observedAt: "<RFC3339-timestamp>"
   allocatable:
     cpuMillicores: <observed-cpu>
     memoryMib: <observed-mem>
   systemReserved:
     cpuMillicores: <system-cpu>
     memoryMib: <system-mem>
   ```
   **Rule**: Values MUST come from observing the node(s), never from desired figures.

---

## 4. Host Bootstrap & Reconciler Installation

For single-node K3s (`local-k3s` / `vps-k3s`), execute Ansible bootstrap targeting the host VM:

```bash
ansible-playbook -i '<vm>,' -u <ssh-user> bootstrap/bootstrap.yml \
  -e k3s_version=v1.35.9+k3s1 -e gitops_environment=<env>
```

**Workflow**:
- Installs and configures pinned K3s `v1.35.9+k3s1`.
- Validates system parameters and verifies core services.
- Stage 4 (`reconciler`): Deploys pinned Flux 2.9.5 controllers (`source-controller`, `kustomize-controller`) from `clusters/<env>/flux-system/`.
- Flux pulls `main` and begins sequential layer reconciliation according to `layers.yaml`.

For GKE (`clusters/gke/`), see **Section 16.3 (Gate 4 Single-Shot GKE Cutover)**.

**Exit Criterion**:
`bootstrap_result.status: ready` with `reconciler_ready: true`.

---

## 5. Vault Initialization & Unseal

- **On `local-k3s` (and legacy `vps-k3s`)**: OpenBao uses Shamir unseal. After initial cluster bootstrap or any `openbao-0` container restart, run `./scripts/vault/vault-init.sh` (uses `kubectl exec`, a `CONNECT` request permitted by `ValidatingAdmissionPolicy`).
- **On `gke` (post-Gate 4)**: `openbao-0` runs under `ServiceAccount/openbao` (`iam.gke.io/gcp-service-account: openbao-kms@nacfson-pipeline.iam.gserviceaccount.com`) with `seal "gcpckms"` (`project=nacfson-pipeline`, `region=asia-northeast3`, `key_ring=nacfson-vault`, `crypto_key=openbao-unseal`) per Constitution Amendment `2.3.0`. After the one-time Gate 4 `bao operator unseal -migrate` ceremony (Section 16.3), `openbao-0` auto-unseals unattended across GKE node maintenance and pod restarts, while Shamir recovery keys remain stored offline in the operator's password manager.
- Downstream platform layers (`database`, `identity`, `ingress`, `vault-proxies`, `proj-*`) report `DependencyNotReady` while Vault is sealed and converge automatically once unsealed.

---

## 6. Read-Only Workstation Inspection

Operators inspect cluster state from their local workstation using read-only credentials.

On this workstation, do not bind `6443`. Local k3s already owns it. One script opens the VPS API on `127.0.0.1:16443` and both private UIs:

```bash
./scripts/ops/open-observe.sh
```

A machine that does not run local k3s opens the API first:

```bash
ssh -L 6443:127.0.0.1:6443 <vm>
```

Then, on either machine:

1. Generate 24-hour read-only kubeconfig (Section 13). `open-observe.sh` already does this for the VPS.
   ```bash
   ./scripts/ops/operator-kubeconfig.sh <vm>
   export KUBECONFIG=~/.kube/nacfson-<env>.yaml
   ```
2. Inspect cluster status and GitOps reconciliation:
   ```bash
   # Inspect cluster nodes and metrics (granted via operator-diagnostics)
   kubectl get nodes
   kubectl top nodes
   kubectl top pods -A

   # Open temporary port-forward tunnel to internal services for diagnosis (e.g. Vault)
   kubectl port-forward -n vault openbao-0 8200:8200 &

   # Check all reconciliation layers
   flux get kustomizations -A

   # Inspect Git repository sync status
   flux get sources git -A

   # Tree representation of reconciled resources
   flux tree kustomization <layer-name>

   # Inspect events and reconciliation failures
   flux events --for Kustomization/<layer-name>
   ```

Desktop Headlamp loads the kubeconfig written by `./scripts/ops/operator-kubeconfig.sh` and shows live container logs. `kubectl logs --previous` shows the previous container instance after a restart. Historical `proj-*` search is section 15, not Headlamp.

---

## 7. Standard Deployment Workflow

All infrastructure and application changes are made declaratively:

1. Create a short-lived branch from `main`.
2. Commit manifest modifications or patches.
3. Open a Pull Request targeting `main`.
4. Ensure all required GitHub Actions checks pass:
   - `render-validate`: validates schemas, layers, portable `NetworkPolicy`, and the single L4 `LoadBalancer` (`platform/traefik` only) invariant on `gke`.
   - `platform-preflight`: validates QoS (`requests == limits`), memory freeze, multi-node pool placement, and $1/n$ capacity budgeting.
5. Review and merge the Pull Request.
6. Flux detects the merge within 1 minute and reconciles changes without human intervention.
7. **Keycloak realm JSON** (`deploy/platform/identity/keycloak-realm-config.yaml`) is imported only on a fresh database. `kc.sh start --import-realm` skips a realm that already exists (`Realm 'platform' already exists. Import skipped`), and the `-Dkeycloak.migration.strategy=OVERWRITE_EXISTING` flag on the Deployment has no effect on that import. Bumping `platform.nacfson.io/realm-scope-sync` restarts Keycloak but does not re-import the realm. A realm setting changed in Git must also be applied to the live realm (see **Applying realm session lifetimes** below). First-time Google SSO creates the Keycloak user via `google jit first broker login` (AUTH-01); see [`contracts/CONTRACT_AUTH_DOOR.md`](../contracts/CONTRACT_AUTH_DOOR.md) §4. Do not create users in the Keycloak admin console as the source of truth.

### Applying realm session lifetimes

The contracted values live in [`contracts/CONTRACT_AUTH_DOOR.md`](../contracts/CONTRACT_AUTH_DOOR.md) §5. After the realm JSON change is merged, an operator applies them to the live realm:

1. Read the current values (read-only):
   ```bash
   kubectl exec -n identity postgres-0 -- psql -U postgres -d keycloak -c "
   select access_token_lifespan, sso_idle_timeout, sso_max_lifespan, revoke_refresh_token
   from realm where name='platform';
   select 'realm' as level, name, value from realm_attribute
    where realm_id=(select id from realm where name='platform') and name like 'clientSession%'
   union all
   select c.client_id, a.name, a.value from client_attributes a join client c on c.id=a.client_id
    where c.realm_id=(select id from realm where name='platform') and a.name like 'client.session%';"
   ```
2. Write the contracted values:
   ```bash
   kubectl exec -n identity postgres-0 -- psql -U postgres -d keycloak -v ON_ERROR_STOP=1 -c "
   update realm set access_token_lifespan=300, sso_idle_timeout=1800, sso_max_lifespan=36000, revoke_refresh_token=false
   where name='platform';"
   ```
   If step 1 listed a non-zero client-level `clientSession*` or `client.session.*` value, remove it too. The contract forbids those overrides.
3. Restart Keycloak so it reloads the realm from the database: `kubectl --as=break-glass:<operator-id> --as-group=platform:break-glass rollout restart deployment/keycloak -n identity`.
4. Rerun step 1 and confirm `300 | 1800 | 36000 | f` and no client-level rows.

---

## 8. Rollback Procedure

To roll back a faulty deployment:

1. Revert the commit in Git:
   ```bash
   git revert <commit-sha>
   ```
2. Open a PR, verify CI passes, and merge to `main`.
3. Flux detects the reverted commit and restores previous cluster state automatically.

---

## 9. Emergency Break-Glass Procedure

When manual cluster interventions are required to resolve an active outage:

### Break-Glass Identity
Execute commands with explicit `platform:break-glass` impersonation:
```bash
kubectl --as=break-glass:<operator-id> --as-group=platform:break-glass <command>
```
Without `--as-group=platform:break-glass`, requests are rejected by the admission policy.

### Hotfix Sequence
1. **Suspend Reconciliation**:
   ```bash
   kubectl --as=break-glass:<operator-id> --as-group=platform:break-glass \
     patch kustomization <layer> -n flux-system --type=merge -p '{"spec":{"suspend":true}}'
   ```
2. **Apply Emergency Fix**:
   Execute necessary changes under the break-glass identity.
3. **Reconcile Back to Git**:
   Immediately commit the fix to Git through a standard Pull Request and merge to `main`.
4. **Resume Reconciliation**:
   ```bash
   kubectl --as=break-glass:<operator-id> --as-group=platform:break-glass \
     patch kustomization <layer> -n flux-system --type=merge -p '{"spec":{"suspend":false}}'
   ```

---

## 10. Decommissioning Protected Resources

Namespaces and PersistentVolumeClaims marked with annotation `kustomize.toolkit.fluxcd.io/prune: disabled` are protected against automatic deletion by Flux:

1. Remove the resource declaration from Git via Pull Request and merge.
2. Once the layer reconciles without the declaration, delete the object under break-glass:
   ```bash
   kubectl --as=break-glass:<operator-id> --as-group=platform:break-glass \
     delete pvc <pvc-name> -n <namespace>
   ```

---

## 11. Upgrading Flux GitOps Controller

To upgrade Flux components:

1. Update the pinned Flux CLI locally.
2. Regenerate the component manifest:
   ```bash
   flux install --version=<new-version> --components=source-controller,kustomize-controller --export > clusters/<env>/flux-system/gotk-components.yaml
   ```
   *(On `clusters/gke/`, preserve the `spot-controllers` `nodeSelector`, toleration, and `64Mi`/`128Mi` resource patches on `source-controller` and `kustomize-controller`).*
3. Update `FLUX_VERSION` in `.github/workflows/gitops.yaml`.
4. Open a Pull Request, review diffs, and merge to `main`.
5. Flux reconciles and upgrades its own controllers in-cluster.

---

## 12. Policy Emergency Recovery (Last Resort)

If a misconfigured `ValidatingAdmissionPolicy` locks out even break-glass operations on K3s:

1. Log into the node as root.
2. Temporarily restart K3s with admission validation disabled:
   Add `--kube-apiserver-arg=disable-admission-plugins=ValidatingAdmissionPolicy` to `/etc/rancher/k3s/config.yaml` and restart `k3s`:
   ```bash
   sudo systemctl restart k3s
   ```
3. Delete the problematic `ValidatingAdmissionPolicyBinding`.
4. Fix the policy in Git and merge to `main`.
5. Remove the temporary disable flag from `/etc/rancher/k3s/config.yaml` and restart `k3s`.
6. Flux will reapply the corrected policy from Git.

---

## 13. Read-Only Workstation Kubeconfig Setup

1. Remove any previous cluster-admin kubeconfigs from operator workstations:
   ```bash
   rm -f ~/.kube/nacfson-*.yaml
   ```
2. Run the helper script to issue a 24-hour token:
   ```bash
   ./scripts/ops/operator-kubeconfig.sh <vm> [<env>]
   ```
3. Test read-only permissions:
   ```bash
   KUBECONFIG=~/.kube/nacfson-<env>.yaml kubectl auth can-i create deployments -n identity
   # Output MUST be: no

   KUBECONFIG=~/.kube/nacfson-<env>.yaml flux get kustomizations -A
   # Successfully displays status of all layers
   ```

---

## 14. Retired Procedures (Forbidden)

All legacy manual deployment, rollback, and budget scripts, baseline state files, `vault-registry-proxy`, and manual `kubectl apply -k deploy/...` or `kubectl apply -f deploy/...` procedures from prior versions have been permanently retired and deleted.

Any manual deployment outside the authorized break-glass workflow is strictly blocked by the admission controller.

---

## 15. Project Log History & OCI Observability (`local-k3s` VictoriaLogs, `gke` Kafka Sink, OCI `A1-1`/`A1-2` Loki, Grafana & `#errors`)

Stored history covers `proj-*` stdout and stderr only; platform namespaces remain live-only (`kubectl logs` or Headlamp).

### Collector Recovery State (Spec 012 Solution B)

Across both `local-k3s` and `gke`, `DaemonSet/fluent-bit` replaces the retired single-node `fluent-bit-state` RWO PVC with per-node `hostPath` `/var/lib/fluent-bit-state` (`type: DirectoryOrCreate`, mounted `readOnly: false` at `/state` per Constitution Amendment `2.3.0`):
- `/state/tail.db` (SQLite WAL) checkpoints byte offsets per `/var/log/pods` file on the same node disk.
- `/state/chunks` persists in-flight multiline, `rewrite_tag`, and output chunks to disk, strictly capped at `256 MiB` per node (`256M` single HTTP sink on `local-k3s`; `192M` `logs.proj.valid` + `64M` `logs.proj.quarantine` on `gke` `[OUTPUT] kafka` to OCI WireGuard brokers `10.200.0.11..13:9092`).
- On `gke`, in-cluster `StatefulSet/victorialogs`, `Deployment/error-detector`, `PVC/error-detector-state`, `ServiceAccount/error-detector`, and `NetworkPolicy/error-detector-egress` are deleted (reclaiming `25m / 64 MiB` on GKE and freeing a `318m / 783 MiB` per-project budget). OCI `A1-2` (`10.200.0.12`) runs `loki.service` (`0.0.0.0:3100` mTLS restricted by `nftables` to loopback and `10.200.0.11/32`, `10 GiB` loopback ext4 `/var/lib/loki.img` at `/var/lib/loki`, 14d retention), `vector.service` (consuming `logs.proj.*` and `ops.platform.*` into Loki), and `error-detector.service` (consuming `logs.proj.*` and emitting `#errors` alerts to `alerts.errors` with `GRAFANA_BASE_URL` unset). OCI `A1-1` (`10.200.0.11`) runs private `grafana.service` (`docker.io/grafana/grafana:12.0.0-ubuntu`, `512M` cap, `/etc/grafana/admin-password` `0400`/`472:472`, `obs_ui` WireGuard `10.201.1.0/28` -> `10.200.0.11:3000`) plus `blog-analytics-refresh.timer` (`15min`, `MemoryMax=256M`, querying `A1-2` Loki over mTLS via `analytics/duckdb/mtls_forwarder.py`). GKE `ops-relay` consumes `alerts.errors` (`ALERTS_ERRORS_TOPIC=alerts.errors`) and posts to Discord `#errors` via `vault-notify-proxy` (`NOTIFY_GRANTS` includes `errors:observability:ops-relay` alongside `kafka:observability:ops-relay`). Manage Discord webhooks via the built-in loopback Admin UI (`kubectl -n vault port-forward deploy/vault-notify-proxy 18082:8081` -> `http://127.0.0.1:18082`) and manage OpenBao Kubernetes auth/policies/roles declaratively via `infra/vault/` Terraform.

### OCI `A1-1` / `A1-2` Observability Verification & Recovery

1. **Pre-rollout `__consumer_offsets`, VCN & `/etc/grafana/admin-password` checks**: before deploying `vector` or `error-detector` on `a1-2`, confirm `__consumer_offsets` reports exactly `PartitionCount: 3` (not Kafka's unpinned default of 50) with RF=3, so consumer-group commits spread across brokers and the 20 GiB disk budget holds. Before deploying `grafana` on `a1-1` (`DEPLOY REQUIRES NINUX'S EXPLICIT OK.`), ensure `infra/oci/terraform/network.tf` (`10.200.0.11/32` -> TCP `3100`) is applied, `/etc/grafana/admin-password` exists on `a1-1` (`0400`, owned `472:472`), and operator WireGuard peers are enrolled via `scripts/ops/wg-sync.py`.
2. **Loopback disk, mTLS Loki & `A1-1` Grafana/DuckDB checks**: verify `/var/lib/loki` is mounted from `/var/lib/loki.img` (`findmnt /var/lib/loki` and `ops-sample.sh` `loki.disk.free_ratio` / `loki.disk.ok`), verify `10.200.0.12:3100` mTLS (`https://10.200.0.12:3100/ready`) from `a1-1` using `/etc/grafana/tls/{ca.crt,grafana-a1-1.crt,grafana-a1-1.key}`, check `systemctl status grafana.service blog-analytics-refresh.timer` on `a1-1`, and verify `http://10.200.0.11:3000/api/health` over operator WireGuard (`10.201.1.0/28`).
3. **Scoped cert renewal & post-`replace-controller.yml` recovery**: `ops-certs.sh` scans `/etc/kafka/tls/*.crt`, `/etc/loki/tls/*.crt`, and `/etc/grafana/tls/*.crt`, and `renew-certs.yml` restarts only units whose identity certificates rotated (`vector`, `loki`, `error-detector`, `grafana` do not restart `kafka.service`). After running `infra/oci/ansible/replace-controller.yml`, reseed `/etc/grafana/admin-password` (`0400`, `472:472`) on `a1-1` if replaced and re-run `infra/oci/ansible/site.yml` to re-converge observability units, TLS copies, and `/etc/nacfson/applied-commit`.
4. **Offline headless end-to-end rehearsal**:
   ```bash
   ./scripts/ops/kafka-rehearsal.sh up --with-observability
   ./scripts/ops/kafka-rehearsal.sh test observability_pipeline
   ./scripts/ops/kafka-rehearsal.sh down --with-observability
   ```

### OCI Broker Rebuild & WireGuard Key Restore

To rebuild a broker, run `infra/oci/ansible/site.yml` (or `rebuild-node.yml -e target=<host>`). The key is restored, so you do not edit any peer. Before the run, open `kubectl -n vault port-forward svc/openbao-service 8200:8200` in a separate shell. Then export `VAULT_ADDR=http://127.0.0.1:8200` and a short-lived `VAULT_TOKEN` that has only the Terraform-managed `wireguard-keys` policy (for example, `bao token create -policy=wireguard-keys -ttl=1h`). The `wireguard` role reads `kv/data/wireguard/<host>` on the controller and writes that key to `/etc/wireguard/private.key` (`0600`) on the new disk. The public key therefore stays the same, and the brokers, `infra/wireguard/peers.yaml`, and the GKE `wg-slot-agent` need no change. `wg genkey` runs only when neither the disk nor OpenBao has a key. The role then stores the new key at the same path (check-and-set `cas=0`), so the next rebuild is a restore. A key that exists only on disk is copied to OpenBao on the next run that has `VAULT_*` set. `wireguard_rotate_key=true` overwrites the OpenBao entry. The role stops instead of generating or rotating a key when `VAULT_ADDR`/`VAULT_TOKEN` are unset and the disk has no key or `wireguard_rotate_key=true` is set. It also stops when the disk key and the OpenBao key differ and you did not request a rotation. If `rebuild-node.yml` prints its "new WireGuard key" reminder after a restore, ignore it: the public key did not change, so `wg-sync.py sync-oci` has nothing to change.

### GKE WireGuard Slot Key Restore

`Job/wg-slot-keygen` mirrors `Secret/oci-link/wg-slot-keys` to OpenBao `kv/data/wireguard/gke/slot-<n>` (field `private_key`) through its own Kubernetes-auth role `wg-slot-keygen`. That role can only create and read, so it never overwrites an entry. A rebuilt cluster therefore gets the same slot keys, and `infra/wireguard/peers.yaml` (`gke_slots`) and every broker `wg0.conf` stay valid. On a cluster rebuild, restore the OpenBao Raft snapshot first. Until then, keygen fails on purpose rather than mint new keys (`SlotKeyMissing`). After the restore, delete `Job/wg-slot-keygen`; Flux recreates it within 5 minutes and it restores every slot into the Secret. A missing slot is generated only when OpenBao already holds another slot key (the pool grew) or when `wg-slot-pool` carries `bootstrap=true`. Add `bootstrap=true` to the `wg-slot-pool` generator literals only for the very first cluster, with no Secret and an empty OpenBao, and remove it in the next PR; leaving it set would let a later rebuild mint keys. A `SlotKeyConflict` Event means the Secret and OpenBao disagree and the Job wrote nothing. The key whose public key matches `gke_slots` in `peers.yaml` is the right one; fix the other with an operator-admin token. An `OpenBaoUnavailable` Event means OpenBao was unreachable, sealed, or refused the login: the Secret kept serving and this run made no backup. The Job runs again only when Flux recreates it, so delete the Job once OpenBao is healthy. The new code reaches the cluster only after `build-images` publishes `ghcr.io/nacfson/wg-slot-agent` and a follow-up PR pins its digest in `clusters/gke/oci-link/kustomization.yaml`, and backups start only after `infra/vault` Terraform creates the `wg-slot-keygen` role and policy.

### Open the Local / Legacy VPS VictoriaLogs UI

1. On `local-k3s` (when its API is on `127.0.0.1:6443`): `./scripts/ops/open-hubble-ui.sh` and `./scripts/ops/open-victorialogs-ui.sh`.
2. Example LogsQL (Contract v3):
   - `{k8s.namespace.name="proj-pn"}`
   - `{k8s.namespace.name="proj-pn"} level:=error`
   - `trace_id:=4bf92f3577b34da6a3ce929d0e0e4736`
   - `level:=error | stats by (service.version, exception.type) count()`
   - `_msg:"[REDACTED:"`
3. Quarantine Tenant (`AccountID 0, ProjectID 1`):
   ```bash
   curl -fsS -H 'ProjectID: 1' -X POST \
     --data-urlencode 'query=*' \
     --data-urlencode 'limit=50' \
     http://127.0.0.1:9428/select/logsql/query
   ```

---

## 16. GKE Platform Cutover & Recovery Drills (Spec 012 Gates 2–4)

Cloud provisioning and production cutover follow strict sequential gates after Gate 1 offline verification passes ([`spec012-gke-platform-migration.md`](designs/spec012-gke-platform-migration.md)).

### 16.1 Gate 2 — Local Fluent Bit Outage & Crash Recovery Drill (`local-k3s`)

Verify `CollectorRecoveryState` (`/var/lib/fluent-bit-state`) before touching production state:

1. Reconcile `clusters/local-k3s` and verify `DaemonSet/fluent-bit` mounts `/var/lib/fluent-bit-state` at `/state` with zero `PVC/fluent-bit-state`.
2. Suspend `observability` reconciliation and scale `StatefulSet/victorialogs` to `0` under break-glass:
   ```bash
   kubectl --as=break-glass:drill --as-group=platform:break-glass \
     patch kustomization observability -n flux-system --type=merge -p '{"spec":{"suspend":true}}'
   kubectl --as=break-glass:drill --as-group=platform:break-glass \
     scale statefulset/victorialogs -n observability --replicas=0
   ```
3. Emit `200` numbered JSON log lines from a `proj-*` pod (`seq 1 200`), delete the `fluent-bit` pod mid-outage so it restarts against `/state/tail.db` and `/state/chunks`, then scale `StatefulSet/victorialogs` back to `1` and resume `observability`.
4. Query VictoriaLogs (`http://127.0.0.1:9428/select/logsql/query`) and confirm all `200/200` sequence numbers arrive with **zero missing and zero duplicate records** (`SC-002`).

### 16.2 Gate 3 — Full-State Bundle Extraction & Local Restore Rehearsal (`local-k3s`)

Rehearse the complete production backup and identity-preserving restore locally before provisioning GKE:

1. **Extract read-only production bundle from `vps-k3s`** into a `0700` directory outside Git:
   ```bash
   export BUNDLE_DIR="$HOME/.nacfson-cutover/$(date -u +%Y%m%dT%H%M%SZ)"
   ./scripts/ops/cutover-bundle.sh export --bundle-dir "$BUNDLE_DIR" --ssh oracleCloud
   ```
   Produces 6 verified artifacts (`openbao.snap`, `keycloak.dump.gz`, `proj_pn.dump.gz`, `proj_health.dump.gz`, `edge-tls-secrets.yaml`, `victoria-logs-data.tar.gz`) plus `manifest.sha256`.
2. **Verify offline checksums and archive headers**:
   ```bash
   ./scripts/ops/cutover-bundle.sh verify --bundle-dir "$BUNDLE_DIR"
   ```
3. **Restore onto `local-k3s` and verify identity continuity**:
   ```bash
   ./scripts/ops/cutover-bundle.sh restore --bundle-dir "$BUNDLE_DIR" --target local-k3s --yes
   ./scripts/verify/smoke-auth-chain.sh --env local-k3s
   ```
   Confirm `openbao-0` unseals, `terraform -chdir=infra/vault apply` + `vault-reconcile.sh --confirm` re-bind the local cluster's `kube-root-ca.crt` and token reviewer JWT, `keycloak` + `proj_pn` + `proj_health` databases restore cleanly, and existing user `(issuer, subject)` rows remain intact (`SC-003`).

### 16.3 Gate 4 — Single-Shot GKE Cutover & `vps-k3s` Repurposing (`nacfson-pipeline` / `asia-northeast3-a`)

Execute only after Gate 2 and Gate 3 pass:

1. **Provision GCP prerequisites (`nacfson-pipeline`, `asia-northeast3-a`) with Terraform (Spec 015)**:
   - Follow [`docs/runbooks/gke-terraform.md`](runbooks/gke-terraform.md) Part 1 from Cloud Shell: `infra/gcp/bootstrap` → `project` → `gke`, each with `plan -out` and `apply <saved plan>`.
   - It creates the dedicated VPC (Private Google Access), the zonal cluster and both Design 1 pools, the Artifact Registry `nacfson-public` with `deploy/gcp/gar-cleanup-policy.json`, the Cloud KMS key `nacfson-vault/openbao-unseal` with `openbao-kms@nacfson-pipeline.iam.gserviceaccount.com` and its Workload Identity binding, and the reserved web address `gke-ingress-ip`.
   - No node static IP or manual firewall rule: web traffic enters through the single L4 pass-through load balancer that GKE builds from `Service/platform/traefik` ([`spec015-gke-terraform-infra.md`](designs/spec015-gke-terraform-infra.md)).
   - Run `deploy/gcp/cloudbuild.yaml` to publish pinned `@sha256` multi-arch images.
2. **Measure live GKE node pools & bootstrap Flux**:
   - Verify `kubectl get nodes -o jsonpath` allocatable values match `clusters/gke/capacity.yaml` (`2870m / 7158Mi`).
   - Apply `clusters/gke/flux-system/` so Flux reconciles `clusters/gke/layers.yaml`.
3. **Export fresh final cutover bundle & restore onto GKE with KMS migration**:
   ```bash
   export BUNDLE_DIR="$HOME/.nacfson-cutover/gate4-$(date -u +%Y%m%dT%H%M%SZ)"
   ./scripts/ops/cutover-bundle.sh export --bundle-dir "$BUNDLE_DIR" --ssh oracleCloud
   ./scripts/ops/cutover-bundle.sh restore --bundle-dir "$BUNDLE_DIR" --target gke --migrate-kms --yes
   ```
   `restore --target gke --migrate-kms` automatically:
   - Verifies `manifest.sha256` across all 6 artifacts.
   - Pre-seeds `edge-tls-secrets.yaml` (`auth-tls`, `pn-tls`, `health-tls`, `blog-tls`, and Let's Encrypt ACME account key) so GKE serves valid TLS immediately without Let's Encrypt rate-limit risk.
   - Suspends `Kustomization/vault` and `Kustomization/identity`, boots `openbao-0` with the live Git config minus its `seal` stanza (Shamir), restores `openbao.snap` and unseals.
   - Re-applies the live `seal "gcpckms"` config and runs `bao operator unseal -migrate`, so GKE node upgrades auto-unseal `openbao-0` via Workload Identity.
   - Runs `terraform -chdir=infra/vault apply` + `scripts/vault/vault-reconcile.sh --confirm` to replace K3s's CA/JWT with GKE's `ConfigMap/kube-root-ca.crt`.
   - Resumes `vault`, waits for the `database` layer and `postgres-0`, then restores `keycloak.dump.gz`, `proj_pn.dump.gz` and `proj_health.dump.gz`.
   - Resumes `identity`, so Keycloak starts on the restored database. Full order: [Spec 012 cutover restore](designs/spec012-gke-platform-migration.md).
4. **Pre-DNS `--resolve` verification & Cloudflare/DNS cutover**:
   - Run `./scripts/verify/smoke-auth-chain.sh` using `curl --resolve <host>:443:<NODE1_STATIC_IP>` across `auth.nacfson.cloud`, `pn.nacfson.cloud`, `health.nacfson.cloud`, and `blog.nacfson.cloud`; verify zero TLS warnings and intact OIDC sessions (`SC-004`).
   - Update DNS `A` records to `<NODE1_STATIC_IP>` and re-run `./scripts/verify/smoke-auth-chain.sh` against live public DNS.
5. **Immediate Same-Window `vps-k3s` Repurposing (`FR-011`)**:
   - Once public DNS serves traffic cleanly on GKE, archive `victoria-logs-data.tar.gz` for Spec 014 import into OCI VM 4, shrink/recreate the `4 OCPU / 24 GiB` `vps-k3s` ARM64 instance into `1 OCPU / 6 GiB` OCI Kafka Broker VM 1 (`10.200.0.11`) for Spec 013, and remove `clusters/vps-k3s/` via PR.

