"""Validation gate: nothing is published unless every check that ran passed.

Checks (each returns passed | failed | skipped, with detail):

  yaml           every YAML file parses (Helm templates are checked after rendering instead)
  secrets        built-in secret patterns over every file, plus gitleaks when installed
  policy         built-in rules on Terraform, rendered manifests and workflows (see POLICY_RULES)
  terraform      per stack: terraform fmt -check, init -backend=false, validate, tflint (when installed)
  helm           per chart: helm lint and helm template (with CI placeholder values so every branch renders)
  kubeconform    rendered charts and gitops/ against Kubernetes + CRD JSON schemas (strict)

A tool that is not installed is `skipped`, never silently passed; the run summary and the PR body
list skipped checks so a reviewer knows what CI will still have to prove.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Optional

import yaml

KUBE_VERSION = "1.33.0"
CRD_SCHEMAS = "https://raw.githubusercontent.com/datreeio/CRDs-catalog/main/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json"
# Placeholder values that switch on every optional branch of a chart (Key Vault, registry) for linting.
CI_VALUES = {"workloadIdentity.clientId": "00000000-0000-0000-0000-000000000000",
             "workloadIdentity.tenantId": "00000000-0000-0000-0000-000000000000",
             "keyVault.name": "kv-ci-placeholder", "image.registry": "ci.azurecr.io"}

SECRET_PATTERNS = [
    ("private key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
    ("storage account key", re.compile(r"AccountKey=[A-Za-z0-9+/=]{40,}")),
    ("OpenAI-style key", re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}")),
    ("GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}")),
    ("Langfuse key", re.compile(r"\b[ps]k-lf-[A-Za-z0-9\-]{8,}")),
    ("client secret", re.compile(r"(?i)client[_-]?secret\s*[:=]\s*[\"']?[A-Za-z0-9~._\-]{30,}")),
    ("Azure SAS token", re.compile(r"[?&]sig=[A-Za-z0-9%/+=]{30,}")),
]


@dataclass
class Check:
    name: str
    target: str
    status: str          # passed | failed | skipped
    detail: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def _run(args: list[str], cwd: Optional[Path] = None, timeout: int = 300, stdin: Optional[str] = None,
         env: Optional[dict] = None) -> tuple[int, str]:
    try:
        out = subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=timeout, input=stdin,  # nosec B603
                             env={**os.environ, **(env or {})})
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout}s"
    return out.returncode, ((out.stdout or "") + (out.stderr or "")).strip()


def _tail(text: str, n: int = 1500) -> str:
    return text if len(text) <= n else "..." + text[-n:]


# ----------------------------------------------------------------------------- built-in checks
def check_yaml(root: Path) -> list[Check]:
    bad = []
    for p in sorted(root.rglob("*.y*ml")):
        rel = p.relative_to(root).as_posix()
        if "/templates/" in rel and rel.startswith("charts/"):
            continue
        try:
            list(yaml.safe_load_all(p.read_text()))
        except yaml.YAMLError as err:
            bad.append(f"{rel}: {str(err).splitlines()[0]}")
    return [Check("yaml", "all YAML files", "failed" if bad else "passed", "\n".join(bad))]


def check_secrets(root: Path) -> list[Check]:
    hits = []
    for p in sorted(root.rglob("*")):
        if p.is_file() and ".terraform" not in p.parts:
            text = p.read_text(errors="replace")
            for label, rx in SECRET_PATTERNS:
                if rx.search(text):
                    hits.append(f"{p.relative_to(root)}: looks like a {label}")
    checks = [Check("secrets", "built-in patterns", "failed" if hits else "passed", "\n".join(hits))]
    gl = shutil.which("gitleaks")
    if gl:
        code, out = _run([gl, "dir", str(root), "--redact", "--no-banner", "--exit-code", "1"])
        checks.append(Check("secrets", "gitleaks", "passed" if code == 0 else "failed", _tail(out)))
    else:
        checks.append(Check("secrets", "gitleaks", "skipped", "gitleaks not installed (CI runs it)"))
    return checks


def _tf_rules(text: str) -> list[str]:
    p = []
    if re.search(r"admin_enabled\s*=\s*true", text):
        p.append("ACR admin user enabled (use managed identities)")
    if re.search(r"shared_access_key_enabled\s*=\s*true", text):
        p.append("storage shared keys enabled (use Entra ID auth)")
    if re.search(r"local_account_disabled\s*=\s*false", text):
        p.append("AKS local accounts enabled (use Entra ID)")
    if re.search(r"rbac_authorization_enabled\s*=\s*false", text):
        p.append("Key Vault access policies instead of RBAC")
    if re.search(r"\b(client_secret|password)\s*=\s*\"[^\"$]", text):
        p.append("literal secret in Terraform")
    if re.search(r"role_definition_name\s*=\s*\"Owner\"", text):
        p.append("Owner role assignment (grant the narrowest role)")
    return p


def _manifest_rules(doc: dict) -> list[str]:
    p: list[str] = []
    kind = doc.get("kind")
    name = (doc.get("metadata") or {}).get("name", "?")
    if kind == "Service" and (doc.get("spec") or {}).get("type") == "LoadBalancer":
        p.append(f"Service/{name}: type LoadBalancer (public traffic must enter through Envoy Gateway)")
    if kind == "Deployment":
        tpl = (doc.get("spec") or {}).get("template") or {}
        spec = tpl.get("spec") or {}
        if not (spec.get("securityContext") or {}).get("runAsNonRoot"):
            p.append(f"Deployment/{name}: runAsNonRoot not set")
        if (tpl.get("metadata") or {}).get("labels", {}).get("azure.workload.identity/use") != "true":
            p.append(f"Deployment/{name}: missing azure.workload.identity/use label")
        for c in spec.get("containers") or []:
            image = str(c.get("image", ""))
            if image.endswith(":latest") or ":" not in image.rsplit("/", 1)[-1]:
                p.append(f"Deployment/{name}: image '{image}' has no explicit tag")
            limits = (c.get("resources") or {}).get("limits") or {}
            if not {"cpu", "memory"} <= set(limits):
                p.append(f"Deployment/{name}: container {c.get('name')} has no cpu/memory limits")
            sc = c.get("securityContext") or {}
            if sc.get("privileged") or sc.get("allowPrivilegeEscalation", True):
                p.append(f"Deployment/{name}: container {c.get('name')} may escalate privileges")
    return p


def _workflow_rules(rel: str, text: str) -> list[str]:
    p = []
    if "azure/login" in text:
        if "id-token: write" not in text:
            p.append(f"{rel}: azure/login without 'id-token: write' (OIDC needs it)")
        if re.search(r"^\s*(creds|client-secret)\s*:", text, re.M):
            p.append(f"{rel}: azure/login with a stored credential (use OIDC client-id only)")
    if re.search(r"^\s*pull_request_target\s*:", text, re.M):
        p.append(f"{rel}: pull_request_target runs untrusted code with secrets")
    return p


def check_policy(root: Path, rendered: dict[str, str]) -> list[Check]:
    problems = []
    for p in sorted(root.rglob("*.tf")):
        if ".terraform" not in p.parts:
            problems += [f"{p.relative_to(root)}: {x}" for x in _tf_rules(p.read_text())]
    for chart, text in rendered.items():
        for doc in yaml.safe_load_all(text):
            if isinstance(doc, dict):
                problems += [f"charts/{chart}: {x}" for x in _manifest_rules(doc)]
    for p in sorted(root.rglob("*.y*ml")):
        rel = p.relative_to(root).as_posix()
        if rel.startswith(".github/workflows/") or rel.startswith("app-ci/"):
            problems += _workflow_rules(rel, p.read_text())
    return [Check("policy", "terraform, manifests, workflows", "failed" if problems else "passed", "\n".join(problems))]


# ----------------------------------------------------------------------------- tool checks
def terraform_stacks(root: Path) -> list[Path]:
    tf_root = root / "terraform"
    if not tf_root.is_dir():
        return []
    return sorted({p.parent for p in tf_root.rglob("*.tf") if ".terraform" not in p.parts})


def check_terraform(root: Path) -> list[Check]:
    tf = shutil.which("terraform")
    stacks = terraform_stacks(root)
    if not stacks:
        return []
    if not tf:
        return [Check("terraform", "all stacks", "skipped", "terraform not installed (CI runs it)")]
    cache = Path(os.environ.get("TF_PLUGIN_CACHE_DIR") or Path.home() / ".cache" / "platform-agent" / "tf-plugins")
    cache.mkdir(parents=True, exist_ok=True)
    env = {"TF_PLUGIN_CACHE_DIR": str(cache), "TF_IN_AUTOMATION": "1", "CHECKPOINT_DISABLE": "1"}
    out: list[Check] = []
    with tempfile.TemporaryDirectory(prefix="pa-tf-") as tmp:   # init writes .terraform/ + lock: keep root clean
        shutil.copytree(root / "terraform", Path(tmp) / "terraform")
        for stack in stacks:
            out.append(_check_stack(tf, Path(tmp) / stack.relative_to(root), stack.relative_to(root).as_posix(), env))
    return out


def _check_stack(tf: str, stack: Path, rel: str, env: dict) -> Check:
    code, msg = _run([tf, "fmt", "-check", "-diff", "-no-color"], cwd=stack, env=env)
    if code != 0:
        return Check("terraform", rel, "failed", "terraform fmt -check:\n" + _tail(msg))
    code, msg = _run([tf, "init", "-backend=false", "-input=false", "-no-color"], cwd=stack, env=env, timeout=600)
    if code != 0:
        return Check("terraform", rel, "failed", "terraform init -backend=false:\n" + _tail(msg))
    code, msg = _run([tf, "validate", "-no-color"], cwd=stack, env=env)
    if code != 0:
        return Check("terraform", rel, "failed", _tail(msg))
    tflint = shutil.which("tflint")
    if not tflint:
        return Check("terraform", rel, "passed", "fmt, init, validate (tflint not installed)")
    code, msg = _run([tflint, "--no-color"], cwd=stack, env=env)
    return Check("terraform", rel, "passed" if code == 0 else "failed",
                 "fmt, init, validate, tflint" if code == 0 else "tflint:\n" + _tail(msg))


def render_charts(root: Path) -> tuple[list[Check], dict[str, str]]:
    """helm lint + helm template for each chart. Returns checks and {chart: rendered manifests}."""
    charts = sorted(p.parent for p in (root / "charts").glob("*/Chart.yaml")) if (root / "charts").is_dir() else []
    if not charts:
        return [], {}
    helm = shutil.which("helm")
    if not helm:
        return [Check("helm", "all charts", "skipped", "helm not installed (CI runs it)")], {}
    sets = ",".join(f"{k}={v}" for k, v in CI_VALUES.items())
    checks, rendered = [], {}
    for chart in charts:
        args = []
        for vf in sorted(chart.glob("values-*.yaml")):
            args += ["-f", str(vf)]
        code, msg = _run([helm, "lint", str(chart), *args, "--set", sets, "--kube-version", KUBE_VERSION])
        if code != 0:
            checks.append(Check("helm", f"charts/{chart.name}", "failed", "helm lint:\n" + _tail(msg)))
            continue
        try:
            res = subprocess.run([helm, "template", chart.name, str(chart), *args, "--set", sets,  # nosec B603
                                  "--namespace", chart.name, "--kube-version", KUBE_VERSION],
                                 capture_output=True, text=True, timeout=120)
        except subprocess.TimeoutExpired:
            checks.append(Check("helm", f"charts/{chart.name}", "failed", "helm template timed out"))
            continue
        if res.returncode != 0:
            checks.append(Check("helm", f"charts/{chart.name}", "failed", "helm template:\n" + _tail(res.stderr)))
            continue
        rendered[chart.name] = res.stdout
        checks.append(Check("helm", f"charts/{chart.name}", "passed", "lint + template"))
    return checks, rendered


def check_kubeconform(root: Path, rendered: dict[str, str]) -> list[Check]:
    kc = shutil.which("kubeconform")
    targets = list(rendered) + (["gitops"] if (root / "gitops").is_dir() else [])
    if not targets:
        return []
    if not kc:
        return [Check("kubeconform", "manifests", "skipped", "kubeconform not installed (CI runs it)")]
    cache = Path.home() / ".cache" / "platform-agent" / "kubeconform"
    cache.mkdir(parents=True, exist_ok=True)
    base = [kc, "-strict", "-summary", "-output", "text", "-kubernetes-version", KUBE_VERSION, "-cache", str(cache),
            "-schema-location", "default", "-schema-location", CRD_SCHEMAS]
    out = []
    for chart, text in rendered.items():
        code, msg = _run(base + ["-"], stdin=text)
        out.append(Check("kubeconform", f"charts/{chart}", "passed" if code == 0 else "failed", _tail(msg)))
    if (root / "gitops").is_dir():
        code, msg = _run(base + [str(root / "gitops")])
        out.append(Check("kubeconform", "gitops/", "passed" if code == 0 else "failed", _tail(msg)))
    return out


def validate(root: Path, on_check: Optional[Callable[[Check], None]] = None) -> list[Check]:
    root = Path(root)
    checks: list[Check] = []
    checks += check_yaml(root)
    checks += check_secrets(root)
    helm_checks, rendered = render_charts(root)
    checks += helm_checks
    checks += check_policy(root, rendered)
    checks += check_kubeconform(root, rendered)
    checks += check_terraform(root)
    if on_check:
        for c in checks:
            on_check(c)
    return checks


def passed(checks: list[Check]) -> bool:
    return not any(c.status == "failed" for c in checks)


def summary(checks: list[Check]) -> str:
    icon = {"passed": "PASS", "failed": "FAIL", "skipped": "SKIP"}
    return "\n".join(f"  {icon[c.status]}  {c.name:<12} {c.target}" for c in checks)
