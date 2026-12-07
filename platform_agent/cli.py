"""Command line interface.

  python -m platform_agent run --service examples/services/url-shortener.yaml          # offline, local folder
  python -m platform_agent run --description "a Go API on port 8080 ..." --llm gateway # model writes the spec
  python -m platform_agent run --service FILE --publish [--infra-repo OWNER/NAME]      # PR into the infra repo
  python -m platform_agent validate DIR        # run the validation gate on any folder
  python -m platform_agent graph               # print the LangGraph as Mermaid
  python -m platform_agent tools               # which local CLIs the validator can use

Common options: --platform FILE (default examples/platform.yaml), --out DIR, --with-platform/--no-platform,
--llm offline|gateway|openai|azure. Keys come from the environment only (see .env.example).
"""

from __future__ import annotations

import argparse
import json
import logging
import shutil
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import graph, telemetry, tracing, validate
from .llm import LLM_KINDS, LLMError, ResilientLLM, make_provider

ROOT = Path(__file__).resolve().parent.parent
RUNS = ROOT / "runs"
TOOLS = ["terraform", "helm", "kubeconform", "gitleaks", "git", "gh", "az", "kubectl", "kubelogin", "ansible",
         "argocd", "docker"]


def _printer(kind: str, data: dict) -> None:
    if kind == "node_started":
        print(f"-> {data['node']}", flush=True)
    elif kind == "node_finished" and data.get("stop_reason"):
        print(f"   stopped: {data['stop_reason']}", flush=True)
    elif kind == "check":
        mark = {"passed": "ok  ", "failed": "FAIL", "skipped": "skip"}[data["status"]]
        print(f"   {mark} {data['name']:<12} {data['target']}", flush=True)
        if data["status"] == "failed":
            print("        " + data["detail"].replace("\n", "\n        "), flush=True)
    elif kind == "spec_rejected":
        print(f"   model spec rejected (attempt {data['attempt']}), asking again with the errors", flush=True)


def cmd_run(args) -> int:
    run_id = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    run_dir = RUNS / run_id
    try:
        provider = make_provider(args.llm)
    except LLMError as err:
        print(f"error: {err}", file=sys.stderr)
        return 2
    from .spec import SpecError, load_platform
    try:
        platform = load_platform(args.platform)
    except SpecError as err:
        print(f"error: {err}", file=sys.stderr)
        return 2
    infra_repo = args.infra_repo or (f"{platform.github_owner}/{platform.infra_repo}" if platform.github_owner else "")
    if args.publish and not infra_repo:
        print("error: --publish needs --infra-repo OWNER/NAME or github_owner in the platform spec", file=sys.stderr)
        return 2
    opts = graph.Options(run_id=run_id, run_dir=run_dir, platform_file=Path(args.platform),
                         service_file=Path(args.service) if args.service else None,
                         description=args.description or "", llm=ResilientLLM(provider) if provider else None,
                         llm_kind=args.llm, out_dir=Path(args.out).resolve() if args.out else None,
                         with_platform=args.with_platform, publish=args.publish, infra_repo=infra_repo,
                         base=args.base, on_event=_printer)
    telemetry.setup()
    print(f"run {run_id}  llm={args.llm}  telemetry={'otlp' if telemetry.enabled() else 'off'}  "
          f"langfuse={'on' if tracing.enabled() else 'off'}")
    inputs = {"service_file": args.service, "description": args.description, "publish": args.publish}
    with telemetry.span("platform-agent.run", **{"agent.run_id": run_id, "agent.llm": args.llm}) as root_span:
        with tracing.trace_run(run_id, args.llm, inputs, telemetry.trace_id_hex(root_span)) as lf_root:
            telemetry.set_attributes(root_span, **{"langfuse.trace_url": tracing.trace_url(lf_root)})
            config: dict = {"run_name": "platform-graph", "metadata": {"run_id": run_id}}
            callbacks = tracing.graph_callbacks()
            if callbacks:
                config["callbacks"] = callbacks
            state = graph.build(opts).invoke({"status": "running"}, config=config)
            if lf_root is not None:
                lf_root.update(output={"status": state.get("status"), "stop_reason": state.get("stop_reason"),
                                       "pr": state.get("pr")})
        status = state.get("status", "failed")
        telemetry.set_attributes(root_span, **{"agent.status": status, "agent.service": (state.get("service") or {}).get("name", "")})
        if status not in ("generated", "published"):
            telemetry.mark_error(root_span, state.get("stop_reason", status))
    telemetry.record_run(status)
    summary = graph.write_summary(state, opts)
    tracing.shutdown()
    telemetry.shutdown()
    print(f"\nstatus: {status}" + (f"  ({summary['stop_reason']})" if summary["stop_reason"] else ""))
    if state.get("workspace"):
        print(f"workspace: {state['workspace']}")
    if (state.get("pr") or {}).get("url"):
        print(f"pull request: {state['pr']['url']}")
    print(f"summary: {run_dir / 'summary.json'}")
    return 0 if status in ("generated", "published") else 1


def cmd_validate(args) -> int:
    checks = validate.validate(Path(args.dir))
    print(validate.summary(checks))
    for c in checks:
        if c.status == "failed":
            print(f"\n{c.name} {c.target}:\n{c.detail}")
    return 0 if validate.passed(checks) else 1


def cmd_tools(args) -> int:
    found = {t: shutil.which(t) for t in TOOLS}
    for t, path in found.items():
        print(f"  {'ok  ' if path else 'miss'} {t:<11} {path or ''}")
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("platform_agent").setLevel(logging.INFO)
    ap = argparse.ArgumentParser(prog="python -m platform_agent", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="generate, validate and (optionally) publish")
    src = r.add_mutually_exclusive_group(required=True)
    src.add_argument("--service", help="service spec YAML")
    src.add_argument("--description", help="free-text service description (needs a model)")
    r.add_argument("--platform", default=str(ROOT / "examples" / "platform.yaml"))
    r.add_argument("--llm", choices=LLM_KINDS, default="offline")
    r.add_argument("--out", help="write into this folder (e.g. a local checkout of the infra repo)")
    pf = r.add_mutually_exclusive_group()
    pf.add_argument("--with-platform", dest="with_platform", action="store_true", default=None)
    pf.add_argument("--no-platform", dest="with_platform", action="store_false")
    r.add_argument("--publish", action="store_true", help="open a pull request in the infra repo")
    r.add_argument("--infra-repo", help="OWNER/NAME (default: github_owner/infra_repo from the platform spec)")
    r.add_argument("--base", default="main")
    r.set_defaults(fn=cmd_run)
    v = sub.add_parser("validate", help="run the validation gate on a folder")
    v.add_argument("dir")
    v.set_defaults(fn=cmd_validate)
    sub.add_parser("graph", help="print the agent graph as Mermaid").set_defaults(
        fn=lambda a: print(graph.mermaid()) or 0)
    sub.add_parser("tools", help="show which local CLIs are installed").set_defaults(fn=cmd_tools)
    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
