#!/usr/bin/env python3

import argparse
import ipaddress
import json
import math
import os
import re
import sys
from urllib.parse import urlparse
import yaml

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gke_edge  # noqa: E402  (shared edge rules, Spec 015)

STATUS_PASSED = "PASSED"
STATUS_REJECTED_NO_MEASUREMENT = "REJECTED_NO_MEASUREMENT"
STATUS_REJECTED_ISOLATION = "REJECTED_ISOLATION"
STATUS_REJECTED_QOS = "REJECTED_QOS"
STATUS_REJECTED_UNBOUNDED = "REJECTED_UNBOUNDED"
STATUS_REJECTED_MEMORY_SHRINK = "REJECTED_MEMORY_SHRINK"
STATUS_REJECTED_OVER_BUDGET = "REJECTED_OVER_BUDGET"

PLATFORM_NAMESPACES = {"flux-system", "platform", "vault", "identity", "governance", "kube-system", "cert-manager", "observability", "oci-link"}

HOST_NETWORK_WORKLOADS = {
    ("oci-link", "DaemonSet", "wg-slot-agent"),
    ("observability", "DaemonSet", "fluent-bit"),
    ("observability", "Deployment", "ops-relay"),
}

OCI_LINK_HOST_RIGHTS = {
    ("DaemonSet", "wg-slot-agent"): {"capabilities": {"NET_ADMIN"}, "read_only_host_paths": {"/var/lib/fluent-bit-state"}},
}
NO_HOST_RIGHTS = {"capabilities": set(), "read_only_host_paths": set()}

KAFKA_CLIENT_CERTIFICATES = {
    ("observability", "fluent-bit-gke"): "fluent-bit-kafka-client",
    ("observability", "ops-relay"): "ops-relay-kafka-client",
}
OCI_TELEMETRY_CLIENT_CERTIFICATES = {
    ("observability", "vmagent-gke"): "vmagent-tls-client",
}
KAFKA_CLIENT_USAGES = {"digital signature", "client auth"}


def parse_cpu(val):
    if val is None:
        return None
    val_str = str(val).strip()
    if val_str.endswith("m"):
        return int(val_str[:-1])
    return int(float(val_str) * 1000)


def parse_memory_mib(val):
    if val is None:
        return None
    val_str = str(val).strip()
    if val_str.endswith("Ki"):
        return int(val_str[:-2]) / 1024.0
    if val_str.endswith("Mi"):
        return float(val_str[:-2])
    if val_str.endswith("Gi"):
        return float(val_str[:-2]) * 1024.0
    if val_str.endswith("Ti"):
        return float(val_str[:-2]) * 1024.0 * 1024.0
    return float(val_str) / (1024.0 * 1024.0)


def load_yaml_docs(file_path):
    if not os.path.exists(file_path):
        return []
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            content = f.read()
            if not content.strip():
                return []
            return [doc for doc in yaml.safe_load_all(content) if doc is not None]
    except Exception as e:
        sys.stderr.write(f"Error parsing YAML from {file_path}: {e}\n")
        sys.exit(2)


def sign_in_choice(docs):
    choice = None
    for doc in docs:
        if not isinstance(doc, dict):
            continue
        if isinstance(doc.get("signIn"), str):
            choice = doc.get("signIn")
        data = doc.get("data")
        if isinstance(data, dict) and isinstance(data.get("signIn"), str):
            choice = data.get("signIn")
        spec = doc.get("spec")
        if isinstance(spec, dict) and isinstance(spec.get("signIn"), str):
            choice = spec.get("signIn")
    if choice is None or choice == "":
        return "none", None
    if choice not in ("shared", "none"):
        return choice, f"signIn must be shared or none, got {choice!r}"
    return choice, None


def _as_port(value):
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


def _platform_ingress_ports(docs):
    ports = set()
    for doc in docs:
        if doc.get("kind") != "NetworkPolicy":
            continue
        for rule in (doc.get("spec") or {}).get("ingress") or []:
            from_platform = False
            for src in rule.get("from") or []:
                labels = (src.get("namespaceSelector") or {}).get("matchLabels") or {}
                if labels.get("name") == "platform" or labels.get("kubernetes.io/metadata.name") == "platform":
                    from_platform = True
            if not from_platform:
                continue
            for entry in rule.get("ports") or []:
                port = _as_port(entry.get("port"))
                if port is not None:
                    ports.add(port)
    return ports


def _services_by_name(docs):
    found = {}
    for doc in docs:
        if doc.get("kind") != "Service":
            continue
        name = (doc.get("metadata") or {}).get("name")
        if name:
            found[name] = doc
    return found


def _service_ports(svc):
    ports = set()
    for entry in (svc.get("spec") or {}).get("ports") or []:
        port = _as_port(entry.get("port"))
        if port is not None:
            ports.add(port)
    return ports


def _middleware_names(route):
    names = []
    for mw in route.get("middlewares") or []:
        if isinstance(mw, dict):
            names.append(mw.get("name") or "")
        elif isinstance(mw, str):
            names.append(mw)
    return names


def _gateway_or_signin_egress(rule):
    hits = []
    for dest in rule.get("to") or []:
        ns_labels = (dest.get("namespaceSelector") or {}).get("matchLabels") or {}
        pod_labels = (dest.get("podSelector") or {}).get("matchLabels") or {}
        ns = ns_labels.get("kubernetes.io/metadata.name") or ns_labels.get("name") or ""
        name = pod_labels.get("app.kubernetes.io/name") or pod_labels.get("app") or ""
        if ns == "identity" or name in ("gateway", "keycloak"):
            ports = []
            for entry in rule.get("ports") or []:
                port = _as_port(entry.get("port"))
                if port is not None:
                    ports.append(port)
            hits.append((name, ports))
    return hits


def _is_platform_namespace_selector(ns_selector):
    if not isinstance(ns_selector, dict) or ns_selector.get("matchExpressions"):
        return False
    labels = ns_selector.get("matchLabels")
    if not isinstance(labels, dict) or not labels:
        return False
    allowed_keys = {"name", "kubernetes.io/metadata.name"}
    return set(labels.keys()).issubset(allowed_keys) and all(v == "platform" for v in labels.values())


def _mentions_kube_system(ns_selector):
    if not isinstance(ns_selector, dict):
        return False
    labels = ns_selector.get("matchLabels") or {}
    if isinstance(labels, dict) and any(str(v) == "kube-system" for v in labels.values()):
        return True
    for expr in ns_selector.get("matchExpressions") or []:
        if isinstance(expr, dict) and "kube-system" in [str(v) for v in (expr.get("values") or [])]:
            return True
    return False


def _project_ingress_violations(doc, obj, kept):
    violations = []
    ingress_rules = (doc.get("spec") or {}).get("ingress")
    if ingress_rules is None:
        return violations
    if not isinstance(ingress_rules, list):
        violations.append({
            "rule": 2,
            "object": obj,
            "detail": "project NetworkPolicy ingress must be a list of rules" + kept,
        })
        return violations
    for rule in ingress_rules:
        if not isinstance(rule, dict):
            violations.append({
                "rule": 2,
                "object": obj,
                "detail": "project NetworkPolicy ingress rule must be an object" + kept,
            })
            continue
        peers = rule.get("from")
        if not isinstance(peers, list) or not peers:
            violations.append({
                "rule": 2,
                "object": obj,
                "detail": "project NetworkPolicy ingress rule must declare explicit non-empty 'from' peers (unrestricted ingress including kube-system is prohibited)" + kept,
            })
            continue
        for peer in peers:
            if not isinstance(peer, dict) or not peer:
                violations.append({
                    "rule": 2,
                    "object": obj,
                    "detail": "project NetworkPolicy ingress peer must not be empty (unrestricted ingress including kube-system is prohibited)" + kept,
                })
                continue
            if "ipBlock" in peer and peer["ipBlock"] is not None:
                violations.append({
                    "rule": 2,
                    "object": obj,
                    "detail": "project NetworkPolicy ingress must not allow ipBlock peers (only platform namespace or intra-namespace podSelector allowed)" + kept,
                })
                continue
            if "namespaceSelector" in peer:
                ns_selector = peer.get("namespaceSelector")
                if not _is_platform_namespace_selector(ns_selector):
                    if _mentions_kube_system(ns_selector):
                        detail = "project NetworkPolicy ingress must not allow kube-system peers (platform-only cross-namespace ingress)"
                    else:
                        detail = "project NetworkPolicy cross-namespace ingress must select strictly the platform namespace (kube-system and other foreign namespaces are prohibited)"
                    violations.append({
                        "rule": 2,
                        "object": obj,
                        "detail": detail + kept,
                    })
                continue
            if "podSelector" not in peer or not isinstance(peer.get("podSelector"), dict):
                violations.append({
                    "rule": 2,
                    "object": obj,
                    "detail": "project NetworkPolicy ingress peer must declare platform namespaceSelector or intra-namespace podSelector" + kept,
                })
    return violations


def check_project_doors(projects_dict):
    violations = []
    kept = "; last accepted door is not replaced"
    for proj_id, docs in sorted(projects_dict.items()):
        choice, choice_err = sign_in_choice(docs)
        if choice_err:
            violations.append({
                "rule": 2,
                "object": f"project/{proj_id}",
                "detail": choice_err + kept,
            })
            continue
        allowed_ports = _platform_ingress_ports(docs)
        services = _services_by_name(docs)
        for doc in docs:
            if doc.get("kind") != "NetworkPolicy":
                continue
            obj = f"{proj_id}/NetworkPolicy/{(doc.get('metadata') or {}).get('name', '')}"
            violations.extend(_project_ingress_violations(doc, obj, kept))
            for rule in (doc.get("spec") or {}).get("egress") or []:
                for name, ports in _gateway_or_signin_egress(rule):
                    gateway_confirm = name == "gateway" and ports == [8080]
                    if choice == "shared" and gateway_confirm:
                        continue
                    if choice != "shared":
                        detail = f"signIn {choice} forbids egress to the gateway or the sign-in service"
                    else:
                        detail = f"shared sign-in egress must be the gateway on port 8080, got {name or 'identity'} ports {ports}"
                    violations.append({"rule": 2, "object": obj, "detail": detail + kept})
        for doc in docs:
            if doc.get("kind") != "IngressRoute":
                continue
            obj = f"{proj_id}/IngressRoute/{(doc.get('metadata') or {}).get('name', '')}"
            for route in (doc.get("spec") or {}).get("routes") or []:
                names = _middleware_names(route)
                if "forward-auth" in names:
                    violations.append({
                        "rule": 2,
                        "object": obj,
                        "detail": "project door must not name forward-auth" + kept,
                    })
                if "strip-forged-headers" not in names:
                    violations.append({
                        "rule": 2,
                        "object": obj,
                        "detail": "project door must name strip-forged-headers" + kept,
                    })
                for svc_ref in route.get("services") or []:
                    svc_name = svc_ref.get("name")
                    foreign_ns = svc_ref.get("namespace")
                    if foreign_ns and foreign_ns != proj_id:
                        violations.append({
                            "rule": 2,
                            "object": obj,
                            "detail": f"service {svc_name} is outside project namespace {proj_id}" + kept,
                        })
                        continue
                    svc = services.get(svc_name)
                    if svc is None:
                        violations.append({
                            "rule": 2,
                            "object": obj,
                            "detail": f"service {svc_name} is not in project namespace {proj_id}" + kept,
                        })
                        continue
                    port = _as_port(svc_ref.get("port"))
                    if port is None or port not in _service_ports(svc):
                        violations.append({
                            "rule": 2,
                            "object": obj,
                            "detail": f"route port {svc_ref.get('port')} is not present on service {svc_name}" + kept,
                        })
                        continue
                    if port not in allowed_ports:
                        violations.append({
                            "rule": 2,
                            "object": obj,
                            "detail": f"route port {port} is not allowed from the platform namespace" + kept,
                        })
        forbidden_auth_envs = {"AUTH_JWT_JWKS_URL", "CENTRAL_AUTH_URL", "CENTRAL_AUTH_INTERNAL_URL"}
        for doc in docs:
            pod_spec, _ = get_pod_spec_and_meta(doc)
            if not pod_spec:
                continue
            obj = f"{proj_id}/{doc.get('kind', '')}/{(doc.get('metadata') or {}).get('name', '')}"
            for c in (pod_spec.get("containers") or []) + (pod_spec.get("initContainers") or []):
                for env_entry in c.get("env") or []:
                    if not isinstance(env_entry, dict):
                        continue
                    ename = str(env_entry.get("name") or "").strip()
                    eval_str = str(env_entry.get("value") or "").strip()
                    if ename in forbidden_auth_envs or "keycloak-service" in eval_str:
                        violations.append({
                            "rule": 2,
                            "object": f"{obj}:{c.get('name', '')}",
                            "detail": f"project container must not hold Keycloak config or JWKS URL ({ename})" + kept,
                        })
    return violations


TRANSLATION_POLICY_NAME = "pn-backend-translation-egress"
REQUIRED_PORTABLE_EXCEPT_CIDRS = frozenset({
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "169.254.169.254/32",
})
PROJECT_IMAGE_DIGEST_RE = re.compile(
    r"^(?:ghcr\.io/nacfson|[a-z0-9-]+-docker\.pkg\.dev/nacfson-pipeline/nacfson-public)/[a-z0-9._/-]+@sha256:[0-9a-f]{64}$"
)
WORLD_DETAIL = "translation egress must not allow unrestricted world or 0.0.0.0/0 without private/metadata except CIDRs"


def _is_portable_dns_peer(peer):
    if not isinstance(peer, dict) or peer.get("ipBlock") is not None:
        return False
    ns_selector = peer.get("namespaceSelector") or {}
    pod_selector = peer.get("podSelector") or {}
    if not isinstance(ns_selector, dict) or not isinstance(pod_selector, dict):
        return False
    if ns_selector.get("matchExpressions"):
        return False
    if ns_selector.get("matchLabels") != {"kubernetes.io/metadata.name": "kube-system"}:
        return False
    if pod_selector.get("matchLabels"):
        return False
    exprs = pod_selector.get("matchExpressions") or []
    if len(exprs) != 1 or not isinstance(exprs[0], dict):
        return False
    expr = exprs[0]
    values = expr.get("values") or []
    return (
        isinstance(values, list)
        and expr.get("key") == "k8s-app"
        and expr.get("operator") == "In"
        and len(values) == 2
        and set(values) == {"kube-dns", "node-local-dns"}
    )


def _validate_portable_https_egress(policy_doc, expected_app_name, obj_label):
    violations = []

    def add(detail):
        violations.append({"rule": 2, "object": obj_label, "detail": detail})

    spec = (policy_doc or {}).get("spec") or {}
    selector = (spec.get("podSelector") or {}).get("matchLabels") or {}
    if selector != {"app.kubernetes.io/name": expected_app_name}:
        add(f"egress policy must select only {expected_app_name}, got {selector!r}")

    egress_rules = spec.get("egress") or []
    has_kube_dns = False
    has_public_https = False

    for rule in egress_rules:
        if not isinstance(rule, dict):
            continue
        peers = rule.get("to") or []
        ports = rule.get("ports") or []
        if not peers:
            add(f"{obj_label} egress rule must not omit 'to' peers")
            continue

        for peer in peers:
            if _is_portable_dns_peer(peer):
                port_set = {(str(p.get("protocol") or "TCP").upper(), _as_port(p.get("port"))) for p in ports if isinstance(p, dict)}
                if port_set and port_set.issubset({("UDP", 53), ("TCP", 53)}):
                    has_kube_dns = True

        for peer in peers:
            ip_block = (peer or {}).get("ipBlock")
            if not isinstance(ip_block, dict):
                continue
            if str(ip_block.get("cidr") or "").strip() == "0.0.0.0/0":
                has_public_https = True
                norm_ports = [
                    (str(p.get("protocol") or "TCP").upper(), _as_port(p.get("port")))
                    for p in ports
                    if isinstance(p, dict)
                ]
                if norm_ports != [("TCP", 443)]:
                    add(f"{obj_label} public 0.0.0.0/0 egress must allow TCP 443 only, got {ports!r}")
                except_set = {str(c).strip() for c in (ip_block.get("except") or [])}
                missing_except = sorted(REQUIRED_PORTABLE_EXCEPT_CIDRS - except_set)
                if missing_except:
                    add(
                        f"{obj_label} 0.0.0.0/0 ipBlock missing required except CIDRs: "
                        f"{', '.join(missing_except)}"
                    )

    if not has_kube_dns:
        add(f"{obj_label} must restrict DNS egress (port 53) to kube-system k8s-app in [kube-dns, node-local-dns]")
    if not has_public_https:
        add(f"{obj_label} missing scoped 0.0.0.0/0 TCP 443 ipBlock egress rule")

    return violations


def check_translation_egress(docs):
    violations = []
    isolation = None
    policy = None
    for doc in docs or []:
        if not isinstance(doc, dict):
            continue
        meta = doc.get("metadata") or {}
        name = meta.get("name")
        namespace = meta.get("namespace")
        kind = doc.get("kind")
        if kind == "NetworkPolicy" and name == "project-pn-isolation" and namespace == "proj-pn":
            isolation = doc
        if kind == "NetworkPolicy" and name == TRANSLATION_POLICY_NAME and namespace == "proj-pn":
            policy = doc
        if kind == "CiliumNetworkPolicy" and namespace == "proj-pn":
            violations.append({
                "rule": 2,
                "object": f"proj-pn/CiliumNetworkPolicy/{name}",
                "detail": "CiliumNetworkPolicy is prohibited in proj-pn; use portable networking.k8s.io/v1 NetworkPolicy",
            })
    if isolation is None:
        return []

    obj = f"proj-pn/NetworkPolicy/{TRANSLATION_POLICY_NAME}"

    def add(detail):
        violations.append({"rule": 2, "object": obj, "detail": detail})

    for rule in (isolation.get("spec") or {}).get("egress") or []:
        text = yaml.dump(rule)
        if "to" not in rule or not rule.get("to") or "ipBlock" in text or "0.0.0.0/0" in text:
            add(WORLD_DETAIL)
        for entry in rule.get("ports") or []:
            if str(entry.get("port")) == "443":
                add(WORLD_DETAIL)

    if policy is None:
        add("proj-pn translation egress policy is missing")
        return violations

    spec = policy.get("spec") or {}
    if "ingress" in spec or spec.get("policyTypes") != ["Egress"]:
        add("pn-backend-translation-egress must declare policyTypes: ['Egress'] only (no ingress rules)")
    if len(spec.get("egress") or []) != 2:
        add("pn-backend-translation-egress must declare exactly 2 egress rules (kube-dns and TCP 443)")

    violations.extend(_validate_portable_https_egress(policy, "pn-backend", obj))
    return violations


def check_portable_dns_egress(docs):
    violations = []
    for doc in docs or []:
        if not isinstance(doc, dict) or doc.get("kind") != "NetworkPolicy":
            continue
        meta = doc.get("metadata") or {}
        ns = meta.get("namespace") or ""
        if ns == "flux-system":
            continue
        name = meta.get("name") or "<unnamed>"
        obj = f"{ns}/NetworkPolicy/{name}" if ns else f"NetworkPolicy/{name}"
        for rule in (doc.get("spec") or {}).get("egress") or []:
            if not isinstance(rule, dict):
                continue
            ports = rule.get("ports") or []
            if not any(isinstance(p, dict) and _as_port(p.get("port")) == 53 for p in ports):
                continue
            port_set = {
                (str(p.get("protocol") or "TCP").upper(), _as_port(p.get("port")))
                for p in ports
                if isinstance(p, dict)
            }
            peers = rule.get("to") or []
            if (
                not port_set.issubset({("UDP", 53), ("TCP", 53)})
                or not peers
                or not all(_is_portable_dns_peer(p) for p in peers)
            ):
                violations.append({
                    "rule": 2,
                    "object": obj,
                    "detail": f"{obj} must restrict port 53 DNS egress to kube-system k8s-app in [kube-dns, node-local-dns]",
                })
    return violations


def check_database_and_readiness_contract(projects_dict, platform_docs):
    violations = []
    for proj_id, docs in sorted(projects_dict.items()):
        slug = proj_id[len("proj-"):].replace("-", "_") if proj_id.startswith("proj-") else proj_id.replace("-", "_")
        expected_db = f"proj_{slug}"
        expected_user_prefix = f"project:{slug}:workload:"
        for doc in docs:
            pod_spec, _ = get_pod_spec_and_meta(doc)
            if not pod_spec:
                continue
            obj = f"{proj_id}/{doc.get('kind', '')}/{(doc.get('metadata') or {}).get('name', '')}"
            for c in pod_spec.get("containers") or []:
                c_obj = f"{obj}:{c.get('name', '')}"
                env_map = {}
                for env_entry in c.get("env") or []:
                    if isinstance(env_entry, dict) and env_entry.get("name"):
                        env_map[str(env_entry["name"]).strip()] = str(env_entry.get("value") or "").strip()

                db_keys = {"DATABASE_URL", "DB_HOST", "DB_NAME", "DB_USER", "DB_TOKEN"}
                if not (db_keys & set(env_map.keys())):
                    continue

                db_host = env_map.get("DB_HOST", "")
                if db_host and db_host != "vault-db-proxy.vault.svc":
                    violations.append({
                        "rule": 2,
                        "object": c_obj,
                        "detail": f"DB_HOST must route through vault-db-proxy.vault.svc, got {db_host!r}",
                    })

                db_name = env_map.get("DB_NAME", "")
                if db_name and db_name != expected_db:
                    violations.append({
                        "rule": 2,
                        "object": c_obj,
                        "detail": f"DB_NAME for namespace {proj_id} must be {expected_db!r}, got {db_name!r}",
                    })

                db_user = env_map.get("DB_USER", "")
                if db_user and not db_user.startswith(expected_user_prefix):
                    violations.append({
                        "rule": 2,
                        "object": c_obj,
                        "detail": f"DB_USER must start with {expected_user_prefix!r}, got {db_user!r}",
                    })

                db_url = env_map.get("DATABASE_URL", "")
                if db_url:
                    if "postgres-service" in db_url or "@vault-db-proxy.vault.svc:5432/" + expected_db not in db_url:
                        violations.append({
                            "rule": 2,
                            "object": c_obj,
                            "detail": (
                                f"DATABASE_URL must connect via @vault-db-proxy.vault.svc:5432/{expected_db} "
                                f"and never directly to postgres-service"
                            ),
                        })

                readiness = c.get("readinessProbe")
                liveness = c.get("livenessProbe")
                r_path = ((readiness or {}).get("httpGet") or {}).get("path")
                l_path = ((liveness or {}).get("httpGet") or {}).get("path")
                if r_path != "/readyz":
                    violations.append({
                        "rule": 2,
                        "object": c_obj,
                        "detail": (
                            f"database-backed project container must declare readinessProbe.httpGet.path: /readyz "
                            f"(got {r_path!r})"
                        ),
                    })
                if liveness is not None and l_path != "/healthz":
                    violations.append({
                        "rule": 2,
                        "object": c_obj,
                        "detail": (
                            f"database-backed project container must declare livenessProbe.httpGet.path: /healthz "
                            f"(got {l_path!r})"
                        ),
                    })

    for doc in platform_docs:
        if not isinstance(doc, dict) or doc.get("kind") != "Deployment":
            continue
        meta = doc.get("metadata") or {}
        if meta.get("name") != "vault-db-proxy":
            continue
        pod_spec, _ = get_pod_spec_and_meta(doc)
        if not pod_spec:
            continue
        for c in pod_spec.get("containers") or []:
            if c.get("name") != "db-proxy":
                continue
            r_path = ((c.get("readinessProbe") or {}).get("httpGet") or {}).get("path")
            l_path = ((c.get("livenessProbe") or {}).get("httpGet") or {}).get("path")
            if r_path != "/readyz" or l_path != "/healthz":
                violations.append({
                    "rule": 2,
                    "object": "vault/Deployment/vault-db-proxy:db-proxy",
                    "detail": (
                        f"vault-db-proxy must separate readinessProbe (/readyz) and livenessProbe (/healthz), "
                        f"got readiness={r_path!r} liveness={l_path!r}"
                    ),
                })

    return violations


def _image_pinned_by_digest(image):
    if not isinstance(image, str):
        return False
    _, sep, digest = image.partition("@sha256:")
    if not sep:
        return False
    if len(digest) != 64:
        return False
    return all(c in "0123456789abcdef" for c in digest.lower())


def check_placeholder_image_digests(docs):
    violations = []
    for doc in docs:
        pod_spec, _ = get_pod_spec_and_meta(doc)
        if not pod_spec:
            continue
        obj = f"{doc.get('metadata', {}).get('namespace', '')}/{doc.get('kind', '')}/{doc.get('metadata', {}).get('name', '')}"
        for c in pod_spec.get("containers", []) + pod_spec.get("initContainers", []):
            _, sep, digest = str(c.get("image") or "").partition("@sha256:")
            if sep and digest and set(digest) == {"0"}:
                violations.append({
                    "rule": 2,
                    "object": f"{obj}:{c.get('name')}",
                    "detail": f"image {c.get('image')!r} uses a placeholder digest; pin the published digest",
                })
    return violations


def check_notify_gateway_contract(platform_docs):
    violations = []

    def fail(obj, detail):
        violations.append({"rule": 2, "object": obj, "detail": detail})

    found_netpol = False
    deploy_seen = False

    for doc in platform_docs:
        if not isinstance(doc, dict):
            continue
        kind = doc.get("kind", "")
        meta = doc.get("metadata") or {}
        name = meta.get("name", "")
        ns = meta.get("namespace", "")

        if kind == "CiliumNetworkPolicy" and (ns == "vault" or "notify-proxy" in name):
            fail(
                f"vault/CiliumNetworkPolicy/{name}",
                "CiliumNetworkPolicy is prohibited in vault; use portable networking.k8s.io/v1 NetworkPolicy",
            )

        elif kind == "Service" and name == "notify-gateway":
            ports = (doc.get("spec") or {}).get("ports") or []
            port_nums = [_as_port(p.get("port")) for p in ports if isinstance(p, dict)]
            if port_nums != [8080]:
                fail(
                    "vault/Service/notify-gateway",
                    f"Service/notify-gateway must expose port 8080 only (never admin port 8081), got {port_nums}",
                )

        elif kind == "Deployment" and name == "vault-notify-proxy":
            deploy_seen = True
            pod_spec, _ = get_pod_spec_and_meta(doc)
            if not pod_spec:
                continue
            obj = "vault/Deployment/vault-notify-proxy"
            if str(pod_spec.get("serviceAccountName") or "").strip() != "vault-notify-proxy":
                fail(
                    obj,
                    "vault-notify-proxy must run as least-privilege serviceAccountName 'vault-notify-proxy', "
                    f"got {pod_spec.get('serviceAccountName')!r}",
                )
            for c in pod_spec.get("containers") or []:
                if c.get("name") != "notify-proxy":
                    continue
                c_obj = f"{obj}:notify-proxy"
                if not _image_pinned_by_digest(c.get("image")):
                    fail(c_obj, f"image must be pinned by digest (name@sha256:...), got {c.get('image')!r}")

                s_path = ((c.get("startupProbe") or {}).get("httpGet") or {}).get("path")
                r_path = ((c.get("readinessProbe") or {}).get("httpGet") or {}).get("path")
                l_path = ((c.get("livenessProbe") or {}).get("httpGet") or {}).get("path")
                if s_path != "/startupz" or r_path != "/readyz" or l_path != "/healthz":
                    fail(
                        c_obj,
                        "vault-notify-proxy must declare startupProbe (/startupz), readinessProbe (/readyz), "
                        f"and livenessProbe (/healthz), got startup={s_path!r} readiness={r_path!r} liveness={l_path!r}",
                    )

                env_map = {
                    str(e.get("name") or "").strip(): str(e.get("value") or "").strip()
                    for e in (c.get("env") or [])
                    if isinstance(e, dict) and e.get("name")
                }
                if env_map.get("ADMIN_ADDR") != "127.0.0.1:8081":
                    fail(c_obj, f"ADMIN_ADDR must be strictly 127.0.0.1:8081, got {env_map.get('ADMIN_ADDR')!r}")
                if env_map.get("OPENBAO_ROLE") != "vault-notify-proxy":
                    fail(c_obj, f"OPENBAO_ROLE must be least-privilege 'vault-notify-proxy', got {env_map.get('OPENBAO_ROLE')!r}")
                for ename in env_map:
                    if "WEBHOOK" in ename.upper() and "URL" in ename.upper():
                        fail(c_obj, f"the webhook URL must live in OpenBao, not in env ({ename})")

        elif kind == "NetworkPolicy" and name == "notify-proxy-policy":
            found_netpol = True
            ingress_rules = (doc.get("spec") or {}).get("ingress") or []
            if not ingress_rules:
                fail(
                    "vault/NetworkPolicy/notify-proxy-policy",
                    "NetworkPolicy/notify-proxy-policy must declare explicit ingress rules",
                )
            for rule in ingress_rules:
                peers = (rule or {}).get("from") or []
                if not peers:
                    fail(
                        "vault/NetworkPolicy/notify-proxy-policy",
                        "NetworkPolicy/notify-proxy-policy ingress rule must not allow unrestricted sources "
                        "(missing 'from')",
                    )
                for peer in peers:
                    ns_labels = ((peer or {}).get("namespaceSelector") or {}).get("matchLabels") or {}
                    pod_labels = ((peer or {}).get("podSelector") or {}).get("matchLabels") or {}
                    if not ns_labels or not pod_labels:
                        fail(
                            "vault/NetworkPolicy/notify-proxy-policy",
                            "NetworkPolicy/notify-proxy-policy ingress peers must specify both non-empty "
                            "namespaceSelector.matchLabels and podSelector.matchLabels",
                        )
            violations.extend(
                _validate_portable_https_egress(doc, "vault-notify-proxy", "vault/NetworkPolicy/notify-proxy-policy")
            )

    if deploy_seen and not found_netpol:
        fail("vault/NetworkPolicy/notify-proxy-policy", "missing NetworkPolicy/notify-proxy-policy in vault namespace")

    return violations


def check_ai_gateway_contract(projects_dict, platform_docs):
    violations = []

    for proj_id, docs in sorted(projects_dict.items()):
        for doc in docs:
            pod_spec, _ = get_pod_spec_and_meta(doc)
            if not pod_spec:
                continue
            obj = f"{proj_id}/{doc.get('kind', '')}/{(doc.get('metadata') or {}).get('name', '')}"
            for c in pod_spec.get("containers") or []:
                c_obj = f"{obj}:{c.get('name', '')}"
                for env_entry in c.get("env") or []:
                    if not isinstance(env_entry, dict):
                        continue
                    ename = str(env_entry.get("name") or "").strip()
                    eval_str = str(env_entry.get("value") or "").strip()
                    if "API_KEY" in ename:
                        violations.append({
                            "rule": 2,
                            "object": c_obj,
                            "detail": f"project container must not hold API_KEY env var ({ename})",
                        })
                    if ename == "ENRICH_PRIMARY_BASE_URL" and eval_str != "http://ai-gateway.vault.svc:8080/v1":
                        violations.append({
                            "rule": 2,
                            "object": c_obj,
                            "detail": f"ENRICH_PRIMARY_BASE_URL must route through http://ai-gateway.vault.svc:8080/v1, got {eval_str!r}",
                        })

    found_netpol = False
    for doc in platform_docs:
        if not isinstance(doc, dict):
            continue
        kind = doc.get("kind", "")
        meta = doc.get("metadata") or {}
        name = meta.get("name", "")
        ns = meta.get("namespace", "")
        if kind == "CiliumNetworkPolicy" and (ns == "vault" or "ai-proxy" in name or "openbao" in name):
            violations.append({
                "rule": 2,
                "object": f"vault/CiliumNetworkPolicy/{name}",
                "detail": "CiliumNetworkPolicy is prohibited in vault; use portable networking.k8s.io/v1 NetworkPolicy",
            })
        elif kind == "Service" and name == "ai-gateway":
            ports = (doc.get("spec") or {}).get("ports") or []
            port_nums = [_as_port(p.get("port")) for p in ports if isinstance(p, dict)]
            if port_nums != [8080]:
                violations.append({
                    "rule": 2,
                    "object": "vault/Service/ai-gateway",
                    "detail": f"Service/ai-gateway must expose port 8080 only (never admin port 8081), got {port_nums}",
                })
        elif kind == "Deployment" and name == "vault-ai-proxy":
            pod_spec, _ = get_pod_spec_and_meta(doc)
            if not pod_spec:
                continue
            sa_name = str(pod_spec.get("serviceAccountName") or "").strip()
            if sa_name != "vault-ai-proxy":
                violations.append({
                    "rule": 2,
                    "object": "vault/Deployment/vault-ai-proxy",
                    "detail": f"vault-ai-proxy must run as least-privilege serviceAccountName 'vault-ai-proxy', got {sa_name!r}",
                })
            for c in pod_spec.get("containers") or []:
                if c.get("name") != "ai-proxy":
                    continue
                s_path = ((c.get("startupProbe") or {}).get("httpGet") or {}).get("path")
                r_path = ((c.get("readinessProbe") or {}).get("httpGet") or {}).get("path")
                l_path = ((c.get("livenessProbe") or {}).get("httpGet") or {}).get("path")
                if s_path != "/startupz" or r_path != "/readyz" or l_path != "/healthz":
                    violations.append({
                        "rule": 2,
                        "object": "vault/Deployment/vault-ai-proxy:ai-proxy",
                        "detail": (
                            f"vault-ai-proxy must declare startupProbe (/startupz), readinessProbe (/readyz), "
                            f"and livenessProbe (/healthz), got startup={s_path!r} readiness={r_path!r} liveness={l_path!r}"
                        ),
                    })
                env_map = {
                    str(e.get("name") or "").strip(): str(e.get("value") or "").strip()
                    for e in (c.get("env") or [])
                    if isinstance(e, dict) and e.get("name")
                }
                if env_map.get("ADMIN_ADDR", "127.0.0.1:8081") != "127.0.0.1:8081":
                    violations.append({
                        "rule": 2,
                        "object": "vault/Deployment/vault-ai-proxy:ai-proxy",
                        "detail": f"ADMIN_ADDR must be strictly 127.0.0.1:8081, got {env_map.get('ADMIN_ADDR')!r}",
                    })
                if env_map.get("OPENBAO_ROLE") != "vault-ai-proxy":
                    violations.append({
                        "rule": 2,
                        "object": "vault/Deployment/vault-ai-proxy:ai-proxy",
                        "detail": f"OPENBAO_ROLE must be least-privilege 'vault-ai-proxy', got {env_map.get('OPENBAO_ROLE')!r}",
                    })
        elif kind == "NetworkPolicy" and name == "ai-proxy-policy":
            found_netpol = True
            ingress_rules = (doc.get("spec") or {}).get("ingress") or []
            if not ingress_rules:
                violations.append({
                    "rule": 2,
                    "object": "vault/NetworkPolicy/ai-proxy-policy",
                    "detail": "NetworkPolicy/ai-proxy-policy must declare explicit ingress rules",
                })
            for rule in ingress_rules:
                peers = (rule or {}).get("from") or []
                if not peers:
                    violations.append({
                        "rule": 2,
                        "object": "vault/NetworkPolicy/ai-proxy-policy",
                        "detail": "NetworkPolicy/ai-proxy-policy ingress rule must not allow unrestricted sources (missing 'from')",
                    })
                for peer in peers:
                    ns_labels = ((peer or {}).get("namespaceSelector") or {}).get("matchLabels") or {}
                    pod_labels = ((peer or {}).get("podSelector") or {}).get("matchLabels") or {}
                    if not ns_labels or not pod_labels:
                        violations.append({
                            "rule": 2,
                            "object": "vault/NetworkPolicy/ai-proxy-policy",
                            "detail": "NetworkPolicy/ai-proxy-policy ingress peers must specify both non-empty namespaceSelector.matchLabels and podSelector.matchLabels",
                        })
            violations.extend(
                _validate_portable_https_egress(doc, "vault-ai-proxy", "vault/NetworkPolicy/ai-proxy-policy")
            )
        elif kind == "NetworkPolicy" and name == "openbao-ingress-policy":
            for rule in (doc.get("spec") or {}).get("egress") or []:
                for peer in (rule or {}).get("to") or []:
                    ip_block = (peer or {}).get("ipBlock") or {}
                    if str(ip_block.get("cidr") or "").strip() == "0.0.0.0/0":
                        violations.append({
                            "rule": 2,
                            "object": "vault/NetworkPolicy/openbao-ingress-policy",
                            "detail": "openbao-ingress-policy must never allow 0.0.0.0/0 internet egress",
                        })

    if any(isinstance(d, dict) and d.get("kind") == "Deployment" and (d.get("metadata") or {}).get("name") == "vault-ai-proxy" for d in platform_docs):
        if not found_netpol:
            violations.append({
                "rule": 2,
                "object": "vault/NetworkPolicy/ai-proxy-policy",
                "detail": "missing NetworkPolicy/ai-proxy-policy in vault namespace",
            })

    for doc in platform_docs:
        if not isinstance(doc, dict):
            continue
        meta = doc.get("metadata") or {}
        if meta.get("namespace") != "observability":
            continue
        pod_spec, _ = get_pod_spec_and_meta(doc)
        if not pod_spec:
            continue
        kind = doc.get("kind", "")
        name = meta.get("name", "")
        obj = f"observability/{kind}/{name}"
        host_vol_paths = {}
        for vol in pod_spec.get("volumes") or []:
            if not isinstance(vol, dict) or "hostPath" not in vol:
                continue
            hp = vol.get("hostPath") or {}
            hp_path = str(hp.get("path") or "").strip()
            hp_type = str(hp.get("type") or "").strip()
            host_vol_paths[vol.get("name")] = hp_path
            if kind != "DaemonSet" or name != "fluent-bit" or hp_path not in ("/var/log/pods", "/var/lib/fluent-bit-state"):
                violations.append({
                    "rule": 2,
                    "object": obj,
                    "detail": (
                        "observability workload may only mount hostPath '/var/log/pods' (readOnly: true) "
                        f"or '/var/lib/fluent-bit-state' (DirectoryOrCreate) on DaemonSet/fluent-bit, got {hp_path!r}"
                    ),
                })
            elif hp_path == "/var/lib/fluent-bit-state" and hp_type != "DirectoryOrCreate":
                violations.append({
                    "rule": 2,
                    "object": obj,
                    "detail": f"/var/lib/fluent-bit-state hostPath on DaemonSet/fluent-bit must set type: DirectoryOrCreate, got {hp_type!r}",
                })
        for c in (pod_spec.get("containers") or []) + (pod_spec.get("initContainers") or []):
            if not isinstance(c, dict):
                continue
            sc = c.get("securityContext") or {}
            if sc.get("privileged") is True:
                violations.append({
                    "rule": 2,
                    "object": f"{obj}:{c.get('name', '')}",
                    "detail": "observability container must not set privileged: true",
                })
            for vm in c.get("volumeMounts") or []:
                if not isinstance(vm, dict):
                    continue
                if vm.get("mountPath") == "/var/log/pods" and vm.get("readOnly") is not True:
                    violations.append({
                        "rule": 2,
                        "object": f"{obj}:{c.get('name', '')}",
                        "detail": "/var/log/pods volumeMount in observability must set readOnly: true",
                    })
                if host_vol_paths.get(vm.get("name")) == "/var/lib/fluent-bit-state":
                    if vm.get("readOnly") is True or vm.get("mountPath") != "/state":
                        violations.append({
                            "rule": 2,
                            "object": f"{obj}:{c.get('name', '')}",
                            "detail": "/var/lib/fluent-bit-state volumeMount on fluent-bit must mount read-write at /state",
                        })

    return violations



def check_host_rights(platform_docs):
    violations = []

    def fail(obj, detail):
        violations.append({"rule": 2, "object": obj, "detail": detail})

    for doc in platform_docs:
        if not isinstance(doc, dict):
            continue
        pod_spec, _ = get_pod_spec_and_meta(doc)
        if not pod_spec:
            continue
        meta = doc.get("metadata") or {}
        ns = meta.get("namespace", "")
        kind = doc.get("kind", "")
        name = meta.get("name", "")
        obj = f"{ns}/{kind}/{name}"
        if ns == "kube-system":
            continue
        if pod_spec.get("hostNetwork") and (ns, kind, name) not in HOST_NETWORK_WORKLOADS:
            fail(obj, "hostNetwork is admitted only on oci-link/DaemonSet/wg-slot-agent and the observability S1 fallback (DaemonSet/fluent-bit, Deployment/ops-relay)")
        if ns != "oci-link":
            continue
        rights = OCI_LINK_HOST_RIGHTS.get((kind, name), NO_HOST_RIGHTS)
        if pod_spec.get("hostPID") or pod_spec.get("hostIPC"):
            fail(obj, "hostPID/hostIPC prohibited in oci-link")
        host_vols = {}
        for vol in pod_spec.get("volumes") or []:
            if isinstance(vol, dict) and "hostPath" in vol:
                path = str((vol.get("hostPath") or {}).get("path") or "").strip()
                host_vols[vol.get("name")] = path
                if path not in rights["read_only_host_paths"]:
                    fail(obj, f"hostPath {path!r} is not admitted in oci-link")
        for c in (pod_spec.get("containers") or []) + (pod_spec.get("initContainers") or []):
            if not isinstance(c, dict):
                continue
            c_obj = f"{obj}:{c.get('name', '')}"
            sc = c.get("securityContext") or {}
            if sc.get("privileged") is True:
                fail(c_obj, "privileged: true prohibited in oci-link")
            added = set((sc.get("capabilities") or {}).get("add") or [])
            extra = sorted(added - rights["capabilities"])
            if extra:
                fail(c_obj, f"capability {', '.join(extra)} is not admitted in oci-link")
            for vm in c.get("volumeMounts") or []:
                if isinstance(vm, dict) and vm.get("name") in host_vols and vm.get("readOnly") is not True:
                    fail(c_obj, f"hostPath mount {vm.get('mountPath')!r} in oci-link must set readOnly: true")
    return violations


def check_edge_tls(project_docs, platform_docs):
    violations = []
    kept = "; last accepted door is not replaced"

    all_docs = platform_docs + project_docs

    platform_certs = []
    for doc in platform_docs:
        if not isinstance(doc, dict):
            continue
        if doc.get("kind") == "Certificate":
            c_ns = doc.get("metadata", {}).get("namespace", "")
            if not c_ns:
                c_ns = doc.get("metadata", {}).get("labels", {}).get("kustomize.toolkit.fluxcd.io/namespace", "")
            if c_ns == "platform":
                platform_certs.append(doc)

    default_stores = []
    all_stores = []
    for doc in all_docs:
        if not isinstance(doc, dict):
            continue
        if doc.get("kind") == "TLSStore":
            all_stores.append(doc)
            s_name = (doc.get("metadata") or {}).get("name")
            if s_name == "default":
                default_stores.append(doc)

    default_store = None
    for s in default_stores:
        s_ns = s.get("metadata", {}).get("namespace", "")
        if not s_ns:
            s_ns = s.get("metadata", {}).get("labels", {}).get("kustomize.toolkit.fluxcd.io/namespace", "")
        if s_ns == "platform":
            default_store = s
            break

    covered_hosts = set()
    if default_store:
        store_spec = default_store.get("spec") or {}
        listed_secrets = {
            c.get("secretName")
            for c in (store_spec.get("certificates") or [])
            if isinstance(c, dict) and c.get("secretName")
        }
        for c in platform_certs:
            c_secret = (c.get("spec") or {}).get("secretName")
            if c_secret in listed_secrets:
                for dns in (c.get("spec") or {}).get("dnsNames") or []:
                    covered_hosts.add(str(dns).strip().lower())

    tls_kinds = {"Certificate", "CertificateRequest", "Issuer", "Order", "Challenge", "TLSStore", "TLSOption"}
    for doc in project_docs:
        if not isinstance(doc, dict):
            continue
        kind = doc.get("kind", "")
        ns = doc.get("metadata", {}).get("namespace", "")
        if not ns:
            ns = doc.get("metadata", {}).get("labels", {}).get("kustomize.toolkit.fluxcd.io/namespace", "")
        name = (doc.get("metadata") or {}).get("name", "")
        obj = f"{ns}/{kind}/{name}"
        if kind in tls_kinds:
            violations.append({
                "rule": 2,
                "object": obj,
                "detail": f"TLS objects are platform-owned; {kind} is not allowed in project namespace {ns}" + kept,
            })
        elif kind == "Secret" and (doc.get("type") == "kubernetes.io/tls" or (doc.get("spec") or {}).get("type") == "kubernetes.io/tls"):
            violations.append({
                "rule": 2,
                "object": obj,
                "detail": f"TLS objects are platform-owned; Secret is not allowed in project namespace {ns}" + kept,
            })

    for doc in project_docs:
        if not isinstance(doc, dict):
            continue
        if doc.get("kind") != "IngressRoute":
            continue
        ns = doc.get("metadata", {}).get("namespace", "")
        if not ns:
            ns = doc.get("metadata", {}).get("labels", {}).get("kustomize.toolkit.fluxcd.io/namespace", "")
        name = (doc.get("metadata") or {}).get("name", "")
        obj = f"{ns}/IngressRoute/{name}"
        spec = doc.get("spec") or {}

        tls_field = spec.get("tls")
        if "tls" not in spec or not isinstance(tls_field, dict) or len(tls_field) > 0:
            violations.append({
                "rule": 2,
                "object": obj,
                "detail": "route must declare tls: {} and let the platform select the certificate" + kept,
            })

        entry_points = spec.get("entryPoints")
        if entry_points != ["websecure"]:
            violations.append({
                "rule": 2,
                "object": obj,
                "detail": "project route entry point must be websecure only" + kept,
            })

        routes = spec.get("routes") or []
        if not routes:
            violations.append({
                "rule": 2,
                "object": obj,
                "detail": "route match must name its hostname with Host()" + kept,
            })
        for route in routes:
            match_expr = route.get("match", "")
            has_forbidden = any(token in match_expr for token in ("HostRegexp", "HostSNI", "HostHeader"))
            host_groups = re.findall(r"Host\(([^)]*)\)", match_expr)
            extracted_hosts = []
            for grp in host_groups:
                for h in re.findall(r"`([^`]+)`", grp):
                    h_clean = h.strip()
                    if h_clean:
                        extracted_hosts.append(h_clean)

            if has_forbidden or not extracted_hosts:
                violations.append({
                    "rule": 2,
                    "object": obj,
                    "detail": "route match must name its hostname with Host()" + kept,
                })
            else:
                for h in extracted_hosts:
                    if h.lower() not in covered_hosts:
                        violations.append({
                            "rule": 2,
                            "object": obj,
                            "detail": f"hostname {h} has no platform certificate; add it to deploy/platform/tls first" + kept,
                        })

    for doc in platform_docs:
        if not isinstance(doc, dict) or doc.get("kind") != "IngressRoute":
            continue
        meta = doc.get("metadata") or {}
        ns = meta.get("namespace", "")
        if not ns:
            ns = (meta.get("labels") or {}).get("kustomize.toolkit.fluxcd.io/namespace", "")
        if ns != "platform":
            continue
        name = meta.get("name", "")
        spec = doc.get("spec") or {}
        if name == "http-to-https" and spec.get("entryPoints") == ["web"]:
            continue
        obj = f"platform/IngressRoute/{name}"
        tls_field = spec.get("tls")
        if "tls" not in spec or not isinstance(tls_field, dict) or len(tls_field) > 0:
            violations.append({
                "rule": 2,
                "object": obj,
                "detail": "route must declare tls: {} and let the platform select the certificate",
            })
        if spec.get("entryPoints") != ["websecure"]:
            violations.append({
                "rule": 2,
                "object": obj,
                "detail": "platform route entry point must be websecure only",
            })
        routes = spec.get("routes") or []
        if not routes:
            violations.append({
                "rule": 2,
                "object": obj,
                "detail": "route match must name its hostname with Host()",
            })
        for route in routes:
            match_expr = (route or {}).get("match", "")
            has_forbidden = any(token in match_expr for token in ("HostRegexp", "HostSNI", "HostHeader"))
            host_groups = re.findall(r"Host\(([^)]*)\)", match_expr)
            extracted_hosts = []
            for grp in host_groups:
                for h in re.findall(r"`([^`]+)`", grp):
                    h_clean = h.strip()
                    if h_clean:
                        extracted_hosts.append(h_clean)
            if has_forbidden or not extracted_hosts:
                violations.append({
                    "rule": 2,
                    "object": obj,
                    "detail": "route match must name its hostname with Host()",
                })
            else:
                for h in extracted_hosts:
                    if h.lower() not in covered_hosts:
                        violations.append({
                            "rule": 2,
                            "object": obj,
                            "detail": f"hostname {h} has no platform certificate; add it to deploy/platform/tls first",
                        })

    for s in all_stores:
        s_ns = s.get("metadata", {}).get("namespace", "")
        if not s_ns:
            s_ns = s.get("metadata", {}).get("labels", {}).get("kustomize.toolkit.fluxcd.io/namespace", "")
        s_name = (s.get("metadata") or {}).get("name", "")
        if s_ns != "platform":
            violations.append({
                "rule": 2,
                "object": f"{s_ns}/TLSStore/{s_name}",
                "detail": f"certificate inventory: TLSStore outside platform namespace ({s_ns})",
            })

    if len(default_stores) > 1:
        violations.append({
            "rule": 2,
            "object": "platform/TLSStore/default",
            "detail": "certificate inventory: more than one TLSStore named default",
        })

    if default_store:
        store_spec = default_store.get("spec") or {}
        if store_spec.get("defaultCertificate") is not None or store_spec.get("defaultGeneratedCert") is not None:
            violations.append({
                "rule": 2,
                "object": "platform/TLSStore/default",
                "detail": "certificate inventory: defaultCertificate and defaultGeneratedCert must be unset",
            })

        platform_cert_secrets = {
            (c.get("spec") or {}).get("secretName")
            for c in platform_certs
            if (c.get("spec") or {}).get("secretName")
        }
        for cert_entry in store_spec.get("certificates") or []:
            s_name = cert_entry.get("secretName") if isinstance(cert_entry, dict) else None
            if s_name and s_name not in platform_cert_secrets:
                violations.append({
                    "rule": 2,
                    "object": "platform/TLSStore/default",
                    "detail": f"certificate inventory: listed secretName '{s_name}' has no matching Certificate in platform",
                })

    host_to_certs = {}
    for c in platform_certs:
        c_name = (c.get("metadata") or {}).get("name", "")
        for dns in (c.get("spec") or {}).get("dnsNames") or []:
            dns_clean = str(dns).strip().lower()
            host_to_certs.setdefault(dns_clean, []).append(c_name)
    for host, c_names in host_to_certs.items():
        if len(c_names) > 1:
            violations.append({
                "rule": 2,
                "object": f"platform/Certificate/{c_names[0]}",
                "detail": f"certificate inventory: hostname '{host}' appears in multiple certificates: {', '.join(c_names)}",
            })

    for doc in all_docs:
        if not isinstance(doc, dict):
            continue
        if doc.get("kind") == "Certificate":
            c_ns = doc.get("metadata", {}).get("namespace", "")
            if not c_ns:
                c_ns = doc.get("metadata", {}).get("labels", {}).get("kustomize.toolkit.fluxcd.io/namespace", "")
            c_name = (doc.get("metadata") or {}).get("name", "")
            is_ca = (doc.get("spec") or {}).get("isCA") is True
            spec = doc.get("spec") or {}
            allowed_client_certs = {**KAFKA_CLIENT_CERTIFICATES, **OCI_TELEMETRY_CLIENT_CERTIFICATES}
            is_allowed_mtls_client = (
                (c_ns, c_name) in allowed_client_certs
                and (spec.get("issuerRef") or {}).get("name") == "kafka-mtls-ca"
                and (spec.get("issuerRef") or {}).get("kind") == "ClusterIssuer"
                and not spec.get("dnsNames")
                and spec.get("commonName") == c_name
                and spec.get("isCA") is not True
                and spec.get("secretName") == allowed_client_certs[(c_ns, c_name)]
                and set(spec.get("usages") or []) <= KAFKA_CLIENT_USAGES
            )
            if c_ns and c_ns != "platform" and c_ns in PLATFORM_NAMESPACES and not (c_ns == "cert-manager" and is_ca) and not is_allowed_mtls_client:
                violations.append({
                    "rule": 2,
                    "object": f"{c_ns}/Certificate/{c_name}",
                    "detail": f"certificate inventory: Certificate '{c_name}' outside platform namespace ({c_ns})",
                })

    return violations


STATUS_PAGE_ROUTE_MATCH_RE = re.compile(
    r"^Host\(`([^`]+)`\)\s*&&\s*(?:Path\(`(/|/api/status)`\)|\(\s*Path\(`(/|/api/status)`\)\s*\|\|\s*Path\(`(/|/api/status)`\)\s*\))$"
)
RFC1918_NETWORKS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)
LINK_LOCAL_NETWORK = ipaddress.ip_network("169.254.0.0/16")
CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")


def _doc_ns(doc):
    meta = doc.get("metadata") or {}
    ns = meta.get("namespace", "")
    if not ns:
        ns = (meta.get("labels") or {}).get("kustomize.toolkit.fluxcd.io/namespace", "")
    return ns


def _netpol_selector_matches_labels(pod_selector, pod_labels):
    if pod_selector is None or not isinstance(pod_selector, dict) or not pod_selector:
        return True
    for k, v in (pod_selector.get("matchLabels") or {}).items():
        if pod_labels.get(k) != v:
            return False
    for expr in pod_selector.get("matchExpressions") or []:
        if not isinstance(expr, dict):
            return True
        key = expr.get("key")
        op = expr.get("operator")
        values = set(expr.get("values") or [])
        if op == "In":
            if pod_labels.get(key) not in values:
                return False
        elif op == "NotIn":
            if pod_labels.get(key) in values:
                return False
        elif op == "Exists":
            if key not in pod_labels:
                return False
        elif op == "DoesNotExist":
            if key in pod_labels:
                return False
        else:
            return True
    return True


STATUS_PAGE_FORBIDDEN_GROUPS = (
    "system:authenticated",
    "system:serviceaccounts",
    "system:serviceaccounts:platform",
)


def _status_page_group_subjects(doc):
    matched = []
    for subj in doc.get("subjects") or []:
        if (
            isinstance(subj, dict)
            and subj.get("kind") == "Group"
            and subj.get("name") in STATUS_PAGE_FORBIDDEN_GROUPS
            and (subj.get("apiGroup") or "rbac.authorization.k8s.io") == "rbac.authorization.k8s.io"
        ):
            matched.append(subj["name"])
    return matched


def _references_status_page_sa(doc):
    if _status_page_group_subjects(doc):
        return True
    for subj in doc.get("subjects") or []:
        if (
            isinstance(subj, dict)
            and subj.get("kind") == "ServiceAccount"
            and subj.get("name") == "status-page"
            and (subj.get("namespace") or "") == "platform"
        ):
            return True
    return False


def check_status_page_contract(candidate_docs):
    violations = []

    def fail(obj, detail):
        violations.append({"rule": 2, "object": obj, "detail": detail})

    roles = {}
    role_bindings = []
    cluster_role_bindings = []
    platform_objects = {
        "ServiceAccount/status-page": None,
        "ConfigMap/status-page-config": None,
        "PersistentVolumeClaim/status-page-data": None,
        "Deployment/status-page": None,
        "Service/status-page": None,
        "NetworkPolicy/status-page-policy": None,
        "IngressRoute/status-page": None,
    }
    platform_netpols = []
    platform_cilium_netpols = []

    for doc in candidate_docs or []:
        if not isinstance(doc, dict):
            continue
        kind = doc.get("kind", "")
        meta = doc.get("metadata") or {}
        name = meta.get("name", "")
        ns = _doc_ns(doc)
        if kind == "Role":
            roles[(ns, name)] = doc
        elif kind == "RoleBinding":
            role_bindings.append(doc)
        elif kind == "ClusterRoleBinding":
            cluster_role_bindings.append(doc)
        if ns == "platform":
            key = f"{kind}/{name}"
            if key in platform_objects:
                platform_objects[key] = doc
            if kind == "NetworkPolicy":
                platform_netpols.append(doc)
            elif kind == "CiliumNetworkPolicy":
                platform_cilium_netpols.append(doc)

    for crb in cluster_role_bindings:
        if _references_status_page_sa(crb):
            name = (crb.get("metadata") or {}).get("name", "")
            fail(
                f"ClusterRoleBinding/{name}",
                "ClusterRoleBinding referencing platform/status-page or serviceaccount Group is forbidden; use namespace-scoped RoleBinding in proj-*",
            )

    valid_rb_namespaces = set()
    for rb in role_bindings:
        if not _references_status_page_sa(rb):
            continue
        rb_ns = _doc_ns(rb)
        rb_name = (rb.get("metadata") or {}).get("name", "")
        rb_obj = f"{rb_ns}/RoleBinding/{rb_name}"
        before = len(violations)
        group_subjects = _status_page_group_subjects(rb)
        if group_subjects:
            fail(
                rb_obj,
                f"status-page RoleBinding must bind ServiceAccount platform/status-page directly, not Group {group_subjects!r}",
            )
        if not rb_ns.startswith("proj-"):
            fail(rb_obj, f"status-page RoleBinding must reside in a proj-* namespace, got {rb_ns!r}")
        role_ref = rb.get("roleRef") or {}
        if role_ref.get("kind") != "Role" or role_ref.get("apiGroup") != "rbac.authorization.k8s.io":
            fail(rb_obj, "status-page RoleBinding must reference a same-namespace Role in rbac.authorization.k8s.io")
        else:
            role_name = role_ref.get("name", "")
            role_doc = roles.get((rb_ns, role_name))
            if role_doc is None:
                fail(rb_obj, f"status-page RoleBinding references missing Role {rb_ns}/{role_name}")
            else:
                rules = role_doc.get("rules") or []
                role_obj = f"{rb_ns}/Role/{role_name}"
                if not rules:
                    fail(role_obj, "status-page Role must declare exactly pod get/list rules")
                for rule in rules:
                    if not isinstance(rule, dict):
                        fail(role_obj, "status-page Role contains invalid rule")
                        continue
                    verbs = rule.get("verbs") or []
                    if (
                        rule.get("apiGroups") != [""]
                        or rule.get("resources") != ["pods"]
                        or not verbs
                        or not set(verbs).issubset({"get", "list"})
                        or rule.get("nonResourceURLs")
                    ):
                        fail(
                            role_obj,
                            "status-page Role may grant only apiGroups=[''], resources=['pods'], non-empty verbs subset of {'get', 'list'}",
                        )
        if len(violations) == before:
            valid_rb_namespaces.add(rb_ns)

    if not any(doc is not None for doc in platform_objects.values()):
        return violations

    for key, doc in platform_objects.items():
        if doc is None:
            fail(f"platform/{key}", f"missing required status-page runtime object platform/{key}")

    for cnp in platform_cilium_netpols:
        cnp_name = (cnp.get("metadata") or {}).get("name", "")
        fail(
            f"platform/CiliumNetworkPolicy/{cnp_name}",
            "CiliumNetworkPolicy is prohibited in platform; use portable networking.k8s.io/v1 NetworkPolicy",
        )

    dep = platform_objects["Deployment/status-page"]
    pod_labels = {"app.kubernetes.io/name": "status-page", "app.kubernetes.io/part-of": "platform"}
    if dep is not None:
        _, template_meta = get_pod_spec_and_meta(dep)
        if isinstance(template_meta, dict) and isinstance(template_meta.get("labels"), dict):
            pod_labels = template_meta["labels"]

    for np_doc in platform_netpols:
        np_name = (np_doc.get("metadata") or {}).get("name", "")
        if np_name == "status-page-policy":
            continue
        np_selector = (np_doc.get("spec") or {}).get("podSelector")
        if _netpol_selector_matches_labels(np_selector, pod_labels):
            fail(
                f"platform/NetworkPolicy/{np_name}",
                f"additive NetworkPolicy {np_name} in platform matches status-page pods and is prohibited",
            )

    sa = platform_objects["ServiceAccount/status-page"]
    if sa is not None and sa.get("automountServiceAccountToken") is not False:
        fail("platform/ServiceAccount/status-page", "ServiceAccount/status-page must set automountServiceAccountToken: false")

    ir = platform_objects["IngressRoute/status-page"]
    matched_hosts = []
    if ir is not None:
        ir_obj = "platform/IngressRoute/status-page"
        routes = (ir.get("spec") or {}).get("routes") or []
        if not routes:
            fail(ir_obj, "IngressRoute/status-page must declare non-empty routes")
        covered_paths = set()
        for route in routes:
            if not isinstance(route, dict):
                fail(ir_obj, "IngressRoute/status-page contains invalid route entry")
                continue
            mw_names = _middleware_names(route)
            if "strip-forged-headers" not in mw_names:
                fail(ir_obj, "IngressRoute/status-page must attach strip-forged-headers middleware")
            if "forward-auth" in mw_names:
                fail(ir_obj, "IngressRoute/status-page must not attach forward-auth middleware")
            svcs = route.get("services") or []
            if not svcs:
                fail(ir_obj, "IngressRoute/status-page route must target status-page:8080")
            for svc_ref in svcs:
                if (
                    not isinstance(svc_ref, dict)
                    or svc_ref.get("name") != "status-page"
                    or _as_port(svc_ref.get("port")) != 8080
                    or svc_ref.get("namespace") not in (None, "", "platform")
                    or svc_ref.get("kind", "Service") != "Service"
                ):
                    fail(ir_obj, "IngressRoute/status-page must route strictly to platform Service status-page port 8080")
            match_expr = str(route.get("match") or "").strip()
            if any(tok in match_expr for tok in ("PathPrefix", "PathRegexp", "/healthz", "/readyz")):
                fail(ir_obj, f"IngressRoute/status-page match exposes forbidden path or matcher: {match_expr!r}")
            m = STATUS_PAGE_ROUTE_MATCH_RE.match(match_expr)
            if not m:
                fail(ir_obj, f"IngressRoute/status-page match must allow only Host() with Path('/') and Path('/api/status'), got {match_expr!r}")
            else:
                matched_hosts.append(m.group(1))
                for p_grp in (m.group(2), m.group(3), m.group(4)):
                    if p_grp:
                        covered_paths.add(p_grp)
        if covered_paths != {"/", "/api/status"}:
            fail(ir_obj, f"IngressRoute/status-page must expose exactly '/' and '/api/status', got {sorted(covered_paths)}")

    ingress_uses_nacfson = any(h.lower().endswith(".nacfson.cloud") for h in matched_hosts)

    cm = platform_objects["ConfigMap/status-page-config"]
    configured_namespaces = set()
    if cm is not None:
        cm_obj = "platform/ConfigMap/status-page-config"
        raw_json = (cm.get("data") or {}).get("projects.json")
        if not isinstance(raw_json, str) or not raw_json.strip():
            fail(cm_obj, "ConfigMap/status-page-config must define non-empty data.projects.json")
        else:
            try:
                projects = json.loads(raw_json)
            except Exception:
                projects = None
                fail(cm_obj, "ConfigMap/status-page-config data.projects.json is not valid JSON")
            if projects is not None:
                if not isinstance(projects, list) or not projects:
                    fail(cm_obj, "ConfigMap/status-page-config data.projects.json must be a non-empty JSON array")
                else:
                    seen_ids = set()
                    for entry in projects:
                        if not isinstance(entry, dict):
                            fail(cm_obj, "projects.json entries must be JSON objects")
                            continue
                        pid = entry.get("id")
                        pname = entry.get("name")
                        pns = entry.get("namespace")
                        purl = entry.get("url")
                        pworkloads = entry.get("workloads")
                        if not isinstance(pid, str) or not pid.strip():
                            fail(cm_obj, "projects.json entry missing non-empty string id")
                        elif pid in seen_ids:
                            fail(cm_obj, f"projects.json contains duplicate id {pid!r}")
                        else:
                            seen_ids.add(pid)
                        if not isinstance(pname, str) or not pname.strip():
                            fail(cm_obj, f"projects.json entry {pid!r} missing non-empty string name")
                        if not isinstance(pns, str) or not pns.startswith("proj-"):
                            fail(cm_obj, f"projects.json entry {pid!r} namespace must start with 'proj-', got {pns!r}")
                        else:
                            configured_namespaces.add(pns)
                        if not isinstance(purl, str) or not purl.startswith("https://"):
                            fail(cm_obj, f"projects.json entry {pid!r} url must use https://, got {purl!r}")
                        else:
                            parsed = urlparse(purl)
                            host = (parsed.hostname or "").lower()
                            if not host:
                                fail(cm_obj, f"projects.json entry {pid!r} url missing host: {purl!r}")
                            elif ingress_uses_nacfson and (host == "example.com" or host.endswith(".example.com")):
                                fail(cm_obj, f"projects.json entry {pid!r} url must not use example.com when IngressRoute serves *.nacfson.cloud")
                        if not isinstance(pworkloads, list) or not pworkloads or not all(isinstance(w, str) and w.strip() for w in pworkloads):
                            fail(cm_obj, f"projects.json entry {pid!r} workloads must be a non-empty list of strings")

    for req_ns in sorted(configured_namespaces):
        if req_ns not in valid_rb_namespaces:
            fail(
                f"{req_ns}/RoleBinding/status-page-pod-reader",
                f"missing valid status-page pod-reader Role and RoleBinding in configured namespace {req_ns}",
            )

    pvc = platform_objects["PersistentVolumeClaim/status-page-data"]
    if pvc is not None:
        ann = (pvc.get("metadata") or {}).get("annotations") or {}
        if ann.get("kustomize.toolkit.fluxcd.io/prune") != "disabled":
            fail("platform/PersistentVolumeClaim/status-page-data", "PVC/status-page-data must set kustomize.toolkit.fluxcd.io/prune: disabled")

    if dep is not None:
        dep_obj = "platform/Deployment/status-page"
        spec = dep.get("spec") or {}
        if spec.get("replicas") != 1:
            fail(dep_obj, f"Deployment/status-page replicas must be 1, got {spec.get('replicas')!r}")
        if (spec.get("strategy") or {}).get("type") != "Recreate":
            fail(dep_obj, "Deployment/status-page strategy.type must be Recreate")
        pod_spec, template_meta = get_pod_spec_and_meta(dep)
        if not pod_spec:
            fail(dep_obj, "Deployment/status-page missing pod template spec")
        else:
            tmpl_labels = template_meta.get("labels") if isinstance(template_meta, dict) else None
            if not isinstance(tmpl_labels, dict) or tmpl_labels.get("app.kubernetes.io/name") != "status-page":
                fail(dep_obj, "Deployment/status-page pod template labels must include app.kubernetes.io/name: status-page to bind status-page-policy")
            sel_labels = (spec.get("selector") or {}).get("matchLabels")
            if (
                not isinstance(sel_labels, dict)
                or sel_labels.get("app.kubernetes.io/name") != "status-page"
                or (isinstance(tmpl_labels, dict) and any(tmpl_labels.get(k) != v for k, v in sel_labels.items()))
            ):
                fail(dep_obj, "Deployment/status-page spec.selector.matchLabels must select app.kubernetes.io/name: status-page and match pod template labels")
            if pod_spec.get("serviceAccountName") != "status-page":
                fail(dep_obj, f"Deployment/status-page serviceAccountName must be 'status-page', got {pod_spec.get('serviceAccountName')!r}")
            for tol in pod_spec.get("tolerations") or []:
                if isinstance(tol, dict) and tol.get("key") in ("cloud.google.com/gke-spot", "cloud.google.com/gke-provisioning", None, ""):
                    fail(dep_obj, "Deployment/status-page must not tolerate spot node taints")
            if pod_spec.get("initContainers"):
                fail(dep_obj, "Deployment/status-page must not declare initContainers")
            containers = pod_spec.get("containers") or []
            if len(containers) != 1:
                fail(dep_obj, f"Deployment/status-page must declare exactly 1 container, got {len(containers)}")
            else:
                c = containers[0]
                c_obj = f"{dep_obj}:{c.get('name', '')}"
                img = str(c.get("image") or "").strip()
                _, sep, digest = img.partition("@sha256:")
                if not _image_pinned_by_digest(img) or not PROJECT_IMAGE_DIGEST_RE.match(img) or (sep and set(digest) == {"0"}):
                    fail(c_obj, f"status-page image {img!r} must pin a non-placeholder @sha256 digest from ghcr.io/nacfson or nacfson-public GAR")
                res = c.get("resources") or {}
                req = res.get("requests") or {}
                lim = res.get("limits") or {}
                cpu_req = parse_cpu(req.get("cpu"))
                cpu_lim = parse_cpu(lim.get("cpu"))
                mem_req = parse_memory_mib(req.get("memory"))
                mem_lim = parse_memory_mib(lim.get("memory"))
                if cpu_req is None or cpu_lim is None or cpu_req <= 0 or cpu_req != cpu_lim or cpu_lim > 10:
                    fail(c_obj, f"status-page CPU must use Guaranteed QoS <= 10m, got req={req.get('cpu')!r} lim={lim.get('cpu')!r}")
                if mem_req is None or mem_lim is None or mem_req <= 0 or mem_req != mem_lim or mem_lim > 64:
                    fail(c_obj, f"status-page memory must use Guaranteed QoS <= 64Mi, got req={req.get('memory')!r} lim={lim.get('memory')!r}")
                pod_sc = pod_spec.get("securityContext") or {}
                c_sc = c.get("securityContext") or {}
                if c_sc.get("runAsNonRoot") is False or (c_sc.get("runAsNonRoot") is not True and pod_sc.get("runAsNonRoot") is not True):
                    fail(c_obj, "status-page must set runAsNonRoot: true")
                if c_sc.get("privileged") is True:
                    fail(c_obj, "status-page must not set privileged: true")
                if c_sc.get("readOnlyRootFilesystem") is not True:
                    fail(c_obj, "status-page must set readOnlyRootFilesystem: true")
                if c_sc.get("allowPrivilegeEscalation") is not False:
                    fail(c_obj, "status-page must set allowPrivilegeEscalation: false")
                if "ALL" not in ((c_sc.get("capabilities") or {}).get("drop") or []):
                    fail(c_obj, "status-page must drop ALL capabilities")
                l_path = ((c.get("livenessProbe") or {}).get("httpGet") or {}).get("path")
                r_path = ((c.get("readinessProbe") or {}).get("httpGet") or {}).get("path")
                if l_path != "/healthz":
                    fail(c_obj, f"status-page livenessProbe must hit /healthz, got {l_path!r}")
                if r_path != "/readyz":
                    fail(c_obj, f"status-page readinessProbe must hit /readyz, got {r_path!r}")

    svc = platform_objects["Service/status-page"]
    if svc is not None:
        svc_obj = "platform/Service/status-page"
        svc_spec = svc.get("spec") or {}
        if svc_spec.get("type", "ClusterIP") != "ClusterIP":
            fail(svc_obj, f"Service/status-page must be type ClusterIP, got {svc_spec.get('type')!r}")
        svc_sel = svc_spec.get("selector")
        if not isinstance(svc_sel, dict) or svc_sel.get("app.kubernetes.io/name") != "status-page":
            fail(svc_obj, "Service/status-page spec.selector must include app.kubernetes.io/name: status-page")
        port_nums = [_as_port(p.get("port")) for p in (svc_spec.get("ports") or []) if isinstance(p, dict)]
        if port_nums != [8080]:
            fail(svc_obj, f"Service/status-page must expose port 8080 only, got {port_nums}")

    netpol = platform_objects["NetworkPolicy/status-page-policy"]
    if netpol is not None:
        np_obj = "platform/NetworkPolicy/status-page-policy"
        spec = netpol.get("spec") or {}
        if spec.get("podSelector") != {"matchLabels": {"app.kubernetes.io/name": "status-page"}}:
            fail(np_obj, "status-page-policy must select strictly app.kubernetes.io/name: status-page")
        ptypes = spec.get("policyTypes") or []
        if len(ptypes) != 2 or set(ptypes) != {"Ingress", "Egress"}:
            fail(np_obj, f"status-page-policy policyTypes must be ['Ingress', 'Egress'], got {ptypes!r}")
        ingress_rules = spec.get("ingress") or []
        if not ingress_rules:
            fail(np_obj, "status-page-policy must declare explicit ingress rules")
        for rule in ingress_rules:
            if not isinstance(rule, dict):
                fail(np_obj, "status-page-policy contains invalid ingress rule")
                continue
            peers = rule.get("from") or []
            ports = rule.get("ports") or []
            if not peers or not ports:
                fail(np_obj, "status-page-policy ingress rule must declare explicit 'from' peers and 'ports'")
                continue
            for p in ports:
                if (
                    not isinstance(p, dict)
                    or p.get("endPort") is not None
                    or (str(p.get("protocol") or "TCP").upper(), _as_port(p.get("port"))) != ("TCP", 8080)
                ):
                    fail(np_obj, f"status-page-policy ingress must allow TCP 8080 only (no endPort), got {ports!r}")
            for peer in peers:
                if (
                    not isinstance(peer, dict)
                    or set(peer.keys()) != {"namespaceSelector", "podSelector"}
                    or peer.get("namespaceSelector") != {"matchLabels": {"kubernetes.io/metadata.name": "platform"}}
                    or peer.get("podSelector") != {"matchLabels": {"app.kubernetes.io/name": "traefik"}}
                ):
                    fail(np_obj, "status-page-policy ingress must admit strictly platform/traefik (kube-system/traefik is prohibited)")

        egress_rules = spec.get("egress") or []
        if not egress_rules:
            fail(np_obj, "status-page-policy must declare explicit egress rules")
        has_dns = False
        has_apiserver = False
        for rule in egress_rules:
            if not isinstance(rule, dict):
                fail(np_obj, "status-page-policy contains invalid egress rule")
                continue
            peers = rule.get("to") or []
            ports = rule.get("ports") or []
            if not peers or not ports:
                fail(np_obj, "status-page-policy egress rule must declare explicit 'to' peers and 'ports'")
                continue
            port_set = set()
            bad_port = False
            for p in ports:
                if not isinstance(p, dict) or p.get("endPort") is not None:
                    bad_port = True
                    continue
                proto = str(p.get("protocol") or "TCP").upper()
                port_num = _as_port(p.get("port"))
                if proto not in ("TCP", "UDP") or port_num is None:
                    bad_port = True
                    continue
                port_set.add((proto, port_num))
            if bad_port:
                fail(np_obj, f"status-page-policy egress contains invalid port definition: {ports!r}")
                continue
            if all(_is_portable_dns_peer(peer) for peer in peers):
                if port_set.issubset({("UDP", 53), ("TCP", 53)}):
                    has_dns = True
                else:
                    fail(np_obj, f"status-page-policy DNS egress must allow only UDP/TCP 53, got {ports!r}")
                continue
            if all(isinstance(peer, dict) and set(peer.keys()) == {"ipBlock"} and isinstance(peer.get("ipBlock"), dict) for peer in peers):
                rule_ok = True
                for peer in peers:
                    cidr = str(peer["ipBlock"].get("cidr") or "").strip()
                    try:
                        net = ipaddress.ip_network(cidr, strict=False)
                    except ValueError:
                        fail(np_obj, f"status-page-policy egress contains invalid CIDR {cidr!r}")
                        rule_ok = False
                        continue
                    if net.version != 4 or net.prefixlen == 0 or net.overlaps(LINK_LOCAL_NETWORK):
                        fail(np_obj, f"status-page-policy egress CIDR {cidr!r} is prohibited")
                        rule_ok = False
                        continue
                    if any(net.subnet_of(r) for r in RFC1918_NETWORKS):
                        if not port_set.issubset({("TCP", 443), ("TCP", 6443)}):
                            fail(np_obj, f"status-page-policy RFC1918 egress must allow only TCP 443/6443, got {ports!r}")
                            rule_ok = False
                    elif (
                        net.prefixlen == 32
                        and net.is_global
                        and not net.is_loopback
                        and not net.is_multicast
                        and not net.is_unspecified
                        and not net.overlaps(CGNAT_NETWORK)
                    ):
                        if port_set != {("TCP", 443)}:
                            fail(np_obj, f"status-page-policy public /32 egress must allow TCP 443 only, got {ports!r}")
                            rule_ok = False
                    else:
                        fail(np_obj, f"status-page-policy egress CIDR {cidr!r} is prohibited (only RFC1918 or non-link-local public /32 allowed)")
                        rule_ok = False
                if rule_ok:
                    has_apiserver = True
                continue
            fail(np_obj, "status-page-policy egress rule must target strictly portable DNS or scoped apiserver ipBlock peers")
        if not has_dns:
            fail(np_obj, "status-page-policy missing portable kube-dns/node-local-dns egress rule")
        if not has_apiserver:
            fail(np_obj, "status-page-policy missing scoped kube-apiserver ipBlock egress rule")

    return violations


def check_log_contract(project_docs, platform_docs, environment="test-env", repo_root=None):
    if repo_root is None:
        repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

    violations = []

    contract_path = os.path.join(repo_root, "contracts", "CONTRACT_LOG_SCHEMA.md")
    migration_rows = {}
    if os.path.exists(contract_path):
        with open(contract_path, encoding="utf-8") as f:
            content = f.read()
        if "## 6. Migration from version 2" in content:
            sec6 = content.split("## 6. Migration from version 2", 1)[1]
            for line in sec6.splitlines():
                if line.startswith("# "):
                    break
                if line.startswith("|") and not line.startswith("|-"):
                    parts = [p.strip() for p in line.strip("|").split("|")]
                    if len(parts) >= 3 and parts[0] != "Project" and not parts[0].startswith("-"):
                        status = parts[-1].strip()
                        m = re.match(r"`?(proj-[a-zA-Z0-9_-]+)`?\s+([a-zA-Z0-9_-]+)", parts[0])
                        if m:
                            proj = m.group(1)
                            cont = m.group(2)
                            migration_rows[(proj, cont)] = status
                        elif len(parts) >= 4:
                            proj = parts[0].strip("`")
                            cont = parts[1].strip("`")
                            migration_rows[(proj, cont)] = status

    fluent_bit_cm = None
    for doc in platform_docs:
        if isinstance(doc, dict) and doc.get("kind") == "ConfigMap":
            name = (doc.get("metadata") or {}).get("name", "")
            if name == "fluent-bit-config":
                fluent_bit_cm = doc
                break

    expected_legacy_set = set()
    if fluent_bit_cm:
        data = fluent_bit_cm.get("data", {}) or {}
        legacy_txt = data.get("legacy-containers.txt", "")
        for line in legacy_txt.splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                expected_legacy_set.add(line)

    actual_legacy_set = set()

    for doc in project_docs:
        if not isinstance(doc, dict):
            continue
        kind = doc.get("kind", "")
        if kind not in ("Deployment", "StatefulSet", "DaemonSet", "Job", "CronJob"):
            continue

        meta = doc.get("metadata") or {}
        ns = meta.get("namespace", "")
        if not ns:
            ns = (meta.get("labels") or {}).get("kustomize.toolkit.fluxcd.io/namespace", "")
        if not ns or not ns.startswith("proj-"):
            continue

        pod_spec, pod_meta = get_pod_spec_and_meta(doc)
        if not pod_spec:
            continue

        obj_name = f"{ns}/{kind}/{meta.get('name', '')}"
        annotations = (pod_meta or {}).get("annotations", {}) or {}
        labels = (pod_meta or {}).get("labels", {}) or {}

        version_label = labels.get("app.kubernetes.io/version")
        version_regex = r"^v\d+\.\d+\.\d+(-[0-9A-Za-z.-]+)?$"
        if not version_label or not re.match(version_regex, str(version_label)) or version_label == "v0.0.0":
            violations.append({
                "rule": "log-version-label",
                "object": obj_name,
                "detail": f"Workload {obj_name} missing valid app.kubernetes.io/version label (got {version_label!r})",
            })

        containers = pod_spec.get("containers", []) or []
        for c in containers:
            if not isinstance(c, dict):
                continue
            c_name = c.get("name", "")
            c_obj = f"{obj_name}:{c_name}"

            ann_key = f"logs.nacfson.cloud/{c_name}"
            decl = annotations.get(ann_key)
            if decl not in ("v3/json", "v3/nginx", "v2/legacy"):
                violations.append({
                    "rule": "log-declaration-missing",
                    "object": c_obj,
                    "detail": f"Container {c_obj} missing or invalid {ann_key} annotation (got {decl!r})",
                })

            if decl == "v2/legacy":
                actual_legacy_set.add(f"{ns}/{c_name}")

            migration_projects = {p for (p, _) in migration_rows.keys()}
            if ns in migration_projects:
                mig_status = migration_rows.get((ns, c_name))
                if mig_status is None:
                    violations.append({
                        "rule": "log-migration-row-missing",
                        "object": c_obj,
                        "detail": f"Container {c_obj} has no migration row in CONTRACT_LOG_SCHEMA.md §6",
                    })
                elif mig_status == "done" and decl == "v2/legacy":
                    violations.append({
                        "rule": "log-migration-regressed",
                        "object": c_obj,
                        "detail": f"Container {c_obj} is marked 'done' in §6 but declared 'v2/legacy'",
                    })

            for env_var in c.get("env", []) or []:
                if not isinstance(env_var, dict):
                    continue
                e_name = str(env_var.get("name") or "").strip()
                e_val = str(env_var.get("value") or "").strip()
                if re.search(r"(?i)^LOG_(FILE|PATH|DIR)$", e_name):
                    violations.append({
                        "rule": "log-file-output",
                        "object": c_obj,
                        "detail": f"Container {c_obj} defines forbidden log file env var {e_name}",
                    })
                if e_name == "LOG_FORMAT" and e_val != "json":
                    violations.append({
                        "rule": "log-file-output",
                        "object": c_obj,
                        "detail": f"Container {c_obj} defines non-json LOG_FORMAT: {e_val!r}",
                    })

            for arg in c.get("args", []) or []:
                arg_str = str(arg).strip()
                if re.search(r"(?i)^--?log[-_]?(file|path|dir)($|=)", arg_str):
                    violations.append({
                        "rule": "log-file-output",
                        "object": c_obj,
                        "detail": f"Container {c_obj} defines forbidden log file argument: {arg_str}",
                    })
                if arg_str.startswith("--log-format=") and arg_str != "--log-format=json":
                    violations.append({
                        "rule": "log-file-output",
                        "object": c_obj,
                        "detail": f"Container {c_obj} defines non-json --log-format: {arg_str}",
                    })

            data_paths_key = f"logs.nacfson.cloud/{c_name}.data-paths"
            data_reason_key = f"logs.nacfson.cloud/{c_name}.data-reason"
            data_paths_str = str(annotations.get(data_paths_key) or "").strip()
            data_reason_str = str(annotations.get(data_reason_key) or "").strip()

            if data_paths_str and not data_reason_str:
                violations.append({
                    "rule": "log-data-reason-missing",
                    "object": c_obj,
                    "detail": f"Container {c_obj} specifies {data_paths_key} without {data_reason_key}",
                })

            declared_data_paths = {p.strip() for p in data_paths_str.split(",") if p.strip()}

            for vm in c.get("volumeMounts", []) or []:
                if not isinstance(vm, dict):
                    continue
                m_path = str(vm.get("mountPath") or "").strip()
                segments = [s.lower() for s in m_path.strip("/").split("/")]
                if ("log" in segments or "logs" in segments) and m_path not in declared_data_paths:
                    violations.append({
                        "rule": "log-volume-undeclared",
                        "object": c_obj,
                        "detail": f"Container {c_obj} mounts undeclared log volume at {m_path}",
                    })

    if fluent_bit_cm is not None and project_docs:
        if actual_legacy_set != expected_legacy_set:
            diff = actual_legacy_set.symmetric_difference(expected_legacy_set)
            violations.append({
                "rule": "log-legacy-list-drift",
                "object": "observability/ConfigMap/fluent-bit-config",
                "detail": f"legacy-containers.txt drifts from declared v2/legacy workloads (difference: {sorted(diff)})",
            })

    return violations



def get_pod_spec_and_meta(doc):
    kind = doc.get("kind", "")
    spec = doc.get("spec", {})
    if kind in ("Deployment", "StatefulSet", "DaemonSet", "Job"):
        template = spec.get("template", {})
        return template.get("spec", {}), template.get("metadata", {})
    elif kind == "CronJob":
        job_template = spec.get("jobTemplate", {}).get("spec", {})
        template = job_template.get("template", {})
        return template.get("spec", {}), template.get("metadata", {})
    elif kind == "Pod":
        return spec, doc.get("metadata", {})
    return None, None


SPOT_ALLOWED_DAEMONSETS = frozenset({
    ("observability", "fluent-bit"),
    ("oci-link", "wg-slot-agent"),
})

SPOT_ALLOWED_DEPLOYMENTS = frozenset({
    ("cert-manager", "cert-manager"),
    ("cert-manager", "cert-manager-cainjector"),
    ("cert-manager", "cert-manager-webhook"),
    ("flux-system", "source-controller"),
    ("flux-system", "kustomize-controller"),
})


def _pod_tolerates_taint(pod_spec, taint_str):
    effect = ""
    key_val = str(taint_str or "").strip()
    if ":" in key_val:
        key_val, effect = key_val.rsplit(":", 1)
    if "=" in key_val:
        t_key, t_val = key_val.split("=", 1)
    else:
        t_key, t_val = key_val, ""

    for tol in (pod_spec or {}).get("tolerations") or []:
        if not isinstance(tol, dict):
            continue
        tol_op = str(tol.get("operator") or "Equal").strip()
        tol_key = str(tol.get("key") or "").strip()
        tol_val = "" if tol.get("value") is None else str(tol.get("value")).strip()
        tol_eff = str(tol.get("effect") or "").strip()
        if tol_eff and effect and tol_eff != effect:
            continue
        if tol_op == "Exists":
            if not tol_key or tol_key == t_key:
                return True
        elif tol_op == "Equal":
            if tol_key == t_key and tol_val == t_val:
                return True
    return False


def _pod_matches_pool(pod_spec, pool):
    labels = {"kubernetes.io/os": "linux", **((pool or {}).get("labels") or {})}
    for k, v in ((pod_spec or {}).get("nodeSelector") or {}).items():
        if str(labels.get(k, "")) != str(v):
            return False
    for taint in (pool or {}).get("taints") or []:
        if not _pod_tolerates_taint(pod_spec, taint):
            return False
    return True


def _effective_pod_resources(pod_spec):
    containers = (pod_spec or {}).get("containers") or []
    init_containers = (pod_spec or {}).get("initContainers") or []
    c_req_cpu = sum(parse_cpu((c.get("resources") or {}).get("requests", {}).get("cpu")) or 0 for c in containers)
    ic_req_cpu = max([parse_cpu((c.get("resources") or {}).get("requests", {}).get("cpu")) or 0 for c in init_containers] or [0])
    c_req_mem = sum(parse_memory_mib((c.get("resources") or {}).get("requests", {}).get("memory")) or 0 for c in containers)
    ic_req_mem = max([parse_memory_mib((c.get("resources") or {}).get("requests", {}).get("memory")) or 0 for c in init_containers] or [0])
    c_lim_mem = sum(parse_memory_mib((c.get("resources") or {}).get("limits", {}).get("memory")) or 0 for c in containers)
    ic_lim_mem = max([parse_memory_mib((c.get("resources") or {}).get("limits", {}).get("memory")) or 0 for c in init_containers] or [0])
    return max(c_req_cpu, ic_req_cpu), max(c_req_mem, ic_req_mem), max(c_lim_mem, ic_lim_mem)


def main():
    parser = argparse.ArgumentParser(description="Platform Preflight Required Check")
    parser.add_argument("--environment", required=True, help="Target environment (e.g. local-k3s, vps-k3s, gke)")
    parser.add_argument("--candidate", required=True, help="Path to rendered candidate YAML")
    parser.add_argument("--baseline", help="Path to rendered baseline YAML (optional)")
    parser.add_argument("--capacity", required=True, help="Path to capacity.yaml")
    parser.add_argument("--json", action="store_true", help="Output JSON result")

    args = parser.parse_args()

    violations = []
    rejection_reason = ""
    status = STATUS_PASSED
    exit_code = 0

    cap_data = None
    if not os.path.exists(args.capacity):
        status = STATUS_REJECTED_NO_MEASUREMENT
        rejection_reason = f"Capacity file not found at {args.capacity}"
        exit_code = 1
    else:
        try:
            with open(args.capacity, "r", encoding="utf-8") as f:
                cap_data = yaml.safe_load(f)
        except Exception:
            sys.exit(2)

    pools = None
    if cap_data is not None:
        env = cap_data.get("environment")
        alloc = cap_data.get("allocatable", {})
        sys_res = cap_data.get("systemReserved", {})
        alloc_cpu = alloc.get("cpuMillicores", 0)
        alloc_mem = alloc.get("memoryMib", 0)
        sys_cpu = sys_res.get("cpuMillicores", 0)
        sys_mem = sys_res.get("memoryMib", 0)
        node_count = cap_data.get("nodeCount", 1)
        pools = cap_data.get("pools")

        if (
            env != args.environment
            or alloc_cpu <= 0
            or alloc_mem <= 0
            or sys_cpu <= 0
            or sys_mem <= 0
            or not isinstance(node_count, int)
            or node_count < 1
        ):
            status = STATUS_REJECTED_NO_MEASUREMENT
            rejection_reason = "Invalid capacity: environment mismatch or non-positive measurements"
            exit_code = 1
        elif pools is not None:
            if not isinstance(pools, list) or not pools:
                status = STATUS_REJECTED_NO_MEASUREMENT
                rejection_reason = "Invalid capacity: pools must be a non-empty list"
                exit_code = 1
            else:
                sum_nodes = 0
                sum_alloc_cpu = 0
                sum_alloc_mem = 0
                sum_sys_cpu = 0
                sum_sys_mem = 0
                for p in pools:
                    if not isinstance(p, dict):
                        status = STATUS_REJECTED_NO_MEASUREMENT
                        rejection_reason = "Invalid capacity: pool entry must be an object"
                        exit_code = 1
                        break
                    p_nodes = p.get("nodeCount", 0)
                    p_prov = p.get("provisioning")
                    p_alloc = p.get("allocatable") or {}
                    p_sys = p.get("systemReserved") or {}
                    pa_cpu = p_alloc.get("cpuMillicores", 0)
                    pa_mem = p_alloc.get("memoryMib", 0)
                    ps_cpu = p_sys.get("cpuMillicores", 0)
                    ps_mem = p_sys.get("memoryMib", 0)
                    if (
                        not isinstance(p_nodes, int)
                        or p_nodes < 1
                        or p_prov not in ("standard", "spot")
                        or pa_cpu <= 0
                        or pa_mem <= 0
                        or ps_cpu <= 0
                        or ps_mem <= 0
                    ):
                        status = STATUS_REJECTED_NO_MEASUREMENT
                        rejection_reason = f"Invalid capacity pool '{p.get('name')}': invalid provisioning or non-positive measurements"
                        exit_code = 1
                        break
                    sum_nodes += p_nodes
                    sum_alloc_cpu += pa_cpu
                    sum_alloc_mem += pa_mem
                    sum_sys_cpu += ps_cpu
                    sum_sys_mem += ps_mem
                if status == STATUS_PASSED and (
                    sum_nodes != node_count
                    or sum_alloc_cpu != alloc_cpu
                    or sum_alloc_mem != alloc_mem
                    or sum_sys_cpu != sys_cpu
                    or sum_sys_mem != sys_mem
                ):
                    status = STATUS_REJECTED_NO_MEASUREMENT
                    rejection_reason = "Invalid capacity: pool sums do not match cluster nodeCount, allocatable, or systemReserved"
                    exit_code = 1

    candidate_docs = load_yaml_docs(args.candidate)
    baseline_docs = load_yaml_docs(args.baseline) if args.baseline else []

    if status == STATUS_PASSED:
        project_docs = []
        platform_docs = []
        for doc in candidate_docs:
            ns = doc.get("metadata", {}).get("namespace", "")
            if not ns:
                ns = doc.get("metadata", {}).get("labels", {}).get("kustomize.toolkit.fluxcd.io/namespace", "")
            if ns and ns not in PLATFORM_NAMESPACES:
                project_docs.append(doc)
            else:
                platform_docs.append(doc)

        if args.environment == "gke" or pools is not None:
            for doc in candidate_docs:
                if doc.get("kind") == "Service":
                    svc_type = (doc.get("spec") or {}).get("type", "ClusterIP")
                    if svc_type == "LoadBalancer" and not gke_edge.is_allowed_edge_lb(doc):
                        svc_ns = (doc.get("metadata") or {}).get("namespace", "")
                        svc_name = (doc.get("metadata") or {}).get("name", "")
                        violations.append({
                            "rule": 2,
                            "object": f"{svc_ns}/Service/{svc_name}",
                            "detail": (
                                f"Service type LoadBalancer prohibited in {args.environment}: only platform/traefik with "
                                f"loadBalancerClass {gke_edge.LB_CLASS}, externalTrafficPolicy Local and a non-empty "
                                f"{gke_edge.LB_ADDRESS_ANNOTATION} annotation is allowed (single L4 edge contract)"
                            ),
                        })

        if pools is not None:
            for doc in candidate_docs:
                pod_spec, _ = get_pod_spec_and_meta(doc)
                if not pod_spec:
                    continue
                kind = doc.get("kind", "")
                meta = doc.get("metadata") or {}
                ns = meta.get("namespace", "") or (meta.get("labels") or {}).get("kustomize.toolkit.fluxcd.io/namespace", "")
                name = meta.get("name", "")
                obj_name = f"{ns}/{kind}/{name}"
                matching_pools = [p for p in pools if _pod_matches_pool(pod_spec, p)]
                if not matching_pools:
                    violations.append({
                        "rule": 2,
                        "object": obj_name,
                        "detail": f"Workload {obj_name} nodeSelector/tolerations do not match any declared capacity pool",
                    })
                    continue
                has_pvc = bool((doc.get("spec") or {}).get("volumeClaimTemplates")) or any(
                    isinstance(v, dict) and "persistentVolumeClaim" in v
                    for v in (pod_spec.get("volumes") or [])
                )
                for p in matching_pools:
                    if p.get("provisioning") == "spot":
                        if has_pvc:
                            violations.append({
                                "rule": 2,
                                "object": obj_name,
                                "detail": f"Workload {obj_name} mounts a ReadWriteOnce PVC and cannot schedule onto spot node pool",
                            })
                        elif kind == "DaemonSet" and (ns, name) in SPOT_ALLOWED_DAEMONSETS:
                            ns_sel = pod_spec.get("nodeSelector") or {}
                            if ns_sel.get("cloud.google.com/gke-spot") == "true" or ns_sel.get("cloud.google.com/gke-provisioning") == "spot":
                                violations.append({
                                    "rule": 2,
                                    "object": obj_name,
                                    "detail": f"DaemonSet {obj_name} must not pin nodeSelector exclusively to spot pool",
                                })
                        elif not (kind == "Deployment" and (ns, name) in SPOT_ALLOWED_DEPLOYMENTS):
                            violations.append({
                                "rule": 2,
                                "object": obj_name,
                                "detail": f"Workload {obj_name} is prohibited on spot node pool; only stateless background controllers are allowed on spot",
                            })

        for doc in project_docs:
            kind = doc.get("kind", "")
            obj_name = f"{doc.get('metadata', {}).get('namespace', '')}/{kind}/{doc.get('metadata', {}).get('name', '')}"
            if kind == "Service":
                svc_type = doc.get("spec", {}).get("type", "ClusterIP")
                if svc_type in ("NodePort", "LoadBalancer"):
                    violations.append({"rule": 2, "object": obj_name, "detail": f"Service type {svc_type} prohibited in project namespace"})
            
            pod_spec, _ = get_pod_spec_and_meta(doc)
            if pod_spec:
                if pod_spec.get("hostNetwork") or pod_spec.get("hostPID") or pod_spec.get("hostIPC"):
                    violations.append({"rule": 2, "object": obj_name, "detail": "hostNetwork/hostPID/hostIPC prohibited"})
                
                if pod_spec.get("automountServiceAccountToken") is not False:
                    violations.append({"rule": 2, "object": obj_name, "detail": "automountServiceAccountToken must be false on project pods"})
                
                for vol in pod_spec.get("volumes", []):
                    if "hostPath" in vol:
                        violations.append({"rule": 2, "object": obj_name, "detail": f"hostPath volume '{vol.get('name')}' prohibited"})
                    projected_sources = (vol.get("projected") or {}).get("sources") or []
                    if any(isinstance(src, dict) and "serviceAccountToken" in src for src in projected_sources):
                        violations.append({
                            "rule": 2,
                            "object": obj_name,
                            "detail": f"projected serviceAccountToken volume '{vol.get('name')}' prohibited on project pods (SPEC ISOLATE-01: zero Kubernetes API access)",
                        })
                
                all_c = pod_spec.get("containers", []) + pod_spec.get("initContainers", [])
                for c in all_c:
                    img = str(c.get("image") or "").strip()
                    if not PROJECT_IMAGE_DIGEST_RE.match(img):
                        violations.append({
                            "rule": 2,
                            "object": f"{obj_name}:{c.get('name')}",
                            "detail": f"Project container image '{img}' must pin an immutable @sha256 digest from ghcr.io/nacfson or nacfson-public GAR",
                        })
                    sc = c.get("securityContext", {})
                    if sc.get("privileged") is True:
                        violations.append({"rule": 2, "object": f"{obj_name}:{c.get('name')}", "detail": "privileged: true prohibited"})
                    if sc.get("allowPrivilegeEscalation") is True:
                        violations.append({"rule": 2, "object": f"{obj_name}:{c.get('name')}", "detail": "allowPrivilegeEscalation: true prohibited"})
                    caps = sc.get("capabilities", {})
                    add_caps = caps.get("add", [])
                    for cap in add_caps:
                        if cap != "NET_BIND_SERVICE":
                            violations.append({"rule": 2, "object": f"{obj_name}:{c.get('name')}", "detail": f"capability add {cap} prohibited"})

        if violations and status == STATUS_PASSED:
            status = STATUS_REJECTED_ISOLATION
            rejection_reason = violations[0]["detail"]
            exit_code = 1

        if status == STATUS_PASSED:
            for doc in project_docs:
                pod_spec, _ = get_pod_spec_and_meta(doc)
                if pod_spec:
                    obj_name = f"{doc.get('metadata', {}).get('namespace', '')}/{doc.get('kind', '')}/{doc.get('metadata', {}).get('name', '')}"
                    all_c = pod_spec.get("containers", []) + pod_spec.get("initContainers", [])
                    for c in all_c:
                        res = c.get("resources", {})
                        req = res.get("requests", {})
                        lim = res.get("limits", {})
                        cpu_req = parse_cpu(req.get("cpu"))
                        cpu_lim = parse_cpu(lim.get("cpu"))
                        mem_req = parse_memory_mib(req.get("memory"))
                        mem_lim = parse_memory_mib(lim.get("memory"))
                        if cpu_req is None or cpu_lim is None or cpu_req != cpu_lim or mem_req is None or mem_lim is None or mem_req != mem_lim:
                            status = STATUS_REJECTED_QOS
                            rejection_reason = f"Container {obj_name}:{c.get('name')} requests not equal to limits"
                            violations.append({"rule": 3, "object": f"{obj_name}:{c.get('name')}", "detail": rejection_reason})
                            exit_code = 1
                            break
                    if status != STATUS_PASSED:
                        break

        if status == STATUS_PASSED:
            for doc in candidate_docs:
                pod_spec, _ = get_pod_spec_and_meta(doc)
                if pod_spec:
                    obj_name = f"{doc.get('metadata', {}).get('namespace', '')}/{doc.get('kind', '')}/{doc.get('metadata', {}).get('name', '')}"
                    all_c = pod_spec.get("containers", []) + pod_spec.get("initContainers", [])
                    for c in all_c:
                        res = c.get("resources", {})
                        req = res.get("requests", {})
                        lim = res.get("limits", {})
                        if not req.get("cpu") or not lim.get("cpu") or not req.get("memory") or not lim.get("memory"):
                            status = STATUS_REJECTED_UNBOUNDED
                            rejection_reason = f"Container {obj_name}:{c.get('name')} unbounded (missing requests or limits)"
                            violations.append({"rule": 4, "object": f"{obj_name}:{c.get('name')}", "detail": rejection_reason})
                            exit_code = 1
                            break
                    if status != STATUS_PASSED:
                        break

        if status == STATUS_PASSED and baseline_docs:
            baseline_containers = {}
            for doc in baseline_docs:
                ns = doc.get("metadata", {}).get("namespace", "")
                if ns and ns not in PLATFORM_NAMESPACES:
                    pod_spec, _ = get_pod_spec_and_meta(doc)
                    if pod_spec:
                        obj_name = f"{ns}/{doc.get('kind', '')}/{doc.get('metadata', {}).get('name', '')}"
                        all_c = pod_spec.get("containers", []) + pod_spec.get("initContainers", [])
                        for c in all_c:
                            mem_lim = parse_memory_mib(c.get("resources", {}).get("limits", {}).get("memory"))
                            baseline_containers[f"{obj_name}:{c.get('name')}"] = mem_lim

            for doc in project_docs:
                pod_spec, _ = get_pod_spec_and_meta(doc)
                if pod_spec:
                    obj_name = f"{doc.get('metadata', {}).get('namespace', '')}/{doc.get('kind', '')}/{doc.get('metadata', {}).get('name', '')}"
                    all_c = pod_spec.get("containers", []) + pod_spec.get("initContainers", [])
                    for c in all_c:
                        key = f"{obj_name}:{c.get('name')}"
                        if key in baseline_containers and baseline_containers[key] is not None:
                            cand_mem = parse_memory_mib(c.get("resources", {}).get("limits", {}).get("memory"))
                            if cand_mem is not None and cand_mem < baseline_containers[key]:
                                status = STATUS_REJECTED_MEMORY_SHRINK
                                rejection_reason = f"Container {key} memory limit shrunk from {baseline_containers[key]}Mi to {cand_mem}Mi"
                                violations.append({"rule": 5, "object": key, "detail": rejection_reason})
                                exit_code = 1
                                break
                    if status != STATUS_PASSED:
                        break

    alloc_cpu = cap_data.get("allocatable", {}).get("cpuMillicores", 0) if cap_data else 0
    alloc_mem = cap_data.get("allocatable", {}).get("memoryMib", 0) if cap_data else 0
    sys_cpu = cap_data.get("systemReserved", {}).get("cpuMillicores", 0) if cap_data else 0
    sys_mem = cap_data.get("systemReserved", {}).get("memoryMib", 0) if cap_data else 0

    plat_req_cpu = sys_cpu
    plat_lim_mem = sys_mem

    if cap_data is not None:
        for doc in candidate_docs:
            ns = doc.get("metadata", {}).get("namespace", "")
            if not ns:
                ns = doc.get("metadata", {}).get("labels", {}).get("kustomize.toolkit.fluxcd.io/namespace", "")
            if not ns or ns in PLATFORM_NAMESPACES:
                pod_spec, _ = get_pod_spec_and_meta(doc)
                if pod_spec:
                    if pools is not None:
                        kind = doc.get("kind", "")
                        if kind in ("Job", "CronJob"):
                            continue
                        eff_req_cpu, _, eff_lim_mem = _effective_pod_resources(pod_spec)
                        spec = doc.get("spec") or {}
                        if kind == "DaemonSet":
                            multiplier = sum(
                                int(p.get("nodeCount", 1))
                                for p in pools
                                if isinstance(p, dict) and _pod_matches_pool(pod_spec, p)
                            )
                        elif kind in ("Deployment", "StatefulSet"):
                            multiplier = max(int(spec.get("replicas", 1)), 1)
                        else:
                            multiplier = 1
                        plat_req_cpu += eff_req_cpu * multiplier
                        plat_lim_mem += eff_lim_mem * multiplier
                    else:
                        all_c = pod_spec.get("containers", []) + pod_spec.get("initContainers", [])
                        for c in all_c:
                            res = c.get("resources", {})
                            cpu = parse_cpu(res.get("requests", {}).get("cpu"))
                            mem = parse_memory_mib(res.get("limits", {}).get("memory"))
                            if cpu:
                                plat_req_cpu += cpu
                            if mem:
                                plat_lim_mem += mem

    app_cap_cpu = alloc_cpu - plat_req_cpu
    app_cap_mem = alloc_mem - plat_lim_mem

    if cap_data is not None and (app_cap_cpu <= 0 or app_cap_mem <= 0) and status == STATUS_PASSED:
        status = STATUS_REJECTED_NO_MEASUREMENT
        rejection_reason = "Platform reservation exceeds allocatable capacity"
        exit_code = 1

    projects_dict = {}
    for doc in candidate_docs:
        ns = doc.get("metadata", {}).get("namespace", "")
        if not ns:
            ns = doc.get("metadata", {}).get("labels", {}).get("kustomize.toolkit.fluxcd.io/namespace", "")
        if ns and ns not in PLATFORM_NAMESPACES:
            if ns not in projects_dict:
                projects_dict[ns] = []
            projects_dict[ns].append(doc)

    if status == STATUS_PASSED:
        door_violations = check_project_doors(projects_dict)
        if door_violations:
            violations.extend(door_violations)
            status = STATUS_REJECTED_ISOLATION
            rejection_reason = door_violations[0]["detail"]
            exit_code = 1

        translation_violations = check_translation_egress(candidate_docs)
        if translation_violations:
            violations.extend(translation_violations)
            status = STATUS_REJECTED_ISOLATION
            if not rejection_reason:
                rejection_reason = translation_violations[0]["detail"]
            exit_code = 1

        dns_violations = check_portable_dns_egress(candidate_docs)
        if dns_violations:
            violations.extend(dns_violations)
            status = STATUS_REJECTED_ISOLATION
            if not rejection_reason:
                rejection_reason = dns_violations[0]["detail"]
            exit_code = 1

        tls_violations = check_edge_tls(project_docs, platform_docs)
        if tls_violations:
            violations.extend(tls_violations)
            status = STATUS_REJECTED_ISOLATION
            if not rejection_reason:
                rejection_reason = tls_violations[0]["detail"]
            exit_code = 1

        db_probe_violations = check_database_and_readiness_contract(projects_dict, platform_docs)
        if db_probe_violations:
            violations.extend(db_probe_violations)
            status = STATUS_REJECTED_ISOLATION
            if not rejection_reason:
                rejection_reason = db_probe_violations[0]["detail"]
            exit_code = 1

        ai_gw_violations = check_ai_gateway_contract(projects_dict, platform_docs)
        if ai_gw_violations:
            violations.extend(ai_gw_violations)
            status = STATUS_REJECTED_ISOLATION
            if not rejection_reason:
                rejection_reason = ai_gw_violations[0]["detail"]
            exit_code = 1

        host_violations = check_host_rights(platform_docs)
        if host_violations:
            violations.extend(host_violations)
            status = STATUS_REJECTED_ISOLATION
            if not rejection_reason:
                rejection_reason = host_violations[0]["detail"]
            exit_code = 1

        notify_gw_violations = check_notify_gateway_contract(platform_docs)
        if notify_gw_violations:
            violations.extend(notify_gw_violations)
            status = STATUS_REJECTED_ISOLATION
            if not rejection_reason:
                rejection_reason = notify_gw_violations[0]["detail"]
            exit_code = 1

        status_page_violations = check_status_page_contract(candidate_docs)
        if status_page_violations:
            violations.extend(status_page_violations)
            status = STATUS_REJECTED_ISOLATION
            if not rejection_reason:
                rejection_reason = status_page_violations[0]["detail"]
            exit_code = 1

        placeholder_violations = check_placeholder_image_digests(candidate_docs)
        if placeholder_violations:
            violations.extend(placeholder_violations)
            status = STATUS_REJECTED_ISOLATION
            if not rejection_reason:
                rejection_reason = placeholder_violations[0]["detail"]
            exit_code = 1

        log_contract_violations = check_log_contract(project_docs, platform_docs, environment=args.environment)
        if log_contract_violations:
            violations.extend(log_contract_violations)
            status = STATUS_REJECTED_ISOLATION
            if not rejection_reason:
                rejection_reason = log_contract_violations[0]["detail"]
            exit_code = 1

    project_count = len(projects_dict)
    slice_cpu = app_cap_cpu / project_count if project_count > 0 else app_cap_cpu
    slice_mem = app_cap_mem / project_count if project_count > 0 else app_cap_mem

    projects_summary = []
    candidate_peak_cpu = 0
    candidate_peak_mem = 0

    for proj_id, docs in sorted(projects_dict.items()):
        proj_cpu = 0
        proj_mem = 0
        for doc in docs:
            kind = doc.get("kind", "")
            spec = doc.get("spec", {})
            pod_spec, _ = get_pod_spec_and_meta(doc)
            if pod_spec:
                c_cpu = sum(parse_cpu(c.get("resources", {}).get("requests", {}).get("cpu")) or 0 for c in pod_spec.get("containers", []))
                init_c_cpu = max([parse_cpu(c.get("resources", {}).get("requests", {}).get("cpu")) or 0 for c in pod_spec.get("initContainers", [])] or [0])
                pod_cpu = c_cpu + init_c_cpu

                c_mem = sum(parse_memory_mib(c.get("resources", {}).get("requests", {}).get("memory")) or 0 for c in pod_spec.get("containers", []))
                init_c_mem = max([parse_memory_mib(c.get("resources", {}).get("requests", {}).get("memory")) or 0 for c in pod_spec.get("initContainers", [])] or [0])
                pod_mem = c_mem + init_c_mem

                if kind == "Deployment":
                    replicas = spec.get("replicas", 1)
                    strategy = spec.get("strategy", {})
                    if strategy.get("type") == "Recreate":
                        multiplier = replicas
                    else:
                        surge = strategy.get("rollingUpdate", {}).get("maxSurge", "25%")
                        if isinstance(surge, str) and surge.endswith("%"):
                            surge_val = math.ceil(replicas * float(surge[:-1]) / 100.0)
                        else:
                            surge_val = int(surge)
                        multiplier = replicas + surge_val
                    proj_cpu += pod_cpu * multiplier
                    proj_mem += pod_mem * multiplier
                elif kind == "StatefulSet":
                    replicas = spec.get("replicas", 1)
                    proj_cpu += pod_cpu * replicas
                    proj_mem += pod_mem * replicas
                elif kind == "Job":
                    parallelism = spec.get("parallelism", 1)
                    proj_cpu += pod_cpu * parallelism
                    proj_mem += pod_mem * parallelism
                elif kind == "CronJob":
                    concurrency = spec.get("concurrencyPolicy", "Allow")
                    multiplier = 2 if concurrency == "Allow" else 1
                    proj_cpu += pod_cpu * multiplier
                    proj_mem += pod_mem * multiplier
                elif kind == "Pod":
                    proj_cpu += pod_cpu
                    proj_mem += pod_mem

        projects_summary.append({
            "id": proj_id,
            "peak": {
                "cpuMillicores": int(round(proj_cpu)),
                "memoryMib": int(round(proj_mem))
            }
        })
        if proj_cpu > candidate_peak_cpu:
            candidate_peak_cpu = proj_cpu
        if proj_mem > candidate_peak_mem:
            candidate_peak_mem = proj_mem

        if status == STATUS_PASSED:
            if proj_cpu > slice_cpu or proj_mem > slice_mem:
                status = STATUS_REJECTED_OVER_BUDGET
                rejection_reason = f"Project '{proj_id}' peak ({proj_cpu}m, {proj_mem}Mi) exceeds slice ({slice_cpu}m, {slice_mem}Mi)"
                violations.append({"rule": 6, "object": f"project/{proj_id}", "detail": rejection_reason})
                exit_code = 1

    if status == STATUS_PASSED and pools is not None:
        pool_usage = {
            str(p.get("name")): {"req_cpu": 0.0, "req_mem": 0.0, "lim_mem": 0.0}
            for p in pools
            if isinstance(p, dict)
        }
        for doc in candidate_docs:
            kind = doc.get("kind", "")
            if kind not in ("Deployment", "StatefulSet", "DaemonSet", "Pod"):
                continue
            pod_spec, _ = get_pod_spec_and_meta(doc)
            if not pod_spec:
                continue
            eff_req_cpu, eff_req_mem, eff_lim_mem = _effective_pod_resources(pod_spec)
            matching_pools = [p for p in pools if isinstance(p, dict) and _pod_matches_pool(pod_spec, p)]
            if not matching_pools:
                continue
            if kind == "DaemonSet":
                for p in matching_pools:
                    p_name = str(p.get("name"))
                    n_cnt = int(p.get("nodeCount", 1))
                    pool_usage[p_name]["req_cpu"] += eff_req_cpu * n_cnt
                    pool_usage[p_name]["req_mem"] += eff_req_mem * n_cnt
                    pool_usage[p_name]["lim_mem"] += eff_lim_mem * n_cnt
            else:
                replicas = 1 if kind == "Pod" else int((doc.get("spec") or {}).get("replicas", 1))
                if replicas <= 0:
                    continue
                target_pool = next((p for p in matching_pools if p.get("provisioning") == "standard"), matching_pools[0])
                p_name = str(target_pool.get("name"))
                pool_usage[p_name]["req_cpu"] += eff_req_cpu * replicas
                pool_usage[p_name]["req_mem"] += eff_req_mem * replicas
                pool_usage[p_name]["lim_mem"] += eff_lim_mem * replicas

        for p in pools:
            if not isinstance(p, dict):
                continue
            p_name = str(p.get("name"))
            avail_cpu = p["allocatable"]["cpuMillicores"] - p["systemReserved"]["cpuMillicores"]
            avail_mem = p["allocatable"]["memoryMib"] - p["systemReserved"]["memoryMib"]
            usage = pool_usage[p_name]
            if usage["req_cpu"] > avail_cpu or usage["req_mem"] > avail_mem or usage["lim_mem"] > avail_mem:
                status = STATUS_REJECTED_OVER_BUDGET
                rejection_reason = (
                    f"Node pool '{p_name}' steady-state footprint "
                    f"({usage['req_cpu']}m req, {usage['req_mem']}Mi req, {usage['lim_mem']}Mi lim) "
                    f"exceeds available ({avail_cpu}m, {avail_mem}Mi)"
                )
                violations.append({"rule": 6, "object": f"pool/{p_name}", "detail": rejection_reason})
                exit_code = 1
                break
            if p.get("provisioning") == "standard":
                free_cpu = avail_cpu - usage["req_cpu"]
                free_mem = avail_mem - usage["req_mem"]
                if free_cpu < 50 or free_mem < 192:
                    status = STATUS_REJECTED_OVER_BUDGET
                    rejection_reason = (
                        f"Node pool '{p_name}' insufficient backup headroom: "
                        f"free ({free_cpu}m, {free_mem}Mi) < required (50m, 192Mi)"
                    )
                    violations.append({"rule": 6, "object": f"pool/{p_name}", "detail": rejection_reason})
                    exit_code = 1
                    break

    result_obj = {
        "environment": args.environment,
        "measuredAllocatable": {
            "cpuMillicores": alloc_cpu,
            "memoryMib": alloc_mem
        },
        "platformReservations": {
            "cpuMillicores": int(round(plat_req_cpu)),
            "memoryMib": int(round(plat_lim_mem))
        },
        "projectCount": project_count,
        "calculatedPerProjectBudget": {
            "cpuMillicores": int(math.floor(slice_cpu)) if pools is not None else int(round(slice_cpu)),
            "memoryMib": int(math.floor(slice_mem)) if pools is not None else int(round(slice_mem)),
            "strictQoS": True
        },
        "candidatePeakFootprint": {
            "cpuMillicores": int(round(candidate_peak_cpu)),
            "memoryMib": int(round(candidate_peak_mem))
        },
        "projects": projects_summary,
        "validationStatus": status,
        "rejectionReason": rejection_reason,
        "violations": violations
    }

    if args.json:
        print(json.dumps(result_obj, indent=2))
    else:
        print(f"Platform Preflight Status: {status}")
        if rejection_reason:
            print(f"Reason: {rejection_reason}")
        if violations:
            print("Violations:")
            for v in violations:
                print(f"  - [Rule {v['rule']}] {v['object']}: {v['detail']}")
        print(f"Allocatable: CPU={alloc_cpu}m, Mem={alloc_mem}Mi")
        print(f"Platform Reservation: CPU={plat_req_cpu}m, Mem={plat_lim_mem}Mi")
        print(f"Project Count: {project_count}, Slice: CPU={slice_cpu}m, Mem={slice_mem}Mi")

    sys.exit(exit_code)


if __name__ == "__main__":
    main()
