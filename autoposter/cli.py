from __future__ import annotations

import argparse
import logging
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import __version__
from .cloudinary import CloudinaryClient
from .config import ConfigError, load_config
from .github_host import GitHubHost
from .hosts import create_media_host
from .locks import release_lock, try_lock
from .media import kind_for_file
from .meta import PostingError, graph_call, raise_if_error_payload
from .publish import Poster
from .queue import (
    find_post,
    iter_posts,
    load_post,
    load_state,
    parse_schedule,
    parse_targets,
    save_state,
    status_summary,
)
from .runner import run_due


def _configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(message)s",
        stream=sys.stderr,
    )
    logging.getLogger("autoposter").setLevel(logging.INFO)


def _platform_label(platform: str) -> str:
    return "Facebook" if platform == "fb" else "Instagram"


def _print_report(report: Dict[str, Any], cfg: Any, dry_run: bool) -> None:
    if dry_run:
        print("DRY RUN - no posts were published.\n")
    processed = report.get("processed") or []
    for result in processed:
        print(f"{result.get('post')}:")
        platforms = result.get("platforms") or {}
        if not platforms:
            print("  no platform targets?")
        for platform in ("fb", "ig"):
            if platform not in platforms:
                continue
            info = platforms[platform]
            status = info.get("status")
            label = _platform_label(platform)
            if status == "published":
                suffix = f" (id {info['media_id']})" if info.get("media_id") else ""
                print(f"  {label}: published{suffix}")
            elif status == "dry_run":
                print(f"  {label}: {info.get('detail')}")
            elif status == "skipped":
                print(f"  {label}: skipped - {info.get('reason')}")
            elif status in {"failed", "error"}:
                kind = "failed" if status == "failed" else "would fail"
                print(f"  {label}: {kind}: {info.get('error')}")
            else:
                print(f"  {label}: {status}")
        attempts = result.get("attempts")
        if attempts is not None and not dry_run:
            print(f"  attempts used: {attempts}")
        print()

    for name, errors in report.get("invalid") or []:
        print(f"INVALID {name}: {'; '.join(errors)}")
    for name in report.get("missed") or []:
        print(
            f"MISSED {name}: past the {cfg.late_window_minutes}-minute late window. "
            f"Post it now with: ./ap post {name}"
        )
    for name in report.get("exhausted") or []:
        print(
            f"FAILED {name}: retries exhausted. After fixing the cause, run "
            f"./ap post {name} (post now) or ./ap reset {name} (let the scheduler retry)."
        )
    for name, when in report.get("waiting") or []:
        print(
            f"WAITING {name}: next retry at "
            f"{when.astimezone(cfg.tz):%Y-%m-%d %H:%M}"
        )
    if report.get("busy"):
        print(
            "BUSY: another run is already handling: "
            + ", ".join(report["busy"])
        )
    for name, error in report.get("errors") or []:
        print(f"ERROR {name}: {error}")
    if not processed:
        if not any(
            report.get(key)
            for key in ("invalid", "missed", "exhausted", "waiting", "busy", "errors")
        ):
            print("No posts are due right now.")


def cmd_setup(args: argparse.Namespace) -> int:
    from .setup_wizard import run_setup

    return run_setup(page_id_hint=args.page_id)


def cmd_setup_cloudinary(_args: argparse.Namespace) -> int:
    from .setup_wizard import configure_cloudinary_interactively

    return configure_cloudinary_interactively()


def cmd_setup_github(_args: argparse.Namespace) -> int:
    from .setup_wizard import configure_github_interactively

    return configure_github_interactively()


def cmd_doctor(args: argparse.Namespace) -> int:
    cfg = load_config()
    critical = False
    warnings = 0
    print("Auto-poster readiness check")
    print(f"  project:     {cfg.root}")
    print(f"  python:      {sys.executable}")
    print(f"  .env:        {cfg.env_path} ({'present' if cfg.env_path.exists() else 'missing'})")
    print(f"  timezone:    {cfg.timezone}")
    print(f"  API version: {cfg.api_version}")
    print(f"  media host:  {cfg.media_host}")
    print(f"  video mode:  {cfg.ig_video_mode}")
    print()

    meta_problems = cfg.meta_errors()
    if meta_problems:
        critical = True
        print("Facebook: NOT CONFIGURED - " + "; ".join(meta_problems))
    else:
        print("Facebook: config present")
    if not cfg.ig_user_id:
        warnings += 1
        print("Instagram: IG_USER_ID is not set - Instagram posts will fail.")
    else:
        print("Instagram: IG_USER_ID present")
    host_problems = cfg.host_errors()
    if host_problems:
        warnings += 1
        print(
            f"{cfg.host_label()}: NOT CONFIGURED - "
            + "; ".join(host_problems)
            + " (needed for Instagram images; run ./ap setup-github "
            "or ./ap setup-cloudinary)"
        )
    elif cfg.media_host == "github":
        print(
            f"GitHub: config present ({cfg.github_repo}, "
            f"folder {cfg.github_media_dir}/)"
        )
    else:
        mode = "signed API key" if cfg.cloudinary_api_key else "unsigned preset"
        print(f"Cloudinary: config present ({mode})")
    print()

    if not args.offline and cfg.page_access_token:
        if cfg.page_id:
            try:
                page = graph_call(
                    cfg.api_version,
                    "GET",
                    f"/{cfg.page_id}",
                    {"fields": "id,name,instagram_business_account{id,username}"},
                    token=cfg.page_access_token,
                )
                raise_if_error_payload(page)
                print(f"Page check: OK - {page.get('name')} (ID {page.get('id')})")
                linked_ig = page.get("instagram_business_account") or {}
                if linked_ig:
                    print(
                        f"Linked Instagram: @{linked_ig.get('username')} "
                        f"(ID {linked_ig.get('id')})"
                    )
                    if cfg.ig_user_id and str(linked_ig.get("id")) != cfg.ig_user_id:
                        warnings += 1
                        print(
                            "Warning: IG_USER_ID in .env does not match the Page's "
                            "linked Instagram account. Run ./ap setup again."
                        )
                else:
                    warnings += 1
                    print(
                        "Warning: this Page has no linked Instagram account. "
                        "Link it, then run ./ap setup again."
                    )
            except PostingError as exc:
                critical = True
                print(f"Page check: FAILED - {exc}")
        elif cfg.ig_user_id:
            try:
                ig = graph_call(
                    cfg.api_version,
                    "GET",
                    f"/{cfg.ig_user_id}",
                    {"fields": "id,username"},
                    token=cfg.page_access_token,
                )
                raise_if_error_payload(ig)
                print(f"Instagram check: OK - @{ig.get('username')} (ID {ig.get('id')})")
            except PostingError as exc:
                critical = True
                print(f"Instagram check: FAILED - {exc}")
        if cfg.ig_user_id:
            try:
                limit = graph_call(
                    cfg.api_version,
                    "GET",
                    f"/{cfg.ig_user_id}/content_publishing_limit",
                    {"fields": "quota_usage,config"},
                    token=cfg.page_access_token,
                )
                rows = limit.get("data") or []
                if rows:
                    row = rows[0]
                    config = row.get("config") or {}
                    total = config.get("quota_total") or 100
                    print(
                        f"Instagram publishing usage (24h): "
                        f"{row.get('quota_usage', 0)}/{total}"
                    )
            except PostingError as exc:
                warnings += 1
                print(f"Could not read Instagram publishing limit: {exc}")
    elif not args.offline:
        print("Skipping API checks because PAGE_ACCESS_TOKEN is not set.")

    if (
        not args.offline
        and cfg.media_host == "github"
        and not host_problems
    ):
        try:
            info = GitHubHost(cfg).check()
            print(
                f"GitHub check: OK - {info.get('owner')}/{info.get('repo')} "
                f"(public, branch {info.get('branch')})"
            )
            print("  Run ./ap host-test <file> to verify write access.")
        except (PostingError, ConfigError) as exc:
            critical = True
            print(f"GitHub check: FAILED - {exc}")

    print()
    if critical:
        print("NOT READY - fix the errors above, then run ./ap doctor again.")
        return 1
    if warnings:
        print("READY WITH WARNINGS - review the warnings above.")
    else:
        print("READY.")
    return 0


def cmd_list(_args: argparse.Namespace) -> int:
    cfg = load_config()
    posts = iter_posts(cfg)
    if not posts:
        print(
            "No posts yet. Create one with:\n"
            "  ./ap new --media ~/path/to/image-or-video --when \"2026-12-30 18:30\" "
            "--caption \"Your caption\""
        )
        return 0
    now = datetime.now(cfg.tz)
    print(f"Posts in {cfg.timezone} (now {now:%Y-%m-%d %H:%M})\n")
    for post in posts:
        try:
            state = load_state(cfg, post.name)
        except PostingError as exc:
            print(f"{post.name}\n  error: {exc}\n")
            continue
        schedule = (
            post.schedule.astimezone(cfg.tz).strftime("%Y-%m-%d %H:%M")
            if post.schedule
            else "(invalid)"
        )
        media = post.media.name if post.media else "(none)"
        print(f"{post.name}")
        print(f"  schedule: {schedule}")
        print(f"  targets:  {', '.join(post.targets) or '(none)'}")
        print(f"  media:    {media} ({post.media_kind or '?'})")
        print(f"  status:   {status_summary(post, state, now, cfg)}")
        print()
    return 0


def cmd_due(args: argparse.Namespace) -> int:
    cfg = load_config()
    report = run_due(cfg, dry_run=args.dry_run)
    _print_report(report, cfg, args.dry_run)
    return 0


def _print_single_result(result: Dict[str, Any], dry_run: bool) -> None:
    if dry_run:
        print("DRY RUN - nothing was published.\n")
    print(f"{result.get('post')}:")
    platforms = result.get("platforms") or {}
    for platform in ("fb", "ig"):
        if platform not in platforms:
            continue
        info = platforms[platform]
        status = info.get("status")
        label = _platform_label(platform)
        if status == "published":
            suffix = f" (id {info['media_id']})" if info.get("media_id") else ""
            print(f"  {label}: published{suffix}")
        elif status == "dry_run":
            print(f"  {label}: {info.get('detail')}")
        elif status == "skipped":
            print(f"  {label}: skipped - {info.get('reason')}")
        elif status in {"failed", "error"}:
            print(f"  {label}: {'failed' if status == 'failed' else 'would fail'}: {info.get('error')}")
        else:
            print(f"  {label}: {status}")
    print()


def cmd_post(args: argparse.Namespace) -> int:
    cfg = load_config()
    post = find_post(cfg, args.name)
    if post is None:
        print(f"Post folder not found: posts/{args.name}", file=sys.stderr)
        return 1
    if post.errors:
        print(
            f"Post {post.name} is invalid: " + "; ".join(post.errors),
            file=sys.stderr,
        )
        return 1
    lock = try_lock(cfg.state_dir / "locks" / f"{post.name}.lock")
    if lock is None:
        print(f"Post {post.name} is already being processed.", file=sys.stderr)
        return 1
    try:
        poster = Poster(cfg)
        result = poster.process_post(post, dry_run=args.dry_run)
    finally:
        release_lock(lock)
    _print_single_result(result, args.dry_run)
    failing_statuses = {"failed", "error"} if args.dry_run else {"failed"}
    failed = [
        platform
        for platform, info in (result.get("platforms") or {}).items()
        if info.get("status") in failing_statuses
    ]
    return 1 if failed else 0


def _safe_folder_name(name: str) -> str:
    return "".join(
        character if character.isalnum() or character in "-_" else "-"
        for character in name
    ).strip("-_")


def cmd_new(args: argparse.Namespace) -> int:
    cfg = load_config()
    media = Path(args.media).expanduser()
    if not media.is_file():
        print(f"Media file not found: {media}", file=sys.stderr)
        return 1
    kind = kind_for_file(media)
    if kind is None:
        print(
            f"Unsupported media type {media.suffix!r}. Supported: "
            ".jpg .jpeg .png .heic .webp .mp4 .mov",
            file=sys.stderr,
        )
        return 1
    try:
        when = parse_schedule(args.when, cfg.tz)
    except ValueError as exc:
        print(f"Invalid --when: {exc}", file=sys.stderr)
        return 1
    if when.tzinfo is None:
        when = when.replace(tzinfo=cfg.tz)
    when_local = when.astimezone(cfg.tz)

    targets_text = args.targets if args.targets is not None else "fb,ig"
    targets, target_errors = parse_targets(targets_text)
    if target_errors:
        print("; ".join(target_errors), file=sys.stderr)
        return 1
    if args.type and kind != "video":
        print("--type is only meaningful for video posts.", file=sys.stderr)
        return 1
    if args.type not in {None, "reel", "video"}:
        print("--type must be reel or video.", file=sys.stderr)
        return 1
    if args.caption is not None and args.caption_file:
        print("Use either --caption or --caption-file, not both.", file=sys.stderr)
        return 1
    caption = ""
    if args.caption_file:
        caption_path = Path(args.caption_file).expanduser()
        if not caption_path.is_file():
            print(f"Caption file not found: {caption_path}", file=sys.stderr)
            return 1
        try:
            caption = caption_path.read_text(encoding="utf-8-sig").strip()
        except (OSError, UnicodeDecodeError) as exc:
            print(f"Could not read caption file: {exc}", file=sys.stderr)
            return 1
    elif args.caption is not None:
        caption = args.caption.strip()

    if args.name:
        name = args.name.strip()
        if (
            not name
            or name.startswith((".", "_"))
            or any(character in name for character in "/\\:")
        ):
            print(
                "Invalid --name: it cannot contain / \\ :, cannot be empty, "
                "and cannot start with . or _.",
                file=sys.stderr,
            )
            return 1
    else:
        stem = _safe_folder_name(media.stem) or "post"
        base_name = f"{when_local:%Y%m%d-%H%M}-{stem}"
        name = base_name
        counter = 2
        while (cfg.posts_dir / name).exists():
            name = f"{base_name}-{counter}"
            counter += 1
    cfg.posts_dir.mkdir(parents=True, exist_ok=True)
    folder = cfg.posts_dir / name
    if folder.exists():
        print(f"Post folder already exists: posts/{name}", file=sys.stderr)
        return 1
    try:
        folder.mkdir(parents=False)
        shutil.copy2(media, folder / media.name)
        (folder / "schedule.txt").write_text(
            when_local.strftime("%Y-%m-%d %H:%M") + "\n", encoding="utf-8"
        )
        (folder / "caption.txt").write_text(caption, encoding="utf-8")
        (folder / "targets.txt").write_text(
            ", ".join(targets) + "\n", encoding="utf-8"
        )
        if args.type:
            (folder / "type.txt").write_text(args.type + "\n", encoding="utf-8")
        validated = load_post(folder, cfg)
        if validated.errors:
            raise ValueError("; ".join(validated.errors))
    except Exception as exc:
        shutil.rmtree(folder, ignore_errors=True)
        print(f"Could not create post: {exc}", file=sys.stderr)
        return 1

    print(f"Created posts/{name}")
    print(f"  media:    {media.name} ({kind})")
    print(f"  schedule: {when_local:%Y-%m-%d %H:%M} ({cfg.timezone})")
    print(f"  targets:  {', '.join(targets)}")
    if not caption:
        print(f"  caption:  (empty - add text to posts/{name}/caption.txt)")
    else:
        preview = caption.splitlines()[0][:80]
        print(f"  caption:  {preview}{'...' if len(caption) > 80 or len(caption.splitlines()) > 1 else ''}")
    print()
    print("Next:")
    print(f"  ./ap post {name} --dry-run    # validate without publishing")
    print(f"  ./ap post {name}              # publish it now")
    print("  ./ap list                     # see its status")
    return 0


def cmd_reset(args: argparse.Namespace) -> int:
    cfg = load_config()
    post = find_post(cfg, args.name)
    if post is None:
        print(f"Post folder not found: posts/{args.name}", file=sys.stderr)
        return 1
    state = load_state(cfg, post.name)
    state["attempts"] = 0
    state.pop("last_attempt_at", None)
    platforms = state.get("platforms", {})
    for platform in list(platforms):
        if platforms[platform].get("status") != "published":
            platforms.pop(platform)
    save_state(cfg, post.name, state)
    print(
        f"Reset {post.name}: published platforms were kept; retries and "
        "failures were cleared."
    )
    return 0


def cmd_cloud_test(args: argparse.Namespace) -> int:
    cfg = load_config()
    cfg.require_cloudinary()
    media = Path(args.file).expanduser()
    if not media.is_file():
        print(f"File not found: {media}", file=sys.stderr)
        return 1
    kind = kind_for_file(media)
    if kind is None:
        print("Use an image (.jpg .png .heic .webp) or video (.mp4 .mov).", file=sys.stderr)
        return 1
    resource_type = "video" if kind == "video" else "image"
    url = CloudinaryClient(cfg).upload(media, resource_type)
    print("Upload OK:")
    print(url)
    print(
        "\nOpen that URL in an incognito browser window to confirm it loads "
        "publicly. Meta needs to fetch it."
    )
    return 0


def cmd_host_test(args: argparse.Namespace) -> int:
    cfg = load_config()
    media = Path(args.file).expanduser()
    if not media.is_file():
        print(f"File not found: {media}", file=sys.stderr)
        return 1
    kind = kind_for_file(media)
    if kind is None:
        print("Use an image (.jpg .png .heic .webp) or video (.mp4 .mov).", file=sys.stderr)
        return 1
    resource_type = "video" if kind == "video" else "image"
    url = create_media_host(cfg).upload(media, resource_type)
    print(f"Upload OK ({cfg.host_label()}):")
    print(url)
    print(
        "\nOpen that URL in an incognito browser window to confirm it loads "
        "publicly. Meta needs to fetch it."
    )
    if cfg.media_host == "github":
        print(
            "Note: this added a test file to the media repository; you can "
            "delete it from GitHub later."
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="./ap",
        description="Official-API Facebook Page + Instagram auto-poster.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    subparsers = parser.add_subparsers(dest="command", required=True)

    setup = subparsers.add_parser(
        "setup", help="connect a Facebook Page and Instagram account"
    )
    setup.add_argument(
        "--page-id", help="choose this Page ID if the account manages several"
    )
    setup.set_defaults(func=cmd_setup)

    cloud_setup = subparsers.add_parser(
        "setup-cloudinary",
        help="configure Cloudinary image/video hosting interactively",
    )
    cloud_setup.set_defaults(func=cmd_setup_cloudinary)

    github_setup = subparsers.add_parser(
        "setup-github",
        help="configure public GitHub repo hosting interactively",
    )
    github_setup.set_defaults(func=cmd_setup_github)

    doctor = subparsers.add_parser("doctor", help="check configuration and connectivity")
    doctor.add_argument(
        "--offline", action="store_true", help="skip Meta API calls"
    )
    doctor.set_defaults(func=cmd_doctor)

    listing = subparsers.add_parser("list", help="list posts and their status")
    listing.set_defaults(func=cmd_list)

    due = subparsers.add_parser("due", help="process posts that are due right now")
    due.add_argument("--dry-run", action="store_true")
    due.set_defaults(func=cmd_due)

    post = subparsers.add_parser("post", help="publish one post immediately")
    post.add_argument("name", help="post folder name under posts/")
    post.add_argument("--dry-run", action="store_true")
    post.set_defaults(func=cmd_post)

    new = subparsers.add_parser("new", help="create a new post folder")
    new.add_argument("--name", help="folder name (default: date-time + media name)")
    new.add_argument("--media", required=True, help="image or video file to post")
    new.add_argument(
        "--when",
        required=True,
        help='schedule time, e.g. "2026-12-30 18:30" (in TIMEZONE)',
    )
    new.add_argument("--caption", help="caption text")
    new.add_argument("--caption-file", help="read caption from a UTF-8 text file")
    new.add_argument(
        "--targets",
        default="fb,ig",
        help="comma-separated targets: fb, ig (default: both)",
    )
    new.add_argument(
        "--type",
        choices=["reel", "video"],
        help="Instagram video format: reel (default) or video",
    )
    new.set_defaults(func=cmd_new)

    reset = subparsers.add_parser(
        "reset", help="clear failures and retry counters for one post"
    )
    reset.add_argument("name", help="post folder name under posts/")
    reset.set_defaults(func=cmd_reset)

    cloud_test = subparsers.add_parser(
        "cloud-test", help="upload one file to Cloudinary and print its URL"
    )
    cloud_test.add_argument("file", help="image or video to upload")
    cloud_test.set_defaults(func=cmd_cloud_test)

    host_test = subparsers.add_parser(
        "host-test",
        help="upload one file to the selected media host and print its URL",
    )
    host_test.add_argument("file", help="image or video to upload")
    host_test.set_defaults(func=cmd_host_test)
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    _configure_logging()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 1
    except PostingError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
