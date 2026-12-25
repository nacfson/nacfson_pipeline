import json
import unittest
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
DASHBOARD_PATH = REPO_ROOT / "grafana" / "dashboards" / "network-egress-analytics.json"
DATASOURCES_TEMPLATE = REPO_ROOT / "infra" / "oci" / "ansible" / "roles" / "grafana" / "templates" / "datasources.yaml.j2"
GRAFANA_DEFAULTS = REPO_ROOT / "infra" / "oci" / "ansible" / "roles" / "grafana" / "defaults" / "main.yml"
GRAFANA_TASKS = REPO_ROOT / "infra" / "oci" / "ansible" / "roles" / "grafana" / "tasks" / "main.yml"

EXPECTED_PANELS = [
    (
        "Server Egress Throughput",
        "Bps",
        ['sum by (service) (rate(traefik_service_responses_bytes_total{service=~"$service"}[1m]))'],
    ),
    (
        "Server Ingress Throughput",
        "Bps",
        ['sum by (service) (rate(traefik_service_requests_bytes_total{service=~"$service"}[1m]))'],
    ),
    (
        "RPS by Service & Status Code",
        "reqps",
        ['sum by (service, code) (rate(traefik_service_requests_total{service=~"$service"}[1m]))'],
    ),
    (
        "Server Latency (p50 / p95 / p99)",
        "s",
        [
            'histogram_quantile(0.50, sum by (le, service) (rate(traefik_service_request_duration_seconds_bucket{service=~"$service"}[1m])))',
            'histogram_quantile(0.95, sum by (le, service) (rate(traefik_service_request_duration_seconds_bucket{service=~"$service"}[1m])))',
            'histogram_quantile(0.99, sum by (le, service) (rate(traefik_service_request_duration_seconds_bucket{service=~"$service"}[1m])))',
        ],
    ),
    (
        "Active Edge Connections",
        "short",
        ["sum by (entrypoint, protocol) (traefik_entrypoint_open_connections)"],
    ),
    (
        "Avg Egress Bytes / Request",
        "bytes",
        [
            'sum by (service) (rate(traefik_service_responses_bytes_total{service=~"$service"}[1m])) / clamp_min(sum by (service) (rate(traefik_service_requests_total{service=~"$service"}[1m])), 1e-6)'
        ],
    ),
]


def render_datasources() -> dict:
    defaults = yaml.safe_load(GRAFANA_DEFAULTS.read_text(encoding="utf-8"))
    text = DATASOURCES_TEMPLATE.read_text(encoding="utf-8")
    replacements = {
        "{{ grafana_loki_url }}": defaults["grafana_loki_url"],
        "{{ grafana_victoriametrics_url }}": defaults["grafana_victoriametrics_url"],
        "{{ '$__file{' ~ grafana_tls_dir ~ '/ca.crt}' }}": "$__file{/etc/grafana/tls/ca.crt}",
        "{{ '$__file{' ~ grafana_tls_dir ~ '/' ~ grafana_identity ~ '.crt}' }}": "$__file{/etc/grafana/tls/grafana-a1-1.crt}",
        "{{ '$__file{' ~ grafana_tls_dir ~ '/' ~ grafana_identity ~ '.key}' }}": "$__file{/etc/grafana/tls/grafana-a1-1.key}",
    }
    for src, dst in replacements.items():
        text = text.replace(src, dst)
    return yaml.safe_load(text)


class NetworkEgressDashboardTests(unittest.TestCase):
    def test_dashboard_metadata_and_templating(self):
        doc = json.loads(DASHBOARD_PATH.read_text(encoding="utf-8"))
        self.assertEqual(doc["uid"], "network-egress-analytics")
        self.assertEqual(doc["title"], "Network Egress & Spike Capacity")
        self.assertIs(doc["editable"], False)
        self.assertEqual(doc["timezone"], "utc")
        self.assertEqual(doc["time"], {"from": "now-1h", "to": "now"})

        variables = doc["templating"]["list"]
        self.assertEqual(len(variables), 1)
        svc = variables[0]
        self.assertEqual(svc["name"], "service")
        self.assertTrue(svc["multi"])
        self.assertTrue(svc["includeAll"])
        self.assertEqual(svc["datasource"], {"type": "prometheus", "uid": "victoriametrics-a1-2"})
        query_val = svc["query"]["query"] if isinstance(svc["query"], dict) else svc["query"]
        self.assertEqual(query_val, "label_values(traefik_service_requests_total, service)")

    def test_dashboard_panels_and_promql(self):
        doc = json.loads(DASHBOARD_PATH.read_text(encoding="utf-8"))
        panels = doc["panels"]
        self.assertEqual(len(panels), 6)
        for panel, (title, unit, exprs) in zip(panels, EXPECTED_PANELS):
            self.assertEqual(panel["title"], title)
            self.assertEqual(panel["datasource"], {"type": "prometheus", "uid": "victoriametrics-a1-2"})
            self.assertEqual(panel["fieldConfig"]["defaults"]["unit"], unit)
            actual_exprs = [t["expr"] for t in panel["targets"]]
            self.assertEqual(actual_exprs, exprs)
            for target in panel["targets"]:
                self.assertEqual(target["datasource"], {"type": "prometheus", "uid": "victoriametrics-a1-2"})

    def test_victoriametrics_datasource_provisioning_and_no_hardcoded_secrets(self):
        rendered = render_datasources()
        by_uid = {ds["uid"]: ds for ds in rendered["datasources"]}
        self.assertIn("victoriametrics-a1-2", by_uid)
        vm = by_uid["victoriametrics-a1-2"]
        self.assertEqual(vm["name"], "Prometheus (VictoriaMetrics)")
        self.assertEqual(vm["type"], "prometheus")
        self.assertEqual(vm["url"], "https://10.200.0.12:8428")
        self.assertIs(vm["editable"], False)
        self.assertIs(vm["jsonData"]["tlsAuth"], True)
        self.assertIs(vm["jsonData"]["tlsAuthWithCACert"], True)
        self.assertIs(vm["jsonData"]["tlsSkipVerify"], False)
        self.assertEqual(vm["secureJsonData"]["tlsCACert"], "$__file{/etc/grafana/tls/ca.crt}")
        self.assertEqual(vm["secureJsonData"]["tlsClientCert"], "$__file{/etc/grafana/tls/grafana-a1-1.crt}")
        self.assertEqual(vm["secureJsonData"]["tlsClientKey"], "$__file{/etc/grafana/tls/grafana-a1-1.key}")

        raw_ds = DATASOURCES_TEMPLATE.read_text(encoding="utf-8")
        raw_dash = DASHBOARD_PATH.read_text(encoding="utf-8")
        for text in (raw_ds, raw_dash):
            self.assertNotIn("BEGIN PRIVATE KEY", text)
            self.assertNotIn("BEGIN CERTIFICATE", text)
            self.assertNotIn("password", text.lower())
            self.assertNotIn("secret", text.lower())

        tasks_text = GRAFANA_TASKS.read_text(encoding="utf-8")
        self.assertIn("network-egress-analytics.json", tasks_text)


if __name__ == "__main__":
    unittest.main()
