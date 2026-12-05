"""Recognize visible scans and embedded figures using local CPU models."""

import logging
import re
from contextlib import closing
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from threading import Lock


logger = logging.getLogger(__name__)
# PDFium cannot run concurrently even for different documents. RapidOCR also
# reuses model state. Serialize one page at a time per backend process.
_page_lock = Lock()
_RENDER_DPI = 200
_MAX_RENDER_SIDE = 2000


@cache
def _ocr_engine():
    from rapidocr import RapidOCR

    return RapidOCR(params={
        "Global.log_level": "error",
        # Rendering already bounds the raster, including unusually narrow pages.
        "Global.use_preprocess_img": False,
        "Det.limit_type": "max",
        "Det.limit_side_len": _MAX_RENDER_SIDE,
        "EngineConfig.onnxruntime.intra_op_num_threads": 2,
        "EngineConfig.onnxruntime.inter_op_num_threads": 1,
    })


@dataclass
class PdfOcrText:
    text: str = ""
    image_index: int | None = None  # None identifies a whole-page scan.
    caption: str = ""
    error: Exception | None = None


def _page_bounds(image):
    bounds = image.get_bounds()
    form = image.container
    while form is not None:
        bounds = form.get_matrix().on_rect(*bounds)
        form = form.container
    return bounds


def _recognize(page, scale, crop=(0, 0, 0, 0)) -> str:
    from pypdfium2.raw import FPDFBitmap_BGR

    bitmap = page.render(scale=scale, crop=crop, force_bitmap_format=FPDFBitmap_BGR)
    with closing(bitmap):
        result = _ocr_engine()(bitmap.to_numpy())
        return "\n".join(result.txts or ())


_FIGURE_LABEL = re.compile(r"^(?:图\s*[0-9一二三四五六七八九十]+|fig(?:ure)?\.?\s*\d+)", re.I)


def _nearby_caption(page, left, bottom, right, top) -> str:
    # Prefer a labelled line immediately below the figure, then one above.
    with closing(page.get_textpage()) as textpage:
        for low, high in ((bottom - 28, bottom), (top, top + 28)):
            band = textpage.get_text_bounded(left, low, right, high)
            for line in band.splitlines():
                if _FIGURE_LABEL.match(line.strip()):
                    return line.strip()
    return ""


class PdfPageOcr:
    def __init__(self, path: Path):
        self.path = path
        self._document = None

    def read_page(self, index: int, *, whole_page: bool) -> list[PdfOcrText]:
        """Read actual painted objects, even if all pages share one image resource dictionary."""
        with _page_lock:
            import pypdfium2 as pdfium

            if self._document is None:
                self._document = pdfium.PdfDocument(self.path)
            with closing(self._document[index]) as page:
                page_box = page.get_bbox()
                results = []
                images = page.get_objects(filter=[pdfium.raw.FPDF_PAGEOBJ_IMAGE])
                for ordinal, image in enumerate(images, 1):
                    try:
                        item = self._read_image(page, page_box, image, ordinal, whole_page)
                    except Exception as exc:
                        item = PdfOcrText(image_index=None if whole_page else ordinal, error=exc)
                    if item is not None:
                        results.append(item)
                        if whole_page:
                            break
                return results

    @staticmethod
    def _read_image(page, page_box, image, ordinal, whole_page) -> PdfOcrText | None:
        x0, y0, x1, y1 = _page_bounds(image)
        pl, pb, pr, pt = page_box
        left, bottom, right, top = max(x0, pl), max(y0, pb), min(x1, pr), min(y1, pt)
        width, height = right - left, top - bottom
        if min(width, height) <= 0:
            return None
        if whole_page:
            scale = min(_RENDER_DPI / 72, _MAX_RENDER_SIDE / max(page.get_size()))
            return PdfOcrText(_recognize(page, scale))

        # Ignore tiny decorations, using absolute dimensions so a readable
        # figure on a large page is still eligible.
        if max(width, height) < 36 or min(width, height) < 6:
            return None
        source_scale = max(image.get_px_size()) / max(x1 - x0, y1 - y0)
        scale = min(max(_RENDER_DPI / 72, source_scale), _MAX_RENDER_SIDE / max(width, height))
        margins = (left - pl, bottom - pb, pr - right, pt - top)
        rotation = page.get_rotation() // 90
        crop = margins[rotation:] + margins[:rotation]
        # Render what a reader can see, including masks, clipping and overlays.
        text = _recognize(page, scale, crop)
        caption = ""
        if text:
            try:
                caption = _nearby_caption(page, left, bottom, right, top)
            except Exception:
                logger.debug("Could not read PDF caption for image %d", ordinal, exc_info=True)
        return PdfOcrText(text, ordinal, caption)

    def close(self):
        if self._document is not None:
            with _page_lock:
                self._document.close()
