"""The images a user attaches: which ones the studio takes, and what each one is.

Both agents read PNG, JPEG, GIF and WebP (docs/adr/0022). The browser shrinks a larger picture
before it uploads it, so nothing here has to decode one.
"""

from __future__ import annotations

from pathlib import Path

# The media type of each suffix the studio takes as an image.
IMAGE_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}
# An image travels in base64, a third larger: this stays under 5 MB, the least any of Claude's
# providers takes.
MAX_IMAGE_BYTES = 7 * 1024 * 1024 // 2
MAX_MESSAGE_IMAGES = 20


def image_type(name: str) -> str | None:
    """The media type a file's name says it has, when it is an image the studio takes.

    Args:
        name: The file's name.

    Returns:
        The media type, or None for any other file.
    """
    return IMAGE_TYPES.get(Path(name).suffix.lower())


def content_type(data: bytes) -> str | None:
    """The media type of an image, read from its first bytes.

    Args:
        data: The file's content.

    Returns:
        The media type, or None when it is not an image the studio takes.
    """
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def image_problem(name: str, data: bytes) -> str | None:
    """Why an image cannot be handed to an agent, if it cannot.

    An agent keeps every image of its conversation, so one its service refuses would fail each
    turn after it, not only the first.

    Args:
        name: The file's name, with one of the suffixes of ``IMAGE_TYPES``.
        data: The file's content.

    Returns:
        The reason, or None.
    """
    if len(data) > MAX_IMAGE_BYTES:
        return f"{name} is larger than {MAX_IMAGE_BYTES / 2**20:g} MiB"
    found = content_type(data)
    if found is None:
        return f"{name} is not a PNG, JPEG, GIF or WebP image"
    if found != image_type(name):
        return f"{name} holds an {found} image; rename it to match"
    return None
