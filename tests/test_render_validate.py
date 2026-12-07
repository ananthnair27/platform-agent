from pathlib import Path

import yaml

from platform_agent import validate
from platform_agent.render import plan_files, write_files
from platform_agent.spec import load_platform, load_service, service_from_dict

ROOT = Path(__file__).resolve().parent.parent
PLATFORM = load_platform(ROOT / "examples" / "platform.yaml")
SERVICE = load_service(ROOT / "examples" / "services" / "url-shortener.yaml")


def test_rendering_is_deterministic():
    assert plan_files(PLATFORM, SERVICE, True) == plan_files(PLATFORM, SERVICE, True)


def test_service_only_bundle_has_no_platform_files():
    files = plan_files(PLATFORM, SERVICE, include_platform=False)
    assert "terraform/services/url-shortener/main.tf" in files
    assert not any(p.startswith("terraform/platform/") for p in files)


def test_internal_service_has_no_route_secrets_or_ci():
    svc = service_from_dict({"name": "worker", "image": "worker", "port": 9000})
    files = plan_files(PLATFORM, svc, include_platform=False)
    assert "azurerm_role_assignment\" \"secret_reader" not in files["terraform/services/worker/main.tf"]
    assert "ci_acr_push" not in files["terraform/services/worker/main.tf"]
    values = yaml.safe_load(files["charts/worker/values.yaml"])
    assert values["route"]["hostname"] == "" and values["keyVault"]["secrets"] == []


def test_generated_tree_passes_the_gate(tmp_path):
    write_files(plan_files(PLATFORM, SERVICE, True), tmp_path)
    checks = validate.validate(tmp_path)
    failed = [c for c in checks if c.status == "failed"]
    assert not failed, "\n".join(f"{c.name} {c.target}: {c.detail}" for c in failed)
    assert not list(tmp_path.rglob(".terraform")), "validation must not leave terraform artifacts behind"


def test_no_secret_shaped_values_in_generated_files(tmp_path):
    write_files(plan_files(PLATFORM, SERVICE, True), tmp_path)
    assert validate.check_secrets(tmp_path)[0].status == "passed"


def test_policy_catches_unsafe_manifests_and_workflows(tmp_path):
    bad_deploy = yaml.safe_dump({"kind": "Deployment", "metadata": {"name": "x"}, "spec": {"template": {
        "metadata": {"labels": {}}, "spec": {"containers": [{"name": "app", "image": "nginx:latest"}]}}}})
    bad_svc = yaml.safe_dump({"kind": "Service", "metadata": {"name": "x"}, "spec": {"type": "LoadBalancer"}})
    (tmp_path / ".github" / "workflows").mkdir(parents=True)
    (tmp_path / ".github" / "workflows" / "deploy.yml").write_text(
        "on: push\njobs:\n  a:\n    steps:\n      - uses: azure/login@v2\n        with:\n          creds: ${{ secrets.X }}\n")
    (tmp_path / "main.tf").write_text('resource "x" "y" {\n  admin_enabled = true\n}\n')
    detail = validate.check_policy(tmp_path, {"x": bad_deploy + "---\n" + bad_svc})[0].detail
    for expected in ("runAsNonRoot", "workload.identity", "no explicit tag", "limits", "LoadBalancer",
                     "id-token", "stored credential", "ACR admin"):
        assert expected in detail, expected


def test_secret_scan_catches_a_key(tmp_path):
    (tmp_path / "values.yaml").write_text("apiKey: sk-" + "a" * 40 + "\n")
    assert validate.check_secrets(tmp_path)[0].status == "failed"
