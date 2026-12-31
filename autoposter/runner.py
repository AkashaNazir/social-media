from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any, Dict, Optional

from .locks import release_lock, try_lock
from .meta import PostingError
from .publish import Poster
from .queue import (
    iter_posts,
    load_state,
    retry_wait_until,
    target_is_published,
)


def run_due(
    cfg: Any,
    *,
    now: Optional[datetime] = None,
    dry_run: bool = False,
    logger: Optional[logging.Logger] = None,
) -> Dict[str, Any]:
    """Process every post that is due, respecting late window and retries."""
    log = logger or logging.getLogger("autoposter.runner")
    cfg.posts_dir.mkdir(parents=True, exist_ok=True)
    if not dry_run:
        cfg.require_scheduler_ready()
    now = now or datetime.now(cfg.tz)
    if now.tzinfo is None:
        now = now.replace(tzinfo=cfg.tz)

    report: Dict[str, Any] = {
        "now": now,
        "checked": 0,
        "processed": [],
        "missed": [],
        "exhausted": [],
        "invalid": [],
        "busy": [],
        "waiting": [],
        "errors": [],
    }
    poster = Poster(cfg, logger=log)

    for post in iter_posts(cfg):
        report["checked"] += 1
        if post.errors or post.schedule is None:
            report["invalid"].append((post.name, list(post.errors) or ["no schedule"]))
            continue
        try:
            state = load_state(cfg, post.name)
        except PostingError as exc:
            report["errors"].append((post.name, str(exc)))
            continue
        if target_is_published(post, state):
            continue
        if now < post.schedule:
            continue
        attempts = int(state.get("attempts") or 0)
        if attempts >= cfg.max_attempts:
            report["exhausted"].append(post.name)
            continue
        if now > post.schedule + timedelta(minutes=cfg.late_window_minutes):
            report["missed"].append(post.name)
            continue
        wait_until = retry_wait_until(cfg, state, now)
        if wait_until is not None:
            report["waiting"].append((post.name, wait_until))
            continue

        lock = try_lock(cfg.state_dir / "locks" / f"{post.name}.lock")
        if lock is None:
            report["busy"].append(post.name)
            continue
        try:
            result = poster.process_post(post, dry_run=dry_run)
            report["processed"].append(result)
        except Exception as exc:  # noqa: BLE001 - keep the scheduler alive
            log.exception("%s: could not process post", post.name)
            report["errors"].append((post.name, str(exc)))
        finally:
            release_lock(lock)
    return report
