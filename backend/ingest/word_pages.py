"""Match pictures displayed by Word to their locations in the preview PDF."""
import json
import os
import re
from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=64)
def _read(path, modified):
    return json.loads(path.read_text(encoding="utf-8"))


def word_location(path, image_ref):
    if not image_ref:
        return {}
    # LibreOffice is the default: cite the same layout used for extraction and preview.
    # Legacy Word mappings remain available only through explicit configuration.
    if os.getenv("DOCX_PAGE_REFERENCE", "libreoffice").lower() != "word":
        match = re.fullmatch(r"page-(\d+)(?:-image-(\d+))?", image_ref)
        if match:
            return {"page": int(match.group(1)),
                    "imageNumber": int(match.group(2)) if match.group(2) else None}
        return {}
    mapping = Path(path).with_suffix(".word-images.json")
    try:
        return _read(mapping, mapping.stat().st_mtime_ns).get(image_ref, {})
    except (OSError, ValueError):
        return {}


def build(path, report):
    import hashlib
    from collections import Counter, defaultdict
    from io import BytesIO
    from zipfile import ZipFile

    from PIL import Image, ImageChops, ImageStat, UnidentifiedImageError
    from pypdf import PdfReader
    from .ocr_service import _drawn_image_keys

    def thumbnail(image):
        rgba = image.convert("RGBA")
        return Image.alpha_composite(Image.new("RGBA", image.size, "white"), rgba).convert("RGB").resize((64, 64))

    from docx import Document
    source = Document(path)
    parts = source.part.related_parts
    rows = report["rows"]
    # For untagged drawings, accept document order only when the whole sequence
    # agrees with Word on image count and both displayed dimensions.
    shapes = source.inline_shapes
    if len(shapes) == len(rows) and all(
        abs(shape.width.pt - row["width"]) < 0.5 and abs(shape.height.pt - row["height"]) < 0.5
        for shape, row in zip(shapes, rows)
    ):
        from docx.oxml.ns import qn
        for shape, row in zip(shapes, rows):
            pics = shape._inline.xpath(".//a:blip")
            if not row["relationship"] and len(pics) == 1:
                row["relationship"] = pics[0].get(qn("r:embed"))
    for row in rows:
        part = parts.get(row["relationship"])
        row["digest"] = hashlib.sha256(part.blob).hexdigest() if part else None
    counts = Counter(row["page"] for row in rows)
    seen = Counter()
    locations = defaultdict(list)
    for row in rows:
        page = row["page"]
        seen[page] += 1
        if page > 0 and row["digest"]:
            number = seen[page] if counts[page] > 1 and page not in report["floating"] else None
            locations[row["digest"]].append({"page": page, "imageNumber": number})
    samples = {}
    with ZipFile(path) as archive:
        for name in archive.namelist():
            if not name.startswith("word/media/"):
                continue
            data = archive.read(name)
            digest = hashlib.sha256(data).hexdigest()
            if digest in locations:
                try:
                    with Image.open(BytesIO(data)) as image:
                        samples[digest] = (image.width / image.height, thumbnail(image))
                except (UnidentifiedImageError, OSError):
                    continue
    candidates = defaultdict(list)
    pdf = PdfReader(path.with_suffix(".layout.pdf"))
    for page_index, page in enumerate(pdf.pages, 1):
        for index, key in enumerate(_drawn_image_keys(page), 1):
            image = page.images[key].image
            if image is None:
                continue
            ratio = image.width / image.height
            small = thumbnail(image)
            matches = [digest for digest, (aspect, sample) in samples.items()
                       if abs(ratio / aspect - 1) < .02 and
                       max(ImageStat.Stat(ImageChops.difference(small, sample)).mean) < 2]
            if len(matches) == 1:
                candidates[matches[0]].append(f"page-{page_index}-image-{index}")
    result = {refs[0]: locations[digest][0] for digest, refs in candidates.items()
              if len(refs) == len(locations[digest]) == 1}
    import tempfile
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as output:
        json.dump(result, output)
    Path(output.name).replace(path.with_suffix(".word-images.json"))
    print(f"Mapped {len(result)} preview images to Word pages.")


if __name__ == "__main__":
    import os
    import sys
    import django
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "lumina.settings")
    django.setup()
    from .config import DOCUMENTS_DIR
    build(DOCUMENTS_DIR / Path(sys.argv[1]).name, json.load(sys.stdin))
