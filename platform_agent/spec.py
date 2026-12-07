"""The two inputs the agent works from, and their validation.

* PlatformSpec - the shared Azure platform: region, naming prefix, AKS sizing, GitHub repo for OIDC.
                 One per environment, written by a human (examples/platform.yaml).
* ServiceSpec  - one workload to run on that platform: image, port, route, Key Vault secrets, scaling.
                 Written by a human (examples/services/*.yaml) or produced by the model from a free-text
                 description (the `spec` role in llm.py). Either way it is validated here before any file
                 is generated: the model decides *what* to deploy, reviewed templates decide *how*.

No secret values ever appear in a spec. A secret is a reference: the name of a Key Vault secret and the
environment variable it is mounted as. The value is set in Key Vault by a human (or another pipeline).
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any, Optional

import yaml

DNS_LABEL = re.compile(r"^[a-z]([-a-z0-9]{0,38}[a-z0-9])?$")
ENV_NAME = re.compile(r"^[A-Z_][A-Z0-9_]{0,63}$")
KV_SECRET = re.compile(r"^[A-Za-z0-9-]{1,127}$")
REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
HOST = re.compile(r"^(?=.{1,253}$)([a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
CPU = re.compile(r"^\d+m$|^\d+(\.\d+)?$")
MEM = re.compile(r"^\d+(Mi|Gi)$")
IMAGE_REPO = re.compile(r"^[a-z0-9]+([._/-][a-z0-9]+)*$")
TAG = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
CIDR = re.compile(r"^\d{1,3}(\.\d{1,3}){3}/\d{1,2}$")
UUID = re.compile(r"^[0-9a-fA-F-]{36}$")
# values that look like credentials must never be put in a spec (they would end up in git)
SECRETISH = re.compile(r"(?i)(password|secret|token|apikey|api_key|connectionstring|accountkey)\s*[=:]|"
                       r"-----BEGIN|AccountKey=|\bsk-[A-Za-z0-9]{20,}")


class SpecError(ValueError):
    """The spec is invalid. The message lists every problem, one per line."""


@dataclass
class SecretRef:
    key_vault_secret: str          # name of the secret in Azure Key Vault
    env: str                       # environment variable the pod sees


@dataclass
class ServiceSpec:
    name: str
    image: str                     # repository inside ACR, e.g. "url-shortener"
    port: int
    description: str = ""
    namespace: str = ""            # defaults to name
    tag: str = "0.1.0"             # bumped by the app's CI (never "latest")
    hostname: str = ""             # public host routed by Envoy Gateway; empty = cluster-internal only
    path_prefix: str = "/"
    health_path: str = "/healthz"
    metrics_path: str = "/metrics" # scraped by Prometheus; empty = no ServiceMonitor
    min_replicas: int = 2
    max_replicas: int = 5
    cpu_request: str = "100m"
    cpu_limit: str = "500m"
    memory_request: str = "128Mi"
    memory_limit: str = "256Mi"
    env: dict[str, str] = field(default_factory=dict)
    secrets: list[SecretRef] = field(default_factory=list)
    app_repo: str = ""             # GitHub repo with the app's code, e.g. "ananthnair27/URL_Shortner"

    def __post_init__(self) -> None:
        self.namespace = self.namespace or self.name
        self.secrets = [s if isinstance(s, SecretRef) else SecretRef(**s) for s in self.secrets]

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class AksSpec:
    kubernetes_version: str = ""   # empty = AKS default (latest GA when created)
    system_vm_size: str = "Standard_D4s_v5"
    user_vm_size: str = "Standard_D4s_v5"
    user_min_count: int = 2
    user_max_count: int = 5
    admin_group_object_ids: list[str] = field(default_factory=list)   # Entra groups with cluster-admin


@dataclass
class PlatformSpec:
    prefix: str                    # short naming prefix, e.g. "sda"
    environment: str = "dev"
    location: str = "eastus2"
    github_owner: str = ""         # owner of the infra and app repos (for OIDC federated credentials)
    infra_repo: str = "platform-infra"
    address_space: str = "10.40.0.0/16"
    acme_email: str = "platform-team@example.com"
    aks: AksSpec = field(default_factory=AksSpec)

    def __post_init__(self) -> None:
        if isinstance(self.aks, dict):
            self.aks = AksSpec(**_known(AksSpec, self.aks, "aks"))

    @property
    def base(self) -> str:
        return f"{self.prefix}-{self.environment}"

    @property
    def compact(self) -> str:
        """Globally unique Azure names (ACR, storage) allow only lowercase letters and digits."""
        return re.sub(r"[^a-z0-9]", "", f"{self.prefix}{self.environment}")

    def to_dict(self) -> dict:
        d = asdict(self)
        d.update(base=self.base, compact=self.compact)
        return d


def _known(cls, data: dict, where: str) -> dict:
    names = {f.name for f in fields(cls)}
    unknown = sorted(set(data) - names)
    if unknown:
        raise SpecError(f"{where}: unknown field(s) {unknown}; allowed: {sorted(names)}")
    return data


def _problems_service(s: ServiceSpec) -> list[str]:
    p: list[str] = []
    for label, value in (("name", s.name), ("namespace", s.namespace)):
        if not DNS_LABEL.match(value or ""):
            p.append(f"{label} '{value}' must be a DNS label: lowercase letters, digits and '-', at most 40 chars")
    if not IMAGE_REPO.match(s.image or ""):
        p.append(f"image '{s.image}' must be an ACR repository name such as 'url-shortener' (no registry, no tag)")
    if ":" in (s.image or "") or "@" in (s.image or ""):
        p.append("image must not contain a tag or digest: set 'tag' instead")
    if not TAG.match(s.tag or "") or s.tag == "latest":
        p.append(f"tag '{s.tag}' must be an explicit version, not 'latest'")
    if not isinstance(s.port, int) or not 1024 <= s.port <= 65535:
        p.append(f"port {s.port} must be an unprivileged port (1024-65535): containers run as non-root")
    if s.hostname and not HOST.match(s.hostname):
        p.append(f"hostname '{s.hostname}' is not a valid DNS name")
    for label, path in (("path_prefix", s.path_prefix), ("health_path", s.health_path)):
        if not (path or "").startswith("/"):
            p.append(f"{label} '{path}' must start with '/'")
    if s.metrics_path and not s.metrics_path.startswith("/"):
        p.append(f"metrics_path '{s.metrics_path}' must start with '/' (or be empty)")
    if not (1 <= s.min_replicas <= s.max_replicas <= 50):
        p.append(f"replicas must satisfy 1 <= min_replicas ({s.min_replicas}) <= max_replicas ({s.max_replicas}) <= 50")
    for label, value, rx in (("cpu_request", s.cpu_request, CPU), ("cpu_limit", s.cpu_limit, CPU),
                             ("memory_request", s.memory_request, MEM), ("memory_limit", s.memory_limit, MEM)):
        if not rx.match(str(value)):
            p.append(f"{label} '{value}' is not a Kubernetes quantity (cpu like 250m, memory like 256Mi)")
    for k, v in s.env.items():
        if not ENV_NAME.match(k):
            p.append(f"env name '{k}' must be UPPER_SNAKE_CASE")
        if SECRETISH.search(f"{k}={v}") or SECRETISH.search(str(v)):
            p.append(f"env '{k}' looks like a credential: put it in Key Vault and list it under 'secrets'")
    seen = set()
    for ref in s.secrets:
        if not KV_SECRET.match(ref.key_vault_secret):
            p.append(f"Key Vault secret name '{ref.key_vault_secret}' may only use letters, digits and '-'")
        if not ENV_NAME.match(ref.env):
            p.append(f"secret env '{ref.env}' must be UPPER_SNAKE_CASE")
        if ref.env in s.env or ref.env in seen:
            p.append(f"env '{ref.env}' is defined twice")
        seen.add(ref.env)
    if s.app_repo and not REPO.match(s.app_repo):
        p.append(f"app_repo '{s.app_repo}' must be OWNER/NAME")
    return p


def _problems_platform(pl: PlatformSpec) -> list[str]:
    p: list[str] = []
    if not re.match(r"^[a-z][a-z0-9]{1,7}$", pl.prefix or ""):
        p.append(f"prefix '{pl.prefix}' must be 2-8 lowercase letters/digits starting with a letter")
    if not re.match(r"^[a-z]{2,8}$", pl.environment or ""):
        p.append(f"environment '{pl.environment}' must be 2-8 lowercase letters (dev, test, prod)")
    if not re.match(r"^[a-z0-9]+$", pl.location or ""):
        p.append(f"location '{pl.location}' must be an Azure region name such as eastus2")
    if not CIDR.match(pl.address_space or ""):
        p.append(f"address_space '{pl.address_space}' must be a CIDR such as 10.40.0.0/16")
    elif int(pl.address_space.split("/")[1]) > 16:
        p.append("address_space must be /16 or larger (the AKS node and gateway subnets are carved from it)")
    if pl.github_owner and not re.match(r"^[A-Za-z0-9-]+$", pl.github_owner):
        p.append(f"github_owner '{pl.github_owner}' is not a GitHub user or organization name")
    if not re.match(r"^[A-Za-z0-9_.-]+$", pl.infra_repo or ""):
        p.append(f"infra_repo '{pl.infra_repo}' must be a repository name (no owner)")
    for gid in pl.aks.admin_group_object_ids:
        if not UUID.match(str(gid)):
            p.append(f"aks.admin_group_object_ids: '{gid}' is not an Entra object ID")
    if not 1 <= pl.aks.user_min_count <= pl.aks.user_max_count <= 100:
        p.append("aks: need 1 <= user_min_count <= user_max_count <= 100")
    return p


def service_from_dict(data: dict, where: str = "service") -> ServiceSpec:
    if not isinstance(data, dict):
        raise SpecError(f"{where}: expected a mapping")
    data = dict(data)
    for k in ("port", "min_replicas", "max_replicas"):
        if isinstance(data.get(k), str) and data[k].isdigit():
            data[k] = int(data[k])
    data["env"] = {str(k): str(v) for k, v in (data.get("env") or {}).items()}
    data["secrets"] = [_known(SecretRef, dict(s), f"{where}.secrets") for s in (data.get("secrets") or [])]
    missing = [k for k in ("name", "image", "port") if k not in data]
    if missing:
        raise SpecError(f"{where}: missing required field(s) {missing}")
    try:
        spec = ServiceSpec(**_known(ServiceSpec, data, where))
    except TypeError as err:
        raise SpecError(f"{where}: {err}") from None
    problems = _problems_service(spec)
    if problems:
        raise SpecError("\n".join(f"{where}: {x}" for x in problems))
    return spec


def platform_from_dict(data: dict, where: str = "platform") -> PlatformSpec:
    if not isinstance(data, dict) or "prefix" not in data:
        raise SpecError(f"{where}: expected a mapping with at least 'prefix'")
    spec = PlatformSpec(**_known(PlatformSpec, dict(data), where))
    problems = _problems_platform(spec)
    if problems:
        raise SpecError("\n".join(f"{where}: {x}" for x in problems))
    return spec


def load_yaml(path: str | Path) -> Any:
    try:
        return yaml.safe_load(Path(path).read_text())
    except (OSError, yaml.YAMLError) as err:
        raise SpecError(f"cannot read {path}: {err}") from None


def load_service(path: str | Path) -> ServiceSpec:
    return service_from_dict(load_yaml(path), str(path))


def load_platform(path: Optional[str | Path]) -> PlatformSpec:
    return platform_from_dict(load_yaml(path), str(path))
