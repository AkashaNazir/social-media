from __future__ import annotations

import json
import mimetypes
import os
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, Optional, Tuple

from .config import Config
from .meta import (
    MetaAPIError,
    PostingError,
    TransientError,
    meta_error_from_dict,
    raise_if_error_payload,
)


def _curl_bin() -> str:
    candidates = ["/usr/bin/curl"]
    found = shutil.which("curl")
    if found:
        candidates.append(found)
    for candidate in candidates:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    raise PostingError("curl was not found on this system; it is required for uploads")


@contextmanager
def _auth_config(
    auth: Optional[Tuple[str, str]],
) -> Iterator[Optional[str]]:
    """Put the Authorization header in a private temp curl config.

    This keeps access tokens out of the process argument list.
    """
    if not auth:
        yield None
        return
    scheme, token = auth
    safe_token = str(token).replace("\r", "").replace("\n", "")
    safe_token = safe_token.replace("\\", "\\\\").replace('"', '\\"')
    fd, path = tempfile.mkstemp(prefix="autoposter-curl-", suffix=".cfg")
    try:
        os.chmod(path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(f'header = "Authorization: {scheme} {safe_token}"\n')
        yield path
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def curl_request_json(
    args: list[str], *, timeout: int = 1200
) -> Tuple[Dict[str, Any], int]:
    """Run curl, returning (parsed JSON body, HTTP status).

    Transport failures become TransientError. HTTP errors are returned to the
    caller so each API can provide its own message.
    """
    command = [
        _curl_bin(),
        "-sS",
        "--connect-timeout",
        "30",
        "--max-time",
        str(int(timeout)),
        "-w",
        "\n%{http_code}",
        *args,
    ]
    try:
        proc = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=int(timeout) + 60,
        )
    except subprocess.TimeoutExpired:
        raise TransientError("Upload timed out") from None
    except OSError as exc:
        raise PostingError(f"Could not run curl: {exc}") from None

    stdout = proc.stdout or ""
    body, sep, status_text = stdout.rpartition("\n")
    status = 0
    if sep:
        try:
            status = int(status_text.strip())
        except ValueError:
            status = 0
    if proc.returncode != 0 and status == 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise TransientError(
            f"curl request failed (exit {proc.returncode}): {detail[:300]}"
        )
    if not sep:
        body = stdout
    try:
        payload = json.loads(body) if body.strip() else {}
    except json.JSONDecodeError:
        payload = {"_raw": body[:1000]}
    if not isinstance(payload, dict):
        payload = {"_raw": str(payload)[:1000]}
    if not status:
        raise TransientError(
            "curl did not report an HTTP status; the request may have failed. "
            f"{(proc.stderr or '').strip()[:300]}"
        )
    return payload, status


def _form_file(field: str, path: Path, content_type: Optional[str]) -> str:
    resolved = str(Path(path).resolve())
    escaped = resolved.replace("\\", "\\\\").replace('"', '\\"')
    value = f'{field}=@"{escaped}"'
    if content_type:
        value += f";type={content_type}"
    return value


def _guess_type(path: Path) -> Optional[str]:
    guessed, _ = mimetypes.guess_type(str(path))
    if guessed:
        return guessed
    if path.suffix.lower() == ".mov":
        return "video/quicktime"
    return None


def curl_multipart(
    url: str,
    *,
    file_field: str,
    file_path: Path,
    fields: Optional[Dict[str, str]] = None,
    auth: Optional[Tuple[str, str]] = None,
    timeout: int = 1200,
    content_type: Optional[str] = None,
) -> Tuple[Dict[str, Any], int]:
    args: list[str] = ["--url", url]
    for key, value in (fields or {}).items():
        if value is None:
            continue
        args.extend(["--form-string", f"{key}={value}"])
    args.extend(
        [
            "-F",
            _form_file(
                file_field,
                file_path,
                content_type if content_type is not None else _guess_type(file_path),
            ),
        ]
    )
    with _auth_config(auth) as config_path:
        full_args = (["-K", config_path] if config_path else []) + args
        return curl_request_json(full_args, timeout=timeout)


def _clean_payload_error(
    payload: Dict[str, Any], status: int, prefix: str
) -> None:
    error = payload.get("error")
    if isinstance(error, dict):
        raise meta_error_from_dict(error, status=status) from None
    raw = payload.get("_raw")
    detail = raw[:300] if raw else f"HTTP {status}"
    if status >= 500:
        raise TransientError(f"{prefix}: {detail}")
    raise PostingError(f"{prefix}: {detail}")


def _graph_base(base_url: Optional[str]) -> str:
    return (base_url or "https://graph.facebook.com").rstrip("/")


def facebook_photo_upload(
    cfg: Config,
    media_path: Path,
    caption: str,
    *,
    base_url: Optional[str] = None,
) -> Dict[str, Any]:
    url = f"{_graph_base(base_url)}/{cfg.api_version}/{cfg.page_id}/photos"
    payload, status = curl_multipart(
        url,
        file_field="source",
        file_path=media_path,
        fields={"message": caption, "published": "true"},
        auth=("Bearer", cfg.page_access_token),
        timeout=1200,
    )
    if status >= 400:
        _clean_payload_error(payload, status, "Facebook photo upload failed")
    raise_if_error_payload(payload, status=status)
    if not payload.get("id") and not payload.get("post_id"):
        raise PostingError(f"Facebook photo upload returned no ID: {payload}")
    return payload


def facebook_video_upload(
    cfg: Config,
    media_path: Path,
    caption: str,
    *,
    base_url: Optional[str] = None,
) -> Dict[str, Any]:
    url = f"{_graph_base(base_url)}/{cfg.api_version}/{cfg.page_id}/videos"
    payload, status = curl_multipart(
        url,
        file_field="source",
        file_path=media_path,
        fields={"description": caption, "published": "true"},
        auth=("Bearer", cfg.page_access_token),
        timeout=1800,
    )
    if status >= 400:
        _clean_payload_error(payload, status, "Facebook video upload failed")
    raise_if_error_payload(payload, status=status)
    if not payload.get("id"):
        raise PostingError(f"Facebook video upload returned no ID: {payload}")
    return payload


def _message_from_debug_payload(payload: Dict[str, Any]) -> str:
    debug = payload.get("debug_info")
    message = ""
    if isinstance(debug, dict):
        message = str(debug.get("message") or "")
        if not message:
            error = debug.get("error")
            if isinstance(error, dict):
                message = str(error.get("message") or "")
    if not message:
        error = payload.get("error")
        if isinstance(error, dict):
            message = str(error.get("message") or "")
    if not message:
        message = str(payload.get("message") or payload.get("_raw") or "")
    # debug_info.message sometimes contains nested JSON.
    try:
        nested = json.loads(message)
    except (json.JSONDecodeError, TypeError):
        nested = None
    if isinstance(nested, dict):
        nested_error = nested.get("error")
        if isinstance(nested_error, dict) and nested_error.get("message"):
            message = str(nested_error["message"])
    return message.strip()


def instagram_resumable_upload(
    uri: str,
    media_path: Path,
    token: str,
    *,
    timeout: int = 1800,
) -> Dict[str, Any]:
    size = media_path.stat().st_size
    args = [
        "--url",
        uri,
        "-X",
        "POST",
        "-H",
        "offset: 0",
        "-H",
        f"file_size: {size}",
        "--data-binary",
        f"@{Path(media_path).resolve()}",
    ]
    with _auth_config(("OAuth", token)) as config_path:
        full_args = (["-K", config_path] if config_path else []) + args
        payload, status = curl_request_json(full_args, timeout=timeout)

    if status >= 400 or payload.get("success") is not True:
        error = payload.get("error")
        if isinstance(error, dict):
            raise meta_error_from_dict(error, status=status)
        message = _message_from_debug_payload(payload)
        if not message:
            message = f"HTTP {status}"
        transient = status >= 500
        debug = payload.get("debug_info")
        if isinstance(debug, dict) and debug.get("retriable") is True:
            transient = True
        raise MetaAPIError(
            f"Instagram video upload failed: {message}",
            transient=transient,
        )
    return payload
