from __future__ import annotations

from io import BytesIO
from pathlib import Path

import pymupdf
from PIL import Image, ImageOps

from app.config import settings


def compress_image_to_jpeg_bytes(
    image_bytes: bytes,
    max_edge: int = 1024,
    quality: int = 80,
) -> bytes:
    """Apply EXIF transpose, convert to RGB, cap longest edge, and encode as JPEG."""
    with Image.open(BytesIO(image_bytes)) as img:
        transposed = ImageOps.exif_transpose(img)
        rgb = transposed.convert("RGB") if transposed.mode != "RGB" else transposed
        w, h = rgb.size
        if max(w, h) > max_edge:
            scale = max_edge / float(max(w, h))
            new_size = (
                max(1, int(round(w * scale))),
                max(1, int(round(h * scale))),
            )
            rgb = rgb.resize(new_size, Image.Resampling.LANCZOS)

        buf = BytesIO()
        rgb.save(buf, format="JPEG", quality=quality, optimize=True)
        return buf.getvalue()


def parse_pdf(
    pdf_path: str | Path,
    max_pages: int | None = None,
) -> tuple[str, list[bytes]]:
    """Extract digital text from a PDF or render scanned pages as compressed JPEGs."""
    cap = max_pages if max_pages is not None else settings.MAX_PDF_PAGES
    cap = max(0, cap)

    with pymupdf.open(str(pdf_path)) as doc:
        page_limit = min(len(doc), cap)
        text_chunks: list[str] = []
        for idx in range(page_limit):
            page_text = doc[idx].get_text("text") or ""
            if page_text.strip():
                text_chunks.append(page_text.strip())

        combined_text = "\n".join(text_chunks).strip()
        if len(combined_text) >= 20:
            return (combined_text, [])

        rendered_jpegs: list[bytes] = []
        for idx in range(page_limit):
            pix = doc[idx].get_pixmap(dpi=150, alpha=False)
            png_bytes = pix.tobytes("png")
            rendered_jpegs.append(
                compress_image_to_jpeg_bytes(png_bytes, max_edge=1024, quality=80)
            )

        return ("", rendered_jpegs)
