"""Render the reviewed templates into a target folder laid out like the platform-infra repo.

Templates use [[ ]] / [% %] as Jinja delimiters so they never collide with Terraform's ${...},
GitHub Actions' ${{ ... }} or Helm's {{ ... }}. A `.j2` suffix is dropped from the output name;
`__svc__` and `__env__` in a path become the service name and environment.

Rendering is deterministic: the same specs always produce byte-identical files, so a re-run on an
unchanged spec yields an empty diff and the PR shows exactly what a spec change means.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Optional

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from .spec import PlatformSpec, ServiceSpec

TEMPLATES = Path(__file__).resolve().parent / "templates"

# Pinned versions of everything the generated code installs. Bump here, regenerate, review the PR.
VERSIONS = {
    "azurerm": "~> 4.81",
    "random": "~> 3.7",
    "azuread": "~> 3.10",
    "envoy_gateway": "v1.9.1",
    "cert_manager": "v1.21.3",
    "kube_prometheus_stack": "94.5.0",
    "loki": "7.7.0",
    "jaeger": "4.20.1",
    "otel_collector": "0.184.3",
    "argocd": "10.20.4",
}


def _env() -> Environment:
    return Environment(loader=FileSystemLoader(str(TEMPLATES)), undefined=StrictUndefined, keep_trailing_newline=True,
                       variable_start_string="[[", variable_end_string="]]",
                       block_start_string="[%", block_end_string="%]",
                       comment_start_string="[#", comment_end_string="#]")


def repo_url(platform: PlatformSpec) -> str:
    return f"https://github.com/{platform.github_owner or 'OWNER'}/{platform.infra_repo}.git"


def render_bundle(bundle: str, platform: PlatformSpec, service: Optional[ServiceSpec] = None) -> dict[str, str]:
    """{relative output path: content} for one bundle ('platform' or 'service')."""
    env = _env()
    root = TEMPLATES / bundle
    ctx = {"p": platform.to_dict(), "s": service.to_dict() if service else None, "v": VERSIONS,
           "repo_url": repo_url(platform)}
    out: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        target = rel[:-3] if rel.endswith(".j2") else rel
        target = target.replace("__env__", platform.environment)
        if service is not None:
            target = target.replace("__svc__", service.name)
        text = env.get_template(f"{bundle}/{rel}").render(**ctx)
        out[target] = _tidy(text)
    return out


def _tidy(text: str) -> str:
    """Collapse the blank lines conditional blocks leave behind; end with exactly one newline."""
    lines, blank = [], 0
    for line in text.rstrip().splitlines():
        blank = blank + 1 if not line.strip() else 0
        if blank <= 1:
            lines.append(line.rstrip())
    return "\n".join(lines) + "\n"


def plan_files(platform: PlatformSpec, service: Optional[ServiceSpec], include_platform: bool) -> dict[str, str]:
    files: dict[str, str] = {}
    if include_platform:
        files.update(render_bundle("platform", platform))
    if service is not None:
        files.update(render_bundle("service", platform, service))
    return files


def write_files(files: dict[str, str], dest: Path) -> list[str]:
    dest.mkdir(parents=True, exist_ok=True)
    for rel, text in files.items():
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    terraform_fmt(dest)
    return sorted(files)


def terraform_fmt(dest: Path) -> bool:
    """Canonical Terraform formatting (what a human would run before committing). Skipped without terraform."""
    tf = shutil.which("terraform")
    if not tf or not (dest / "terraform").is_dir():
        return False
    subprocess.run([tf, "fmt", "-recursive", "-list=false", str(dest / "terraform")],  # nosec B603
                   capture_output=True, timeout=120, stdin=subprocess.DEVNULL)
    return True
