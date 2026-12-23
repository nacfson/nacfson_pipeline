import copy
import importlib.util
import json
import os
from pathlib import Path
import sys
import unittest

import yaml

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
CI_DIR = os.path.join(BASE_DIR, "scripts", "ci")
sys.path.insert(0, CI_DIR)


def _load_module(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(CI_DIR, filename))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


preflight = _load_module("platform_preflight", "platform-preflight.py")
render_invariants = _load_module("render_invariants", "render-invariants.py")
kustomize_render = _load_module("kustomize_render", "kustomize_render.py")


def _render_flux_doc_offline(flux_doc, kust_file, root, env):
    meta = flux_doc.get("metadata") or {}
    spec = flux_doc.get("spec") or {}
    name = meta["name"]
    ns = meta.get("namespace", "flux-system")
    rel_path = str(spec["path"]).replace("<env>", env).lstrip("./")
    docs = kustomize_render.render_kustomize_dir_docs(root / rel_path)
    if spec.get("patches"):
        docs = kustomize_render.apply_patches(docs, spec["patches"], base_dir=kust_file.parent)
    target_ns = spec.get("targetNamespace")
    if target_ns:
        for doc in docs:
            if doc.get("kind") not in kustomize_render.CLUSTER_SCOPED_KINDS:
                doc.setdefault("metadata", {})["namespace"] = target_ns
    subst = (spec.get("postBuild") or {}).get("substitute") or {}
    if subst:
        docs = [kustomize_render._substitute_vars(doc, subst) for doc in docs]
    for doc in docs:
        labels = doc.setdefault("metadata", {}).setdefault("labels", {})
        labels.setdefault("kustomize.toolkit.fluxcd.io/name", name)
        labels.setdefault("kustomize.toolkit.fluxcd.io/namespace", ns)
    return docs


def _render_env_offline(env):
    root = Path(BASE_DIR)
    docs = []
    layers_file = root / "clusters" / env / "layers.yaml"
    for doc in yaml.safe_load_all(layers_file.read_text(encoding="utf-8")):
        if isinstance(doc, dict) and doc.get("kind") == "Kustomization":
            docs.extend(_render_flux_doc_offline(doc, layers_file, root, env))
    proj_dir = root / "clusters" / env / "projects"
    if proj_dir.is_dir():
        for pf in sorted(os.listdir(proj_dir)):
            if pf.endswith((".yaml", ".yml")) and pf != "kustomization.yaml":
                filepath = proj_dir / pf
                for doc in yaml.safe_load_all(filepath.read_text(encoding="utf-8")):
                    if isinstance(doc, dict) and doc.get("kind") == "Kustomization":
                        docs.extend(_render_flux_doc_offline(doc, filepath, root, env))
    return docs


def _split_docs(docs):
    project_docs = []
    platform_docs = []
    for doc in docs:
        ns = preflight._doc_ns(doc)
        if ns and ns not in preflight.PLATFORM_NAMESPACES:
            project_docs.append(doc)
        else:
            platform_docs.append(doc)
    return project_docs, platform_docs


def _find(docs, kind, name, namespace=None):
    for doc in docs:
        if not isinstance(doc, dict):
            continue
        meta = doc.get("metadata") or {}
        if doc.get("kind") == kind and meta.get("name") == name:
            if namespace is None or preflight._doc_ns(doc) == namespace:
                return doc
    raise AssertionError(f"{namespace or '*'}/{kind}/{name} not found")


def _remove(docs, kind, name, namespace=None):
    return [
        d for d in docs
        if not (
            isinstance(d, dict)
            and d.get("kind") == kind
            and (d.get("metadata") or {}).get("name") == name
            and (namespace is None or preflight._doc_ns(d) == namespace)
        )
    ]


def _details(violations):
    return " | ".join(v["detail"] for v in violations)


class StatusPageContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.gke_docs = _render_env_offline("gke")
        cls.non_gke_docs = [
            d
            for d in copy.deepcopy(cls.gke_docs)
            if not (
                (d.get("metadata") or {}).get("name") in ("status-page", "status-page-data", "status-page-config", "status-page-policy", "status-page-reader")
                and (d.get("metadata") or {}).get("namespace") in ("platform", "proj-pn", "proj-health", "proj-blog")
            )
        ]

    def test_valid_gke_offline_render_passes(self):
        project_docs, platform_docs = _split_docs(self.gke_docs)
        self.assertEqual(preflight.check_edge_tls(project_docs, platform_docs), [])
        self.assertEqual(preflight.check_status_page_contract(self.gke_docs), [])
        self.assertEqual(render_invariants.check_status_page_pvc_prune("gke", self.gke_docs), [])
        netpol = _find(self.gke_docs, "NetworkPolicy", "status-page-policy", "platform")
        expected_rule = {
            "to": [{"ipBlock": {"cidr": "34.64.95.19/32"}}],
            "ports": [{"protocol": "TCP", "port": 443}],
        }
        self.assertIn(expected_rule, netpol["spec"]["egress"])
        base_netpol = Path(BASE_DIR) / "deploy" / "platform" / "status-page" / "network-policy.yaml"
        self.assertNotIn("34.64.95.19/32", base_netpol.read_text(encoding="utf-8"))

    def test_valid_non_gke_offline_render_passes_without_deployment(self):
        project_docs, platform_docs = _split_docs(self.non_gke_docs)
        self.assertFalse(any(d.get("kind") == "Deployment" and (d.get("metadata") or {}).get("name") == "status-page" for d in self.non_gke_docs))
        self.assertEqual(preflight.check_edge_tls(project_docs, platform_docs), [])
        self.assertEqual(preflight.check_status_page_contract(self.non_gke_docs), [])
        self.assertEqual(render_invariants.check_status_page_pvc_prune("other", self.non_gke_docs), [])

    def test_missing_service_account_and_automount_true_rejected(self):
        missing = _remove(copy.deepcopy(self.gke_docs), "ServiceAccount", "status-page", "platform")
        self.assertIn("ServiceAccount/status-page", _details(preflight.check_status_page_contract(missing)))

        docs = copy.deepcopy(self.gke_docs)
        sa = _find(docs, "ServiceAccount", "status-page", "platform")
        sa["automountServiceAccountToken"] = True
        self.assertIn("automountServiceAccountToken", _details(preflight.check_status_page_contract(docs)))

    def test_configmap_validation_rejections(self):
        missing = _remove(copy.deepcopy(self.gke_docs), "ConfigMap", "status-page-config", "platform")
        self.assertIn("ConfigMap/status-page-config", _details(preflight.check_status_page_contract(missing)))

        bad_json = copy.deepcopy(self.gke_docs)
        _find(bad_json, "ConfigMap", "status-page-config", "platform")["data"]["projects.json"] = "{broken"
        self.assertIn("not valid JSON", _details(preflight.check_status_page_contract(bad_json)))

        bad_ns = copy.deepcopy(self.gke_docs)
        cm = _find(bad_ns, "ConfigMap", "status-page-config", "platform")
        data = json.loads(cm["data"]["projects.json"])
        data[0]["namespace"] = "platform"
        cm["data"]["projects.json"] = json.dumps(data)
        self.assertIn("proj-", _details(preflight.check_status_page_contract(bad_ns)))

        stale_url = copy.deepcopy(self.gke_docs)
        cm = _find(stale_url, "ConfigMap", "status-page-config", "platform")
        data = json.loads(cm["data"]["projects.json"])
        data[0]["url"] = "https://pn.example.com"
        cm["data"]["projects.json"] = json.dumps(data)
        self.assertIn("example.com", _details(preflight.check_status_page_contract(stale_url)))

    def test_edge_tls_platform_and_project_hardening(self):
        uncovered = copy.deepcopy(self.gke_docs)
        _find(uncovered, "IngressRoute", "status-page", "platform")["spec"]["routes"][0]["match"] = "Host(`missing.nacfson.cloud`) && (Path(`/`) || Path(`/api/status`))"
        p, pl = _split_docs(uncovered)
        self.assertIn("no platform certificate", _details(preflight.check_edge_tls(p, pl)))

        secret_name = copy.deepcopy(self.gke_docs)
        _find(secret_name, "IngressRoute", "status-page", "platform")["spec"]["tls"] = {"secretName": "status-tls"}
        p, pl = _split_docs(secret_name)
        self.assertIn("tls: {}", _details(preflight.check_edge_tls(p, pl)))

        web_ep = copy.deepcopy(self.gke_docs)
        _find(web_ep, "IngressRoute", "status-page", "platform")["spec"]["entryPoints"] = ["web"]
        p, pl = _split_docs(web_ep)
        self.assertIn("websecure only", _details(preflight.check_edge_tls(p, pl)))

        host_regexp = copy.deepcopy(self.gke_docs)
        _find(host_regexp, "IngressRoute", "status-page", "platform")["spec"]["routes"][0]["match"] = "HostRegexp(`{sub:.+}.nacfson.cloud`)"
        p, pl = _split_docs(host_regexp)
        self.assertIn("Host()", _details(preflight.check_edge_tls(p, pl)))

        empty_platform_routes = copy.deepcopy(self.gke_docs)
        _find(empty_platform_routes, "IngressRoute", "status-page", "platform")["spec"]["routes"] = []
        p, pl = _split_docs(empty_platform_routes)
        self.assertIn("Host()", _details(preflight.check_edge_tls(p, pl)))

        empty_proj_routes = copy.deepcopy(self.gke_docs)
        proj_ir = next(d for d in empty_proj_routes if d.get("kind") == "IngressRoute" and preflight._doc_ns(d).startswith("proj-"))
        proj_ir["spec"]["routes"] = []
        p, pl = _split_docs(empty_proj_routes)
        self.assertIn("Host()", _details(preflight.check_edge_tls(p, pl)))

        spoofed_redirect = copy.deepcopy(self.gke_docs)
        redir = _find(spoofed_redirect, "IngressRoute", "http-to-https", "platform")
        redir["spec"]["entryPoints"] = ["websecure"]
        redir["spec"]["tls"] = {"secretName": "auth-tls"}
        p, pl = _split_docs(spoofed_redirect)
        self.assertIn("tls: {}", _details(preflight.check_edge_tls(p, pl)))

    def test_status_page_ingress_route_restrictions(self):
        cases = (
            ("bare_host", "Host(`status.nacfson.cloud`)", "only Host()"),
            ("path_prefix", "Host(`status.nacfson.cloud`) && PathPrefix(`/`)", "forbidden path"),
            ("healthz", "Host(`status.nacfson.cloud`) && (Path(`/`) || Path(`/healthz`))", "forbidden path"),
        )
        for label, match_expr, expected in cases:
            with self.subTest(label=label):
                docs = copy.deepcopy(self.gke_docs)
                _find(docs, "IngressRoute", "status-page", "platform")["spec"]["routes"][0]["match"] = match_expr
                self.assertIn(expected, _details(preflight.check_status_page_contract(docs)))

        no_strip = copy.deepcopy(self.gke_docs)
        _find(no_strip, "IngressRoute", "status-page", "platform")["spec"]["routes"][0]["middlewares"] = []
        self.assertIn("strip-forged-headers", _details(preflight.check_status_page_contract(no_strip)))

        with_fa = copy.deepcopy(self.gke_docs)
        _find(with_fa, "IngressRoute", "status-page", "platform")["spec"]["routes"][0]["middlewares"].append({"name": "forward-auth", "namespace": "platform"})
        self.assertIn("forward-auth", _details(preflight.check_status_page_contract(with_fa)))

        bad_svc = copy.deepcopy(self.gke_docs)
        _find(bad_svc, "IngressRoute", "status-page", "platform")["spec"]["routes"][0]["services"] = [{"name": "other", "port": 9090}]
        self.assertIn("port 8080", _details(preflight.check_status_page_contract(bad_svc)))

    def test_deployment_qos_and_security_restrictions(self):
        def mut(fn):
            docs = copy.deepcopy(self.gke_docs)
            fn(_find(docs, "Deployment", "status-page", "platform"))
            return _details(preflight.check_status_page_contract(docs))

        self.assertIn("Recreate", mut(lambda d: d["spec"].__setitem__("strategy", {"type": "RollingUpdate"})))
        self.assertIn("replicas", mut(lambda d: d["spec"].__setitem__("replicas", 2)))
        self.assertIn("CPU", mut(lambda d: d["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"].__setitem__("cpu", "20m")))
        self.assertIn("memory", mut(lambda d: d["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"].__setitem__("memory", "128Mi")))
        self.assertIn("CPU", mut(lambda d: d["spec"]["template"]["spec"]["containers"][0]["resources"]["requests"].__setitem__("cpu", "5m")))
        self.assertIn("digest", mut(lambda d: d["spec"]["template"]["spec"]["containers"][0].__setitem__("image", "ghcr.io/nacfson/status-page:v1.0.0")))
        self.assertIn("readOnlyRootFilesystem", mut(lambda d: d["spec"]["template"]["spec"]["containers"][0]["securityContext"].__setitem__("readOnlyRootFilesystem", False)))
        self.assertIn("/healthz", mut(lambda d: d["spec"]["template"]["spec"]["containers"][0]["livenessProbe"]["httpGet"].__setitem__("path", "/live")))
        self.assertIn("/readyz", mut(lambda d: d["spec"]["template"]["spec"]["containers"][0]["readinessProbe"]["httpGet"].__setitem__("path", "/ready")))
        self.assertIn("spot", mut(lambda d: d["spec"]["template"]["spec"].__setitem__("tolerations", [{"key": "cloud.google.com/gke-spot", "value": "true", "effect": "NoSchedule"}])))

    def test_pvc_prune_invariant_direct(self):
        missing = _remove(copy.deepcopy(self.gke_docs), "PersistentVolumeClaim", "status-page-data", "platform")
        self.assertTrue(render_invariants.check_status_page_pvc_prune("gke", missing))

        wrong_ns = copy.deepcopy(self.gke_docs)
        _find(wrong_ns, "PersistentVolumeClaim", "status-page-data", "platform")["metadata"]["namespace"] = "identity"
        self.assertTrue(render_invariants.check_status_page_pvc_prune("gke", wrong_ns))

        no_ann = copy.deepcopy(self.gke_docs)
        _find(no_ann, "PersistentVolumeClaim", "status-page-data", "platform")["metadata"]["annotations"] = {}
        self.assertTrue(render_invariants.check_status_page_pvc_prune("gke", no_ann))

        wrong_ann = copy.deepcopy(self.gke_docs)
        _find(wrong_ann, "PersistentVolumeClaim", "status-page-data", "platform")["metadata"]["annotations"]["kustomize.toolkit.fluxcd.io/prune"] = "enabled"
        self.assertTrue(render_invariants.check_status_page_pvc_prune("gke", wrong_ann))

        self.assertEqual(render_invariants.check_status_page_pvc_prune("other", self.non_gke_docs), [])

        unannotated_other = copy.deepcopy(self.non_gke_docs) + [{
            "apiVersion": "v1",
            "kind": "PersistentVolumeClaim",
            "metadata": {"name": "status-page-data", "namespace": "platform"},
        }]
        self.assertTrue(render_invariants.check_status_page_pvc_prune("other", unannotated_other))

    def test_network_policy_restrictions_and_public_slash32(self):
        missing = _remove(copy.deepcopy(self.gke_docs), "NetworkPolicy", "status-page-policy", "platform")
        self.assertIn("NetworkPolicy/status-page-policy", _details(preflight.check_status_page_contract(missing)))

        additive_match = copy.deepcopy(self.gke_docs) + [{
            "apiVersion": "networking.k8s.io/v1",
            "kind": "NetworkPolicy",
            "metadata": {"name": "extra-status-allow", "namespace": "platform"},
            "spec": {"podSelector": {"matchLabels": {"app.kubernetes.io/name": "status-page"}}},
        }]
        self.assertIn("additive NetworkPolicy", _details(preflight.check_status_page_contract(additive_match)))

        additive_all = copy.deepcopy(self.gke_docs) + [{
            "apiVersion": "networking.k8s.io/v1",
            "kind": "NetworkPolicy",
            "metadata": {"name": "allow-all-platform", "namespace": "platform"},
            "spec": {"podSelector": {}},
        }]
        self.assertIn("additive NetworkPolicy", _details(preflight.check_status_page_contract(additive_all)))

        cnp = copy.deepcopy(self.gke_docs) + [{
            "apiVersion": "cilium.io/v2",
            "kind": "CiliumNetworkPolicy",
            "metadata": {"name": "status-bypass", "namespace": "platform"},
            "spec": {},
        }]
        self.assertIn("CiliumNetworkPolicy", _details(preflight.check_status_page_contract(cnp)))

        kube_traefik = copy.deepcopy(self.gke_docs)
        _find(kube_traefik, "NetworkPolicy", "status-page-policy", "platform")["spec"]["ingress"][0]["from"].append({
            "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}},
            "podSelector": {"matchLabels": {"app.kubernetes.io/name": "traefik"}},
        })
        self.assertIn("kube-system/traefik", _details(preflight.check_status_page_contract(kube_traefik)))

        open_ingress = copy.deepcopy(self.gke_docs)
        _find(open_ingress, "NetworkPolicy", "status-page-policy", "platform")["spec"]["ingress"] = [{"ports": [{"protocol": "TCP", "port": 8080}]}]
        self.assertIn("explicit 'from'", _details(preflight.check_status_page_contract(open_ingress)))

        non_traefik = copy.deepcopy(self.gke_docs)
        _find(non_traefik, "NetworkPolicy", "status-page-policy", "platform")["spec"]["ingress"][0]["from"] = [{
            "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "platform"}},
            "podSelector": {"matchLabels": {"app.kubernetes.io/name": "other"}},
        }]
        self.assertIn("platform/traefik", _details(preflight.check_status_page_contract(non_traefik)))

        for bad_port in (8200, 8080, 5432, 80):
            with self.subTest(bad_port=bad_port):
                docs = copy.deepcopy(self.gke_docs)
                _find(docs, "NetworkPolicy", "status-page-policy", "platform")["spec"]["egress"][1]["ports"].append({"protocol": "TCP", "port": bad_port})
                self.assertIn("443/6443", _details(preflight.check_status_page_contract(docs)))

        for bad_cidr in ("0.0.0.0/0", "169.254.169.254/32", "34.64.0.0/24"):
            with self.subTest(bad_cidr=bad_cidr):
                docs = copy.deepcopy(self.gke_docs)
                _find(docs, "NetworkPolicy", "status-page-policy", "platform")["spec"]["egress"].append({
                    "to": [{"ipBlock": {"cidr": bad_cidr}}],
                    "ports": [{"protocol": "TCP", "port": 443}],
                })
                self.assertIn("prohibited", _details(preflight.check_status_page_contract(docs)))

        bad_ns_peer = copy.deepcopy(self.gke_docs)
        _find(bad_ns_peer, "NetworkPolicy", "status-page-policy", "platform")["spec"]["egress"].append({
            "to": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "vault"}}}],
            "ports": [{"protocol": "TCP", "port": 443}],
        })
        self.assertIn("portable DNS", _details(preflight.check_status_page_contract(bad_ns_peer)))

        public_32 = copy.deepcopy(self.gke_docs)
        _find(public_32, "NetworkPolicy", "status-page-policy", "platform")["spec"]["egress"].append({
            "to": [{"ipBlock": {"cidr": "34.64.10.20/32"}}],
            "ports": [{"protocol": "TCP", "port": 443}],
        })
        self.assertEqual(preflight.check_status_page_contract(public_32), [])

        endport_ingress = copy.deepcopy(self.gke_docs)
        _find(endport_ingress, "NetworkPolicy", "status-page-policy", "platform")["spec"]["ingress"][0]["ports"][0]["endPort"] = 8081
        self.assertIn("endPort", _details(preflight.check_status_page_contract(endport_ingress)))

        endport_dns = copy.deepcopy(self.gke_docs)
        _find(endport_dns, "NetworkPolicy", "status-page-policy", "platform")["spec"]["egress"][0]["ports"][0]["endPort"] = 65535
        self.assertIn("invalid port definition", _details(preflight.check_status_page_contract(endport_dns)))

        endport_rfc1918 = copy.deepcopy(self.gke_docs)
        _find(endport_rfc1918, "NetworkPolicy", "status-page-policy", "platform")["spec"]["egress"][1]["ports"][0]["endPort"] = 65535
        self.assertIn("invalid port definition", _details(preflight.check_status_page_contract(endport_rfc1918)))

    def test_deployment_and_service_selector_label_binding(self):
        detached = copy.deepcopy(self.gke_docs)
        dep = _find(detached, "Deployment", "status-page", "platform")
        dep["spec"]["selector"]["matchLabels"]["app.kubernetes.io/name"] = "detached"
        dep["spec"]["template"]["metadata"]["labels"]["app.kubernetes.io/name"] = "detached"
        _find(detached, "Service", "status-page", "platform")["spec"]["selector"]["app.kubernetes.io/name"] = "detached"
        details = _details(preflight.check_status_page_contract(detached))
        self.assertIn("pod template labels", details)
        self.assertIn("spec.selector.matchLabels", details)
        self.assertIn("Service/status-page spec.selector", details)

        missing_tmpl_labels = copy.deepcopy(self.gke_docs)
        del _find(missing_tmpl_labels, "Deployment", "status-page", "platform")["spec"]["template"]["metadata"]["labels"]
        self.assertIn("pod template labels", _details(preflight.check_status_page_contract(missing_tmpl_labels)))

        bad_svc_sel = copy.deepcopy(self.gke_docs)
        _find(bad_svc_sel, "Service", "status-page", "platform")["spec"]["selector"]["app.kubernetes.io/name"] = "other"
        self.assertIn("Service/status-page spec.selector", _details(preflight.check_status_page_contract(bad_svc_sel)))

    def test_rbac_restrictions(self):
        crb = copy.deepcopy(self.gke_docs) + [{
            "apiVersion": "rbac.authorization.k8s.io/v1",
            "kind": "ClusterRoleBinding",
            "metadata": {"name": "status-page-all"},
            "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": "view"},
            "subjects": [{"kind": "ServiceAccount", "name": "status-page", "namespace": "platform"}],
        }]
        self.assertIn("ClusterRoleBinding", _details(preflight.check_status_page_contract(crb)))

        platform_rb = copy.deepcopy(self.gke_docs) + [{
            "apiVersion": "rbac.authorization.k8s.io/v1",
            "kind": "RoleBinding",
            "metadata": {"name": "bad-rb", "namespace": "platform"},
            "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": "x"},
            "subjects": [{"kind": "ServiceAccount", "name": "status-page", "namespace": "platform"}],
        }]
        self.assertIn("proj-*", _details(preflight.check_status_page_contract(platform_rb)))

        cluster_role_ref = copy.deepcopy(self.gke_docs)
        _find(cluster_role_ref, "RoleBinding", "status-page-pod-reader", "proj-pn")["roleRef"] = {
            "apiGroup": "rbac.authorization.k8s.io",
            "kind": "ClusterRole",
            "name": "view",
        }
        self.assertIn("same-namespace Role", _details(preflight.check_status_page_contract(cluster_role_ref)))

        wrong_api_group = copy.deepcopy(self.gke_docs)
        _find(wrong_api_group, "RoleBinding", "status-page-pod-reader", "proj-pn")["roleRef"]["apiGroup"] = "custom.example.io"
        self.assertIn("same-namespace Role", _details(preflight.check_status_page_contract(wrong_api_group)))

        for bad_rule in (
            {"apiGroups": [""], "resources": ["pods"], "verbs": []},
            {"apiGroups": [""], "resources": ["pods"], "verbs": ["get", "watch"]},
            {"apiGroups": [""], "resources": ["pods"], "verbs": ["get", "delete"]},
            {"apiGroups": [""], "resources": ["secrets"], "verbs": ["get"]},
            {"apiGroups": [""], "resources": ["configmaps"], "verbs": ["list"]},
        ):
            with self.subTest(bad_rule=bad_rule):
                docs = copy.deepcopy(self.gke_docs)
                _find(docs, "Role", "status-page-pod-reader", "proj-pn")["rules"] = [bad_rule]
                self.assertIn("status-page Role", _details(preflight.check_status_page_contract(docs)))

        missing_rb = _remove(copy.deepcopy(self.gke_docs), "RoleBinding", "status-page-pod-reader", "proj-blog")
        self.assertIn("proj-blog", _details(preflight.check_status_page_contract(missing_rb)))

        for group_name in ("system:authenticated", "system:serviceaccounts", "system:serviceaccounts:platform"):
            for api_group in ("rbac.authorization.k8s.io", None):
                with self.subTest(crb_group=group_name, api_group=api_group):
                    subj = {"kind": "Group", "name": group_name}
                    if api_group is not None:
                        subj["apiGroup"] = api_group
                    docs = copy.deepcopy(self.gke_docs) + [{
                        "apiVersion": "rbac.authorization.k8s.io/v1",
                        "kind": "ClusterRoleBinding",
                        "metadata": {"name": "sa-group-all"},
                        "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": "view"},
                        "subjects": [subj],
                    }]
                    self.assertIn("ClusterRoleBinding", _details(preflight.check_status_page_contract(docs)))

                with self.subTest(rb_group=group_name, api_group=api_group):
                    subj = {"kind": "Group", "name": group_name}
                    if api_group is not None:
                        subj["apiGroup"] = api_group
                    docs = copy.deepcopy(self.gke_docs) + [{
                        "apiVersion": "rbac.authorization.k8s.io/v1",
                        "kind": "RoleBinding",
                        "metadata": {"name": "sa-group-rb", "namespace": "proj-pn"},
                        "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": "status-page-pod-reader"},
                        "subjects": [subj],
                    }]
                    self.assertIn(group_name, _details(preflight.check_status_page_contract(docs)))


if __name__ == "__main__":
    unittest.main()
