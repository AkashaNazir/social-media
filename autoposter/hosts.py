from __future__ import annotations

from typing import Any

from .cloudinary import CloudinaryClient
from .config import Config, ConfigError
from .github_host import GitHubHost


def create_media_host(cfg: Config) -> Any:
    """Return the upload backend selected by MEDIA_HOST."""
    problems = cfg.host_errors()
    if problems:
        raise ConfigError("; ".join(problems))
    if cfg.media_host == "github":
        return GitHubHost(cfg)
    if cfg.media_host == "cloudinary":
        return CloudinaryClient(cfg)
    raise ConfigError(f"Unknown MEDIA_HOST {cfg.media_host!r}")
