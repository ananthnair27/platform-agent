"""The agent as a LangGraph StateGraph.

    intake -> plan -> generate -> validate -> review -> publish
       |                             |
       +-- invalid spec: stop        +-- any check failed: stop (nothing is published)

  intake    load the platform spec; get the service spec from a file, or from the model (free text),
            then validate it. With a model, invalid output is sent back once with the exact errors.
  plan      prepare the workspace (a checkout of the infra repo, or a local folder) and decide what to
            generate: the shared platform only if the workspace does not have it yet, plus the service.
  generate  render the reviewed templates into the workspace (deterministic).
  validate  yaml, secrets, policy, helm lint/template, kubeconform, terraform fmt/init/validate.
  review    with a model: a risk review of the change for the PR description (advisory, not a gate).
  publish   with --publish: branch, commit, push, pull request. Never main, never apply.

Each node is traced twice: as an `<node>-agent` observation in Langfuse (LLM view) and as an
OpenTelemetry span with metrics (ops view; see telemetry.py).
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional, TypedDict

from langgraph.graph import END, START, StateGraph

from . import publish as gh
from . import render, telemetry, validate
from .llm import LLMError, ResilientLLM
from .spec import PlatformSpec, ServiceSpec, SpecError, load_platform, load_service, service_from_dict

log = logging.getLogger("platform_agent")
NODES = ["intake", "plan", "generate", "validate", "review", "publish"]
MAX_SPEC_REPAIRS = 1


class State(TypedDict, total=False):
    status: str                    # running | invalid_spec | validation_failed | generated | published | failed
    stop_reason: str
    service: dict
    assumptions: list
    workspace: str
    include_platform: bool
    target: dict
    changes: dict                  # {path: added|modified|unchanged}
    checks: list
    review: dict
    pr: dict
    timings: dict


@dataclass
class Options:
    run_id: str
    run_dir: Path
    platform_file: Path
    service_file: Optional[Path] = None
    description: str = ""
    llm: Optional[ResilientLLM] = None
    llm_kind: str = "offline"
    out_dir: Optional[Path] = None
    with_platform: Optional[bool] = None    # None = decide from the workspace
    publish: bool = False
    infra_repo: str = ""
    base: str = "main"
    on_event: Callable[[str, dict], None] = field(default=lambda kind, data: None)


def _node(name: str, fn: Callable[[State, Options], dict], opts: Options):
    """Wrap a node: OTel span + duration metric + event callback; exceptions become a failed run."""
    def run(state: State) -> dict:
        started = time.monotonic()
        opts.on_event("node_started", {"node": name})
        with telemetry.span(f"node.{name}", **{"agent.run_id": opts.run_id, "agent.node": name}) as span:
            try:
                update = fn(state, opts) or {}
                status = "ok"
            except (SpecError, LLMError, gh.PublishError) as err:
                update = {"status": "failed", "stop_reason": f"{name}: {err}"}
                status = "error"
                telemetry.mark_error(span, str(err))
            seconds = round(time.monotonic() - started, 3)
            telemetry.record_node(name, status, seconds)
            if update.get("status") in ("failed", "invalid_spec", "validation_failed"):
                telemetry.mark_error(span, update.get("stop_reason", ""))
        timings = dict(state.get("timings") or {})
        timings[name] = seconds
        update["timings"] = timings
        opts.on_event("node_finished", {"node": name, "seconds": seconds, "status": update.get("status", "running"),
                                        "stop_reason": update.get("stop_reason", "")})
        log.info("node %s finished in %.2fs", name, seconds, extra={"otel": {"agent.node": name,
                                                                              "agent.run_id": opts.run_id}})
        return update
    return run


# --------------------------------------------------------------------------------------------- nodes
def intake(state: State, o: Options) -> dict:
    platform = load_platform(o.platform_file)
    if o.service_file:
        svc = load_service(o.service_file)
        return {"status": "running", "service": svc.to_dict(), "assumptions": []}
    if not o.description.strip():
        return {"status": "invalid_spec", "stop_reason": "intake: give --service FILE or --description TEXT"}
    if o.llm is None:
        return {"status": "invalid_spec",
                "stop_reason": "intake: a free-text --description needs a model (--llm gateway|openai|azure)"}
    payload: dict[str, Any] = {"description": o.description, "platform": {
        "environment": platform.environment, "location": platform.location, "github_owner": platform.github_owner}}
    errors = ""
    for attempt in range(MAX_SPEC_REPAIRS + 1):
        if errors:
            payload["previous_errors"] = errors   # self-correction: the model sees exactly what was wrong
        raw = o.llm.generate("spec", payload, on_call=_llm_metrics)
        assumptions = raw.pop("assumptions", []) if isinstance(raw, dict) else []
        try:
            svc = service_from_dict(raw, "model spec")
            return {"status": "running", "service": svc.to_dict(), "assumptions": assumptions}
        except SpecError as err:
            errors = str(err)
            o.on_event("spec_rejected", {"attempt": attempt + 1, "errors": errors})
    return {"status": "invalid_spec", "stop_reason": f"intake: model spec still invalid: {errors}"}


def plan(state: State, o: Options) -> dict:
    platform = load_platform(o.platform_file)
    target: dict = {}
    if o.publish:
        ws = o.run_dir / "workspace"
        target = gh.checkout(o.infra_repo, ws, o.base)
    else:
        ws = o.out_dir or (o.run_dir / "workspace")
        ws.mkdir(parents=True, exist_ok=True)
    has_platform = (ws / "terraform" / "platform").is_dir()
    include = o.with_platform if o.with_platform is not None else not has_platform
    svc = ServiceSpec(**state["service"])
    files = render.plan_files(platform, svc, include)
    changes = {}
    for rel, text in files.items():
        p = ws / rel
        changes[rel] = "added" if not p.exists() else ("unchanged" if p.read_text() == text else "modified")
    return {"workspace": str(ws), "include_platform": include, "target": target, "changes": changes}


def generate(state: State, o: Options) -> dict:
    platform = load_platform(o.platform_file)
    svc = ServiceSpec(**state["service"])
    files = render.plan_files(platform, svc, state["include_platform"])
    render.write_files(files, Path(state["workspace"]))
    return {}


def run_validate(state: State, o: Options) -> dict:
    def on_check(c: validate.Check) -> None:
        telemetry.record_check(f"{c.name}:{c.target}", c.status)
        o.on_event("check", c.to_dict())
    checks = validate.validate(Path(state["workspace"]), on_check)
    result = {"checks": [c.to_dict() for c in checks]}
    if not validate.passed(checks):
        failed = [f"{c.name} {c.target}" for c in checks if c.status == "failed"]
        result.update(status="validation_failed", stop_reason="validate: failed " + ", ".join(failed))
    return result


def review(state: State, o: Options) -> dict:
    if o.llm is None:
        return {"review": {"skipped": "offline mode: no model review"}}
    ws = Path(state["workspace"])
    interesting = [p for p, c in state["changes"].items() if c != "unchanged" and not p.endswith((".md", ".tpl"))]
    files = {p: (ws / p).read_text()[:6000] for p in interesting[:40] if (ws / p).is_file()}
    payload = {"service": state["service"], "assumptions": state.get("assumptions", []),
               "checks": [c for c in state["checks"] if c["status"] != "passed"] or "all passed",
               "files": files}
    try:
        return {"review": o.llm.generate("review", payload, on_call=_llm_metrics)}
    except LLMError as err:   # advisory step: a model outage must not block a valid change
        return {"review": {"skipped": f"model review failed: {err}"}}


def run_publish(state: State, o: Options) -> dict:
    if not o.publish:
        return {"status": "generated"}
    svc = state["service"]["name"]
    title = (f"platform: bootstrap Azure platform and add {svc}" if state["include_platform"]
             else f"service: add or update {svc}")
    pr = gh.publish(Path(state["workspace"]), o.infra_repo, f"platform-agent/{svc}-{o.run_id}", title,
                    pr_body(state, o), o.base, empty=bool(state.get("target", {}).get("empty")))
    return {"status": "published" if pr["status"] == "opened" else "generated", "pr": pr}


def _llm_metrics(role: str, provider, seconds: float) -> None:
    telemetry.record_llm(role, provider.name, getattr(provider, "last_usage", None))


# --------------------------------------------------------------------------------------------- wiring
def build(o: Options):
    g = StateGraph(State)
    for name, fn in (("intake", intake), ("plan", plan), ("generate", generate), ("validate", run_validate),
                     ("review", review), ("publish", run_publish)):
        g.add_node(f"{name}-agent", _node(name, fn, o))
    stop = lambda s: END if s.get("status") in ("failed", "invalid_spec", "validation_failed") else "next"  # noqa: E731
    g.add_edge(START, "intake-agent")
    g.add_conditional_edges("intake-agent", stop, {"next": "plan-agent", END: END})
    g.add_conditional_edges("plan-agent", stop, {"next": "generate-agent", END: END})
    g.add_conditional_edges("generate-agent", stop, {"next": "validate-agent", END: END})
    g.add_conditional_edges("validate-agent", stop, {"next": "review-agent", END: END})
    g.add_edge("review-agent", "publish-agent")
    g.add_edge("publish-agent", END)
    return g.compile()


def mermaid() -> str:
    o = Options(run_id="x", run_dir=Path("."), platform_file=Path("."))
    return build(o).get_graph().draw_mermaid()


# --------------------------------------------------------------------------------------------- report
def pr_body(state: State, o: Options) -> str:
    svc = state["service"]
    changed = {p: c for p, c in state.get("changes", {}).items() if c != "unchanged"}
    lines = [f"Generated by **platform-agent** run `{o.run_id}` (LLM: {o.llm_kind}).", "",
             "## What this changes", ""]
    if state.get("include_platform"):
        lines.append("- **Shared Azure platform**: Terraform bootstrap and platform stacks, Argo CD apps for Envoy "
                     "Gateway, cert-manager and the observability stack, Ansible bootstrap, CI workflows.")
    lines.append(f"- **Service `{svc['name']}`**: managed identities and Key Vault roles (Terraform), Helm chart, "
                 f"Argo CD Application" + (", app CI workflow" if svc.get("app_repo") else "") + ".")
    if state.get("assumptions"):
        lines += ["", "## Assumptions the model made", ""] + [f"- {a}" for a in state["assumptions"]]
    lines += ["", "## Validation (before this PR was opened)", "", "| Check | Target | Result |", "|---|---|---|"]
    lines += [f"| {c['name']} | `{c['target']}` | {c['status']} |" for c in state.get("checks", [])]
    rv = state.get("review") or {}
    if rv.get("findings"):
        lines += ["", "## Model review (advisory)", "", rv.get("summary", ""), ""]
        lines += [f"- **{f.get('severity', '?')}** `{f.get('file', '')}`: {f.get('issue', '')} "
                  f"Fix: {f.get('recommendation', '')}" for f in rv["findings"]]
    elif rv.get("skipped"):
        lines += ["", f"_Model review skipped: {rv['skipped']}_"]
    lines += ["", f"## Files ({len(changed)})", "", "<details><summary>show</summary>", ""]
    lines += [f"- {c}: `{p}`" for p, c in sorted(changed.items())] + ["", "</details>", "",
              "Merging runs `terraform apply` behind the protected environment, then Argo CD syncs the cluster."]
    return "\n".join(lines)


def write_summary(state: State, o: Options) -> dict:
    data = {"run_id": o.run_id, "status": state.get("status"), "stop_reason": state.get("stop_reason", ""),
            "service": state.get("service"), "assumptions": state.get("assumptions", []),
            "workspace": state.get("workspace"), "include_platform": state.get("include_platform"),
            "checks": state.get("checks", []), "review": state.get("review"), "pr": state.get("pr"),
            "timings": state.get("timings", {})}
    o.run_dir.mkdir(parents=True, exist_ok=True)
    (o.run_dir / "summary.json").write_text(json.dumps(data, indent=2, default=str))
    return data
