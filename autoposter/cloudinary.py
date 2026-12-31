from __future__ import annotations

import hashlib
import time
from pathlib import Path
from typing import Any, Dict

from .config import Config
from .meta import PostingError, TransientError
from .transports import curl_multipart


class CloudinaryClient:
    """Uploads local media to Cloudinary and returns a permanent secure URL."""

    def __init__(self, cfg: Config, base_url: str = "https://api.cloudinary.com") -> None:
        cfg.require_cloudinary()
        self.cfg = cfg
        self.base_url = base_url.rstrip("/")
        self.signed = bool(cfg.cloudinary_api_key and cfg.cloudinary_api_secret)

    def _signed_fields(self) -> Dict[str, str]:
        assert self.cfg.cloudinary_api_secret
        params: Dict[str, str] = {"timestamp": str(int(time.time()))}
        if self.cfg.cloudinary_upload_preset:
            params["upload_preset"] = self.cfg.cloudinary_upload_preset
        to_sign = "&".join(f"{key}={params[key]}" for key in sorted(params))
        signature = hashlib.sha1(
            (to_sign + self.cfg.cloudinary_api_secret).encode("utf-8")
        ).hexdigest()
        fields = dict(params)
        fields["api_key"] = self.cfg.cloudinary_api_key
        fields["signature"] = signature
        return fields

    def upload(self, path: Path, resource_type: str = "image") -> str:
        if resource_type not in {"image", "video"}:
            raise PostingError(f"Unsupported Cloudinary resource type: {resource_type}")
        if not path.exists():
            raise PostingError(f"Media file not found: {path}")
        fields = self._signed_fields() if self.signed else {
            "upload_preset": self.cfg.cloudinary_upload_preset
        }
        url = (
            f"{self.base_url}/v1_1/{self.cfg.cloudinary_cloud_name}/"
            f"{resource_type}/upload"
        )
        payload, status = curl_multipart(
            url,
            file_field="file",
            file_path=path,
            fields=fields,
            auth=None,
            timeout=1800,
        )
        if status >= 400:
            message = _cloudinary_error_message(payload) or f"HTTP {status}"
            if status >= 500:
                raise TransientError(f"Cloudinary upload failed: {message}")
            raise PostingError(f"Cloudinary upload failed: {message}")
        secure_url = payload.get("secure_url") or payload.get("url")
        if not secure_url:
            message = _cloudinary_error_message(payload)
            raise PostingError(
                "Cloudinary upload returned no secure URL"
                + (f": {message}" if message else f": {payload}")
            )
        return str(secure_url)


def _cloudinary_error_message(payload: Dict[str, Any]) -> str:
    error = payload.get("error")
    if isinstance(error, dict):
        return str(error.get("message") or error)
    raw = payload.get("_raw")
    return str(raw)[:300] if raw else ""
