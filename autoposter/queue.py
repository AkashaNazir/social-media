from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from .config import Config
from .media import kind_for_file
from .meta import PostingError

METADATA_FILES = {
    "schedule.txt",
    "caption.txt",
    "caption_fb.txt",
    "caption_ig.txt",
    "targets.txt",
    "type.txt",
    "share_to_feed.txt",
}

TARGET_ALIASES = {
    "fb": "fb",
    "facebook": "fb",
    "page": "fb",
    "ig": "ig",
    "instagram": "ig",
}


def _read_text(path: Path) -> Optional[str]:
    if not path.exists():
        return None
    return path.read_text(encoding="utf-8-sig")


def parse_schedule(text: str, tz: Any) -> datetime:
    raw = text.strip()
    if not raw:
        raise ValueError("schedule.txt is empty")
    value = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    parsed: Optional[datetime] = None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        for fmt in (
            "%Y-%m-%d %H:%M",
            "%Y-%m-%d %H:%M:%S",
            "%Y/%m/%d %H:%M",
            "%Y-%m-%d",
        ):
            try:
                parsed = datetime.strptime(raw, fmt)
                break
            except ValueError:
                continue
    if parsed is None:
        raise ValueError(
            "schedule.txt must look like 2026-12-30 18:30 "
            "(an ISO date with an optional time zone offset)"
        )
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz)
    return parsed


def parse_targets(text: str) -> tuple[List[str], List[str]]:
    tokens = [token for token in re.split(r"[\s,;]+", text.lower()) if token]
    if not tokens:
        return ["fb", "ig"], []
    found: List[str] = []
    errors: List[str] = []
    for token in tokens:
        target = TARGET_ALIASES.get(token)
        if target is None:
            errors.append(f"targets.txt has unknown target {token!r} (use fb and/or ig)")
        elif target not in found:
            found.append(target)
    if not found and not errors:
        errors.append("targets.txt has no valid targets (use fb and/or ig)")
    ordered = [platform for platform in ("fb", "ig") if platform in found]
    return ordered, errors


def _parse_bool(text: str) -> Optional[bool]:
    lowered = text.strip().lower()
    if lowered in {"1", "true", "yes", "y", "on"}:
        return True
    if lowered in {"0", "false", "no", "n", "off"}:
        return False
    return None


@dataclass
class Post:
    name: str
    folder: Path
    schedule: Optional[datetime]
    targets: List[str]
    caption: str
    caption_fb: str
    caption_ig: str
    media: Optional[Path] = None
    media_kind: Optional[str] = None
    ig_type: str = "reel"
    ig_type_error: Optional[str] = None
    share_to_feed: Optional[bool] = None
    errors: List[str] = field(default_factory=list)

    def caption_for(self, platform: str) -> str:
        if platform == "fb":
            return self.caption_fb
        if platform == "ig":
            return self.caption_ig
        return self.caption


def load_post(folder: Path, cfg: Config) -> Post:
    errors: List[str] = []
    name = folder.name
    schedule: Optional[datetime] = None
    schedule_text = _read_text(folder / "schedule.txt")
    if schedule_text is None:
        errors.append("schedule.txt is missing")
    else:
        try:
            schedule = parse_schedule(schedule_text, cfg.tz)
        except ValueError as exc:
            errors.append(str(exc))

    targets_text = _read_text(folder / "targets.txt")
    if targets_text is None:
        targets = ["fb", "ig"]
    else:
        targets, target_errors = parse_targets(targets_text)
        errors.extend(target_errors)

    caption = (_read_text(folder / "caption.txt") or "").strip()
    caption_fb_text = _read_text(folder / "caption_fb.txt")
    caption_ig_text = _read_text(folder / "caption_ig.txt")
    caption_fb = caption if caption_fb_text is None else caption_fb_text.strip()
    caption_ig = caption if caption_ig_text is None else caption_ig_text.strip()

    ig_type = "reel"
    ig_type_error: Optional[str] = None
    type_text = _read_text(folder / "type.txt")
    if type_text is not None:
        raw_type = type_text.strip().lower()
        if raw_type:
            if raw_type in {"reel", "video"}:
                ig_type = raw_type
            else:
                ig_type_error = (
                    f"type.txt has unknown value {raw_type!r} (use reel or video)"
                )

    share_to_feed: Optional[bool] = None
    share_text = _read_text(folder / "share_to_feed.txt")
    if share_text is not None and share_text.strip():
        share_to_feed = _parse_bool(share_text)
        if share_to_feed is None:
            errors.append("share_to_feed.txt must be true or false")

    media_candidates: List[tuple[Path, str]] = []
    if folder.is_dir():
        for child in sorted(folder.iterdir(), key=lambda item: item.name):
            if not child.is_file() or child.name.startswith("."):
                continue
            if child.name in METADATA_FILES:
                continue
            kind = kind_for_file(child)
            if kind:
                media_candidates.append((child, kind))
    if not media_candidates:
        errors.append(
            "no media file found (expected one of: "
            ".jpg .jpeg .png .heic .webp .mp4 .mov)"
        )
    elif len(media_candidates) > 1:
        names = ", ".join(path.name for path, _ in media_candidates)
        errors.append(f"multiple media files found ({names}); use exactly one")

    media: Optional[Path] = None
    media_kind_value: Optional[str] = None
    if len(media_candidates) == 1:
        media, media_kind_value = media_candidates[0]

    return Post(
        name=name,
        folder=folder,
        schedule=schedule,
        targets=targets,
        caption=caption,
        caption_fb=caption_fb,
        caption_ig=caption_ig,
        media=media,
        media_kind=media_kind_value,
        ig_type=ig_type,
        ig_type_error=ig_type_error,
        share_to_feed=share_to_feed,
        errors=errors,
    )


def iter_posts(cfg: Config) -> List[Post]:
    cfg.posts_dir.mkdir(parents=True, exist_ok=True)
    posts: List[Post] = []
    for folder in sorted(cfg.posts_dir.iterdir(), key=lambda item: item.name):
        if not folder.is_dir() or folder.name.startswith((".", "_")):
            continue
        posts.append(load_post(folder, cfg))
    posts.sort(
        key=lambda post: (
            post.schedule is None,
            post.schedule.timestamp() if post.schedule else 0.0,
            post.name,
        )
    )
    return posts


def find_post(cfg: Config, name: str) -> Optional[Post]:
    if not name or "/" in name or "\\" in name or name in {".", ".."}:
        return None
    folder = cfg.posts_dir / name
    if not folder.is_dir():
        return None
    return load_post(folder, cfg)


def state_path(cfg: Config, name: str) -> Path:
    return cfg.state_dir / f"{name}.json"


def load_state(cfg: Config, name: str) -> Dict[str, Any]:
    path = state_path(cfg, name)
    state: Dict[str, Any] = {"platforms": {}, "uploads": {}, "attempts": 0}
    if not path.exists():
        return state
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PostingError(f"State file {path} is unreadable: {exc}") from None
    if not isinstance(loaded, dict):
        raise PostingError(f"State file {path} is not a JSON object")
    if isinstance(loaded.get("platforms"), dict):
        state["platforms"] = loaded["platforms"]
    if isinstance(loaded.get("uploads"), dict):
        state["uploads"] = loaded["uploads"]
    try:
        state["attempts"] = int(loaded.get("attempts", 0))
    except (TypeError, ValueError):
        state["attempts"] = 0
    if loaded.get("last_attempt_at"):
        state["last_attempt_at"] = loaded["last_attempt_at"]
    return state


def save_state(cfg: Config, name: str, state: Dict[str, Any]) -> None:
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    path = state_path(cfg, name)
    temp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    temp.write_text(
        json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    os.replace(temp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def platform_is_published(state: Dict[str, Any], platform: str) -> bool:
    record = state.get("platforms", {}).get(platform, {})
    return record.get("status") == "published"


def target_is_published(post: Post, state: Dict[str, Any]) -> bool:
    return bool(post.targets) and all(
        platform_is_published(state, platform) for platform in post.targets
    )


def any_target_published(post: Post, state: Dict[str, Any]) -> bool:
    return any(platform_is_published(state, platform) for platform in post.targets)


def retry_wait_until(cfg: Config, state: Dict[str, Any], now: datetime) -> Optional[datetime]:
    if int(state.get("attempts") or 0) <= 0:
        return None
    raw = state.get("last_attempt_at")
    if not raw:
        return None
    try:
        last = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return None
    if last.tzinfo is None:
        last = last.replace(tzinfo=cfg.tz)
    next_at = last + timedelta(minutes=cfg.retry_delay_minutes)
    if now < next_at:
        return next_at
    return None


def status_summary(post: Post, state: Dict[str, Any], now: datetime, cfg: Config) -> str:
    marks: List[str] = []
    for platform in post.targets:
        record = state.get("platforms", {}).get(platform, {})
        status = record.get("status")
        if status == "published":
            marks.append(f"{platform}:done")
        elif status == "failed":
            marks.append(f"{platform}:failed")
        else:
            marks.append(f"{platform}:pending")
    mark_text = " ".join(marks)
    if post.errors:
        detail = "; ".join(post.errors)
        return f"INVALID: {detail}" + (f" [{mark_text}]" if marks else "")
    if target_is_published(post, state):
        return f"DONE [{mark_text}]"
    if post.schedule is None:
        return f"INVALID [{mark_text}]"

    attempts = int(state.get("attempts") or 0)
    published_any = any_target_published(post, state)
    if now < post.schedule:
        main = "SCHEDULED"
    elif attempts >= cfg.max_attempts:
        main = "FAILED (retries exhausted)"
    elif now > post.schedule + timedelta(minutes=cfg.late_window_minutes):
        main = "MISSED"
    else:
        wait_until = retry_wait_until(cfg, state, now)
        if wait_until is not None:
            main = f"RETRY WAITING (next {wait_until.astimezone(cfg.tz):%H:%M})"
        elif attempts > 0:
            main = "RETRY DUE"
        else:
            main = "DUE"
    if published_any:
        main = "PARTIAL " + main
    return f"{main} [{mark_text}]"
