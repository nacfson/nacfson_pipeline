EDGE_NAMESPACE = "platform"
EDGE_NAME = "traefik"
EDGE_HOST_PORTS = (80, 443)
KUBEIP_NAMESPACE = "platform"
KUBEIP_NAME = "kubeip"
FORCE_ANNOTATION = "kustomize.toolkit.fluxcd.io/force"
FORBIDDEN_LB_ANNOTATIONS = ("networking.gke.io/load-balancer-ip-addresses",)


def is_edge_service(doc) -> bool:
    meta = doc.get("metadata") or {}
    return doc.get("kind") == "Service" and meta.get("namespace") == EDGE_NAMESPACE and meta.get("name") == EDGE_NAME


def is_edge_deployment(doc) -> bool:
    meta = doc.get("metadata") or {}
    return doc.get("kind") == "Deployment" and meta.get("namespace") == EDGE_NAMESPACE and meta.get("name") == EDGE_NAME


def is_kubeip_daemonset(doc) -> bool:
    meta = doc.get("metadata") or {}
    return doc.get("kind") == "DaemonSet" and meta.get("namespace") == KUBEIP_NAMESPACE and meta.get("name") == KUBEIP_NAME


def host_ports_of(pod_spec) -> list[int]:
    ports = []
    for container in (pod_spec.get("containers") or []) + (pod_spec.get("initContainers") or []):
        if not isinstance(container, dict):
            continue
        for p in container.get("ports") or []:
            if isinstance(p, dict) and p.get("hostPort") is not None:
                ports.append(p.get("hostPort"))
    return sorted(ports)


def edge_service_problems(doc) -> list[str]:
    meta = doc.get("metadata") or {}
    spec = doc.get("spec") or {}
    annotations = meta.get("annotations") or {}
    problems = []
    svc_type = spec.get("type", "ClusterIP")
    if svc_type != "ClusterIP":
        problems.append(f"type must be 'ClusterIP', got '{svc_type}'")
    if annotations.get(FORCE_ANNOTATION) != "enabled":
        problems.append(f"needs '{FORCE_ANNOTATION}: enabled' annotation")
    if spec.get("loadBalancerClass") is not None:
        problems.append(f"must not declare loadBalancerClass '{spec.get('loadBalancerClass')}'")
    if spec.get("externalTrafficPolicy") is not None:
        problems.append(f"must not declare externalTrafficPolicy '{spec.get('externalTrafficPolicy')}'")
    for ann_key in FORBIDDEN_LB_ANNOTATIONS:
        if ann_key in annotations:
            problems.append(f"must not declare forbidden LB annotation '{ann_key}'")
    return problems
