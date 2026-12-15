#!/usr/bin/env python3

import importlib.util
import os
import unittest

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_spec = importlib.util.spec_from_file_location(
    "render_invariants", os.path.join(BASE_DIR, "scripts", "ci", "render-invariants.py"))
render_invariants = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(render_invariants)


def traefik_service(**overrides):
    svc = {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": {
            "name": "traefik",
            "namespace": "platform",
            "annotations": {"kustomize.toolkit.fluxcd.io/force": "enabled"},
        },
        "spec": {
            "type": "ClusterIP",
            "ports": [{"name": "web", "port": 80, "targetPort": 8000}],
        },
    }
    for key, value in overrides.items():
        section, field = key.split("__")
        if value is None:
            svc[section].pop(field, None)
        else:
            svc[section][field] = value
    return svc


def traefik_deployment(host_ports=(80, 443)):
    ports = [
        {"name": "web", "containerPort": 8000},
        {"name": "websecure", "containerPort": 8443},
        {"name": "ping", "containerPort": 8082},
    ]
    for port, hp in zip(ports, host_ports):
        if hp is not None:
            port["hostPort"] = hp
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": "traefik", "namespace": "platform"},
        "spec": {"template": {"spec": {"containers": [{"name": "traefik", "ports": ports}]}}},
    }


def kubeip_daemonset(host_port=None):
    port = {"name": "metrics", "containerPort": 8080}
    if host_port is not None:
        port["hostPort"] = host_port
    return {
        "apiVersion": "apps/v1",
        "kind": "DaemonSet",
        "metadata": {"name": "kubeip", "namespace": "platform"},
        "spec": {"template": {"spec": {"containers": [{"name": "kubeip-agent", "ports": [port]}]}}},
    }


def service(name, ns, svc_type):
    return {"kind": "Service", "metadata": {"name": name, "namespace": ns}, "spec": {"type": svc_type}}


class GkeEdgeInvariantTests(unittest.TestCase):
    check = staticmethod(render_invariants.check_gke_edge)

    def test_valid_edge_passes(self):
        self.assertEqual(self.check([traefik_service(), traefik_deployment(), kubeip_daemonset()]), [])

    def test_missing_traefik_service_deployment_or_kubeip(self):
        self.assertTrue(self.check([traefik_deployment(), kubeip_daemonset()]))
        self.assertTrue(self.check([traefik_service(), kubeip_daemonset()]))
        self.assertTrue(self.check([traefik_service(), traefik_deployment()]))

    def test_loadbalancer_rejected_for_traefik_and_any_service(self):
        errs_traefik = self.check([traefik_service(spec__type="LoadBalancer"), traefik_deployment(), kubeip_daemonset()])
        self.assertTrue(any("LoadBalancer" in e for e in errs_traefik), errs_traefik)
        errs_other = self.check([traefik_service(), traefik_deployment(), kubeip_daemonset(), service("extra", "platform", "LoadBalancer")])
        self.assertTrue(any("platform/extra" in e for e in errs_other), errs_other)

    def test_lb_fields_or_annotations_rejected_on_traefik(self):
        for overrides in (
            {"spec__loadBalancerClass": "networking.gke.io/l4-regional-external"},
            {"spec__externalTrafficPolicy": "Local"},
            {"metadata__annotations": {"kustomize.toolkit.fluxcd.io/force": "enabled", "networking.gke.io/load-balancer-ip-addresses": "gke-ingress-ip"}},
        ):
            with self.subTest(overrides=overrides):
                self.assertTrue(self.check([traefik_service(**overrides), traefik_deployment(), kubeip_daemonset()]))

    def test_missing_force_annotation_rejected(self):
        for value in ({}, {"kustomize.toolkit.fluxcd.io/force": "false"}):
            with self.subTest(value=value):
                self.assertTrue(self.check([traefik_service(metadata__annotations=value), traefik_deployment(), kubeip_daemonset()]))

    def test_traefik_requires_exact_host_ports(self):
        for ports in ((), (80,), (80, 8443)):
            with self.subTest(ports=ports):
                self.assertTrue(self.check([traefik_service(), traefik_deployment(host_ports=ports), kubeip_daemonset()]))

    def test_non_traefik_host_port_rejected(self):
        errors = self.check([traefik_service(), traefik_deployment(), kubeip_daemonset(host_port=8080)])
        self.assertTrue(any("hostPort" in e for e in errors), errors)

    def test_host_network_rejected(self):
        dep = traefik_deployment()
        dep["spec"]["template"]["spec"]["hostNetwork"] = True
        errors = self.check([traefik_service(), dep, kubeip_daemonset()])
        self.assertTrue(any("hostNetwork" in e for e in errors), errors)

    def test_node_port_rejected_anywhere(self):
        errors = self.check([traefik_service(), traefik_deployment(), kubeip_daemonset(), service("x", "platform", "NodePort")])
        self.assertTrue(any("NodePort" in e for e in errors), errors)


if __name__ == "__main__":
    unittest.main()
