from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from .config import Config, ConfigError
from .meta import PostingError, TransientError

GITHUB_API_BASE = "https://api.github.com"
GITHUB_RAW_BASE = "https://raw.githubusercontent.com"
# GitHub blocks files over 100 MiB. Keep a small margin.
MAX_GITHUB_FILE_BYTES = 95 * 1024 * 1024


class GitHubHost:
    """Commits media to a public GitHub repo and returns public raw URLs.

    Uses the Git Data API (blobs -> tree -> commit -> ref update), which is the
    documented path for files up to GitHub's size limit.
    """

    def __init__(self, cfg: Config, api_base: str = GITHUB_API_BASE) -> None:
        problems = cfg.github_errors()
        if problems:
            raise ConfigError("; ".join(problems))
        owner, repo = cfg.github_repo.split("/", 1)
        self.cfg = cfg
        self.owner = owner.strip()
        self.repo = repo.strip()
        self.api_base = api_base.rstrip("/")
        self._repo_info: Optional[Dict[str, Any]] = None
        self._default_branch: Optional[str] = None

    # ----- low-level API -----

    @property
    def _repo_path(self) -> str:
        owner = quote(self.owner, safe="")
        repo = quote(self.repo, safe="")
        return f"/repos/{owner}/{repo}"

    @property
    def _display_repo(self) -> str:
        return f"{self.owner}/{self.repo}"

    def _error_from_response(
        self,
        status: int,
        payload: Dict[str, Any],
        raw: str,
        headers: Any,
    ) -> Exception:
        message = str(payload.get("message") or raw[:300] or f"HTTP {status}")
        errors = payload.get("errors")
        if errors:
            message += f" ({json.dumps(errors)[:300]})"
        lower = message.lower()
        remaining = ""
        try:
            remaining = str(headers.get("X-RateLimit-Remaining", ""))
        except AttributeError:
            remaining = ""
        if status == 429 or (
            status == 403
            and ("rate limit" in lower or remaining == "0")
        ):
            return TransientError(f"GitHub rate limit reached: {message}")
        if status >= 500:
            return TransientError(f"GitHub API error {status}: {message}")
        hints = {
            401: "GitHub token is invalid or expired. Run ./ap setup-github to update it.",
            403: (
                "The GitHub token needs Contents read and write access to this "
                "repository (fine-grained token), or the repo/branch is protected. "
                "If the commit touches .github/workflows, it also needs "
                "Workflows: Read and write."
            ),
            404: (
                "Repository, branch, or file not found. Check the repo name and "
                "that the token can access it."
            ),
            409: (
                "The GitHub repository is empty. Create it with a README so the "
                "branch has an initial commit, then retry."
            ),
            422: (
                "GitHub rejected the update (branch protection, file size, or "
                "an invalid path). Check the repository settings and the error above."
            ),
        }
        hint = hints.get(status, "")
        text = f"GitHub API error {status}: {message}"
        return PostingError(text + (f". Hint: {hint}" if hint else ""))

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[Dict[str, str]] = None,
        body: Optional[Dict[str, Any]] = None,
        timeout: int = 60,
        not_found_ok: bool = False,
    ) -> Optional[Dict[str, Any]]:
        url = self.api_base + path
        if params:
            url += "?" + urlencode(params)
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {self.cfg.github_token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "social-auto-poster",
        }
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = Request(url, data=data, headers=headers, method=method)
        try:
            with urlopen(request, timeout=timeout) as response:
                raw = response.read().decode("utf-8", "replace")
                status = getattr(response, "status", 200)
                response_headers = response.headers
        except HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            try:
                payload = json.loads(raw) if raw.strip() else {}
            except json.JSONDecodeError:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            if exc.code == 404 and not_found_ok:
                return None
            raise self._error_from_response(
                exc.code, payload, raw, exc.headers
            ) from None
        except (URLError, TimeoutError, OSError) as exc:
            raise TransientError(f"Network error while contacting GitHub: {exc}") from None
        if not raw.strip():
            payload = {}
        else:
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                raise PostingError(
                    f"GitHub API returned a non-JSON response (HTTP {status}): {raw[:300]}"
                ) from None
        if not isinstance(payload, dict):
            raise PostingError(f"Unexpected GitHub API response: {raw[:300]}")
        if status >= 400:
            if status == 404 and not_found_ok:
                return None
            raise self._error_from_response(
                status, payload, raw, response_headers
            )
        return payload

    # ----- repository helpers -----

    def repo_info(self) -> Dict[str, Any]:
        if self._repo_info is None:
            data = self._request("GET", self._repo_path) or {}
            if data.get("private"):
                raise PostingError(
                    f"GitHub repository {self._display_repo} is private. Meta's "
                    "servers can only fetch raw URLs from a public repository; "
                    "make the repository public and try again."
                )
            if data.get("archived"):
                raise PostingError(
                    f"GitHub repository {self._display_repo} is archived and "
                    "cannot receive new commits."
                )
            self._repo_info = data
        return self._repo_info

    def branch(self) -> str:
        if self.cfg.github_branch:
            return self.cfg.github_branch
        if self._default_branch is None:
            self._default_branch = str(
                self.repo_info().get("default_branch") or "main"
            )
        return self._default_branch

    def _head(self, branch: str) -> str:
        payload = self._request(
            "GET",
            f"{self._repo_path}/git/ref/heads/{quote(branch, safe='/')}",
        ) or {}
        sha = (payload.get("object") or {}).get("sha")
        if not sha:
            raise PostingError("GitHub did not return the branch's head commit.")
        return str(sha)

    def _tree_of(self, commit_sha: str) -> str:
        payload = self._request(
            "GET",
            f"{self._repo_path}/git/commits/{quote(commit_sha, safe='')}",
        ) or {}
        sha = (payload.get("tree") or {}).get("sha")
        if not sha:
            raise PostingError("GitHub did not return the commit's tree.")
        return str(sha)

    def check(self) -> Dict[str, Any]:
        """Verify repo visibility, branch, token read access, and return info."""
        info = self.repo_info()
        branch = self.branch()
        head = self._head(branch)
        return {
            "owner": self.owner,
            "repo": self.repo,
            "private": bool(info.get("private")),
            "default_branch": info.get("default_branch"),
            "branch": branch,
            "head": head,
        }

    def check_write(self) -> str:
        """Verify Contents: write with a harmless dangling blob (no commit).

        GitHub garbage-collects unreferenced blobs; nothing appears in the repo.
        """
        self.repo_info()
        self._head(self.branch())
        content = base64.b64encode(b"autoposter write check\n").decode("ascii")
        payload = self._request(
            "POST",
            f"{self._repo_path}/git/blobs",
            body={"content": content, "encoding": "base64"},
            timeout=60,
        ) or {}
        sha = payload.get("sha")
        if not sha:
            raise PostingError("GitHub write check did not return a blob SHA.")
        return str(sha)

    def _raw_url(self, ref: str, rel_path: str) -> str:
        owner = quote(self.owner, safe="")
        repo = quote(self.repo, safe="")
        ref_quoted = quote(ref, safe="")
        path_quoted = quote(rel_path, safe="/")
        return f"{GITHUB_RAW_BASE}/{owner}/{repo}/{ref_quoted}/{path_quoted}"

    # ----- upload -----

    @staticmethod
    def _sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def upload(self, path: Path, resource_type: str = "image") -> str:
        if resource_type not in {"image", "video"}:
            raise PostingError(f"Unsupported GitHub media type: {resource_type}")
        path = Path(path)
        if not path.is_file():
            raise PostingError(f"Media file not found: {path}")
        size = path.stat().st_size
        if size > MAX_GITHUB_FILE_BYTES:
            raise PostingError(
                f"{path.name} is {size / (1024 * 1024):.0f} MB; GitHub hosting "
                "supports files up to 95 MB. For larger Instagram videos, direct "
                "upload to Meta must succeed."
            )
        suffix = path.suffix.lower()
        if not suffix:
            raise PostingError(f"{path.name} has no file extension.")
        folder = "images" if resource_type == "image" else "videos"
        rel_path = (
            f"{self.cfg.github_media_dir}/{folder}/"
            f"{self._sha256(path)[:24]}{suffix}"
        )
        self.repo_info()
        branch = self.branch()
        head = self._head(branch)
        existing = self._request(
            "GET",
            f"{self._repo_path}/contents/{quote(rel_path, safe='/')}",
            params={"ref": branch},
            not_found_ok=True,
        )
        if existing is not None:
            return self._raw_url(head, rel_path)

        raw_bytes = path.read_bytes()
        content_b64 = base64.b64encode(raw_bytes).decode("ascii")
        del raw_bytes
        blob_sha: Optional[str] = None
        for attempt in range(3):
            if attempt > 0:
                head = self._head(branch)
            tree_sha = self._tree_of(head)
            if blob_sha is None:
                blob = self._request(
                    "POST",
                    f"{self._repo_path}/git/blobs",
                    body={"content": content_b64, "encoding": "base64"},
                    timeout=600,
                ) or {}
                blob_sha = str(blob.get("sha") or "")
                if not blob_sha:
                    raise PostingError("GitHub did not return a blob SHA for the media.")
            tree_payload = self._request(
                "POST",
                f"{self._repo_path}/git/trees",
                body={
                    "base_tree": tree_sha,
                    "tree": [
                        {
                            "path": rel_path,
                            "mode": "100644",
                            "type": "blob",
                            "sha": blob_sha,
                        }
                    ],
                },
            ) or {}
            new_tree = str(tree_payload.get("sha") or "")
            if not new_tree:
                raise PostingError("GitHub did not return a tree SHA.")
            commit_payload = self._request(
                "POST",
                f"{self._repo_path}/git/commits",
                body={
                    "message": f"Add auto-poster media {path.name}",
                    "tree": new_tree,
                    "parents": [head],
                },
            ) or {}
            new_commit = str(commit_payload.get("sha") or "")
            if not new_commit:
                raise PostingError("GitHub did not return a commit SHA.")
            try:
                self._request(
                    "PATCH",
                    f"{self._repo_path}/git/refs/heads/{quote(branch, safe='/')}",
                    body={"sha": new_commit, "force": False},
                )
            except PostingError as exc:
                message = str(exc).lower()
                if (
                    ("fast forward" in message or "conflict" in message)
                    and attempt < 2
                ):
                    continue
                raise
            return self._raw_url(new_commit, rel_path)
        raise TransientError(
            "The GitHub branch kept changing while uploading; try again."
        )
