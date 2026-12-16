"""
ocr_service.py — PaddleOCR integration untuk Lumina AI.
Mengkonversi gambar/PDF ke teks menggunakan PaddleOCR.
"""

from __future__ import annotations

import logging
import os
import tempfile
from hashlib import sha256
from pathlib import Path
from typing import Any

from PIL import Image

from ingest import config

logger = logging.getLogger(__name__)

# Must be set BEFORE any paddle/paddlex import to avoid oneDNN crash on Windows
os.environ["PADDLE_DISABLE_ONE_DNN"] = "1"
os.environ["FLAGS_default_is_paddle_enabled"] = "0"
os.environ["PADDLE_PDX_ENABLE_MKLDNN_BYDEFAULT"] = "0"

_ocr_engine: Any | None = None


def get_ocr_engine() -> Any:
    """Inisialisasi PaddleOCR (singleton)."""
    global _ocr_engine
    if _ocr_engine is None:
        logger.info("Initializing PaddleOCR (lang=%s)", config.OCR_LANG)
        from paddleocr import PaddleOCR

        _ocr_engine = PaddleOCR(
            lang=config.OCR_LANG,
            device=config.OCR_DEVICE,
            cpu_threads=config.OCR_CPU_THREADS,
            enable_mkldnn=False,
            text_det_limit_side_len=config.OCR_DET_MAX_SIDE,
            text_det_limit_type="max",
            text_recognition_batch_size=config.OCR_REC_BATCH_SIZE,
            textline_orientation_batch_size=config.OCR_REC_BATCH_SIZE,
            use_doc_orientation_classify=config.OCR_USE_DOC_ORIENTATION,
            use_doc_unwarping=config.OCR_USE_DOC_UNWARPING,
            use_textline_orientation=config.OCR_USE_TEXTLINE_ORIENTATION,
        )
    return _ocr_engine


def _parse_ocr_result(result: Any) -> list[dict]:
    """Parse PaddleOCR 3.7.0 OCRResult into uniform dict list."""
    extracted = []
    if not result:
        return extracted

    # PaddleOCR 3.7.0: result[0] is an OCRResult (dict-like)
    # Keys: rec_texts, rec_scores, rec_polys
    ocr_result = result[0]
    texts = ocr_result.get("rec_texts", [])
    scores = ocr_result.get("rec_scores", [])
    polys = ocr_result.get("rec_polys", [])

    for i, (text, score) in enumerate(zip(texts, scores)):
        bbox = polys[i].tolist() if i < len(polys) else []
        extracted.append({
            "text": str(text),
            "confidence": float(score),
            "bbox": bbox,
        })
    return extracted


def ocr_image(file_path: Path) -> list[dict]:
    """
    Jalankan OCR pada satu gambar.

    Returns:
        list of dict: [{"text": ..., "confidence": ..., "bbox": ...}, ...]
    """
    engine = get_ocr_engine()
    result = engine.predict(str(file_path))

    extracted = _parse_ocr_result(result)

    logger.info("OCR: %d text blocks extracted from %s",
                len(extracted), file_path.name)
    return extracted


def _poppler_path() -> str | None:
    """Return bundled Poppler only on Windows; Linux resolves it from PATH."""
    if os.name != "nt":
        return None
    configured_path = Path(config.POPPLER_PATH)
    return str(configured_path) if configured_path.is_dir() else None


def _image_fingerprint(image: Image.Image) -> tuple[float, bytes]:
    """Small color preview for conservative visual duplicate detection."""
    if image.mode in {"RGBA", "LA"} or "transparency" in image.info:
        rgba = image.convert("RGBA")
        preview = Image.new("RGB", rgba.size, "white")
        preview.paste(rgba, mask=rgba.getchannel("A"))
    else:
        preview = image.convert("RGB")
    preview = preview.resize((32, 32), Image.Resampling.LANCZOS)
    return image.width / image.height, preview.tobytes()


def _same_image(first: tuple[float, bytes], second: tuple[float, bytes]) -> bool:
    """Accept compression/size changes, but reject visible content changes."""
    first_ratio, first_pixels = first
    second_ratio, second_pixels = second
    if abs(first_ratio - second_ratio) / max(first_ratio, second_ratio) > 0.02:
        return False
    differences = [abs(a - b) for a, b in zip(first_pixels, second_pixels)]
    return (
        sum(differences) / len(differences) <= 4
        and sum(delta > 40 for delta in differences) / len(differences) <= 0.01
    )


def _drawn_image_keys(page):
    """Resolve image draws in page content, including nested Form XObjects."""
    from pypdf.generic import ContentStream

    def visit(stream, resources, path, ancestors):
        objects = resources.get("/XObject", {})
        objects = objects.get_object() if hasattr(objects, "get_object") else objects
        inline = 0
        for operands, operator in stream.operations:
            if operator == b"INLINE IMAGE":
                if not path:
                    yield f"~{inline}~"
                inline += 1
            elif operator == b"Do":
                name = operands[0]
                if name not in objects:
                    continue
                obj = objects[name]
                key = [*path, name]
                if obj.get("/Subtype") == "/Image":
                    yield key if path else name
                elif obj.get("/Subtype") == "/Form" and id(obj) not in ancestors:
                    yield from visit(ContentStream(obj, page.pdf),
                                     obj.get("/Resources", resources).get_object(),
                                     key, ancestors | {id(obj)})

    content = page.get_contents()
    if content is not None:
        yield from visit(content, page["/Resources"], [], set())


def _analyze_pdf_image_regions(
    page: Any,
    page_number: int,
    temp_dir: Path,
    surrounding_text: str,
    seen_images: list[dict[str, Any]] | None = None,
) -> list[dict]:
    """Analyze significant embedded raster images instead of the full PDF page."""
    from ingest.vision_service import analyze_image_with_status

    regions: list[dict] = []
    if seen_images is None:
        seen_images = []
    max_images = max(0, config.VISION_PDF_MAX_IMAGES_PER_PAGE)
    try:
        images = page.images
        for image_index, key in enumerate(_drawn_image_keys(page), start=1):
            if len(regions) >= max_images or image_index > max_images * 4:
                break
            try:
                image_file = images[key]
                image = image_file.image
                if (
                    image is None
                    or image.width * image.height < config.VISION_PDF_MIN_IMAGE_PIXELS
                ):
                    continue
                digest = sha256(image_file.data).digest()
                fingerprint = _image_fingerprint(image)
                previous = next(
                    (
                        entry for entry in seen_images
                        if entry["digest"] == digest
                        or _same_image(entry["fingerprint"], fingerprint)
                    ),
                    None,
                )
                if previous is not None:
                    previous_region = previous["region"]
                    if previous_region is not None and page_number not in previous_region["pages"]:
                        previous_region["pages"].append(page_number)
                    continue
                entry: dict[str, Any] = {
                    "digest": digest, "fingerprint": fingerprint, "region": None,
                }
                seen_images.append(entry)
                image_ref = f"page-{page_number}-image-{image_index}"
                image_path = temp_dir / f"{image_ref}.png"
                image.save(image_path, format="PNG")
                try:
                    blocks = ocr_image(image_path)
                except Exception:
                    logger.exception("OCR failed for PDF image %s", image_ref)
                    blocks = []
                region_text = " ".join(block["text"] for block in blocks)
                scores = [
                    float(block["confidence"])
                    for block in blocks if block.get("confidence") is not None
                ]
                analysis, vision_status, vision_reason = analyze_image_with_status(
                    image_path, region_text, surrounding_text,
                )
                region = {
                    "image_ref": image_ref,
                    "pages": [page_number],
                    "text": region_text,
                    "confidence": round(sum(scores) / len(scores), 4) if scores else None,
                    "visual_analysis": analysis.model_dump() if analysis else None,
                    "vision_status": vision_status,
                    "vision_reason": vision_reason,
                }
                regions.append(region)
                entry["region"] = region
            except Exception:
                logger.exception(
                    "PDF image %s on page %s could not be analyzed",
                    image_index, page_number,
                )
    except Exception:
        logger.exception("Could not extract PDF images on page %s", page_number)
    return regions


def ocr_pdf_pages(
    file_path: Path,
    page_numbers: list[int] | None = None,
    analyze_visuals: bool = False,
    page_contexts: dict[int, str] | None = None,
    full_page_numbers: set[int] | None = None,
) -> list[dict]:
    """
    Jalankan OCR pada halaman PDF tertentu.

    ``page_numbers`` memakai nomor halaman berbasis nol agar konsisten dengan
    metadata PyPDFLoader. Jika kosong, semua halaman akan diproses.
    """
    try:
        from pdf2image import convert_from_path
    except ImportError:
        raise ImportError(
            "pdf2image diperlukan untuk OCR PDF. "
            "Install: pip install pdf2image poppler-utils"
        )

    if page_numbers is None:
        from pypdf import PdfReader

        page_numbers = list(range(len(PdfReader(str(file_path)).pages)))

    all_results: list[dict] = []
    pdf_reader = None
    if analyze_visuals:
        from pypdf import PdfReader

        try:
            pdf_reader = PdfReader(str(file_path))
        except Exception:
            logger.exception("Could not inspect PDF images in %s; using full-page Vision", file_path.name)
    seen_images: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="lumina-ocr-") as temp_dir:
        for page_index in sorted(set(page_numbers)):
            full_page = full_page_numbers is None or page_index in full_page_numbers
            temp_path = Path(temp_dir) / f"page-{page_index + 1}.png"
            page_texts = []
            if full_page:
                images = convert_from_path(
                    str(file_path),
                    dpi=config.OCR_PDF_DPI,
                    first_page=page_index + 1,
                    last_page=page_index + 1,
                    poppler_path=_poppler_path(),
                )
                if not images:
                    continue
                images[0].save(temp_path)
                page_texts = ocr_image(temp_path)
            ocr_text = " ".join(t["text"] for t in page_texts)
            scores = [
                float(block["confidence"])
                for block in page_texts if block.get("confidence") is not None
            ]
            visual_analysis = None
            visual_status = "not_run"
            visual_reason = "Vision belum dijalankan pada halaman ini."
            visual_regions: list[dict] = []
            if analyze_visuals:
                from ingest.vision_service import analyze_image_with_status

                if pdf_reader is not None and page_index < len(pdf_reader.pages):
                    visual_regions = _analyze_pdf_image_regions(
                        pdf_reader.pages[page_index], page_index + 1,
                        Path(temp_dir), (page_contexts or {}).get(page_index, ""),
                        seen_images,
                    )
                # Scanned pages and vector drawings may have no separate raster region.
                if full_page and not any(region["visual_analysis"] for region in visual_regions):
                    analysis, visual_status, visual_reason = analyze_image_with_status(
                        temp_path, ocr_text, (page_contexts or {}).get(page_index, ""),
                        inspect_decorative=False,
                    )
                    visual_analysis = analysis.model_dump() if analysis else None
                elif full_page:
                    visual_status = "skipped"
                    visual_reason = "Gambar pada halaman sudah dianalisis; halaman penuh dilewati."
            all_results.append({
                "page_num": page_index + 1,
                "text": ocr_text,
                "blocks": len(page_texts),
                "confidence": round(sum(scores) / len(scores), 4) if scores else None,
                "visual_analysis": visual_analysis,
                "visual_status": visual_status,
                "visual_reason": visual_reason,
                "full_page": full_page,
                "visual_regions": visual_regions,
            })

    logger.info("OCR PDF: %d pages processed from %s",
                len(all_results), file_path.name)
    return all_results


def ocr_pdf(file_path: Path) -> list[dict]:
    """Jalankan OCR pada seluruh halaman PDF."""
    return ocr_pdf_pages(file_path)


def ocr_document(file_path: Path) -> dict:
    """
    Entry point OCR — deteksi tipe file dan jalankan OCR yang tepat.

    Returns:
        dict: {"text": ..., "pages": ..., "raw_results": ...}
    """
    suffix = file_path.suffix.lower()
    image_ext = {".jpg", ".jpeg", ".png", ".bmp", ".tiff", ".webp"}

    if suffix in image_ext:
        results = ocr_image(file_path)
        text = " ".join(r["text"] for r in results)
        return {"text": text, "pages": 1, "raw_results": results}

    elif suffix == ".pdf":
        results = ocr_pdf(file_path)
        text = " ".join(r["text"] for r in results)
        return {"text": text, "pages": len(results), "raw_results": results}

    else:
        raise ValueError(f"Format tidak didukung untuk OCR: {suffix}")
