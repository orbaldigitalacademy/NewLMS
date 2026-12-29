"""Bounded text extraction; originals are never persisted."""

from io import BytesIO
from pathlib import PurePath
from zipfile import ZipFile
import hashlib
import re

MAX_BYTES = 5 * 1024 * 1024
MAX_CHARS = 50000
MAX_TOTAL = 100000
MAX_FILES = 5


class MaterialError(ValueError):
    pass


def extract_material(name, raw):
    name = PurePath(name.replace("\\", "/")).name[:200]
    ext = PurePath(name).suffix.lower()
    if not raw or len(raw) > MAX_BYTES:
        raise MaterialError("File must be nonempty and at most 5 MiB.")
    if ext not in {".pdf", ".docx", ".pptx", ".txt"}:
        raise MaterialError("Use PDF, DOCX, PPTX or TXT.")
    parts = []
    try:
        if ext == ".txt":
            parts = [raw.decode("utf-8-sig")]
        elif ext == ".pdf":
            import pymupdf

            if not raw.startswith(b"%PDF-"):
                raise MaterialError("Invalid PDF signature.")
            with pymupdf.open(stream=raw, filetype="pdf") as doc:
                if doc.needs_pass or len(doc) > 200:
                    raise MaterialError("Encrypted PDFs and PDFs over 200 pages are unsupported.")
                for i, page in enumerate(doc):
                    text = page.get_text()
                    if text.strip():
                        parts.append(f"[Page {i+1}]\n{text}")
        else:
            with ZipFile(BytesIO(raw)) as z:
                infos = z.infolist()
                if (
                    len(infos) > 2000
                    or sum(i.file_size for i in infos) > 40 * 1024 * 1024
                    or any(i.flag_bits & 1 for i in infos)
                ):
                    raise MaterialError(
                        "Office archive exceeds safe extraction limits or is encrypted."
                    )
                names = set(z.namelist())
                required = "word/document.xml" if ext == ".docx" else "ppt/presentation.xml"
                if required not in names or any("vbaproject" in n.lower() for n in names):
                    raise MaterialError("Invalid or macro-enabled Office document.")
            if ext == ".docx":
                from docx import Document

                doc = Document(BytesIO(raw))
                parts = [p.text for p in doc.paragraphs]
                for table in doc.tables:
                    parts.extend(" | ".join(c.text for c in row.cells) for row in table.rows)
            else:
                from pptx import Presentation

                doc = Presentation(BytesIO(raw))
                for i, slide in enumerate(doc.slides):
                    texts = []
                    for shape in slide.shapes:
                        if shape.has_text_frame:
                            texts.append(shape.text)
                        if shape.has_table:
                            texts.extend(
                                " | ".join(c.text for c in row.cells) for row in shape.table.rows
                            )
                    if texts:
                        parts.append(f"[Slide {i+1}]\n" + "\n".join(texts))
    except MaterialError:
        raise
    except Exception:
        raise MaterialError("Unable to read this document. Check its format and try again.") from None
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", "\n".join(parts)).strip()
    if not text or len(text) < 20:
        raise MaterialError("No usable text found. Scanned documents require OCR before upload.")
    if len(text) > MAX_CHARS:
        raise MaterialError(
            "Extracted text exceeds 50,000 characters. Split the document into smaller sections."
        )
    return {
        "filename": name,
        "text": text,
        "characters": len(text),
        "bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
    }
