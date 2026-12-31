from __future__ import annotations

import json
from typing import Any, Dict, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .config import Config


class PostingError(Exception):
    """A post could not be published. The message is safe to show to the user."""


class TransientError(PostingError):
    """Temporary failure (network, timeout, rate limit) worth retrying."""


TRANSIENT_CODES = {1, 2, 4, 17, 32, 613}


def _hint_for(code: Optional[int], subcode: Optional[int], message: str) -> str:
    lower = message.lower()
    if code == 190 or "access token" in lower and "expired" in lower:
        return "Access token is invalid or expired. Run ./ap setup again."
    if code in {101}:
        return "Check the App ID and App Secret in Meta App settings -> Basic."
    if code in {10, 200, 294}:
        return (
            "Missing permission or app role. Check the permissions requested in "
            "Graph API Explorer and make sure your Facebook user has a role on the app. "
            "Pages in a Business Manager portfolio may also need business_management "
            "or ads_read."
        )
    if subcode == 2207052 or code == 9004:
        return (
            "Meta could not fetch the media URL. Make sure the image/video URL is "
            "public and points directly at the file."
        )
    if "publishing authorization" in lower:
        return "Complete Page Publishing Authorization for the Facebook Page."
    if "two-factor" in lower or "two factor" in lower:
        return "Enable two-factor authentication on the Facebook account and try again."
    if code in {4, 17, 32, 613} or "rate limit" in lower:
        return "Rate limit reached; this will be retried automatically."
    return ""


def meta_error_from_dict(
    error: Dict[str, Any], status: Optional[int] = None
) -> "MetaAPIError":
    code = error.get("code")
    subcode = error.get("error_subcode")
    message = str(error.get("message") or "Unknown Meta API error")
    user_message = error.get("error_user_msg")
    if user_message and user_message not in message:
        message = f"{message} ({user_message})"
    transient = bool(error.get("is_transient"))
    if code in TRANSIENT_CODES or (status is not None and status >= 500):
        transient = True
    hint = _hint_for(code, subcode, message)
    text = f"Meta API error {code if code is not None else '?'}"
    if subcode is not None:
        text += f"/{subcode}"
    text += f": {message}"
    if hint:
        text += f" Hint: {hint}"
    return MetaAPIError(
        text,
        code=code,
        subcode=subcode,
        trace_id=error.get("fbtrace_id"),
        transient=transient,
    )


class MetaAPIError(PostingError):
    def __init__(
        self,
        message: str,
        *,
        code: Optional[int] = None,
        subcode: Optional[int] = None,
        trace_id: Optional[str] = None,
        transient: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.subcode = subcode
        self.trace_id = trace_id
        self.transient = transient


def raise_if_error_payload(payload: Any, status: Optional[int] = None) -> None:
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            raise meta_error_from_dict(error, status=status)


def _wire(params: Optional[Dict[str, Any]]) -> Dict[str, str]:
    wire: Dict[str, str] = {}
    for key, value in (params or {}).items():
        if value is None:
            continue
        if isinstance(value, bool):
            value = "true" if value else "false"
        wire[str(key)] = str(value)
    return wire


def graph_call(
    version: str,
    method: str,
    path: str,
    params: Optional[Dict[str, Any]] = None,
    *,
    token: Optional[str] = None,
    base_url: str = "https://graph.facebook.com",
    timeout: int = 60,
) -> Dict[str, Any]:
    if not path.startswith("/"):
        path = "/" + path
    url = f"{base_url.rstrip('/')}/{version}{path}"
    method = method.upper()
    wire = _wire(params)
    headers = {"Accept": "application/json"}
    data = None
    if method == "GET":
        if wire:
            url += "?" + urlencode(wire)
    else:
        data = urlencode(wire).encode("utf-8")
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    if token:
        headers["Authorization"] = f"Bearer {token}"

    request = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", "replace")
            status = getattr(response, "status", 200)
    except HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            payload = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            payload = {}
        if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
            raise meta_error_from_dict(payload["error"], status=exc.code) from None
        if exc.code >= 500:
            raise TransientError(
                f"Meta API returned HTTP {exc.code}: {raw[:300] or exc.reason}"
            ) from None
        raise PostingError(
            f"Meta API returned HTTP {exc.code}: {raw[:300] or exc.reason}"
        ) from None
    except (URLError, TimeoutError, OSError) as exc:
        raise TransientError(f"Network error while contacting Meta: {exc}") from None

    if not raw.strip():
        return {}
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        raise PostingError(
            f"Meta API returned a non-JSON response (HTTP {status}): {raw[:300]}"
        ) from None
    if not isinstance(payload, dict):
        raise PostingError(f"Unexpected Meta API response: {raw[:300]}")
    if status >= 400:
        raise_if_error_payload(payload, status=status)
        if status >= 500:
            raise TransientError(f"Meta API returned HTTP {status}: {raw[:300]}")
        raise PostingError(f"Meta API returned HTTP {status}: {raw[:300]}")
    raise_if_error_payload(payload, status=status)
    return payload


class Graph:
    """Minimal Graph API client used by the publish and runner code."""

    def __init__(self, cfg: Config, base_url: str | None = None) -> None:
        self.cfg = cfg
        self.base_url = base_url or "https://graph.facebook.com"

    def get(self, path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return graph_call(
            self.cfg.api_version,
            "GET",
            path,
            params,
            token=self.cfg.page_access_token,
            base_url=self.base_url,
        )

    def post(self, path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return graph_call(
            self.cfg.api_version,
            "POST",
            path,
            params,
            token=self.cfg.page_access_token,
            base_url=self.base_url,
        )
