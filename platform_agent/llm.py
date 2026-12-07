"""Model providers (same three as the SDLC orchestrator) behind one small interface.

* OpenAIProvider          - the OpenAI API directly (LangChain ChatOpenAI, JSON mode).      --llm openai
* LangfuseGatewayProvider - OpenAI models through the Langfuse AI Gateway (key lives there). --llm gateway
* AzureOpenAIProvider     - Azure OpenAI (LangChain AzureChatOpenAI, JSON mode).             --llm azure

The model has exactly two jobs, each with an output contract checked before anything uses it:

* spec   - turn a free-text service description into a ServiceSpec (then validated by spec.py).
* review - read the generated files and the validator results, and list risks for the PR description.

The model never writes Terraform or YAML directly: reviewed templates do (render.py). That keeps the
output deterministic, diffable and policy-checked, and is the main safety argument of this design.
Offline mode (`--llm offline`, the default) needs no model: it works from a spec file and skips review.
"""

from __future__ import annotations

import json
import os
import threading
import time
from typing import Optional

from . import tracing


class TransientError(Exception):
    """Worth retrying: timeouts, 429/5xx, output that broke its contract."""


class LLMError(Exception):
    """Not worth retrying: bad key, unknown model, 4xx."""


CONTRACTS: dict[str, list[str]] = {
    "spec": ["name", "image", "port"],
    "review": ["summary", "findings"],
}

SHAPES = {
    "spec": {"name": "url-shortener", "description": "one line", "image": "url-shortener", "port": 8080,
             "hostname": "short.example.com or empty", "path_prefix": "/", "health_path": "/healthz",
             "metrics_path": "/metrics or empty", "min_replicas": 2, "max_replicas": 5,
             "cpu_request": "100m", "cpu_limit": "500m", "memory_request": "128Mi", "memory_limit": "256Mi",
             "env": {"LOG_LEVEL": "info"},
             "secrets": [{"key_vault_secret": "url-shortener-db-password", "env": "DB_PASSWORD"}],
             "app_repo": "owner/name or empty", "assumptions": ["each default you chose and why"]},
    "review": {"summary": "two sentences", "findings": [
        {"severity": "low|medium|high", "file": "path", "issue": "...", "recommendation": "..."}]},
}

SYSTEM_PROMPTS = {
    "spec": "You are a senior platform engineer on an Azure AKS platform. Turn the service description into a "
            "deployment spec. Use only the fields shown. Never put a secret value anywhere: a secret is a Key Vault "
            "secret NAME plus the env var it is mounted as. Use an unprivileged port (>=1024), DNS-label names, an "
            "explicit image tag, and safe defaults for anything not stated, listing each default under "
            "'assumptions'. Reply with JSON only.",
    "review": "You are a principal cloud security and reliability reviewer. You get generated Terraform, Helm, "
              "Argo CD and GitHub Actions files for Azure AKS, and the results of terraform validate, helm lint, "
              "kubeconform and policy checks. List concrete risks (security, cost, availability, operability) with "
              "the file and a fix. Do not repeat checks that passed. Reply with JSON only.",
}


def messages(role: str, payload: dict) -> list[dict]:
    hint = f" Required keys: {CONTRACTS[role]}. Exact shape: {json.dumps(SHAPES[role])}"
    return [{"role": "system", "content": SYSTEM_PROMPTS[role] + hint},
            {"role": "user", "content": json.dumps(payload, default=str)[:60000]}]


def validate_contract(role: str, data: object) -> dict:
    if not isinstance(data, dict):
        raise TransientError(f"{role}: model output is not a JSON object")
    missing = [k for k in CONTRACTS[role] if k not in data]
    if missing:
        raise TransientError(f"{role}: model output missing keys {missing}")
    if role == "review" and not isinstance(data.get("findings"), list):
        raise TransientError("review: 'findings' must be a list")
    return data


class _ChatJSONProvider:
    """A LangChain chat model in JSON mode. Retries are done by ResilientLLM (client max_retries=0)."""
    name = "chat-model"
    run_name = "call-chat-model"

    def __init__(self, chat, model: str) -> None:
        self.model = model
        self.chat = chat.bind(response_format={"type": "json_object"})
        self.last_usage: Optional[dict] = None

    def generate(self, role: str, payload: dict) -> dict:
        import openai
        self.last_usage = None
        try:
            config = {"run_name": self.run_name, "callbacks": tracing.llm_callbacks(),
                      "metadata": {"role": role, "model": self.model, "provider": self.name}}
            msg = tracing.outside_graph_callbacks(self.chat.invoke, messages(role, payload), config=config)
        except (openai.APITimeoutError, openai.APIConnectionError) as err:
            raise TransientError(f"{self.name} unreachable: {type(err).__name__}") from None
        except openai.APIStatusError as err:
            detail = f"{self.name} HTTP {err.status_code}: {tracing.mask_text(str(err))[:300]}"
            if err.status_code in (408, 429) or err.status_code >= 500:
                raise TransientError(detail) from None
            raise LLMError(detail) from None
        usage = getattr(msg, "usage_metadata", None) or {}
        self.last_usage = {k: int(usage[k]) for k in ("input_tokens", "output_tokens", "total_tokens")
                           if isinstance(usage.get(k), (int, float))} or None
        try:
            return json.loads(msg.content)
        except (TypeError, ValueError):
            raise TransientError(f"{self.name} returned content that is not valid JSON") from None


class OpenAIProvider(_ChatJSONProvider):
    """OPENAI_API_KEY (required), OPENAI_MODEL (default below), OPENAI_BASE_URL (optional)."""
    name = "openai"
    run_name = "call-openai"
    ENV = ("OPENAI_API_KEY",)
    DEFAULT_MODEL = "gpt-6.2-sol"

    def __init__(self, api_key: str, model: str = DEFAULT_MODEL, base_url: Optional[str] = None,
                 timeout: float = 120.0) -> None:
        from langchain_openai import ChatOpenAI
        kwargs = {"base_url": base_url} if base_url else {}
        super().__init__(ChatOpenAI(model=model, api_key=api_key, timeout=timeout, max_retries=0, **kwargs), model)

    @classmethod
    def configured(cls) -> bool:
        return all(os.environ.get(v) for v in cls.ENV)

    @classmethod
    def from_env(cls):
        return cls(os.environ["OPENAI_API_KEY"], os.environ.get("OPENAI_MODEL") or cls.DEFAULT_MODEL,
                   os.environ.get("OPENAI_BASE_URL") or None)


class LangfuseGatewayProvider(OpenAIProvider):
    """LANGFUSE_GATEWAY_HOST + LANGFUSE_GATEWAY_KEY. Chat Completions at <host>/openai/v1.

    Gateway model IDs are "<connection>:<model>". LANGFUSE_GATEWAY_MODEL sets one directly; otherwise
    OPENAI_MODEL (or the default) is matched against GET <host>/openai/v1/models on the first call.
    """
    name = "langfuse-gateway"
    run_name = "call-langfuse-gateway"
    ENV = ("LANGFUSE_GATEWAY_HOST", "LANGFUSE_GATEWAY_KEY")

    def __init__(self, api_key: str, model: str, base_url: str, timeout: float = 120.0) -> None:
        self._key, self._base, self._timeout = api_key, base_url, timeout
        self._resolved = ":" in model
        self._lock = threading.Lock()
        super().__init__(api_key, model, base_url, timeout)

    @staticmethod
    def base_url(host: str) -> str:
        host = host.strip().rstrip("/")
        for suffix in ("/openai/v1", "/openai"):
            if host.endswith(suffix):
                host = host[: -len(suffix)]
        return host + "/openai/v1"

    @classmethod
    def from_env(cls):
        model = os.environ.get("LANGFUSE_GATEWAY_MODEL") or os.environ.get("OPENAI_MODEL") or cls.DEFAULT_MODEL
        return cls(os.environ["LANGFUSE_GATEWAY_KEY"], model, cls.base_url(os.environ["LANGFUSE_GATEWAY_HOST"]))

    def resolve_model(self) -> str:
        import httpx
        with self._lock:
            if self._resolved:
                return self.model
            url = self._base.rstrip("/") + "/models"
            try:
                resp = httpx.get(url, headers={"Authorization": f"Bearer {self._key}"}, timeout=15.0)
            except httpx.HTTPError as err:
                raise TransientError(f"{self.name} unreachable: {type(err).__name__} for GET {url}") from None
            if resp.status_code != 200:
                raise LLMError(f"{self.name} HTTP {resp.status_code} for GET {url} "
                               "(is the gateway key for this region's host?)")
            ids = [m.get("id") for m in resp.json().get("data", []) if isinstance(m, dict)]
            matches = [i for i in ids if i == self.model or str(i).split(":", 1)[-1] == self.model]
            if len(matches) != 1:
                raise LLMError(f"{self.name}: model '{self.model}' not uniquely offered by the gateway; set "
                               f"LANGFUSE_GATEWAY_MODEL to one of: {', '.join(map(str, ids[:25])) or 'none'}")
            from langchain_openai import ChatOpenAI
            self.model = matches[0]
            self.chat = ChatOpenAI(model=self.model, api_key=self._key, base_url=self._base, timeout=self._timeout,
                                   max_retries=0).bind(response_format={"type": "json_object"})
            self._resolved = True
            return self.model

    def generate(self, role: str, payload: dict) -> dict:
        self.resolve_model()
        return super().generate(role, payload)


class AzureOpenAIProvider(_ChatJSONProvider):
    """AZURE_OPENAI_ENDPOINT, AZURE_OPENAI_API_KEY, AZURE_OPENAI_DEPLOYMENT (+ AZURE_OPENAI_API_VERSION)."""
    name = "azure-openai"
    run_name = "call-azure-openai"
    ENV = ("AZURE_OPENAI_ENDPOINT", "AZURE_OPENAI_API_KEY", "AZURE_OPENAI_DEPLOYMENT")

    def __init__(self, endpoint: str, api_key: str, deployment: str, api_version: str = "2024-10-21") -> None:
        from langchain_openai import AzureChatOpenAI
        super().__init__(AzureChatOpenAI(azure_endpoint=endpoint, api_key=api_key, azure_deployment=deployment,
                                         api_version=api_version, temperature=0, timeout=60.0, max_retries=0),
                         deployment)

    @classmethod
    def configured(cls) -> bool:
        return all(os.environ.get(v) for v in cls.ENV)

    @classmethod
    def from_env(cls):
        return cls(os.environ["AZURE_OPENAI_ENDPOINT"], os.environ["AZURE_OPENAI_API_KEY"],
                   os.environ["AZURE_OPENAI_DEPLOYMENT"], os.environ.get("AZURE_OPENAI_API_VERSION", "2024-10-21"))


PROVIDERS = {"gateway": LangfuseGatewayProvider, "openai": OpenAIProvider, "azure": AzureOpenAIProvider}
LLM_KINDS = ["offline", *PROVIDERS]


def make_provider(kind: str):
    """The provider for --llm KIND, or None for offline. Raises LLMError naming missing env vars."""
    if kind == "offline":
        return None
    cls = PROVIDERS.get(kind)
    if cls is None:
        raise LLMError(f"unknown --llm {kind}; choose one of {LLM_KINDS}")
    if not cls.configured():
        raise LLMError(f"--llm {kind} needs {', '.join(cls.ENV)} in the environment (see .env.example)")
    return cls.from_env()


class ResilientLLM:
    """Bounded retries with exponential backoff around one provider, plus the output contract check."""

    def __init__(self, provider, max_retries: int = 2, backoff: float = 1.0) -> None:
        self.provider, self.max_retries, self.backoff = provider, max_retries, backoff

    @property
    def name(self) -> str:
        return self.provider.name

    def generate(self, role: str, payload: dict, on_call=None) -> dict:
        last: Optional[Exception] = None
        with tracing.llm_request(role, payload) as obs:
            for attempt in range(self.max_retries + 1):
                started = time.monotonic()
                try:
                    result = validate_contract(role, self.provider.generate(role, payload))
                    if on_call:
                        on_call(role, self.provider, time.monotonic() - started)
                    if obs is not None:
                        obs.update(output=result)
                    return result
                except TransientError as err:
                    last = err
                    tracing.event("retry-llm-call", "WARNING", role=role, attempt=attempt + 1, error=str(err))
                    if attempt < self.max_retries:
                        time.sleep(self.backoff * (2 ** attempt))
        raise LLMError(f"{role}: model call failed after {self.max_retries + 1} attempts: {last}")
