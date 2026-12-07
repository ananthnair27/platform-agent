"""Git and GitHub: check out the infra repo as the agent's workspace, and open a pull request.

The agent never pushes to main and never applies anything. Its output is a PR; the infra repo's own
CI (terraform plan, helm lint, kubeconform, gitleaks) runs on it, and a human merges. Merging is
what triggers terraform apply (GitHub Actions, behind a protected Environment) and the rollout
(Argo CD watches main).

Auth: GITHUB_TOKEN (a fine-grained PAT with Contents + Pull requests write on the infra repo) or,
if unset, the GitHub CLI's login (`gh auth token`). The token is passed to git through an env-only
http.extraheader, so it is never on a command line, in .git/config, or in a log.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional

API = "https://api.github.com"
REPO_RX = re.compile(r"^([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)$")


class PublishError(Exception):
    pass


def resolve_token() -> Optional[str]:
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        return token
    gh = shutil.which("gh")
    if gh:
        try:
            out = subprocess.run([gh, "auth", "token"], capture_output=True, text=True, timeout=15,  # nosec B603
                                 stdin=subprocess.DEVNULL)
            if out.returncode == 0 and out.stdout.strip():
                return out.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
    return None


def redact(text: str, token: Optional[str]) -> str:
    if token:
        text = text.replace(token, "***")
        text = text.replace(base64.b64encode(f"x-access-token:{token}".encode()).decode(), "***")
    return text


def git(args: list[str], cwd: Path, token: Optional[str] = None, check: bool = True) -> str:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    if token:
        auth = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
                   GIT_CONFIG_VALUE_0=f"AUTHORIZATION: basic {auth}")
    out = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, env=env, timeout=300,  # nosec
                         stdin=subprocess.DEVNULL)
    if check and out.returncode != 0:
        raise PublishError(f"git {args[0]} failed: {redact((out.stderr or out.stdout).strip(), token)[-600:]}")
    return out.stdout


def parse_repo(spec: str) -> tuple[str, str]:
    m = REPO_RX.match(spec.strip())
    if not m:
        raise PublishError(f"'{spec}' is not OWNER/NAME")
    return m.group(1), m.group(2)


class GitHub:
    def __init__(self, token: str, owner: str, repo: str) -> None:
        self.token, self.owner, self.repo = token, owner, repo

    def call(self, method: str, path: str, body: Optional[dict] = None):
        req = urllib.request.Request(f"{API}/repos/{self.owner}/{self.repo}{path}", method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Authorization": f"Bearer {self.token}",
                                              "Accept": "application/vnd.github+json",
                                              "X-GitHub-Api-Version": "2022-11-28",
                                              "User-Agent": "platform-agent"})
        try:
            with urllib.request.urlopen(req, timeout=30) as res:  # nosec B310 - fixed https host
                return json.loads(res.read() or b"null")
        except urllib.error.HTTPError as err:
            detail = redact(err.read().decode("utf-8", "replace")[:400], self.token)
            raise PublishError(f"GitHub {method} {path}: HTTP {err.code}: {detail}") from None

    def open_pull(self, head: str, base: str, title: str, body: str) -> dict:
        existing = self.call("GET", f"/pulls?state=open&head={self.owner}:{head}&base={base}")
        if existing:
            return self.call("PATCH", f"/pulls/{existing[0]['number']}", {"title": title, "body": body})
        return self.call("POST", "/pulls", {"title": title, "head": head, "base": base, "body": body})


def checkout(repo: str, dest: Path, base: str = "main") -> dict:
    """Shallow-clone OWNER/NAME's base branch into dest (the agent's workspace). Handles an empty repo."""
    owner, name = parse_repo(repo)
    token = resolve_token()
    if not token:
        raise PublishError("no GitHub credentials: set GITHUB_TOKEN or run `gh auth login`")
    dest.mkdir(parents=True, exist_ok=True)
    url = f"https://github.com/{owner}/{name}.git"
    git(["init", "-q", "-b", base], dest)
    git(["remote", "add", "origin", url], dest)
    heads = git(["ls-remote", "--heads", "origin", base], dest, token)
    empty = not heads.strip()
    if not empty:
        git(["fetch", "-q", "--depth", "1", "origin", base], dest, token)
        git(["checkout", "-q", "-B", base, "FETCH_HEAD"], dest)
    return {"repo": repo, "base": base, "empty": empty, "path": str(dest)}


def publish(workspace: Path, repo: str, branch: str, title: str, body: str, base: str = "main",
            empty: bool = False) -> dict:
    """Commit the workspace's changes on `branch`, push it, open (or update) a PR into `base`."""
    owner, name = parse_repo(repo)
    token = resolve_token()
    if not token:
        raise PublishError("no GitHub credentials: set GITHUB_TOKEN or run `gh auth login`")
    ident = ["-c", "user.name=platform-agent", "-c", "user.email=platform-agent@users.noreply.github.com"]
    if empty:
        # A PR needs a base branch: seed main with a one-line README, then propose everything else.
        seed = workspace / ".seed"
        seed.mkdir(exist_ok=True)
        git(["init", "-q", "-b", base], seed)
        (seed / "README.md").write_text(f"# {name}\n\nPlatform code generated by platform-agent. See open PRs.\n")
        git(["add", "README.md"], seed)
        git([*ident, "commit", "-q", "-m", "Initial commit"], seed)
        git(["push", f"https://github.com/{owner}/{name}.git", f"HEAD:refs/heads/{base}"], seed, token)
        shutil.rmtree(seed)
        git(["fetch", "-q", "--depth", "1", "origin", base], workspace, token)
        git(["reset", "-q", "FETCH_HEAD"], workspace)   # generated files stay as working-tree changes
        deleted = [f for f in git(["ls-files", "--deleted"], workspace).splitlines() if f]
        if deleted:                                      # keep seed files the agent did not generate
            git(["checkout", "--", *deleted], workspace)
    git(["checkout", "-q", "-B", branch], workspace)
    git(["add", "-A"], workspace)
    status = git(["status", "--porcelain"], workspace)
    if not status.strip():
        return {"status": "no_changes", "branch": branch}
    git([*ident, "commit", "-q", "-m", title], workspace)
    git(["push", "-q", "-f", "origin", f"HEAD:refs/heads/{branch}"], workspace, token)
    pr = GitHub(token, owner, name).open_pull(branch, base, title, body)
    return {"status": "opened", "branch": branch, "url": pr.get("html_url"), "number": pr.get("number"),
            "files": len(status.strip().splitlines())}
