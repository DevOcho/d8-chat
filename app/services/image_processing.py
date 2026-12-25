"""Image re-encoding helpers shared by the upload blueprints.

Avatars are always re-encoded through Pillow so that any bytes embedded after
the image data (polyglots, EXIF payloads, trailing scripts) are stripped. The
naive way to do that — ``Image.open(...).thumbnail(...).save(..., "PNG")`` —
also silently collapses an animated GIF to its first frame, which is why users
who set an animated GIF avatar saw a still image.

``reencode_avatar`` keeps the payload-stripping guarantee while preserving
animation: animated inputs are resized frame-by-frame and written back out as a
GIF; everything else becomes a PNG as before.
"""

from __future__ import annotations

import os

import pillow_heif
from PIL import Image, ImageOps, ImageSequence

from app.services.upload_validation import ValidationError

# How iPhones save photos. Only Apple's browsers show them, so an upload is
# kept as a JPEG instead.
HEIC_TYPES = frozenset({"image/heic", "image/heif"})
MAX_HEIC_PIXELS = 100_000_000


def heic_to_jpeg(temp_path: str, filename: str, mime_type: str) -> tuple[str, str, str]:
    """``(temp_path, filename, mime_type)`` of the upload, as a JPEG if it was
    an iPhone photo and unchanged otherwise.

    The JPEG replaces the file at ``temp_path``. It stands the right way up and
    carries none of the photo's metadata, such as where it was taken. Raises
    ``ValidationError`` for a photo that can't be read."""
    if mime_type not in HEIC_TYPES:
        return temp_path, filename, mime_type
    jpeg_path = f"{os.path.splitext(temp_path)[0]}.jpg"
    try:
        photo = pillow_heif.open_heif(temp_path)
        width, height = photo.size
        if width * height > MAX_HEIC_PIXELS:
            raise ValidationError("That photo is too large.")
        # libheif has already turned it the right way up.
        image = photo.to_pillow().convert("RGB")
        image.info.clear()
        image.save(jpeg_path, format="JPEG", quality=92)
    except (OSError, ValueError, RuntimeError, SyntaxError) as exc:
        if os.path.exists(jpeg_path):
            os.remove(jpeg_path)
        raise ValidationError("That photo couldn't be read.") from exc
    os.remove(temp_path)
    return jpeg_path, f"{os.path.splitext(filename)[0]}.jpg", "image/jpeg"


def image_dimensions(path: str, mime_type: str) -> tuple[int | None, int | None]:
    """``(width, height)`` of the image at ``path``, or ``(None, None)`` for a
    non-image or bytes Pillow can't read. Measured on the stored file, so call
    it after any re-encoding."""
    if not mime_type.startswith("image/"):
        return None, None
    try:
        with Image.open(path) as img:
            return img.size
    except Exception:  # pylint: disable=broad-exception-caught
        return None, None


def reencode_avatar(temp_path: str, size: tuple[int, int]) -> tuple[str, str]:
    """Resize the image at ``temp_path`` in place, preserving animation.

    Returns ``(mime_type, extension)`` describing the re-encoded file so the
    caller can store it under the right object name and content type. Animated
    GIFs stay GIFs (``image/gif``); every other input is flattened to a PNG
    (``image/png``). Raises whatever Pillow raises if the bytes can't be
    decoded — callers already treat that as a 400.
    """
    with Image.open(temp_path) as img:
        if getattr(img, "is_animated", False):
            frames = []
            durations = []
            for frame in ImageSequence.Iterator(img):
                # Iterating composites each frame to full size, so resizing the
                # RGBA copy independently is safe even for diff-based GIFs.
                resized = frame.convert("RGBA")
                resized.thumbnail(size, Image.Resampling.LANCZOS)
                frames.append(resized)
                durations.append(frame.info.get("duration", 100))

            frames[0].save(
                temp_path,
                format="GIF",
                save_all=True,
                append_images=frames[1:],
                loop=img.info.get("loop", 0),
                duration=durations,
                disposal=2,
                optimize=True,
            )
            return "image/gif", "gif"

        oriented = ImageOps.exif_transpose(img)
        oriented.thumbnail(size, Image.Resampling.LANCZOS)
        oriented.save(temp_path, format="PNG", optimize=True)
        return "image/png", "png"
