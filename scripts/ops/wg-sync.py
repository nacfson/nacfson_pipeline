#!/usr/bin/env python3
from __future__ import annotations

import argparse
from collections.abc import Callable
from datetime import datetime, timezone
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

DEFAULT_ROOT = Path(__file__).resolve().parents[2]
SLOT_KEY_RE = re.compile(r"^slot-(\d+)\.pub$")


def _load_decl_module():
    mod_path = Path(__file__).resolve().parents[1] / "ci" / "wireguard-declarations.py"
    spec = importlib.util.spec_from_file_location("wireguard_declarations", mod_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {mod_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


DECL = _load_decl_module()


class SyncError(Exception):
    pass


def _run(cmd: list[str], cwd: Path | None = None, stdin_text: str | None = None) -> str:
    try:
        res = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            input=stdin_text,
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as exc:
        raise SyncError(f"required command not found: {cmd[0]}") from exc
    if res.returncode != 0:
        detail = (res.stderr or res.stdout).strip()
        raise SyncError(f"command {' '.join(cmd)} failed ({res.returncode}): {detail}")
    return res.stdout


def _read_peers_yaml(root: Path) -> dict:
    path = root / DECL.DECLARATIONS
    if not path.exists():
        raise SyncError(f"missing {DECL.DECLARATIONS}")
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(doc, dict):
        raise SyncError(f"{DECL.DECLARATIONS}: invalid YAML mapping")
    return doc


def _write_peers_yaml(root: Path, doc: dict) -> None:
    path = root / DECL.DECLARATIONS
    content = yaml.dump(doc, Dumper=DECL.IndentedSafeDumper, sort_keys=False)
    fd, tmp = tempfile.mkstemp(prefix=".peers-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(tmp, path)
    except Exception:
        Path(tmp).unlink(missing_ok=True)
        raise


def _persist_and_render(root: Path, doc: dict) -> tuple[int, int, int]:
    validated = DECL.validate_doc(root, doc)
    _write_peers_yaml(root, validated)
    DECL.render_targets(root, "all")
    return DECL.check_all(root)


def _load_slot_public_map(root: Path, kube_context: str | None, from_file: Path | None) -> list[dict]:
    if from_file is not None:
        src_path = from_file if from_file.is_absolute() else root / from_file
        if not src_path.exists():
            raise SyncError(f"missing slot public keys file: {src_path}")
        raw = json.loads(src_path.read_text(encoding="utf-8"))
    else:
        cmd = ["kubectl"]
        if kube_context:
            cmd.extend(["--context", kube_context])
        cmd.extend(["-n", "oci-link", "get", "configmap", "wg-slot-public", "-o", "json"])
        raw = json.loads(_run(cmd))

    data = raw.get("data", raw) if isinstance(raw, dict) else {}
    if not isinstance(data, dict):
        raise SyncError("wg-slot-public JSON does not contain a data mapping")
    parsed: list[tuple[int, str]] = []
    for key, val in data.items():
        m = SLOT_KEY_RE.match(str(key))
        if m:
            pub = str(val).strip()
            DECL.validate_wg_public_key(pub, f"wg-slot-public.{key}")
            parsed.append((int(m.group(1)), pub))
    if not parsed:
        raise SyncError("no slot-<n>.pub entries found in wg-slot-public")
    parsed.sort(key=lambda item: item[0])
    return [{"slot": slot, "public_key": pub} for slot, pub in parsed]


def _ref_exists(root: Path, ref: str) -> bool:
    try:
        res = subprocess.run(
            ["git", "show-ref", "--verify", "--quiet", ref],
            cwd=str(root),
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as exc:
        raise SyncError("required command not found: git") from exc
    return res.returncode == 0


def _unique_branch_name(root: Path, prefix: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    base = f"{prefix}-{stamp}"
    candidate = base
    suffix = 2
    while _ref_exists(root, f"refs/heads/{candidate}") or _ref_exists(root, f"refs/remotes/origin/{candidate}"):
        candidate = f"{base}-{suffix}"
        suffix += 1
    return candidate


def _sync_and_open_pr(
    root: Path,
    branch_prefix: str,
    title: str,
    body: str,
    files: list[Path],
    apply_sync: Callable[[], None],
) -> None:
    rel_files = [str(p) for p in files]
    dirty = _run(["git", "status", "--porcelain", "--", *rel_files], cwd=root).strip()
    if dirty:
        raise SyncError(f"uncommitted WireGuard changes present; commit or revert before --open-pr:\n{dirty}")
    _run(["git", "fetch", "origin", "main", "--quiet"], cwd=root)
    if not _ref_exists(root, "refs/remotes/origin/main"):
        raise SyncError("missing origin/main; fetch origin/main before --open-pr")

    sym = subprocess.run(
        ["git", "symbolic-ref", "--short", "-q", "HEAD"],
        cwd=str(root),
        capture_output=True,
        text=True,
        check=False,
    )
    if sym.returncode == 0 and sym.stdout.strip():
        start_cmd = ["git", "checkout", sym.stdout.strip()]
    else:
        start_sha = _run(["git", "rev-parse", "HEAD"], cwd=root).strip()
        start_cmd = ["git", "checkout", "--detach", start_sha]

    branch = _unique_branch_name(root, branch_prefix)
    checked_out = False
    pushed = False
    try:
        _run(["git", "checkout", "-b", branch, "origin/main"], cwd=root)
        checked_out = True
        apply_sync()
        changed = _run(["git", "status", "--porcelain", "--", *rel_files], cwd=root).strip()
        if not changed:
            print("no WireGuard changes to commit; skipping PR")
            return
        _run(["git", "add", "--", *rel_files], cwd=root)
        _run(["git", "commit", "--only", "-m", title, "--", *rel_files], cwd=root)
        _run(["git", "push", "-u", "origin", branch], cwd=root)
        pushed = True
        pr_url = _run(["gh", "pr", "create", "--base", "main", "--head", branch, "--title", title, "--body", body], cwd=root).strip()
        print(f"opened PR: {pr_url}")
    finally:
        if checked_out:
            subprocess.run(["git", "checkout", "HEAD", "--", *rel_files], cwd=str(root), capture_output=True, text=True, check=False)
            _run(start_cmd, cwd=root)
            if not pushed:
                subprocess.run(["git", "branch", "-D", branch], cwd=str(root), capture_output=True, text=True, check=False)


def cmd_sync_gke(root: Path, kube_context: str | None, from_file: Path | None, open_pr: bool) -> int:
    slots = _load_slot_public_map(root, kube_context, from_file)

    def apply_sync() -> None:
        doc = _read_peers_yaml(root)
        doc["gke_slots"] = slots
        brokers, slot_count, op_count = _persist_and_render(root, doc)
        print(f"synced gke_slots ({slot_count} slots; {brokers} brokers; {op_count} operators)")

    if open_pr:
        _sync_and_open_pr(
            root,
            "chore/wg-sync-gke",
            "chore(wireguard): sync GKE slot public keys",
            "Updates infra/wireguard/peers.yaml and rendered WireGuard manifests from oci-link/wg-slot-public.",
            [DECL.DECLARATIONS, DECL.WG_PEERS_OUT, DECL.ANSIBLE_OUT],
            apply_sync,
        )
    else:
        apply_sync()
    return 0


def cmd_pre_ansible(
    root: Path,
    skip_git_check: bool,
    skip_gke_check: bool,
    kube_context: str | None,
    from_file: Path | None,
) -> int:
    if not skip_git_check:
        status = _run(
            ["git", "status", "--porcelain", "--", str(DECL.DECLARATIONS), str(DECL.WG_PEERS_OUT), str(DECL.ANSIBLE_OUT)],
            cwd=root,
        ).strip()
        if status:
            raise SyncError(f"uncommitted WireGuard changes present:\n{status}")
        _run(["git", "fetch", "origin", "main", "--quiet"], cwd=root)
        behind = _run(["git", "rev-list", "--count", "HEAD..origin/main"], cwd=root).strip()
        if int(behind) > 0:
            raise SyncError(f"local checkout is {behind} commit(s) behind origin/main; pull or rebase before running Ansible")

    doc = DECL.load_and_validate(root)
    if not skip_gke_check:
        live_slots = _load_slot_public_map(root, kube_context, from_file)
        if live_slots != doc["gke_slots"]:
            raise SyncError("live oci-link/wg-slot-public differs from infra/wireguard/peers.yaml; run wg-sync.py sync-gke first")

    DECL.render_targets(root, "ansible")
    brokers, slot_count, op_count = DECL.check_all(root)
    print(f"pre-ansible ready: {brokers} brokers, {slot_count} gke slots, {op_count} operators")
    return 0


def _load_tf_broker_ips(root: Path, tf_output_file: Path | None) -> dict[str, str]:
    if tf_output_file is not None:
        tf_path = tf_output_file if tf_output_file.is_absolute() else root / tf_output_file
        if not tf_path.exists():
            raise SyncError(f"missing terraform output file: {tf_path}")
        raw = json.loads(tf_path.read_text(encoding="utf-8"))
    else:
        raw = json.loads(_run(["terraform", "-chdir=infra/oci/terraform", "output", "-json", "broker_public_ips"], cwd=root))
    if isinstance(raw, dict) and "value" in raw and isinstance(raw["value"], dict):
        raw = raw["value"]
    if not isinstance(raw, dict):
        raise SyncError("invalid terraform broker_public_ips output")
    return {str(k): str(v).strip() for k, v in raw.items()}


def cmd_sync_oci(
    root: Path,
    pubkeys_file: Path,
    from_terraform: bool,
    tf_output_file: Path | None,
    open_pr: bool,
) -> int:
    pk_path = pubkeys_file if pubkeys_file.is_absolute() else root / pubkeys_file
    if not pk_path.exists():
        raise SyncError(f"missing broker public keys file: {pk_path}")
    vm_keys = json.loads(pk_path.read_text(encoding="utf-8"))
    if not isinstance(vm_keys, dict) or not vm_keys:
        raise SyncError(f"{pk_path}: expected non-empty {{vm: pubkey}} JSON mapping")

    tf_ips = _load_tf_broker_ips(root, tf_output_file) if (from_terraform or tf_output_file is not None) else None

    def apply_sync() -> None:
        doc = _read_peers_yaml(root)
        port = int(doc.get("wireguard_port", 51820))
        raw_brokers = doc.get("brokers", [])
        brokers_list = [b for b in (raw_brokers if isinstance(raw_brokers, list) else []) if isinstance(b, dict)]
        declared_vms = {b.get("vm") for b in brokers_list if isinstance(b.get("vm"), str)}
        unknown_pubkeys = sorted(str(vm) for vm in vm_keys if vm not in declared_vms)
        if unknown_pubkeys:
            raise SyncError(
                f"{pk_path}: unknown broker vm(s) not declared in {DECL.DECLARATIONS}: {', '.join(unknown_pubkeys)}"
            )
        if tf_ips is not None:
            unknown_tf = sorted(str(vm) for vm in tf_ips if vm not in declared_vms)
            if unknown_tf:
                raise SyncError(
                    f"terraform broker_public_ips contains unknown broker vm(s) not declared in {DECL.DECLARATIONS}: {', '.join(unknown_tf)}"
                )
        updated: list[str] = []
        for broker in brokers_list:
            vm = broker.get("vm")
            if vm in vm_keys:
                pub = str(vm_keys[vm]).strip()
                DECL.validate_wg_public_key(pub, f"pubkeys[{vm}]")
                if broker.get("public_key") != pub:
                    broker["public_key"] = pub
                    updated.append(vm)
            if tf_ips is not None and vm in tf_ips:
                broker["endpoint"] = f"{tf_ips[vm]}:{port}"

        brokers, slot_count, op_count = _persist_and_render(root, doc)
        print(f"synced OCI brokers (updated keys: {updated or ['none']}; {brokers} brokers, {slot_count} slots, {op_count} ops)")

    if open_pr:
        _sync_and_open_pr(
            root,
            "chore/wg-sync-oci",
            "chore(wireguard): sync OCI broker public keys",
            "Updates infra/wireguard/peers.yaml and rendered WireGuard manifests from exported OCI broker public keys.",
            [DECL.DECLARATIONS, DECL.WG_PEERS_OUT, DECL.ANSIBLE_OUT],
            apply_sync,
        )
    else:
        apply_sync()
    return 0


def _ensure_outside_repo(root: Path, path: Path, flag: str) -> Path:
    expanded = path.expanduser()
    resolved = expanded.resolve()
    repo_root = root.resolve()
    if resolved.is_relative_to(repo_root):
        raise SyncError(
            f"{flag} ({path}) must be outside repository root {repo_root} to prevent committing WireGuard private keys"
        )
    return expanded


def _reject_private_key_as_pubkey(key_dir: Path, name: str, candidate_pub: str) -> None:
    if not key_dir.is_dir():
        return
    for candidate_key in sorted(key_dir.glob("*.key")):
        if not candidate_key.is_file():
            continue
        try:
            key_text = candidate_key.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            continue
        if key_text and key_text == candidate_pub:
            raise SyncError(
                f"provided --pubkey for {name!r} equals private key material in {candidate_key}; never declare a WireGuard private key as public_key"
            )


def _write_secure_file(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}-", suffix=".tmp", dir=str(path.parent))
    try:
        os.chmod(tmp, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(tmp, path)
    except Exception:
        Path(tmp).unlink(missing_ok=True)
        raise


def _next_operator_address(existing: list[dict]) -> str:
    used = {op.get("address") for op in existing if isinstance(op, dict)}
    for host_num in range(1, 15):
        candidate = f"10.201.1.{host_num}/32"
        if candidate not in used:
            return candidate
    raise SyncError("no free operator addresses left in 10.201.1.0/28")


def _render_operator_conf(priv_key: str, op_address: str, obs_ui_broker: dict) -> str:
    return (
        "[Interface]\n"
        f"PrivateKey = {priv_key}\n"
        f"Address = {op_address}\n"
        "\n"
        "[Peer]\n"
        f"PublicKey = {obs_ui_broker['public_key']}\n"
        f"Endpoint = {obs_ui_broker['endpoint']}\n"
        f"AllowedIPs = {obs_ui_broker['address']}\n"
        "PersistentKeepalive = 25\n"
    )


def _find_obs_ui_broker(doc: dict) -> dict:
    for broker in doc.get("brokers", []):
        if "obs_ui" in broker.get("roles", []):
            return broker
    raise SyncError("no broker with role 'obs_ui' in infra/wireguard/peers.yaml")


def _derive_pubkey(priv: str) -> str:
    if not priv:
        raise SyncError("local private key file is empty")
    pub = _run(["wg", "pubkey"], stdin_text=priv + "\n").strip()
    DECL.validate_wg_public_key(pub, "derived wg pubkey")
    return pub


def _prepare_operator_keypair(
    key_dir: Path,
    name: str,
    provided_pubkey: str | None,
    rotate: bool,
) -> tuple[str | None, str, bool]:
    key_path = key_dir / f"{name}.key"
    if provided_pubkey is not None:
        pub = provided_pubkey.strip()
        DECL.validate_wg_public_key(pub, f"--pubkey ({name})")
        if key_path.exists():
            priv = key_path.read_text(encoding="utf-8").strip()
            derived = _derive_pubkey(priv)
            if derived != pub:
                raise SyncError(
                    f"provided --pubkey for {name!r} does not match local private key {key_path}; update or remove {key_path} before enrolling"
                )
            return priv, pub, False
        return None, pub, False

    if rotate or not key_path.exists():
        priv = _run(["wg", "genkey"]).strip()
        pub = _derive_pubkey(priv)
        return priv, pub, True

    priv = key_path.read_text(encoding="utf-8").strip()
    pub = _derive_pubkey(priv)
    return priv, pub, False


def cmd_operator_enroll(
    root: Path,
    name: str,
    key_dir: Path,
    provided_pubkey: str | None,
    out_conf: Path | None,
    rotate: bool = False,
) -> int:
    if not isinstance(name, str) or not DECL.OPERATOR_NAME_RE.match(name):
        raise DECL.WireGuardDeclarationError(f"{DECL.DECLARATIONS}.operators: invalid operator name {name!r}")
    key_dir = _ensure_outside_repo(root, key_dir, "--key-dir")
    if out_conf is not None:
        out_conf = _ensure_outside_repo(root, out_conf, "--out-conf")
    if provided_pubkey is not None:
        candidate_pub = provided_pubkey.strip()
        DECL.validate_wg_public_key(candidate_pub, f"--pubkey ({name})")
        _reject_private_key_as_pubkey(key_dir, name, candidate_pub)
    doc = _read_peers_yaml(root)
    obs_ui_broker = _find_obs_ui_broker(doc)
    raw_ops = doc.get("operators", [])
    if not isinstance(raw_ops, list) or not all(isinstance(op, dict) for op in raw_ops):
        raise DECL.WireGuardDeclarationError(f"{DECL.DECLARATIONS}.operators: must be a list of mappings")
    ops = [dict(op) for op in raw_ops]
    existing = next((op for op in ops if op.get("name") == name), None)
    if existing is not None and not rotate:
        declared_pub = existing.get("public_key")
        key_path = key_dir / f"{name}.key"
        if provided_pubkey is not None:
            candidate_pub = provided_pubkey.strip()
            DECL.validate_wg_public_key(candidate_pub, f"--pubkey ({name})")
            if candidate_pub != declared_pub:
                raise SyncError(f"operator {name!r} is already enrolled with a different public_key; pass --rotate to replace it")
        elif not key_path.exists():
            raise SyncError(
                f"operator {name!r} is already enrolled and local private key {key_path} is missing; pass --rotate to generate a new key"
            )
        else:
            local_priv = key_path.read_text(encoding="utf-8").strip()
            derived_pub = _derive_pubkey(local_priv)
            if derived_pub != declared_pub:
                raise SyncError(
                    f"operator {name!r} is already enrolled with a different public_key than {key_path}; pass --rotate to replace it"
                )
    addr = _next_operator_address(ops) if existing is None else existing.get("address")
    priv, pub, generated = _prepare_operator_keypair(key_dir, name, provided_pubkey, rotate)
    if existing is not None and rotate and pub == existing.get("public_key"):
        raise SyncError(f"rotated key for operator {name!r} matches existing public_key")
    if out_conf is not None and priv is None:
        raise SyncError(f"--out-conf requires local private key {key_dir / f'{name}.key'}")
    if existing is None:
        ops.append({"name": name, "address": addr, "public_key": pub})
    else:
        existing["public_key"] = pub
    doc["operators"] = ops
    _persist_and_render(root, doc)

    if generated or (priv is not None and provided_pubkey is None):
        key_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(key_dir, 0o700)
        if generated:
            _write_secure_file(key_dir / f"{name}.key", priv + "\n")
        if provided_pubkey is None:
            _write_secure_file(key_dir / f"{name}.pub", pub + "\n")
    if priv is not None:
        conf_path = out_conf or (key_dir / f"{name}.conf")
        _write_secure_file(conf_path, _render_operator_conf(priv, addr, obs_ui_broker))
        print(f"wrote operator config: {conf_path}")
    print(f"enrolled operator {name} ({addr})")
    return 0


def cmd_operator_refresh(root: Path, name: str, key_dir: Path, out_conf: Path | None) -> int:
    key_dir = _ensure_outside_repo(root, key_dir, "--key-dir")
    if out_conf is not None:
        out_conf = _ensure_outside_repo(root, out_conf, "--out-conf")
    doc = DECL.load_and_validate(root)
    obs_ui_broker = _find_obs_ui_broker(doc)
    op = next((item for item in doc["operators"] if item["name"] == name), None)
    if op is None:
        raise SyncError(f"operator {name!r} not found in infra/wireguard/peers.yaml")
    key_path = key_dir / f"{name}.key"
    if not key_path.exists():
        raise SyncError(f"missing local private key: {key_path}")
    priv = key_path.read_text(encoding="utf-8").strip()
    if priv == op["public_key"]:
        raise SyncError(f"declared public_key for operator {name!r} equals private key material in {key_path}")
    derived = _derive_pubkey(priv)
    if derived != op["public_key"]:
        raise SyncError(f"local private key {key_path} does not match declared public_key for operator {name!r}")
    conf_path = out_conf or (key_dir / f"{name}.conf")
    _write_secure_file(conf_path, _render_operator_conf(priv, op["address"], obs_ui_broker))
    print(f"refreshed operator config: {conf_path} -> {obs_ui_broker['vm']} ({obs_ui_broker['address']})")
    return 0


def cmd_operator_revoke(root: Path, name: str) -> int:
    doc = _read_peers_yaml(root)
    raw_ops = doc.get("operators", [])
    if not isinstance(raw_ops, list):
        raise DECL.WireGuardDeclarationError(f"{DECL.DECLARATIONS}.operators: must be a list")
    ops = list(raw_ops)
    target = next((item for item in ops if isinstance(item, dict) and item.get("name") == name), None)
    if target is None:
        raise SyncError(f"operator {name!r} not found in infra/wireguard/peers.yaml")
    doc["operators"] = [item for item in ops if not (isinstance(item, dict) and item.get("name") == name)]
    _persist_and_render(root, doc)
    print(f"revoked operator {name} in peers.yaml; run immediately on obs_ui host:")
    print(f"sudo wg set wg0 peer {target['public_key']} remove")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="wg-sync.py")
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_gke = sub.add_parser("sync-gke")
    p_gke.add_argument("--kube-context", default=None)
    p_gke.add_argument("--from-file", type=Path, default=None)
    p_gke.add_argument("--open-pr", action="store_true")

    p_pre = sub.add_parser("pre-ansible")
    p_pre.add_argument("--skip-git-check", action="store_true")
    p_pre.add_argument("--skip-gke-check", action="store_true")
    p_pre.add_argument("--kube-context", default=None)
    p_pre.add_argument("--from-file", type=Path, default=None)

    p_oci = sub.add_parser("sync-oci")
    p_oci.add_argument("--pubkeys-file", type=Path, default=Path("infra/oci/ansible/build/wg-pubkeys.json"))
    p_oci.add_argument("--from-terraform", action="store_true")
    p_oci.add_argument("--tf-output-file", type=Path, default=None)
    p_oci.add_argument("--open-pr", action="store_true")

    p_op = sub.add_parser("operator")
    op_sub = p_op.add_subparsers(dest="op_cmd", required=True)

    p_enroll = op_sub.add_parser("enroll")
    p_enroll.add_argument("--name", required=True)
    p_enroll.add_argument("--key-dir", type=Path, default=Path.home() / ".config" / "wireguard")
    p_enroll.add_argument("--pubkey", default=None)
    p_enroll.add_argument("--out-conf", type=Path, default=None)
    p_enroll.add_argument("--rotate", action="store_true")

    p_refresh = op_sub.add_parser("refresh")
    p_refresh.add_argument("--name", required=True)
    p_refresh.add_argument("--key-dir", type=Path, default=Path.home() / ".config" / "wireguard")
    p_refresh.add_argument("--out-conf", type=Path, default=None)

    p_revoke = op_sub.add_parser("revoke")
    p_revoke.add_argument("--name", required=True)

    args = parser.parse_args(argv)
    try:
        if args.cmd == "sync-gke":
            return cmd_sync_gke(args.root, args.kube_context, args.from_file, args.open_pr)
        if args.cmd == "pre-ansible":
            return cmd_pre_ansible(args.root, args.skip_git_check, args.skip_gke_check, args.kube_context, args.from_file)
        if args.cmd == "sync-oci":
            return cmd_sync_oci(args.root, args.pubkeys_file, args.from_terraform, args.tf_output_file, args.open_pr)
        if args.cmd == "operator":
            if args.op_cmd == "enroll":
                return cmd_operator_enroll(args.root, args.name, args.key_dir, args.pubkey, args.out_conf, args.rotate)
            if args.op_cmd == "refresh":
                return cmd_operator_refresh(args.root, args.name, args.key_dir, args.out_conf)
            if args.op_cmd == "revoke":
                return cmd_operator_revoke(args.root, args.name)
    except (SyncError, DECL.WireGuardDeclarationError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
