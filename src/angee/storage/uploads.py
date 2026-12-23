"""ORM-free byte helpers shared by the storage upload flow.

The upload behavior lives on the model (``File.objects.draft``,
``File.receive_bytes`` / ``File.finalize``); this module holds only the token
signer and constants, and byte-level helpers they compose with — stream hashing, MIME
detection, and the capped body reader. Keeping it free of any model import is
what lets ``models.py`` import from here without a cycle.
"""

from __future__ import annotations

import hashlib
import logging
import mimetypes
import time
from io import Reader

import magic
from django.conf import settings
from django.core import signing
from django.template.defaultfilters import filesizeformat

from angee.storage import exceptions

logger = logging.getLogger(__name__)

FALLBACK_MIME = "application/octet-stream"
"""MIME used when libmagic yields nothing; also the guaranteed catalogue row."""

UPLOAD_TOKEN_MAX_AGE = 900
"""Seconds a proxy upload token stays valid."""

UPLOAD_TOKEN_SALT = "angee.storage.upload"
"""Signing salt namespacing proxy upload tokens."""

UPLOAD_TOKEN_HEADER = "X-Angee-Upload-Token"
"""Request header carrying the proxy upload token."""

DOWNLOAD_TOKEN_MAX_AGE = 900
"""Seconds a proxy download token stays valid."""

DOWNLOAD_TOKEN_WINDOW = 300
"""Seconds per stable download URL window; validity from issue is 600–900 seconds."""

DOWNLOAD_TOKEN_SALT = "angee.storage.download"
"""Signing salt namespacing proxy download tokens."""

DOWNLOAD_TOKEN_HEADER = "X-Angee-Download-Token"
"""Request header carrying the proxy download token."""

PROXY_CHUNK_SIZE = 1 << 20
"""Bytes per read while streaming a proxied body into the backend."""

MIME_SNIFF_BYTES = 4096
"""Head bytes captured during finalize hashing for MIME detection."""

ATTACHMENT_FALLBACK_STEM = "attachment"
"""Display-name stem for a byte payload that arrived without its own name."""

_EXTENSION_FIXUPS: dict[str, str] = {".jpe": ".jpg", ".jpeg": ".jpg"}
"""Normalise historical ``mimetypes`` oddities to their canonical extension."""


class DownloadTokenSigner(signing.TimestampSigner):
    """Django timestamp signatures aligned to five-minute download windows.

    Validation stays with TimestampSigner and DOWNLOAD_TOKEN_MAX_AGE. A token
    issued within a window has between max_age minus window and max_age seconds
    remaining (600–900 seconds), and identical claims sign identically in it.
    """

    def timestamp(self) -> str:
        return signing.b62_encode(int(time.time()) // DOWNLOAD_TOKEN_WINDOW * DOWNLOAD_TOKEN_WINDOW)


def attachment_extension(mime: str) -> str:
    """Return a dotted filename extension for a MIME type, defaulting to ``.bin``.

    Reads the extension from the stdlib ``mimetypes`` registry — the same owner
    :func:`detect_mime` consults for its filename fallback — normalising a few
    historical oddities (``.jpe`` → ``.jpg``) and defaulting to ``.bin`` when the
    type is empty or unknown, so a byte payload always lands under a plausible
    extension.
    """

    primary = (mime or "").split(";", 1)[0].strip().lower()
    extension = mimetypes.guess_extension(primary) if primary else None
    if extension is None:
        return ".bin"
    return _EXTENSION_FIXUPS.get(extension, extension)


def fallback_attachment_name(mime: str) -> str:
    """Return the display filename for an unnamed byte payload of ``mime``.

    ``attachment{ext}`` — the single naming rule the messaging ingest fallback and
    the storage ``attachment.bin`` backfill both compose, so an attachment that
    arrived without a name still reads as its kind (``attachment.jpg``) instead of
    the opaque ``attachment.bin``. The stored blob is content-addressed by
    ``storage_path``; this only owns the human-facing name.
    """

    return f"{ATTACHMENT_FALLBACK_STEM}{attachment_extension(mime)}"


def truncate_filename(name: str, max_length: int) -> str:
    """Fit display text to its owner's field limit, retaining a fitting extension."""

    if len(name) <= max_length:
        return name
    stem, dot, suffix = name.rpartition(".")
    extension = f"{dot}{suffix}" if dot and stem else ""
    if extension and len(extension) < max_length:
        return f"{stem[: max_length - len(extension)]}{extension}"
    return name[:max_length]


def sha256_stream(reader: Reader[bytes], *, capture_head: int = 0) -> tuple[str, int, bytes]:
    """Stream-hash a binary reader without materializing it.

    Returns ``(hex_digest, total_bytes, head_bytes)``; ``head_bytes`` is the
    first ``capture_head`` bytes so callers can sniff MIME without a second
    read.
    """

    digest = hashlib.sha256()
    total = 0
    head = bytearray()
    while chunk := reader.read(PROXY_CHUNK_SIZE):
        digest.update(chunk)
        total += len(chunk)
        if capture_head and len(head) < capture_head:
            head.extend(chunk[: capture_head - len(head)])
    return digest.hexdigest(), total, bytes(head)


def detect_mime(payload: bytes, filename: str = "") -> str:
    """Detect a MIME type for a stored object.

    libmagic sniffs the head bytes and is authoritative when it recognises the
    content. It does not know every format (e.g. HEIC on older magic
    databases), so when it yields nothing we fall back to the filename
    extension via the stdlib ``mimetypes`` registry, so the row still carries a
    useful type instead of the generic catch-all.
    """

    try:
        detected = str(magic.from_buffer(payload, mime=True) or "")
    except (OSError, ValueError, magic.MagicException) as error:
        logger.warning("storage.finalize: libmagic detection failed: %s", error)
        detected = ""
    detected = detected.split(";", 1)[0].strip().lower()
    if detected and detected != FALLBACK_MIME:
        return detected
    guessed = mimetypes.guess_type(filename)[0] if filename else None
    return (guessed or FALLBACK_MIME).split(";", 1)[0].strip().lower()


def renders_inline(mime: str) -> bool:
    """Whether a browser opening a stored file of ``mime`` renders it in place rather than downloads it.

    The raster types of the image rule (``ANGEE_STORAGE_IMAGE_TYPES``) and the
    types a browser opens in its own viewer (:func:`opens_in_viewer`) render in
    place. Every other type, a document that can carry script (HTML, SVG, XML)
    above all, is an attachment.
    """

    return mime in settings.ANGEE_STORAGE_IMAGE_TYPES or opens_in_viewer(mime)


def opens_in_viewer(mime: str) -> bool:
    """Whether a browser opens ``mime`` in its own viewer: ``ANGEE_STORAGE_VIEWER_TYPES``.

    PDF, plain text, audio and video by default; an entry ``major/*`` names a whole
    major type.
    """

    types = settings.ANGEE_STORAGE_VIEWER_TYPES
    return mime in types or f"{mime.split('/', 1)[0]}/*" in types


def require_image(content: bytes) -> str:
    """Return the type of an image the server may render inline, or refuse it.

    The bytes must be a raster type in ``ANGEE_STORAGE_IMAGE_TYPES`` (an SVG can
    carry script) within ``ANGEE_STORAGE_IMAGE_MAX_BYTES``. Unlike
    :func:`detect_mime` at finalize, the type comes from libmagic alone with no
    filename fallback, so a type the host's libmagic cannot name (HEIC on an older
    magic database) is refused. Raises :class:`~angee.storage.exceptions.UploadTooLarge`
    or :class:`~angee.storage.exceptions.UploadTypeRefused`.
    """

    require_image_size(len(content))
    return require_image_type(content)


def require_image_size(size: int) -> None:
    """Refuse an image larger than ``ANGEE_STORAGE_IMAGE_MAX_BYTES`` (the size half of :func:`require_image`)."""

    if size > int(settings.ANGEE_STORAGE_IMAGE_MAX_BYTES):
        raise exceptions.UploadTooLarge(
            f"The image is too large. The limit is {filesizeformat(settings.ANGEE_STORAGE_IMAGE_MAX_BYTES)}."
        )


def require_image_type(content: bytes) -> str:
    """Return the sniffed type of an admitted image (the type half of :func:`require_image`)."""

    mime = detect_mime(content[:MIME_SNIFF_BYTES])
    if mime not in settings.ANGEE_STORAGE_IMAGE_TYPES:
        raise exceptions.UploadTypeRefused(f"This image type is not supported. Supported types: {_image_type_names()}.")
    return mime


def _image_type_names() -> str:
    """Name the accepted image types for people: ``image/png`` reads as ``PNG``."""

    return ", ".join(mime.split("/")[-1].upper() for mime in settings.ANGEE_STORAGE_IMAGE_TYPES)


class BodyTooLarge(Exception):
    """Internal sentinel raised by :class:`CappedReader` when the cap trips."""


class CappedReader:
    """File-like wrapper that aborts once more than ``max_bytes`` are read.

    Streams a request body into ``Storage.save`` without materializing it;
    Django's ``File`` wrapper only needs ``read(size)``. Overflow raises the
    private :class:`BodyTooLarge` sentinel so the caller can clean up the
    partial backend object before answering with an API error.
    """

    def __init__(self, reader: Reader[bytes], *, max_bytes: int) -> None:
        """Wrap ``reader`` with a hard byte cap."""

        self._reader = reader
        self._max_bytes = max_bytes
        self._consumed = 0

    def read(self, size: int = -1) -> bytes:
        """Read up to ``size`` bytes, raising :class:`BodyTooLarge` on overflow."""

        if size in (None, -1):
            size = PROXY_CHUNK_SIZE
        remaining = self._max_bytes - self._consumed
        if remaining <= 0:
            if self._reader.read(1):
                raise BodyTooLarge
            return b""
        chunk = self._reader.read(min(size, remaining + 1))
        self._consumed += len(chunk)
        if self._consumed > self._max_bytes:
            raise BodyTooLarge
        return chunk

    def close(self) -> None:
        """Close the wrapped reader when it supports closing."""

        # Python io.Reader promises read, but does not require a close method.
        close = getattr(self._reader, "close", None)
        if callable(close):
            close()
