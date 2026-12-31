from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Optional, Tuple

from .meta import PostingError

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".heic", ".webp"}
VIDEO_EXTS = {".mp4", ".mov"}

IG_MAX_IMAGE_BYTES = 8 * 1024 * 1024
IG_MAX_VIDEO_BYTES = 300 * 1024 * 1024
IG_MIN_ASPECT = 4 / 5
IG_MAX_ASPECT = 1.91


def kind_for_file(path: Path) -> Optional[str]:
    suffix = path.suffix.lower()
    if suffix in IMAGE_EXTS:
        return "image"
    if suffix in VIDEO_EXTS:
        return "video"
    return None


def _sips() -> Optional[str]:
    for candidate in ("/usr/bin/sips", shutil.which("sips")):
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def _run_sips(args: list[str], timeout: int = 120) -> str:
    sips = _sips()
    if not sips:
        raise PostingError(
            "macOS sips was not found; convert the image to JPEG manually "
            "or install the command line tools."
        )
    try:
        proc = subprocess.run(
            [sips, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PostingError(f"sips failed: {exc}") from None
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:300]
        raise PostingError(f"sips failed: {detail}")
    return proc.stdout


def image_dimensions(path: Path) -> Optional[Tuple[int, int]]:
    if not _sips():
        return None
    try:
        output = _run_sips(["-g", "pixelWidth", "-g", "pixelHeight", str(path)])
    except PostingError:
        return None
    width = height = None
    for line in output.splitlines():
        if line.strip().startswith("pixelWidth:"):
            width = int(line.split(":", 1)[1].strip())
        elif line.strip().startswith("pixelHeight:"):
            height = int(line.split(":", 1)[1].strip())
    if width and height:
        return width, height
    return None


def _encode_jpeg(source: Path, destination: Path, quality: int) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    _run_sips(
        [
            "-s",
            "format",
            "jpeg",
            "-s",
            "formatOptions",
            str(quality),
            str(source),
            "--out",
            str(destination),
        ]
    )


def _safe_stem(name: str) -> str:
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-")
    return stem or "image"


def prepare_ig_image(media: Path, work_dir: Path) -> Path:
    """Return a JPEG path that satisfies Instagram's image constraints."""
    if not media.exists():
        raise PostingError(f"Media file not found: {media}")
    suffix = media.suffix.lower()
    if suffix not in IMAGE_EXTS:
        raise PostingError(
            f"Instagram does not support {suffix or 'this file type'} images. "
            "Use a JPEG (preferred), PNG, HEIC, or WEBP."
        )

    dimensions = image_dimensions(media)
    if dimensions:
        width, height = dimensions
        ratio = width / height
        if ratio < IG_MIN_ASPECT - 1e-6 or ratio > IG_MAX_ASPECT + 1e-6:
            raise PostingError(
                f"Instagram image aspect ratio must be between 4:5 and 1.91:1; "
                f"{media.name} is {width}x{height} ({ratio:.2f}:1). Crop or pad it."
            )

    needs_jpeg = suffix not in {".jpg", ".jpeg"}
    oversized = media.stat().st_size > IG_MAX_IMAGE_BYTES
    if not needs_jpeg and not oversized:
        return media

    target = work_dir / f"{_safe_stem(media.stem)}-instagram.jpg"
    if not _sips():
        raise PostingError(
            f"{media.name} needs conversion to a smaller JPEG, but macOS sips is "
            "not available. Export it as a JPEG under 8 MB manually."
        )
    if needs_jpeg:
        _encode_jpeg(media, target, 90)
    else:
        # Recompress an oversized JPEG, trying progressively lower quality.
        target.write_bytes(media.read_bytes())
    for quality in (85, 80, 70, 60, 50, 40, 30):
        if target.stat().st_size <= IG_MAX_IMAGE_BYTES:
            break
        _encode_jpeg(media, target, quality)
    final_size = target.stat().st_size
    if final_size > IG_MAX_IMAGE_BYTES:
        raise PostingError(
            f"{media.name} is {final_size / (1024 * 1024):.1f} MB even after "
            "recompression; Instagram images must be 8 MB or less. Resize it manually."
        )
    return target


def validate_ig_video(media: Path) -> None:
    if not media.exists():
        raise PostingError(f"Media file not found: {media}")
    if media.suffix.lower() not in VIDEO_EXTS:
        raise PostingError(
            "Instagram videos must be .mp4 or .mov files "
            f"(got {media.suffix or 'no extension'})."
        )
    size = media.stat().st_size
    if size > IG_MAX_VIDEO_BYTES:
        raise PostingError(
            f"{media.name} is {size / (1024 * 1024):.0f} MB; Instagram videos "
            "must be 300 MB or less. Compress it first."
        )


def media_kind(path: Path) -> Optional[str]:
    return kind_for_file(path)
