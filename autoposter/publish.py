from __future__ import annotations

import logging
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from . import transports
from .config import Config, ConfigError
from .hosts import create_media_host
from .media import prepare_ig_image, validate_ig_video
from .meta import Graph, MetaAPIError, PostingError, TransientError
from .queue import (
    Post,
    load_state,
    save_state,
    target_is_published,
)

FB_CAPTION_LIMIT = 63206
IG_CAPTION_LIMIT = 2200
IG_UPLOAD_HOST = "https://rupload.facebook.com"


class Poster:
    def __init__(
        self,
        cfg: Config,
        logger: Optional[logging.Logger] = None,
        graph: Optional[Graph] = None,
        host_client: Optional[Any] = None,
    ) -> None:
        self.cfg = cfg
        self.log = logger or logging.getLogger("autoposter.publisher")
        self.graph = graph or Graph(cfg)
        self._host = host_client

    @property
    def host(self) -> Any:
        if self._host is None:
            self._host = create_media_host(self.cfg)
        return self._host

    def _now_iso(self) -> str:
        return datetime.now(self.cfg.tz).isoformat(timespec="seconds")

    def _work_dir(self, post_name: str) -> Path:
        return self.cfg.state_dir / "work" / post_name

    @staticmethod
    def _platform_label(platform: str) -> str:
        return "Facebook" if platform == "fb" else "Instagram"

    def process_post(self, post: Post, dry_run: bool = False) -> Dict[str, Any]:
        if post.errors:
            raise PostingError("Invalid post folder: " + "; ".join(post.errors))
        state = load_state(self.cfg, post.name)
        result: Dict[str, Any] = {"post": post.name, "platforms": {}}
        attempted_any = False

        for platform in ("fb", "ig"):
            if platform not in post.targets:
                continue
            label = self._platform_label(platform)
            existing = state["platforms"].get(platform, {})
            if existing.get("status") == "published":
                result["platforms"][platform] = {
                    "status": "skipped",
                    "reason": "already published",
                    "media_id": existing.get("media_id"),
                }
                continue

            attempted_any = True
            try:
                if platform == "fb":
                    details = self._publish_facebook(post, state, dry_run)
                else:
                    details = self._publish_instagram(post, state, dry_run)
            except (PostingError, ConfigError) as exc:
                transient = isinstance(exc, TransientError) or bool(
                    getattr(exc, "transient", False)
                )
                if dry_run:
                    result["platforms"][platform] = {
                        "status": "error",
                        "error": str(exc),
                        "transient": transient,
                    }
                    continue
                previous_attempts = int(existing.get("attempts", 0))
                record = {
                    "status": "failed",
                    "at": self._now_iso(),
                    "attempts": previous_attempts + 1,
                    "error": str(exc),
                    "transient": transient,
                }
                state["platforms"][platform] = record
                save_state(self.cfg, post.name, state)
                result["platforms"][platform] = {
                    "status": "failed",
                    "error": str(exc),
                    "transient": transient,
                }
                self.log.warning("%s: %s failed: %s", post.name, label, exc)
                continue
            except Exception as exc:  # Defensive: one bug should not kill the queue.
                self.log.exception(
                    "%s: unexpected error while publishing to %s", post.name, label
                )
                if dry_run:
                    result["platforms"][platform] = {
                        "status": "error",
                        "error": f"unexpected error: {exc}",
                        "transient": False,
                    }
                    continue
                previous_attempts = int(existing.get("attempts", 0))
                record = {
                    "status": "failed",
                    "at": self._now_iso(),
                    "attempts": previous_attempts + 1,
                    "error": f"unexpected error: {exc}",
                    "transient": False,
                }
                state["platforms"][platform] = record
                save_state(self.cfg, post.name, state)
                result["platforms"][platform] = {
                    "status": "failed",
                    "error": str(exc),
                    "transient": False,
                }
                continue

            if dry_run:
                result["platforms"][platform] = {
                    "status": "dry_run",
                    "detail": details.get("detail", ""),
                }
                continue

            previous_attempts = int(existing.get("attempts", 0))
            record = {
                "status": "published",
                "at": self._now_iso(),
                "attempts": previous_attempts + 1,
            }
            record.update(details)
            state["platforms"][platform] = record
            save_state(self.cfg, post.name, state)
            result["platforms"][platform] = {
                "status": "published",
                "media_id": record.get("media_id"),
                "at": record["at"],
            }
            self.log.info(
                "%s: %s published%s",
                post.name,
                label,
                f" (id {record.get('media_id')})" if record.get("media_id") else "",
            )

        if attempted_any and not dry_run:
            state["attempts"] = int(state.get("attempts") or 0) + 1
            state["last_attempt_at"] = self._now_iso()
            save_state(self.cfg, post.name, state)

        result["attempts"] = int(state.get("attempts") or 0)
        result["done"] = target_is_published(post, state)
        return result

    def _publish_facebook(
        self, post: Post, state: Dict[str, Any], dry_run: bool
    ) -> Dict[str, Any]:
        self.cfg.require_page()
        caption = post.caption_for("fb")
        if len(caption) > FB_CAPTION_LIMIT:
            raise PostingError(
                f"Facebook captions are limited to {FB_CAPTION_LIMIT} characters "
                f"(caption_fb.txt/caption.txt is {len(caption)})."
            )
        media = post.media
        if media is None or not media.exists():
            raise PostingError("Media file is missing")
        kind = "photo" if post.media_kind == "image" else "video"
        if dry_run:
            return {
                "detail": (
                    f"would upload {media.name} to Facebook Page as a {kind} "
                    f"with a {len(caption)}-character caption"
                )
            }
        if post.media_kind == "image":
            payload = transports.facebook_photo_upload(self.cfg, media, caption)
            return {
                "media_id": payload.get("id") or payload.get("post_id"),
                "post_id": payload.get("post_id"),
            }
        payload = transports.facebook_video_upload(self.cfg, media, caption)
        return {"media_id": payload.get("id")}

    def _publish_instagram(
        self, post: Post, state: Dict[str, Any], dry_run: bool
    ) -> Dict[str, Any]:
        self.cfg.require_ig()
        caption = post.caption_for("ig")
        if len(caption) > IG_CAPTION_LIMIT:
            raise PostingError(
                f"Instagram captions are limited to {IG_CAPTION_LIMIT} characters "
                f"(caption_ig.txt/caption.txt is {len(caption)}). Trim it."
            )
        media = post.media
        if media is None or not media.exists():
            raise PostingError("Media file is missing")

        if post.media_kind == "image":
            return self._publish_instagram_image(post, state, media, caption, dry_run)
        return self._publish_instagram_video(post, state, media, caption, dry_run)

    def _publish_instagram_image(
        self,
        post: Post,
        state: Dict[str, Any],
        media: Path,
        caption: str,
        dry_run: bool,
    ) -> Dict[str, Any]:
        self.cfg.require_host()
        prepared = prepare_ig_image(media, self._work_dir(post.name))
        host_label = self.cfg.host_label()
        if dry_run:
            return {
                "detail": (
                    f"would host {prepared.name} on {host_label} and publish an "
                    f"Instagram image with a {len(caption)}-character caption"
                )
            }
        url = self._cached_upload(post, state, "image", prepared, cache_media=media)
        container = self._create_container(
            {"image_url": url, "caption": caption}
        )
        self._wait_until_ready(container)
        published = self._publish_container(container)
        return {
            "container_id": container,
            "media_id": published.get("id"),
            "uploaded_url": url,
        }

    def _publish_instagram_video(
        self,
        post: Post,
        state: Dict[str, Any],
        media: Path,
        caption: str,
        dry_run: bool,
    ) -> Dict[str, Any]:
        validate_ig_video(media)
        if post.ig_type_error:
            raise PostingError(post.ig_type_error)
        reel = post.ig_type != "video"
        media_type = "REELS" if reel else "VIDEO"
        if dry_run:
            host_label = self.cfg.host_label()
            if self.cfg.ig_video_mode == "url":
                self.cfg.require_host()
                method = f"{host_label} video URL"
            elif self.cfg.ig_video_mode == "resumable":
                method = "direct resumable upload"
            else:
                method = f"direct resumable upload ({host_label} fallback)"
            return {
                "detail": (
                    f"would publish {media.name} to Instagram as a "
                    f"{post.ig_type} via {method} with a "
                    f"{len(caption)}-character caption"
                )
            }
        if self.cfg.ig_video_mode == "url":
            return self._publish_ig_video_via_url(
                post, state, media, caption, media_type, reel
            )
        if self.cfg.ig_video_mode == "resumable":
            return self._publish_ig_video_resumable(
                post, media, caption, media_type, reel
            )
        # auto: try the direct upload, then fall back to the media host if Meta
        # rejects the resumable flow.
        try:
            return self._publish_ig_video_resumable(
                post, media, caption, media_type, reel
            )
        except (PostingError, ConfigError) as exc:
            transient = isinstance(exc, TransientError) or bool(
                getattr(exc, "transient", False)
            )
            if transient or not self._looks_like_resumable_unsupported(exc):
                raise
            host_label = self.cfg.host_label()
            self.log.warning(
                "%s: direct Instagram video upload was rejected (%s); "
                "falling back to %s",
                post.name,
                exc,
                host_label,
            )
            try:
                return self._publish_ig_video_via_url(
                    post, state, media, caption, media_type, reel
                )
            except ConfigError as host_exc:
                raise PostingError(
                    f"{exc} {host_label} fallback is not configured: {host_exc}"
                ) from None

    def _publish_ig_video_resumable(
        self,
        post: Post,
        media: Path,
        caption: str,
        media_type: str,
        reel: bool,
    ) -> Dict[str, Any]:
        params: Dict[str, Any] = {
            "media_type": media_type,
            "upload_type": "resumable",
            "caption": caption,
        }
        if reel:
            params["share_to_feed"] = self._share_to_feed(post)
        payload = self.graph.post(f"/{self.cfg.ig_user_id}/media", params)
        container = payload.get("id")
        if not container:
            raise PostingError(f"Instagram returned no container ID: {payload}")
        uri = payload.get("uri") or (
            f"{IG_UPLOAD_HOST}/ig-api-upload/{self.cfg.api_version}/{container}"
        )
        transports.instagram_resumable_upload(
            str(uri), media, self.cfg.page_access_token
        )
        self._wait_until_ready(str(container))
        published = self._publish_container(str(container))
        return {"container_id": container, "media_id": published.get("id")}

    def _publish_ig_video_via_url(
        self,
        post: Post,
        state: Dict[str, Any],
        media: Path,
        caption: str,
        media_type: str,
        reel: bool,
    ) -> Dict[str, Any]:
        self.cfg.require_host()
        url = self._cached_upload(post, state, "video", media, cache_media=media)
        params: Dict[str, Any] = {
            "media_type": media_type,
            "video_url": url,
            "caption": caption,
        }
        if reel:
            params["share_to_feed"] = self._share_to_feed(post)
        container = self._create_container(params)
        self._wait_until_ready(container)
        published = self._publish_container(container)
        return {
            "container_id": container,
            "media_id": published.get("id"),
            "uploaded_url": url,
        }

    def _share_to_feed(self, post: Post) -> bool:
        if post.share_to_feed is not None:
            return post.share_to_feed
        return self.cfg.ig_share_to_feed

    @staticmethod
    def _looks_like_resumable_unsupported(exc: BaseException) -> bool:
        if isinstance(exc, MetaAPIError) and exc.code == 100:
            # Meta often wraps "upload_type is not allowed" in a generic
            # "Invalid parameter" error.
            return True
        message = str(exc).lower()
        needles = (
            "resumable",
            "upload_type",
            "upload type",
            "facebook login for business",
            "unauthorized user request",
        )
        return any(needle in message for needle in needles)

    def _create_container(self, params: Dict[str, Any]) -> str:
        payload = self.graph.post(f"/{self.cfg.ig_user_id}/media", params)
        container = payload.get("id")
        if not container:
            raise PostingError(f"Instagram returned no container ID: {payload}")
        return str(container)

    def _wait_until_ready(self, container: str) -> None:
        deadline = time.monotonic() + self.cfg.poll_timeout_seconds
        last_status: Optional[str] = None
        delay = max(1, self.cfg.poll_interval_seconds)
        while True:
            payload = self.graph.get(f"/{container}", {"fields": "status_code"})
            last_status = str(payload.get("status_code") or "")
            if last_status == "FINISHED":
                return
            if last_status in {"ERROR", "EXPIRED"}:
                raise PostingError(
                    f"Instagram container {container} failed with status "
                    f"{last_status}. Check the media format and try again."
                )
            if last_status == "PUBLISHED":
                raise PostingError(
                    f"Instagram container {container} was already published. "
                    "Use a new post folder instead of retrying this one."
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TransientError(
                    f"Timed out waiting for Instagram to process container "
                    f"{container} (last status: {last_status or 'unknown'}). "
                    "It will be retried."
                )
            time.sleep(min(delay, remaining))

    def _publish_container(self, container: str) -> Dict[str, Any]:
        payload = self.graph.post(
            f"/{self.cfg.ig_user_id}/media_publish",
            {"creation_id": container},
        )
        if not payload.get("id"):
            raise PostingError(f"Instagram returned no media ID: {payload}")
        return payload

    def _cached_upload(
        self,
        post: Post,
        state: Dict[str, Any],
        resource_type: str,
        upload_path: Path,
        *,
        cache_media: Path,
    ) -> str:
        try:
            stat = cache_media.stat()
        except OSError as exc:
            raise PostingError(f"Cannot read {cache_media}: {exc}") from None
        if self.cfg.media_host == "github":
            host_identity = (
                f"github:{self.cfg.github_repo}:{self.cfg.github_branch}:"
                f"{self.cfg.github_media_dir}"
            )
        else:
            host_identity = f"cloudinary:{self.cfg.cloudinary_cloud_name}"
        key = (
            f"{host_identity}:{resource_type}:{cache_media.name}:"
            f"{stat.st_size}:{stat.st_mtime_ns}"
        )
        uploads = state.setdefault("uploads", {})
        existing = uploads.get(key)
        if isinstance(existing, dict) and existing.get("url"):
            return str(existing["url"])
        url = self.host.upload(upload_path, resource_type)
        uploads[key] = {
            "url": url,
            "resource_type": resource_type,
            "name": upload_path.name,
            "at": self._now_iso(),
        }
        save_state(self.cfg, post.name, state)
        return url
