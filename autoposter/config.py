from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class ConfigError(Exception):
    """The configuration is missing or invalid."""


def project_root() -> Path:
    override = os.environ.get("AUTOPOSTER_HOME")
    if override:
        return Path(override).expanduser().resolve()
    return Path(__file__).resolve().parent.parent


KNOWN_KEYS = {
    "META_API_VERSION",
    "FB_PAGE_ID",
    "IG_USER_ID",
    "PAGE_ACCESS_TOKEN",
    "MEDIA_HOST",
    "GITHUB_TOKEN",
    "GITHUB_REPO",
    "GITHUB_BRANCH",
    "GITHUB_MEDIA_DIR",
    "CLOUDINARY_CLOUD_NAME",
    "CLOUDINARY_UPLOAD_PRESET",
    "CLOUDINARY_API_KEY",
    "CLOUDINARY_API_SECRET",
    "TIMEZONE",
    "LATE_WINDOW_MINUTES",
    "MAX_ATTEMPTS",
    "RETRY_DELAY_MINUTES",
    "POLL_TIMEOUT_SECONDS",
    "POLL_INTERVAL_SECONDS",
    "SCHEDULER_INTERVAL_SECONDS",
    "IG_VIDEO_MODE",
    "IG_SHARE_TO_FEED",
}


def read_env_file(path: Path) -> Dict[str, str]:
    """Small, forgiving .env parser. Later duplicate keys win."""
    values: Dict[str, str] = {}
    if not path.exists():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            quote = value[0]
            value = value[1:-1]
            if quote == '"':
                value = (
                    value.replace("\\\\", "\x00")
                    .replace('\\"', '"')
                    .replace("\\n", "\n")
                    .replace("\x00", "\\")
                )
        else:
            # Drop " # comment" style trailing comments.
            for marker in (" #", "\t#"):
                pos = value.find(marker)
                if pos != -1:
                    value = value[:pos].rstrip()
        values[key] = value
    return values


def update_env_file(path: Path, updates: Dict[str, str]) -> None:
    """Update keys in-place, preserving comments and unrelated lines."""
    path.parent.mkdir(parents=True, exist_ok=True)
    original = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    pending = {k: v for k, v in updates.items() if v is not None}
    lines: List[str] = []
    seen = set()

    for line in original:
        stripped = line.strip()
        candidate = stripped[7:].strip() if stripped.startswith("export ") else stripped
        if "=" in candidate and not candidate.startswith("#"):
            key = candidate.split("=", 1)[0].strip()
            if key in pending:
                if key not in seen:
                    lines.append(f"{key}={pending[key]}")
                    seen.add(key)
                continue
        lines.append(line)

    for key, value in pending.items():
        if key not in seen:
            lines.append(f"{key}={value}")

    path.write_text("\n".join(lines).rstrip("\n") + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _int_value(name: str, raw: str, default: int, minimum: int = 0) -> int:
    if raw == "":
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a whole number, got {raw!r}") from exc
    if value < minimum:
        raise ConfigError(f"{name} must be at least {minimum}, got {value}")
    return value


def _bool_value(name: str, raw: str, default: bool) -> bool:
    if raw == "":
        return default
    lowered = raw.strip().lower()
    if lowered in {"1", "true", "yes", "y", "on"}:
        return True
    if lowered in {"0", "false", "no", "n", "off"}:
        return False
    raise ConfigError(f"{name} must be true/false, got {raw!r}")


@dataclass
class Config:
    root: Path
    api_version: str = "v27.0"
    page_id: str = ""
    ig_user_id: str = ""
    page_access_token: str = ""
    media_host: str = "cloudinary"
    github_token: str = ""
    github_repo: str = ""
    github_branch: str = ""
    github_media_dir: str = "social-media"
    cloudinary_cloud_name: str = ""
    cloudinary_upload_preset: str = ""
    cloudinary_api_key: str = ""
    cloudinary_api_secret: str = ""
    timezone: str = "Asia/Karachi"
    late_window_minutes: int = 120
    max_attempts: int = 3
    retry_delay_minutes: int = 5
    poll_timeout_seconds: int = 300
    poll_interval_seconds: int = 3
    scheduler_interval_seconds: int = 60
    ig_video_mode: str = "auto"
    ig_share_to_feed: bool = True

    @property
    def env_path(self) -> Path:
        return self.root / ".env"

    @property
    def posts_dir(self) -> Path:
        return self.root / "posts"

    @property
    def state_dir(self) -> Path:
        return self.root / ".state"

    @property
    def logs_dir(self) -> Path:
        return self.root / "logs"

    @property
    def tz(self) -> ZoneInfo:
        try:
            return ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ConfigError(f"Unknown TIMEZONE {self.timezone!r}") from exc

    def meta_errors(self) -> List[str]:
        """Problems that stop *page* publishing."""
        problems = []
        if not self.page_id:
            problems.append("FB_PAGE_ID is not set")
        if not self.page_access_token:
            problems.append("PAGE_ACCESS_TOKEN is not set")
        return problems

    def ig_errors(self) -> List[str]:
        problems = []
        if not self.ig_user_id:
            problems.append("IG_USER_ID is not set")
        if not self.page_access_token:
            problems.append("PAGE_ACCESS_TOKEN is not set")
        return problems

    def github_errors(self) -> List[str]:
        problems = []
        if not self.github_token:
            problems.append("GITHUB_TOKEN is not set")
        if not self.github_repo:
            problems.append("GITHUB_REPO is not set (owner/repo)")
        elif len(self.github_repo.split("/")) != 2 or not all(
            part.strip() for part in self.github_repo.split("/")
        ):
            problems.append("GITHUB_REPO must look like owner/repo")
        if not self.github_media_dir:
            problems.append("GITHUB_MEDIA_DIR must not be empty")
        return problems

    def cloudinary_errors(self) -> List[str]:
        problems = []
        if not self.cloudinary_cloud_name:
            problems.append("CLOUDINARY_CLOUD_NAME is not set")
        signed = bool(self.cloudinary_api_key or self.cloudinary_api_secret)
        if signed:
            if not (self.cloudinary_api_key and self.cloudinary_api_secret):
                problems.append(
                    "set both CLOUDINARY_API_KEY and CLOUDINARY_API_SECRET, or neither"
                )
        elif not self.cloudinary_upload_preset:
            problems.append(
                "CLOUDINARY_UPLOAD_PRESET is not set "
                "(or set CLOUDINARY_API_KEY + CLOUDINARY_API_SECRET)"
            )
        return problems

    def host_errors(self) -> List[str]:
        if self.media_host == "github":
            return self.github_errors()
        return self.cloudinary_errors()

    def host_label(self) -> str:
        return "GitHub" if self.media_host == "github" else "Cloudinary"

    def scheduler_errors(self) -> List[str]:
        problems = []
        if not self.page_access_token:
            problems.append("PAGE_ACCESS_TOKEN is not set")
        if not self.page_id and not self.ig_user_id:
            problems.append("neither FB_PAGE_ID nor IG_USER_ID is set")
        return problems

    def require_page(self) -> None:
        problems = self.meta_errors()
        if problems:
            raise ConfigError("; ".join(problems))

    def require_ig(self) -> None:
        problems = self.ig_errors()
        if problems:
            raise ConfigError("; ".join(problems))

    def require_cloudinary(self) -> None:
        problems = self.cloudinary_errors()
        if problems:
            raise ConfigError("; ".join(problems))

    def require_host(self) -> None:
        problems = self.host_errors()
        if problems:
            raise ConfigError("; ".join(problems))

    def require_scheduler_ready(self) -> None:
        problems = self.scheduler_errors()
        if problems:
            raise ConfigError("; ".join(problems))


def load_config(root: Path | None = None) -> Config:
    root = Path(root).resolve() if root else project_root()
    file_values = read_env_file(root / ".env")
    values: Dict[str, str] = dict(file_values)
    # Real environment variables win over .env.
    for key in KNOWN_KEYS:
        if key in os.environ:
            values[key] = os.environ[key]

    def get(key: str) -> str:
        return values.get(key, "").strip()

    api_version = get("META_API_VERSION") or "v27.0"
    if not api_version.startswith("v"):
        api_version = "v" + api_version

    video_mode = (get("IG_VIDEO_MODE") or "auto").lower()
    if video_mode not in {"auto", "resumable", "url"}:
        raise ConfigError(
            f"IG_VIDEO_MODE must be auto, resumable, or url, got {video_mode!r}"
        )

    media_host = (get("MEDIA_HOST") or "cloudinary").lower()
    if media_host not in {"cloudinary", "github"}:
        raise ConfigError(
            f"MEDIA_HOST must be cloudinary or github, got {media_host!r}"
        )

    github_media_dir = (get("GITHUB_MEDIA_DIR") or "social-media").replace("\\", "/")
    media_parts = [
        part for part in github_media_dir.strip("/").split("/") if part not in {"", "."}
    ]
    if any(part == ".." for part in media_parts):
        raise ConfigError("GITHUB_MEDIA_DIR must not contain '..'")
    github_media_dir = "/".join(media_parts)
    if not github_media_dir:
        raise ConfigError("GITHUB_MEDIA_DIR must not be empty")

    timezone = get("TIMEZONE") or "Asia/Karachi"
    try:
        ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ConfigError(f"Unknown TIMEZONE {timezone!r}") from exc

    cfg = Config(
        root=root,
        api_version=api_version,
        page_id=get("FB_PAGE_ID"),
        ig_user_id=get("IG_USER_ID"),
        page_access_token=get("PAGE_ACCESS_TOKEN"),
        media_host=media_host,
        github_token=get("GITHUB_TOKEN"),
        github_repo=get("GITHUB_REPO"),
        github_branch=get("GITHUB_BRANCH"),
        github_media_dir=github_media_dir,
        cloudinary_cloud_name=get("CLOUDINARY_CLOUD_NAME"),
        cloudinary_upload_preset=get("CLOUDINARY_UPLOAD_PRESET"),
        cloudinary_api_key=get("CLOUDINARY_API_KEY"),
        cloudinary_api_secret=get("CLOUDINARY_API_SECRET"),
        timezone=timezone,
        late_window_minutes=_int_value(
            "LATE_WINDOW_MINUTES", get("LATE_WINDOW_MINUTES"), 120, minimum=1
        ),
        max_attempts=_int_value(
            "MAX_ATTEMPTS", get("MAX_ATTEMPTS"), 3, minimum=1
        ),
        retry_delay_minutes=_int_value(
            "RETRY_DELAY_MINUTES", get("RETRY_DELAY_MINUTES"), 5, minimum=0
        ),
        poll_timeout_seconds=_int_value(
            "POLL_TIMEOUT_SECONDS", get("POLL_TIMEOUT_SECONDS"), 300, minimum=1
        ),
        poll_interval_seconds=_int_value(
            "POLL_INTERVAL_SECONDS", get("POLL_INTERVAL_SECONDS"), 3, minimum=1
        ),
        scheduler_interval_seconds=_int_value(
            "SCHEDULER_INTERVAL_SECONDS", get("SCHEDULER_INTERVAL_SECONDS"), 60, minimum=5
        ),
        ig_video_mode=video_mode,
        ig_share_to_feed=_bool_value(
            "IG_SHARE_TO_FEED", get("IG_SHARE_TO_FEED"), True
        ),
    )
    return cfg
