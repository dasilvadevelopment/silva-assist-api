"""Image preparation for vision and OCR.

Large phone photos (12+ MP) are resized to at most ~1600px on the long
side *only* for the LLM call — the original bytes are always stored and
served untouched.
"""

from __future__ import annotations

import io
import logging

from PIL import Image, ImageOps

# Register the HEIF/HEIC opener once, if available, so PIL can open
# photos taken on iPhones. Conversion failures fall back gracefully.
try:
    import pillow_heif

    pillow_heif.register_heif_opener()
except ImportError:  # pragma: no cover - pillow-heif is a hard dependency
    logging.getLogger(__name__).warning("pillow-heif not installed; HEIC unsupported")

logger = logging.getLogger(__name__)

# Long side (px) of the image sent to the vision model.
MAX_VISION_LONG_SIDE = 1600


def resize_for_vision(data: bytes, max_side: int = MAX_VISION_LONG_SIDE) -> bytes:
    """Resize an image to at most ``max_side`` px on the long side.

    Returns JPEG bytes. Applies EXIF orientation first so phone photos
    are upright. Falls back to the original bytes if decoding fails.
    """
    try:
        with Image.open(io.BytesIO(data)) as img:
            img = ImageOps.exif_transpose(img)
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")

            long_side = max(img.size)
            if long_side > max_side:
                scale = max_side / long_side
                new_size = (round(img.width * scale), round(img.height * scale))
                img = img.resize(new_size, Image.LANCZOS)

            buffer = io.BytesIO()
            img.save(buffer, format="JPEG", quality=85)
            return buffer.getvalue()
    except Exception:
        logger.warning("Could not resize image for vision; sending original bytes")
        return data


def convert_heic_to_jpeg(data: bytes) -> bytes | None:
    """Convert a HEIC image to JPEG bytes, or ``None`` on failure."""
    try:
        import pillow_heif

        pillow_heif.register_heif_opener()
        with Image.open(io.BytesIO(data)) as img:
            img = ImageOps.exif_transpose(img).convert("RGB")
            buffer = io.BytesIO()
            img.save(buffer, format="JPEG", quality=90)
            return buffer.getvalue()
    except Exception:
        logger.warning("Could not convert HEIC image; storing original")
        return None


def ocr_image(data: bytes) -> str | None:
    """Run Tesseract OCR (nld+eng) on an image.

    Synchronous and subprocess-bound — run it in a threadpool. Returns
    ``None`` when Tesseract is not installed (the caller then fails the
    file with a clear error).
    """
    try:
        import pytesseract

        with Image.open(io.BytesIO(data)) as img:
            return pytesseract.image_to_string(img, lang="nld+eng")
    except FileNotFoundError:
        logger.error(
            "Tesseract is not installed. Install it with "
            "'sudo apt install tesseract-ocr tesseract-ocr-nld' "
            "or set LLM_VISION_ENABLED=true."
        )
        return None
    except Exception:
        logger.exception("OCR failed")
        return None