# Spec 003: Minimal VM Bootstrap (Ansible K3s Host Provisioning)

- **Author:** nacfson
- **Date:** 2026-10-03
- **Status:** Implemented (Base host bootstrap complete; extended with Stage 4 FluxCD installation by [Spec 004](./spec004-flux-gitops-reconciliation.md))

---

## Overview

Before platform or project workloads can run, an existing Linux VM must be deterministically prepared with a verified, pinned K3s cluster. This specification defines a minimal, idempotent Ansible playbook (`bootstrap/`) requiring **only three feature-specific inputs**—the target VM address, SSH user, and explicit pinned K3s release tag (`v1.35.9+k3s1`)—while reusing existing operator SSH authentication and noninteractive `sudo`.

The playbook validates host prerequisites read-only, classifies the host (`fresh`, `managed_compatible`, or `conflicting_or_unknown`), atomically installs the SHA-256 verified ARM64 `k3s` binary and a reviewed `systemd` server unit on fresh hosts, writes a non-secret root-owned receipt (`/var/lib/nacfson-bootstrap/installation.json`), and verifies four bounded readiness conditions (service active/enabled, `/readyz`, single `Ready` node, and `kube-system/coredns` rollout) without touching application workloads, OpenBao secrets, or cloud firewalls.

> **Scope Evolution Note:** Originally, bootstrap terminated strictly at base K3s readiness (`Separate platform deployment`). [Spec 004](./spec004-flux-gitops-reconciliation.md) (Decision `R17`) amended this boundary to add an idempotent Stage 4 (`bootstrap/tasks/reconciler.yml` + `gitops_environment` input) that installs FluxCD controllers from `clusters/<env>/flux-system/` when absent while leaving OpenBao and all workloads to GitOps reconciliation.

---

## The Problem

1. **Unpinned, Opaque Installer Scripts:** Running `curl -sfL https://get.k3s.io | sh -` downloads unpinned channel scripts that mutate existing configurations or silently upgrade clusters on rerun.
2. **Silent Prerequisite & Partial-Install Hazards:** Missing cgroups, swap enabled, conflicting CIDR ranges (`10.42.0.0/16`, `10.43.0.0/16`), insufficient disk/RAM, or interrupted installations can leave a host broken or cause destructive overwrites on retry.
3. **Scope Creep & Secret Leakage:** Mixing cloud VM creation, firewall edits, kubeconfig export, or application/Vault credential seeding into host bootstrap violates [Constitution](../governance/CONSTITUTION.md) Principle V and couples infrastructure setup to application identity services.

---

## Goals

- Prepare a fresh supported Ubuntu Server 24.04 LTS ARM64 VM with one `ansible-playbook` invocation and three explicit settings (`FR-001`, `FR-003`, `SC-001`).
- Detect and halt on missing inputs, unmet host prerequisites, checksum mismatches, CIDR/port conflicts, or unrecognized existing cluster state before mutating the host (`FR-002`, `FR-005`, `SC-004`).
- Verify all four bounded readiness checks (systemd active/enabled, local `/readyz`, 1 `Ready` node, CoreDNS rollout) within explicit finite deadlines (`FR-004`, `SC-002`).
- Make repeated runs on a healthy managed host strictly read-only—preserving cluster UID, data, binary/unit hashes, and avoiding restarts or reinstalls (`FR-006`, `SC-003`).
- Maintain zero backend credential handling, zero kubeconfig export to the controller, and zero application/Vault workload deployment (`FR-007`–`FR-009`, `SC-005`).

---

## Non-Goals

- **Cloud Infrastructure or Firewall Provisioning:** Never creates VMs, modifies cloud security lists, or disables host firewalls (`FR-008`).
- **Disk Partitioning, Formatting, or Backup/Restore:** Uses existing host filesystems (`/var/lib/rancher/k3s`) without formatting disks or restoring snapshots (`FR-008`).
- **Multi-Node Joining, HA Datastores, or Custom Tuning:** Single-node `k3s server` with default SQLite datastore, bundled CoreDNS/Traefik/local-path, and standard `10.42.0.0/16` + `10.43.0.0/16` CIDRs (`FR-003`).
- **Automatic Upgrades, Downgrades, or Uninstall/Reset:** Version or configuration conflicts stop unchanged for explicit operator recovery rather than mutating existing state (`FR-006`).
- **Vault, Registry Mirror, or Application Deployment:** OpenBao, `vault-registry-proxy`, and project workloads remain outside base host bootstrap (`FR-007`, `FR-008`).

---

## Key Decisions & Clarifications

- **Three Mandatory Settings + Existing SSH Auth:** Target host (one-host inline inventory `'VM_ADDRESS,'`), SSH user (`-u SSH_USER`), and explicit `k3s_version` (`-e k3s_version=v1.35.9+k3s1`). No SSH key variables, cloud SDKs, or password prompts; `StrictHostKeyChecking=yes` remains enforced. *(Amended in [Spec 004](./spec004-flux-gitops-reconciliation.md) `R17` to add `gitops_environment` for Stage 4 Flux installation.)*
- **Direct Binary + Reviewed Systemd Unit (No Installer Script):** Download the ARM64 binary and published SHA-256 manifest over verified HTTPS, verify checksums, place `/usr/local/bin/k3s`, render `bootstrap/templates/k3s.service.j2`, and validate with `systemd-analyze verify`.
- **Non-Secret Installation Receipt (`/var/lib/nacfson-bootstrap/installation.json`):** Written atomically (`root`, mode `0600`) **only after** both binary and unit files are complete. Stores `profile_revision`, `k3s_version`, `binary_sha256`, and `unit_sha256`—never cluster tokens, private keys, kubeconfig, or datastore hashes.
- **3-Way Host State Classification:** Before mutation, `preflight.yml` classifies the target as `fresh`, `managed_compatible`, or `conflicting_or_unknown`. Healthy reruns skip file writes and service restarts; stopped compatible services are started without reinstall; missing receipts or modified units/configs halt immediately without executing unknown binaries.
- **Bootstrap Capacity Floor vs. Workload Sizing:** Minimum `2` vCPUs, `1,900 MiB` reported total RAM (accounting for kernel reservation on nominal 2 GB VMs), and `10 GiB` free on the filesystem backing `/var/lib/rancher` are host admission checks only, distinct from [Spec 001](./spec001-project-platform.md) / [Spec 004](./spec004-flux-gitops-reconciliation.md) $1/n$ workload budgeting.

---

## Technical Plan (Architecture)

### 1. Playbook Structure (`bootstrap/`)

- `bootstrap/ansible.cfg`: SSH host-key verification enabled, existing SSH agent/config, noninteractive auth, `15s` connection timeout.
- `bootstrap/requirements.txt`: Pins `ansible-core==2.21.4` for Python 3.12 controller (zero external Ansible collections or cloud SDKs).
- `bootstrap/bootstrap.yml`: Entrypoint validating controller inputs locally before touching the target, handling `--check` (`validation_only`), dispatching `preflight.yml` → `install.yml` → `verify.yml` (plus `reconciler.yml` added in [Spec 004](./spec004-flux-gitops-reconciliation.md)), and emitting structured sanitized `bootstrap_result`.
- `bootstrap/tasks/preflight.yml`: Read-only host inspection and 3-way classification (`60s` task bounds).
- `bootstrap/tasks/install.yml`: Fresh-only HTTPS binary download, SHA-256 verification, atomic placement, systemd unit validation, receipt write, and nonblocking service start (`managed_compatible` skips artifact/receipt writes).
- `bootstrap/tasks/verify.yml`: Four bounded readiness checks via local privileged `k3s kubectl` over SSH (`5s` per API call, `300s` stage deadlines).
- `bootstrap/templates/k3s.service.j2`: Root-owned `k3s server` unit (`Type=notify`, `Delegate=yes`, `KillMode=process`, restart-on-failure, `overlay`/`br_netfilter` module loading, `300s` startup limit, default SQLite & restrictive kubeconfig permissions).

---

### 2. Operator Contract (`contracts/bootstrap.md`)

#### Invocation & Input Guards
```bash
ansible-playbook -i 'VM_ADDRESS,' -u SSH_USER bootstrap.yml \
  -e 'k3s_version=v1.35.9+k3s1'
```
*(After [Spec 004](./spec004-flux-gitops-reconciliation.md), `-e gitops_environment=<local-k3s|vps-k3s>` is also required.)*

- **Strict Single-Target Enforcement:** Zero hosts (`rc=2`), multiple hosts (`rc=2`), missing `-u` (`rc=2`), missing `k3s_version` (`rc=2`), or unsupported `k3s_version` (`rc=2`) fail locally before target fact gathering.

#### Target Preconditions
- **OS & Tooling:** Ubuntu Server 24.04 LTS ARM64, Python 3.12, `systemd`, existing noninteractive `sudo`, verified SSH host identity, working DNS, default route, HTTPS CA trust, normal Ubuntu system/network tools.
- **Hardware Floor:** `>= 2` visible vCPUs, `>= 1,900 MiB` reported total RAM, `>= 10 GiB` free on the nearest existing ancestor filesystem backing `/var/lib/rancher`.
- **Kernel & Network:** Swap disabled, supported cgroups, usable `overlay` and `br_netfilter` kernel support. On fresh hosts, pod/service CIDRs `10.42.0.0/16` and `10.43.0.0/16` must not overlap non-default routes/interfaces, and required release ports must be free.
- **Artifact Reachability:** Public release artifacts and bootstrap images reachable independently of Vault, Keycloak, or private GHCR credentials. Preflight explicitly states that host checks cannot observe external cloud firewall policies.

#### Fixed Execution Limits

| Operation | Bound |
|---|---|
| SSH connection timeout | `15 seconds` |
| Ordinary inspection / remote task | `60 seconds` |
| Download request idle wait | `30 seconds` |
| One artifact download (outer bound) | `600 seconds` |
| Service activation request | `60 seconds` (nonblocking activation) |
| Service startup (`k3s.service`) | `300 seconds` |
| Each service / API / node / DNS readiness stage | `300 seconds` |
| Individual `k3s kubectl` API request | `5 seconds` |

No unbounded retry loops or `ignore_errors` workarounds are permitted.

#### Outcomes, Ownership & Reruns
- **Outcomes:**
  - `Ready`: Exit `0`; identifies target, version, and all 4 passing readiness checks; instructs operator to proceed to separate deployment/preflight.
  - `Failed`: Nonzero exit; identifies target, failed condition/stage, and completed stages; preserves existing files/data without false rollback claims or broad uninstall suggestions.
  - `Validation only` (`--check`): Read-only inspection with zero mutations; never claims a fresh target is ready.
  - Sanitization: Never prints credentials, full kubeconfig, raw environments, or sensitive journal output.
- **Owned Files:** `/usr/local/bin/k3s`, PATH symlinks (`/usr/bin/k3s`, `/usr/bin/kubectl`, `/usr/local/bin/kubectl`), target user non-root kubeconfig (`~/.kube/config`, mode `0600`), systemd unit definition, and `/var/lib/nacfson-bootstrap/installation.json`. K3s owns its runtime state.

---

### 3. Data Model & State Transitions (`data-model.md`)

#### Installation Receipt Schema (`/var/lib/nacfson-bootstrap/installation.json`, root-owned, `0600`)

| Field | Value / Meaning |
|---|---|
| `profile_revision` | Internal bootstrap compatibility revision (initially `1`) |
| `k3s_version` | Exact installed K3s release tag (e.g., `v1.35.9+k3s1`) |
| `binary_sha256` | Verified SHA-256 digest of `/usr/local/bin/k3s` |
| `unit_sha256` | SHA-256 digest of the installed non-secret systemd unit |

#### State Transition Matrix

| Observed Target State | Allowed Action | Result |
|---|---|---|
| Fresh and prerequisites satisfied | Install binary & unit, `systemd-analyze verify`, write receipt, enable/start | Proceed to 4 readiness checks |
| Fresh but invalid prerequisites | Report specific failed condition | Zero installation changes |
| Managed-compatible, running | Read-only verification only (skip file/receipt writes & restarts) | `ready` or `failed` |
| Managed-compatible, stopped/disabled | Enable/start without reinstall | Proceed to 4 readiness checks |
| Files/data present without valid receipt | Report partial/unknown state | Stop; no auto-repair or reset |
| Receipt exists, but version/files/drop-ins/config conflict | Report conflict | Stop; no upgrade or overwrite |
| Compatible install, readiness timeout | Report failed stage & completed stages | Preserve installation & data |

#### Bootstrap Result Fields (Sanitized)
`target`, `requested_version`, `observed_version` (when known), `completed_stages`, `readiness_outcomes` (service, API, node, CoreDNS), `status` (`ready | failed | validation_only`), `failed_stage` (when applicable), and `next_action`.

---

### 4. Validation Record (`validation.md`)

#### Controller & Static Verification (All Passed)

| Test Case | Command / Artifact | Result |
|---|---|---|
| Playbook Syntax Check | `ansible-playbook -i 'syntax-check-vm,' -u ubuntu -e 'k3s_version=v1.35.9+k3s1' bootstrap/bootstrap.yml --syntax-check` | **PASS (`rc=0`)** |
| Zero Inventory Hosts | `ansible-playbook bootstrap/bootstrap.yml` | **PASS (`rc=2`)** |
| Multiple Inventory Hosts | `ansible-playbook -i 'host-one,host-two,' -u ubuntu -e 'k3s_version=v1.35.9+k3s1' bootstrap/bootstrap.yml` | **PASS (`rc=2`)** |
| Missing Remote User | `ansible-playbook -i 'test-vm,' -e 'k3s_version=v1.35.9+k3s1' bootstrap/bootstrap.yml` | **PASS (`rc=2`)** |
| Missing K3s Version | `ansible-playbook -i 'test-vm,' -u ubuntu bootstrap/bootstrap.yml` | **PASS (`rc=2`)** |
| Unsupported K3s Version | `ansible-playbook -i 'test-vm,' -u ubuntu -e 'k3s_version=v0.0.0+k3s1' bootstrap/bootstrap.yml` | **PASS (`rc=2`)** |
| CI Lint Integration | `.github/workflows/lint.yaml` (`bootstrap-syntax` job with Python 3.12) | **PASS** |
| Non-Root Kubectl Execution | `ssh <target> 'kubectl get nodes'` (mode `0600` `~/.kube/config` + `/usr/bin/kubectl`) | **PASS** |

- **Requirements Audit (`FR-001`–`FR-009`):** All 9 functional requirements passed code/playbook audit (`preflight.yml`, `install.yml`, `verify.yml`, `bootstrap.yml`, `k3s.service.j2`).
- **Live Acceptance Status (`SC-001`–`SC-005`):**
  - `SC-005` (zero backend credentials & zero app deployments): **PASS** (full audit).
  - `SC-004` (invalid-input & conflict failures): **PARTIALLY VERIFIED** (controller `rc=2` input cases passed; host-level negative fixtures pending disposable VM fixtures).
  - `SC-001`–`SC-003` (2 fresh VM installs, 4 live readiness checks, 2 consecutive healthy reruns): recorded as **PENDING LIVE VM FIXTURE** at Spec 003 closeout (subsequently exercised during [Spec 004](./spec004-flux-gitops-reconciliation.md) live cluster bring-up).

---

## Alternatives Considered

| Area | Alternative Evaluated | Pros | Cons / Reason for Rejection |
|---|---|---|---|
| **Host Provisioner** | Bare shell script or third-party Ansible collections/roles | Quick or feature-rich | Bare scripts lack structured check-mode/JSON reporting; large roles inject unwanted defaults and lifecycle mutations (`FR-003`, `FR-008`). |
| **K3s Install Method** | Official `get.k3s.io` installer script | One-line convenience | Harder to pin, checksum-verify, and diff against managed systemd configuration; can overwrite prior service definitions on rerun. |
| **Image Delivery** | Air-gap K3s image tarball bundles | Offline startup | Adds distribution/storage overhead for a single public-bootstrap profile. |
| **Partial-State Recovery** | Automatic adopt, reset, uninstall, or multistage journal | Self-healing in some cases | Risks silent data loss on existing clusters; halting on unverified state protects existing data (`FR-006`). |
| **Operator UX** | Custom CLI wrapper + generated inventory files | Abstracted UX | Violates 3-input minimalism and duplicates standard `ansible-playbook` inline inventory (`-i 'host,'`). |
| **Test Harness** | Molecule / Docker-in-Docker systemd simulation | Automated local CI runs | Cannot authentically prove Ubuntu 24.04 ARM64 systemd, kernel modules (`overlay`, `br_netfilter`), cgroups, and K3s networking. |

---

## Non-Functional Requirements

- **Security:** SSH `StrictHostKeyChecking=yes` with zero password prompts or embedded private keys; zero kubeconfig exported to controller; target user `~/.kube/config` restricted to mode `0600`; root-owned `/var/lib/nacfson-bootstrap/installation.json` mode `0600`.
- **Reliability & Bounded Execution:** Every SSH connect (`15s`), remote task (`60s`), download (`30s` idle / `600s` total), service activation (`60s`), and readiness wait (`300s` per stage, `5s` per API call) is strictly bounded.
- **Idempotency & Rollout Safety:** Healthy reruns execute read-only inspection and verification with zero file writes, zero receipt rewrites, and zero `k3s` restarts.

---

## Implementation & Verification Reference

- **Bootstrap Playbook & Templates (`bootstrap/`):**
  - [`../../bootstrap/ansible.cfg`](../../bootstrap/ansible.cfg)
  - [`../../bootstrap/requirements.txt`](../../bootstrap/requirements.txt)
  - [`../../bootstrap/bootstrap.yml`](../../bootstrap/bootstrap.yml)
  - [`../../bootstrap/tasks/preflight.yml`](../../bootstrap/tasks/preflight.yml)
  - [`../../bootstrap/tasks/install.yml`](../../bootstrap/tasks/install.yml)
  - [`../../bootstrap/tasks/verify.yml`](../../bootstrap/tasks/verify.yml)
  - [`../../bootstrap/tasks/reconciler.yml`](../../bootstrap/tasks/reconciler.yml) *(added in [Spec 004](./spec004-flux-gitops-reconciliation.md))*
  - [`../../bootstrap/templates/k3s.service.j2`](../../bootstrap/templates/k3s.service.j2)
- **CI & Scope Documentation:**
  - [`../../.github/workflows/lint.yaml`](../../.github/workflows/lint.yaml) (`bootstrap-syntax` job)
  - [`../../docs/bootstrap-scope.md`](../../docs/bootstrap-scope.md)
  - [`../../CONSTITUTION.md`](../governance/CONSTITUTION.md)

---

*Consolidated from legacy Spec-Kit `specs/003-minimal-vm-bootstrap/` into EGM format.*
