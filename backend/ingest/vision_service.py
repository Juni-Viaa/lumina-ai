"""Optional Gemini Vision enrichment for document images."""

from __future__ import annotations

import base64
import json
import logging
import mimetypes
import re
from pathlib import Path
from typing import Any, Literal

from langchain_core.messages import HumanMessage
from langchain_google_genai import ChatGoogleGenerativeAI
import requests
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from PIL import Image

from . import config

logger = logging.getLogger(__name__)

VISUAL_CONTENT_HINT = re.compile(
    r"\b(tabel|grafik|diagram|bagan|flowchart|skema|chart|plot)\b", re.IGNORECASE
)
DECORATIVE_TEXT_HINT = re.compile(
    r"\b(logo|politeknik|universitas|institut|sekolah|pt\.?|certification|accredited)\b",
    re.IGNORECASE,
)


class VisualAnalysis(BaseModel):
    model_config = ConfigDict(extra="forbid")

    visual_type: Literal[
        "photo", "diagram", "flowchart", "chart", "table", "ui_screenshot", "other", "no_additional_information"
    ] = Field(description="Jenis visual")
    title: str = ""
    description: str
    visible_text: list[str] = Field(default_factory=list)
    key_facts: list[str] = Field(default_factory=list)
    relationships: list[str] = Field(default_factory=list)

    @field_validator("description")
    @classmethod
    def require_description(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Visual description must not be empty")
        return value

    @field_validator("visible_text", "key_facts", "relationships")
    @classmethod
    def require_nonempty_items(cls, values: list[str]) -> list[str]:
        if any(not value.strip() for value in values):
            raise ValueError("Visual analysis lists must not contain empty items")
        return [value.strip() for value in values]


VISION_PROMPT = """
Analisis gambar ini sebagai sumber pengetahuan untuk sistem RAG dokumen.
Gunakan hanya informasi yang benar-benar terlihat. Jangan menambah pengetahuan
umum atau membuat asumsi. Jika gambar hanya dekorasi atau seluruh informasinya
sudah terwakili OCR, pilih no_additional_information dan isi description dengan
alasan singkat. Jika tata letak, hubungan, atau tren memberi informasi, analisislah.

Hasil OCR:
{ocr_text}

Konteks teks di sekitar gambar:
{surrounding_text}

Isi keluaran terstruktur sesuai skema berikut:
{{
  "visual_type": "photo|diagram|flowchart|chart|table|ui_screenshot|other|no_additional_information",
  "title": "judul yang terlihat atau string kosong",
  "description": "deskripsi ringkas dalam Bahasa Indonesia",
  "visible_text": ["teks penting yang terlihat"],
  "key_facts": ["fakta yang dapat dibuktikan dari gambar"],
  "relationships": ["hubungan, urutan, atau tren yang terlihat"]
}}
""".strip()


def _response_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            item.get("text", "") if isinstance(item, dict) else str(item)
            for item in content
        )
    return str(content)


def _parse_visual_analysis(raw_text: str) -> VisualAnalysis:
    text = raw_text.strip()
    if text.startswith("```"):
        text = text.removeprefix("```json").removeprefix("```")
        text = text.removesuffix("```").strip()
    try:
        return VisualAnalysis.model_validate_json(text)
    except (ValidationError, json.JSONDecodeError):
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end <= start:
            raise
        return VisualAnalysis.model_validate_json(text[start:end + 1])


def analyze_image(
    file_path: Path,
    ocr_text: str = "",
    surrounding_text: str = "",
) -> VisualAnalysis | None:
    """Analyze an image only when external Vision processing is enabled."""
    if not config.VISION_ENABLED or not config.llm_api_key():
        return None

    mime_type = mimetypes.guess_type(file_path.name)[0] or "image/png"
    encoded_image = base64.b64encode(file_path.read_bytes()).decode("ascii")
    prompt = VISION_PROMPT.format(
        ocr_text=ocr_text[:config.VISION_CONTEXT_MAX_CHARS] or "(tidak ada)",
        surrounding_text=(
            surrounding_text[:config.VISION_CONTEXT_MAX_CHARS] or "(tidak ada)"
        ),
    )
    image_url = f"data:{mime_type};base64,{encoded_image}"
    message = HumanMessage(content=[
        {"type": "text", "text": prompt},
        {
            "type": "image_url",
            "image_url": {"url": image_url},
        },
    ])

    try:
        if config.LLM_PROVIDER == "paas":
            response = requests.post(
                f"{config.PAAS_AI_BASE_URL}/chat/completions",
                headers={"Authorization": f"Bearer {config.PAAS_AI_API_KEY}"},
                json={
                    "model": config.vision_model(),
                    "messages": [{"role": "user", "content": message.content}],
                    "temperature": 0,
                    "max_tokens": config.GEMINI_VISION_MAX_TOKENS,
                },
                timeout=config.VISION_REQUEST_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
            content = response.json()["choices"][0]["message"]["content"]
            return _parse_visual_analysis(_response_text(content))
        if config.LLM_PROVIDER != "google":
            raise ValueError(f"Vision provider tidak didukung: {config.LLM_PROVIDER}")
        model = ChatGoogleGenerativeAI(
            model=config.GEMINI_VISION_MODEL,
            google_api_key=config.GEMINI_API_KEY,
            temperature=0,
            max_output_tokens=config.GEMINI_VISION_MAX_TOKENS,
            streaming=False,
        )
        response = model.with_structured_output(
            VisualAnalysis, method="json_schema"
        ).invoke([message])
        return VisualAnalysis.model_validate(response)
    except Exception:  # noqa: BLE001 - Vision is optional enrichment
        logger.exception("Gemini Vision analysis failed for %s", file_path.name)
        return None


def analyze_image_with_status(
    file_path: Path,
    ocr_text: str = "",
    surrounding_text: str = "",
    *,
    selected: bool = True,
    inspect_decorative: bool = True,
) -> tuple[VisualAnalysis | None, str, str]:
    """Return Vision output and a user-facing outcome for one image."""
    if not config.VISION_ENABLED:
        return None, "not_run", "Vision belum diaktifkan saat dokumen diproses."
    if not selected:
        return None, "skipped", "Gambar tidak termasuk prioritas analisis visual."

    if inspect_decorative:
        words = re.findall(r"\w+", ocr_text)
        has_data = bool(re.search(r"\d|@|https?://|www\.", ocr_text, re.IGNORECASE))
        if (
            words
            and len(words) <= 9
            and not has_data
            and DECORATIVE_TEXT_HINT.search(ocr_text)
            and not VISUAL_CONTENT_HINT.search(surrounding_text)
        ):
            try:
                with Image.open(file_path) as image:
                    wide_enough = image.width / max(image.height, 1) >= 1.1
            except (OSError, ValueError):
                wide_enough = False
            if wide_enough:
                return None, "skipped", "Logo atau lencana dekoratif; teks OCR tetap disimpan."

    if not config.llm_api_key():
        return None, "failed", "Kunci API Vision tidak tersedia."

    result = analyze_image(file_path, ocr_text, surrounding_text)
    if result is None:
        return None, "failed", "Permintaan Vision gagal atau responsnya tidak dapat dibaca."
    if result.visual_type == "no_additional_information":
        return None, "not_needed", "Tidak ada informasi visual tambahan yang perlu dijelaskan."
    return result, "completed", "Deskripsi visual berhasil dibuat."


def format_visual_analysis(analysis: VisualAnalysis | None) -> str:
    if analysis is None:
        return ""
    lines = ["[Analisis visual]", f"Jenis visual: {analysis.visual_type}"]
    if analysis.title:
        lines.append(f"Judul: {analysis.title}")
    lines.append(f"Deskripsi: {analysis.description}")
    if analysis.visible_text:
        lines.append("Teks terlihat: " + "; ".join(analysis.visible_text))
    if analysis.key_facts:
        lines.append("Fakta visual: " + "; ".join(analysis.key_facts))
    if analysis.relationships:
        lines.append("Hubungan visual: " + "; ".join(analysis.relationships))
    return "\n".join(lines)
