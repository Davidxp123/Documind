import base64
import logging
import os
import shutil
from typing import Any, Dict, Iterator, List, Optional, Tuple

import docx
import fitz  # PyMuPDF
import httpx
import pandas as pd
import pytesseract
from bs4 import BeautifulSoup
from langchain_text_splitters import RecursiveCharacterTextSplitter
from PIL import Image
from pptx import Presentation

from app.core.config import settings

logger = logging.getLogger("docmind.processor")


def _format_dataframe(df: pd.DataFrame, max_rows: int = 150) -> str:
    """Safely format a pandas dataframe into readable markdown table and summary context."""
    try:
        if df.empty:
            return "(Empty table/sheet)"

        clean_df = df.fillna("")
        total_rows, total_cols = df.shape
        columns_list = [str(c).strip() for c in df.columns]

        summary_header = (
            f"Table Schema & Dimensions: {total_rows} rows x {total_cols} columns\n"
            f"Columns: {', '.join(columns_list)}\n"
        )

        num_cols = df.select_dtypes(include=["number"]).columns.tolist()
        num_summary = ""
        if num_cols:
            stats = []
            for col in num_cols[:6]:
                col_series = df[col].dropna()
                if not col_series.empty:
                    stats.append(
                        f"{col} (min: {col_series.min()}, max: {col_series.max()}, mean: {col_series.mean():.2f})"
                    )
            if stats:
                num_summary = f"Numeric Column Summaries: {'; '.join(stats)}\n\n"

        if len(clean_df) > max_rows:
            display_df = clean_df.head(max_rows)
            truncated_msg = f"\n... [Showing first {max_rows} rows of {total_rows} total rows]"
        else:
            display_df = clean_df
            truncated_msg = ""

        try:
            table_md = display_df.to_markdown(index=False)
        except Exception:
            table_md = display_df.to_string(index=False)

        return f"{summary_header}{num_summary}Data Records (Markdown Table):\n{table_md}{truncated_msg}"
    except Exception as exc:
        return f"(Error formatting table: {exc})"


def _resolve_ocr_backend() -> Optional[str]:
    mode = (settings.OCR_BACKEND or "auto").lower().strip()
    if mode == "disabled":
        return None
    if mode == "tesseract":
        return "tesseract" if shutil.which("tesseract") else None
    if mode == "gemini":
        return "gemini" if settings.GEMINI_API_KEY else None
    # auto: prefer tesseract if installed, else Gemini Vision
    if shutil.which("tesseract"):
        return "tesseract"
    if settings.GEMINI_API_KEY:
        return "gemini"
    return None


def _gemini_vision_ocr(image_bytes: bytes, mime_type: str = "image/png") -> str:
    """Synchronous Gemini Vision OCR call (used inside worker thread)."""
    if not settings.GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY not configured for Vision OCR")

    b64 = base64.b64encode(image_bytes).decode("ascii")
    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"gemini-2.0-flash:generateContent?key={settings.GEMINI_API_KEY}"
    )
    payload = {
        "contents": [
            {
                "parts": [
                    {
                        "text": (
                            "Extract all readable text, labels, table values, and key diagram "
                            "descriptions from this image accurately. Return plain text only."
                        )
                    },
                    {"inline_data": {"mime_type": mime_type, "data": b64}},
                ]
            }
        ],
        "generationConfig": {"maxOutputTokens": 1024, "temperature": 0.1},
    }
    with httpx.Client(timeout=30.0) as client:
        resp = client.post(url, json=payload)
        resp.raise_for_status()
        data = resp.json()
        candidates = data.get("candidates") or []
        if not candidates:
            return ""
        parts = candidates[0].get("content", {}).get("parts", [])
        return "\n".join(p.get("text", "") for p in parts if p.get("text")).strip()


def _ocr_image_file(file_path: str, ext: str) -> str:
    backend = _resolve_ocr_backend()
    if backend is None:
        raise ValueError("Image OCR is not available")

    if backend == "tesseract":
        with Image.open(file_path) as img:
            return pytesseract.image_to_string(img).strip()

    mime_map = {
        "png": "image/png",
        "jpg": "image/jpeg",
        "jpeg": "image/jpeg",
        "webp": "image/webp",
        "bmp": "image/bmp",
        "tiff": "image/tiff",
    }
    mime = mime_map.get(ext, "image/png")
    with open(file_path, "rb") as f:
        img_bytes = f.read()
    return _gemini_vision_ocr(img_bytes, mime_type=mime)


class DocumentProcessor:
    @staticmethod
    def iter_document_pages(
        file_path: str,
        file_type: str,
        filename: Optional[str] = None,
    ) -> Iterator[Dict[str, Any]]:
        """Yield {'page': int, 'text': str} iteratively to keep memory bounded."""
        ext = file_type.lower().strip(".")
        display_name = filename or os.path.basename(file_path)

        if ext == "pdf":
            with fitz.open(file_path) as doc:
                total_pages = len(doc)
                if total_pages > settings.MAX_PAGES:
                    raise ValueError(
                        f"PDF has {total_pages} pages, exceeding the limit of {settings.MAX_PAGES} pages."
                    )
                if total_pages == 0:
                    yield {"page": 1, "text": f"(PDF document {display_name} contains 0 pages)"}
                    return

                ocr_backend = _resolve_ocr_backend()
                for page_num in range(total_pages):
                    page = doc[page_num]
                    text = (page.get_text() or "").strip()
                    if len(text) < 30 and ocr_backend is not None:
                        tmp_img = f"{file_path}_p{page_num}.png"
                        try:
                            pix = page.get_pixmap(dpi=150)
                            pix.save(tmp_img)
                            del pix
                            ocr_text = _ocr_image_file(tmp_img, "png")
                            if len(ocr_text) > len(text):
                                text = ocr_text
                        except Exception as ocr_err:
                            logger.warning("PDF page %d OCR fallback warning: %s", page_num + 1, ocr_err)
                        finally:
                            if os.path.exists(tmp_img):
                                try:
                                    os.remove(tmp_img)
                                except OSError:
                                    pass
                    yield {
                        "page": page_num + 1,
                        "text": text or f"(Page {page_num + 1} empty or scanned)",
                    }
            return

        if ext == "docx":
            doc = docx.Document(file_path)
            buffer: List[str] = []
            buf_chars = 0
            page_idx = 1
            emitted = False

            def flush_buf() -> Optional[Dict[str, Any]]:
                nonlocal buffer, buf_chars, page_idx, emitted
                if not buffer:
                    return None
                chunk_text = "\n\n".join(buffer)
                buffer = []
                buf_chars = 0
                out = {"page": page_idx, "text": chunk_text}
                page_idx += 1
                emitted = True
                return out

            for p in doc.paragraphs:
                txt = p.text.strip()
                if txt:
                    buffer.append(txt)
                    buf_chars += len(txt)
                    if buf_chars >= 8000:
                        item = flush_buf()
                        if item:
                            yield item

            for table in doc.tables:
                for row in table.rows:
                    row_text = " | ".join(cell.text.strip() for cell in row.cells if cell.text.strip())
                    if row_text:
                        buffer.append(row_text)
                        buf_chars += len(row_text)
                        if buf_chars >= 8000:
                            item = flush_buf()
                            if item:
                                yield item

            rem = flush_buf()
            if rem:
                yield rem
            if not emitted:
                yield {"page": 1, "text": f"(DOCX document {display_name} has no text content)"}
            return

        if ext in ("xlsx", "xls", "csv"):
            if ext == "csv":
                try:
                    df = pd.read_csv(file_path)
                except Exception:
                    df = pd.read_csv(file_path, encoding="latin1")
                yield {"page": 1, "text": f"CSV Content:\n{_format_dataframe(df)}"}
                return

            with pd.ExcelFile(file_path, engine="openpyxl" if ext == "xlsx" else None) as xl:
                sheet_names = xl.sheet_names or ["Sheet1"]
                for idx, sheet_name in enumerate(sheet_names[: settings.MAX_PAGES]):
                    try:
                        df = xl.parse(sheet_name)
                        formatted = _format_dataframe(df)
                        yield {"page": idx + 1, "text": f"Sheet {idx + 1} ({sheet_name}):\n{formatted}"}
                    except Exception as sheet_err:
                        yield {
                            "page": idx + 1,
                            "text": f"Sheet {idx + 1} ({sheet_name}): Error parsing sheet: {sheet_err}",
                        }
            return

        if ext in ("png", "jpg", "jpeg", "webp", "bmp", "tiff"):
            with Image.open(file_path) as img:
                width, height = img.size
            ocr_text = _ocr_image_file(file_path, ext)
            desc = f"Image Attachment: {display_name} (Dimensions: {width}x{height} px, Format: {ext.upper()})"
            if ocr_text:
                combined = f"{desc}\nExtracted OCR Text / Diagram Labels:\n{ocr_text}"
            else:
                combined = (
                    f"{desc}\nVisual document attached: {display_name}. "
                    "No readable text was detected in the image."
                )
            yield {"page": 1, "text": combined}
            return

        if ext == "pptx":
            prs = Presentation(file_path)
            slide_count = len(prs.slides)
            if slide_count > settings.MAX_PAGES:
                raise ValueError(
                    f"Presentation has {slide_count} slides, exceeding the limit of {settings.MAX_PAGES}."
                )
            if slide_count == 0:
                yield {"page": 1, "text": f"Presentation {display_name} (0 slides)"}
                return
            for idx, slide in enumerate(prs.slides):
                slide_lines = []
                for shape in slide.shapes:
                    if hasattr(shape, "text") and shape.text and shape.text.strip():
                        slide_lines.append(shape.text.strip())
                    if shape.has_table:
                        for row in shape.table.rows:
                            row_str = " | ".join(c.text.strip() for c in row.cells if c.text.strip())
                            if row_str:
                                slide_lines.append(row_str)
                try:
                    if slide.has_notes_slide and slide.notes_slide.notes_text_frame:
                        notes = slide.notes_slide.notes_text_frame.text.strip()
                        if notes:
                            slide_lines.append(f"[Speaker Notes]: {notes}")
                except Exception:
                    pass
                slide_text = "\n".join(slide_lines).strip()
                yield {
                    "page": idx + 1,
                    "text": (
                        f"Slide {idx + 1} of {slide_count}:\n{slide_text}"
                        if slide_text
                        else f"Slide {idx + 1} of {slide_count}: (No text content)"
                    ),
                }
            return

        if ext in ("html", "htm"):
            with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
                soup = BeautifulSoup(f.read(), "html.parser")
                yield {"page": 1, "text": soup.get_text() or f"({display_name} is empty)"}
            return

        # txt, md, json, etc. — stream in ~8000-char blocks
        with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
            page_idx = 1
            emitted = False
            while True:
                block = f.read(8000)
                if not block:
                    break
                emitted = True
                yield {"page": page_idx, "text": block}
                page_idx += 1
            if not emitted:
                yield {"page": 1, "text": f"({display_name} is empty)"}

    @staticmethod
    def iter_chunk_batches(
        file_path: str,
        file_type: str,
        filename: str,
        batch_size: int = 24,
        max_chunks: Optional[int] = None,
    ) -> Iterator[Tuple[List[Dict[str, Any]], int, str]]:
        """
        Stream document pages -> split into chunks -> yield (batch, page_count_so_far, sample_text_so_far).
        Keeps peak memory low and caps total chunks at max_chunks.
        """
        cap = max_chunks or settings.MAX_CHUNKS_PER_DOC
        splitter = RecursiveCharacterTextSplitter(chunk_size=1000, chunk_overlap=200)
        batch: List[Dict[str, Any]] = []
        total_chunks = 0
        page_count = 0
        sample_parts: List[str] = []
        sample_len = 0

        for page_obj in DocumentProcessor.iter_document_pages(file_path, file_type, filename):
            page_count = max(page_count, page_obj["page"])
            text_str = page_obj["text"]

            if sample_len < 12000 and text_str:
                take = text_str[: 12000 - sample_len]
                sample_parts.append(take)
                sample_len += len(take)

            page_chunks = splitter.split_text(text_str) if text_str else []
            if not page_chunks:
                page_chunks = [text_str or f"Document {filename} Page {page_obj['page']}"]

            for idx, chunk_text in enumerate(page_chunks):
                if total_chunks >= cap:
                    break
                batch.append({"text": chunk_text, "page": page_obj["page"], "chunk_idx": idx})
                total_chunks += 1
                if len(batch) >= batch_size:
                    yield batch, page_count, "\n".join(sample_parts)
                    batch = []

            if total_chunks >= cap:
                logger.info("Document %s reached MAX_CHUNKS_PER_DOC (%d)", filename, cap)
                break

        if batch:
            yield batch, page_count, "\n".join(sample_parts)
        elif total_chunks == 0:
            yield (
                [{"text": f"Document {filename} (No extractable text)", "page": 1, "chunk_idx": 0}],
                max(1, page_count),
                "\n".join(sample_parts),
            )
