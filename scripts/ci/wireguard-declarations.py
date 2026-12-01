#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
import binascii
import ipaddress
import json
import re
import sys
from pathlib import Path

import yaml

DEFAULT_ROOT = Path(__file__).resolve().parents[2]
DECLARATIONS = Path("infra/wireguard/peers.yaml")
KAFKA_CLUSTER = Path("infra/kafka/cluster.yaml")
OCI_LINK_KUSTOMIZATION = Path("clusters/gke/oci-link/kustomization.yaml")
WG_PEERS_OUT = Path("clusters/gke/oci-link/wg-peers.json")
ANSIBLE_OUT = Path("infra/oci/ansible/group_vars/all/wireguard.generated.yml")

VCN_NET = ipaddress.ip_network("10.200.0.0/24")
GKE_SLOT_NET = ipaddress.ip_network("10.201.0.0/28")
OPERATOR_NET = ipaddress.ip_network("10.201.1.0/28")
FORBIDDEN_KEY_FIELDS = frozenset({"private_key", "privatekey", "preshared_key", "presharedkey", "secret"})
ALLOWED_BROKER_ROLES = frozenset({"kafka", "obs_ui", "obs_store"})
ROLE_OPERATOR_PORTS = {"obs_ui": [3000]}
OPERATOR_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,62}$")
BROKER_NAME_RE = re.compile(r"^broker-\d+$")


class WireGuardDeclarationError(Exception):
    pass


def _reject_forbidden_fields(obj: object, where: str) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k).lower()
            if kl in FORBIDDEN_KEY_FIELDS or "private" in kl:
                raise WireGuardDeclarationError(f"{where}.{k}: forbidden key field")
            _reject_forbidden_fields(v, f"{where}.{k}")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _reject_forbidden_fields(item, f"{where}[{idx}]")


def validate_wg_public_key(value: object, where: str) -> str:
    if not isinstance(value, str) or not value:
        raise WireGuardDeclarationError(f"{where}: public_key must be a non-empty string")
    try:
        raw = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise WireGuardDeclarationError(f"{where}: invalid base64 public_key: {exc}") from exc
    if len(raw) != 32:
        raise WireGuardDeclarationError(f"{where}: public_key must decode to 32 bytes, got {len(raw)}")
    if base64.b64encode(raw).decode("ascii") != value:
        raise WireGuardDeclarationError(f"{where}: public_key is not canonical base64")
    return value


def _parse_pool_slots(root: Path) -> list[int]:
    kust_path = root / OCI_LINK_KUSTOMIZATION
    if not kust_path.exists():
        raise WireGuardDeclarationError(f"missing {OCI_LINK_KUSTOMIZATION}")
    kust = yaml.safe_load(kust_path.read_text(encoding="utf-8"))
    for gen in kust.get("configMapGenerator", []):
        if gen.get("name") == "wg-slot-pool":
            for lit in gen.get("literals", []):
                if isinstance(lit, str) and lit.startswith("slots="):
                    raw_slots = [s.strip() for s in lit.split("=", 1)[1].split(",") if s.strip()]
                    return sorted({int(s) for s in raw_slots})
    raise WireGuardDeclarationError(f"{OCI_LINK_KUSTOMIZATION}: missing wg-slot-pool slots= literal")


def _load_declared_brokers(root: Path) -> dict[str, dict]:
    cluster_path = root / KAFKA_CLUSTER
    if not cluster_path.exists():
        raise WireGuardDeclarationError(f"missing {KAFKA_CLUSTER}")
    cluster = yaml.safe_load(cluster_path.read_text(encoding="utf-8"))
    nodes = sorted(cluster.get("nodes", []), key=lambda n: int(n["node_id"]))
    brokers: dict[str, dict] = {}
    broker_idx = 0
    for node in nodes:
        if "broker" in node.get("roles", []):
            broker_idx += 1
            brokers[f"broker-{broker_idx}"] = {
                "vm": str(node["name"]),
                "address": f"{node['address']}/32",
            }
    return brokers


def validate_doc(root: Path, doc: object) -> dict:
    if not isinstance(doc, dict):
        raise WireGuardDeclarationError(f"{DECLARATIONS}: top-level must be a mapping")
    _reject_forbidden_fields(doc, str(DECLARATIONS))

    if doc.get("schema") != 1:
        raise WireGuardDeclarationError(f"{DECLARATIONS}.schema: must be 1")
    port = doc.get("wireguard_port")
    if port != 51820:
        raise WireGuardDeclarationError(f"{DECLARATIONS}.wireguard_port: must be 51820")

    seen_keys: set[str] = set()
    seen_ips: set[str] = set()

    cluster_brokers = _load_declared_brokers(root)
    raw_brokers = doc.get("brokers")
    if not isinstance(raw_brokers, list):
        raise WireGuardDeclarationError(f"{DECLARATIONS}.brokers: must be a list")

    broker_names: list[str] = []
    seen_endpoints: set[str] = set()
    obs_ui_hosts: list[str] = []
    validated_brokers: list[dict] = []

    for idx, b in enumerate(raw_brokers):
        where = f"{DECLARATIONS}.brokers[{idx}]"
        if not isinstance(b, dict):
            raise WireGuardDeclarationError(f"{where}: must be a mapping")
        name = b.get("name")
        if not isinstance(name, str) or not BROKER_NAME_RE.match(name):
            raise WireGuardDeclarationError(f"{where}.name: invalid broker name {name!r}")
        if name not in cluster_brokers:
            raise WireGuardDeclarationError(f"{where}.name: {name!r} not in {KAFKA_CLUSTER} brokers")
        broker_names.append(name)

        expected = cluster_brokers[name]
        if b.get("vm") != expected["vm"]:
            raise WireGuardDeclarationError(f"{where}.vm: expected {expected['vm']!r}, got {b.get('vm')!r}")
        if b.get("address") != expected["address"]:
            raise WireGuardDeclarationError(f"{where}.address: expected {expected['address']!r}, got {b.get('address')!r}")

        addr_net = ipaddress.ip_network(b["address"], strict=True)
        if addr_net.prefixlen != 32 or not addr_net.subnet_of(VCN_NET):
            raise WireGuardDeclarationError(f"{where}.address: must be a /32 inside {VCN_NET}")
        if b["address"] in seen_ips:
            raise WireGuardDeclarationError(f"{where}.address: duplicate address {b['address']}")
        seen_ips.add(b["address"])

        endpoint = b.get("endpoint")
        if not isinstance(endpoint, str) or ":" not in endpoint:
            raise WireGuardDeclarationError(f"{where}.endpoint: invalid endpoint {endpoint!r}")
        host_str, port_str = endpoint.rsplit(":", 1)
        try:
            host_ip = ipaddress.ip_address(host_str)
            ep_port = int(port_str)
        except ValueError as exc:
            raise WireGuardDeclarationError(f"{where}.endpoint: invalid endpoint {endpoint!r}") from exc
        if host_ip.version != 4 or str(host_ip) != host_str or ep_port != port:
            raise WireGuardDeclarationError(f"{where}.endpoint: must be IPv4:{port}")
        if endpoint in seen_endpoints:
            raise WireGuardDeclarationError(f"{where}.endpoint: duplicate endpoint {endpoint}")
        seen_endpoints.add(endpoint)

        roles = b.get("roles")
        if not isinstance(roles, list) or not all(isinstance(r, str) for r in roles):
            raise WireGuardDeclarationError(f"{where}.roles: must be a list of strings")
        role_set = set(roles)
        if not role_set.issubset(ALLOWED_BROKER_ROLES):
            raise WireGuardDeclarationError(f"{where}.roles: unknown roles {sorted(role_set - ALLOWED_BROKER_ROLES)}")
        if "kafka" not in role_set:
            raise WireGuardDeclarationError(f"{where}.roles: must include 'kafka'")
        if "obs_ui" in role_set:
            obs_ui_hosts.append(expected["vm"])

        pub = validate_wg_public_key(b.get("public_key"), where)
        if pub in seen_keys:
            raise WireGuardDeclarationError(f"{where}.public_key: duplicate public_key")
        seen_keys.add(pub)

        validated_brokers.append({
            "name": name,
            "vm": expected["vm"],
            "roles": list(roles),
            "endpoint": endpoint,
            "address": expected["address"],
            "public_key": pub,
        })

    if sorted(broker_names) != sorted(cluster_brokers.keys()) or len(broker_names) != len(cluster_brokers):
        raise WireGuardDeclarationError(f"{DECLARATIONS}.brokers: must match {sorted(cluster_brokers.keys())} 1:1")
    if len(obs_ui_hosts) > 1:
        raise WireGuardDeclarationError(f"{DECLARATIONS}.brokers: at most one broker may hold 'obs_ui', got {obs_ui_hosts}")

    raw_slots = doc.get("gke_slots")
    if not isinstance(raw_slots, list):
        raise WireGuardDeclarationError(f"{DECLARATIONS}.gke_slots: must be a list")
    slot_nums: list[int] = []
    validated_slots: list[dict] = []
    for idx, s in enumerate(raw_slots):
        where = f"{DECLARATIONS}.gke_slots[{idx}]"
        if not isinstance(s, dict):
            raise WireGuardDeclarationError(f"{where}: must be a mapping")
        slot = s.get("slot")
        if not isinstance(slot, int) or isinstance(slot, bool) or not (0 <= slot <= 13):
            raise WireGuardDeclarationError(f"{where}.slot: must be integer 0..13")
        if slot in slot_nums:
            raise WireGuardDeclarationError(f"{where}.slot: duplicate slot {slot}")
        slot_nums.append(slot)
        slot_cidr = f"10.201.0.{slot + 1}/32"
        slot_net = ipaddress.ip_network(slot_cidr, strict=True)
        if not slot_net.subnet_of(GKE_SLOT_NET) or slot_cidr in seen_ips:
            raise WireGuardDeclarationError(f"{where}: derived address {slot_cidr} invalid or duplicated")
        seen_ips.add(slot_cidr)
        pub = validate_wg_public_key(s.get("public_key"), where)
        if pub in seen_keys:
            raise WireGuardDeclarationError(f"{where}.public_key: duplicate public_key")
        seen_keys.add(pub)
        validated_slots.append({"slot": slot, "public_key": pub})

    if slot_nums != sorted(slot_nums):
        raise WireGuardDeclarationError(f"{DECLARATIONS}.gke_slots: slots must be sorted ascending")
    expected_pool = _parse_pool_slots(root)
    if slot_nums != expected_pool:
        raise WireGuardDeclarationError(
            f"{DECLARATIONS}.gke_slots {slot_nums} != {OCI_LINK_KUSTOMIZATION} wg-slot-pool {expected_pool}"
        )

    raw_ops = doc.get("operators", [])
    if not isinstance(raw_ops, list):
        raise WireGuardDeclarationError(f"{DECLARATIONS}.operators: must be a list")
    seen_op_names: set[str] = set()
    validated_ops: list[dict] = []
    for idx, op in enumerate(raw_ops):
        where = f"{DECLARATIONS}.operators[{idx}]"
        if not isinstance(op, dict):
            raise WireGuardDeclarationError(f"{where}: must be a mapping")
        name = op.get("name")
        if not isinstance(name, str) or not OPERATOR_NAME_RE.match(name):
            raise WireGuardDeclarationError(f"{where}.name: invalid operator name {name!r}")
        if name in seen_op_names:
            raise WireGuardDeclarationError(f"{where}.name: duplicate operator {name!r}")
        seen_op_names.add(name)

        addr = op.get("address")
        if not isinstance(addr, str):
            raise WireGuardDeclarationError(f"{where}.address: must be a string")
        try:
            op_net = ipaddress.ip_network(addr, strict=True)
        except ValueError as exc:
            raise WireGuardDeclarationError(f"{where}.address: invalid CIDR {addr!r}") from exc
        if op_net.prefixlen != 32 or not op_net.subnet_of(OPERATOR_NET):
            raise WireGuardDeclarationError(f"{where}.address: must be /32 inside {OPERATOR_NET}")
        host_addr = op_net.network_address
        if host_addr == OPERATOR_NET.network_address or host_addr == OPERATOR_NET.broadcast_address:
            raise WireGuardDeclarationError(f"{where}.address: cannot use network or broadcast address {addr}")
        if addr in seen_ips:
            raise WireGuardDeclarationError(f"{where}.address: duplicate address {addr}")
        seen_ips.add(addr)

        pub = validate_wg_public_key(op.get("public_key"), where)
        if pub in seen_keys:
            raise WireGuardDeclarationError(f"{where}.public_key: duplicate public_key")
        seen_keys.add(pub)
        validated_ops.append({"name": name, "address": addr, "public_key": pub})

    if validated_ops and not obs_ui_hosts:
        raise WireGuardDeclarationError(f"{DECLARATIONS}.operators: non-empty operators requires a broker with role 'obs_ui'")

    return {
        "schema": 1,
        "wireguard_port": port,
        "brokers": validated_brokers,
        "gke_slots": validated_slots,
        "operators": validated_ops,
    }


def load_and_validate(root: Path) -> dict:
    decl_path = root / DECLARATIONS
    if not decl_path.exists():
        raise WireGuardDeclarationError(f"missing {DECLARATIONS}")
    doc = yaml.safe_load(decl_path.read_text(encoding="utf-8"))
    return validate_doc(root, doc)


class IndentedSafeDumper(yaml.SafeDumper):
    def increase_indent(self, flow: bool = False, indentless: bool = False) -> None:
        return super().increase_indent(flow, False)


def render_wg_peers_json(doc: dict) -> str:
    rows = []
    for b in doc["brokers"]:
        entry = {
            "name": b["name"],
            "publicKey": b["public_key"],
            "endpoint": b["endpoint"],
            "address": b["address"],
        }
        rows.append("  " + json.dumps(entry, separators=(", ", ": ")))
    return "[\n" + ",\n".join(rows) + "\n]\n"


def render_ansible_yml(doc: dict) -> str:
    obs_ui_hosts = sorted(b["vm"] for b in doc["brokers"] if "obs_ui" in b["roles"])
    ports_by_host: dict[str, list[int]] = {}
    for b in doc["brokers"]:
        ports: set[int] = set()
        for role in b["roles"]:
            ports.update(ROLE_OPERATOR_PORTS.get(role, ()))
        if ports:
            ports_by_host[b["vm"]] = sorted(ports)

    payload = {
        "wireguard_port": doc["wireguard_port"],
        "wireguard_slots": [{"slot": s["slot"], "public_key": s["public_key"]} for s in doc["gke_slots"]],
        "operator_wireguard_peers": [
            {"name": op["name"], "address": op["address"], "public_key": op["public_key"]}
            for op in doc["operators"]
        ],
        "wireguard_obs_ui_hosts": obs_ui_hosts,
        "wireguard_operator_ports_by_host": ports_by_host,
    }
    return yaml.dump(payload, Dumper=IndentedSafeDumper, sort_keys=False)


def render_targets(root: Path, target: str) -> list[Path]:
    doc = load_and_validate(root)
    written: list[Path] = []
    if target in ("all", "gke"):
        gke_path = root / WG_PEERS_OUT
        gke_path.parent.mkdir(parents=True, exist_ok=True)
        gke_path.write_text(render_wg_peers_json(doc), encoding="utf-8")
        written.append(WG_PEERS_OUT)
    if target in ("all", "ansible"):
        ans_path = root / ANSIBLE_OUT
        ans_path.parent.mkdir(parents=True, exist_ok=True)
        ans_path.write_text(render_ansible_yml(doc), encoding="utf-8")
        written.append(ANSIBLE_OUT)
    return written


def check_all(root: Path) -> tuple[int, int, int]:
    doc = load_and_validate(root)
    expected_gke = render_wg_peers_json(doc)
    gke_path = root / WG_PEERS_OUT
    if not gke_path.exists() or gke_path.read_text(encoding="utf-8") != expected_gke:
        raise WireGuardDeclarationError(f"{WG_PEERS_OUT} is missing or out of date; run wireguard-declarations.py render")

    expected_ans = render_ansible_yml(doc)
    ans_path = root / ANSIBLE_OUT
    if not ans_path.exists() or ans_path.read_text(encoding="utf-8") != expected_ans:
        raise WireGuardDeclarationError(f"{ANSIBLE_OUT} is missing or out of date; run wireguard-declarations.py render")

    return len(doc["brokers"]), len(doc["gke_slots"]), len(doc["operators"])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="wireguard-declarations.py")
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_render = sub.add_parser("render")
    p_render.add_argument("--target", choices=("all", "gke", "ansible"), default="all")
    sub.add_parser("check")

    args = parser.parse_args(argv)
    try:
        if args.cmd == "render":
            written = render_targets(args.root, args.target)
            for p in written:
                print(f"rendered {p}")
            return 0
        brokers, slots, ops = check_all(args.root)
        print(f"wireguard declarations: {brokers} brokers, {slots} gke slots, {ops} operators OK")
        return 0
    except WireGuardDeclarationError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
