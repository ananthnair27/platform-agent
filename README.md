# platform-agent

A LangGraph agent that turns a service description into a reviewed pull request of **Azure platform code**:
Terraform for AKS, ACR, Key Vault, networking and managed identities; a Helm chart; an Argo CD Application;
Envoy Gateway routes with TLS; GitHub Actions that authenticate to Azure with OIDC; and the observability stack
(OpenTelemetry Collector, Prometheus, Grafana, Jaeger, Loki). It validates everything with `terraform validate`,
`helm lint`, `kubeconform`, policy rules and a secrets scan, and only then opens a PR in
[`platform-infra`](https://github.com/ananthnair27/platform-infra). It never applies anything.

It is the sibling of the [SDLC orchestrator](https://github.com/ananthnair27/software-development-agent):
that agent writes the application (the URL shortener), this one builds the place it runs.

```bash
pip install -r requirements.txt
python -m platform_agent run --service examples/services/url-shortener.yaml --out out/infra   # offline, no keys
python -m platform_agent run --description "Orders API in Go on port 8080, public at orders.example.com, \
  needs the DB password from Key Vault" --llm gateway                                             # model writes the spec
python -m platform_agent run --service examples/services/url-shortener.yaml --publish        # PR into platform-infra
```

- [How it works](#how-it-works)
- [Architecture: how every component connects](#architecture-how-every-component-connects)
- [What to install locally vs. what runs in AKS](#what-to-install-locally-vs-what-runs-in-aks)
- [Observability for the agents and the stack](#observability-for-the-agents-and-the-stack)
- [Security: no secrets in git](#security-no-secrets-in-git)
- [Interview explainer (one page)](#interview-explainer-one-page)
- [First deployment, step by step](#first-deployment-step-by-step)

## How it works

```mermaid
flowchart LR
    A([service spec YAML<br/>or free text]) --> I[intake-agent<br/>spec from file or model<br/>validated, 1 repair round]
    I --> P[plan-agent<br/>checkout infra repo<br/>platform needed?]
    P --> G[generate-agent<br/>reviewed templates<br/>deterministic]
    G --> V{validate-agent<br/>yaml · secrets · policy<br/>helm · kubeconform · terraform}
    V -- any check fails --> X([stop: nothing published])
    V -- all pass --> R[review-agent<br/>model risk review<br/>advisory]
    R --> PR[publish-agent<br/>branch + PR<br/>never main, never apply]
    PR --> H([human reviews plan, merges])
```

The key design choice: **the model decides _what_ to deploy, reviewed templates decide _how_.** The model only
produces a small, schema-checked service spec (name, port, hostname, Key Vault secret *names*, scaling). The
Terraform, Helm and YAML come from versioned templates in `platform_agent/templates/`, so output is deterministic,
diffable, and every security property (OIDC, Workload Identity, non-root, NetworkPolicy, no LoadBalancer
Services) is guaranteed by construction and then re-checked by the validation gate.

| Node | Model? | What it does |
|---|---|---|
| `intake-agent` | optional | Loads `examples/platform.yaml`. Service spec from `--service FILE`, or from `--description` via the model; invalid output goes back to the model once with the exact errors (self-correction), then the run stops. |
| `plan-agent` | no | Uses a checkout of the infra repo as the workspace. Generates the shared platform only if it is not there yet. |
| `generate-agent` | no | Renders templates, runs `terraform fmt`. |
| `validate-agent` | no | The gate (`platform_agent/validate.py`). Tools that are missing are reported as *skipped*, never passed. |
| `review-agent` | optional | The model reviews the diff and the check results for risks; the findings go into the PR body. |
| `publish-agent` | no | Branch `platform-agent/<svc>-<run>`, commit, push, PR. |

Same building blocks as the SDLC orchestrator: LangGraph `StateGraph`, the OpenAI / Langfuse AI Gateway /
Azure OpenAI providers with JSON-mode output contracts and bounded retries, Langfuse tracing, keys from env only.

**Output layout** (the `platform-infra` repo):

```
terraform/bootstrap/          state storage, GitHub OIDC identities, AKS admin group (a human runs once)
scripts/github-setup.sh       bootstrap outputs -> GitHub Actions variables + Environment (a human runs once)
.env.example                  every local setting with placeholders (copy to .env)
terraform/platform/           RG, VNet, AKS, ACR, Key Vault, static public IP
terraform/services/<svc>/     per-service managed identities, federated credentials, least-privilege roles
charts/<svc>/                 Helm chart (Deployment, Service, HPA, PDB, NetworkPolicy, ServiceMonitor,
                              SecretProviderClass, Gateway + HTTPRoute)
gitops/apps/                  Argo CD Applications (App of Apps): platform add-ons + one per service
gitops/platform-config/       GatewayClass, EnvoyProxy, shared Gateway, Let's Encrypt ClusterIssuer
ansible/                      day-0 Argo CD bootstrap, ops VM tooling
.github/workflows/            terraform plan/apply (OIDC), validate (gitleaks, helm, kubeconform)
app-ci/<svc>/                 workflow for the app repo: build, Trivy scan, push to ACR, bump the tag
```

## Architecture: how every component connects

```mermaid
flowchart TB
    subgraph GH[GitHub]
        AR[app repo<br/>URL_Shortner] -- "build, Trivy, push (OIDC)" --> ACR
        AR -- "PR: bump image tag" --> IR
        AG[platform-agent] -- "PR: Terraform, Helm, Argo CD" --> IR[platform-infra repo]
        IR -- "PR: terraform plan<br/>merge: apply (OIDC, approval)" --> TF[GitHub Actions]
    end

    subgraph AZ[Azure subscription]
        ENTRA[Entra ID<br/>users, groups,<br/>federated credentials]
        TF -- "OIDC token exchange" --> ENTRA
        TF -- "terraform apply" --> RES
        subgraph RES[Resources from Terraform]
            ACR[(ACR)]
            KV[(Key Vault)]
            ST[(Storage<br/>Terraform state)]
            PIP[Static public IP]
            subgraph AKS[AKS cluster]
                ARGO[Argo CD]
                EG[Envoy Gateway<br/>+ Envoy proxies]
                APP[service pods]
                CM[cert-manager]
                OTEL[OTel Collector<br/>daemonset]
                PROM[Prometheus]
                LOKI[Loki]
                JAE[Jaeger]
                GRAF[Grafana]
            end
        end
        LB[Azure Load Balancer]
    end

    ARGO -- "pulls git (GitOps)" --> IR
    ARGO -- "syncs Helm charts" --> APP
    USER((user)) -- HTTPS --> LB
    PIP --- LB
    LB -- L4 --> EG
    EG -- "L7 route, TLS" --> APP
    CM -- "Let's Encrypt certs" --> EG
    APP -- "Workload Identity token" --> ENTRA
    APP -- "CSI driver mounts secrets" --> KV
    AKS -- "kubelet identity pulls" --> ACR
    APP -- OTLP --> OTEL
    OTEL -- traces --> JAE
    OTEL -- metrics --> PROM
    OTEL -- logs --> LOKI
    PROM --> GRAF
    LOKI --> GRAF
    JAE --> GRAF
    ENTRA -. "SSO (OIDC)" .-> ARGO
    ENTRA -. "SSO (OIDC)" .-> GRAF
```

| Component | Role | Connects to |
|---|---|---|
| **Terraform** | Creates all Azure resources. State in Azure Storage (blob lease = lock, versioning, Entra-only auth). | Azure Resource Manager via the `azurerm` provider; runs in GitHub Actions. |
| **GitHub Actions** | CI/CD. Infra repo: `plan` on PR, `apply` on merge behind a protected Environment. App repo: build, scan, push. | Azure via **OIDC** (no stored secret), ACR, the infra repo (tag-bump PRs). |
| **Entra ID** | Identity for everything: humans (AKS Azure RBAC, Argo CD and Grafana SSO), pipelines and pods (federated credentials on managed identities). | Trusts GitHub's and AKS's OIDC issuers. |
| **Managed identities / Workload Identity** | Each pod's Kubernetes service account is federated to a user-assigned managed identity. | Entra ID, Key Vault, ACR. |
| **Service principals** | Used only where a managed identity can't be: e.g. an Entra app registration for Argo CD / Grafana SSO. CI uses managed identities with federated credentials instead of SP secrets. | Entra ID. |
| **AKS** | Kubernetes. Azure CNI Overlay + Cilium (network policy), Entra-only access, Workload Identity, AKV CSI add-on, autoscaling node pools across zones. | ACR (pull), Key Vault (CSI), Azure LB. |
| **ACR** | Container registry. No admin user: nodes pull with the kubelet identity, CI pushes with OIDC. | AKS, app CI. |
| **Key Vault** | Secrets. RBAC mode; each service can read only its own secrets (role scoped per secret). | Pods via the CSI driver + Workload Identity. |
| **Argo CD** | GitOps engine. Watches `platform-infra` main and makes the cluster match it. CI never runs `kubectl`. | The infra repo (pull), the Kubernetes API. |
| **Helm** | Packaging for each service (and for every add-on). Argo CD renders the charts. | Argo CD. |
| **Azure Load Balancer** | L4 entry point. Created by AKS for Envoy's `LoadBalancer` Service, bound to the static public IP. | Envoy. |
| **Envoy Gateway / Envoy** | L7 ingress implementing the Kubernetes Gateway API: TLS termination, host/path routing, redirects, retries, rate limits. `mergeGateways` puts every service's Gateway on one Envoy fleet and one IP. | Azure LB in front, services behind, cert-manager, OTel. |
| **cert-manager** | Issues and renews Let's Encrypt certificates for each Gateway listener (HTTP-01 through Envoy). | Envoy Gateway. |
| **Ansible** | Day-0 only: installs Argo CD and applies the root app; configures an ops/jump VM. (On AKS, most config management is GitOps, so Ansible's role is deliberately small.) | AKS API, VMs. |
| **OpenTelemetry Collector** | One pipe for all telemetry: receives OTLP from apps and agents, tails container logs, adds Kubernetes metadata, fans out. | Jaeger, Prometheus, Loki. |
| **Prometheus** | Metrics store (kube-prometheus-stack, with the Operator: ServiceMonitors in any namespace). | Grafana, Alertmanager. |
| **Loki** | Log store (OTLP ingestion, trace ids as structured metadata). | Grafana. |
| **Jaeger** | Trace store and UI (v2, built on the OTel Collector). Tempo is the drop-in alternative. | Grafana. |
| **Grafana** | One UI: dashboards, logs → trace links, trace → logs links. | Prometheus, Loki, Jaeger. |
| **Langfuse** | LLM-specific traces: prompts, responses, tokens, cost, per agent node. | The agents (also the AI Gateway for model calls). |

**Do you still need a load balancer if you have Envoy?** Yes. Envoy is the L7 proxy *inside* the cluster; something
has to get packets from the internet to the Envoy pods. On AKS that is the Azure Load Balancer that the cloud
provider creates for Envoy's `LoadBalancer` Service. The split is: Azure LB = L4, highly available entry and the
public IP; Envoy = L7 routing, TLS, policies. (Alternative: Application Gateway for Containers as the L7 tier; you'd
pick that for a managed WAF.)

## What to install locally vs. what runs in AKS

On your Mac (Homebrew):

```bash
brew install azure-cli terraform kubernetes-cli Azure/kubelogin/kubelogin helm argocd ansible gh \
             kubeconform gitleaks yq
brew install --cask docker            # Docker Desktop (or: brew install colima docker)
brew install k9s kind                 # optional: terminal UI for clusters; free local cluster to practice on
python3 -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt pytest
```

| Tool | Why you need it locally |
|---|---|
| Azure CLI (`az`) | Log in, run the one-time bootstrap, `az aks get-credentials`. |
| Terraform | Bootstrap stack; the agent's validator runs `terraform validate`. |
| kubectl + kubelogin | Talk to AKS with your Entra ID login (local accounts are disabled). |
| Helm | Validator (`helm lint`, `helm template`); the Ansible bootstrap installs Argo CD with it. |
| Argo CD CLI | Optional: inspect and sync apps from the terminal. |
| Ansible | Day-0 bootstrap playbook. |
| kubeconform, gitleaks | Validator checks (CI installs them too). |
| Docker | Build images locally; run the local observability stack. |
| GitHub CLI (`gh`) | Login used to open PRs if `GITHUB_TOKEN` is not set. |

Runs **inside AKS** (installed by Argo CD from git, nothing to download): Argo CD (bootstrapped once by Ansible),
Envoy Gateway, cert-manager, kube-prometheus-stack (Prometheus, Alertmanager, Grafana), Loki, Jaeger,
OpenTelemetry Collector, and your services. **Managed by Azure** (created by Terraform): AKS control plane, ACR,
Key Vault, Load Balancer, public IP, Storage, Entra ID. **SaaS**: GitHub (repos, Actions), Langfuse.

`python -m platform_agent tools` shows which CLIs it found.

## Observability for the agents and the stack

```mermaid
flowchart LR
    subgraph Agents
        SDLC[SDLC orchestrator]
        PA[platform-agent]
    end
    subgraph Stack[Services on AKS]
        S1[url-shortener]
        ENV[Envoy]
    end
    Agents -- "OTLP: spans per node,<br/>metrics, logs" --> C[OTel Collector]
    Stack -- "OTLP + container logs" --> C
    Agents -- "LLM calls: prompts,<br/>tokens, cost" --> LF[Langfuse]
    C -- traces --> J[Jaeger]
    C -- metrics --> P[Prometheus]
    C -- logs --> L[Loki]
    J & P & L --> GF[Grafana]
    LF -. "trace ids cross-linked" .- J
```

- **Two views, linked.** Langfuse answers *what did the model see and say, and what did it cost*. The OTel side
  answers *how long did each step take, how often do runs fail, which check fails most*. The OTel root span carries
  the Langfuse trace URL, and the Langfuse trace carries the OTel trace id, so you can jump between them.
- **Agent telemetry** (`platform_agent/telemetry.py`): span `platform-agent.run` with a child per LangGraph node;
  metrics `platform_agent_runs_total{status}`, `platform_agent_node_duration_seconds{node}`,
  `platform_agent_checks_total{check,result}`, `platform_agent_llm_tokens_total{role,type}`; Python logs with trace ids.
- **Stack telemetry**: every generated Deployment gets `OTEL_EXPORTER_OTLP_ENDPOINT` pointing at the node-local
  collector, a `ServiceMonitor` for `/metrics`, and its logs are tailed by the collector; Envoy sends access traces
  to the same collector.
- **Try it locally:**
  ```bash
  openssl rand -base64 18 > observability/local/.grafana-admin-password
  (cd observability/local && docker compose up -d)
  export OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318
  python -m platform_agent run --service examples/services/url-shortener.yaml --out out/infra
  open http://localhost:3000   # Agents -> platform-agent dashboard; Explore -> Jaeger for the run trace
  ```
  The in-cluster collector uses the same pipeline (`gitops/apps/platform/otel-collector.yaml` in the infra repo),
  so point the agents at it when they run in AKS.

## Security: no secrets in git

- **CI → Azure**: OIDC federated credentials on managed identities. Two identities: *plan* (read-only + state lock,
  trusted for pull requests) and *apply* (trusted only for the protected GitHub Environment). Nothing to leak or rotate.
- **Pods → Azure**: Workload Identity. Key Vault access is scoped per secret.
- **Humans → AKS**: Entra ID groups + Azure RBAC; local accounts disabled.
- **Repo hygiene**: `.gitignore` covers `.env`, `*.tfvars`, `*.tfstate`, kubeconfig; tenant/subscription/client IDs
  live in GitHub *variables*; gitleaks runs as a pre-commit hook (`pre-commit install`) and in CI on every commit;
  the validation gate scans generated files; Langfuse exports are masked.
- **Supply chain**: Trivy image scan before push; pin third-party Actions to commit SHAs for production (2026's
  trivy-action tag hijack is the cautionary tale).

## Interview explainer (one page)

**The one-liner.** "Two agents. One writes the application, the other writes the platform it runs on. Both only
open pull requests; Git is the source of truth, CI proves the change, a human merges, and GitOps rolls it out."

**Walk the request path, outside in.** A user hits `short.example.com`. DNS points at a static public IP owned by
an **Azure Load Balancer** (L4). It forwards to **Envoy** pods managed by **Envoy Gateway** (L7, Kubernetes Gateway
API): TLS terminates with a **cert-manager** Let's Encrypt cert, the HTTPRoute matches host and path, and Envoy
forwards to the service's ClusterIP. A **NetworkPolicy** only lets Envoy and the monitoring namespace in.

**Walk the identity story.** No secrets anywhere. GitHub Actions gets a short-lived OIDC token from GitHub, and
**Entra ID** trusts it because a **federated credential** on a managed identity says "tokens from repo X,
environment dev are me". Pods do the same thing with **Workload Identity**: AKS is an OIDC issuer, the pod's
service account is federated to its own managed identity, and the **AKV CSI driver** uses it to mount exactly the
**Key Vault** secrets that service is allowed to read. AKS nodes pull from **ACR** with the kubelet identity. People
use Entra groups for `kubectl` (Azure RBAC) and SSO into Argo CD and Grafana. **Service principals** with secrets are
the thing this design avoids.

**Walk a change.** A developer merges app code → the app repo's workflow builds, **Trivy**-scans, pushes to ACR
(OIDC) and opens a PR in `platform-infra` that bumps the image tag → merge → **Argo CD** sees git changed and syncs
the **Helm** chart. For infrastructure, the **platform-agent** opens a PR → `terraform plan` runs with the read-only
identity and is posted on the PR → a reviewer approves → merge → `terraform apply` runs with the apply identity
inside a protected GitHub Environment. **Terraform** state sits in Azure Storage with blob-lease locking.
**Ansible** did exactly one job: install Argo CD and the root App of Apps on day 0. After that, everything is git.

**Why push vs. pull?** CI never has cluster credentials. Argo CD pulls from git, so drift is auto-corrected
(self-heal), rollback is `git revert`, and the audit log is the git history.

**Observability.** Everything emits **OpenTelemetry** to one **Collector** per node, which fans out: traces to
**Jaeger**, metrics to **Prometheus**, logs to **Loki**, all in **Grafana** with log↔trace links. The agents are
observed the same way, plus **Langfuse** for prompts, tokens and cost, with trace ids cross-linked.

**Why is the agent safe?** The model never writes Terraform. It fills a small, validated spec; versioned templates
produce the code; a gate runs `terraform validate`, `helm lint`, `kubeconform`, policy rules and a secret scan; the
agent can only open a PR; humans and CI decide. If the model's spec is invalid it gets one repair round with the
exact errors, then the run stops.

**What I'd add for production.** Private AKS API + private endpoints for Key Vault/ACR/Storage; Azure Firewall
egress; Premium ACR with geo-replication; Loki/Tempo on Blob Storage; Alertmanager routes and SLOs; Azure Policy /
Gatekeeper constraints; multiple environments with promotion; Argo CD Projects per team; SHA-pinned Actions.

## First deployment, step by step

1. `az login`, then generate the infra code: `python -m platform_agent run --service examples/services/url-shortener.yaml --publish`
   (or `--out` into a local checkout of `platform-infra` and push yourself).
2. In `platform-infra`: `cp .env.example .env`, fill in the subscription and tenant IDs, `set -a; source .env; set +a`,
   then `cd terraform/bootstrap && terraform init && terraform apply` (once, as a subscription Owner). It creates the
   state storage, the GitHub OIDC identities and the Entra AKS-admin group.
3. `bash scripts/github-setup.sh` copies the bootstrap outputs (including `AKS_ADMIN_GROUP_OBJECT_IDS`) into the
   repo's Actions **variables** and creates the GitHub Environment `dev` with you as required reviewer.
4. Merge the agent's PR → the `terraform` workflow applies the platform, then the service stack, then opens a PR that
   writes the service's identity IDs into `charts/<svc>/values-dev.yaml`. Merge that too.
5. `az aks get-credentials ...`, `kubelogin convert-kubeconfig -l azurecli`, then
   `ansible-playbook ansible/playbooks/bootstrap-argocd.yml -i localhost, -c local`. Argo CD syncs everything.
6. Put the app's secret values in Key Vault (`az keyvault secret set ...`), point DNS at the gateway IP, and copy
   `app-ci/<svc>/build-and-push.yml` into the app repo.

Cost note: an AKS cluster with two pools, a Standard LB and public IP costs real money per hour. Run
`terraform destroy` (platform, then bootstrap) when you're not using it.

## Development

```bash
python -m pytest -q                      # 23 tests; uses terraform/helm/kubeconform when installed
python -m platform_agent validate out/infra
python -m platform_agent graph           # Mermaid of the LangGraph
```

Pinned versions of everything the generated code installs live in `platform_agent/render.py` (`VERSIONS`).
