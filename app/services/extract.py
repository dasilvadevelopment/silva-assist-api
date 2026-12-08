"""Text extraction from uploaded files.

Images are handled by vision (or an OCR fallback) in the caller; this
module covers PDFs: extract the text layer, or rasterise the first pages
when the document is scanned (almost no text).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import pymupdf

logger = logging.getLogger(__name__)

# Rasterise the first N pages when a PDF has (almost) no text layer.
MAX_RASTERISED_PAGES = 3
# Below this many characters of text a page counts as "scanned".
SCANNED_PAGE_THRESHOLD = 32


@dataclass
class PdfExtraction:
    """Result of extracting a PDF.

    ``text`` holds the text layer when there is one; otherwise
    ``images`` holds rasterised page images (PNG bytes) to feed the LLM.
    """

    text: str | None = None
    images: list[bytes] | None = None


def extract_pdf(data: bytes) -> PdfExtraction:
    """Extract text from a PDF, rasterising scanned pages when needed.

    Synchronous and CPU-bound — run it in a threadpool.
    """
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        page_texts = [page.get_text() for page in doc]
        total_text = "\n".join(page_texts).strip()

        if len(total_text) >= SCANNED_PAGE_THRESHOLD:
            return PdfExtraction(text=total_text)

        # Scanned or nearly-empty PDF: rasterise the first pages.
        logger.info("PDF has almost no text layer; rasterising first pages")
        images: list[bytes] = []
        for page in doc[:MAX_RASTERISED_PAGES]:
            pixmap = page.get_pixmap(dpi=150)
            images.append(pixmap.tobytes("png"))
        return PdfExtraction(images=images)